#!/usr/bin/env python3
import argparse
import asyncio
from collections import Counter
import subprocess
import time
import urllib.request

def get_token(sid: str) -> str:
    res = subprocess.run(
        ["docker", "compose", "exec", "-T", "harness", "python3", "-c",
         f"import sys; sys.path.insert(0,'/app'); from main import sign_session_token; print(sign_session_token('{sid}'))"],
        capture_output=True, text=True, check=True
    )
    return res.stdout.strip()

def run_burst(concurrency: int, timeout_sec: float) -> None:
    tok = get_token(f"burst-{int(time.time())}")
    code = f"""
import asyncio, time, httpx
from collections import Counter

async def main():
    headers = {{"X-Session-Token": "{tok}"}}
    payload = {{"provider": "claude", "system_prompt": "Reply with OK only.", "user_prompt": "hello"}}
    t0 = time.perf_counter()
    async with httpx.AsyncClient(timeout={timeout_sec}) as client:
        tasks = [client.post("http://proxy:8001/v1/llm/invoke", headers=headers, json=payload) for _ in range({concurrency})]
        results = await asyncio.gather(*tasks, return_exceptions=True)
    elapsed = (time.perf_counter() - t0) * 1000
    summary = Counter(r.status_code if isinstance(r, httpx.Response) else type(r).__name__ for r in results)
    print(f"Requests={{len(results)}} | Elapsed={{elapsed:.1f}}ms | Results={{dict(summary)}}")

asyncio.run(main())
"""
    subprocess.run(["docker", "compose", "exec", "-T", "harness", "python3", "-c", code], check=True)
    subprocess.run(["docker", "compose", "exec", "-T", "proxy", "python3", "-c", "import os, urllib.request; req=urllib.request.Request('http://localhost:8001/v1/governance/reset', method='POST', headers={'X-Admin-Token': os.environ['PROXY_ADMIN_TOKEN']}); urllib.request.urlopen(req)"], check=True)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("-n", "--num", type=int, default=30)
    parser.add_argument("-t", "--timeout", type=float, default=15.0)
    args = parser.parse_args()
    run_burst(args.num, args.timeout)
