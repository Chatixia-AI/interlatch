# アーカイブを持ち出す

[← Interlatch](../../README.ja.md) · [ドキュメント一覧](README.md)

セッションと教訓はあなたのものです。`interlatch export --all` はそれらを、仕様を公開した形式の `.zip` 1 つに書き出します。ほかのツールやスクリプト、あとで見返す自分が、Interlatch なしで読めます。

```bash
interlatch export --all                                   # すべてを ./interlatch-archive-2026-12-18.zip に
interlatch export --all -p billing-api --since 2026-10-01 # 1 つのプロジェクトの、10 月 1 日以降のセッション
interlatch export --all --agent codex --out ~/Backups/    # Codex のセッションと教訓だけを、そのフォルダーに
interlatch export --all --raw                             # 各セッションの元のトランスクリプトも入れる
```

| オプション | 内容 |
|---|---|
| `-p`、`--project NAME` | このプロジェクトだけ（名前またはフォルダー） |
| `--since WHEN` | その時点以降に始まったセッションと、その時点以降に作られた・変わった教訓。日付（`2026-12-01`）または期間（`30d`、`12h`、`2w`） |
| `--agent NAME` | このエージェントのセッションと教訓だけ：`claude`、`codex`、`copilot`、`bob`、`antigravity`、`opencode`、`claude-ai`、`chatgpt`、`hark`、`muse` |
| `--raw` | 各セッションの元のトランスクリプト（エージェントが書いたままのもの）も入れる |
| `--out PATH` | 書き出す `.zip`、またはそれを置くフォルダー（既定はこのフォルダー） |

既存のファイルは上書きしません。その場合は書き出しを止めて知らせます。当てはまるものがありえない指定（知らないエージェント、アーカイブにないプロジェクト、読めない日付）も、空のファイルを作らずにメッセージを出して止まります。zip は 1 セッションずつ書くので、大きなアーカイブでもメモリーをあまり使いません。

**入らないもの：**

- [除外したプロジェクト](configuration.md)（`sources.exclude_projects`）のセッションと教訓。
- チームメイトが[ハブ](join-a-hub.md)で共有した教訓。書き出すのは本人です。
- 却下された教訓や、新しい教訓に置き換えられた教訓。

**プライバシー：** 元のトランスクリプト以外は、ほかの書き出しと同じく伏せ字にします（Interlatch が見分けられるキーやトークンを隠します）。元のトランスクリプト（`--raw`）はエージェント自身のファイルで伏せ字はないので、`--raw` 付きの書き出しはトランスクリプトそのものと同じように扱ってください。

いくつかのセッションだけを Markdown、JSON、元のトランスクリプトで書き出すときは、ID を渡します：`interlatch export 1a2b3c4d 5e6f7a8b --format json`（[コマンドライン](cli.md)）。ダッシュボードでも、セッション 1 件や選んだセッションから同じことができます。

## 形式

バージョン 1。読む側が困る変更をするときは `version` を上げます。項目が増えるだけなら上げません。

```text
interlatch-archive/
├── manifest.json
├── lessons.jsonl
├── sessions/
│   └── 2026-12-01 Fix the login test <session id>.json   セッションごとに 1 つ
└── raw/                                             --raw のときだけ
    └── 2026-12-01 Fix the login test <session id>.jsonl  元のトランスクリプト（展開済み）
```

### manifest.json

| 項目 | 意味 |
|---|---|
| `schema` | 常に `"interlatch-archive"` |
| `version` | 形式のバージョン、`1` |
| `session_format` | 各セッションファイルの形式、`"chronicle_export 1"`（下記） |
| `created_at` | 書き出した日時（UTC、ISO 8601） |
| `interlatch_version` | 書き出した Interlatch のバージョン |
| `filters` | 指定したオプション：`project`、`since`（UTC のタイムスタンプ）、`agent`、`raw` |
| `counts` | `sessions`、`lessons`、`raw_transcripts` |
| `sessions` | セッションごとの項目：`id`、`file`（zip 内のパス）、`raw`（元のトランスクリプトが入っているか）、`agent`、`project_name`、`started_at`、`title` |

### sessions/*.json

セッション 1 件を `--format json` で書き出したときと同じファイルです。

| 項目 | 意味 |
|---|---|
| `chronicle_export` | セッション形式のバージョン、`1` |
| `session` | セッションの記録：`id`、`agent`、`title`、`project_name`、`project_path`、`started_at`、`ended_at`、分析の `summary`・`outcome`・`goal`、トークン使用量、モデルとツール、そこから得た教訓 |
| `events` | 起きたことすべてを順に：`agent_id`（メインのスレッドは空、サブエージェントはその ID）、`seq`、`ts`、`role`、`kind`（`prompt`、`text`、`tool_use`、`tool_result`、`thinking` など）、`tool_name`、`is_error`、`text`、`meta` |

### lessons.jsonl

1 行に 1 つの教訓を JSON で：

| 項目 | 意味 |
|---|---|
| `id` | このアーカイブでの教訓の ID |
| `kind` | `fix`、`gotcha`、`decision`、`fact`、`command`、`preference`、`learning`、`pattern`、`reference`、`todo` |
| `title`、`body`、`evidence` | 学んだことと、その根拠 |
| `tags`、`scope` | タグ。`project` または `global` |
| `stage`、`stage_reason` | どこまで確かめられたか（`wip`、`provisional`、`established`、`canonical`）とその理由（[分析](analysis.md)） |
| `confidence`、`pinned` | 分析の確信度。ピン留めしたかどうか |
| `project_name`、`project_path`、`agent` | どこで、どのエージェントが学んだか |
| `origin` | `analysis`（セッションから）、`memory`（エージェント自身のメモリーファイル）、`manual` |
| `source_session` | 元になったセッションの ID（メモリーや手動の教訓では空） |
| `confirmed_by` | 同じ教訓を述べた後のセッションの ID |
| `created_at`、`updated_at` | UTC |

プロジェクト、エージェント、日付で絞り込んだときは、`source_session` と `confirmed_by` が指すセッションが zip に入っていないことがあります。すべてのつながりを残すには、絞り込まずに書き出してください。
