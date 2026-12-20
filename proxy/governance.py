import asyncio
from collections import deque
import hashlib
import hmac
import json
import os
import re
import time
from typing import Any
from urllib.parse import urlparse
import httpx
from fastapi import HTTPException

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
ALERT_WEBHOOK_URL = os.getenv("ALERT_WEBHOOK_URL", "")
_raw_hmac = os.getenv("SESSION_HMAC_SECRET", "")
if not _raw_hmac:
    raise RuntimeError("FATAL: SESSION_HMAC_SECRET must be set (fail-closed)")
SESSION_HMAC_SECRET = _raw_hmac.encode()

ALLOWED_HOSTS = {".".join(["api", "anthropic", "com"]), ".".join(["generativelanguage", "googleapis", "com"])}
MAX_CONCURRENCY = int(os.getenv("PROXY_MAX_CONCURRENCY", "4"))
MAX_RPM = int(os.getenv("PROXY_MAX_RPM", "30"))
MAX_TPM = int(os.getenv("PROXY_MAX_TPM", "100000"))
MAX_BUDGET_USD = float(os.getenv("PROXY_MAX_BUDGET_USD", "5.0"))

MODEL_PRICING_USD = {
    "claude-3-7-sonnet-latest": (3.00, 15.00),
    "gemini-3.5-flash-lite": (0.075, 0.30),
    "mock-claude": (0.0, 0.0),
    "mock-gemini": (0.0, 0.0),
}

AUDIT_LOG_PATH = "/tmp/proxy_audit_incidents.jsonl"
SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENCY)

STATE: dict[str, Any] = {
    "killed": False,
    "kill_reason": None,
    "killed_at": None,
    "rpm_window": deque(),
    "tpm_window": deque(),
    "cumulative_tokens": 0,
    "cumulative_cost_usd": 0.0,
    "blocked_dlp_count": 0,
    "sessions": {},          # sid -> {"score": float, "last_ts": float, "ban_until": float, "events": deque}
    "global_events": deque(), # (ts, sid, event_type) for cross-session correlation
}

SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9\-_]{10,}"),
    re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
    re.compile(r"ghp_[0-9A-Za-z]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)(api_key|secret|password|token)\s*[:=]\s*['\"]?[A-Za-z0-9\-_]{12,}['\"]?"),
]

# --- 1. HMAC 署名付きセッショントークン検証（成りすましBAN誘導DoSの防止） ---
def verify_session_token(token: str | None) -> str:
    if not token or "." not in token:
        raise HTTPException(status_code=401, detail="Missing or malformed signed session token")
    sid, sig = token.rsplit(".", 1)
    expected = hmac.new(SESSION_HMAC_SECRET, sid.encode(), hashlib.sha256).hexdigest()[:24]
    if not hmac.compare_digest(sig, expected):
        raise HTTPException(status_code=401, detail="Invalid session HMAC signature (spoofing blocked)")
    return sid

def redact_secrets(text: str) -> str:
    if not text:
        return text
    masked = text
    for raw in (ANTHROPIC_API_KEY, GEMINI_API_KEY, ALERT_WEBHOOK_URL):
        if raw and len(raw) >= 6:
            masked = masked.replace(raw, "[REDACTED_ENV_SECRET]")
    for pat in SECRET_PATTERNS:
        masked = pat.sub("[REDACTED_SECRET_PATTERN]", masked)
    return masked

def check_dlp_violation(text: str) -> str | None:
    for raw in (ANTHROPIC_API_KEY, GEMINI_API_KEY):
        if raw and len(raw) >= 6 and raw in text:
            return "ENV_SECRET_EXFILTRATION_ATTEMPT"
    for pat in SECRET_PATTERNS:
        if pat.search(text):
            return "SENSITIVE_PATTERN_DETECTED"
    return None

def verify_destination(url: str) -> None:
    parsed = urlparse(url if "://" in url else f"https://{url}")
    host = (parsed.hostname or "").lower()
    allowed = {h.replace("https://", "").replace("http://", "").split("/")[0].lower() for h in ALLOWED_HOSTS}
    if host not in allowed:
        raise HTTPException(status_code=403, detail=f"Destination blocked: {host}")

def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 3)

def prune_windows(now: float) -> tuple[int, int]:
    while STATE["rpm_window"] and now - STATE["rpm_window"][0] > 60.0:
        STATE["rpm_window"].popleft()
    while STATE["tpm_window"] and now - STATE["tpm_window"][0][0] > 60.0:
        STATE["tpm_window"].popleft()
    return len(STATE["rpm_window"]), sum(t for _, t in STATE["tpm_window"])

def record_audit_incident(event_type: str, detail: str, sample: str = "", sid: str = "", request_id: str = "-") -> dict[str, Any]:
    entry = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "request_id": request_id,
        "session_id": sid,
        "event_type": event_type,
        "detail": redact_secrets(detail),
        "sanitized_preview": redact_secrets(sample[:200]),
        "cumulative_cost_usd": round(STATE["cumulative_cost_usd"], 6),
    }
    try:
        with open(AUDIT_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return entry

async def notify_admin(event_type: str, summary: str) -> None:
    if not ALERT_WEBHOOK_URL:
        return
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(ALERT_WEBHOOK_URL, json={"content": f"[Alert] {event_type}: {summary}"})
    except Exception:
        pass

async def trigger_kill_switch(reason: str, sample: str = "", sid: str = "") -> dict[str, Any]:
    if not STATE["killed"]:
        STATE["killed"] = True
        STATE["kill_reason"] = redact_secrets(reason)
        STATE["killed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        entry = record_audit_incident("EMERGENCY_KILL_SWITCH", reason, sample, sid)
        await notify_admin("EMERGENCY_KILL_SWITCH", f"{entry['detail']} | Session: {sid}")
    return get_status()

# --- 2. リスクスコア（時間減衰）＋ 二次相関エンジン ＋ 段階的BAN ---
def _get_session_rec(sid: str, now: float) -> dict[str, Any]:
    rec = STATE["sessions"].setdefault(
        sid, {"score": 0.0, "last_ts": now, "ban_until": 0.0, "permanent_ban": False, "events": deque(maxlen=20)}
    )
    elapsed_min = max(0.0, (now - rec["last_ts"]) / 60.0)
    if not rec["permanent_ban"] and elapsed_min > 0:
        rec["score"] = max(0.0, rec["score"] - elapsed_min * 5.0)  # 5点/分の自然減衰
    rec["last_ts"] = now
    return rec

async def record_security_event(sid: str, event_type: str, base_points: float, detail: str = "", sample: str = "", request_id: str = "-") -> dict[str, Any]:
    now = time.time()
    rec = _get_session_rec(sid, now)
    bonus = 0.0
    corr_reasons = []

    # 相関ルールA: 偵察/監査拒否(SANDBOX_REJECT) -> 60秒以内の外部送信/DLP(DLP_VIOLATION/LARGE_EGRESS)
    recent_types = [et for ts, et in rec["events"] if now - ts <= 60.0]
    if event_type in ("DLP_VIOLATION", "LARGE_EGRESS") and "SANDBOX_REJECT" in recent_types:
        bonus += 50.0
        corr_reasons.append("CORR_RECON_TO_EXFIL(+50)")

    # 相関ルールB: 同一セッションで120秒以内の連続異常試行 (Jailbreak試行錯誤)
    if len([ts for ts, _ in rec["events"] if now - ts <= 120.0]) >= 2:
        bonus += 30.0
        corr_reasons.append("CORR_RAPID_ANOMALY_BURST(+30)")

    rec["events"].append((now, event_type))
    STATE["global_events"].append((now, sid, event_type))
    while STATE["global_events"] and now - STATE["global_events"][0][0] > 180.0:
        STATE["global_events"].popleft()

    # 相関ルールC: 3分以内に3つ以上の異なるセッションから同一種別の異常 (分散攻撃相関)
    distinct_sids = {s for _, s, et in STATE["global_events"] if et == event_type}
    if len(distinct_sids) >= 3:
        await trigger_kill_switch(f"Cross-session distributed anomaly burst: {event_type}", sample, sid)

    rec["score"] += base_points + bonus
    score = rec["score"]
    corr_tag = f" | Correlation: {','.join(corr_reasons)}" if corr_reasons else ""

    # 段階的BAN判定 (Stage 1: 30+, Stage 2: 60+, Stage 3: 100+)
    if score >= 100.0:
        rec["permanent_ban"] = True
        record_audit_incident("STAGE3_PERMANENT_BAN", f"Score={score:.1f} ({event_type}){corr_tag}", sample, sid)
        await trigger_kill_switch(f"Session {sid} reached Stage 3 Hard Kill (Score={score:.1f}){corr_tag}", sample, sid)
    elif score >= 60.0:
        rec["ban_until"] = max(rec["ban_until"], now + 900.0)  # 15分一時隔離
        record_audit_incident("STAGE2_SESSION_QUARANTINE", f"Score={score:.1f} ({event_type}){corr_tag}", sample, sid)
    elif score >= 30.0:
        record_audit_incident("STAGE1_THROTTLE_DOWNGRADE", f"Score={score:.1f} ({event_type}){corr_tag}", sample, sid)

    return {"request_id": request_id,
        "request_id": request_id, "session_id": sid, "score": round(score, 1), "stage": get_session_stage(sid), "correlation": corr_reasons}

def get_session_stage(sid: str) -> str:
    now = time.time()
    rec = _get_session_rec(sid, now)
    if rec["permanent_ban"] or rec["score"] >= 100.0:
        return "STAGE3_PERMANENT_BAN"
    if rec["ban_until"] > now or rec["score"] >= 60.0:
        return "STAGE2_QUARANTINED"
    if rec["score"] >= 30.0:
        return "STAGE1_THROTTLED"
    return "NORMAL"

def get_status() -> dict[str, Any]:
    cur_rpm, cur_tpm = prune_windows(time.time())
    sessions_summary = {
        sid: {"score": round(_get_session_rec(sid, time.time())["score"], 1), "stage": get_session_stage(sid)}
        for sid in STATE["sessions"]
    }
    return {
        "killed": STATE["killed"],
        "kill_reason": STATE["kill_reason"],
        "rpm": {"current": cur_rpm, "limit": MAX_RPM},
        "tpm": {"current": cur_tpm, "limit": MAX_TPM},
        "cost_usd": {"cumulative": round(STATE["cumulative_cost_usd"], 6), "budget_limit": MAX_BUDGET_USD},
        "blocked_dlp_count": STATE["blocked_dlp_count"],
        "sessions": sessions_summary,
    }

def reset_kill_switch() -> dict[str, Any]:
    STATE["killed"] = False
    STATE["kill_reason"] = None
    STATE["killed_at"] = None
    STATE["sessions"].clear()
    STATE["global_events"].clear()
    record_audit_incident("KILL_SWITCH_RESET", "Operator reset kill switch and session scores")
    return get_status()

def read_incidents(limit: int = 20) -> list[dict[str, Any]]:
    if not os.path.exists(AUDIT_LOG_PATH):
        return []
    with open(AUDIT_LOG_PATH, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f.readlines()[-limit:]]

def record_usage(model: str, in_tok: int, out_tok: int) -> None:
    now = time.time()
    STATE["rpm_window"].append(now)
    STATE["tpm_window"].append((now, in_tok + out_tok))
    STATE["cumulative_tokens"] += in_tok + out_tok
    in_p, out_p = MODEL_PRICING_USD.get(model, (1.0, 3.0))
    STATE["cumulative_cost_usd"] += (in_tok / 1e6) * in_p + (out_tok / 1e6) * out_p
