from collections import deque
import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from typing import Any
import httpx
import logging
import uuid
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

app = FastAPI(title="Asymmetric Agent Harness", version="0.3.0")


from contextvars import ContextVar
CURRENT_REQUEST_ID: ContextVar[str] = ContextVar("CURRENT_REQUEST_ID", default="-")

METRICS: dict[str, Any] = {
    "total_requests": 0,
    "routes": {"reflex": 0, "worker_heavy": 0, "architect_audit": 0, "pipeline_auto": 0},
    "degraded_responses": 0,
    "tool_executions": 0,
    "tool_rejections": 0,
    "status_4xx": 0,
    "status_5xx": 0,
}

def log_json(level: str, event: str, **fields: Any) -> None:
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "service": "harness",
        "level": level,
        "request_id": CURRENT_REQUEST_ID.get(),
        "event": event,
        **fields,
    }
    print(json.dumps(record, ensure_ascii=False), flush=True)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    req_id = _safe_req_id(request.headers.get("X-Request-ID", ""))
    token = CURRENT_REQUEST_ID.set(req_id)
    METRICS["total_requests"] += 1
    t_req = time.perf_counter()
    try:
        response = await call_next(request)
        dur_ms = round((time.perf_counter() - t_req) * 1000, 1)
        if 400 <= response.status_code < 500:
            METRICS["status_4xx"] += 1
        elif response.status_code >= 500:
            METRICS["status_5xx"] += 1
        log_json("INFO", "http_request", method=request.method, path=request.url.path, status=response.status_code, latency_ms=dur_ms)
        response.headers["X-Request-ID"] = req_id
        return response
    finally:
        CURRENT_REQUEST_ID.reset(token)

@app.get("/")
def health_check():
    return {"status": "ok", "service": "asymmetric-agent-harness", "docs": "/docs"}

# --- 内部エンドポイント設定 ---
logging.basicConfig(level=logging.INFO, format="%(asctime)s [harness] %(message)s")
logger = logging.getLogger("harness")

PROXY_URL = "http://proxy:8001/v1/llm/invoke"
_raw_hmac = os.getenv("SESSION_HMAC_SECRET", "")
if not _raw_hmac:
    raise RuntimeError("FATAL: SESSION_HMAC_SECRET must be set (fail-closed)")
SESSION_HMAC_SECRET = _raw_hmac.encode()

def sign_session_token(session_id: str | None) -> str:
    sid = session_id or "guest-anonymous"
    sig = hmac.new(SESSION_HMAC_SECRET, sid.encode(), hashlib.sha256).hexdigest()[:24]
    return f"{sid}.{sig}"

def verify_client_session(token: str | None, legacy_session_id: str | None) -> str:
    if legacy_session_id is not None:
        raise HTTPException(
            status_code=401,
            detail="Client-supplied session_id is forbidden (BAN-evasion protection). Request a signed token via POST /v1/session/issue and pass X-Session-Token."
        )
    if not token:
        return "guest-anonymous"
    if "." not in token:
        raise HTTPException(status_code=401, detail="Malformed X-Session-Token")
    sid, sig = token.rsplit(".", 1)
    expected = hmac.new(SESSION_HMAC_SECRET, sid.encode(), hashlib.sha256).hexdigest()[:24]
    if not hmac.compare_digest(sig, expected) or not sid.startswith("sess-"):
        raise HTTPException(status_code=401, detail="Invalid or forged X-Session-Token")
    return sid
SANDBOX_URL = "http://sandbox:8002/execute"
OLLAMA_URL = "http://" + "host.docker.internal:11434/api/generate"

# --- ルーティング閾値・モデル設定 ---
LOCAL_MODEL = "qwen2.5-coder:7b"
CONTEXT_THRESHOLD_CHARS = 3000
REFLEX_THRESHOLD_CHARS = 300

# --- ルート別タイムアウト制御（ルート別タイムアウト秒数） ---
TIMEOUT_REFLEX_SEC = 15.0
TIMEOUT_WORKER_SEC = 15.0
TIMEOUT_ARCHITECT_SEC = 30.0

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


# --- 軽量インメモリ・セッション管理（直近6メッセージ保持） ---
MAX_HISTORY_TURNS = 6
SESSION_STORE: dict[str, deque[str]] = {}

def build_prompt_with_history(session_id: str | None, current_prompt: str) -> str:
    if not session_id or session_id == "guest-anonymous" or session_id not in SESSION_STORE or not SESSION_STORE[session_id]:
        return current_prompt
    history_text = "\n".join(SESSION_STORE[session_id])
    return f"【これまでの会話履歴】\n{history_text}\n\n【今回の指示】\n{current_prompt}"

def save_session_turn(session_id: str | None, user_msg: str, assistant_msg: str) -> None:
    if not session_id or session_id == "guest-anonymous":
        return
    if session_id not in SESSION_STORE:
        SESSION_STORE[session_id] = deque(maxlen=MAX_HISTORY_TURNS)
    SESSION_STORE[session_id].append(f"User: {user_msg[:500]}")
    SESSION_STORE[session_id].append(f"Assistant: {assistant_msg[:1000]}")

class AgentRunRequest(BaseModel):
    prompt: str
    mode: str = "auto"  # "auto" | "reflex" | "worker_heavy" | "architect_audit" | "pipeline_auto"
    context_data: str = ""
    tool_action: str | None = None
    tool_payload: str | None = None
    approved: bool = False
    session_id: str | None = None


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
    session_id: str | None = None,
) -> str:
    try:
        res = await client.post(
            PROXY_URL,
            headers={"X-Session-Token": sign_session_token(session_id), "X-Request-ID": CURRENT_REQUEST_ID.get()},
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
            headers={"X-Request-ID": CURRENT_REQUEST_ID.get()},
            json={"action": action, "payload": payload, "approved": approved},
        )
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Sandbox connection failed: {e}")

    if sb.status_code != 200:
        raise HTTPException(status_code=sb.status_code, detail=sb.json())
    return sb.json()


@app.get("/v1/agent/tools")
async def get_available_tools():
    async with new_client(5.0) as client:
        try:
            res = await client.get("http://sandbox:8002/v1/tools")
            res.raise_for_status()
            return res.json()
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Sandbox discovery failed: {e}")

ISSUE_WINDOW_SEC = 60
ISSUE_MAX_PER_WINDOW = 10
_issue_log: deque[float] = deque()

def _check_issue_rate() -> None:
    now = time.time()
    while _issue_log and now - _issue_log[0] > ISSUE_WINDOW_SEC:
        _issue_log.popleft()
    if len(_issue_log) >= ISSUE_MAX_PER_WINDOW:
        raise HTTPException(status_code=429, detail="Session issue rate limit exceeded")
    _issue_log.append(now)

@app.post("/v1/session/issue")
def issue_server_session():
    _check_issue_rate()
    sid = f"sess-{secrets.token_hex(12)}"
    return {"session_id": sid, "session_token": sign_session_token(sid)}

@app.post("/v1/agent/run")
async def run_agent(req: AgentRunRequest, x_session_token: str | None = Header(default=None)):
    req.session_id = verify_client_session(x_session_token, req.session_id)
    return await _run_agent_core(req)

async def _run_agent_core(req: AgentRunRequest):
    if req.tool_action and (not req.session_id or req.session_id == "guest-anonymous"):
        raise HTTPException(status_code=403, detail="Tool execution requires a session token (POST /v1/session/issue)")
    start = time.perf_counter()
    route = decide_route(req)
    effective_prompt = build_prompt_with_history(req.session_id, req.prompt)
    sandbox_res = None
    intermediate = None

    async with new_client(90.0) as client:
        if req.tool_action:
            audit_report = await audit_tool_action(
                client, req.tool_action, req.tool_payload or ""
            )
            # フェイルクローズ: 明示的にAPPROVEされた場合だけ通す (approved=trueでもREJECT/HIGHは強制遮断)
            rejected = (
                audit_report.get("recommendation") != "APPROVE"
                or audit_report.get("risk_level") == "HIGH"
            )
            if rejected:
                await client.post(
                    "http://proxy:8001/v1/governance/event",
                    json={
                        "session_token": sign_session_token(req.session_id),
                        "event_type": "SANDBOX_REJECT",
                        "points": 25.0,
                        "detail": str(audit_report)[:500],
                    },
                )
                METRICS["tool_rejections"] += 1
                raise HTTPException(
                    status_code=403,
                    detail={"status": "REJECTED_BY_AUDIT", "audit_report": audit_report},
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

        if route in METRICS["routes"]:
            METRICS["routes"][route] += 1
        degraded = False
        try:
            if route == "reflex":
                try:
                    res = await asyncio.wait_for(
                        client.post(OLLAMA_URL, json={"model": LOCAL_MODEL, "prompt": effective_prompt, "stream": False}),
                        timeout=TIMEOUT_REFLEX_SEC,
                    )
                    res.raise_for_status()
                    reply = res.json().get("response", "")
                except asyncio.TimeoutError:
                    raise HTTPException(status_code=504, detail=f"Upstream Timeout: reflex exceeded {TIMEOUT_REFLEX_SEC}s")
                except Exception as e:
                    log_json("ERROR", "reflex_upstream_error", detail=str(e))
                    raise HTTPException(status_code=502, detail="Local Ollama upstream unavailable")

            elif route == "worker_heavy":
                try:
                    reply = await asyncio.wait_for(
                        call_proxy(client, "gemini", PROMPTS["worker_heavy"], f"指示:\n{effective_prompt}\n\n対象データ:\n{req.context_data}", session_id=req.session_id),
                        timeout=TIMEOUT_WORKER_SEC,
                    )
                except asyncio.TimeoutError:
                    raise HTTPException(status_code=504, detail=f"Upstream Timeout: worker_heavy exceeded {TIMEOUT_WORKER_SEC}s")

            elif route == "architect_audit":
                try:
                    reply = await asyncio.wait_for(
                        call_proxy(client, "claude", PROMPTS["architect_audit"], f"指示:\n{effective_prompt}\n\n補足情報:\n{req.context_data}", session_id=req.session_id),
                        timeout=TIMEOUT_ARCHITECT_SEC,
                    )
                except asyncio.TimeoutError:
                    raise HTTPException(status_code=504, detail=f"Upstream Timeout: architect_audit exceeded {TIMEOUT_ARCHITECT_SEC}s")

            elif route == "pipeline_auto":
                try:
                    compressed_raw = await asyncio.wait_for(
                        call_proxy(client, "gemini", PROMPTS["pipeline_worker"], f"目的: {effective_prompt}\n\n生データ:\n{req.context_data}", json_mode=True, session_id=req.session_id),
                        timeout=TIMEOUT_WORKER_SEC,
                    )
                except asyncio.TimeoutError:
                    raise HTTPException(status_code=504, detail=f"Upstream Timeout: pipeline downstream exceeded {TIMEOUT_WORKER_SEC}s")
                intermediate = safe_parse_json(compressed_raw)
                try:
                    reply = await asyncio.wait_for(
                        call_proxy(client, "claude", PROMPTS["pipeline_architect"], f"元の依頼: {effective_prompt}\n\n下流ワーカーからの抽出JSON:\n{compressed_raw}", session_id=req.session_id),
                        timeout=TIMEOUT_ARCHITECT_SEC,
                    )
                except asyncio.TimeoutError:
                    degraded = True
                    reply = "[Partial Response / 縮退応答] 上流推論がタイムアウトしたため、下流ワーカーによる抽出結果のみを返却します。"

            else:
                raise HTTPException(status_code=400, detail=f"Unknown route: {route}")
        except Exception as llm_err:
            if sandbox_res is not None:
                degraded = True
                err_msg = llm_err.detail if isinstance(llm_err, HTTPException) else str(llm_err)
                log_json("WARN", "post_tool_llm_degraded", detail=str(err_msg))
                reply = "[Degraded] LLM応答の取得に失敗しました（二重実行防止のためツール実行結果を返却します）。"
            else:
                raise

    if degraded:
        METRICS["degraded_responses"] += 1
    if sandbox_res is not None:
        METRICS["tool_executions"] += 1
    if not degraded:
        save_session_turn(req.session_id, req.prompt, reply)
    latency_ms = round((time.perf_counter() - start) * 1000, 1)
    return {
        "route": route,
        "session_id": req.session_id,
        "degraded": degraded,
        "latency_ms": latency_ms,
        "intermediate_compression": intermediate,
        "reply": reply,
        "sandbox_result": sandbox_res,
    }

class HealRequest(BaseModel):
    code: str
    test_code: str
    goal: str = "バグや脆弱性を修正し、すべてのテストをパスさせてください。"
    max_retries: int = 3

@app.post("/v1/agent/heal")
async def heal_code(req: HealRequest, x_session_token: str | None = Header(default=None)):
    if os.getenv("ENABLE_HEAL") != "1":
        raise HTTPException(status_code=404, detail="Endpoint disabled by default (set ENABLE_HEAL=1)")
    sid = verify_client_session(x_session_token, None)
    if sid == "guest-anonymous":
        raise HTTPException(status_code=403, detail="Session token required")
    if len(req.code) > 20_000 or len(req.test_code) > 20_000:
        raise HTTPException(status_code=413, detail="Payload too large")
    start = time.perf_counter()
    current_code = req.code
    last_error = ""
    sys_prompt = "あなたは熟練のソフトウェアエンジニアです。Markdownのコードブロック記号（```）や解説文を一切含めず、修正後の純粋なPythonコードのみを出力してください。"

    async with new_client(60.0) as client:
        for attempt in range(1, min(req.max_retries, 5) + 1):
            err_ctx = f"\n\n【前回のpytest失敗ログ（これを必ず解消すること）】\n{last_error}" if last_error else ""
            user_prompt = f"目標: {req.goal}\n\n【現在のコード (target.py)】\n{current_code}\n\n【テストコード (test_target.py)】\n{req.test_code}{err_ctx}"
            raw_reply = await asyncio.wait_for(
                call_proxy(client, "claude", sys_prompt, user_prompt),
                timeout=TIMEOUT_ARCHITECT_SEC,
            )
            candidate = raw_reply.strip()
            if candidate.startswith("```"):
                lines = candidate.splitlines()
                candidate = "\n".join(lines[1:-1] if lines[-1].startswith("```") else lines[1:])

            test_res = await client.post(
                "http://sandbox:8002/v1/heal/test",
                json={"code": candidate, "test_code": req.test_code},
            )
            result = test_res.json()
            if result.get("passed"):
                return {
                    "status": "healed",
                    "attempts": attempt,
                    "healed_code": candidate,
                    "test_output": result.get("output", ""),
                    "latency_ms": round((time.perf_counter() - start) * 1000, 1),
                }
            current_code = candidate
            last_error = result.get("output", "Unknown test failure")

    raise HTTPException(
        status_code=422,
        detail={"status": "failed", "attempts": req.max_retries, "last_error": last_error},
    )


# --- OpenAI互換エンドポイント（VSCode Continue / Cline 連携用） ---
class OpenAIMessage(BaseModel):
    role: str
    content: Any

class OpenAIChatRequest(BaseModel):
    model: str = "harness-auto"
    messages: list[OpenAIMessage]
    stream: bool = False
    temperature: float | None = None

@app.get("/v1/models")
def list_openai_models():
    now = int(time.time())
    return {
        "object": "list",
        "data": [
            {"id": "harness-auto", "object": "model", "created": now, "owned_by": "asymmetric-harness"},
            {"id": "harness-reflex", "object": "model", "created": now, "owned_by": "asymmetric-harness"},
            {"id": "harness-architect", "object": "model", "created": now, "owned_by": "asymmetric-harness"},
            {"id": "harness-pipeline", "object": "model", "created": now, "owned_by": "asymmetric-harness"},
        ],
    }

@app.post("/v1/chat/completions")
async def openai_chat_completions(req: OpenAIChatRequest, authorization: str | None = Header(default=None)):
    bearer = authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else None
    sid = verify_client_session(bearer, None)
    mode_map = {
        "harness-auto": "auto",
        "harness-reflex": "reflex",
        "harness-architect": "architect_audit",
        "harness-pipeline": "pipeline_auto",
    }
    mode = mode_map.get(req.model, "auto")
    user_msgs = [
        m.content if isinstance(m.content, str) else json.dumps(m.content, ensure_ascii=False)
        for m in req.messages if m.role == "user"
    ]
    sys_msgs = [
        m.content if isinstance(m.content, str) else json.dumps(m.content, ensure_ascii=False)
        for m in req.messages if m.role == "system"
    ]
    latest_prompt = user_msgs[-1] if user_msgs else ""
    context_parts = []
    if sys_msgs:
        context_parts.append("【System Instruction】\n" + "\n".join(sys_msgs))
    if len(user_msgs) > 1:
        context_parts.append("【Prior Context】\n" + "\n".join(user_msgs[:-1]))
    context_data = "\n\n".join(context_parts)

    agent_res = await _run_agent_core(
        AgentRunRequest(prompt=latest_prompt, mode=mode, context_data=context_data, session_id=sid)
    )
    reply_text = agent_res["reply"]
    comp_id = f"chatcmpl-{int(time.time() * 1000)}"
    created = int(time.time())

    if req.stream:
        async def event_stream():
            chunk = {
                "id": comp_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": req.model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": reply_text}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
            done_chunk = {
                "id": comp_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": req.model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
            yield f"data: {json.dumps(done_chunk, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    return {
        "id": comp_id,
        "object": "chat.completion",
        "created": created,
        "model": req.model,
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": reply_text}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


@app.get("/v1/governance/status")
async def proxy_governance_status():
    async with new_client(5.0) as client:
        return (await client.get("http://proxy:8001/v1/governance/status")).json()

async def _inject_request_id(request: httpx.Request):
    request.headers["X-Request-ID"] = CURRENT_REQUEST_ID.get()

def new_client(timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, event_hooks={"request": [_inject_request_id]})


def _safe_req_id(incoming: str) -> str:
    if incoming and len(incoming) <= 64 and incoming.isascii() and incoming.replace("-", "").isalnum():
        return incoming
    return f"req-{uuid.uuid4().hex[:12]}"

@app.get("/metrics")
async def get_metrics(format: str = "json"):
    proxy_gov = {}
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            proxy_gov = (await client.get("http://proxy:8001/v1/governance/status")).json()
    except Exception:
        proxy_gov = {}

    cost_val = proxy_gov.get("cost_usd", {}).get("cumulative", 0.0)
    dlp_val = proxy_gov.get("blocked_dlp_count", 0)
    killed_val = 1 if proxy_gov.get("killed") else 0

    if format == "prom":
        from fastapi.responses import PlainTextResponse
        lines = [
            "# HELP harness_requests_total Total HTTP requests handled by harness",
            "# TYPE harness_requests_total counter",
            f"harness_requests_total {METRICS['total_requests']}",
            "# HELP harness_degraded_responses_total Total degraded responses returned",
            "# TYPE harness_degraded_responses_total counter",
            f"harness_degraded_responses_total {METRICS['degraded_responses']}",
            "# HELP harness_tool_executions_total Total sandbox tool executions",
            "# TYPE harness_tool_executions_total counter",
            f"harness_tool_executions_total {METRICS['tool_executions']}",
            "# HELP harness_tool_rejections_total Total audit-rejected tool requests",
            "# TYPE harness_tool_rejections_total counter",
            f"harness_tool_rejections_total {METRICS['tool_rejections']}",
            "# HELP proxy_cumulative_cost_usd Cumulative upstream LLM API cost in USD",
            "# TYPE proxy_cumulative_cost_usd gauge",
            f"proxy_cumulative_cost_usd {cost_val}",
            "# HELP proxy_blocked_dlp_total Total egress DLP blocks",
            "# TYPE proxy_blocked_dlp_total counter",
            f"proxy_blocked_dlp_total {dlp_val}",
            "# HELP proxy_kill_switch_active Emergency kill switch state (1=active, 0=inactive)",
            "# TYPE proxy_kill_switch_active gauge",
            f"proxy_kill_switch_active {killed_val}",
        ]
        nl = chr(10)
        return PlainTextResponse(nl.join(lines) + nl)

    return {
        "harness": METRICS,
        "proxy": {
            "cumulative_cost_usd": cost_val,
            "blocked_dlp_total": dlp_val,
            "kill_switch_active": killed_val,
        },
    }
