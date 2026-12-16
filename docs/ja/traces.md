# Langfuse や LangSmith へのトレース

Interlatch は、記録した各セッションを、チームがすでに使っているオブザーバビリティツールにトレースとして送れます：
[Langfuse](https://langfuse.com)、[LangSmith](https://smith.langchain.com)、または任意の OpenTelemetry コレクター
（Jaeger、Grafana Tempo、Honeycomb、Datadog など）。セッションが LLM アプリのトレースと並び、費用、トークン、失敗を
同じ場所で見られます。Interlatch は自分のアーカイブを使い続け、送った先から何かを読み戻すことはありません。
設定しない限りオフです。

## 設定

1. キーを `~/.interlatch/traces.env` に 1 行に 1 つずつ書き、`chmod 600` にします：

   ```bash
   # Langfuse（既定は cloud.langfuse.com。us.cloud.langfuse.com、jp.cloud.langfuse.com、自前のサーバーも可）
   LANGFUSE_PUBLIC_KEY=pk-lf-...
   LANGFUSE_SECRET_KEY=sk-lf-...
   LANGFUSE_BASE_URL=https://cloud.langfuse.com

   # LangSmith（既定は api.smith.langchain.com。eu.api.smith.langchain.com なども可）
   LANGSMITH_API_KEY=lsv2_...
   LANGSMITH_PROJECT=coding-agents          # 任意：トレースを入れるプロジェクト

   # 任意の OpenTelemetry コレクター（OTLP over HTTP）
   OTEL_EXPORTER_OTLP_ENDPOINT=https://collector.example.com:4318
   OTEL_EXPORTER_OTLP_HEADERS=authorization=Bearer%20...
   ```

   `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`（完全な URL）を書くと、Langfuse や LangSmith の送り先もそれに変わります
   （自前の LangSmith は `https://<ホスト>/api/v1/otel/v1/traces` で受け取ります）。同じ名前の環境変数も使えますが、
   バックグラウンドの実行が読むのはこのファイルだけです。

2. 送り先を選び、接続を試し、何が送られるかを確認します：

   ```bash
   interlatch config set traces.to langfuse      # または langsmith、otlp
   interlatch traces test                        # セッションの中身を含まないテスト用トレースを 1 件送る
   interlatch traces                             # 送り先、含める内容、送る予定のセッション数
   interlatch traces sync --dry-run              # 今送るものを数えるだけで、何も送らない
   ```

以後、バックグラウンドの実行（15 分ごと）のたびに、送る時期が来たセッションを送ります。今すぐ送るには
`interlatch traces sync`、古さに関係なく 1 件だけ送るには `interlatch traces sync --session <id>` を使います。

## トレースの中身

1 セッションが 1 トレースです：

```text
Fix the failing login test        セッション：エージェント、プロジェクト、結果、git ブランチ、合計
├── Turn 1                        プロンプトとエージェントの答え：モデル、トークン（キャッシュを含む）、費用
│   ├── Bash                      ツール呼び出し：失敗したかどうか
│   └── Edit
└── Turn 2
```

Langfuse ではセッション ID がトレースのセッションになり、同じセッションのターンが **Sessions** にまとまります。
ルートは agent、ターンは generation（費用とトークン使用量つき）、ツール呼び出しは tool です。LangSmith では
セッション ID がスレッド（`thread_id`）になり、ターンは LLM ラン、ツール呼び出しは tool ランです。どちらでも、
エージェントとプロジェクトがタグとメタデータに入るので、それで絞り込めます。

送る内容は `[traces] include` で決まります：

| | `"knowledge"`（既定） | `"everything"` |
| --- | --- | --- |
| タイトル、エージェント、プロジェクト、時刻、結果、git ブランチ | はい | はい |
| ターンごとのモデル、トークン、費用、ツール名、失敗したツール呼び出し | はい | はい |
| 分析が書いた目的（入力として）と要約（出力として） | はい | – |
| あなたのプロンプトとエージェントの返答 | – | はい（秘密情報を伏せ、8,000 文字まで） |
| ツールの入力と出力（コマンド、ファイルの中身、結果） | – | はい（秘密情報を伏せ、2,000 文字まで） |

モデルの思考は送りません。除外したプロジェクト（`[sources] exclude_projects`）のセッションも送りません。秘密情報は
Interlatch のほかの場所と同じように伏せますが（[データとプライバシー](privacy.md)）、`"everything"` はあなたと
エージェントが書いたもの・読んだものを送ります。それを預けてよいツールにだけ選んでください。

## どのセッションを、いつ送るか

- `[traces] days` 日以内に始まったセッション（既定は 30 日。`0` ですべて）。そのため最初の実行で送るのは直近 1 か月分で、
  アーカイブ全体ではありません。もっと古いものは `interlatch traces sync --session <id>` で送れます。
- セッションは 30 分動きがなくなってから送ります。実行中のセッションを途中で送ることはありません。
- 変化があればもう一度送ります。多いのは分析（目的と要約）が届いたときです。トレースの ID はセッション ID から決まるので、
  ツール側では重複せずに更新されます。
- 1 回の実行で最大 200 セッション。残りは次の実行で送ります。
- 送り先に届かない、またはエラーが返ったときは、その実行を止めて理由を記録します（`interlatch traces` とバックグラウンドの
  ログ）。送信済みの印は付けないので、それらのセッションは次回送られます。キーが拒否された場合は再試行しません。
  サーバーが混んでいる（429、5xx）場合やタイムアウトは 2 回まで再試行します。

## 設定項目

| キー | 既定 | |
| --- | --- | --- |
| `traces.to` | `""` | `langfuse`、`langsmith`、`otlp`。空ならオフ |
| `traces.include` | `"knowledge"` | `"everything"` でプロンプト、返答、ツールの入出力も（秘密情報を伏せて）送る |
| `traces.days` | `30` | この日数以内に始まったセッションだけ。`0` ですべて |

`interlatch config set traces.to langfuse` で設定するか、`config.toml` の `[traces]` に書きます
（[設定](configuration.md)）。トレースは設定したアドレスへ HTTPS で送ります。形式は OTLP の protobuf で、
どの OpenTelemetry コレクターも受け取れます。
