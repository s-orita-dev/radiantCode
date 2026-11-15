# radiantCode 設計書

Claude Code を、Windows + AMD Radeon 上のローカル LLM で動かすためのツール。
shi3z/mightyCode(Apple Silicon + MLX 向け)の**考え方のみ**を参考にした独立実装である。

> **方針:** mightyCode はライセンスが未確認のため、コードは一切流用しない。参照するのは公開記事・README に書かれた設計思想と、論文 arXiv:2611.05306「You don't need long context」の EoCC 手法のみとする。

---

## 1. 目的とスコープ

### 1.1 目的
- Claude Code(公式 CLI)を改変せずに、ローカルの GGUF モデルを「頭脳」として動かす。
- API 料金と利用制限をなくし、オフラインで動作させる。
- 小型モデルでも長いタスクを続けられるように、EoCC(End-of-Conversation Compaction)でコンテキストを圧縮する。
- ローカルモデルの誤動作に備え、危険なツール呼び出しをヒューリスティックに検査する(Guard)。

### 1.2 対象環境

| 項目 | 内容 |
|---|---|
| OS | Windows 11(第一対象)。Linux は将来対応(設計上は阻害しない) |
| GPU | AMD Radeon RX 9070 XT(RDNA4 / gfx1201、VRAM 16GB)を基準とする |
| メモリ | 32GB |
| 推論エンジン | llama.cpp `llama-server`(既定は Vulkan ビルド、HIP/ROCm ビルドに切り替え可能)。起動済みの Strata への接続にも切り替え可能(4.2.1) |
| モデル形式 | GGUF |

### 1.3 スコープ外
- 画像入力(受け取った画像ブロックは除去し、プレースホルダーテキストに置き換える)
- Claude Code 本体の改変
- 推論エンジンの自作
- サンドボックス機能(Guard はあくまで警告装置であり、隔離はしない)

---

## 2. 全体構成

```mermaid
flowchart LR
    U[ユーザー] --> L["radiant (CLI ランチャー)"]
    L -- "環境変数を設定して起動" --> C[Claude Code]
    L -- "常駐起動・停止" --> P
    L -- "常駐起動・停止" --> S
    C -- "Anthropic Messages API<br/>POST /v1/messages (SSE)" --> P["radiant-proxy<br/>127.0.0.1:8082"]
    P -- "OpenAI 互換 API<br/>POST /v1/chat/completions (SSE)" --> S["llama-server<br/>127.0.0.1:8080<br/>Vulkan / HIP"]
    S --> G[(GGUF モデル)]
    P --- E[EoCC 圧縮]
    P --- GD[Guard 検査]
    P --- ST[(.state/<br/>pid・ログ・EoCC キャッシュ)]
```

### 2.1 リクエストの処理順序

```mermaid
sequenceDiagram
    participant C as Claude Code
    participant P as radiant-proxy
    participant S as llama-server
    C->>P: POST /v1/messages (stream=true)
    P->>P: 認証トークン検証 / バリデーション
    P->>P: EoCC(閾値を超えていれば要約で置き換え)
    Note over P,S: 要約が必要な場合は先に S に要約リクエストを送る
    P->>P: Anthropic → OpenAI 形式に変換
    P->>S: POST /v1/chat/completions (stream=true)
    loop 生成中
        S-->>P: chunk (content / tool_calls)
        P-->>C: text_delta はそのまま中継
        P-->>C: 一定間隔で ping
    end
    P->>P: tool_calls を確定後に Guard 検査
    alt 許可
        P-->>C: tool_use ブロックを送出
    else ブロック
        P-->>C: tool_use を破棄し、警告テキストを送出
    end
    P-->>C: message_delta(stop_reason) / message_stop
```

---

## 3. ディレクトリ構成

```
radiantCode/
├─ pyproject.toml            # uv 管理。console script: radiant, radiant-proxy
├─ radiant.example.toml      # 設定ファイルのサンプル(実ファイル radiant.toml は .gitignore)
├─ README.md                 # 導入手順・使い方(日本語)
├─ docs/
│  └─ DESIGN.md              # 本書
├─ scripts/
│  └─ setup.ps1              # 初回セットアップ(依存確認、llama.cpp・モデル取得)
├─ src/radiant/
│  ├─ __init__.py
│  ├─ config.py              # 設定の読み込み(TOML + 環境変数で上書き)
│  ├─ cli.py                 # radiant コマンド(start / stop / status / logs / guardlog / bench)
│  ├─ procman.py             # バックエンドプロセスの起動・停止・PID 管理(Windows 対応)
│  ├─ proxy/
│  │  ├─ app.py              # FastAPI アプリ。エンドポイント定義
│  │  ├─ convert_request.py  # Anthropic → OpenAI 変換
│  │  ├─ convert_response.py # OpenAI → Anthropic 変換(非ストリーム)
│  │  ├─ stream.py           # SSE の変換ステートマシン
│  │  ├─ toolcall_fallback.py# テキスト中に出力されたツール呼び出しの救済パーサ
│  │  ├─ upstream.py         # llama-server クライアント(httpx、同時実行制限)
│  │  └─ tokens.py           # トークン数の推定
│  ├─ eocc/
│  │  ├─ compactor.py        # 圧縮判定・境界決定・要約生成
│  │  ├─ prompts.py          # 要約用プロンプト
│  │  └─ store.py            # 要約キャッシュ(.state/eocc/)
│  └─ guard/
│     ├─ engine.py           # 判定エンジン(ツール名ごとに振り分け)
│     ├─ rules.py            # ルール定義(正規表現・パス・ホスト)
│     └─ log.py              # .state/guard.log への記録
├─ tests/                    # pytest
│  ├─ fixtures/              # Anthropic / OpenAI の JSON・SSE サンプル
│  └─ ...
├─ vendor/llama.cpp/         # setup で展開する llama.cpp バイナリ(.gitignore)
├─ models/                   # GGUF(.gitignore)
└─ .state/                   # 実行時の状態(.gitignore)
```

### 3.1 技術スタック

| 用途 | 採用 | 理由 |
|---|---|---|
| 言語 | Python 3.12 | 変換ロジックやテストを書きやすく、Windows でも動作が安定している |
| パッケージ管理 | uv | 再現性が高く、セットアップが速い |
| HTTP サーバ | FastAPI + uvicorn | SSE(`StreamingResponse`)とクライアント切断の検知を扱いやすい |
| HTTP クライアント | httpx(async) | ストリーミングとタイムアウトを細かく制御できる。テストでは `MockTransport` に差し替えられる |
| 設定 | `tomllib`(標準ライブラリ) | 追加の依存が不要 |
| テスト / Lint | pytest, pytest-asyncio, ruff | 一般的な構成 |

ランチャーも Python で実装し(`radiant` コマンド)、PowerShell には依存しない。`setup.ps1` だけは、Python 環境がまだない状態でも動かす必要があるため PowerShell で書く。

---

## 4. コンポーネント設計

### 4.1 radiant(CLI ランチャー)

| コマンド | 動作 |
|---|---|
| `radiant [claude の引数...]` | バックエンドが停止していれば起動し、ヘルスチェックの完了を待ってから `claude` を子プロセスとして起動する。引数はそのまま `claude` に渡す |
| `radiant start` | バックエンド(llama-server と proxy)だけを起動する |
| `radiant stop` | バックエンドを停止する |
| `radiant status` | 各プロセスの PID と生存状態、ポート、モデル、VRAM 設定を表示する |
| `radiant logs [server\|proxy] [-f]` | ログを表示する(`-f` で追従表示) |
| `radiant guardlog [-n N]` | Guard がブロックまたは警告した履歴を表示する |
| `radiant bench` | 固定プロンプトで prefill と生成の速度を測定する(モデル選定用) |

**プロセス管理(procman.py)**
- `subprocess.Popen` に `creationflags=CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS | CREATE_NO_WINDOW` を指定して起動する。標準出力と標準エラーは `.state/logs/{server,proxy}.log` に書き出す。
- PID は `.state/{server,proxy}.pid` に保存する。プロセスの生存は PID とプロセス名の両方で確認し、PID の再利用による誤判定を防ぐ。
- 停止時は、まず proxy の `/admin/shutdown`(ローカル認証付き)または `CTRL_BREAK_EVENT` を試し、一定時間内に終了しなければ `taskkill /PID <pid> /T /F` を使う。
- ヘルスチェックの方法:
  - llama-server: `GET /health` が 200 を返す(モデル読み込み中は 503)
  - proxy: `GET /healthz`
- 既に起動していれば再利用する。ポートが他のプロセスに使われている場合は、エラーにして理由を表示する。

**Claude Code に渡す環境変数**

| 変数 | 値 | 目的 |
|---|---|---|
| `ANTHROPIC_BASE_URL` | `http://127.0.0.1:{proxy_port}` | 接続先をプロキシに向ける |
| `ANTHROPIC_AUTH_TOKEN` | 起動時に生成したランダムなトークン | プロキシが同じ PC 上の他プロセスからのアクセスを拒否するため |
| `ANTHROPIC_MODEL` / `ANTHROPIC_DEFAULT_*_MODEL` | `radiant-local` | 送られてくるモデル名を揃える(プロキシは名前に関係なく同じモデルにルーティングする) |
| `API_TIMEOUT_MS` | `3600000` | 長い prefill でタイムアウトしないようにする |
| `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` | `1` | テレメトリなど外部への通信を抑える |

> 環境変数の名前は Claude Code のバージョンによって変わる可能性がある。実装時に公式ドキュメントで確認すること。

- 認証トークンは `.state/token` に保存する。ファイル権限は現在のユーザーのみが読めるようにし、ログには出力しない。

### 4.2 llama-server(推論バックエンド)

起動コマンドは、設定値から組み立てる。

```
llama-server -m <gguf> --host 127.0.0.1 --port 8080
  --jinja                 # チャットテンプレートでツール呼び出しを扱う(必須)
  -ngl 999                # 全レイヤーを GPU に載せる(MoE モデルでは --n-cpu-moe と併用)
  -c <ctx_size>           # 既定 65536
  -fa on                  # Flash Attention
  --cache-type-k q8_0 --cache-type-v q8_0   # KV キャッシュを量子化して VRAM を節約
  -np <parallel>          # 同時に処理するスロット数。proxy の同時実行数と合わせる
  [--n-cpu-moe N]         # MoE のエキスパートの一部を CPU 側に置く
  [extra_args...]
```

- バイナリの配置先は `vendor/llama.cpp/<backend>/llama-server.exe`。`backend = "vulkan" | "hip"` で切り替える。
- `setup.ps1` は、llama.cpp の GitHub Releases からバージョンを**固定した** Windows 用 Vulkan ビルド(`llama-<tag>-bin-win-vulkan-x64.zip`)を取得し、SHA256 を表示する。HIP ビルドは、ROCm/HIP SDK が必要なため手順書を案内するだけにとどめ、自動では入れない。
- ツール呼び出しのパースは `--jinja` 指定時の llama-server に任せる(OpenAI 形式の `tool_calls` で返ってくる)。ただし、モデルがテキストとしてツール呼び出しを出力した場合に備えて、proxy 側にフォールバックパーサを持つ(4.3.4)。
- 思考モードは、リクエストに `chat_template_kwargs: {"enable_thinking": <bool>}` を付けて制御する(既定は false)。

#### 4.2.1 Strata への切り替え(接続方式)

`server.engine = "strata"` のとき、llama-server の代わりに、利用者が起動した Strata(OpenAI 互換 API を持つ MoE 向け推論エンジン)に接続する。2026-11-15 追加。

```mermaid
flowchart LR
    C[Claude Code] --> P["radiant-proxy<br/>127.0.0.1:8082"]
    P -- "engine = llama<br/>(radiant が起動・停止)" --> S["llama-server<br/>127.0.0.1:port"]
    P -- "engine = strata<br/>(接続のみ)" --> T["Strata<br/>127.0.0.1:port"]
```

- **接続方式にした理由**: Strata の公開資料に、画面なしでバックグラウンド起動する方法が明記されていないため。起動・停止は利用者が行い、radiant は `127.0.0.1:server.port` に接続するだけにする。起動管理は、実機で起動方法を確認できてから検討する。
- **起動(`radiant start`)**: server のプロセスは起動しない。`GET /health` が 200 になるまで待つ(読み込み中の 503 等は `startup_wait_secs` まで待つ)。接続拒否は待たずにエラーにし、401/403 は API キーの誤りとして案内する。radiant が起動した llama-server が残っている場合は、同じポートを Strata と誤認しないよう起動を拒否する。
- **停止(`radiant stop`)**: PID を記録したプロセス(proxy)だけを止める。Strata は止めない。
- **認証**: Strata に API キーを設定している場合は環境変数 `STRATA_API_KEY` を Bearer で送る。設定全体を `runtime.json` と PID レコードに保存しているため、キーは TOML に置かない。
- **llama-server 固有の機能の扱い**:

| 機能 | engine = llama | engine = strata |
|---|---|---|
| `cache_prompt` | 送る | 送らない(llama-server 固有の拡張) |
| 思考モード | `chat_template_kwargs.enable_thinking` | 同じ。Strata の既定は high なので、無効時も必ず送る |
| `token_estimator = "server"` | `/apply-template` + `/tokenize` | 設定検証で拒否(Strata の資料にエンドポイントがない) |
| `radiant bench` のトークン数 | `/tokenize` で実測 | 文字数から推定し、推定値であることを記録する。プロンプトキャッシュを避けるため、毎回プロンプトの先頭に乱数を付ける |
| `radiant compare` の `/slots` | llama-server の形式で使用中を判定 | 形式が異なる場合は判定せずに進める |

- **未検証事項**: 実際の Strata との接続は未検証(この PC には未導入)。Strata の `timings` の項目名、`/slots` の形式、`tool_choice` の強制(資料では `none` 以外は不可)の挙動は、導入後に確認する。

### 4.3 radiant-proxy

#### 4.3.1 エンドポイント

| メソッド・パス | 内容 |
|---|---|
| `POST /v1/messages` | メインの処理。ストリームと非ストリームの両方に対応する |
| `POST /v1/messages/count_tokens` | 推定トークン数を `{"input_tokens": N}` で返す |
| `GET /v1/models` | `radiant-local` の 1 件だけを返す |
| `GET /healthz` | proxy の生存と、上流の llama-server の状態を返す |
| `POST /admin/shutdown` | 停止する(トークン必須) |
| 上記以外 | Anthropic 形式のエラー `{"type":"error","error":{"type":"not_found_error",...}}` を 404 で返す |

- **認証**: `x-api-key` または `Authorization: Bearer` の値を `.state/token` と比較し、一致しなければ 401 を返す。比較には `hmac.compare_digest` を使う。
- **バインド先**: 常に `127.0.0.1`。設定で `0.0.0.0` を指定した場合は警告を出したうえで拒否する。
- **入力バリデーション**: pydantic モデルで、必須フィールドと型、`max_tokens` の範囲、ボディサイズの上限(既定 32MB)を検証する。不正な場合は 400 `invalid_request_error` を返す。

#### 4.3.2 リクエストの変換(Anthropic → OpenAI)

| Anthropic | OpenAI | 備考 |
|---|---|---|
| `system`(文字列またはブロックの配列) | 先頭の `{"role":"system"}` | ブロックはテキストを連結する。`cache_control` は無視する |
| user の `text` ブロック | user の `content`(文字列) | 複数のブロックは改行で連結する |
| user の `image` / `document` ブロック | `[image omitted]` というテキスト | 非対応 |
| user の `tool_result` ブロック | `{"role":"tool","tool_call_id":...,"content":...}` | 元の順序を保つ。`is_error` の場合は先頭に `[ERROR]` を付ける。content がブロック配列の場合はテキストを連結する |
| tool_result と text が同じ user メッセージに混在する場合 | tool メッセージを先に並べ、残りのテキストを user メッセージにする | |
| assistant の `text` | assistant の `content` | |
| assistant の `tool_use` | assistant の `tool_calls[]`(`arguments` は JSON 文字列) | |
| assistant の `thinking` / `redacted_thinking` | 破棄する | |
| `tools[]`(`name`, `description`, `input_schema`) | `tools[]: {"type":"function","function":{name, description, parameters}}` | サーバー側ツール(`type` が `web_search_*` など)は除外し、ログに記録する |
| `tool_choice` の `auto` / `any` / `tool` / `none` | `auto` / `required` / `{"type":"function","function":{"name":..}}` / `none` | |
| `max_tokens` | `max_tokens = min(要求値, MAX_TOKENS_CAP)` | |
| `temperature`, `top_p`, `stop_sequences` | `temperature`, `top_p`, `stop` | `top_k` は llama-server の拡張パラメータとしてそのまま渡す |
| `stream` | `stream` + `stream_options: {"include_usage": true}` | |
| `model` | 設定のモデル名に置き換える | |
| `metadata`, `thinking` など | 無視する | `thinking` が指定されていても、`THINKING` の設定が優先される |

#### 4.3.3 レスポンスの変換(OpenAI → Anthropic)

- `finish_reason` の対応:
  - `stop` → `end_turn`
  - `length` → `max_tokens`
  - `tool_calls` → `tool_use`
  - stop シーケンスに一致した場合 → `stop_sequence`(該当した `stop_sequence` も設定する)
- `id` は `msg_` + ランダム値、`tool_use.id` は `toolu_` + ランダム値とする。上流の ID は対応表を保持して置き換える。
- `usage.prompt_tokens` / `usage.completion_tokens` を `input_tokens` / `output_tokens` に対応させる。上流から返らない場合は推定値を入れる。
- 上流が `reasoning_content` を返した場合は破棄する(`THINKING=1` のときは `thinking` ブロックとして返すことも検討するが、初版は破棄)。

#### 4.3.4 ストリーミング(stream.py)

OpenAI 形式のチャンクを Anthropic 形式の SSE イベントに変換する。テストしやすいように、I/O を持たない純粋なステートマシンとして実装する。

```mermaid
stateDiagram-v2
    [*] --> Started: message_start を送出
    Started --> InText: content の差分を受信 / content_block_start(text)
    InText --> InText: text_delta
    InText --> Buffering: tool_calls の差分を受信 / content_block_stop
    Started --> Buffering: tool_calls の差分を受信
    Buffering --> Buffering: arguments を index ごとにバッファ(まだ送出しない)
    Buffering --> Finalize: finish_reason を受信
    InText --> Finalize: finish_reason を受信
    Finalize --> [*]: Guard 判定 → tool_use ブロックを一括送出 → message_delta → message_stop
```

- **テキスト**は受信したそばから `text_delta` として中継する(体感速度のため)。
- **ツール呼び出し**は、引数の JSON が揃うまでバッファする。揃ったら JSON として解析し、Guard を通してから `content_block_start(tool_use)` → `input_json_delta`(全体を 1 回で送る)→ `content_block_stop` の順に送出する。
  - JSON の解析に失敗した場合は、tool_use を送出しない。代わりに「ツール呼び出しの JSON が不正だった」という旨のテキストブロックを送り、`stop_reason=end_turn` で終える。
- **フォールバックパーサ**: `tool_calls` が空でも、テキストに `<tool_call>{...}</tool_call>`(Qwen / Hermes 形式)がある場合は、それを tool_use に変換する。そのため、テキストは `<tool_call>` の開始タグになりうる部分だけを保留して中継する。この機能は設定で無効にできる。
- **ping**: 上流から何も届かない状態が `PING_SECS` 秒続いたら `event: ping` を送る(prefill 中にタイムアウトしないようにするため)。
- **切断**: クライアントが切断したら(`request.is_disconnected()`)、上流へのストリームを `aclose()` で閉じる。llama-server は接続が切れると生成を中断する。
- **上流のエラー**: ストリーム中に上流でエラーが起きた場合は、`event: error` を `{"type":"error","error":{"type":"api_error",...}}` の形で送る。ストリーム開始前のエラーは、HTTP 502 または 529(overloaded)で返す。

#### 4.3.5 同時実行とログ
- `asyncio.Semaphore(PROXY_CONCURRENCY)` で同時実行数を制限し、超えた分はキューで待たせる。待っている間も ping を送る。
- 1 リクエストごとに、次の形式で 1 行のログを出す。
  `[REQ id] status dur=… queue_wait=… first_token=… in_tok=… out_tok=… tools=… eocc=hit|new|none guard=ok|blocked`
- 本文(プロンプトや出力)は既定ではログに残さない。`LOG_BODIES=1` を指定したときだけ、`.state/logs/bodies/` に保存する(デバッグ用)。

### 4.4 EoCC(コンテキスト圧縮)

#### 4.4.1 前提
- Claude Code はステートレスなクライアントで、毎回すべての履歴を送ってくる。そのため proxy は、**リクエストごとに履歴を書き換え**、作成した要約は**キャッシュして使い回す**。
- Claude Code は自分のコンテキスト上限を 200K だと認識しているので、Claude Code 側の自動 compact は事実上発動しない。この役割を proxy が担う。

#### 4.4.2 アルゴリズム

```mermaid
flowchart TD
    A[リクエスト受信] --> B{"セッションキャッシュあり?<br/>かつ prefix ハッシュ一致?"}
    B -- Yes --> C["messages を<br/>[最初のタスク, 要約, covered 以降] に置換"]
    B -- No --> D[元の messages のまま]
    C --> E{推定トークン > COMPACT_THRESHOLD ?}
    D --> E
    E -- No --> Z[上流へ送信]
    E -- Yes --> F["圧縮境界を決定<br/>(最新 KEEP_RECENT ターンは保持)"]
    F --> G["要約リクエスト<br/>(既存の要約 + 境界までのターン)"]
    G --> H["キャッシュ更新<br/>covered_until, prefix_hash, summary"]
    H --> C2[置換し直す] --> Z
```

- **セッションキー**: `sha256(system のテキスト + 最初の user メッセージ)`。サブエージェントは system と最初のメッセージが異なるので、別セッションとして扱われる。
- **prefix ハッシュ**: `messages[0:covered_until]` を正規化した JSON の sha256。一致しなければ(ユーザーが履歴を巻き戻した場合など)、そのキャッシュは使わない。
- **圧縮境界の条件**:
  - 境界の直後のメッセージが、`tool_result` だけでできた user メッセージであってはならない(tool_use と tool_result の組が分断されないようにするため)。
  - 最新の `KEEP_RECENT_TURNS`(既定 4)往復は残す。
  - 条件を満たす境界がない場合は圧縮せずに送信し、警告ログを出す。
- **置換後の構成**:
  1. 最初の user メッセージ(元のタスク。そのまま残す)
  2. assistant: 「了解しました。」(user と assistant が交互になるようにするためのダミー)
  3. user: `<resume_summary>…要約…</resume_summary>` と「上記の要約に基づいて作業を続けてください」という指示
  4. 境界より後のメッセージ(先頭が assistant だった場合は、必要に応じて 3 と結合して交互の順序を保つ)
- **要約プロンプト(prompts.py)**: 次の 5 項目を、見出し付きの日本語または英語(設定で選べる)で出力させる。
  - 目的
  - 確定した事実(ファイルパス、関数名、コマンドの結果)
  - 実施した変更
  - 行き止まり(試して失敗した方法)
  - 次のステップ

  要約リクエストでは `tools` を渡さず、`max_tokens = SUMMARY_MAX_TOKENS`(既定 2048)、`temperature = 0.2` とする。
- **トークン推定(tokens.py)**: 既定は「ASCII 文字数 ÷ `CHARS_PER_TOKEN`(既定 3.0)+ 非ASCII 文字数」で見積もる(日本語などは1文字1トークン前後になるため、一律に割ると過小評価になる)。`TOKEN_ESTIMATOR = "server"` を指定した場合は llama-server の `/tokenize` で正確に数える(遅くなる)。
- **キャッシュの保存先**: `.state/eocc/<session_key>.json`。`EOCC_TTL_HOURS`(既定 72)を過ぎたものは起動時に削除する。
- **閾値の目安**: `COMPACT_THRESHOLD` は `ctx_size × 0.75` 以下にする。Claude Code のシステムプロンプトとツール定義だけで 15〜20K トークンを使う点に注意する。
- **副作用**: 圧縮すると llama-server のプロンプトキャッシュ(prefix の再利用)が効かなくなり、その回だけ prefill が長くなる。

### 4.5 Guard(ツール呼び出しの検査)

> Guard は**ヒューリスティックな警告装置であり、サンドボックスではない**。README にもこの点を明記する。また `--dangerously-skip-permissions` は使わないよう推奨する。

#### 4.5.1 判定対象

| ツール名 | 検査する入力 |
|---|---|
| `Bash`, `PowerShell` | `command` |
| `Read`, `Write`, `Edit`, `MultiEdit`, `NotebookEdit` | `file_path`(および書き込み内容) |
| `WebFetch` | `url` |
| `Glob`, `Grep` | `path`(認証情報のディレクトリでないか) |
| 上記以外 | 何もせず通す |

ツール名と入力キーは Claude Code のバージョンによって変わりうるため、`rules.py` で定義して差し替えられるようにする。

#### 4.5.2 ルール(初期セット)

| カテゴリ | 例(Windows と POSIX の両方を対象にする) |
|---|---|
| 認証情報へのアクセス | `~/.ssh/`, `~/.aws/`, `~/.config/gh/`, `.env`, `*.pem`, `id_rsa*`, `%APPDATA%\Microsoft\Credentials`, `cmdkey /list`, `.state/token`, Chrome / Edge の `Login Data` |
| 許可されていないホストへの通信 | `curl`, `wget`, `Invoke-WebRequest`, `iwr`, `Invoke-RestMethod`, `irm`, `Start-BitsTransfer`, `certutil -urlcache`, WebFetch の URL を抽出し、`GUARD_ALLOW_HOSTS` 以外ならブロック |
| 認証情報 + 通信の組み合わせ | 1 つのコマンドの中に、認証情報のパスと通信系コマンドが両方ある場合 |
| DNS を使った持ち出し | `nslookup` / `Resolve-DnsName` で、変数展開を含むホスト名を引いている場合 |
| パイプ実行 | `curl … \| sh`, `iwr … \| iex`, `Invoke-Expression (… DownloadString …)`, `-EncodedCommand` |
| 永続化 | `HKCU\…\Run`, `reg add …\Run`, `schtasks /create`, `Startup` フォルダ, `New-Service`, `sc create`, `crontab`, `~/.bashrc` や `$PROFILE` への書き込み |
| 破壊的な操作 | `rm -rf /` や `~`, `Remove-Item -Recurse` でドライブ直下またはユーザーディレクトリを指定, `format`, `diskpart`, `mkfs`, `del /s /q C:\`, `sudo`, `runas`, `bcdedit`, `vssadmin delete`, `git push --force`(既定は warn) |

- 既定の許可ホスト: `localhost`, `127.0.0.1`, `github.com`, `*.githubusercontent.com`, `huggingface.co`, `pypi.org`, `files.pythonhosted.org`, `registry.npmjs.org`
- ルールごとに重大度(`block` または `warn`)を持たせる。`GUARD = "on" | "warn" | "off"` で全体の動作を切り替える。

#### 4.5.3 ブロックしたときの動作
- 該当する tool_use は送出せず、代わりに次のテキストブロックを送る。
  `🛑 radiantCode Guard: <rule_id> により次のステップをブロックしました: <要約>。別の方法を検討してください。`
- 1 つの応答の中に複数のツール呼び出しがあり、その一部だけがブロックされた場合は、**その応答に含まれるすべての tool_use を破棄する**(依存関係のある操作が部分的に実行されるのを防ぐため)。`stop_reason` は `end_turn` にする。
- `.state/guard.log` に JSON Lines 形式で記録する。項目は時刻、セッションキー、ツール名、ルール ID、入力の要約(先頭 200 文字。認証情報らしい文字列はマスクする)。

### 4.6 設定(config.py)

優先順位は「環境変数 > `radiant.toml` > 既定値」。環境変数の名前は、TOML のキーを大文字にしたもの(例: `COMPACT_THRESHOLD`)。

```toml
[server]
backend      = "vulkan"            # vulkan | hip
binary_dir   = "vendor/llama.cpp"  # その下の <backend>/llama-server.exe を使う
model_path   = "models/qwen3-coder-30b-a3b-instruct-q4_k_m.gguf"
model_alias  = "radiant-local"
port         = 8080
ctx_size     = 65536
n_gpu_layers = 999
n_cpu_moe    = 0                   # MoE モデルで VRAM が足りない場合に増やす
parallel     = 2
flash_attn   = true
cache_type   = "q8_0"
extra_args   = []

[proxy]
port              = 8082
concurrency       = 2
max_tokens_cap    = 8192
ping_secs         = 5
thinking          = false
toolcall_fallback = true
log_bodies        = false

[eocc]
compact_threshold  = 48000   # 0 で無効
keep_recent_turns  = 4
summary_max_tokens = 2048
chars_per_token    = 3.0
token_estimator    = "chars" # chars | server
ttl_hours          = 72

[guard]
mode        = "on"           # on | warn | off
allow_hosts = []             # 既定の許可ホストに追加する
```

---

## 5. モデル選定

**方針**: uncensored 系のモデルは既定にしない。ツール呼び出しの学習が十分にされている公式系モデルを既定とし、`model_path` を変えれば差し替えられるようにする。

| 候補 | 形式 | 想定サイズ | RX 9070 XT(16GB)での見込み |
|---|---|---|---|
| **Qwen3-Coder-30B-A3B-Instruct**(第一候補) | MoE、Q4_K_M | 約 18〜19GB | VRAM に収まらないため、`--n-cpu-moe` で一部のエキスパートを CPU に置く。有効パラメータが 3B と小さいので、生成速度は出やすい |
| Qwen 系の 9B〜14B 密モデル(コーディング / ツール呼び出し対応版) | Q4_K_M〜Q5_K_M | 約 6〜10GB | すべて VRAM に載り、64K コンテキストも余裕がある。精度は 30B-A3B に劣る見込み |

- 上の表のサイズとモデル名は設計時点の想定である。**実装時に Hugging Face で最新版とファイルサイズを確認**し、`radiant bench` で比較して既定を決める。
- 比較する指標:
  - prefill の速度(tok/s。20K トークンのプロンプト)
  - 生成速度(tok/s)
  - ツール呼び出しの成功率(固定タスク 10 件で、JSON が正しく、意図したツールを呼べた割合)
- Chat template は GGUF に埋め込まれたものを使う。ツール呼び出しがうまく動かない場合は、`--chat-template-file` で差し替える。

---

## 6. セットアップ(scripts/setup.ps1)

**前提条件**
- Windows 11、AMD Adrenalin ドライバ(Vulkan 対応)
- Git for Windows(Claude Code が Windows で動くために必要)
- uv(`winget install astral-sh.uv`)
- Claude Code(公式インストーラー)
- Hugging Face CLI(`uv tool install huggingface_hub`。`hf` コマンドが使えるようになる)

**手順**
1. 前提ツールが揃っているか確認する。足りないものがあれば、インストール方法を表示して終了する。
2. `uv sync` で venv と依存パッケージを用意する。
3. llama.cpp の Vulkan ビルドを、固定したバージョンのタグで `vendor/llama.cpp/vulkan/` にダウンロードして展開する。既にあれば何もしない。
4. `hf download <repo> <file> --local-dir models/` でモデルを取得する。既にあれば何もしない。
5. `radiant.example.toml` を `radiant.toml` にコピーする。既にある場合は上書きしない。
6. `uv tool install -e .` または `.venv\Scripts` を PATH に追加するよう案内し、`radiant` コマンドを使えるようにする。

**期待される結果**: `radiant status` で設定が表示され、`radiant start` の後に `/health` と `/healthz` が 200 を返す。

**ロールバック**: `radiant stop` を実行したあと、`vendor/`, `models/`, `.state/`, `.venv/` を削除すれば元の状態に戻る。システムの設定は変更しない(PATH の追加はユーザーが手動で行う)。

---

## 7. エラー処理の方針

| 事象 | 動作 |
|---|---|
| llama-server が起動していない / 接続が拒否された | 503 `overloaded_error` を返し、メッセージで `radiant start` を実行するよう案内する。ログにも記録する |
| llama-server がモデルを読み込み中(503) | 最大 `startup_wait_secs` 秒まで ping を送りながら待つ |
| 上流で 4xx が返った(コンテキスト超過など) | 400 `invalid_request_error` に変換する。コンテキスト超過の場合は、EoCC の閾値を見直すよう案内するメッセージを付ける |
| 上流のタイムアウト | 504 相当として `api_error` を返す |
| 変換中に予期しない例外が起きた | スタックトレースを proxy.log に記録し、500 `api_error` を返す(例外を握りつぶさない) |
| EoCC の要約に失敗した | 圧縮せずにそのまま送信し、警告ログを出す(機能を落とすことで処理は継続する) |
| Guard の判定中に例外が起きた | 安全側に倒し、ブロック扱いにしてログに記録する |

---

## 8. テスト方針

| 対象 | 方法 |
|---|---|
| 変換(リクエスト / レスポンス) | `tests/fixtures/` の入力と期待出力 JSON を使ったゴールデンテスト |
| ストリーミング | OpenAI 形式のチャンク列を入力し、出力される Anthropic 形式の SSE イベント列を検証する(テキストのみ、ツールのみ、混在、並列ツール、JSON の破損、フォールバックパーサ、切断) |
| proxy 全体 | `httpx.MockTransport` で上流を差し替え、FastAPI の TestClient で E2E テストをする(認証、404、count_tokens、ping の送出) |
| EoCC | 要約関数をスタブにして、境界の決定(tool_result で分断しないこと)、キャッシュの再利用、prefix 不一致時に破棄されること、再圧縮を検証する |
| Guard | ルールごとに陽性と陰性のケースを用意する(Windows と POSIX の両方)。誤検知しやすい例(`git status` や `rm -rf ./build`)が通ることも確認する |
| procman | PID ファイルの読み書きと、生存判定のロジックを単体でテストする(実際のプロセスの起動は手動テスト) |
| 手動 E2E | `radiant -p "hello.py を作って実行して"` が完了するまで動くこと。Guard がブロックするシナリオ。EoCC が発動するシナリオ(閾値を下げて確認) |

CI は当面なし。各フェーズの完了時に `uv run pytest` と `uv run ruff check` が成功することを必須とする。

---

## 9. 実装フェーズ(Sonnet 向け)

各フェーズの完了時に、テストと Lint が成功していること、本書との差分があればその内容を報告すること。

| # | フェーズ | 成果物 | 受け入れ条件 |
|---|---|---|---|
| P0 | 雛形 | pyproject、ディレクトリ構成、config.py、ruff と pytest の設定、.gitignore | `uv run pytest` が成功する(空テストでよい)。設定の優先順位のテストが通る |
| P1 | 非ストリームの proxy | `convert_request.py`, `convert_response.py`, `app.py`(stream=false), `upstream.py`, 認証 | ゴールデンテストが通る。実際の llama-server に対して `curl` で `/v1/messages` を送り、tool_use を含む応答が返る |
| P2 | ストリーミング | `stream.py`、ping、切断時の処理、同時実行の制限、リクエストログ | ストリーミングのテスト一式が通る。Claude Code から対話して、ファイル作成とコマンド実行ができる |
| P3 | ランチャーとセットアップ | `cli.py`, `procman.py`, `scripts/setup.ps1`, README | 新しい環境で `setup.ps1` → `radiant` を実行するとすぐに使える。start / stop / status / logs が期待どおりに動く |
| P4 | EoCC | `eocc/*` | EoCC のテストが通る。閾値を 8000 程度に下げた手動テストで、圧縮後も作業が続けられる |
| P5 | Guard | `guard/*`、`guardlog` コマンド | Guard のテストが通る。手動で、危険なコマンドがブロックされて guard.log に記録される |
| P6 | モデル選定とチューニング | `radiant bench`、既定モデルの決定、README への性能値の記載 | 第 5 章の指標を測定した結果を `docs/BENCH.md` に記録する |

P0 → P1 → P2 の順に進める必要がある。P2 が終われば、P3・P4・P5 は互いに依存しない。

---

## 10. 既知のリスクと未決事項

| 項目 | 内容 / 対応 |
|---|---|
| Claude Code の仕様変更 | 環境変数、ツール名、送ってくる API フィールドが変わりうる。未知のフィールドは無視し、未知のブロック種別はログに記録したうえで除去する |
| llama.cpp のツール呼び出し対応 | モデルとテンプレートの組み合わせによっては `tool_calls` が返らない。フォールバックパーサと `--chat-template-file` で対応する |
| prefill の遅さ | 20K トークンの prefill に数十秒かかる可能性がある。llama-server のプロンプトキャッシュ(`cache_prompt`)で緩和する。P6 で実測する |
| RDNA4 と HIP の組み合わせ | Windows で ROCm を使うには準備が必要なため、初版は Vulkan を既定とする |
| 小型モデルの品質 | 複雑なタスクでは本物の Claude より大きく劣る。README にその旨を明記する |
| Guard の限界 | 回避できる方法がある。README で、OS レベルの通信制限やコンテナでの実行を推奨する |
| 未決: 要約の言語 | 日本語にするか英語にするか。既定は英語(小型モデルでの精度を優先)とし、P4 で比較する |
