import { strict as assert } from "node:assert";
import { randomUUID } from "node:crypto";
import { chmod, mkdtemp, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { ClientError, MemHub, type Memory } from "../src/client";
import { queryBlock, quote } from "../src/text";

const local = { status: "ok", service: "one-memory-core", instance_id: "instance-test", version: "1.0.8" };
const entry: Memory = {
  memory_id: "m1", content: "Example", scene: "working", source: "test",
  tags: ["demo"], updated_at: 1744000000, memory_at: null, gmt_created: 1744000000,
};
const signal = () => new AbortController().signal;

async function fixture() {
  const dir = await mkdtemp(join(tmpdir(), "obsidian-test-"));
  const token = randomUUID();
  const requests: { path: string; method: string; body: string; authorized: boolean }[] = [];
  const runtime = {
    health: local, identity: local, status: 200, receiptStatus: 0,
    payload: { memories: [entry], total: 1, offset: 0 } as unknown,
  };
  const server = createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const path = req.url ?? "";
    const authorized = req.headers.authorization === "Bearer " + token;
    requests.push({ path, method: req.method ?? "", body: raw, authorized });
    res.setHeader("Content-Type", "application/json");
    if (path === "/api/v1/health") return res.end(JSON.stringify(runtime.health));
    if (!authorized) { res.writeHead(401); return res.end(); }
    if (path === "/api/v1/runtime/identity") return res.end(JSON.stringify(runtime.identity));
    if (runtime.receiptStatus && path.startsWith("/api/v2/memories/additions/")) {
      res.writeHead(runtime.receiptStatus);
      return res.end();
    }
    if (runtime.status === 302) res.setHeader("Location", "/not-allowed");
    res.writeHead(runtime.status);
    res.end(JSON.stringify(runtime.payload));
  });
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  const port = (server.address() as AddressInfo).port;
  const receipt = { schema_version: 1, service: local.service, instance_id: local.instance_id, host: "127.0.0.1",
    port, pid: process.pid, parent_pid: null, started_at: new Date().toISOString() };
  const path = join(dir, "runtime.json");
  const key = join(dir, "runtime-token");
  const publish = (changes: object = {}) => writeFile(path, JSON.stringify({ ...receipt, ...changes }));
  await publish();
  await writeFile(key, token, { mode: 0o600 });
  return {
    client: new MemHub(dir), requests, runtime, key, publish, dir, port,
    async close() {
      server.closeAllConnections();
      await new Promise<void>(resolve => server.close(() => resolve()));
      await rm(dir, { recursive: true, force: true });
    },
  };
}

const query = { query: "笔记 & 计划", scene: "working" as const };

test("validates the runtime and preserves search scope, offsets and the result window", async t => {
  const f = await fixture(); t.after(f.close);
  f.runtime.payload = { memories: [entry], offset: 12, total: 17, window_id: "result-1" };
  const result = await f.client.search({ ...query, offset: 12, windowId: "result-1" }, signal());
  assert.deepEqual(result.memories, [entry]);
  assert.equal(result.windowId, "result-1");
  assert.deepEqual(f.requests.map(r => r.authorized), [false, true, true]);
  const url = new URL(f.requests[2].path, "http://localhost");
  assert.equal(url.pathname, "/api/v2/memory-library");
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    query: query.query, scene: "working", offset: "12", limit: "12", window_id: "result-1",
  });
  f.runtime.payload = { memories: [], offset: 0, total: 0, window_reset: true };
  const page = await f.client.search({ query: "", scene: "all" }, signal(), 5);
  assert.ok(page.reset);
  assert.equal(f.requests.at(-1)?.path, "/api/v2/memory-library?scene=all&limit=5&offset=0");
});

test("will not contact a remote host, a dead process or an unverified managed instance", async t => {
  const f = await fixture(); t.after(f.close);
  for (const changes of [{ host: "other.invalid" }, { pid: 0 }, { parent_pid: process.pid }]) {
    await f.publish(changes);
    await assert.rejects(f.client.search(query, signal()), ClientError);
  }
  assert.equal(f.requests.length, 0);
});

test("attaches to a managed runtime only after Core and its service agree", async t => {
  const f = await fixture(); t.after(f.close);
  await f.publish({ parent_pid: process.pid });
  const service = { schema_version: 1, service: "one-memory-runtime", pid: process.pid,
    instance_id: local.instance_id, core_port: f.port, status: "running" };
  const path = join(f.dir, "runtime-service.json");
  for (const change of [{ status: "starting" }, { core_port: 1024 }, { instance_id: "previous" }]) {
    await writeFile(path, JSON.stringify({ ...service, ...change }));
    await assert.rejects(f.client.search(query, signal()), ClientError);
  }
  assert.equal(f.requests.length, 0);
  await writeFile(path, JSON.stringify(service));
  assert.deepEqual((await f.client.search(query, signal())).memories, [entry]);
  await writeFile(path, JSON.stringify({ ...service, status: "stopping" }));
  await assert.rejects(f.client.search(query, signal()), { kind: "offline" });
  assert.equal(f.requests.length, 3);
});

test("does not send the bearer to a mismatched service or query an unverified runtime", async t => {
  const f = await fixture(); t.after(f.close);
  f.runtime.health = { ...local, instance_id: "other" };
  await assert.rejects(f.client.search(query, signal()), ClientError);
  assert.deepEqual(f.requests.map(r => r.authorized), [false]);
  f.runtime.health = local;
  f.runtime.identity = { ...local, instance_id: "other" };
  await assert.rejects(f.client.search(query, signal()), ClientError);
  assert.equal(f.requests.length, 3);
  assert.ok(f.requests.every(r => !r.path.includes("memory-library")));
});

test("rejects readable token files before any network request", async t => {
  const f = await fixture(); t.after(f.close);
  await chmod(f.key, 0o644);
  await assert.rejects(f.client.search(query, signal()), { kind: "access" });
  assert.equal(f.requests.length, 0);
});

test("saves only the confirmed text, honors the supplied id and reads asynchronous status", async t => {
  const f = await fixture(); t.after(f.close);
  const id = randomUUID();
  f.runtime.payload = { state: "waiting_for_model" };
  assert.equal(await f.client.save("Only this", id, signal()), "waiting_for_model");
  const request = f.requests.at(-1)!;
  assert.equal(request.method, "POST");
  assert.equal(request.path, "/api/v2/memories");
  assert.deepEqual(JSON.parse(request.body), { request_id: id, text: "Only this", scope: "all-apps" });
  for (const state of ["pending", "running", "waiting_for_permission", "ready", "no_memories", "failed"]) {
    f.runtime.payload = { state };
    assert.equal(await f.client.status(id, signal()), state);
    assert.equal(f.requests.at(-1)?.path, "/api/v2/memories/additions/" + id);
  }
});

test("a reaped receipt is verified by manual session ID without resubmitting text", async t => {
  const f = await fixture(); t.after(f.close);
  const id = randomUUID();
  const row = { ...entry, scene: "chat", source: "one-memory-manual", user_id: "local",
    session_id: "note:" + id, status: "active" };
  f.runtime.receiptStatus = 404;
  f.runtime.payload = { memories: [row], total: 1, offset: 0 };
  assert.equal(await f.client.status(id, signal()), "ready");
  const url = new URL(f.requests.at(-1)!.path, "http://localhost");
  assert.equal(url.pathname, "/api/v2/memory-library");
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    scene: "chat", source: row.source, session_ids: row.session_id, limit: "1",
  });
  for (const mismatch of [{ session_id: "note:other" }, { status: "deleted" }, { source: "other" },
    { user_id: "other" }, { memory_id: "" }, { content: "" }]) {
    f.runtime.payload = { memories: [{ ...row, ...mismatch }], total: 1, offset: 0 };
    await assert.rejects(f.client.status(id, signal()), { kind: "receipt" });
  }
  f.runtime.payload = { memories: [], total: 0, offset: 0 };
  await assert.rejects(f.client.status(id, signal()), { kind: "receipt" });
  assert.ok(f.requests.every(req => req.method === "GET" && !req.body));
});

test("authorization and server errors never trigger a library lookup", async t => {
  const f = await fixture(); t.after(f.close);
  for (const [status, kind] of [[401, "access"], [403, "access"], [405, "unsupported"], [503, "request"]] as const) {
    f.runtime.receiptStatus = status;
    await assert.rejects(f.client.status(randomUUID(), signal()), { kind });
  }
  assert.ok(f.requests.every(r => !r.path.includes("memory-library")));
});

test("a denial, redirect or malformed response is never displayed as an empty result", async t => {
  const f = await fixture(); t.after(f.close);
  for (const [status, kind] of [[401, "access"], [403, "access"], [302, "request"], [404, "unsupported"], [503, "request"]] as const) {
    f.runtime.status = status;
    await assert.rejects(f.client.search(query, signal()), { kind });
  }
  assert.ok(f.requests.every(req => req.path !== "/not-allowed"));
  f.runtime.status = 200;
  f.runtime.payload = { memories: [{}], total: 1, offset: 0 };
  await assert.rejects(f.client.search(query, signal()), { kind: "invalid" });
  f.runtime.payload = { state: "unexpected" };
  await assert.rejects(f.client.save("Keep this", randomUUID(), signal()), { kind: "invalid" });
});

test("rejects blank, oversized or cancelled requests without contacting MemHub", async t => {
  const f = await fixture(); t.after(f.close);
  await assert.rejects(f.client.save("  ", randomUUID(), signal()), { kind: "size" });
  await assert.rejects(f.client.save("字".repeat(12001), randomUUID(), signal()), { kind: "size" });
  await assert.rejects(f.client.search({ ...query, query: "x".repeat(513) }, signal()), { kind: "size" });
  const aborted = new AbortController();
  aborted.abort();
  await assert.rejects(f.client.search(query, aborted.signal), { name: "AbortError" });
  assert.equal(f.requests.length, 0);
});

test("quoted Markdown and query blocks cannot be closed by their own content", () => {
  const result = quote({ ...entry, content: "~~~\r\n![[private]]\n<script>text</script>" });
  assert.equal(result, "\n> [!quote] Hy-Memory\n> ~~~~text\n> ~~~\n> ![[private]]\n> <script>text</script>\n> ~~~~\n");
  assert.equal(queryBlock("alpha\n```"), "\n````hy-memory\nalpha ```\n````\n");
});
