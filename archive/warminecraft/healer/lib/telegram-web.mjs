import { activatePage, ensureChatTarget, evaluateOnPage } from "./cdp.mjs";
import { normalizeMessages } from "./parse.mjs";

function snapshotExpression(chatId, maxChars) {
  return `(() => {
    const middle = document.querySelector("#MiddleColumn");
    const items = middle ? Array.from(middle.querySelectorAll(".message-list-item")) : [];
    const raw = items.map((element) => {
      const className = String(element.className || "");
      const content = element.querySelector(".message-content");
      const isAction = /\\bActionMessage\\b/.test(className) || !content;
      let sender = "";
      const title = element.querySelector(".message-title-name");
      if (title) sender = (title.textContent || "").trim();
      let text = "";
      if (content) {
        const clone = content.cloneNode(true);
        clone.querySelectorAll(".MessageMeta, .message-time, .message-subheader, .message-title, .reactions, .Reaction, .message-reply, .message-reactions").forEach((node) => node.remove());
        text = (clone.textContent || "").replace(/\\u00a0/g, " ").replace(/[ \\t\\r\\n]+/g, " ").trim().slice(0, ${Number(maxChars) || 4000});
      }
      let replyTo = "";
    const subheader = element.querySelector(".message-subheader");
    if (subheader) {
      const embedded = subheader.querySelector(".embedded-sender") || subheader.querySelector(".embedded-sender-wrapper");
      if (embedded) replyTo = (embedded.textContent || "").trim();
    }
    return {
        id: element.getAttribute("data-message-id") || "",
        sender,
        text,
        replyTo,
        own: /(?:^|\\s)own(?:\\s|$)/.test(className),
        action: isAction,
        hasContent: Boolean(content),
      };
    });
    return JSON.stringify({
      url: location.href,
      title: document.title || "",
      chatId: ${JSON.stringify(chatId)},
      raw,
    });
  })()`;
}

/**
 * Читает DOM вкладки Telegram Web. Возвращает нормализованные сообщения.
 */
export async function pollTelegram({ cdpUrl, chatUrl, chatId, chatTitle, maxMessageChars = 4000, timeoutMs = 12000 }) {
  const page = await ensureChatTarget(cdpUrl, { chatUrl, chatId, chatTitle });
  try {
    await activatePage(page);
    await new Promise((resolve) => setTimeout(resolve, 150));
  } catch {}
  const value = await evaluateOnPage(page, snapshotExpression(chatId, maxMessageChars), { timeoutMs });
  let snapshot;
  try {
    snapshot = JSON.parse(String(value ?? "{}"));
  } catch {
    throw new Error("Telegram Web: некорректный снимок DOM");
  }
  const isChat = snapshot.url?.includes(`#${chatId}`) || snapshot.title === chatTitle;
  if (!isChat) throw new Error(`Telegram Web: открыт другой чат (${snapshot.title || snapshot.url})`);
  return {
    pageId: page.id,
    url: snapshot.url,
    title: snapshot.title,
    messages: normalizeMessages(snapshot.raw, { maxChars: maxMessageChars }),
  };
}

/**
 * Отправляет текст в открытый чат через composer Telegram Web (ProseMirror + Enter).
 * Возвращает id отправленного сообщения, если удалось его найти в DOM.
 */
export async function sendTelegramText({ cdpUrl, chatUrl, chatId, chatTitle, text, timeoutMs = 20000 }) {
  const page = await ensureChatTarget(cdpUrl, { chatUrl, chatId, chatTitle });
  const clean = String(text ?? "").replace(/\r?\n+/g, " ").trim();
  if (!clean) throw new Error("пустой текст");
  if (clean.length > 3500) throw new Error("текст длиннее 3500 символов");
  const expression = `(async () => {
    const text = ${JSON.stringify(clean)};
    const editor = document.querySelector("#editable-message-text");
    if (!editor) return JSON.stringify({ ok: false, error: "no-editor" });
    editor.focus();
    const inserted = document.execCommand("insertText", false, text);
    await new Promise((resolve) => setTimeout(resolve, 250));
    const current = document.querySelector("#editable-message-text");
    const event = new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true, view: window });
    current.dispatchEvent(event);
    await new Promise((resolve) => setTimeout(resolve, 1800));
    const items = Array.from(document.querySelectorAll("#MiddleColumn .message-list-item"));
    const own = items.filter((item) => /(?:^|\\s)own(?:\\s|$)/.test(String(item.className || "")));
    const norm = (value) => String(value || "").replace(/\\u00a0/g, " ").replace(/[ \\t\\r\\n]+/g, " ").trim();
    let found = null;
    for (const item of own.slice().reverse()) {
      const content = item.querySelector(".message-content");
      if (!content) continue;
      const clone = content.cloneNode(true);
      clone.querySelectorAll(".MessageMeta, .message-time, .message-subheader, .message-title").forEach((node) => node.remove());
      const messageText = norm(clone.textContent);
      if (messageText && (messageText === norm(text) || messageText.includes(norm(text)) || norm(text).includes(messageText))) {
        found = { id: Number(item.getAttribute("data-message-id") || 0), text: messageText.slice(0, 200) };
        break;
      }
    }
    return JSON.stringify({ ok: true, inserted: Boolean(inserted), defaultPrevented: Boolean(event.defaultPrevented), found, editorText: norm(document.querySelector("#editable-message-text")?.textContent || "").slice(0, 120) });
  })()`;
  const value = await evaluateOnPage(page, expression, { timeoutMs, awaitPromise: true });
  let result;
  try { result = JSON.parse(String(value ?? "{}")); } catch { throw new Error("Telegram Web: непонятный ответ отправки"); }
  if (!result.ok) throw new Error(`Telegram Web: не удалось отправить (${result.error || "unknown"})`);
  return { ...result, pageId: page.id };
}
