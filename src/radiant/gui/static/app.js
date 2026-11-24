"use strict";

// トークンの取得
const token = new URLSearchParams(location.search).get("token");
if (!token) {
  const banner = document.getElementById("banner");
  banner.textContent = "トークンがありません。radiant gui が表示した URL を開いてください";
  banner.hidden = false;
  // 接続しない
  throw new Error("トークンがありません");
}

// WebSocket URL の構築
const wsUrl = "ws://" + location.host + "/ws?token=" + encodeURIComponent(token);

// 権限確認の待ち行列
const permissionQueue = [];

// ツール要素のマップ
const toolElements = new Map();

// 応答中の状態
let isRunning = false;
let runningTimer = null;

// WebSocket 接続
let ws = null;

// サーバー状態を更新する関数
function updateBackendStatus() {
  fetch("/api/status?token=" + encodeURIComponent(token))
    .then(response => {
      if (response.ok) {
        return response.json();
      } else {
        return Promise.reject(new Error("backend 不明"));
      }
    })
    .then(data => {
      const backend = document.getElementById("backend");
      // backend オブジェクトの各項目を key=value にして空白でつなぐ
      const statusText = Object.entries(data.backend)
        .map(([key, value]) => `${key}=${value}`)
        .join(" ");
      backend.textContent = statusText;
      document.getElementById("cwd").textContent = data.cwd || "";
    })
    .catch(error => {
      console.error("backend 状態の取得に失敗:", error);
      document.getElementById("backend").textContent = "backend 不明";
      document.getElementById("cwd").textContent = "";
    });
}

// 接続関数
function connect() {
  ws = new WebSocket(wsUrl);

  ws.onopen = function(event) {
    const banner = document.getElementById("banner");
    banner.hidden = true;
    updateBackendStatus();
  };

  ws.onclose = function(event) {
    console.log("WebSocket接続が閉じられました。再接続を試みます...");
    const banner = document.getElementById("banner");
    banner.textContent = "接続が切れました。3 秒後に再接続します";
    banner.hidden = false;

    // 応答中の表示を解除
    setRunning(false);

    // 権限確認ダイアログを閉じて待ち行列を空にする
    const dialog = document.getElementById("permission-dialog");
    if (dialog.open) {
      dialog.close();
    }
    permissionQueue.length = 0;

    // 3秒後に再接続
    setTimeout(connect, 3000);
  };

  ws.onmessage = function(event) {
    try {
      const data = JSON.parse(event.data);

      switch (data.type) {
        case "status":
          document.getElementById("cwd").textContent = data.cwd;
          setRunning(data.state === "running");
          break;

        case "assistant_text":
          const messageDiv = document.createElement("div");
          messageDiv.className = "message assistant";
          messageDiv.textContent = data.text;
          document.getElementById("log").appendChild(messageDiv);
          // ログを一番下までスクロール
          const logContainerForTool = document.getElementById("log");
          logContainerForTool.scrollTop = logContainerForTool.scrollHeight;
          break;

        case "tool_use":
          // details.tool 要素を作成
          const details = document.createElement("details");
          details.className = "tool";

          const summary = document.createElement("summary");
          summary.className = "tool-summary";

          // 要約を生成 (command, file_path, pattern, url のうち最初にある値)
          let summaryText = "";
          if (data.input.command) {
            summaryText = data.input.command;
          } else if (data.input.file_path) {
            summaryText = data.input.file_path;
          } else if (data.input.pattern) {
            summaryText = data.input.pattern;
          } else if (data.input.url) {
            summaryText = data.input.url;
          } else {
            // すべてない場合は input をJSON.stringifyして先頭80文字
            summaryText = JSON.stringify(data.input, null, 2).substring(0, 80);
          }

          summary.textContent = `${data.name}: ${summaryText}`;

          const pre = document.createElement("pre");
          pre.textContent = JSON.stringify(data.input, null, 2);

          details.appendChild(summary);
          details.appendChild(pre);

          // IDをキーにマップに保存
          toolElements.set(data.id, details);

          document.getElementById("log").appendChild(details);
          // ログを一番下までスクロール
          const logContainerForResult = document.getElementById("log");
          logContainerForResult.scrollTop = logContainerForResult.scrollHeight;
          break;

        case "tool_result":
          let element = toolElements.get(data.tool_use_id);
          if (!element) {
            // 見つからない場合は新しい tool details を作成
            const details = document.createElement("details");
            details.className = "tool";

            const summary = document.createElement("summary");
            summary.textContent = "ツールの結果";

            const pre = document.createElement("pre");
            pre.className = "tool-result";
            if (data.is_error) {
              pre.classList.add("error");
            }
            pre.textContent = data.content;

            details.appendChild(summary);
            details.appendChild(pre);

            element = details;
            toolElements.set(data.tool_use_id, details);

            document.getElementById("log").appendChild(details);
          } else {
            // 見つかった場合は既存の要素に追記
            const pre = document.createElement("pre");
            pre.className = "tool-result";
            if (data.is_error) {
              pre.classList.add("error");
            }
            pre.textContent = data.content;

            element.appendChild(pre);
          }

          // ログを一番下までスクロール
          const logElementForError = document.getElementById("log");
          logElementForError.scrollTop = logElementForError.scrollHeight;
          break;

        case "permission_request":
          // 待ち行列に追加
          permissionQueue.push(data);

          // ダイアログが開いていない場合、最初のものを表示
          if (!document.getElementById("permission-dialog").open) {
            showNextPermissionRequest();
          }
          break;

        case "result":
          setRunning(false);

          const resultDiv = document.createElement("div");
          resultDiv.className = "message";
          resultDiv.textContent = `完了(${(data.duration_ms / 1000).toFixed(1)} 秒)`;
          document.getElementById("log").appendChild(resultDiv);
          // ログを一番下までスクロール
          const logContainerForError = document.getElementById("log");
          logContainerForError.scrollTop = logContainerForError.scrollHeight;
          break;

        case "error":
          const errorDiv = document.createElement("div");
          errorDiv.className = "message error";
          errorDiv.textContent = data.message;
          document.getElementById("log").appendChild(errorDiv);

          // エラーメッセージが「応答の処理中にエラーが発生しました」のときだけ応答中状態を解除
          if (data.message === "応答の処理中にエラーが発生しました") {
            setRunning(false);
          }

          // ログを一番下までスクロール
          const logElement = document.getElementById("log");
          logElement.scrollTop = logElement.scrollHeight;
          break;

        default:
          console.warn("不明なメッセージタイプ:", data.type);
      }
    } catch (error) {
      console.error("JSONの解析エラー:", error);
    }
  };
}

// 応答中の状態を設定する関数
function setRunning(running) {
  if (running === isRunning) return;

  isRunning = running;

  const sendButton = document.getElementById("send");
  const interruptButton = document.getElementById("interrupt");
  const elapsedSpan = document.getElementById("elapsed");

  if (running) {
    // 応答中
    sendButton.disabled = true;
    interruptButton.disabled = false;

    // 経過時間の表示を開始
    elapsedSpan.textContent = "応答中 0 秒";
    clearInterval(runningTimer);
    let seconds = 0;
    runningTimer = setInterval(() => {
      seconds++;
      elapsedSpan.textContent = `応答中 ${seconds} 秒`;
    }, 1000);
  } else {
    // 応答終了
    sendButton.disabled = false;
    interruptButton.disabled = true;

    // タイマーを停止して経過時間表示をクリア
    clearInterval(runningTimer);
    elapsedSpan.textContent = "";
  }
}

// 次の権限確認要求を表示する関数
function showNextPermissionRequest() {
  if (permissionQueue.length === 0) return;

  const request = permissionQueue[0];
  document.getElementById("permission-tool").textContent = request.tool_name;
  document.getElementById("permission-input").textContent = JSON.stringify(request.input, null, 2);

  const dialog = document.getElementById("permission-dialog");
  dialog.showModal();
}

// ダイアログの閉じたときの処理
document.getElementById("permission-dialog").addEventListener("cancel", function(event) {
  // Escで閉じられた場合も拒否として扱う
  event.preventDefault();
  const request = permissionQueue.shift();
  if (request) {
    ws.send(JSON.stringify({
      type: "permission_response",
      request_id: request.request_id,
      allow: false
    }));
  }

  // ダイアログを閉じる
  this.close();

  // 残りの要求があれば表示
  if (permissionQueue.length > 0) {
    showNextPermissionRequest();
  }
});

// ダイアログの許可ボタン
document.getElementById("permission-allow").addEventListener("click", function() {
  const request = permissionQueue.shift();
  if (request) {
    ws.send(JSON.stringify({
      type: "permission_response",
      request_id: request.request_id,
      allow: true
    }));
  }

  document.getElementById("permission-dialog").close();

  // 残りの要求があれば表示
  if (permissionQueue.length > 0) {
    showNextPermissionRequest();
  }
});

// ダイアログの拒否ボタン
document.getElementById("permission-deny").addEventListener("click", function() {
  const request = permissionQueue.shift();
  if (request) {
    ws.send(JSON.stringify({
      type: "permission_response",
      request_id: request.request_id,
      allow: false
    }));
  }

  document.getElementById("permission-dialog").close();

  // 残りの要求があれば表示
  if (permissionQueue.length > 0) {
    showNextPermissionRequest();
  }
});

// 入力フォームの送信処理
document.getElementById("input-form").addEventListener("submit", function(event) {
  event.preventDefault();

  const input = document.getElementById("input");
  const text = input.value.trim();

  if (!text) return;

  // 応答中またはWebSocketがOPENでなければ何もしない
  if (isRunning || ws.readyState !== WebSocket.OPEN) return;

  // メッセージを送信
  ws.send(JSON.stringify({
    type: "user_message",
    text: text
  }));

  // ユーザーメッセージを表示
  const messageDiv = document.createElement("div");
  messageDiv.className = "message user";
  messageDiv.textContent = text;
  document.getElementById("log").appendChild(messageDiv);

  // 入力欄をクリア
  input.value = "";

  // 応答中に設定
  setRunning(true);

  // ログを一番下までスクロール
  const logElementForInput = document.getElementById("log");
  logElementForInput.scrollTop = logElementForInput.scrollHeight;
});

// 入力欄のキー入力処理
document.getElementById("input").addEventListener("keydown", function(event) {
  // Enterが押されたかつShiftキーが押されていないかつ日本語の変換確定ではない場合
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    document.getElementById("input-form").requestSubmit();
  }
});

// 中断ボタンの処理
document.getElementById("interrupt").addEventListener("click", function() {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: "interrupt" }));
  }
});

// 新規セッションボタンの処理
document.getElementById("new-session").addEventListener("click", function() {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: "new_session" }));
  }

  // ログをクリア
  const log = document.getElementById("log");
  log.replaceChildren();

  // ツール要素と権限待ち行列をクリア
  toolElements.clear();
  permissionQueue.length = 0;

  // ダイアログを閉じる
  const dialog = document.getElementById("permission-dialog");
  if (dialog.open) {
    dialog.close();
  }

  // 応答中状態を解除
  setRunning(false);
});

// 初期接続
connect();