from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Least-Privilege Tool Sandbox")

ALLOWED_ACTIONS = {
    "system_status": lambda: "OK: Sandbox isolated (non-root, read-only, no-internet)",
    "echo_safe": lambda: "Safe action executed inside isolated container"
}

class ToolRequest(BaseModel):
    action: str

@app.post("/execute")
async def execute_tool(req: ToolRequest):
    # ホワイトリスト外のコマンドは即時ブロック（Excessive Agency対策）
    if req.action not in ALLOWED_ACTIONS:
        raise HTTPException(status_code=403, detail=f"Blocked by Sandbox Policy: '{req.action}' is not allowed.")
    return {"status": "executed", "output": ALLOWED_ACTIONS[req.action]()}
