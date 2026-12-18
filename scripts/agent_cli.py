#!/usr/bin/env python3
import argparse
import json
import sys
import urllib.request

import os, subprocess, time, urllib.error

COMPOSE_FILE = os.path.expanduser("~/asymmetric-agent-harness/docker-compose.yml")

def ensure_harness_running():
    try:
        urllib.request.urlopen("http://localhost:8000/", timeout=1.0)
    except Exception:
        print("Starting asymmetric-agent-harness containers...", file=sys.stderr)
        subprocess.run(["docker", "compose", "-f", COMPOSE_FILE, "up", "-d"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(15):
            try:
                urllib.request.urlopen("http://localhost:8000/", timeout=1.0)
                break
            except Exception:
                time.sleep(0.5)

API_URL = "http://localhost:8000/v1/agent/run"

TEMPLATES = {
    "incident": "入力ログ・事象をもとに【1. 発生概要】【2. 影響範囲】【3. 推定原因】【4. 推奨される一次対応】の形式で簡潔な障害一次報告を作成してください。",
    "ticket": "入力内容をもとに、課題管理ツールにそのまま起票できる形式で【タイトル】【背景・事象】【対応方針】【完了条件（DoD）】を作成してください。",
    "daily": "入力メモをもとに、エンジニア向け日報形式で【本日の実施事項】【得られた知見・課題】【明日の予定】に整理してください。",
    "review": "入力された設定ファイルやコードに対し、セキュリティリスク・障害要因・改善ポイントを厳格にレビューしてください。",
    "fix": "入力された設定ファイルやコードのセキュリティ脆弱性・不備を修正した完全なコードのみを出力してください。Markdownのコードブロック記号（```）や解説文は一切含めず、そのままファイルとして保存できる純粋なテキストのみを返してください。",
    "test": "入力されたコードの現在の外部仕様・正常系・境界値・例外挙動を保証するpytest用テストコードのみを出力してください。外部APIやDBはモック化し、Markdownのコードブロック記号（```）や解説文は一切含めずそのまま保存できる純粋なPythonコードのみを返してください。",
    "refactor": "入力されたコードの外部インターフェース・戻り値・例外挙動・仕様は一切変更せず、関数分割・重複排除・型ヒント付与・可読性向上のみを行った完全なコードのみを出力してください。Markdownのコードブロック記号（```）や解説文は一切含めず、そのままファイルとして保存できる純粋なコードのみを返してください。",
}

def main():
    parser = argparse.ArgumentParser(description="Asymmetric Agent Harness CLI")
    parser.add_argument("prompt", nargs="?", default="", help="追加の指示文（テンプレート使用時は省略可）")
    parser.add_argument("-t", "--template", choices=list(TEMPLATES.keys()), help="業務テンプレート (incident/ticket/daily/review)")
    parser.add_argument("-f", "--file", help="読み込むログ・テキストファイルのパス")
    parser.add_argument("-m", "--mode", default="auto", choices=["auto", "reflex", "worker_heavy", "architect_audit", "pipeline_auto"], help="ルーティングモード")
    parser.add_argument("-s", "--session", default=None, help="セッションID")
    args = parser.parse_args()

    if not args.prompt and not args.template:
        parser.error("指示文（prompt）または -t/--template のいずれかを指定してください。")

    base_instruction = TEMPLATES[args.template] if args.template else ""
    full_prompt = f"{base_instruction}\n{args.prompt}".strip()

    context_data = ""
    if args.file:
        with open(args.file, "r", encoding="utf-8", errors="replace") as f:
            context_data = f.read()
    elif not sys.stdin.isatty():
        context_data = sys.stdin.read()

    # テンプレート利用時でmode未指定(auto)なら、大量データはpipeline_autoへ誘導
    mode = args.mode
    if args.template in ("incident", "review") and mode == "auto" and context_data:
        mode = "pipeline_auto"
    elif args.template in ("fix", "test", "refactor") and mode == "auto":
        mode = "architect_audit"

    payload = json.dumps({
        "prompt": full_prompt,
        "mode": mode,
        "context_data": context_data,
        "session_id": args.session
    }).encode("utf-8")

    ensure_harness_running()
    req = urllib.request.Request(API_URL, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as res:
            data = json.loads(res.read().decode("utf-8"))
            sess_info = f" | Session: {data['session_id']}" if data.get("session_id") else ""
            tpl_info = f" | Template: {args.template}" if args.template else ""
            if sys.stdout.isatty():
                print(f"\n--- [Route: {data['route']}{tpl_info}{sess_info} | {data['latency_ms']} ms] ---\n")
            reply = data["reply"].strip()
            if args.template in ("fix", "test", "refactor") and reply.startswith("```"):
                lines = reply.splitlines()
                reply = "\n".join(lines[1:-1] if lines[-1].startswith("```") else lines[1:])
            print(reply)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()
