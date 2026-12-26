const DEFAULT_TIMEOUT = 12000;

async function getJson(url) {
  const response = await fetch(url, { signal: AbortSignal.timeout(5000) });
  if (!response.ok) throw new Error(`HTTP ${response.status} ${url}`);
  return response.json();
}

export async function listPages(cdpUrl) {
  const list = await getJson(`${cdpUrl}/json/list`);
  return list.filter((target) => target.type === "page");
}

async function browserCall(cdpUrl, method, params = {}) {
  const version = await getJson(`${cdpUrl}/json/version`);
  const ws = new WebSocket(version.webSocketDebuggerUrl);
  const id = 1;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      try { ws.close(); } catch {}
      reject(new Error(`CDP timeout: ${method}`));
    }, DEFAULT_TIMEOUT);
    ws.onopen = () => ws.send(JSON.stringify({ id, method, params }));
    ws.onmessage = (event) => {
      let message;
      try { message = JSON.parse(event.data); } catch { return; }
      if (message.id !== id) return;
      clearTimeout(timer);
      try { ws.close(); } catch {}
      if (message.error) reject(new Error(`CDP ${method}: ${message.error.message || JSON.stringify(message.error)}`));
      else resolve(message.result);
    };
    ws.onerror = () => {
      clearTimeout(timer);
      reject(new Error(`CDP WebSocket error: ${method}`));
    };
  });
}

/**
 * Находит вкладку Telegram Web с нужным чатом или создаёт отдельную фоновую вкладку.
 * Личный профиль Chrome не используется: CDP слушает только Agents (127.0.0.1:9222).
 */
export async function ensureChatTarget(cdpUrl, { chatUrl, chatId, chatTitle }) {
  const hash = `#${chatId}`;
  const pick = (pages) => pages.find((page) => {
    if (!page.url || !page.url.includes("web.telegram.org")) return false;
    if (page.url.includes(hash)) return true;
    return chatTitle && page.title === chatTitle;
  });
  let pages = await listPages(cdpUrl);
  const existing = pick(pages);
  if (existing) return existing;
  const created = await browserCall(cdpUrl, "Target.createTarget", { url: chatUrl, background: true });
  const targetId = created?.targetId;
  for (let attempt = 0; attempt < 12; attempt++) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    pages = await listPages(cdpUrl);
    const found = pages.find((page) => page.id === targetId) || pick(pages);
    if (found) return found;
  }
  throw new Error("Telegram Web: вкладка чата не появилась");
}

export async function evaluateOnPage(page, expression, { timeoutMs = DEFAULT_TIMEOUT, awaitPromise = true } = {}) {
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  const id = 1;
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (fn, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      try { ws.close(); } catch {}
      fn(value);
    };
    const timer = setTimeout(() => finish(reject, new Error(`CDP Runtime.evaluate timeout: ${page.title || page.id}`)), timeoutMs);
    ws.onopen = () => {
      ws.send(JSON.stringify({
        id,
        method: "Runtime.evaluate",
        params: { expression, returnByValue: true, awaitPromise },
      }));
    };
    ws.onmessage = (event) => {
      let message;
      try { message = JSON.parse(event.data); } catch { return; }
      if (message.id !== id) return;
      if (message.error) return finish(reject, new Error(`CDP: ${message.error.message || JSON.stringify(message.error)}`));
      const result = message.result;
      if (result?.exceptionDetails) {
        const detail = result.exceptionDetails.exception?.description || result.exceptionDetails.text || "exception";
        return finish(reject, new Error(`JS: ${String(detail).slice(0, 400)}`));
      }
      return finish(resolve, result?.result?.value);
    };
    ws.onerror = () => finish(reject, new Error(`CDP WebSocket error: ${page.title || page.id}`));
  });
}

/**
 * Будит фоновую вкладку: снимает frozen/background lifecycle и включает focus-emulation,
 * чтобы Telegram Web обновлял DOM новыми сообщениями при скрытой вкладке.
 */
export async function activatePage(page, { timeoutMs = 5000 } = {}) {
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  const commands = [
    { id: 1, method: "Page.setWebLifecycleState", params: { state: "active" } },
    { id: 2, method: "Emulation.setFocusEmulationEnabled", params: { enabled: true } },
  ];
  return new Promise((resolve, reject) => {
    let settled = false;
    const seen = new Set();
    const finish = (fn, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      try { ws.close(); } catch {}
      fn(value);
    };
    const timer = setTimeout(() => finish(reject, new Error(`CDP activate timeout: ${page.title || page.id}`)), timeoutMs);
    ws.onopen = () => {
      for (const command of commands) ws.send(JSON.stringify(command));
    };
    ws.onmessage = (event) => {
      let message;
      try { message = JSON.parse(event.data); } catch { return; }
      if (!message.id) return;
      seen.add(message.id);
      if (seen.size >= commands.length) finish(resolve, true);
    };
    ws.onerror = () => finish(reject, new Error("CDP activate WebSocket error"));
  });
}
