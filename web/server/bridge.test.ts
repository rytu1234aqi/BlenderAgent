import assert from "node:assert/strict";
import fs from "node:fs/promises";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { test, type TestContext } from "node:test";
import { BlenderBridgeClient, type BlenderBridge } from "./bridge";
import { resolveBridgeConfig } from "./config";
import { fileSha256 } from "./files";
import { createApplication } from "./index";
import { makeConfig } from "../tests/fakes";

const url = "http://127.0.0.1:9878";
const runId = "web-bridge-test";
const pushRoute = `/api/runs/${runId}/push-to-blender`;

async function listen(t: TestContext, server = http.createServer()): Promise<number> {
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  assert.ok(address && typeof address === "object");
  t.after(async () => {
    server.closeAllConnections();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  });
  return address.port;
}

async function fixture(t: TestContext, overrides: Partial<BlenderBridge> = {}) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "blendguard-bridge-"));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  const assetsDir = path.join(root, "assets");
  const runsDir = path.join(root, "runs");
  const runDir = path.join(runsDir, runId);
  const reportsDir = path.join(runDir, "reports");
  const output = path.join(runDir, "delivery", "output.blend");
  const report = path.join(reportsDir, "independent_verification.json");
  const source = path.join(assetsDir, "teaching_rack.blend");
  await Promise.all([assetsDir, reportsDir, path.dirname(output)].map((dir) => fs.mkdir(dir, { recursive: true })));
  await fs.writeFile(source, "protected source");
  await fs.writeFile(output, "verified delivery");
  const writeReport = async (status: string, reportId = `${runId}_attempt_001`) => {
    const sha256 = await fileSha256(output);
    await fs.writeFile(report, JSON.stringify({
      run_id: reportId,
      status,
      hashes: [{ check: "output_sha256", status: "passed", measured: sha256, expected: sha256 }],
    }));
  };

  const snapshots: string[] = [];
  const loads: Array<[string, string]> = [];
  let probes = 0;
  const bridge: BlenderBridge = {
    url,
    health: async () => {
      probes++;
      return { version: "4.4.3", objects: 5 };
    },
    snapshot: async (target) => {
      snapshots.push(target);
      await fs.writeFile(target, "live snapshot");
    },
    load: async (target, backup) => {
      loads.push([target, backup]);
      await fs.writeFile(backup, "live backup");
    },
    ...overrides,
  };
  const server = http.createServer();
  const port = await listen(t, server);
  const config = makeConfig({ port, assetsDir, runsDir, distDir: path.join(root, "dist") });
  const { app, hub, session } = createApplication(config, undefined, bridge);
  await session.initialize();
  server.on("request", app);
  const get = (route: string) => fetch(`http://127.0.0.1:${port}${route}`);
  const post = (route: string, body: unknown = {}, headers: Record<string, string> = {}) =>
    fetch(`http://127.0.0.1:${port}${route}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-BlendGuard-Client": "workbench", ...headers },
      body: JSON.stringify(body),
    });
  return { get, post, hub, snapshots, loads, probes: () => probes, source, assetsDir, root, reportsDir, output, report, writeReport };
}

test("Bridge status is initially unknown and reconnect actively probes health", async (t) => {
  const { get, post, probes } = await fixture(t);
  assert.deepEqual(await (await get("/api/bridge/status")).json(), { state: "unknown", url });
  assert.equal(probes(), 0);
  assert.equal((await post("/api/bridge/reconnect", {}, { Origin: "https://foreign.example" })).status, 403);
  const status = { state: "connected", url, info: { version: "4.4.3", objects: 5 } };
  assert.deepEqual(await (await post("/api/bridge/reconnect")).json(), status);
  assert.deepEqual(await (await get("/api/bridge/status")).json(), status);
  assert.equal(probes(), 1);
});

test("Bridge reconnect sanitizes errors and leaves the Workbench available", async (t) => {
  const { get, post } = await fixture(t, { health: async () => { throw new Error("secret-token and stack"); } });
  const response = await post("/api/bridge/reconnect");
  assert.equal(response.status, 200);
  const status = await response.json();
  assert.equal(status.state, "error");
  assert.equal(status.url, url);
  assert.doesNotMatch(status.error, /secret-token|stack/);
  assert.equal((await get("/api/status")).status, 200);
});

test("Bridge snapshot accepts no destination and returns a new selectable asset under the configured root", async (t) => {
  const { get, post, snapshots, source, assetsDir } = await fixture(t);
  const original = await fileSha256(source);
  assert.equal((await post("/api/bridge/snapshot", { path: source })).status, 400);
  assert.deepEqual(snapshots, []);
  const response = await post("/api/bridge/snapshot");
  assert.equal(response.status, 201);
  const { asset } = await response.json();
  assert.match(asset.id, /^bridge_snapshot_\d+_[a-f0-9-]+\.blend$/);
  assert.equal(asset.name, asset.id);
  assert.equal(asset.size, Buffer.byteLength("live snapshot"));
  assert.deepEqual(asset.previews, {});
  assert.deepEqual(snapshots, [path.join(await fs.realpath(assetsDir), asset.id)]);
  const listed = await (await get("/api/assets")).json();
  assert.ok(listed.assets.some((item: { id: string }) => item.id === asset.id));
  assert.equal(await fileSha256(source), original);
});

test("Bridge snapshot fails when the configured asset directory is unavailable", async (t) => {
  const { post, assetsDir, snapshots } = await fixture(t);
  await fs.rename(assetsDir, `${assetsDir}-moved`);
  assert.equal((await post("/api/bridge/snapshot")).status, 503);
  assert.deepEqual(snapshots, []);
});

test("Bridge push refuses a COMMITTED run and a missing verification report", async (t) => {
  const { post, writeReport, loads } = await fixture(t);
  assert.equal((await post(pushRoute)).status, 409);
  await writeReport("COMMITTED");
  const response = await post(pushRoute);
  assert.equal(response.status, 409);
  assert.equal((await response.json()).error.code, "BRIDGE_DELIVERY_NOT_VERIFIED");
  await writeReport("VERIFIED", `${runId}-other_attempt_001`);
  assert.equal((await post(pushRoute)).status, 409);
  assert.deepEqual(loads, []);
});

test("Bridge push refuses a tampered delivery even when the report still says VERIFIED", async (t) => {
  const { post, writeReport, output, loads } = await fixture(t);
  await writeReport("VERIFIED");
  await fs.writeFile(output, "tampered delivery");
  assert.equal((await post(pushRoute)).status, 409);
  assert.deepEqual(loads, []);
});

test("Bridge push refuses a delivery directory linked outside the run even with matching hashes", async (t) => {
  const { post, writeReport, output, loads, root } = await fixture(t);
  await writeReport("VERIFIED");
  const external = path.join(root, "external");
  await fs.rename(path.dirname(output), external);
  await fs.symlink(external, path.dirname(output), "junction");
  assert.equal((await post(pushRoute)).status, 409);
  assert.deepEqual(loads, []);
});

test("Bridge push opens a VERIFIED delivery with a backup inside its run and rechecks files on retry", async (t) => {
  const { post, writeReport, output, reportsDir, loads, report } = await fixture(t);
  await writeReport("VERIFIED");
  const originalReport = await fileSha256(report);
  const response = await post(pushRoute);
  assert.equal(response.status, 200);
  const result = await response.json();
  assert.equal(result.runId, runId);
  assert.equal(path.dirname(result.backupPath), await fs.realpath(reportsDir));
  assert.match(path.basename(result.backupPath), /^live-before-push-[a-f0-9-]+\.blend$/);
  assert.deepEqual(loads, [[await fs.realpath(output), result.backupPath]]);
  assert.equal(await fs.readFile(result.backupPath, "utf8"), "live backup");
  assert.equal(await fileSha256(report), originalReport);
  await fs.writeFile(output, "changed after push");
  assert.equal((await post(pushRoute)).status, 409);
  assert.equal(loads.length, 1);
});

test("Bridge push failure returns 502 without exposing internal details or changing evidence", async (t) => {
  const { post, writeReport, report, output, hub } = await fixture(t, {
    load: async () => { throw new Error("secret-token and stack"); },
  });
  await writeReport("VERIFIED");
  const before = await Promise.all([fileSha256(report), fileSha256(output)]);
  const status = { ...hub.status };
  const response = await post(pushRoute);
  assert.equal(response.status, 502);
  assert.doesNotMatch(await response.text(), /secret-token|stack/);
  assert.deepEqual(await Promise.all([fileSha256(report), fileSha256(output)]), before);
  assert.deepEqual(hub.status, status);
});

test("Bridge client sends configured credentials only in headers and sanitizes rejected responses", async (t) => {
  const calls: Array<{ route: string | undefined; token: string | string[] | undefined; body: string }> = [];
  const server = http.createServer(async (req, res) => {
    let body = "";
    for await (const chunk of req) body += chunk;
    calls.push({ route: req.url, token: req.headers["x-bridge-token"], body });
    res.setHeader("Content-Type", "application/json");
    if (req.url === "/health") {
      res.end(JSON.stringify({ ok: true, data: { version: "4.4.3", objects: 2, file: "private path" } }));
    } else {
      res.writeHead(500);
      res.end(JSON.stringify({ error: "private-token private stack" }));
    }
  });
  const port = await listen(t, server);
  const client = new BlenderBridgeClient(resolveBridgeConfig({
    BLENDER_BRIDGE_URL: `http://127.0.0.1:${port}`,
    BLENDER_BRIDGE_TOKEN: "private-token",
  }));
  assert.deepEqual(await client.health(), { version: "4.4.3", objects: 2 });
  await assert.rejects(client.load("output.blend", "backup.blend"), (error: Error) => {
    assert.doesNotMatch(error.message, /private-token|stack/);
    return true;
  });
  assert.deepEqual(calls, [
    { route: "/health", token: "private-token", body: "" },
    { route: "/load", token: "private-token", body: JSON.stringify({ path: "output.blend", backup: "backup.blend" }) },
  ]);
  assert.equal(resolveBridgeConfig({}).tokenFile, path.join(os.homedir(), "blender-bridge", "token"));
});
