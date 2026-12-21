import { Buffer } from "node:buffer";
import { readFile } from "node:fs/promises";
import { request } from "node:http";
import { homedir } from "node:os";
import { join } from "node:path";
import type { HealthResponse, MemoryAddInput, MemoryAddReceipt, SdkMemoryRecord } from "@one-memory/contracts";
import {
  discoverRuntimeAttachment,
  RuntimeDiscoveryError,
} from "../../../memhub/packages/runtime-control/src/discovery";

export const MAX_NOTE = 12_000;
export const MAX_QUERY = 512;
export const scenes = ["all", "chat", "working", "coding"] as const;
export type Scene = typeof scenes[number];
export type Memory = Pick<SdkMemoryRecord, "memory_id" | "content" | "scene" | "source" | "tags" | "updated_at" | "memory_at" | "gmt_created">;
export interface Search {
  query: string;
  scene: Scene;
  offset?: number;
  windowId?: string;
}
export interface Results {
  memories: Memory[];
  total: number;
  offset: number;
  windowId?: string;
  reset: boolean;
}
export type SaveState = MemoryAddReceipt["state"];
export type Failure = "offline" | "access" | "timeout" | "unsupported" | "invalid" | "request" | "size" | "receipt";
export class ClientError extends Error {
  constructor(readonly kind: Failure) { super(kind); }
}

const MAX_RESPONSE = 4 * 1024 * 1024;
const record = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);
const isString = (v: unknown): v is string => typeof v === "string";
const count = (v: unknown): v is number => Number.isSafeInteger(v) && Number(v) >= 0;
const date = (v: unknown) => typeof v === "number" && Number.isFinite(v) ? v : null;

function readPage(raw: unknown): Results {
  if (!record(raw) || !Array.isArray(raw.memories) || !count(raw.total) || !count(raw.offset)) {
    throw new ClientError("invalid");
  }
  const memories = raw.memories.map((m): Memory => {
    if (!record(m) || !isString(m.memory_id) || !isString(m.content)) throw new ClientError("invalid");
    return {
      memory_id: m.memory_id,
      content: m.content,
      scene: m.scene === "working" || m.scene === "coding" ? m.scene : "chat",
      source: isString(m.source) ? m.source : null,
      tags: Array.isArray(m.tags) ? m.tags.filter(isString) : [],
      updated_at: date(m.updated_at),
      memory_at: date(m.memory_at),
      gmt_created: date(m.gmt_created),
    };
  });
  return {
    memories, total: raw.total, offset: raw.offset,
    windowId: isString(raw.window_id) ? raw.window_id : undefined,
    reset: raw.window_reset === true,
  };
}

function readState(raw: unknown): SaveState {
  if (!record(raw)) throw new ClientError("invalid");
  switch (raw.state) {
    case "pending": case "running": case "waiting_for_model": case "waiting_for_permission":
    case "ready": case "no_memories": case "failed":
      return raw.state;
    default: throw new ClientError("invalid");
  }
}

// No ambient browser cookies or proxy settings, and never follow redirects with credentials.
function call(port: number, path: string, token: string | null, signal: AbortSignal, body?: object) {
  return new Promise<unknown>((resolve, reject) => {
    const payload = body === undefined ? undefined : Buffer.from(JSON.stringify(body));
    const task = request({
      hostname: "127.0.0.1", port, path, method: payload ? "POST" : "GET",
      agent: false, signal,
      headers: {
        Accept: "application/json",
        ...(token ? { Authorization: "Bearer " + token } : {}),
        ...(payload ? { "Content-Type": "application/json", "Content-Length": payload.length } : {}),
      },
    }, (res) => {
      const status = res.statusCode ?? 0;
      if (status < 200 || status >= 300) {
        res.resume();
        if (status === 404 && path.startsWith("/api/v2/memories/additions/")) {
          reject(new ClientError("receipt"));
        } else {
          reject(new ClientError(status === 401 || status === 403 ? "access" :
            status === 404 || status === 405 ? "unsupported" : "request"));
        }
        return;
      }
      const chunks: Buffer[] = [];
      let length = 0;
      res.on("error", () => reject(new ClientError("request")));
      res.on("data", (chunk: Buffer) => {
        length += chunk.length;
        if (length > MAX_RESPONSE) {
          reject(new ClientError("size"));
          res.destroy();
        } else chunks.push(chunk);
      });
      res.on("end", () => {
        try { resolve(JSON.parse(Buffer.concat(chunks).toString("utf8"))); }
        catch { reject(new ClientError("invalid")); }
      });
    });
    task.on("error", () => reject(new ClientError("offline")));
    task.end(payload);
  });
}

const alive = (pid: number) => {
  if (pid <= 1 || !Number.isSafeInteger(pid)) return false;
  try { process.kill(pid, 0); return true; } catch { return false; }
};

export class MemHub {
  constructor(private readonly dataDir = process.env.ONE_MEMORY_DATA_DIR || join(homedir(), ".one-memory")) {}

  private async send(path: string, signal: AbortSignal, body?: object) {
    signal.throwIfAborted();
    const deadline = AbortSignal.timeout(15_000);
    const stop = AbortSignal.any([signal, deadline]);
    try {
      // Read the current receipt for every operation. MemHub can restart on a different port.
      const peer = await discoverRuntimeAttachment({
        dataDir: this.dataDir, processIsAlive: alive,
        probeIdentity: async (port, token) => {
          const receipt = JSON.parse(await readFile(join(this.dataDir, "runtime.json"), "utf8"));
          const health = await call(port, "/api/v1/health", null, stop);
          if (!record(health) || health.service !== "one-memory-core" || health.status !== "ok" ||
            !receipt.instance_id || health.instance_id !== receipt.instance_id || receipt.port !== port) {
            throw new ClientError("invalid");
          }
          return await call(port, "/api/v1/runtime/identity", token, stop) as HealthResponse;
        },
      });
      if (!peer) throw new ClientError("offline");
      return await call(peer.port, path, peer.apiToken, stop, body);
    } catch (err) {
      if (deadline.aborted) throw new ClientError("timeout");
      if (err instanceof ClientError) throw err;
      if (err instanceof RuntimeDiscoveryError) {
        if (err.cause instanceof ClientError) throw err.cause;
        if (err.code === "runtime_token_unavailable") throw new ClientError("access");
        if (err.code === "runtime_service_not_ready") throw new ClientError("offline");
        throw new ClientError("invalid");
      }
      throw new ClientError("request");
    }
  }

  async search(request: Search, signal: AbortSignal, limit = 12): Promise<Results> {
    const query = request.query.trim();
    if (Array.from(query).length > MAX_QUERY) throw new ClientError("size");
    const params = new URLSearchParams({
      scene: request.scene, limit: String(limit), offset: String(request.offset ?? 0),
    });
    if (query) params.set("query", query);
    if (query && request.windowId) params.set("window_id", request.windowId);
    return readPage(await this.send("/api/v2/memory-library?" + params, signal));
  }

  async save(text: string, id: string, signal: AbortSignal): Promise<SaveState> {
    if (!text.trim() || Array.from(text).length > MAX_NOTE) throw new ClientError("size");
    const body: MemoryAddInput = { request_id: id, text, scope: "all-apps" };
    return readState(await this.send("/api/v2/memories", signal, body));
  }

  async status(id: string, signal: AbortSignal): Promise<SaveState> {
    try {
      return readState(await this.send("/api/v2/memories/additions/" + encodeURIComponent(id), signal));
    } catch (error) {
      if (!(error instanceof ClientError) || error.kind !== "receipt") throw error;
      // Core may discard a completed job's payload before the dialog polls.
      // Manual additions retain their request UUID in the SDK session ID.
      const session = "note:" + id;
      const params = new URLSearchParams({
        scene: "chat", source: "one-memory-manual", session_ids: session, limit: "1",
      });
      const page = await this.send("/api/v2/memory-library?" + params, signal);
      // Older servers may ignore filters. Never infer success from the count alone.
      if (record(page) && Array.isArray(page.memories) && page.memories.some(m =>
        record(m) && m.session_id === session && m.source === "one-memory-manual" &&
        m.user_id === "local" && m.status === "active" && isString(m.memory_id) && m.memory_id &&
        isString(m.content) && m.content.trim())) {
        return "ready";
      }
      throw error;
    }
  }
}
