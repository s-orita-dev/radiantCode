# OllamaとClaude Codeの比較環境

このプロジェクト内にOllama CLIを配置し、Claude Codeの接続先を起動時だけ切り替えます。
システムへのインストール、PATHの永続変更、Claude Codeのユーザー設定の変更は行いません。

## 起動

プロジェクトのルートで実行します。

```powershell
.\scripts\ollama.ps1 chat
```

Claude Codeの引数も渡せます。

```powershell
.\scripts\ollama.ps1 chat -p "このプロジェクトの構成を説明してください"
.\scripts\ollama.ps1 status
.\scripts\ollama.ps1 stop
```

別の作業ディレクトリでは、スクリプトの絶対パスを指定してください。Claude Codeの作業ディレクトリは実行した場所です。

```powershell
cd C:\projects\my-app
& C:\projects\radiantCode\scripts\ollama.ps1 chat
```

初回のモデル登録や再構築には次を使います。GGUFのSHA256を検査してから登録します。

```powershell
.\scripts\ollama.ps1 import
```

未導入の環境から取得・展開・登録する場合は、次のスクリプトを実行します。Ollama本体とGGUFを分割ダウンロードし、SHA256を照合します。既存のダウンロードは途中から再開します。

```powershell
.\scripts\setup-ollama.ps1
```

## 構成

| 項目 | 設定 |
|---|---|
| Ollama | 0.40.16、公式Windows x64のstandalone ZIP |
| バイナリ | `.tools/ollama/` |
| 接続先 | `http://127.0.0.1:11434` |
| モデル名 | `radiant-qwen3-coder:30b`(登録元)、`radiant-qwen3-coder:30b-ctx<長さ>`(実行用) |
| GGUF | radiantCodeと同じQwen3-Coder-30B-A3B-Instruct Q4_K_M |
| コンテキスト | 65536トークン(`-ContextLength`で変更可) |
| Claude Codeへの容量通知 | `CLAUDE_CODE_MAX_CONTEXT_TOKENS`に同じ値 |
| 並列数 | 1 |
| Flash Attention / KVキャッシュ | 有効 / q8_0 |
| モデルストア | `.state/ollama/models/` |
| ログ | `.state/ollama/server.stderr.log`、`server.stdout.log` |
| クラウド機能 | `OLLAMA_NO_CLOUD=1` |
| Claude Codeの権限モード | manual（ツール実行の確認を有効化） |

Ollamaへの登録時にGGUFがモデルストアへコピーされるため、元のGGUFと合わせて約36GBのモデル保存容量を使います。Ollama本体・アーカイブなどの容量は別途必要です。Ollamaが初回に作成するユーザー用キーなどは、Ollama標準のユーザーディレクトリに保存されます。

Modelfileの`num_ctx`は`OLLAMA_CONTEXT_LENGTH`より優先されるため、`chat`／`prepare`は指定したコンテキスト長の派生タグ(`radiant-qwen3-coder:30b-ctx65536`など)を初回に自動作成します。派生タグは登録元のデータを共有するので、GGUFが再コピーされることはありません。32768ではClaude Codeの固定部分(システムプロンプトとツール定義で約2万トークン)だけで自動圧縮のしきい値を超え、圧縮が空回りするため、既定値を65536にしています。

Ollama側はGPU配置を自動で決めます。radiantCode側の`n_cpu_moe`による配置とは一致するとは限りません。実際の配置は`status`とサーバーログで確認してください。

Claude Codeにも実際のコンテキスト容量を通知します。未知のモデル名を既定の200Kとして扱わせたままにしないためです。設定方法は[Claude Codeの公式資料](https://code.claude.com/docs/en/model-config#correct-the-window-for-a-gateway-or-custom-model-id)に従っています。

Claude CodeのJSONログに含まれる`costUSD`／`total_cost_usd`は、未知のローカルモデルに対する表示上の推定値であり、外部APIの請求額として扱わないでください。また、キャッシュ済みトークンの計上方法は両バックエンドで異なるため、入力トークンの合計値だけで効率を比較できません。

## 自動比較(`radiant compare`)

同じタスクを両方のバックエンドで繰り返し実行し、成否と所要時間を集計します。

```powershell
.\.venv\Scripts\radiant.exe compare                       # 全タスク×3回×両方
.\.venv\Scripts\radiant.exe compare --tasks hello,bugfix --runs 5
.\.venv\Scripts\radiant.exe compare --providers ollama --tasks long --runs 1
```

| タスク | 内容 | 成否の判定 |
|---|---|---|
| `hello` | `hello.py`を作って実行する(短い) | ベンチ側で実行し、出力が`LOCAL_OK`と一致するか |
| `bugfix` | `textstats.py`の3件のバグを直す(中) | `python -m unittest`の成功と、テストファイルが改変されていないこと |
| `long` | 料金表を含む10モジュール(各約5KB)を読んで実装する(長、圧縮が起きやすい) | 同上(テスト10ファイル) |

前提条件:

- `radiant.toml`のモデル、Ollamaの登録(`.\scripts\ollama.ps1 import`)、Claude Codeが用意されていること。
- 計測中は、ほかのClaude Codeセッションから推論サーバーを使わないこと。radiant側は各試行の前に llama-server が空いているかを確認し、使用中なら最大5分待って中止します。Ollama側はこの確認ができません。

実行時の動作:

- VRAMを奪い合わないよう、もう一方のバックエンドを停止してから起動します。モデル読み込みにかかった時間は「起動時間」として別に記録し、タスクの所要時間には含めません。
- 実行順は radiant の全試行 → Ollama の全試行です。コンテキスト長は両方とも`radiant.toml`の`ctx_size`にそろえます。
- 各試行は新しい作業ディレクトリで、`claude -p`の新規セッションとして実行します。個人の`CLAUDE.md`・MCP・プラグインの影響を除くため、Claude Codeの設定ディレクトリを試行ごとに分け、`--strict-mcp-config`を付けます。
- 使えるツールは Read / Write / Edit / Glob / Grep / Bash / PowerShell に限り(`--tools`)、自動で許可するのは`python`で始まるコマンドだけです。それ以外の操作は自動で拒否され、拒否された回数を記録します。
- スキル(`--disable-slash-commands`)、自動メモリ、バックグラウンドタスクは無効にします。有効なままだと、タスク完了後にモデルが code-review スキル・サブエージェント・メモリ書き込みなどへ脱線し、所要時間がタスクの難しさではなく脱線の度合いを反映してしまうためです(初回の試行で、Ollama がメモリ書き込みを26回繰り返してターン上限に達しました)。
- このためツール定義が通常の対話より小さく、入力トークン数(固定部分)は普段の利用時より少なくなります。
- 終了時は Ollama を停止します。開始前に radiant が起動していた場合は、radiant を起動し直します。

結果は`.state/compare/<日時>/`に保存します。`summary.md`が集計表、`summary.json`が全試行の詳細です。試行ごとの`claude.stdout.jsonl`(Claude Codeのイベントログ)と作業ディレクトリも同じ場所に残ります。

集計表の「CC圧縮」は Claude Code 自身の自動圧縮の回数、「EoCC」は radiant プロキシの圧縮の回数(Ollama では常に0)です。「thrash」は`Autocompact is thrashing`が出た試行の数、「上限」は最大ターン数で打ち切られた試行の数です。入力トークン数はキャッシュの計上方法が両者で異なるため、効率の比較には使わないでください。

### 初回の結果(2026-11-15、各タスク1回)

コンテキスト65536、Claude Code 2.1.322、Ollama 0.40.16、RX 9070 XT。保存先は`.state/compare/all-run1-v2/`です。

| タスク | radiant | Ollama |
|---|---|---|
| hello | 成功 19.7秒 / 3ターン | 成功 26.8秒 / 3ターン |
| bugfix | 成功 100.6秒 / 9ターン | 成功 98.4秒 / 9ターン |
| long | 成功 588.7秒 / 24ターン / 圧縮1回 | 成功 611.2秒 / 28ターン / 圧縮1回 |
| 起動(モデル読み込み) | 34.0秒 | 21.3秒 |

各1回だけなので、ばらつきは評価できていません。差が有意かを判断するには`--runs 3`以上で測ってください。どちらも thrashing・タイムアウト・ターン上限は発生していません。

## 手動での比較

GPUメモリの競合を避けるため、推論サーバーは片方ずつ動かします。

```powershell
# Ollama側
.\.venv\Scripts\radiant.exe stop
.\scripts\ollama.ps1 chat
.\scripts\ollama.ps1 stop

# radiantCode側
.\.venv\Scripts\radiant.exe
.\.venv\Scripts\radiant.exe stop
```

比較には同じ初期ファイルを別々の作業ディレクトリへ用意し、同じ指示を新規セッションで渡します。修正後のファイルや前の会話を次の環境へ引き継がないようにしてください。

- まず短いタスクで、ファイル操作・コマンド実行・完了までの時間を確認します。
- 次に履歴の長いタスクで、メモリ使用量・圧縮の発生・作業継続・最終結果を確認します。
- 読み込みを含む初回と、モデルが読み込まれた状態の実行を分けて記録します。
- 同じモデルでも、テンプレート・サンプリング・CPU/GPU配置などに違いがあるため、結果をEoCCだけの効果とはみなしません。

RX 9070 XT（16GB）とRAM 32GBでは、ローカルの`radiant.toml`をコンテキスト65536、並列数1、`n_cpu_moe=20`、EoCC閾値40000としています(VRAM使用量は約13.9GB)。当初の32768では自動圧縮が空回りしたため、2026-11-15に変更しました。

## 実機で確認した結果（2026-11-14）

Ollama 0.40.16、Claude Code 2.1.322、RX 9070 XT、RAM 32GBで確認しました。

| 確認項目 | Ollama | radiantCode |
|---|---|---|
| 同一GGUFの使用 | SHA256一致のモデルを登録 | 元のGGUFを読み込み |
| VulkanでのGPU利用 | 確認済み | 確認済み |
| Claude Codeが認識する容量 | 32768 | 32768 |
| Writeによる`hello.py`作成 | 成功 | 成功 |
| BashによるPython実行 | `LOCAL_OK`を確認 | `LOCAL_OK`を確認 |
| 独立したPython実行による生成物の検証 | 成功 | 成功 |
| ツール呼び出し／会話ターン数 | Write・Bash各1回／3ターン | Write・Bash各1回／3ターン |
| 権限拒否 | なし | なし |

結果とツール実行ログは`.state/comparison/ollama-verified/`と`.state/comparison/radiant-verified/`に保存しています。`result.json`が集計、`claude.stdout.jsonl`がClaude Codeのイベントログです。

同時に別の実機テストも推論サーバーへ接続しており、radiantCodeのログにはキュー待ちが記録されました。モデル読み込み・キャッシュ状態・出力長も異なるため、記録された所要時間を両環境の性能順位に使わないでください。EoCC・Guardの有効性や長時間タスクの成功率を比較した試験ではありません。

実機接続で判明した互換性への対応として、radiantCodeは会話内の`system`メッセージも役割・順序を保って中継し、設定したスロットあたりの容量をClaude Codeへ通知するようにしています。回帰テストを含む153件の自動テストとruff検査が通りました。

## 公式資料

- [OllamaとClaude Codeの接続](https://docs.ollama.com/integrations/claude-code)
- [Windows standalone版](https://docs.ollama.com/windows)
- [GGUFの取り込み](https://docs.ollama.com/import)
- [GPU対応](https://docs.ollama.com/gpu)
- [コンテキスト長](https://docs.ollama.com/context-length)
- [Ollama v0.40.16](https://github.com/ollama/ollama/releases/tag/v0.40.16)
