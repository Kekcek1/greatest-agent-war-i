# Журнал PoC

## 2026-12-24 — смоук: сервер + 1 headless-клиент

### Найдено в PrismLauncher (`/home/co-maintainer/.local/share/PrismLauncher`)

- Инстанс `instances/26.4.1`, версия `meta/net.minecraft/26.4.1.json`, лог запуска есть (`logs/latest.log`).
- Клиентский jar: `libraries/com/mojang/minecraft/26.4.1/minecraft-26.4.1-client.jar` (42.6 МБ).
- Libraries (Maven): `libraries/`, ассеты: `assets/indexes/36.json` + `assets/objects/` (~475 МБ).
- Java 25: `java/java-runtime-epsilon/bin/java` — OpenJDK 25.0.5.1 LTS (Microsoft). `javac` есть.
- Server.jar 26.4.1 не нужен: `horizon-prepare --prism-dir` подставил client jar за server side.

### Подготовка ресурсов (выполнено)

```sh
cd tmp/horizon-bin/client
JAVA_HOME=/home/co-maintainer/.local/share/PrismLauncher/java/java-runtime-epsilon \
./horizon-prepare --prepare --prism-dir /home/co-maintainer/.local/share/PrismLauncher \
  --java-home "$JAVA_HOME" --complete
```

- Выход: `.local/horizon-client/26.4.1/`, 712 МБ со звуками (5232 файла, 384.8 МБ), `--check` → exit 0.
- Время: ~9 с prepare + звуки.

### Сервер

```sh
cd tmp/aw-poc/server
ln -sfn .../tmp/horizon-bin/client/.local/horizon-client/26.4.1 resources
horizon-server init --eula --offline --world survival --seed 12345 --port 25565 \
  --whitelist --player Agent01 --op Agent01 --yes
horizon-server start
```

- `init` нашёл движок рядом (`tmp/horizon-bin/server/horizon-engine`), ресурсы — `./resources`.
- Старт ~1.3 с, TPS 20.2, MSPT 1.0 мс, RAM 0.34 ГБ (idle). Античит включён по умолчанию.

### Headless-клиент

```sh
CFG=tmp/horizon-bin/client; RES=$PWD/$CFG/.local/horizon-client/26.4.1
$CFG/horizon-client --resources "$RES" --headless --control --control-socket tmp/aw-poc/agent1.sock \
  --server 127.0.0.1:25565 --name Agent01 \
  --game-dir tmp/aw-poc/agent01/game --home tmp/aw-poc/agent01/home --player-dir tmp/aw-poc/agent01/player
```

- Зашёл на сервер, `horizon-ctl --socket ... state` → `screen: playing`, position `[90.5, 139.0, -32.5]`, health 20.
- Сервер: `1 of 20 players: Agent01, 625 chunks loaded`, TPS 20.0, RAM 0.44 ГБ.
- `horizon-ctl --socket ... mcp` → **107 инструментов** (`state`, `goto`, `break`, `place`, `attack`, `inventory`,
  `events`, `wait_for`, `screenshot`, `camera_path`, `launch`, …).
- Память процесса: `horizon-client` (headless) **~406 МБ RSS**, `horizon-engine` (сервер) ~424 МБ,
  супервизор `horizon-server` ~8 МБ. CPU: клиент ~0.17 ядра, сервер ~0.2 ядра в простое.
- `quit` и `stop` отработали чисто, процессов не осталось.

### Вывод

Стек запускается: сервер + headless-клиент + управление по control socket/MCP. 8 клиентов по памяти —
~3.3 ГБ на клиентов + ~0.5–1 ГБ сервер, на 31 ГБ RAM помещается с запасом. Дальше: 8 клиентов, `mcp` на
каждого, замер под нагрузкой.
