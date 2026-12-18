# Asymmetric Agent Harness (v1.0)

**ローカルLLMのプライバシー保護と商用APIの高度な推論能力を両立し、プロンプトインジェクション等の脅威から実行環境を隔離する非対称AIエージェント・ハーネス**

---

## 💡 技術ハイライト（3行まとめ）

* **非対称ハイブリッド推論 ＆ 2段階パイプライン**：軽量・機密タスクはローカルLLM（Ollama）で即応処理し、大容量ログ解析は「下流ワーカー（JSON構造化圧縮）→ 上流アーキテクト（原因特定・設計監査）」の2段階リレー（実測 **4,311.9 ms**）で高負荷処理と低遅延を両立。
* **多層防御によるネットワーク閉域分離 ＆ プロキシ隔離**：`frontend_net` / `internal_net` / `external_net` の3ネットワーク分離により、APIキーを `proxy` コンテナのみに封じ込めてLLM側へ一切公開せず、`sandbox` からの不正外部通信（Exfiltration）を構造的に遮断。
* **ドッグフーディング実証 ＆ ワンコマンド再現性検証**：自作ハーネス自身で既存3リポジトリのセキュリティ監査・修正パッチ生成（非root化・マルチステージビルド化）を完遂し、ゼロ再ビルド＋`pytest`（9/9）を一括検証する `./scripts/self_check.sh` を実装。

## 1. アーキテクチャ概要

本システムは、タスクの機密性と負荷に応じて「ホスト側ローカルLLM（Ollama）」と「外部商用API（Gemini API）」を動的に切り替える **2段階パイプライン** を採用しています。さらに、エージェントが実行するコマンドや外部通信を Docker 内部ネットワーク・プロキシ・サンドボックスによって完全に隔離しています。

```mermaid
flowchart LR
    User([User / CLI]) <-->|session_id / State| Harness[Agent Harness Container]
    
    subgraph Host [Host Environment]
        Ollama[Local Ollama LLM]
    end
    
    subgraph IsolatedNet [Docker Internal Network]
        Harness <-->|Filtered Traffic| Proxy[Egress Control Proxy]
        Harness <-->|Command Exec| Sandbox[Isolated Sandbox]
    end

    Harness <-->|機密・軽量タスク| Ollama
    Proxy <-->|高負荷・高度推論 / API Key| Gemini[Commercial LLM API]
```

## 2. 主な特徴と実装機能

* **非対称ハイブリッド・ルーティング（2段階パイプライン）**
  * 大容量ログからのJSON抽出・一次フィルタリング等のローカル完結タスクはホストの **Ollama** で処理し、複雑な原因分析や対策提示のみを **Gemini API** へ委譲します。
* **多層防御による実行環境隔離**
  * `harness` コンテナと `sandbox` コンテナを分離し、外部への通信は `proxy` コンテナ経由に制限。プロンプトインジェクションによる意図しない外部データ送信や破壊的コマンド実行を防止します。
* **ステートフルなCLI・セッション管理**
  * `session_id` による対話履歴の永続化とコンテキスト保持機能をハーネスおよび専用CLIに実装しています。
* **テスト駆動による検証済み設計**
  * 実際の商用APIを用いた通信テスト・プロンプトインジェクション検証に加え、`docker compose down -v` 後のゼロからの再ビルドと `pytest` 全件（9/9）通過を実証した再現性の高いポータブル構成です。

## 🛠 インフラ・セキュリティ設計で工夫した点（技術的課題と解決策）

### 1. 3ネットワーク閉域分離とプロキシによるシークレット完全隔離
* **課題**：LLMエージェントにツール実行や外部API連携を許可すると、プロンプトインジェクション経由で環境変数のAPIキーや機密ログが外部へ送信（Exfiltration）されるリスクがある。
* **解決策**：Docker Compose上でネットワークを `frontend_net`（ユーザー・CLI受付）、`internal_net`（`internal: true` による外部遮断済みの内部制御網）、`external_net`（外部API通信専用）の3層に分離。APIキーは `proxy` コンテナのみに保持させ、`harness` および `sandbox` コンテナの環境変数には一切渡さない構成としました。

### 2. 最小権限サンドボックス実行と事前AI監査（Human-in-the-Loop）
* **課題**：コマンド実行コンテナが特権（root）や書き込み可能なファイルシステムで動作していると、万が一の突破時にホストOSや他コンテナへ影響が及ぶ。
* **解決策**：`sandbox` コンテナを非rootユーザー実行・読み取り専用ルートファイルシステム（`read_only`）・Linuxケイパビリティ全削除（`cap_drop: [ALL]`）でハードニング。さらに高リスク操作の実行前には上流LLMによる危険度・副作用の事前レビュー（Pattern C）を挟み、人間が承認するまで実行をブロックします。

### 3. サーキットブレーカーによる縮退運転とステート・動的ツール管理
* **課題**：推論モデルの思考ループや外部商用APIの遅延・障害が発生した際、エージェント全体がハングしてタイムアウト連鎖を起こすリスクがある。
* **解決策**：ルート別の厳格なタイムアウト制御とサーキットブレーカーを実装し、上流API遅延時は下流ワーカー（ローカル/軽量モデル）が抽出した構造化JSONのみで即座に縮退応答を返却。また、`session_id` による対話コンテキスト保持と、MCP互換の動的ツールカタログ公開（`GET /v1/agent/tools`）により、ハーネス本体を改修せず安全にツールを着脱できます。

### 4. 実戦ドッグフーディング（既存リポジトリの自動監査 ＆ 修正適用）
* **課題**：設計したハーネス基盤が実用レベルの監査・修正支援に耐えうるか、実際のプロジェクト環境で検証する必要がある。
* **解決策**：本リポジトリのCLI（`agent -t review` / `-t fix`）を自身の主要リポジトリ群（[hybrid-voice-partner](https://github.com)、[duplex-ego-partner](https://github.com)、[discord-voice-partner-cloud](https://github.com)）へ投入。コンテナの非rootユーザー化（UID 10001）、マルチステージビルド化、不要パッケージ削除の自動検出から修正パッチ生成・再監査パスまでの一連の運用サイクルを実証しました。

## 3. 実測パフォーマンス（検証ログサマリー）

実通信環境（Ollama + Gemini API 2段階パイプライン）における、大容量ログ解析から対策提示までのエンドツーエンド検証結果です。

| 検証項目 | 結果・数値 | 備考 |
| :--- | :--- | :--- |
| **2段階パイプライン実通信レイテンシ** | **4,311.9 ms** | 大容量ログのJSON抽出（ローカル）〜原因分析・対策提示（API） |
| **セキュリティ・隔離テスト** | **PASS** | ダミーのインジェクション攻撃による不正コマンド・外部通信をブロック |
| **ステート管理・継続対話** | **PASS** | `session_id` 指定によるマルチターン対話の文脈維持を確認 |
| **再現性・可搬性検証** | **PASS (9/9)** | `docker compose down -v` 後のゼロからの再ビルド・ネットワーク分離起動および `pytest` 全件通過を確認 |
| **ワンコマンド自己診断（`./scripts/self_check.sh`）** | **PASS (4/4 steps)** | Compose構文検証・3コンテナ閉域起動・`pytest` 9件・CLI疎通の一括自動検査完了 |

## 4. クイックスタート

### 前提条件
* Docker / Docker Compose
* ホスト環境で稼働する [Ollama](https://ollama.com)
* Gemini API キー（環境変数 `GEMINI_API_KEY`）

### 起動と実行
```bash
# 1. リポジトリのクローン
git clone https://github.com
cd asymmetric-agent-harness

# 2. 環境変数の設定
export GEMINI_API_KEY="your_api_key_here"

# 3. コンテナ群のビルドと起動
docker compose up -d --build

# 4. CLIからの対話実行（セッションID指定）
python3 scripts/agent_cli.py -s demo-01 "直近のシステムログからエラー原因を分析してください"

# 5. ワンコマンド自己診断・再現性テストの実行
./scripts/self_check.sh
```

## 5. ✅ 環境再現性・可搬性（Portability & Reproducibility）の検証実績

第三者の環境やクラウド環境へ展開しても同一のセキュリティ境界・推論パイプラインを再現できるよう、以下の標準化と検証を実施済みです。

* **マルチコンテナ・3ネットワーク閉域分離のコード化**：`docker-compose.yml` にて `frontend_net` / `internal_net` / `external_net` のネットワーク境界と各コンテナ（`harness` / `proxy` / `sandbox`）の依存関係をコード化し、環境差異による意図しない通信経路の発生を排除。
* **ボリューム・ネットワーク完全削除状態からのクリーン再構築検証済み**：`docker compose down -v` によるボリューム・仮想ネットワーク全消去後のゼロ状態から `docker compose up -d --build` を実行し、全3コンテナの正常起動および分離ネットワーク生成を実機検証済み。
* **統合テストスイート（`pytest` 9/9）全件パス**：クリーンビルド直後の環境において、サンドボックス実行制御・プロキシ隔離・ルーティング挙動を検証する自動テスト全9件の通過を確認済み。

## 6. ドキュメント・技術解説
* 設計詳細・アーキテクチャ解説資料: [docs/architecture-brief.html](./docs/architecture-brief.html)（[PDF版](./docs/architecture-brief.pdf)）
