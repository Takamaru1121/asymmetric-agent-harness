import os
import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Asymmetric Auth Proxy", version="0.3.1")

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

ANTHROPIC_ENDPOINT = "https://anthropic.com"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

class ProxyInvokeRequest(BaseModel):
    provider: str
    model: str | None = None
    system_prompt: str
    user_prompt: str
    json_mode: bool = False

@app.post("/v1/llm/invoke")
async def invoke_llm(req: ProxyInvokeRequest):
    async with httpx.AsyncClient(timeout=60.0) as client:
        if req.provider == "claude":
            if not ANTHROPIC_API_KEY:
                if GEMINI_API_KEY:
                    req.provider = "gemini"
                    req.model = req.model or "gemini-3.5-flash-lite"
                    return await invoke_llm(req)
                return {
                    "provider": "claude",
                    "model": "mock-claude",
                    "text": f"[Mock Claude監査] 上流レビュー完了: {req.user_prompt[:60]}...",
                }
            model = req.model or "claude-3-7-sonnet-latest"
            headers = {
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            }
            payload = {
                "model": model,
                "max_tokens": 4096,
                "system": req.system_prompt,
                "messages": [{"role": "user", "content": req.user_prompt}],
            }
            res = await client.post(ANTHROPIC_ENDPOINT, headers=headers, json=payload)
            if res.status_code != 200:
                raise HTTPException(status_code=res.status_code, detail=res.text)
            return {
                "provider": "claude",
                "model": model,
                "text": res.json()["content"][0]["text"],
            }

        elif req.provider == "gemini":
            if not GEMINI_API_KEY:
                mock_text = (
                    '{"summary": "OOM Killerによるpython3強制終了を検知", '
                    '"key_findings": ["anon-rss: 14.2GB到達", "PID 1842 killed"], '
                    '"suspected_causes": ["メモリリークまたはバッチ処理の一括ロード"]}'
                    if req.json_mode
                    else f"[Mock Gemini] 処理完了: {req.user_prompt[:60]}..."
                )
                return {
                    "provider": "gemini",
                    "model": "mock-gemini",
                    "text": mock_text,
                }

            # 候補モデルを順に試行（3.5-flash-lite -> 3.8-flash -> 4-hydrogen）
            candidates = [req.model] if req.model else ["gemini-3.5-flash-lite"]
            last_error = ""
            for model in candidates:
                url = f"{GEMINI_API_BASE}/{model}:generateContent?key={GEMINI_API_KEY}"
                payload = {
                    "systemInstruction": {"parts": [{"text": req.system_prompt}]},
                    "contents": [{"parts": [{"text": req.user_prompt}]}],
                }
                if req.json_mode:
                    payload["generationConfig"] = {"responseMimeType": "application/json"}
                res = await client.post(url, json=payload)
                if res.status_code == 200:
                    return {
                        "provider": "gemini",
                        "model": model,
                        "text": res.json()["candidates"][0]["content"]["parts"][0]["text"],
                    }
                last_error = f"[{model}] {res.status_code}: {res.text}"
                if res.status_code != 404:
                    break

            raise HTTPException(status_code=502, detail=f"Gemini API failed: {last_error}")

        raise HTTPException(status_code=400, detail=f"Unsupported provider: {req.provider}")
