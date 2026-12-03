import fs from "node:fs/promises";
import type { BridgeInfo } from "../shared/types";
import { resolveBridgeConfig } from "./config";
import { WebError } from "./errors";

export interface BlenderBridge {
  readonly url: string;
  health(): Promise<BridgeInfo>;
  snapshot(targetBlend: string): Promise<void>;
  load(outputBlend: string, backupBlend: string): Promise<void>;
}

type FailureReason = "configuration" | "token" | "unavailable" | "rejected";

const failures: Record<FailureReason, [string, string, number]> = {
  configuration: ["BRIDGE_CONFIG", "Bridge 地址无效，请检查 BLENDER_BRIDGE_URL。", 503],
  token: ["BRIDGE_TOKEN", "Bridge 鉴权失败，请检查令牌配置并重连。", 503],
  unavailable: ["BRIDGE_UNAVAILABLE", "Bridge 无法连接或响应超时，请检查 Blender 并重连。", 503],
  rejected: ["BRIDGE_OPERATION_FAILED", "Blender 未确认完成操作，请检查 Bridge 目录白名单和 Blender 会话。", 502],
};

class BridgeFailure extends WebError {
  constructor(reason: FailureReason) {
    super(...failures[reason]);
  }
}

export function bridgeFailure(error: unknown): WebError {
  return error instanceof BridgeFailure ? error : new BridgeFailure("rejected");
}

export class BlenderBridgeClient implements BlenderBridge {
  readonly url: string;

  constructor(private readonly config = resolveBridgeConfig()) {
    this.url = "";
    try {
      const url = new URL(config.url);
      if (["http:", "https:"].includes(url.protocol) && !url.username && !url.password && !url.search && !url.hash) {
        this.url = url.href.replace(/\/+$/, "");
      }
    } catch {
      // Surface invalid configuration on reconnect; the Workbench can run offline.
    }
  }

  private async request(route: "health" | "snapshot" | "load", body?: { path: string; backup?: string }): Promise<unknown> {
    if (!this.url) throw new BridgeFailure("configuration");
    const token = this.config.token ?? await fs.readFile(this.config.tokenFile, "utf8").then(
      (value) => value.trim(),
      () => { throw new BridgeFailure("token"); },
    );
    if (!token || /[^\x21-\x7e]/.test(token)) throw new BridgeFailure("token");

    let response: Response;
    const signal = AbortSignal.timeout(route === "health" ? 6_500 : 185_000);
    try {
      response = await fetch(`${this.url}/${route}`, {
        method: body ? "POST" : "GET",
        headers: { "X-Bridge-Token": token, ...(body && { "Content-Type": "application/json" }) },
        body: body && JSON.stringify(body),
        redirect: "error",
        signal,
      });
    } catch {
      throw new BridgeFailure("unavailable");
    }
    if (!response.ok) {
      void response.body?.cancel().catch(() => {});
      if (response.status === 401 || response.status === 403) throw new BridgeFailure("token");
      if (response.status === 503 || response.status === 504) throw new BridgeFailure("unavailable");
      throw new BridgeFailure("rejected");
    }
    const result = await response.json().catch(() => {
      throw new BridgeFailure(signal.aborted ? "unavailable" : "rejected");
    }) as { ok?: unknown; data?: unknown } | null;
    if (result?.ok !== true) throw new BridgeFailure("rejected");
    return result.data;
  }

  async health(): Promise<BridgeInfo> {
    const info = await this.request("health") as Partial<BridgeInfo> | null;
    if (typeof info?.version !== "string") throw new BridgeFailure("rejected");
    return { version: info.version, objects: typeof info.objects === "number" ? info.objects : undefined };
  }

  async snapshot(targetBlend: string): Promise<void> {
    await this.request("snapshot", { path: targetBlend });
  }

  async load(outputBlend: string, backupBlend: string): Promise<void> {
    await this.request("load", { path: outputBlend, backup: backupBlend });
  }
}
