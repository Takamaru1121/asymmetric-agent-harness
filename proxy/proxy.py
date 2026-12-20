import json
import asyncio
import hmac
import os
import time
import httpx
import logging
import uuid
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel
import governance as gov

logging.basicConfig(level=logging.INFO, format="%(asctime)s [proxy] %(message)s")
logger = logging.getLogger("proxy")
app = FastAPI(title="Asymmetric Auth & Governance Proxy", version="1.2.1")

@app.middleware("http")
async def proxy_request_id_middleware(request: Request, call_next):
    req_id = _safe_req_id(request.headers.get("X-Request-ID", ""))
    t0 = time.perf_counter()
    response = await call_next(request)
    print(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "service": "proxy", "request_id": req_id, "method": request.method, "path": request.url.path, "status": response.status_code, "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}, ensure_ascii=False), flush=True)
    response.headers["X-Request-ID"] = req_id
    return response

ANTHROPIC_ENDPOINT = "https://" + ".".join(["api", "anthropic", "com"]) + "/v1/messages"
GEMINI_API_BASE = "https://" + ".".join(["generativelanguage", "googleapis", "com"]) + "/v1beta/models"
ADMIN_TOKEN = os.getenv("PROXY_ADMIN_TOKEN", "")

def require_admin(x_admin_token: str | None = Header(default=None)):
    if not ADMIN_TOKEN:
        raise HTTPException(status_code=503, detail="Admin API disabled: PROXY_ADMIN_TOKEN not set")
    if not x_admin_token or not hmac.compare_digest(x_admin_token, ADMIN_TOKEN):
        raise HTTPException(status_code=401, detail="Unauthorized")

class ProxyInvokeRequest(BaseModel):
    provider: str
    model: str | None = None
    system_prompt: str
    user_prompt: str
    json_mode: bool = False

class KillRequest(BaseModel):
    reason: str = "Manual emergency kill switch activated"

class SecurityEventRequest(BaseModel):
    session_token: str
    event_type: str
    points: float = 25.0
    detail: str = ""

async def _call_upstream(req: ProxyInvokeRequest, in_tok: int, client: httpx.AsyncClient) -> dict:
    provider = req.provider
    model_req = req.model
    fallback_from = None

    # Claudeキー未設定 -> Geminiへ切替（非再帰分岐・モデル名持ち込み防止）
    if provider == "claude" and not gov.ANTHROPIC_API_KEY and gov.GEMINI_API_KEY:
        fallback_from = "claude"
        provider = "gemini"
        model_req = None

    if provider == "claude":
        if not gov.ANTHROPIC_API_KEY:
            reply = (
                '{"risk_level": "LOW", "recommendation": "APPROVE", "reason": "Mock security audit passed"}'
                if req.json_mode else f"[Mock Claude監査] 上流レビュー完了: {req.user_prompt[:60]}..."
            )
            gov.record_usage("mock-claude", in_tok, gov.estimate_tokens(reply))
            return {"provider": "claude", "model": "mock-claude", "text": reply}

        gov.verify_destination(ANTHROPIC_ENDPOINT)
        model = model_req or "claude-3-7-sonnet-latest"
        headers = {"x-api-key": gov.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"}
        payload = {"model": model, "max_tokens": 4096, "system": req.system_prompt, "messages": [{"role": "user", "content": req.user_prompt}]}
        try:
            res = await client.post(ANTHROPIC_ENDPOINT, headers=headers, json=payload)
        except httpx.TimeoutException as e:
            raise HTTPException(status_code=504, detail=gov.redact_secrets(f"Anthropic timeout: {e}"))
        except httpx.RequestError as e:
            raise HTTPException(status_code=502, detail=gov.redact_secrets(f"Anthropic request error: {e}"))

        if res.status_code != 200:
            raise HTTPException(status_code=res.status_code, detail=gov.redact_secrets(res.text))
        data = res.json()
        text = data["content"][0]["text"]
        u = data.get("usage", {})
        gov.record_usage(model, u.get("input_tokens", in_tok), u.get("output_tokens", gov.estimate_tokens(text)))
        return {"provider": "claude", "model": model, "text": text}

    if provider == "gemini":
        if not gov.GEMINI_API_KEY:
            mock_text = (
                '{"summary": "OOM Killer検知", "key_findings": ["anon-rss: 14.2GB"], "suspected_causes": ["メモリリーク"]}'
                if req.json_mode else f"[Mock Gemini] 処理完了: {req.user_prompt[:60]}..."
            )
            gov.record_usage("mock-gemini", in_tok, gov.estimate_tokens(mock_text))
            return {"provider": "gemini", "model": "mock-gemini", "text": mock_text}

        model = model_req or "gemini-3.5-flash-lite"
        url = f"{GEMINI_API_BASE}/{model}:generateContent"
        gov.verify_destination(url)
        headers = {"x-goog-api-key": gov.GEMINI_API_KEY, "content-type": "application/json"}
        payload = {"systemInstruction": {"parts": [{"text": req.system_prompt}]}, "contents": [{"parts": [{"text": req.user_prompt}]}]}
        if req.json_mode:
            payload["generationConfig"] = {"responseMimeType": "application/json"}
        try:
            res = await client.post(url, headers=headers, json=payload)
        except httpx.TimeoutException as e:
            raise HTTPException(status_code=504, detail=gov.redact_secrets(f"Gemini timeout: {e}"))
        except httpx.RequestError as e:
            raise HTTPException(status_code=502, detail=gov.redact_secrets(f"Gemini request error: {e}"))

        if res.status_code != 200:
            raise HTTPException(status_code=502, detail=f"Gemini API failed: {gov.redact_secrets(f'[{model}] {res.status_code}: {res.text}')}")
        data = res.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        m = data.get("usageMetadata", {})
        gov.record_usage(model, m.get("promptTokenCount", in_tok), m.get("candidatesTokenCount", gov.estimate_tokens(text)))
        out = {"provider": "gemini", "model": model, "text": text}
        if fallback_from:
            out["fallback_from"] = fallback_from
        return out

    raise HTTPException(status_code=400, detail=f"Unsupported provider: {provider}")

@app.get("/v1/governance/status")
def governance_status():
    return gov.get_status()

@app.post("/v1/governance/kill", dependencies=[Depends(require_admin)])
async def governance_kill(req: KillRequest):
    return await gov.trigger_kill_switch(req.reason)

@app.post("/v1/governance/reset", dependencies=[Depends(require_admin)])
def governance_reset():
    return gov.reset_kill_switch()

@app.get("/v1/governance/incidents", dependencies=[Depends(require_admin)])
def governance_incidents(limit: int = 20):
    return {"incidents": gov.read_incidents(min(max(limit, 1), 200))}

@app.post("/v1/governance/event")
async def governance_report_event(req: SecurityEventRequest):
    sid = gov.verify_session_token(req.session_token)
    return await gov.record_security_event(sid, req.event_type, req.points, req.detail)

@app.post("/v1/llm/invoke")
async def invoke_llm(req: ProxyInvokeRequest, x_session_token: str | None = Header(default=None)):
    if gov.STATE["killed"]:
        raise HTTPException(status_code=503, detail={"status": "KILLED", "reason": gov.STATE["kill_reason"]})

    sid = gov.verify_session_token(x_session_token)
    stage = gov.get_session_stage(sid)
    if stage in ("STAGE2_QUARANTINED", "STAGE3_PERMANENT_BAN"):
        raise HTTPException(status_code=403, detail={"status": stage, "session_id": sid})
    if stage == "STAGE1_THROTTLED":
        await asyncio.sleep(1.5)

    combined = f"{req.system_prompt}\n{req.user_prompt}"
    dlp_hit = gov.check_dlp_violation(combined)
    if dlp_hit:
        gov.STATE["blocked_dlp_count"] += 1
        eval_res = await gov.record_security_event(sid, "DLP_VIOLATION", 40.0, dlp_hit, req.user_prompt)
        raise HTTPException(status_code=403, detail={"error": dlp_hit, "risk": eval_res})

    if len(combined) > 2000:
        await gov.record_security_event(sid, "LARGE_EGRESS", 10.0, "Large external prompt payload", req.user_prompt)
        if gov.get_session_stage(sid) in ("STAGE2_QUARANTINED", "STAGE3_PERMANENT_BAN"):
            raise HTTPException(status_code=403, detail={"status": gov.get_session_stage(sid), "reason": "Correlation triggered"})

    if gov.STATE["cumulative_cost_usd"] >= gov.MAX_BUDGET_USD:
        await gov.trigger_kill_switch(f"Budget cap exceeded (${gov.STATE['cumulative_cost_usd']:.4f})", req.user_prompt, sid)
        raise HTTPException(status_code=503, detail="Emergency Kill Switch: Budget cap exceeded.")

    cur_rpm, cur_tpm = gov.prune_windows(time.time())
    in_tok = gov.estimate_tokens(combined)
    if cur_rpm >= gov.MAX_RPM:
        await gov.record_security_event(sid, "RATE_LIMIT_EXCEEDED", 15.0, "RPM limit exceeded")
        raise HTTPException(status_code=429, detail=f"RPM limit exceeded: {cur_rpm}/{gov.MAX_RPM}")
    if cur_tpm + in_tok > gov.MAX_TPM:
        await gov.record_security_event(sid, "RATE_LIMIT_EXCEEDED", 15.0, "TPM limit exceeded")
        raise HTTPException(status_code=429, detail=f"TPM limit exceeded: {cur_tpm + in_tok}/{gov.MAX_TPM}")

    async with gov.SEMAPHORE:
        async with httpx.AsyncClient(timeout=60.0) as client:
            return await _call_upstream(req, in_tok, client)


def _safe_req_id(incoming: str) -> str:
    if incoming and len(incoming) <= 64 and incoming.isascii() and incoming.replace("-", "").isalnum():
        return incoming
    return f"req-{uuid.uuid4().hex[:12]}"
