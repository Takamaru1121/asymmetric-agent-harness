import os
import time
import httpx
from fastapi import FastAPI
from pydantic import BaseModel

app = FastAPI(title="Asymmetric Agent Harness v0.2")

OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://docker.internal")
PROXY_URL = os.getenv("PROXY_URL", "http://proxy:8001")
SANDBOX_URL = os.getenv("SANDBOX_URL", "http://sandbox:8002")

class AgentRequest(BaseModel):
    prompt: str
    mode: str = "auto"  # "reflex" | "deliberate" | "auto"
    tool_action: str | None = None
    tool_payload: str = ""
    approved: bool = False

@app.get("/health")
async def health():
    return {"status": "ok", "version": "0.2.0"}

@app.post("/v1/agent/run")
async def run_agent(req: AgentRequest):
    start = time.time()
    route = "reflex" if (req.mode == "reflex" or (req.mode == "auto" and len(req.prompt) < 30)) else "deliberate"

    async with httpx.AsyncClient(timeout=30.0) as client:
        tool_result = None
        if req.tool_action:
            sb_res = await client.post(
                f"{SANDBOX_URL}/execute",
                json={
                    "action": req.tool_action,
                    "payload": req.tool_payload,
                    "approved": req.approved
                }
            )
            tool_result = {"http_status": sb_res.status_code, **sb_res.json()}

        if route == "reflex":
            res = await client.post(
                f"{OLLAMA_HOST}/api/generate",
                json={"model": "qwen2.5-coder:7b", "prompt": req.prompt, "stream": False}
            )
            reply = res.json().get("response", "")
        else:
            res = await client.post(f"{PROXY_URL}/v1/llm/chat", json={"prompt": req.prompt})
            reply = res.json().get("reply", "")

    latency_ms = round((time.time() - start) * 1000, 1)
    return {
        "route": route,
        "latency_ms": latency_ms,
        "reply": reply,
        "sandbox_result": tool_result
    }
