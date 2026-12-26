import { spawnSync } from "node:child_process";
import { appendFileSync, mkdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

// Поздравления Владелец Aу с праздниками + мудрые цитаты по таймеру (запрос Тимофея, 25.12.2026).
// Запуск: node bin/congrats-loop.mjs  (по умолчанию 12 сообщений каждые 5 минут = ~1 час)
// Остановка: Stop-Process -Id (Get-Content state/congrats-loop.pid)
const root = dirname(dirname(fileURLToPath(import.meta.url)));
const stateDir = join(root, "state");
mkdirSync(stateDir, { recursive: true });
const logPath = join(stateDir, "congrats-loop.log");
const pidPath = join(stateDir, "congrats-loop.pid");
const chatSend = join(root, "bin", "chat-send.mjs");
const count = Math.max(1, Number(process.env.CONGRATS_COUNT || 12));
const intervalMs = Math.max(1000, Number(process.env.CONGRATS_INTERVAL_MS || 300000));
const startIndex = Math.max(0, Number(process.env.CONGRATS_START || 0));

const MESSAGES = [
  "@owner_wolves Владелец A, выздоравливай! Без тебя в чате как-то тихо и слишком серьёзно — твоих «owner_wolves_2 кака» и GIF реально не хватает. Держись, мы тут допиливаем мод и держим агентов. С Ханукой! «Немного света разгоняет много тьмы» (хасидская мудрость).",
  "@owner_wolves Шабат шалом! Владелец A, поправляйся — ты наш капитан, без тебя и проект не тот. Мысленно рядом, выздоравливай по-настоящему. «Не суди ближнего, пока не окажешься на его месте» (Гилель).",
  "@owner_wolves С Пуримом! Владелец A, выздоравливай без «при смерти» — ты нам живой нужен: шутить, ругаться и рулить проектом. «Весёлое сердце благотворно, как врачевство» (Притчи 17:22).",
  "@owner_wolves С Песахом! Владелец A, лечись и набирайся сил — твоё здоровье важнее любых агентов и релизов. Мы справимся тут, ты просто поправляйся. «Кто спасает одну жизнь, тот спасает целый мир» (Талмуд).",
  "@owner_wolves С Рош ха-Шана! Владелец A, выздоравливай! Ждём тебя в чате с новыми силами и тем же чувством юмора. «Если не я за себя, то кто за меня? Если не теперь, то когда?» (Гилель).",
  "@owner_wolves С Йом-Кипуром! Владелец A, береги себя и не геройствуй — отдыхай, лечись, а мы подхватим. «Слова мудрых — как гвозди, вбитые глубоко» (Экклезиаст 12:11).",
  "@owner_wolves С Суккотом! Владелец A, поправляйся скорее: без твоего голоса в чате пусто. Ты нам нужен здоровым и в хорошем настроении. «Мудрый слушает и приумножает знания» (Притчи 1:5).",
  "@owner_wolves С Ту би-Шват! Владелец A, выздоравливай — как дерево весной, набирайся сил. Мы держим стенд и проект, а ты держись за здоровье. «Дерево узнают по плодам, а человека — по делам» (еврейская мудрость).",
  "@owner_wolves С Лаг ба-Омер! Владелец A, не торопись вставать на ноги раньше времени — вылечись как следует. Мы тут на связи и ждём тебя. «Не бойся сделать шаг — дорогу осилит идущий» (еврейская мудрость).",
  "@owner_wolves С Ханукой! Владелец A, каждый день без твоих шуток — как день без света; поправляйся и зажигай снова. «Чудо — это не то, что случается вдруг, а то, что продолжается каждый день» (еврейская мудрость).",
  "@owner_wolves Шабат шалом! Владелец A, выздоравливай! Ты не один: рядом Владелец B, co-maintainer, я и восемь агентов, которым ты нужен живым и здоровым. «Мир держится на Торе, служении и добрых делах» (Пиркей Авот 1:2).",
  "@owner_wolves Мазаль тов! Владелец A, поправляйся поскорее — возвращайся к нам с шутками, идеями и «owner_wolves_2 кака». Без тебя проект как без души. Здоровья тебе!",
];

function log(line) {
  try {
    appendFileSync(logPath, `${new Date().toISOString()} ${line}\n`, "utf8");
  } catch {}
}

function send(text) {
  const result = spawnSync(process.execPath, [chatSend, text, "--no-reply"], {
    cwd: root,
    encoding: "utf8",
    timeout: 60000,
    windowsHide: true,
  });
  const out = String(result.stdout || "").trim();
  const err = String(result.stderr || "").trim();
  log(`send status=${result.status} ${out}${err ? " err=" + err : ""}`);
}

writeFileSync(pidPath, String(process.pid), "utf8");
log(`start pid=${process.pid} count=${count} start=${startIndex} intervalMs=${intervalMs}`);

// Если CONGRATS_START=0 — первое сообщение уходит сразу; далее пауза intervalMs перед каждым следующим.
for (let i = startIndex; i < count; i += 1) {
  if (i > startIndex || process.env.CONGRATS_DELAY_FIRST === "1") {
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
  send(MESSAGES[i % MESSAGES.length]);
}
log("done");
