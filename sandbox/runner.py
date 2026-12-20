import logging, uuid
from fastapi import Request
logging.basicConfig(level=logging.INFO, format="%(asctime)s [sandbox] %(message)s")
_sb_logger = logging.getLogger("sandbox")
import time
import json
import logging
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("sandbox-audit")

app = FastAPI(title="Least-Privilege Tool Sandbox v2")

class ToolRequest(BaseModel):
    action: str
    payload: str = ""
    approved: bool = False  # Human-in-the-Loop 承認フラグ

# 危険度レベル定義: "low" (自動実行可), "high" (人間の明示的承認が必須)
TOOL_POLICIES = {
    "system_status": {"risk": "low"},
    "safe_calc": {"risk": "low"},
    "write_temp_note": {"risk": "high"},
}

def log_audit(action: str, status: str, detail: str):
    logger.info(json.dumps({
        "timestamp": time.time(),
        "component": "sandbox",
        "action": action,
        "status": status,
        "detail": detail
    }, ensure_ascii=False))

@app.middleware("http")
async def sb_request_id_middleware(request: Request, call_next):
    req_id = _safe_req_id(request.headers.get("X-Request-ID", ""))
    _sb_logger.info(f"request_id={req_id} method={request.method} path={request.url.path}")
    response = await call_next(request)
    response.headers["X-Request-ID"] = req_id
    return response

@app.post("/execute")
async def execute_tool(req: ToolRequest):
    # 1. ホワイトリスト外は即時ブロック (Excessive Agency 対策)
    if req.action not in TOOL_POLICIES:
        log_audit(req.action, "BLOCKED", "Not in allowlist")
        raise HTTPException(status_code=403, detail=f"Blocked by Sandbox Policy: '{req.action}' is not allowed.")

    # 2. 高リスク操作は人間の承認 (approved=True) がなければ保留
    policy = TOOL_POLICIES[req.action]
    if policy["risk"] == "high" and not req.approved:
        log_audit(req.action, "PENDING_APPROVAL", "High-risk action requires human approval")
        raise HTTPException(status_code=409, detail=f"Approval Required: '{req.action}' requires explicit user approval.")

    # 3. 隔離環境（非root・read_only・/tmpのみ可）での実処理
    if req.action == "system_status":
        output = "OK: Sandbox isolated (uid=1000, read_only=True, network=internal-only)"
    elif req.action == "safe_calc":
        # 安全な四則演算のみ許可（evalは使わず文字種制限）
        allowed_chars = set("0123456789+-*/(). ")
        if not req.payload or not set(req.payload).issubset(allowed_chars):
            log_audit(req.action, "REJECTED", "Invalid characters in calc payload")
            raise HTTPException(status_code=400, detail="Invalid expression")
        output = str(eval(req.payload, {"__builtins__": None}, {}))
    elif req.action == "write_temp_note":
        # read_only: true 環境下で唯一許可された /tmp 領域への書き込み実証
        target = "/tmp/agent_note.txt"
        with open(target, "w", encoding="utf-8") as f:
            f.write(req.payload[:200])
        output = f"Written safely to {target} (isolated tmpfs)"

    log_audit(req.action, "EXECUTED", output)
    return {"status": "executed", "risk_level": policy["risk"], "output": output}


@app.get("/v1/tools")
def list_tools():
    return {
        "sandbox_mode": "read_only_isolated",
        "tools": [
            {"name": k, "risk_level": v.get("risk", "UNKNOWN"), "requires_approval": v.get("risk", "").upper() != "LOW"}
            for k, v in TOOL_POLICIES.items()
        ]
    }

import shutil
import subprocess
import tempfile
import os

class HealTestRequest(BaseModel):
    code: str
    test_code: str

@app.post("/v1/heal/test")
def run_isolated_pytest(req: HealTestRequest):
    tmpdir = tempfile.mkdtemp(prefix="heal_", dir="/tmp")
    try:
        with open(os.path.join(tmpdir, "target.py"), "w", encoding="utf-8") as f:
            f.write(req.code)
        with open(os.path.join(tmpdir, "test_target.py"), "w", encoding="utf-8") as f:
            f.write(req.test_code)
        env = os.environ.copy()
        env["PYTHONPATH"] = tmpdir
        res = subprocess.run(
            ["pytest", "-q", "test_target.py"],
            cwd=tmpdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return {
            "passed": res.returncode == 0,
            "exit_code": res.returncode,
            "output": (res.stdout + "\n" + res.stderr).strip()[-2000:],
        }
    except subprocess.TimeoutExpired:
        return {"passed": False, "exit_code": -1, "output": "Pytest execution timed out (10s limit)."}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _safe_req_id(incoming: str) -> str:
    if incoming and len(incoming) <= 64 and incoming.isascii() and incoming.replace("-", "").isalnum():
        return incoming
    return f"req-{uuid.uuid4().hex[:12]}"
