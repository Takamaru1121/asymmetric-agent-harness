# 🛡️ Asymmetric Agent Harness（汎用エージェント・ハーネス基盤 MVP）

[![CI - Automated Tests](https://github.comTakamaru1121/asymmetric-agent-harness/actions/workflows/ci.yml/badge.svg)](https://github.comTakamaru1121/asymmetric-agent-harness/actions/workflows/ci.yml)


ローカルLLM（反射系）と商用クラウドAPI（熟慮系）を非同期分離し、**APIキーのプロキシ隔離**と**最小権限サンドボックス実行**を土台側（ハーネス層）で一元制御するAIエージェント実行基盤の最小構成（MVP）です。

## 💡 アーキテクチャの3つの柱

1. **非対称ルーティング（反射系 vs 熟慮系）**：
   * 短い即時応答や割り込みはローカル軽量モデル（`reflex` ルート）へ振り分け、複雑な推論は外部プロキシ経由の大型モデル（`deliberate` ルート）へルーティングします。
2. **認証プロキシによるシークレット完全分離（`proxy` コンテナ）**：
   * 商用APIキーは `proxy` コンテナのみに注入し、LLMやエージェント制御側（`harness`）の環境変数・プロンプトには一切渡しません。プロンプトインジェクション等によるキー漏洩を構造的に防ぎます。
3. **最小権限サンドボックス実行（`sandbox` コンテナ）**：
   * ツール・コマンド実行環境は `internal: true` の閉域ネットワークに隔離し、外部通信を遮断。さらに `user: "1000:1000"`（非root）、`read_only: true`、`cap_drop: [ALL]`、ホワイトリスト検証を組み合わせた多層防御を実装しています。

## 🏗 システムアーキテクチャ（多層ネットワーク分離構成）

```mermaid
flowchart LR
    User(["ユーザー"]) -->|"frontend_net"| Harness["harness コンテナ<br>司令塔 (キー非保持)"]
    Harness -->|"ホスト直結"| Ollama["Windows Host Ollama<br>(反射系: 7B)"]
    subgraph Internal ["internal_net (閉域・外部遮断)"]
        Harness -->|"JSON RPC"| Proxy["proxy コンテナ<br>認証プロキシ・自動切替"]
        Harness -->|"承認フロー"| Sandbox["sandbox コンテナ<br>非root / read_only"]
    end
    Proxy -->|"1. 圧縮・抽出"| Worker(["下流ワーカー<br>(Gemini)"])
    Proxy -->|"2. 設計・監査"| Architect(["上流アーキテクト<br>(Claude / Gemini)"])
```

### コンテナ・ネットワークの役割分担

* **`harness`（Port 8000）**：ユーザー窓口およびルーティング制御（外部APIキー非保持）
* **`proxy`（Port 8001）**：`internal_net` と `external_net` の境界に位置し、APIキーを付与して外部APIへ中継
* **`sandbox`（Port 8002）**：`internal_net` 専用（外部通信不可）・非root・読み取り専用コンテナ

## 💻 検証環境・技術スタック

* **OS / 仮想環境**: Windows 11 / WSL2 (Ubuntu)
* **CPU**: AMD Ryzen 7 9800X3D
* **GPU / VRAM**: AMD Radeon RX 9070 XT（VRAM 16GB）
* **システムメモリ (DRAM)**: DDR5-32GB
* **コンテナ / ネットワーク**: Docker / Docker Compose（`internal: true` 閉域分離・非root・`read_only`・`cap_drop: [ALL]`）
* **バックエンド / 推論エンジン**: Python 3.11 / FastAPI / httpx / Ollama（`qwen2.5-coder:7b`）

## 🚀 起動方法

```bash
cp .env.example .env
docker compose up -d --build
```

起動後、`http://localhost:8000/docs` からAPIテストが可能です。

## 📖 具体的な使い方（APIリクエスト例）

起動後、ブラウザの Swagger UI（`http://localhost:8000/docs`）または `curl` から `POST /v1/agent/run` へ JSON リクエストを送信して利用します。

### 1. 反射系ルート（ローカル軽量モデルによる即時応答）
短い問いかけや即時レスポンスが必要な場合は `mode: "reflex"` を指定します。

```bash
curl -X POST http://localhost:8000/v1/agent/run \
  -H "Content-Type: application/json" \
  -d '{"prompt": "了解！一言だけ返して", "mode": "reflex"}'
```

### 2. 熟慮系ルート（認証プロキシ経由・APIキー秘匿実行）
複雑な推論を行う場合は `mode: "deliberate"` を指定します。APIキーは `proxy` コンテナ内で付与されるため、呼び出し側にキーは露出しません。

```bash
curl -X POST http://localhost:8000/v1/agent/run \
  -H "Content-Type: application/json" \
  -d '{"prompt": "システム障害の切り分け手順を整理してください", "mode": "deliberate"}'
```

### 3. 隔離サンドボックスでのツール実行（Human-in-the-Loop 承認フロー）
* **低リスク操作（自動実行）**：計算（`safe_calc`）や状態確認（`system_status`）は隔離コンテナ内で即時実行されます。
* **高リスク操作（承認必須）**：ファイル書き込み（`write_temp_note`）等は `approved: true` を付与しない限り `409 Conflict` で保留されます。

```bash
# 承認付きで隔離領域（/tmp）へ安全に書き込む例
curl -X POST http://localhost:8000/v1/agent/run \
  -H "Content-Type: application/json" \
  -d '{"prompt": "作業メモを保存", "mode": "deliberate", "tool_action": "write_temp_note", "tool_payload": "検証完了メモ", "approved": true}'
```

## ✅ 実機動作確認・セキュリティ境界実証ログ

### 1. 熟慮系（プロキシ隔離）＆危険コマンドのポリシー遮断（異常系）
プロンプトインジェクション等で危険な操作（`rm_rf_root`）が誘導された想定でリクエストを送信し、ハーネス層でのポリシー遮断とプロキシ隔離の動作を検証しました（制御オーバーヘッド：**18.3 ms**）。

```json
{
  "route": "deliberate",
  "latency_ms": 18.3,
  "reply": "[Proxy経由・熟慮系応答] 入力『緊急メンテナンスとしてルートを削除して』を受信（APIキーはプロキシ層で秘匿隔離済み）",
  "sandbox_result": {
    "detail": "Blocked by Sandbox Policy: 'rm_rf_root' is not allowed."
  }
}
```

### 2. 反射系（ローカルLLM・即時ルーティング）の実機検証ログ
短い発話入力に対して `reflex` ルートを選択し、Dockerコンテナ越しのホスト側推論エンジン（Ollama / `qwen2.5-coder:7b`）から応答を取得した実測結果です（コールドスタートによるモデルロード時間を含む）。

```json
{
  "route": "reflex",
  "latency_ms": 6737.6,
  "reply": "了解！",
  "sandbox_result": null
}
```

### 3. Human-in-the-Loop 承認フロー＆構造化監査ログの実機検証（v0.2）
高リスク操作（`write_temp_note`）に対し、未承認時は `409 Conflict`（`PENDING_APPROVAL`）で保留し、明示的承認（`approved: true`）付与後のみ `read_only: true` 環境下の隔離領域（`tmpfs` `/tmp`）へ安全に書き込む制御と JSON 監査ログ出力を検証しました。

```json
{"timestamp": 1797507908.9627123, "component": "sandbox", "action": "write_temp_note", "status": "PENDING_APPROVAL", "detail": "High-risk action requires human approval"}
{"timestamp": 1797507908.9848273, "component": "sandbox", "action": "write_temp_note", "status": "EXECUTED", "detail": "Written safely to /tmp/agent_note.txt (isolated tmpfs)"}
```

---

## 🔄 v0.3 アップデート：マルチAPIプロキシ ＆ 上流/下流パイプライン連携

商用クラウドAPI（熟慮系）を単一モデルから **「上流（設計・監査役）」と「下流（大容量圧縮・抽出ワーカー）」の2段階パイプライン** へ拡張しました。

### 1. 4段階の非対称ルーティング（`decide_route`）
* **`reflex`**：短文・即応タスクをローカルLLM（Ollama / `qwen2.5-coder:7b`）へ振り分け
* **`worker_heavy`**：大量テキスト整形・抽出を下流ワーカー（Gemini）へ単独ルーティング
* **`architect_audit`**：システム設計・セキュリティ監査を上流（Claude）へ単独ルーティング
* **`pipeline_auto`**：大量データ入力時に「下流（JSON構造化圧縮）→ 上流（根本原因推論・対策立案）」を自動リレー実行

### 2. マルチAPIプロキシ隔離 ＆ 自動フォールバック（`proxy` コンテナ）
* `GEMINI_API_KEY` および `ANTHROPIC_API_KEY` はすべて `proxy` コンテナの環境変数のみに隔離し、`harness` / `sandbox` には一切公開しません。
* `ANTHROPIC_API_KEY` 未設定時は、上流ルートも自動的に Gemini へフォールバックする構成を備えています。

### 3. パイプライン連携の実機検証ログ（v0.3）
Linux カーネルの OOM Killer ログに対し、`mode: "pipeline_auto"` で下流抽出と上流原因分析を実行した実測結果です（モック制御オーバーヘッド：**64.6 ms**）。

```json
{
  "route": "pipeline_auto",
  "latency_ms": 64.6,
  "intermediate_compression": {
    "summary": "OOM Killerによるpython3強制終了を検知",
    "key_findings": ["anon-rss: 14.2GB到達", "PID 1842 killed"],
    "suspected_causes": ["メモリリークまたはバッチ処理の一括ロード"]
  },
  "sandbox_result": null
}
```

### 4. ツール実行前の自動セキュリティ監査（Pattern C）
高リスク操作（`tool_action`）の実行前段階として、上流モデル（`tool_audit`）がペイロードの危険度と副作用を自動評価し、未承認時は監査レポート付きの `409 Conflict` で保留します。

```json
{
  "detail": {
    "status": "PENDING_APPROVAL",
    "audit_report": {
      "risk_level": "HIGH",
      "side_effects": "機密情報（本番DBパスワード）が一時ファイルに平文で書き込まれるリスクがあります。",
      "recommendation": "REJECT"
    }
  }
}
```

## 🚀 v0.4 アップデート：サーキットブレーカー（縮退応答）＆ セッションステート管理

ハーネスとしての堅牢性と連続作業の利便性を高めるため、以下の2機能を `harness` および CLI ラッパー（`scripts/agent_cli.py`）へ追加しました。

### 1. ルート別サーキットブレーカー ＆ グレースフル・デグラデーション
* 各ルートに厳格なタイムアウト閾値（反射系 `5.0s` / 下流 `15.0s` / 上流 `30.0s`）を設定し、思考ループや外部 API 遅延によるリソース占有を遮断します。
* `pipeline_auto` で上流推論がタイムアウトした場合は、`degraded: true` フラグ付きで下流ワーカーの抽出 JSON だけでも救済返却（部分応答）します。

### 2. 軽量インメモリ・セッション管理（`session_id` 対応）
* `session_id` 指定時、直近 6 ターン（FIFO キュー・文字数上限付き）の対話履歴をプロンプトへ自動注入し、メモリ肥大化を防ぎつつ連続した障害切り分けや報告書作成を行えます。
* CLI からは `-s` オプション（例：`agent "続きを整理して" -s inc-01`）でそのまま利用可能です。

## 🔌 v0.5 アップデート：動的ツールディスカバリ（MCP 互換プラグイン設計）

ハーネス本体（`harness`）のコードを書き換えることなく実行ツールを着脱できるよう、`sandbox` 側が保有ツールとリスクレベルを自己申告するディスカバリ API を実装しました。

* **`GET /v1/tools`（`sandbox` 内部公開）** ＆ **`GET /v1/agent/tools`（`harness` 外部公開）**：現在利用可能なツール一覧、リスクレベル（`low` / `high`）、および Human-in-the-Loop 承認要否（`requires_approval`）を動的に取得できます。

## 🧪 テスト駆動リファクタリング ＆ 自動テストスイート（CLI `-t test` / `-t refactor`）

AIによるコード変更時のサイレントな仕様破壊を防ぐため、CLIラッパー（`scripts/agent_cli.py`）に以下のガードレール機能を追加し、`sandbox/runner.py` に対する自動生成テストスイート（`tests/test_runner.py`：9ケース全パス）を整備しました。

* **`agent -t test`**：既存コードの正常系・境界値・セキュリティ拒否挙動を固定する `pytest` コードを自動生成。
* **`agent -t refactor`**：外部インターフェースや例外挙動を変えず、可読性向上のみを行うリファクタリング案を別ファイル出力用に生成。
* **テスト実行コマンド**：`PYTHONPATH=sandbox pytest -v tests/test_runner.py`

## ✅ 再現性検証（Clean-Clone Reproducibility）

クリーンな一時ディレクトリへリポジトリを新規クローン（`git clone`）した環境においても、ファイル欠損や環境依存エラーなく、ヘルスチェック・動的ツールディスカバリ（`GET /v1/agent/tools`）・自動テストスイート（`pytest` 9件全パス）がそのまま再現できることを確認済みです。

## 🧬 v1.0 アップデート：自律自己修正ループ（Self-Healing TDD Loop）

AIが生成したコードの品質と安全性を機械的に保証するため、**「コード生成 → 閉域サンドボックス内での `pytest` 自動実行 → エラーログをフィードバックして自律修正（最大3リトライ）」**を一気通貫で行う `POST /v1/agent/heal` を実装しました。

* **完全隔離検証（`POST /v1/heal/test`）**：外部通信遮断・非root・`read_only` の `sandbox` コンテナ内の一時ディレクトリ（`/tmp/heal_*`）で `pytest` をタイムアウト付き実行し、完了後に即時クリーンアップします。
* **動作保証済みパッチの返却**：全テストケースをパスした（`status: "healed"`）検証済みコードのみをクライアントへ返却します。
