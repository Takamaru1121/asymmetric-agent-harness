#!/usr/bin/env python3
import argparse
import json
import sys
import urllib.request

API_URL = "http://localhost:8000/v1/agent/run"

def main():
    parser = argparse.ArgumentParser(description="Asymmetric Agent Harness CLI")
    parser.add_argument("prompt", help="指示文")
    parser.add_argument("-f", "--file", help="読み込むログ・テキストファイルのパス")
    parser.add_argument("-m", "--mode", default="auto", choices=["auto", "reflex", "worker_heavy", "architect_audit", "pipeline_auto"], help="ルーティングモード")
    parser.add_argument("-s", "--session", default=None, help="セッションID（指定すると会話履歴を保持）")
    args = parser.parse_args()

    context_data = ""
    if args.file:
        with open(args.file, "r", encoding="utf-8", errors="replace") as f:
            context_data = f.read()
    elif not sys.stdin.isatty():
        context_data = sys.stdin.read()

    payload = json.dumps({
        "prompt": args.prompt,
        "mode": args.mode,
        "context_data": context_data,
        "session_id": args.session
    }).encode("utf-8")

    req = urllib.request.Request(API_URL, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as res:
            data = json.loads(res.read().decode("utf-8"))
            sess_info = f" | Session: {data['session_id']}" if data.get("session_id") else ""
            print(f"\n--- [Route: {data['route']}{sess_info} | {data['latency_ms']} ms] ---\n")
            print(data["reply"])
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()
