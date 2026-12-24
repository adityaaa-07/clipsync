export function createKeepAlive({ getSocket, isActive, reconnect, onStatus }) {
  let pingTimer = null;
  let pongTimer = null;
  let queue = [];

  function stop() {
    clearInterval(pingTimer);
    clearTimeout(pongTimer);
    pingTimer = null;
    pongTimer = null;
  }

  function pingNow() {
    if (!isActive()) return;
    const ws = getSocket();
    if (!ws || ws.readyState !== 1) {
      reconnect();
      return;
    }
    try {
      ws.send(JSON.stringify({ type: "ping" }));
    } catch {
      reconnect();
      return;
    }
    clearTimeout(pongTimer);
    pongTimer = setTimeout(() => {
      if (isActive()) reconnect();
    }, 4500);
  }

  function markPong() {
    clearTimeout(pongTimer);
    pongTimer = null;
  }

  function sendOrQueue(payload) {
    const ws = getSocket();
    if (ws && ws.readyState === 1) {
      ws.send(JSON.stringify(payload));
      return true;
    }
    queue.push(payload);
    if (queue.length > 20) queue.shift();
    if (isActive()) reconnect();
    return false;
  }

  function flush() {
    const ws = getSocket();
    while (queue.length && ws && ws.readyState === 1) {
      ws.send(JSON.stringify(queue.shift()));
    }
  }

  function start() {
    stop();
    pingTimer = setInterval(pingNow, 15000);
    onStatus?.("Connected");
  }

  function wake() {
    if (isActive()) pingNow();
  }

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") wake();
  });
  window.addEventListener("focus", wake);
  window.addEventListener("online", wake);
  window.addEventListener("pageshow", wake);

  return { start, stop, markPong, pingNow, sendOrQueue, flush };
}
