import os
from fastapi import FastAPI
from pydantic import BaseModel

app = FastAPI(title="Secret Isolation Proxy")

# APIキーはproxyコンテナのみが保持し、harness側には一切公開しない
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")

class LLMRequest(BaseModel):
    prompt: str
    provider: str = "cloud-stub"

@app.post("/v1/llm/chat")
async def forward_llm(req: LLMRequest):
    has_key = bool(GEMINI_API_KEY or ANTHROPIC_API_KEY)
    # ここに実際のGemini / Claude API呼び出しプラグインを接続
    return {
        "provider": req.provider,
        "key_isolated": True,
        "key_configured": has_key,
        "reply": f"[Proxy経由・熟慮系応答] 入力『{req.prompt}』を受信（APIキーはプロキシ層で秘匿隔離済み）"
    }
