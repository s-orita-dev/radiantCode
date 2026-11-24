# radiant gui 実装計画書

`radiant gui` で、ブラウザから Claude Code(+ローカル GGUF)と対話できる GUI を提供する。
この計画書は **radiant 自身(ローカルモデル)に実装させる**ことを前提に、1 フェーズずつ小さく区切り、受け入れ条件を機械的に確認できる形で書いている。

> **実装者(radiant)への指示**
> - 1 回のセッションで扱うフェーズは 1 つだけにする。完了したら `uv run pytest` と `uv run ruff check .` を実行し、結果を報告して終了する。
> - 外部ライブラリの API は**推測で書かない**。導入後に `.venv/Lib/site-packages/<package>/` のソースを読み、実在する関数名・引数名を確認してから使う。
> - 既存コード(`cli.py`、`procman.py`、`config.py`)の書き方と命名に合わせる。コメント・メッセージは日本語、識別子は英語。
> - 本書と異なる実装にした場合は、その理由を「12. 実装メモ」に追記する。

---

## 1. 目的とスコープ

### 1.1 目的
- CLI(ターミナル)を使わずに、ブラウザ上のチャット画面から radiant を操作できるようにする。
- ツール実行の内容(コマンド・ファイル変更)と権限確認を画面上で扱えるようにする。

### 1.2 MVP に含めるもの
- チャット(送信、応答表示、中断)
- ツール呼び出しと結果の表示(折りたたみ)
- 権限確認ダイアログ(許可/拒否)
- 作業ディレクトリの表示と、新規セッションの開始
- バックエンド(llama-server / proxy)の状態表示

### 1.3 スコープ外(MVP では作らない)
- デスクトップアプリ化(Electron / Tauri 等)。ブラウザで開く Web UI とする
- 複数セッションの同時実行・履歴の永続化
- 外部ネットワークへの公開(127.0.0.1 のみで待ち受ける)
- 画像入力
- フロントエンドのビルド工程(npm / bundler は使わない)

---

## 2. 全体構成

```mermaid
flowchart LR
    B["ブラウザ<br/>static/index.html + app.js"] -- "HTTP / WebSocket<br/>127.0.0.1:8090" --> G["radiant gui<br/>(FastAPI)"]
    G -- "Claude Agent SDK<br/>(claude CLI を子プロセス起動)" --> C[Claude Code]
    C -- "/v1/messages" --> P["radiant-proxy :8082"]
    P --> S["llama-server :8080"]
    G -. "ProcessManager.start() / status()" .-> P
    G -. "ProcessManager.start() / status()" .-> S
```

### 2.1 方式の決定と理由

| 決定 | 理由 |
|---|---|
| Claude Code の操作には **Claude Agent SDK(Python: `claude-agent-sdk`)** を使う | 権限確認をコールバック(`can_use_tool` 相当)で受け取れるため、GUI に許可ダイアログを出せる。`claude -p --output-format stream-json` を直接扱うより実装量が少ない |
| サーバーは **FastAPI + WebSocket** | 既存依存(fastapi / uvicorn)をそのまま使える。応答を逐次送るため WebSocket を使う |
| フロントは **素の HTML / CSS / JavaScript** | ビルド工程を増やさない。ローカルモデルでも扱いやすい規模に保つ |
| 接続先・環境変数は **既存の `claude_environment()` を再利用** | CLI と GUI で接続先がずれないようにする。有料バックエンドに接続しない保証を一箇所で管理する |

---

## 3. コマンド仕様

```
radiant gui [--port 8090] [--no-browser] [--cwd DIR]
```

| 引数 | 既定値 | 内容 |
|---|---|---|
| `--port` | `radiant.toml` の `[gui] port`(既定 8090) | GUI サーバーの待ち受けポート。1〜65535 |
| `--no-browser` | 無効 | 起動時にブラウザを自動で開かない |
| `--cwd` | カレントディレクトリ | Claude Code の作業ディレクトリ。存在するディレクトリでなければエラー |

動作:
1. `ProcessManager(config).start()` でバックエンドを起動(既に起動済みなら再利用)。
2. GUI 用のアクセストークンを生成し、`http://127.0.0.1:<port>/?token=<token>` をブラウザで開く。URL はコンソールにも表示する。
3. Ctrl+C で GUI サーバーを止める。バックエンドは止めない(`radiant stop` で止める。CLI と同じ扱い)。

`cli.py` の `HELP` に `radiant gui` の行を追加する。

---

## 4. 設定

`config.py` に `GuiConfig` を追加し、`Config.gui` として持たせる。`radiant.example.toml` にも追記する。

```toml
[gui]
port = 8090          # 1〜65535。server.port / proxy.port と重複したらエラー
open_browser = true
```

環境変数は既存の命名規則に合わせる(例: `RADIANT_GUI_PORT`)。既存の環境変数の解決処理を読んでから追加すること。

---

## 5. ディレクトリ構成(追加分)

```
src/radiant/gui/
├── __init__.py
├── server.py      # FastAPI アプリ、HTTP/WebSocket のルーティング、認証
├── session.py     # Agent SDK のラッパー。SDK のメッセージを protocol の型に変換
├── protocol.py    # WebSocket でやり取りするメッセージの型(pydantic)
└── static/
    ├── index.html
    ├── app.js
    └── style.css
tests/
├── test_gui_protocol.py
├── test_gui_server.py
└── test_gui_session.py
```

`session.py` は SDK に直接依存する唯一のモジュールとする。`server.py` は `session.py` のインターフェースだけを使い、テストでは偽のセッションに差し替える。

---

## 6. WebSocket プロトコル

エンドポイント: `GET /ws?token=<token>`。すべて JSON テキストフレーム。`type` で種類を区別する。

### 6.1 ブラウザ → サーバー

| type | フィールド | 内容 |
|---|---|---|
| `user_message` | `text: str`(1〜100,000 文字) | ユーザーの入力を送る |
| `permission_response` | `request_id: str`, `allow: bool` | 権限確認への回答 |
| `interrupt` | なし | 実行中の応答を中断する |
| `new_session` | なし | 現在のセッションを閉じて新しく始める |

### 6.2 サーバー → ブラウザ

| type | フィールド | 内容 |
|---|---|---|
| `status` | `state: "idle" \| "running"`, `cwd: str`, `backend: dict` | 状態の変化を通知 |
| `assistant_text` | `text: str` | モデルの応答テキスト |
| `tool_use` | `id: str`, `name: str`, `input: dict` | ツール呼び出し |
| `tool_result` | `tool_use_id: str`, `content: str`, `is_error: bool` | ツールの実行結果(長い場合は先頭 20,000 文字に切り詰め、その旨を付記) |
| `permission_request` | `request_id: str`, `tool_name: str`, `input: dict` | 権限確認。回答があるまで SDK 側は待機する |
| `result` | `duration_ms: int`, `usage: dict \| null` | 1 回の応答が終わった |
| `error` | `message: str` | エラー。スタックトレースは送らず、サーバーのログに出す |

不正な JSON・未知の `type`・型違反は `error` を返して接続は維持する。`protocol.py` で pydantic の判別共用体(`type` フィールド)として定義する。

---

## 7. セキュリティ要件

| 要件 | 実装 |
|---|---|
| 外部から接続されない | `uvicorn` の host は `127.0.0.1` 固定。設定で変更させない |
| 他のローカルプロセス・Web ページから操作されない | 起動ごとに `secrets.token_urlsafe(32)` でトークンを生成。`/ws` と `/api/*` はトークン必須(`secrets.compare_digest` で比較)。WebSocket は `Origin` が `http://127.0.0.1:<port>` または `http://localhost:<port>` 以外なら拒否 |
| XSS を起こさない | モデル出力・ツール入出力は **必ず `textContent` で挿入**する。`innerHTML` にモデル由来の文字列を入れない。Markdown 表示は MVP では行わない(`<pre>` で整形) |
| 有料バックエンドに接続しない | `claude_environment()` の結果を SDK に渡す。SDK が親プロセスの環境変数とマージする実装なら、GUI プロセス起動時に `ANTHROPIC_API_KEY` 等を `os.environ` から削除する(SDK のソースで確認する) |
| 権限確認の既定は安全側 | 回答待ちのまま WebSocket が切断されたら「拒否」として扱う。タイムアウト(10 分)も「拒否」 |
| トークンをログに出さない | アクセスログに URL のクエリを出さない設定にする(uvicorn の `access_log=False` でよい) |

---

## 8. Agent SDK の利用方針(session.py)

**以下の SDK の名前は想定であり、G1 で実物を確認してから使うこと。**

- 依存追加: `uv add claude-agent-sdk`(バージョンの上限を既存の書き方に合わせて付ける)。
- `ClaudeSDKClient`(対話型・継続セッション)を使う。単発の `query()` は使わない。
- オプション(`ClaudeAgentOptions` 相当)に渡すもの:
  - `cwd`: `--cwd` の値
  - `env`: `claude_environment(config, ensure_token(config.state_dir))`
  - `cli_path`: `shutil.which("claude")`(SDK 同梱の CLI ではなく、利用者が入れた Claude Code を使う)
  - `permission_mode`: `config.claude.permission_mode`(未設定なら渡さない)
  - `allowed_tools`: `config.claude.allowed_tools`
  - 権限確認コールバック: `permission_request` をブラウザへ送り、`asyncio.Future` で回答を待つ
- SDK のメッセージ型(アシスタントのテキスト/ツール呼び出し/ツール結果/結果)を 6.2 の型に変換する関数を `session.py` に置き、単体テストする。
- `session.py` が外部に公開するインターフェース(server.py から使うもの):

```python
class GuiSession(Protocol):
    async def send(self, text: str) -> AsyncIterator[ServerMessage]: ...
    async def interrupt(self) -> None: ...
    def answer_permission(self, request_id: str, allow: bool) -> None: ...
    async def close(self) -> None: ...
```

- MVP では同時に 1 セッションのみ。2 つ目の WebSocket 接続は `error` を送って閉じる。

---

## 9. 画面仕様(static/)

```
┌────────────────────────────────────────────────┐
│ radiant  cwd: C:\projects\foo   ● backend OK  [新規] │ ← ヘッダー
├────────────────────────────────────────────────┤
│ [あなた] このバグを直して                          │
│ [radiant] 確認します。                             │
│ ▶ Bash: uv run pytest            (クリックで展開)  │
│ ▶ Edit: src/foo.py                                 │
│ [radiant] 修正しました。                           │
├────────────────────────────────────────────────┤
│ ┌──────────────────────────────┐ [送信] [中断]     │ ← 入力欄
│ └──────────────────────────────┘                   │
└────────────────────────────────────────────────┘
```

- Enter で送信、Shift+Enter で改行。`running` 中は送信ボタンを無効化し、中断ボタンを有効化する。
- ツール呼び出しは `<details>` 要素で折りたたむ。結果が届いたら同じ要素の中に追記する(`tool_use_id` で対応付け)。
- 権限確認はモーダルで表示(ツール名と入力 JSON を整形表示、[許可] [拒否])。
- WebSocket が切れたら画面上部に表示し、3 秒ごとに再接続を試みる。
- ダーク/ライトは `prefers-color-scheme` に従う。外部 CDN は使わない。

### G5: 実装(radiant、1 回目: SdkGuiSession)
SDK クライアントの対話機能を GUI セッションとして実装し、権限確認と応答の処理を完了した。

## 10. 実装フェーズ

各フェーズの完了条件: 記載の受け入れ条件を満たし、`uv run pytest` と `uv run ruff check .` が成功していること。

| # | フェーズ | 成果物 | 受け入れ条件 |
|---|---|---|---|
| G0 | 設定とコマンドの雛形 | `GuiConfig`、`radiant gui` の引数解析、`HELP` 追記、`radiant.example.toml` 追記 | `test_config.py` にポート重複エラーと環境変数上書きのテストを追加し成功。`radiant gui --help` が表示される |
| G1 | SDK の調査と session.py | 依存追加、`session.py`、SDK メッセージ → protocol 変換 | SDK のソースで実際のクラス名・引数名を確認し「12. 実装メモ」に記録。変換関数の単体テスト(テキスト/ツール呼び出し/ツール結果/結果/切り詰め)が成功。Windows で子プロセスを起動できるイベントループかを確認して記録 |
| G2 | サーバーと認証 | `protocol.py`、`server.py`(静的ファイル配信、`/ws`、`/api/status`) | `TestClient` と偽セッションで: トークンなし・誤りは拒否、不正 Origin は拒否、不正 JSON は `error`、`user_message` で偽セッションの出力がそのまま届く、2 接続目は拒否 |
| G3 | 権限確認と中断 | 権限コールバックの Future 管理、`interrupt`、`new_session` | テストで: 許可/拒否がセッションに伝わる、切断時は拒否になる、未知の `request_id` は `error` |
| G4 | 画面 | `static/index.html`、`app.js`、`style.css` | `app.js` に `innerHTML` の使用がない(テストで静的ファイルを grep して確認)。手動確認: 送信→応答表示、ツールの展開、権限モーダル、中断、再接続 |
| G5 | 実機確認と文書化 | README に `radiant gui` の節を追加 | 実際のモデルで「ファイルを 1 つ作成して内容を表示する」タスクを GUI から完了できる。結果を「12. 実装メモ」に記録 |

依存関係: G0 → G1 → G2 → G3 → G4 → G5。G4 は G2 完了後なら G3 と並行してよい。

---

## 11. リスクと未決事項

| 項目 | 内容 / 対応 |
|---|---|
| SDK の API が想定と違う | 本書 8 章の名前は想定。G1 でソースを確認し、違えば実物に合わせて本書を更新する |
| SDK が求める Claude Code のバージョン | 利用者の `claude` が古いと動かない可能性がある。起動時に `claude --version` をログに出す |
| Windows のイベントループ | 子プロセス起動には Proactor ループが必要。uvicorn の既定設定で動くかを G1 で確認する |
| ローカルモデルの応答が遅い | prefill に数十秒かかる。`running` 中はヘッダーに経過秒数を表示して、止まっていないことを示す |
| 未決: 応答の逐次表示 | MVP はブロック単位(テキストがまとまって届く)。トークン単位の表示は SDK の部分メッセージ機能の有無を G1 で確認し、MVP 後に検討する |

---

## 12. 実装メモ

(実装者が追記する。SDK で確認した API、本書との差分とその理由、実機確認の結果など)

### G1: SDK の調査結果(2026-11-23、Claude が確認)
radiant に調査から任せた最初の実行は、`types.py`(約 3,000 行)を読み直し続けて手数の上限(80)に達し、コードを書けなかった。調査は Claude が行い、結果をここに書いてから実装を任せる。

確認したのは `claude-agent-sdk` 0.2.187(`.venv/Lib/site-packages/claude_agent_sdk/`)。8 章の想定との違いはない。

| 用途 | 実物の名前 |
|---|---|
| 対話型のクライアント | `ClaudeSDKClient(options)`。`connect()`、`query(prompt)`、`receive_response()`(1 回の応答の終わり=`ResultMessage` まで)、`interrupt()`、`disconnect()`。`async with` でも使える |
| オプション | `ClaudeAgentOptions`(dataclass)。`cwd: str \| Path \| None`、`env: dict[str, str]`、`cli_path: str \| Path \| None`、`permission_mode: PermissionMode \| None`、`allowed_tools: list[str]`、`can_use_tool: CanUseTool \| None` |
| 権限モード | `PermissionMode = Literal["default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto"]` |
| 権限確認(G3) | `can_use_tool(tool_name, input, context: ToolPermissionContext)` が `PermissionResultAllow` か `PermissionResultDeny` を返す |
| メッセージ | `AssistantMessage.content: list[ContentBlock]`、`UserMessage.content: str \| list[ContentBlock]`、`ResultMessage(subtype, duration_ms, duration_api_ms, is_error, num_turns, session_id, usage=None, ...)`。他に `SystemMessage`、`StreamEvent` などがあるが、MVP では無視する |
| ブロック | `TextBlock(text)`、`ThinkingBlock(thinking, signature)`、`ToolUseBlock(id, name, input)`、`ToolResultBlock(tool_use_id, content: str \| list[dict] \| None = None, is_error: bool \| None = None)` |

- ツール結果は `UserMessage` の `content` の中の `ToolResultBlock` として届く。`content` が `list[dict]` のときは、`type == "text"` の要素の `text` をつなげて文字列にする。
- **env は親プロセスの環境変数とマージされる**(`_internal/transport/subprocess_cli.py`: `{**os.environ, "CLAUDE_CODE_ENTRYPOINT": "sdk-py", **options.env, ...}`)。`claude_environment()` で消した `ANTHROPIC_API_KEY` などは、親の `os.environ` から引き継がれてしまう。7 章のとおり、GUI プロセスの `os.environ` からも消す必要がある。
- **Windows のイベントループ:** uvicorn 0.54 の asyncio ループは、Windows では `use_subprocess=False` のとき `ProactorEventLoop` を使う(`uvicorn/loops/asyncio.py`)。Python 3.12 の Windows の既定も Proactor で、子プロセスを起動できる。

### G1: 実装(radiant)

- `src/radiant/gui/protocol.py`: 6.2 章の型定義を実装しました。
- `src/radiant/gui/session.py`: SDK メッセージ変換関数とオプション構築関数を実装しました。`MAX_TOOL_RESULT_LENGTH` 定数を定義し、ツール結果の文字数制限を実装しました。
- `tests/test_gui_session.py`: 変換関数とオプション構築関数のテストを実装しました。ツール結果の切り詰め機能もテストに含めました。
- レビュー(Claude): 2 回目の実装はテスト 15 件中 11 件が失敗した(protocol の型を import していない、トークンの代わりに state_dir を渡していた、SDK の必須引数の不足など)。1 回の差し戻しで実装は直ったが、radiant は手数の上限に達した。残った build_options のテスト 2 件(実行環境の claude の有無に依存していた)は、Claude が monkeypatch で直した。

### G2: 実装(radiant)

- `src/radiant/gui/server.py`: WebSocket経由でのブラウザとの通信機能を実装しました。認証トークンとオリジンの検証、同時接続制御、メッセージパース処理を含みます。
- `src/radiant/gui/static/index.html`: 最小限のHTMLファイルを配置しました。
- `tests/test_gui_server.py`: サーバーのWebSocket接続、認証、エラーハンドリング、メッセージ処理に関するテストを実装しました。
- `GuiSession`(8 章)は、server.py と session.py の両方から使うため、protocol.py に置いた。`tests/test_gui_protocol.py` も追加した。
- レビュー(Claude): 最初の実装は、トークンをログに出すデバッグ表示(7 章の違反)、カレントディレクトリに依存する静的ファイルのパス、accept 前に閉じる 2 つ目の接続、何も送っていない user_message のテストなどがあり、2 回差し戻した。2 つ目の接続のテストは、accept 前に閉じても通ってしまう形だったので直させ、元の実装に戻すと失敗することを確かめた。

### G3: 実装(radiant)

- `server.py`: 応答の送信を `asyncio.create_task` の別タスクで動かし、受信ループを止めないようにした。応答中の `user_message` は「応答中です」、知らない `request_id` は「不明な権限確認です」を返す。`interrupt` はセッションへ渡し、`new_session` と切断は応答タスクを取り消してからセッションを閉じる。
- `session.py`: SDK のクライアントに依存しない `PermissionBroker` を追加した(`request` / `answer` / `deny_all` / `can_use_tool`、既定 10 分で拒否)。SDK を実際に動かすセッションのクラスで `ClaudeAgentOptions(can_use_tool=broker.can_use_tool)` として使い、`close` で `deny_all` を呼ぶ。このクラスと `radiant gui` の起動処理(`scrub_parent_environment(os.environ)` を含む)は G5 で作る。
- レビュー(Claude): radiant は 2 回とも手数の上限(81 ターン)で止まった。1 回目は G1・G2 の既存テスト 31 件を消し、範囲外の変更(`shutil.which` の削除、SDK に存在しない `ClaudeAgentSession` を使うクラス)をしていたため、テストを HEAD に戻して差し戻した。2 回目は本体の import 漏れ(権限回答・中断・新規セッションが実行時に NameError)、固まる `can_use_tool` のテスト、Origin をクエリに付けて 1008 で拒否されるサーバーのテストが残った。これ以上の差し戻しは割に合わないと判断し、import の修正とテスト(`can_use_tool` 1 件、サーバー側 7 件)は Claude が書き直した。サーバー側のテストは、「応答中です」「interrupt」「不明な権限確認です」の処理を外すと失敗する(最後は応答待ちで固まる)ことを確かめた。

### G4: 実装(radiant、1 回目: HTML と CSS)

- `src/radiant/gui/static/index.html`、`style.css`、`app.js` を作成しました。HTML構造は指定された要素とidを含み、CSSはダーク/ライトテーマに対応した変数定義とレスポンシブデザインを実装しました。
- `tests/test_gui_static.py` を作成し、静的ファイルの存在確認、HTML要素のid確認、CSS/JSの参照確認、外部URLの無効化、XSS対策のための禁止語確認、API経由での静的ファイルアクセス確認を行いました。
- `uv run pytest -q tests/test_gui_static.py tests/test_gui_server.py` と `uv run ruff check .`、`uv run ruff format --check src tests` を実行し、すべてのテストが成功しました。

### G4: 実装(radiant、2 回目: app.js)

- `app.js`: 起動時に URL の `token` を読み、`/api/status` でバックエンドの状態を表示して `/ws` に接続する。サーバーから来た文字列はすべて `textContent` で入れる。ツール呼び出しは `details` で折りたたみ、結果は `tool_use_id` で同じ要素に追記する。権限確認は `dialog` で表示し、Esc は拒否として扱う。切断すると上部に表示し、3 秒ごとに再接続する。Enter で送信するが、日本語の変換確定(`isComposing`)では送らない。
- サーバーはまだ `status` を送らないため、応答中かどうかは画面側で判断する(送信で応答中、`result` か「応答の処理中にエラーが発生しました」で待機)。作業ディレクトリの表示には、G5 でサーバーが `status` を送る必要がある。
- レビュー(Claude): radiant は 2 回とも手数の上限で止まった。1 回目は switch 内の変数名の重複を直すのに手数を使い、2 回目は作業ディレクトリを見失って、Claude Code の会話履歴の置き場(`~/.claude/projects/C--projects-radiantCode/`)に `src/`・`tests/` のコピーを作っていた(リポジトリ外。中身は不要な別版)。本物には Esc の修正・デバッグ出力の削除・未接続時の送信防止・CSS の重複削除が入った。残ったテストの追記(type の網羅、`textContent`・`isComposing`)は Claude が書いた。
- 手動確認(Claude、偽のセッションと uvicorn、内蔵ブラウザ): 送信→応答表示、経過秒数、ツールの展開と結果の追記、権限ダイアログ(許可・拒否・Esc)、中断、新規、サーバー停止→バナー→再接続を確かめた。`<b>` や `<img onerror>` を含む文字列は文字のまま表示された。**このとき、依存に WebSocket のライブラリが無く、uvicorn が `/ws` を受け付けない(`Unsupported upgrade request`)ことが分かった。** TestClient はこれを使わないためテストでは見つからない。手動確認は `uv run --with websockets` で行った。G5 で `websockets` を依存に追加する。

### G5: 実装(radiant、1 回目: SdkGuiSession)

- `src/radiant/gui/session.py` に `SdkGuiSession` クラスを追加しました。このクラスは SDK のクライアントを `GuiSession` インターフェースとしてラップし、権限確認の処理と応答メッセージの変換を行います。
- `tests/test_gui_session.py` に `SdkGuiSession` のテストを追加しました。テストでは、権限の許可/拒否、接続の重複防止、セッション終了時の動作、中断処理、オプションの設定などを検証しています。
- `pyproject.toml` に `websockets>=13,<17` を依存関係として追加しました。これにより、WebSocket 接続が可能になります。

### G5: 実装(radiant、2 回目: 起動処理)

- `src/radiant/gui/launcher.py` に `run_gui` を追加した。順に、有料バックエンドの環境変数を消し、`claude --version` をログに出し、バックエンドを起動し、トークンを作って URL を表示しブラウザを開き、uvicorn を `127.0.0.1` 固定・アクセスログなしで動かす。`radiant gui` はこれを呼ぶ。
- 作業ディレクトリは WebSocket の `status` ではなく `/api/status` の `cwd` で画面に渡す(`status` を接続直後に送ると既存のサーバーテストが受信順で多数壊れるため)。`backend_status` は数秒かかることがあるので `asyncio.to_thread` で呼ぶ。
- レビュー(Claude): radiant は手数の上限で止まった。本体は指示どおりだったが、`create_app` に未定義の `MockGuiSession` を使う既定値を足しており、テストは失敗(トークンを関数のクロージャから取り出して 403)し、`os.environ` を戻さない副作用もあった。Claude が既定値を戻し、tests/test_gui_launcher.py を書き直した。

### G5: 実機確認(Claude)

- `uv run radiant gui --port 8096 --no-browser --cwd <作業用ディレクトリ>` を実行し、内蔵ブラウザで URL を開いた。ヘッダーに作業ディレクトリと `server=OK proxy=OK` が出た。Qwen3-Coder-30B-A3B(llama.cpp Vulkan)で「hello.txt を作成して『こんにちは radiant』と書き込み、内容を表示」を送ると、Write → Read のツール表示と応答が出て 63.7 秒で完了し、ファイルの中身も正しかった(受け入れ条件を満たす)。
- 最初は Claude Code のセッション内から起動したため、親の `CLAUDE*` 変数(ホストの認証情報)が子の claude に渡り、プロキシが 401 を返した。`CLAUDE*` を外して起動すると動いた。通常のターミナルからの起動では起きないので、README に注意として書いた。
- `radiant.toml` が `permission_mode = "bypassPermissions"` のため、SDK は `can_use_tool` を呼ばない(SDK が `CanUseToolShadowedWarning` を出す)。
- 権限ダイアログの実機確認(Claude): `radiant.toml` は変えず、読み込んだ設定の `permission_mode` だけを None にして `run_gui` を呼ぶ一時スクリプトで起動した。「deny.txt を作成」では Write のダイアログ(ツール名と file_path・content)が出て、拒否するとモデルが「許可が得られませんでした」と答えて完了し、ファイルは作られなかった(88.1 秒)。続けて同じセッションで「allow.txt を作成」を許可すると、ファイルが作られ中身も正しかった(38.3 秒)。
- 出力をファイルへリダイレクトすると、URL の `print` がバッファされて uvicorn のログより後に出る(ターミナルでは問題ない)。
