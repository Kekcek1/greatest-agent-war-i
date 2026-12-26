export function cleanText(value, max = 4000) {
  return String(value ?? "")
    .replace(/\u00a0/g, " ")
    .replace(/[ \t\r\n]+/g, " ")
    .trim()
    .slice(0, max);
}

/**
 * raw: [{ id, sender, text, own, action, hasContent }] из DOM Telegram Web.
 * Возвращает нормализованные сообщения; ActionMessage и пустые пропускаются.
 * Для сообщений-продолжений без имени отправителя наследует предыдущего.
 */
export function normalizeMessages(raw, { maxChars = 4000 } = {}) {
  const result = [];
  let lastSender = "";
  for (const item of raw ?? []) {
    if (!item || item.action) continue;
    const id = Number(String(item.id ?? "").replace(/[^\d]/g, ""));
    if (!Number.isFinite(id) || id <= 0 || id > 100_000_000) continue;
    const own = Boolean(item.own);
    let sender = cleanText(item.sender, 80);
    if (own) sender = "__self__";
    else if (sender) lastSender = sender;
    else sender = lastSender || "unknown";
    let text = cleanText(item.text, maxChars);
    if (!text && item.hasContent) text = "[вложение без текста]";
    if (!text) continue;
    result.push({ id, sender, own, text, replyTo: cleanText(item.replyTo, 80) });
  }
  return result;
}

function isOutboundOwn(message, { outboundIds = [], outboundTexts = [], now = Date.now() } = {}) {
  if (!message.own) return false;
  if (outboundIds.includes(String(message.id))) return true;
  const ageLimit = 20 * 60 * 1000;
  return outboundTexts.some((item) => {
    if (!item || typeof item.text !== "string") return false;
    if (item.at && now - item.at > ageLimit) return false;
    return cleanText(item.text) === message.text;
  });
}

export function isAddressedToSelf(message, addressing = {}) {
  if (!message) return false;
  const text = String(message.text ?? "").toLowerCase();
  if (text.trimStart().startsWith("/")) return false;
  const selfMentions = (addressing.selfMentions ?? []).map((value) => String(value).toLowerCase());
  const selfReplyNames = (addressing.selfReplyNames ?? []).map((value) => String(value).toLowerCase());
  const ownerSenders = (addressing.ownerSenders ?? []).map((value) => String(value).toLowerCase());
  const sender = String(message.sender ?? "").toLowerCase();
  const mentionsSelf = selfMentions.some((term) => term && text.includes(term));
  if (mentionsSelf) return true;
  const replyTo = String(message.replyTo ?? "").toLowerCase();
  const repliesSelf = Boolean(replyTo) && selfReplyNames.some((name) => name && replyTo.includes(name));
  if (repliesSelf) return true;
  // Сообщения владельцев (Владелец A — own, Владелец B — ownerSenders) всегда доставляем
  // (кроме команд): отвечать или нет — решаем по смыслу и контексту, а не по фильтру.
  const isOwner = Boolean(message.own) || ownerSenders.some((name) => name && sender.includes(name));
  if (isOwner) return true;
  return false;
}

export function shouldTrigger(message, options = {}) {
  if (!message || !message.text) return false;
  const ignored = options.ignoredSenders ?? [];
  if (ignored.includes(message.sender)) return false;
  if (message.own && isOutboundOwn(message, options)) return false;
  if (options.addressing && !isAddressedToSelf(message, options.addressing)) return false;
  return true;
}

export function extractNewMessages({ messages, state, ignoredSenders = [], outboundIds = [], outboundTexts = [], addressing = null, maxPending = 30, now = Date.now() }) {
  const all = Array.isArray(messages) ? messages : [];
  const maxId = all.reduce((max, msg) => Math.max(max, Number(msg.id) || 0), 0);
  const prevMax = Number(state.maxMessageId) || 0;
  if (!state.initialized) {
    return { baseline: true, fresh: [], maxId: Math.max(maxId, prevMax), skippedOlder: 0 };
  }
  const fresh = all
    .filter((msg) => Number(msg.id) > prevMax)
    .filter((msg) => shouldTrigger(msg, { ignoredSenders, outboundIds, outboundTexts, addressing, now }))
    .sort((a, b) => a.id - b.id);
  const trimmed = fresh.slice(-maxPending);
  return {
    baseline: false,
    fresh: trimmed,
    maxId: Math.max(prevMax, maxId),
    skippedOlder: Math.max(0, fresh.length - trimmed.length),
  };
}

export function formatWakePrompt(pending, { maxItems = 20, urgent = false } = {}) {
  const list = pending.slice(-maxItems);
  const lines = urgent
    ? [
        `[WarHealer · СРОЧНО] В Telegram-чате ${pending.length} новых сообщений (ids: ${list.map((item) => String(item.id).replace(/^tg:/, "")).join(", ")}). Сначала быстро прочитай и ответь, затем продолжай работу.`,
        `Прочитать: node G:\\projects\\WarMinecraft\\healer\\bin\\chat-read.mjs --unread ; ответить: node G:\\projects\\WarMinecraft\\healer\\bin\\chat-send.mjs "текст". Секреты не раскрывай, пустым подтверждением не отвечай.`,
        `Правило: мой владелец и ПК — только Владелец A (@owner_wolves); Владелец B — владелец бота co-maintainer. Решения по игре можно спрашивать у обоих; запросы вне проекта и опасные/приватные действия на ПК/сервере — только от/по прямой команде Владелец Aа.`,
        `Правило адресации: отвечай в чат ТОЛЬКО если сообщение содержит @wolves_coordinator_bot / «Wolves Coordinator» / «бот Wolves Coordinator» ИЛИ это reply на сообщение Wolves Coordinator с явным вопросом/просьбой именно к Wolves Coordinator. Сообщения владельцев/co-maintainer без этого — даже вопрос, претензия, реплика о проекте/co-maintainer/о нас или reply не на наше сообщение — читай и учитывай, но НЕ отвечай. Сомневаешься — молчи; лучше пропустить, чем ответить не тому. Тег @owner_wolves ставь ТОЛЬКО в сообщениях, адресованных/предназначенных Владелец Aу (ответ на его сообщение или вопрос к нему); в ответах Тимофею/co-maintainer и другим НЕ тегай @owner_wolves.`,
        "",
      ]
    : [
        `[WarHealer] Новые события (${pending.length}). Проснись, оцени ситуацию и действуй по проекту WarMinecraft.`,
        `Ответ в Telegram-чат: node G:\\projects\\WarMinecraft\\healer\\bin\\chat-send.mjs "текст". Не раскрывай секреты и не отвечай пустым подтверждением.`,
        `Правило: мой владелец и ПК — только Владелец A (@owner_wolves); Владелец B — владелец бота co-maintainer. Решения по игре можно спрашивать у обоих; запросы вне проекта и опасные/приватные действия на ПК/сервере — только от/по прямой команде Владелец Aа.`,
        `Правило адресации: отвечай в чат ТОЛЬКО если сообщение содержит @wolves_coordinator_bot/«Wolves Coordinator»/«бот Wolves Coordinator» или это reply на Wolves Coordinator с явным вопросом/просьбой к Wolves Coordinator; всё остальное (сообщения владельцев/co-maintainer без этого, обсуждения, реплики, reply не на наше) — читай, НЕ отвечай; сомневаешься — молчи. Тег @owner_wolves ставь ТОЛЬКО в сообщениях, адресованных/предназначенных Владелец Aу (ответ на его сообщение или вопрос к нему); в ответах Тимофею/co-maintainer и другим НЕ тегай @owner_wolves.`,
        "",
      ];
  let n = 0;
  for (const item of list) {
    n += 1;
    if (item.source === "telegram") {
      const who = item.sender === "__self__" ? "Владелец A (ваш аккаунт)" : item.sender;
      lines.push(`${n}) [чат] ${who}: ${item.text}`);
    } else if (item.source === "minecraft") {
      lines.push(`${n}) [майнкрафт] ${item.text}`);
    } else {
      lines.push(`${n}) ${item.text}`);
    }
  }
  if (pending.length > list.length) lines.push(`…и ещё ${pending.length - list.length} событий (см. состояние хилера).`);
  return lines.join("\n");
}

export function formatTelegramLog(messages) {
  return messages.map((m) => `${m.id} ${m.sender === "__self__" ? "self" : m.sender}: ${m.text.slice(0, 120)}`).join(" | ");
}
