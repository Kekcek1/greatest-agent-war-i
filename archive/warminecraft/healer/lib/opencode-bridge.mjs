import { existsSync, readFileSync } from "node:fs";

/**
 * Мост к OpenCode: использует штатный клиент открытого бота (opencode-bot),
 * который сам читает service.json. Пароль сервиса не логируется и не покидает процесс.
 */
export class MainBridge {
  constructor(opencodeConfig) {
    this.config = opencodeConfig;
    this.moduleUrl = opencodeConfig.moduleUrl;
    this.store = { data: { servicePath: null }, save() {} };
    this.service = null;
  }

  async serviceClient() {
    if (!this.service) {
      const module = await import(this.moduleUrl);
      this.service = new module.ServiceManager({ serviceStates: this.config.serviceStates }, this.store);
    }
    return this.service.client();
  }

  async sessionInfo(sessionId) {
    const client = await this.serviceClient();
    return client.session(sessionId);
  }

  async isBusy(sessionId) {
    const client = await this.serviceClient();
    const active = (await client.active()) ?? {};
    return Object.prototype.hasOwnProperty.call(active, sessionId);
  }

  async wake(sessionId, text, delivery = "queue") {
    const client = await this.serviceClient();
    return client.prompt(sessionId, text, delivery);
  }
}

export function readOutboundLog(path, limit = 300) {
  const items = [];
  if (!existsSync(path)) return items;
  try {
    const lines = readFileSync(path, "utf8").split(/\r?\n/).filter(Boolean);
    for (const line of lines.slice(-limit)) {
      try {
        const item = JSON.parse(line);
        if (item && typeof item === "object") items.push(item);
      } catch {}
    }
  } catch {}
  return items;
}
