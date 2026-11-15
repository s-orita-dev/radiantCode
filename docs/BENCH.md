# ベンチマーク

2026-11-14時点で、実GGUF・RX 9070 XTによる接続とツール実行は確認済みです（[Ollamaとの動作確認](OLLAMA.md)）。2026-11-15に既定モデルを下記の固定コーパスで測定しました（[測定結果](#測定結果-2026-11-15)）。比較候補（9B〜14B）は未測定です。以下に架空の速度値は記載しません。既定のQwen3-Coder-30B-A3B-Instruct Q4_K_Mは設計の第一候補を採用した暫定値であり、モデル比較による決定は残作業です。

`radiant bench`は llama-server を直接呼ぶ推論単体の測定で、プロキシ(ツール呼び出しの救済処理など)を通りません。Claude Code 経由の実タスクで Ollama と比べる場合は`radiant compare`を使います([OLLAMA.md](OLLAMA.md#自動比較radiant-compare))。

## 確認済み配布情報

| 項目 | 値 |
|---|---|
| GGUF | Qwen3-Coder-30B-A3B-Instruct-Q4_K_M.gguf |
| リポジトリ | ggml-org/Qwen3-Coder-30B-A3B-Instruct-GGUF |
| revision | ef85c7f175f00be8af4e1de0c14e59ce7e5d0db3 |
| ファイルサイズ | 17,988,419,552 bytes（約18.0 GB／16.75 GiB） |
| SHA256 | f6050b4da22869aa3fb9d94bb3314e9fc5a027d4741c1f97761c387d6b2b2335 |
| llama.cpp | b8920 / Windows Vulkan x64 |

配布情報は[Hugging Faceのモデルファイル](https://huggingface.co/ggml-org/Qwen3-Coder-30B-A3B-Instruct-GGUF/blob/ef85c7f175f00be8af4e1de0c14e59ce7e5d0db3/Qwen3-Coder-30B-A3B-Instruct-Q4_K_M.gguf)と[GitHub Release](https://github.com/ggml-org/llama.cpp/releases/tag/b8920)で確認しました。

## 測定方法

1. GPU・ドライバ・RAM・モデル量子化・llama.cppタグを記録する。
2. `radiant.toml`の`model_path`、`n_cpu_moe`、`ctx_size`、`parallel`、`concurrency`を設定する。
3. `uv run radiant stop`後に`uv run radiant bench --output .state/bench/model-name.json`を実行する。
4. バックエンドのロードとウォームアップ後、同じ設定で3回測定する。各回を異なるファイルへ保存する。
5. 9B〜14Bのツール呼び出し対応モデルも同じ条件で測定し、速度・10件のツール精度・必要VRAM／RAMを比較する。

固定コーパスのトークン数は実際の`/tokenize`で確認し、約20Kになるよう繰り返し数を調整します。チャットテンプレートによる追加分を含む入力数は`usage.prompt_tokens`で確認してください。`cache_prompt=false`を指定し、キャッシュの再利用によるprefill速度の過大評価を避けます。

`timings.prompt_per_second`と`timings.predicted_per_second`を記録します。サーバーが返さない場合は未測定（`null`）とし、総処理時間から推測して埋めません。10件のツール評価では、ツール名、JSONとしての解釈、指定した入力値の一致をすべて確認します。操作自体は実行しません。

## 記録表

| モデル／設定 | prefill tok/s | 生成 tok/s | ツール成功率 | VRAM／RAM | 状態 |
|---|---|---|---|---|---|
| Qwen3-Coder-30B-A3B Q4_K_M（n_cpu_moe=20） | 約434 | 約18.1 | 8/10（救済処理込み10/10） | VRAM 16GB／RAM 32GB | 測定済み（2026-11-15） |
| 9B〜14Bの比較候補 | — | — | — | — | 候補選定・実機測定待ち |

本リポジトリの自動テストはHTTP変換・制御の検証であり、実モデルの品質・性能を示すものではありません。

## 測定結果 (2026-11-15)

**環境**

| 項目 | 値 |
|---|---|
| GPU | AMD Radeon RX 9070 XT 16GB（ドライバ 32.0.31035.1003、2026-07-24） |
| CPU | AMD Ryzen 7 9800X3D |
| RAM | 32GB（16GB×2、DDR5-5600） |
| OS | Windows 11 Home 10.0.26200 |
| llama.cpp | b8920（15fa3c493）／Vulkan |
| 設定 | ctx_size=65536、parallel=1、n_gpu_layers=999、n_cpu_moe=20、flash_attn=on、KV q8_0 |

**結果**（入力 20,023トークン、生成 256トークン、`cache_prompt=false`）

| 回 | prefill tok/s | 生成 tok/s | prefill 時間 | ツール成功率 |
|---|---|---|---|---|
| ウォームアップ | 428.0 | 18.08 | — | 8/10 |
| 1 | 435.9 | 18.04 | 45.9秒 | 8/10 |
| 2 | 435.6 | 18.02 | 46.0秒 | 8/10 |
| 3 | 429.4 | 18.26 | 46.6秒 | 8/10 |

- 結果ファイル: `.state/bench/qwen3-coder-30b-q4km-ncpumoe20-{warmup,run1,run2,run3}.json`
- 2回目のみ`elapsed_secs`が101秒でした（他は約61〜65秒）。サーバー側の`prompt_ms`＋`predicted_ms`は他の回と同じ約60秒のため、差の約40秒は推論以外の待ち時間です。原因は未特定です。
- **ツール失敗の内訳**: 3回とも`Write`の2件（hello.py、result.txt）だけが失敗しました。モデルはQwen3-Coder形式のXMLで正しい引数を出力していますが、開始タグ`<tool_call>`が抜けているため、llama-serverが`tool_calls`として解析できず本文として返しています。ツールをWrite 1個だけ渡した場合は成功します。
- この欠落形式はプロキシの救済処理（`toolcall_fallback.py`）の対象です。実際の出力を`FallbackParser`に通し、2件とも正しい`Write`呼び出しとして抽出されることを確認しました。Claude Code経由（プロキシ経由）では10/10相当と見込めますが、`radiant bench`はプロキシを通らないため8/10と記録されます。

## Strata 接続試験 (2026-11-15)

`engine = "strata"` で Strata 0.2.13(エンジン 0.1.59 HIP 版、モデル swift-1.5-iq2_xs)に接続しました。PC は上記と同じです。**この PC では安定して動作せず、計測は完了しませんでした。**

| 試行 | Strata 設定 | 結果 |
|---|---|---|
| 1 | 最大コンテキスト 131072、画像入力 有効 | 入力 18,560 トークンの処理は完了(prefill 116.2 tok/s、生成 16.2 tok/s)。次の要求でエンジンが GPU エラー(`hipblaslt` の `unspecified launch failure (719)`、`verify: layer 2 never rang`)で停止し、Windows ごと固まり強制再起動しました(Kernel-Power 41、BugcheckCode 0)。 |
| 2 | 最大コンテキスト 32768、画像入力 無効 | 短い要求(プロキシ経由)は 4 件とも成功し、Read・Write のツール呼び出しも正常でした。`radiant bench --prompt-tokens 8000` では同じエンジンエラー(`verify: layer 19 never rang`)が起きて 400 を返し、Strata がモデルをアンロードしました。Windows は固まりませんでした。 |

- 実行中、Windows が使えるメモリ(Available)は 117〜490 MB でした。Strata 自身が必要とする 2,560 MB を常に下回っていました(`.state/bench/strata-swift-iq2xs-ctx32k-p8k.memlog.csv`)。`strata.exe` のワーキングセットは約 25 GB で、そのうち自前で確保したメモリは約 8.3 GB でした。
- 結論:RAM 32 GB の Windows・RX 9070 XT では、数千トークン以上の入力で Strata の HIP エンジンが落ちます。Claude Code の固定部分だけで約 2 万トークンあるため、radiant の推論エンジンとしては実用になりません。llama-server(上記)を使い続けます。
