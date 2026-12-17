
### 反射系（ローカルLLM・即時ルーティング）の実機検証ログ

短い発話入力に対して `reflex` ルートを選択し、Dockerコンテナ越しのホスト側推論エンジン（Ollama / `qwen2.5-coder:7b`）から応答を取得した実測結果です（コールドスタートによるモデルロード時間を含む）。

```json
{
  "route": "reflex",
  "latency_ms": 6737.6,
  "reply": "了解！",
  "sandbox_result": null
}
```
