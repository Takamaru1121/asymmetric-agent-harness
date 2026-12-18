import json
import re
import time
from typing import Any
import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Asymmetric Agent Harness", version="0.3.0")

@app.get("/")
def health_check():
    return {"status": "ok", "service": "asymmetric-agent-harness", "docs": "/docs"}

# --- 内部エンドポイント設定 ---
PROXY_URL = "http://proxy:8001/v1/llm/invoke"
SANDBOX_URL = "http://sandbox:8002/execute"
OLLAMA_URL = "http://" + "host.docker.internal:11434/api/generate"

# --- ルーティング閾値・モデル設定 ---
LOCAL_MODEL = "qwen2.5-coder:7b"
CONTEXT_THRESHOLD_CHARS = 3000
REFLEX_THRESHOLD_CHARS = 300

# --- システムプロンプト定義 ---
PROMPTS = {
    "worker_heavy": (
        "あなたは高速・網羅的な実務ワーカーです。入力データを正確に処理・整形してください。"
    ),
    "architect_audit": (
        "あなたはシニアアーキテクト兼セキュリティ監査役です。論理的かつ厳密に設計・検証を行ってください。"
    ),
    "pipeline_worker": (
        "あなたはログ・コード解析ワーカーです。与えられた大量データから重要な事実、異常箇所、関連設定のみを抽出し、"
        '{"summary": "...", "key_findings": ["..."], "suspected_causes": ["..."]} の純粋なJSON形式のみで出力してください。'
    ),
    "tool_audit": (
        "あなたはセキュリティ監査AIです。実行予定のツール操作とペイロードを検証し、"
        "{\"risk_level\": \"LOW|MEDIUM|HIGH\", \"side_effects\": \"副作用の要約\", \"recommendation\": \"APPROVE|REJECT\"} "
        "の純粋なJSON形式のみで出力してください。"
    ),
    "pipeline_architect": (
        "あなたはシニアSRE・アーキテクトです。下流ワーカーが抽出した構造化レポートをもとに、"
        "根本原因の特定、具体的な修正手順、および実行時のセキュリティリスクを簡潔に提示してください。"
    ),
}


class AgentRunRequest(BaseModel):
    prompt: str
    mode: str = "auto"  # "auto" | "reflex" | "worker_heavy" | "architect_audit" | "pipeline_auto"
    context_data: str = ""
    tool_action: str | None = None
    tool_payload: str | None = None
    approved: bool = False


def decide_route(req: AgentRunRequest) -> str:
    if req.mode != "auto":
        return req.mode
    if len(req.context_data) > CONTEXT_THRESHOLD_CHARS:
        return "pipeline_auto"
    if (len(req.prompt) + len(req.context_data)) < REFLEX_THRESHOLD_CHARS:
        return "reflex"
    return "architect_audit"


def safe_parse_json(raw_text: str) -> dict[str, Any]:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip())
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        return {"raw_summary": raw_text}


async def call_proxy(
    client: httpx.AsyncClient,
    provider: str,
    system_prompt: str,
    user_prompt: str,
    json_mode: bool = False,
) -> str:
    try:
        res = await client.post(
            PROXY_URL,
            json={
                "provider": provider,
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "json_mode": json_mode,
            },
        )
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Proxy connection failed: {e}")

    if res.status_code != 200:
        raise HTTPException(status_code=res.status_code, detail=res.text)
    return res.json()["text"]


async def audit_tool_action(
    client: httpx.AsyncClient, action: str, payload: str
) -> dict[str, Any]:
    raw = await call_proxy(
        client,
        "claude",
        PROMPTS["tool_audit"],
        f"ツール名: {action}\nペイロード: {payload}",
        json_mode=True,
    )
    return safe_parse_json(raw)

async def execute_sandbox(
    client: httpx.AsyncClient, action: str, payload: str, approved: bool
) -> dict[str, Any]:
    try:
        sb = await client.post(
            SANDBOX_URL,
            json={"action": action, "payload": payload, "approved": approved},
        )
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Sandbox connection failed: {e}")

    if sb.status_code != 200:
        raise HTTPException(status_code=sb.status_code, detail=sb.json())
    return sb.json()


@app.post("/v1/agent/run")
async def run_agent(req: AgentRunRequest):
    start = time.perf_counter()
    route = decide_route(req)
    sandbox_res = None
    intermediate = None

    async with httpx.AsyncClient(timeout=90.0) as client:
        if req.tool_action:
            audit_report = await audit_tool_action(
                client, req.tool_action, req.tool_payload or ""
            )
            if not req.approved:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "status": "PENDING_APPROVAL",
                        "message": "Pre-execution security audit completed. Set approved=true to execute.",
                        "audit_report": audit_report,
                    },
                )
            sandbox_res = await execute_sandbox(
                client, req.tool_action, req.tool_payload or "", req.approved
            )
            sandbox_res["audit_report"] = audit_report

        if route == "reflex":
            try:
                res = await client.post(
                    OLLAMA_URL,
                    json={"model": LOCAL_MODEL, "prompt": req.prompt, "stream": False},
                )
                res.raise_for_status()
                reply = res.json().get("response", "")
            except Exception as e:
                raise HTTPException(status_code=502, detail=f"Local Ollama failed: {e}")

        elif route == "worker_heavy":
            reply = await call_proxy(
                client,
                "gemini",
                PROMPTS["worker_heavy"],
                f"指示:\n{req.prompt}\n\n対象データ:\n{req.context_data}",
            )

        elif route == "architect_audit":
            reply = await call_proxy(
                client,
                "claude",
                PROMPTS["architect_audit"],
                f"指示:\n{req.prompt}\n\n補足情報:\n{req.context_data}",
            )

        elif route == "pipeline_auto":
            compressed_raw = await call_proxy(
                client,
                "gemini",
                PROMPTS["pipeline_worker"],
                f"目的: {req.prompt}\n\n生データ:\n{req.context_data}",
                json_mode=True,
            )
            intermediate = safe_parse_json(compressed_raw)
            reply = await call_proxy(
                client,
                "claude",
                PROMPTS["pipeline_architect"],
                f"元の依頼: {req.prompt}\n\n下流ワーカーからの抽出JSON:\n{compressed_raw}",
            )

        else:
            raise HTTPException(status_code=400, detail=f"Unknown route: {route}")

    latency_ms = round((time.perf_counter() - start) * 1000, 1)
    return {
        "route": route,
        "latency_ms": latency_ms,
        "intermediate_compression": intermediate,
        "reply": reply,
        "sandbox_result": sandbox_res,
    }
