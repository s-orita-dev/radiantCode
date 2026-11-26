# radiantCode

Claude Codeを改変せず、Windows上のローカルGGUFモデルに接続するPython製ランチャー／APIプロキシです。llama.cppのVulkanバックエンドを既定とし、HIPにも切り替えられます。

Anthropic Messages APIとOpenAI Chat Completions APIを相互変換し、SSE、ツール呼び出し、履歴圧縮（EoCC）、ツール検査（Guard）を扱います。mightyCodeのコードは使用していません。設計は [docs/DESIGN.md](docs/DESIGN.md)、実装上の補足と検証範囲は [docs/IMPLEMENTATION.md](docs/IMPLEMENTATION.md) を参照してください。

OllamaからClaude Codeを使う比較用の環境は、[docs/OLLAMA.md](docs/OLLAMA.md)を参照してください。

## 特徴

- **Claude Codeは無改変**: 環境変数で接続先をローカルのプロキシに向けるだけです。クラウドのAPIキーは子プロセスから取り除き、有料APIへ誤って接続しないようにします。
- **Windows＋Radeonで完結**: llama.cpp（Vulkan既定、HIP切替可）でGGUFモデルを動かします。取得物はバージョンとSHA256を固定しています。
- **長い作業への対策**: 履歴圧縮（EoCC）でコンテキスト超過を防ぎ、`<tool_call>`形式のテキストをツール呼び出しへ救済します。
- **安全装置**: ツール実行前の検査（Guard）、`127.0.0.1`専用の待ち受け、トークン認証を備えます。
- **周辺機能**: ブラウザ画面（`radiant gui`）、自律的な実装→採点ループ（`radiant loop`）、推論ベンチマーク（`radiant bench`）、Ollamaとの比較（`radiant compare`）があります。

## 構成

```mermaid
flowchart LR
    U[利用者] -->|CLI| CC[Claude Code]
    U -->|ブラウザ| GUI[radiant gui<br/>127.0.0.1:8090]
    GUI -->|Agent SDK| CC
    CC -->|Anthropic Messages API| P[radiant proxy<br/>127.0.0.1:8082]
    P -->|EoCC 圧縮 / Guard 検査 / 形式変換| P
    P -->|OpenAI Chat Completions API| S[llama-server<br/>127.0.0.1:8080]
    S --> M[(GGUF モデル)]
```

`radiant`（ランチャー）がproxyとllama-serverを起動・常駐させ、接続先とトークンを設定したClaude Codeを起動します。

## コマンド一覧

| コマンド | 用途 |
|---|---|
| `radiant` / `radiant -p "..."` | バックエンドを起動し、Claude Codeを対話／単発で実行 |
| `radiant start` / `stop` / `status` | バックエンドの起動・停止・状態表示 |
| `radiant logs server\|proxy` / `guardlog` | ログとGuardの記録を表示 |
| `radiant gui` | ブラウザからClaude Codeを操作する画面を起動 |
| `radiant loop init\|run\|status\|stop` | 自律的な実装→採点ループ |
| `radiant bench` | llama-server単体の速度とツール選択の正確性を測定 |
| `radiant compare` | Claude Code経由の実タスクでOllamaと比較 |

## 動作環境と実測値

開発・検証した環境は、Windows 11、AMD Radeon RX 9070 XT（16GB VRAM）、Ryzen 7 9800X3D、RAM 32GB です。既定モデル（Qwen3-Coder-30B-A3B Q4_K_M、コンテキスト64k、MoE層の一部をCPUへ退避）での実測は次のとおりです。

| 項目 | 値 |
|---|---|
| prefill | 約430 tok/s（約20Kトークンで約46秒） |
| 生成 | 約18 tok/s |
| ツール選択の正確性 | 8/10（`radiant bench`） |
| GUIでの簡単な作業（ファイル作成と表示） | 1回の応答に約40〜90秒 |

詳細は[docs/BENCH.md](docs/BENCH.md)を参照してください。

## ドキュメント

| ファイル | 内容 |
|---|---|
| [docs/DESIGN.md](docs/DESIGN.md) | 全体設計 |
| [docs/IMPLEMENTATION.md](docs/IMPLEMENTATION.md) | 実装上の補足と検証範囲 |
| [docs/BENCH.md](docs/BENCH.md) | ベンチマークの手順と結果 |
| [docs/OLLAMA.md](docs/OLLAMA.md) | Ollamaとの比較環境と`radiant compare` |
| [docs/GUI_PLAN.md](docs/GUI_PLAN.md) | `radiant gui`の計画と実装メモ |
| [docs/LOOP_PLAN.md](docs/LOOP_PLAN.md) | `radiant loop`の設計 |
| [docs/LOOP_REPORT.md](docs/LOOP_REPORT.md) | `radiant loop`の実地試験の記録 |

## 導入

Windows 11、Vulkan対応GPUドライバ、Git for Windows、[uv](https://docs.astral.sh/uv/getting-started/installation/)、[Claude Code](https://code.claude.com/docs/en/setup)を準備します。

```powershell
winget install astral-sh.uv
winget install Git.Git
uv tool install huggingface_hub

cd C:\projects\radiantCode
.\scripts\setup.ps1
```

スクリプトは前提ツールの検査、Python 3.12環境と依存の作成、固定版llama.cppの取得、固定revisionのモデル取得、SHA256照合、設定の初期コピーを行います。既存の`radiant.toml`とバイナリは上書きしません。モデルは約18GBです。取得を省くには`-SkipModel`、手動配置したバイナリを使うには`-SkipBinary`を付けます。システムのPATHやドライバは変更しません。

取得元・ハッシュは [scripts/assets.json](scripts/assets.json) に固定しています。llama.cppは`b8920`、モデルは`ggml-org/Qwen3-Coder-30B-A3B-Instruct-GGUF`の`Q4_K_M`です。モデルは第一候補としての暫定設定で、GPUでの性能比較はまだ行っていません。

**16GB VRAMでは設定の調整が必要です。** モデル単体でVRAMを超えるため、`radiant.toml`の以下の値を、まず小さいコンテキスト・1スロット・CPUへの一部オフロードで試してください。これは未実測の開始例です。実機の空きVRAM・RAMに応じて調整してください。

```toml
[server]
ctx_size = 32768
n_cpu_moe = 20
parallel = 1

[proxy]
concurrency = 1

[eocc]
compact_threshold = 20000
```

この例は既存ファイルの該当キーを変更するための抜粋です。設定ファイル全体は [radiant.example.toml](radiant.example.toml) にあります。`ctx_size`は1スロットあたりの長さです。llama-serverに渡す合計値は`ctx_size × parallel`なので、並列数を増やすとKVキャッシュの必要メモリも増えます。

## 起動・操作

```powershell
uv run radiant status
uv run radiant start
uv run radiant -p "hello.py を作成して実行してください"
uv run radiant                      # 対話モード
uv run radiant logs proxy -f
uv run radiant logs server -n 100
uv run radiant guardlog -n 20
uv run radiant stop
```

`start`なしで`radiant`を実行しても、バックエンドを起動して準備を待ちます。Claude Code終了後もバックエンドは常駐します。PID・プロセス名・開始時刻・コマンドを照合して再利用と停止を行います。設定を変更した場合は`stop`後に再起動してください。`stop`は設定ファイルの場所から状態ディレクトリを特定し、PID記録内の起動時設定で停止するため、現在の設定に構文エラーや不整合があっても利用できます。

`uv tool install -e .`で`radiant`を直接実行できるようにもできます。別の作業ディレクトリから使う場合は、設定ファイルの絶対パスを指定してください。モデル・バイナリ・`.state`のパスは設定ファイルのあるディレクトリを基準に解決します。Claude Codeの作業ディレクトリはコマンドを実行した場所です。

```powershell
$env:RADIANT_CONFIG = 'C:\projects\radiantCode\radiant.toml'
cd C:\projects\my-app
radiant
```

### ブラウザの画面で使う（radiant gui）

```powershell
uv run radiant gui                          # 既定: 127.0.0.1:8090、ブラウザを自動で開く
uv run radiant gui --port 8091 --no-browser --cwd C:\projects\my-app
```

バックエンドを起動し、Agent SDK経由のClaude Codeをブラウザから操作するサーバーを`127.0.0.1`で起動します。表示されるURL（`?token=...`付き）を開いてください。トークンは起動のたびに作り直し、無いか誤っていると接続できません。画面では送信・中断・新規セッション、ツールの入出力の展開、権限確認への許可・拒否ができます。`Ctrl+C`でGUIサーバーだけを止めます（バックエンドは`radiant stop`で止めます）。

- `--cwd`はClaude Codeの作業ディレクトリです（既定は実行した場所）。`--port`は`server.port`・`proxy.port`と同じにできません。既定値は`radiant.toml`の`[gui]`（`port`、`open_browser`）で変えられます。
- `[claude] permission_mode = "bypassPermissions"`のときは、すべてのツールが確認なしで実行され、画面の権限確認は出ません。
- 起動時に`ANTHROPIC_API_KEY`などの有料バックエンドの環境変数を消します。Claude Codeのセッション内（`CLAUDE*`変数を引き継ぐ環境）から起動すると、親の認証情報が優先されてプロキシが401を返すことがあります。通常のターミナルから起動してください。

### 自律的な実装→採点ループ（radiant loop）

仕様と評価器（テスト）を用意したプロジェクトで、radiantに「実装 → 採点 → 点数が上がった変更だけを残す」を人の介入なしで繰り返させます。

```powershell
uv run radiant loop init C:\projects\my-app       # loop.toml の雛形と .loop/ を作る
uv run radiant loop run C:\projects\my-app --max-hours 6
uv run radiant loop status C:\projects\my-app     # 点数の推移と項目の状態
uv run radiant loop stop C:\projects\my-app       # 試行の切れ目で停止
```

- 点数が上がり、既存の合格項目を1つも壊していない変更だけをコミットします（ラチェット方式）。
- 試行ごとに新しい会話で始め、経緯はファイル（`PROGRESS.md`）で渡します。
- テスト・評価器・`loop.toml`の変更を含む試行は、点数に関係なく失格にします。
- 改善が止まると、段階的に打開策を試します（任意でClaudeへ方針だけを相談）。

対象はgitで管理されたプロジェクトで、作業はループ専用ブランチ（`loop/`で始まる名前）の上で行います。設計は[docs/LOOP_PLAN.md](docs/LOOP_PLAN.md)にあります。練習アプリでの6時間の実行では、公開テスト50件中最大42件、非公開テスト12件中最大8件に達しました（[docs/LOOP_REPORT.md](docs/LOOP_REPORT.md)）。

## 設定

優先順位は**環境変数 > radiant.toml > 既定値**です。キーを大文字にした環境変数（`THINKING=1`など）、またはセクション付きの名前（`PROXY_THINKING=1`）が使えます。重複する`port`／`host`は`SERVER_PORT`／`PROXY_PORT`／`SERVER_HOST`／`PROXY_HOST`で区別します。他のツールと衝突しやすい汎用名（`mode`、`engine`、`backend`、`parallel`、`concurrency`、`allow_hosts`、`extra_args`、`model_path`、`binary_dir`、`timeout_secs`）は接頭辞なしでは受け付けないため、`GUARD_MODE`や`SERVER_PARALLEL`のようにセクション付きで指定してください。`PROXY_CONCURRENCY`、`GUARD`、`GUARD_ALLOW_HOSTS`、`EOCC_TTL_HOURS`も使えます。配列の環境変数はJSON配列またはカンマ区切りです。`extra_args`に空白を含む引数を設定する場合はJSON配列を使ってください。

主な設定:

| 設定 | 用途 |
|---|---|
| `server.model_path` | ローカルGGUFファイル |
| `server.n_cpu_moe` | CPU側に置くMoE層数 |
| `server.startup_wait_secs` | モデル読込待ちの上限 |
| `proxy.max_tokens_cap` | 出力トークンの上限 |
| `proxy.toolcall_fallback` | `<tool_call>`形式のテキストを救済 |
| `eocc.compact_threshold` | 圧縮開始の目安。`0`で無効 |
| `eocc.keep_recent_turns` | 保持する最近のモデル往復数（ツール結果も含む） |
| `eocc.summary_language` | `en`または`ja` |
| `eocc.token_estimator` | `chars`で概算、`server`でテンプレート適用後に`/tokenize` |
| `guard.mode` | `on`でブロック、`warn`で記録して許可、`off`で無効 |
| `guard.allow_hosts` | 既定の通信許可ホストへ追加 |
| `claude.permission_mode` | 起動するClaude Codeの権限モード（`acceptEdits`、`bypassPermissions`など）。未指定ならClaude Codeの既定 |
| `claude.allowed_tools` | 確認なしで許可するツール（例: `["Bash(python:*)"]`） |

`[claude]`は`radiant`から起動するClaude Codeにだけ渡し、バックエンドの再起動は不要です。`auto`モードはローカルプロキシ経由では安全判定が動かず確認が出続けるため、確認なしで作業させる場合は`acceptEdits`と`allowed_tools`、または`bypassPermissions`を使います。`bypassPermissions`はすべての操作を確認なしで実行し、Guardも推測による検査でサンドボックスではないため、専用の作業フォルダーで使ってください。コマンドラインで`--permission-mode`や`--dangerously-skip-permissions`を指定した場合はそちらが優先されます。環境変数は`CLAUDE_PERMISSION_MODE`／`CLAUDE_ALLOWED_TOOLS`です。

`proxy.concurrency ≤ server.parallel`、`compact_threshold ≤ ctx_size × 0.75`を検証します。両サーバーは`127.0.0.1`専用です。外部バインドや`extra_args`からのホスト・ポート上書きは拒否します。

HIPは自動導入しません。[llama.cppのHIPビルド手順](https://github.com/ggml-org/llama.cpp/blob/b8920/docs/build.md#hip)に従い、DLLを含むビルド一式を`vendor/llama.cpp/hip/`へ配置し、`backend = "hip"`に変更します。`setup.ps1 -Backend hip -SkipBinary`も利用できます。

### 推論エンジンの切り替え（Strata）

`server.engine`で推論エンジンを切り替えます。既定の`llama`では、radiantがllama-serverを起動・停止します。`strata`では、利用者が起動した[Strata](https://github.com/Niko1221/Strata)に接続するだけで、起動・停止はしません（接続方式）。プロキシのEoCC・Guard・ツール呼び出しの救済処理は、どちらのエンジンでも同じように動きます。

**前提条件**: Strataを公式の手順で導入し、起動しておきます（radiantはStrataを導入しません）。Strataの公開資料では、Windows＋Radeonでの不具合報告やRAM 32GBで使えるモデルの制限があります。

**手順**

1. llama-serverが動いている場合は停止します。

   ```powershell
   radiant stop
   ```

2. `radiant.toml`を次のように変更します。`port`・`ctx_size`・`parallel`は、Strata側で設定した値に合わせます。

   ```toml
   [server]
   engine = "strata"
   port = 8080        # Strata の待ち受けポート
   ctx_size = 65536   # Strata のコンテキスト長
   parallel = 1       # Strata の同時処理数(proxy.concurrency 以下にはできない)

   [eocc]
   token_estimator = "chars"   # Strata では server は使えない
   ```

3. StrataにAPIキーを設定している場合は、環境変数`STRATA_API_KEY`に設定します。キーは`radiant.toml`に書かないでください（設定内容は`.state`に保存されるため）。
4. 接続を確認します。

   ```powershell
   radiant status
   ```

**期待される結果**: `server.alive`が`true`、`server.managed`が`false`になります。`radiant`で通常どおりClaude Codeが起動します。

**元に戻す手順**: `radiant stop`でproxyを停止し、`engine = "llama"`に戻して`radiant start`を実行します。`radiant stop`はStrataを停止しません。Strataは利用者が停止してください。

**制限事項**

| 項目 | 内容 |
|---|---|
| モデルの指定 | Strata側で設定します。`model_path`・`backend`・`n_cpu_moe`などllama-server用の設定は使いません |
| トークン数の計数 | Strataには`/tokenize`がないため、`token_estimator = "chars"`（概算）だけ使えます |
| `radiant bench` | トークン数は推定値になり、`prompt_tokens_corpus_estimated: true`と記録します。Strataが`timings`をllama.cppと同じ項目名で返さない場合、速度は`null`になります |
| 起動中の切り替え | radiantが起動したllama-serverが動いたまま`engine = "strata"`にすると、同じポートを誤認しないよう起動を拒否します |

## APIと認証

既定の接続先はproxyが`http://127.0.0.1:8082`、llama-serverが`http://127.0.0.1:8080`です。

| エンドポイント | 動作 |
|---|---|
| `POST /v1/messages` | ストリーム／非ストリームの生成 |
| `POST /v1/messages/count_tokens` | 入力トークン推定 |
| `GET /v1/models` | `radiant-local`を返す |
| `GET /healthz` | proxyと上流の状態。認証不要 |
| `POST /admin/shutdown` | 認証付きのproxy停止 |

`/healthz`以外は`.state/token`の値を`Authorization: Bearer …`または`x-api-key`に指定します。トークンをログへ出力しないでください。ランチャーが子プロセスへ渡す接続先・トークン・モデル名を設定するため、通常は手動設定不要です。既存のクラウド用APIキーとプロバイダー選択環境変数は子プロセス環境から取り除きます。Claude Codeのユーザー／組織設定が環境変数を上書きする場合は、そちらも確認してください。

## EoCCとGuard

EoCCは元のタスクと最近のターンを残し、それ以前の履歴を要約します。キャッシュは`.state/eocc/`に保存し、履歴prefixのハッシュが一致したときだけ再利用します。ツール結果の応答もモデルとの往復として数え、追加のユーザー指示がない長いタスクも圧縮します。呼び出しと結果を分断しないよう、必要に応じて保持範囲を広げます。再要約が失敗した場合は既存の有効な要約を残し、キャッシュがなければ元の履歴を使って警告を記録します。要約入力でも画像・文書をプレースホルダーへ置き換えます。短縮できなかった場合や安全な境界がない場合も、元の履歴または既存の要約を使います。

Guardは認証情報へのアクセス、許可外ホストへの通信、パイプ実行、永続化、破壊的操作などを検査します。1件でもブロックした場合はその応答の全ツールを破棄します。`git push --force`は既定で警告です。記録は`.state/guard.log`のJSON Linesに保存し、認証情報らしい文字列をマスクします。

**Guardはヒューリスティックな警告装置であり、サンドボックスではありません。** 難読化や別名、未知のツールなどで回避できます。`--dangerously-skip-permissions`は使わず、Claude Codeの権限確認を有効にしてください。機密情報を扱う環境ではOSの通信制限や隔離環境を併用してください。トークンのACLは別ユーザーからの読み取りを制限しますが、同じOSユーザーで動く他プロセスを隔離するものではありません。

## ログとトラブルシューティング

`.state/logs/server.log`と`proxy.log`に実行ログを出します。リクエストごとに処理時間、キュー待ち、初回トークン、トークン数、ツール数、圧縮・Guard結果を記録します。本文は既定では記録しません。`LOG_BODIES=1`はデバッグ用で、機密情報を含み得るリクエスト・応答本文（ストリームはSSE）を`.state/logs/bodies/`へ保存します。

モデルのロード失敗・VRAM不足は`radiant logs server`で確認し、`n_cpu_moe`を増やすか、`ctx_size`と並列数を下げます。ポート競合は既存プロセスを自動停止せずエラーにします。コンテキスト超過はEoCC閾値・保持ターン数・出力上限を見直してください。

画像・文書入力は`[image omitted]`に置き換え、thinking出力とサーバー側ツールは除去します。Claude Codeとの互換性は本プロジェクト側で維持するものであり、小型ローカルモデルの精度や複雑なタスクの完遂はClaudeと同等とは限りません。初回導入にはネット接続が必要です。導入後の推論はローカルですが、Claude Codeが実行するツールによる通信は別途制御してください。

## 検証とベンチマーク

```powershell
uv sync --locked
uv run pytest
uv run ruff check
uv run ruff format --check src tests
uv run radiant bench --output .state/bench/qwen30b.json
```

テストは実モデルを必要としません。HTTPモック、SSEの切断・キュー待ち、Guard、EoCCと、ローカルの偽推論サーバーを使った子プロセスの起動・再利用・停止を検証します。

`bench`は約20Kトークンの固定プロンプト、生成速度、10件のツール選択とJSON引数の正確性を測定します。ツールは実行しません。prefill／生成の速度はllama-serverが返す`timings`を記録し、返されない値は`null`です。[docs/BENCH.md](docs/BENCH.md)に比較手順と未測定項目があります。

ロールバック時は`radiant stop`後に、このプロジェクト内の`vendor/`、`models/`、`.state/`、`.venv/`を削除してください。モデルは大きいため、再利用予定があれば残してください。

## 現状と制約

- 個人の検証用プロジェクトです。動作確認はWindows 11＋RX 9070 XTの1台だけで、他のGPU・OSでは未確認です。
- ローカルモデルのため、1回の応答に数十秒かかります。対話的に使うより、`radiant -p`や`radiant loop`でまとまった作業を任せる用途に向きます。遅さがGUI由来かモデル由来かの比較（CLIとの同一タスク計測）は未実施です。
- 既定モデルは暫定で、9B〜14Bなど他のモデルとの比較は未実施です。
- ライセンスは未設定です。

## 参照した一次資料

- [Claude Codeの環境変数](https://code.claude.com/docs/en/env-vars)と[ゲートウェイ接続](https://code.claude.com/docs/en/llm-gateway-connect)
- [llama.cpp b8920](https://github.com/ggml-org/llama.cpp/releases/tag/b8920)と[server API](https://github.com/ggml-org/llama.cpp/blob/b8920/tools/server/README.md)
- [GGUFモデル配布元](https://huggingface.co/ggml-org/Qwen3-Coder-30B-A3B-Instruct-GGUF/tree/ef85c7f175f00be8af4e1de0c14e59ce7e5d0db3)
- [You don't need long context](https://arxiv.org/abs/2611.05306)
