import asyncio
from collections import deque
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

ALLOWED_HOSTS = {"anthropic.com", "googleapis.com"}
MAX_CONCURRENCY = int(os.getenv("PROXY_MAX_CONCURRENCY", "4"))
MAX_RPM = int(os.getenv("PROXY_MAX_RPM", "30"))
MAX_TPM = int(os.getenv("PROXY_MAX_TPM", "100000"))
MAX_BUDGET_USD = float(os.getenv("PROXY_MAX_BUDGET_USD", "5.0"))

MODEL_PRICING_USD = {
    "claude-3-7-sonnet-latest": (3.00, 15.00),
    "gemini-2.5-flash": (0.075, 0.30),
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
}

SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9\-_]{10,}"),
    re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
    re.compile(r"ghp_[0-9A-Za-z]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)(api_key|secret|password|token)\s*[:=]\s*['\"]?[A-Za-z0-9\-_]{12,}['\"]?"),
]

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
    host = urlparse(url).hostname
    if host not in ALLOWED_HOSTS:
        raise HTTPException(status_code=403, detail=f"Destination blocked: {host}")

def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 3)

def prune_windows(now: float) -> tuple[int, int]:
    while STATE["rpm_window"] and now - STATE["rpm_window"][0] > 60.0:
        STATE["rpm_window"].popleft()
    while STATE["tpm_window"] and now - STATE["tpm_window"][0][0] > 60.0:
        STATE["tpm_window"].popleft()
    return len(STATE["rpm_window"]), sum(t for _, t in STATE["tpm_window"])

async def notify_admin(event_type: str, summary: str) -> None:
    if not ALERT_WEBHOOK_URL:
        return
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.post(ALERT_WEBHOOK_URL, json={"content": f"[Alert] {event_type}: {summary}"})
    except Exception:
        pass

def record_audit_incident(event_type: str, detail: str, sample: str = "") -> dict[str, Any]:
    entry = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "event_type": event_type,
        "detail": redact_secrets(detail),
        "sanitized_preview": redact_secrets(sample[:200]),
        "cumulative_cost_usd": round(STATE["cumulative_cost_usd"], 6),
        "cumulative_tokens": STATE["cumulative_tokens"],
    }
    try:
        with open(AUDIT_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return entry

def get_status() -> dict[str, Any]:
    cur_rpm, cur_tpm = prune_windows(time.time())
    return {
        "killed": STATE["killed"],
        "kill_reason": STATE["kill_reason"],
        "killed_at": STATE["killed_at"],
        "rpm": {"current": cur_rpm, "limit": MAX_RPM},
        "tpm": {"current": cur_tpm, "limit": MAX_TPM},
        "cost_usd": {"cumulative": round(STATE["cumulative_cost_usd"], 6), "budget_limit": MAX_BUDGET_USD},
        "concurrency": {"limit": MAX_CONCURRENCY, "available": SEMAPHORE._value},
        "blocked_dlp_count": STATE["blocked_dlp_count"],
        "allowed_destinations": sorted(ALLOWED_HOSTS),
    }

async def trigger_kill_switch(reason: str, sample: str = "") -> dict[str, Any]:
    if not STATE["killed"]:
        STATE["killed"] = True
        STATE["kill_reason"] = redact_secrets(reason)
        STATE["killed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        entry = record_audit_incident("EMERGENCY_KILL_SWITCH", reason, sample)
        await notify_admin("EMERGENCY_KILL_SWITCH", f"{entry['detail']} | Cost: ${entry['cumulative_cost_usd']}")
    return get_status()

def reset_kill_switch() -> dict[str, Any]:
    STATE["killed"] = False
    STATE["kill_reason"] = None
    STATE["killed_at"] = None
    record_audit_incident("KILL_SWITCH_RESET", "Operator reset kill switch")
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
