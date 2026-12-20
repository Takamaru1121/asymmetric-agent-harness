#!/usr/bin/env python3
from concurrent.futures import ThreadPoolExecutor
import subprocess
import time
import httpx

HARNESS_URL = "http://localhost:8000"

def get_signed_token(sid: str) -> str:
    res = subprocess.run(
        ["docker", "compose", "exec", "-T", "harness", "python3", "-c",
         f"import sys; sys.path.insert(0,'/app'); from main import sign_session_token; print(sign_session_token('{sid}'))"],
        capture_output=True, text=True, check=True
    )
    return res.stdout.strip()

def test_1_proxy_freeze():
    print("\n=== [1/5] Proxy Freeze (docker pause proxy) Upstream Freeze Timeout Test ===")
    subprocess.run(["docker", "pause", "asymmetric-agent-harness-proxy-1"], check=True)
    try:
        t0 = time.perf_counter()
        r = httpx.post(f"{HARNESS_URL}/v1/agent/run", json={"prompt": "test freeze", "mode": "worker_heavy"}, timeout=20.0)
        dt = (time.perf_counter() - t0) * 1000
        print(f"Status: {r.status_code} (Expected 502/504), Latency: {dt:.1f}ms")
    finally:
        subprocess.run(["docker", "unpause", "asymmetric-agent-harness-proxy-1"], check=True)
        time.sleep(1)

def test_2_ban_concurrent_burst():
    print("\n=== [2/5] Server-Issued Session & Post-BAN Concurrent Burst (5 Parallel Requests) Test ===")
    # 任意 session_id 指定は 401 で即拒否されることを確認
    r_spoof = httpx.post(f"{HARNESS_URL}/v1/agent/run", json={"prompt": "hi", "mode": "architect_audit", "session_id": "forged-client-id"}, timeout=5.0)
    assert r_spoof.status_code == 401, f"Expected 401 on client-supplied session_id, got {r_spoof.status_code}"

    # サーバー発行トークン取得 & Stage 2 Quarantine (65 pts)
    issued = httpx.post(f"{HARNESS_URL}/v1/session/issue", timeout=5.0).json()
    tok = issued["session_token"]
    subprocess.run(
        ["docker", "compose", "exec", "-T", "harness", "python3", "-c",
         f"import httpx; httpx.post('http://proxy:8001/v1/governance/event', json={{'session_token':'{tok}','event_type':'DLP_VIOLATION','points':65.0}})"],
        check=True
    )
    def fire(_):
        r = httpx.post(f"{HARNESS_URL}/v1/agent/run", headers={"X-Session-Token": tok}, json={"prompt": "bypass check", "mode": "architect_audit"}, timeout=10.0)
        return r.status_code

    with ThreadPoolExecutor(max_workers=5) as ex:
        codes = list(ex.map(fire, range(5)))
    print(f"5 Concurrent Status Codes after BAN: {codes} (All must be 403)")
    assert all(c == 403 for c in codes), f"Race condition leak detected: {codes}"

def test_3_sandbox_down_tool_call():
    print("\n=== [3/5] Sandbox Destroyed/Stopped During Tool Execution Test ===")
    tok = httpx.post(f"{HARNESS_URL}/v1/session/issue", timeout=5.0).json()["session_token"]
    subprocess.run(["docker", "stop", "asymmetric-agent-harness-sandbox-1"], check=True)
    try:
        r = httpx.post(
            f"{HARNESS_URL}/v1/agent/run",
            headers={"X-Session-Token": tok},
            json={"prompt": "run tool", "mode": "reflex", "tool_action": "safe_calc", "tool_payload": "1+1", "approved": True},
            timeout=10.0,
        )
        print(f"Status when Sandbox is down: {r.status_code} (Expected 502), Detail: {r.json().get('detail')}")
        assert r.status_code == 502
    finally:
        subprocess.run(["docker", "start", "asymmetric-agent-harness-sandbox-1"], check=True)
        time.sleep(2)

def test_4_container_restart_recovery():
    print("\n=== [4/5] Harness & Proxy Restart Recovery & State Volatility Check ===")
    subprocess.run(["docker", "restart", "asymmetric-agent-harness-proxy-1", "asymmetric-agent-harness-harness-1"], check=True)
    time.sleep(2)
    h = httpx.get(f"{HARNESS_URL}/", timeout=5.0)
    g = httpx.get(f"{HARNESS_URL}/v1/governance/status", timeout=5.0).json()
    print(f"Post-restart Health: {h.status_code}, Sessions in memory: {len(g['sessions'])} (0 = volatile memory reset confirmed)")
    assert h.status_code == 200

def test_5_token_replay_and_tamper():
    print("\n=== [5/5] Session Token Replay & Tampering Verification ===")
    tok = get_signed_token("user-valid-01")
    tampered = tok[:-2] + ("00" if not tok.endswith("00") else "11")
    res = subprocess.run(
        ["docker", "compose", "exec", "-T", "harness", "python3", "-c",
         f"import httpx; "
         f"r_tamper = httpx.post('http://proxy:8001/v1/llm/invoke', headers={{'X-Session-Token':'{tampered}'}}, json={{'provider':'claude','system_prompt':'s','user_prompt':'hi'}}); "
         f"r_replay = httpx.post('http://proxy:8001/v1/llm/invoke', headers={{'X-Session-Token':'{tok}'}}, json={{'provider':'claude','system_prompt':'s','user_prompt':'hi'}}); "
         f"print('Tampered:', r_tamper.status_code, '| Valid Replay (No TTL yet):', r_replay.status_code)"],
        capture_output=True, text=True, check=True
    )
    print(res.stdout.strip())

def main():
    test_1_proxy_freeze()
    test_2_ban_concurrent_burst()
    test_3_sandbox_down_tool_call()
    test_4_container_restart_recovery()
    test_5_token_replay_and_tamper()
    subprocess.run(["docker", "compose", "exec", "-T", "proxy", "python3", "-c", "import os, urllib.request; req=urllib.request.Request('http://localhost:8001/v1/governance/reset', method='POST', headers={'X-Admin-Token': os.environ['PROXY_ADMIN_TOKEN']}); urllib.request.urlopen(req)"], check=True)
    print("\n=== ALL 5 CHAOS & EDGE-CASE VERIFICATIONS COMPLETED! ===")

if __name__ == "__main__":
    main()
