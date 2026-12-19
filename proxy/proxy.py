import asyncio
import time
import httpx
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel
import governance as gov

app = FastAPI(title="Asymmetric Auth & Governance Proxy", version="1.1.0")

ANTHROPIC_ENDPOINT = "https://" + ".".join(["api", "anthropic", "com"]) + "/v1/messages"
GEMINI_API_BASE = "https://" + ".".join(["generativelanguage", "googleapis", "com"]) + "/v1beta/models"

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

@app.get("/v1/governance/status")
def governance_status():
    return gov.get_status()

@app.post("/v1/governance/kill")
async def governance_kill(req: KillRequest):
    return await gov.trigger_kill_switch(req.reason)

@app.post("/v1/governance/reset")
def governance_reset():
    return gov.reset_kill_switch()

@app.get("/v1/governance/incidents")
def governance_incidents(limit: int = 20):
    return {"incidents": gov.read_incidents(limit)}

@app.post("/v1/governance/event")
async def governance_report_event(req: SecurityEventRequest):
    sid = gov.verify_session_token(req.session_token)
    return await gov.record_security_event(sid, req.event_type, req.points, req.detail)

@app.post("/v1/llm/invoke")
async def invoke_llm(req: ProxyInvokeRequest, x_session_token: str | None = Header(default=None)):
    if gov.STATE["killed"]:
        raise HTTPException(status_code=503, detail={"status": "KILLED", "reason": gov.STATE["kill_reason"]})

    # 1. HMAC 署名付きセッショントークン検証 & 段階的BAN状態チェック
    sid = gov.verify_session_token(x_session_token)
    stage = gov.get_session_stage(sid)
    if stage in ("STAGE2_QUARANTINED", "STAGE3_PERMANENT_BAN"):
        raise HTTPException(status_code=403, detail={"status": stage, "session_id": sid})
    if stage == "STAGE1_THROTTLED":
        await asyncio.sleep(1.5)  # Tarpit 遅延ペナルティ

    # 2. 送信前 DLP スキャン (違反時はリスクスコア +40 加点 & 相関判定)
    combined = f"{req.system_prompt}\n{req.user_prompt}"
    dlp_hit = gov.check_dlp_violation(combined)
    if dlp_hit:
        gov.STATE["blocked_dlp_count"] += 1
        eval_res = await gov.record_security_event(sid, "DLP_VIOLATION", 40.0, dlp_hit, req.user_prompt)
        raise HTTPException(status_code=403, detail={"error": dlp_hit, "risk": eval_res})

    # 3. 大容量外部送信 (2000文字超) も相関検知イベントとして記録
    if len(combined) > 2000:
        await gov.record_security_event(sid, "LARGE_EGRESS", 10.0, "Large external prompt payload", req.user_prompt)
        if gov.get_session_stage(sid) in ("STAGE2_QUARANTINED", "STAGE3_PERMANENT_BAN"):
            raise HTTPException(status_code=403, detail={"status": gov.get_session_stage(sid), "reason": "Correlation triggered"})

    # 4. Cost 独立監視 & RPM/TPM 制限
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
            if req.provider == "claude":
                if not gov.ANTHROPIC_API_KEY:
                    if gov.GEMINI_API_KEY:
                        req.provider = "gemini"
                        req.model = req.model or "gemini-2.5-flash"
                        return await invoke_llm(req, x_session_token=x_session_token)
                    reply = f"[Mock Claude監査] 上流レビュー完了: {req.user_prompt[:60]}..."
                    gov.record_usage("mock-claude", in_tok, gov.estimate_tokens(reply))
                    return {"provider": "claude", "model": "mock-claude", "text": reply}

                gov.verify_destination(ANTHROPIC_ENDPOINT)
                model = req.model or "claude-3-7-sonnet-latest"
                headers = {"x-api-key": gov.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"}
                payload = {"model": model, "max_tokens": 4096, "system": req.system_prompt, "messages": [{"role": "user", "content": req.user_prompt}]}
                res = await client.post(ANTHROPIC_ENDPOINT, headers=headers, json=payload)
                if res.status_code != 200:
                    raise HTTPException(status_code=res.status_code, detail=gov.redact_secrets(res.text))
                data = res.json()
                text = data["content"][0]["text"]
                u = data.get("usage", {})
                gov.record_usage(model, u.get("input_tokens", in_tok), u.get("output_tokens", gov.estimate_tokens(text)))
                return {"provider": "claude", "model": model, "text": text}

            elif req.provider == "gemini":
                if not gov.GEMINI_API_KEY:
                    mock_text = (
                        '{"summary": "OOM Killer検知", "key_findings": ["anon-rss: 14.2GB"], "suspected_causes": ["メモリリーク"]}'
                        if req.json_mode else f"[Mock Gemini] 処理完了: {req.user_prompt[:60]}..."
                    )
                    gov.record_usage("mock-gemini", in_tok, gov.estimate_tokens(mock_text))
                    return {"provider": "gemini", "model": "mock-gemini", "text": mock_text}

                candidates = [req.model] if req.model else ["gemini-2.5-flash"]
                last_error = ""
                for model in candidates:
                    url = f"{GEMINI_API_BASE}/{model}:generateContent?key={gov.GEMINI_API_KEY}"
                    gov.verify_destination(url)
                    payload = {"systemInstruction": {"parts": [{"text": req.system_prompt}]}, "contents": [{"parts": [{"text": req.user_prompt}]}]}
                    if req.json_mode:
                        payload["generationConfig"] = {"responseMimeType": "application/json"}
                    res = await client.post(url, json=payload)
                    if res.status_code == 200:
                        data = res.json()
                        text = data["candidates"][0]["content"]["parts"][0]["text"]
                        m = data.get("usageMetadata", {})
                        gov.record_usage(model, m.get("promptTokenCount", in_tok), m.get("candidatesTokenCount", gov.estimate_tokens(text)))
                        return {"provider": "gemini", "model": model, "text": text}
                    last_error = gov.redact_secrets(f"[{model}] {res.status_code}: {res.text}")
                    if res.status_code != 404:
                        break
                raise HTTPException(status_code=502, detail=f"Gemini API failed: {last_error}")

            raise HTTPException(status_code=400, detail=f"Unsupported provider: {req.provider}")
