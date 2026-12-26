function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

/**
 * Превращает простой Markdown-текст агента в безопасный Telegram HTML.
 * Поддерживает: **жирный**, __курсив__, `код`, ```блок кода```, списки «- …»/«• …».
 * Строки сохраняются; пустые строки — абзацы. HTML в исходном тексте экранируется.
 */
export function toTelegramHtml(markdown) {
  let text = String(markdown ?? "")
    .replace(/\r\n?/g, "\n")
    .replace(/[ \t]+/g, " ")
    .replace(/[ \t]+\n/g, "\n")
    .trim();
  if (!text) return "";
  if (text.length > 3500) text = `${text.slice(0, 3499).trimEnd()}…`;

  // Блоки кода ```...``` (могут быть многострочными): экранируем содержимое.
  const codeBlocks = [];
  text = text.replace(/```(?:[a-z0-9_+-]+)?\n?([\s\S]*?)```/gi, (_, code) => {
    const index = codeBlocks.length;
    codeBlocks.push(`<pre>${esc(code.replace(/\n$/, ""))}</pre>`);
    return `\u0000CODE${index}\u0000`;
  });

  // Экранируем весь остальной текст, затем включаем разрешённую разметку.
  let html = esc(text);
  html = html.replace(/`([^`\n]+)`/g, (_, code) => `<code>${code}</code>`);
  html = html.replace(/\*\*([^*\n][^*]*?)\*\*/g, (_, inner) => `<b>${inner}</b>`);
  html = html.replace(/__([^_\n][^_]*?)__/g, (_, inner) => `<i>${inner}</i>`);

  // Списки: «- пункт» или «• пункт» → «• пункт»; заголовки «## …» → жирная строка.
  html = html
    .split("\n")
    .map((line) => {
      const bullet = line.match(/^\s*(?:[-*•])\s+(.*)$/);
      if (bullet) return `• ${bullet[1]}`;
      const heading = line.match(/^#{1,4}\s+(.*)$/);
      if (heading) return `<b>${heading[1]}</b>`;
      const numbered = line.match(/^\s*(\d+)[.)]\s+(.*)$/);
      if (numbered) return `${numbered[1]}. ${numbered[2]}`;
      return line;
    })
    .join("\n");

  // Возвращаем блоки кода.
  html = html.replace(/\u0000CODE(\d+)\u0000/g, (_, index) => codeBlocks[Number(index)] ?? "");
  return html.replace(/\n{3,}/g, "\n\n").trim();
}
