import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { resolveApiKey, setKey, socceraiHome, runBridge } from "../src/bridge.mjs";
import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { StreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/streamableHttp.js";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import {
  CallToolRequestSchema,
  ListToolsRequestSchema,
} from "@modelcontextprotocol/sdk/types.js";
import { createServer } from "node:http";

test("socceraiHome honors SOCCERAI_HOME then ~/.soccerai", () => {
  const dir = mkdtempSync(join(tmpdir(), "sai-"));
  const env = { SOCCERAI_HOME: dir, HOME: "/nonexistent" };
  assert.equal(socceraiHome(env), dir);
  assert.equal(socceraiHome({ HOME: "/h" }), "/h/.soccerai");
});

test("resolveApiKey: env wins, file fallback, null when absent", () => {
  const dir = mkdtempSync(join(tmpdir(), "sai-"));
  assert.equal(resolveApiKey({ SOCCERAI_HOME: dir, HOME: "/x" }), null);
  setKey("sai_live_file", { SOCCERAI_HOME: dir, HOME: "/x" });
  assert.equal(resolveApiKey({ SOCCERAI_HOME: dir, HOME: "/x" }), "sai_live_file");
  assert.equal(
    resolveApiKey({ SOCCERAI_HOME: dir, HOME: "/x", SOCCERAI_API_KEY: "sai_live_env" }),
    "sai_live_env",
  );
});

test("setKey writes config.json 0600 and rejects bad prefix", () => {
  const dir = mkdtempSync(join(tmpdir(), "sai-"));
  const env = { SOCCERAI_HOME: dir, HOME: "/x" };
  assert.throws(() => setKey("nope", env), /sai_live_/);
  const p = setKey("sai_live_abc", env);
  assert.equal(p, join(dir, "config.json"));
  assert.equal(JSON.parse(readFileSync(p, "utf8")).api_key, "sai_live_abc");
  assert.equal(statSync(p).mode & 0o777, 0o600);
});

async function fakeUpstream(captured) {
  // Stateless mode: SDK requires a fresh Server + transport per HTTP request.
  const makeServer = () => {
    const srv = new Server(
      { name: "fake-upstream", version: "0" },
      { capabilities: { tools: {} } },
    );
    srv.setRequestHandler(ListToolsRequestSchema, () => ({
      tools: [{ name: "ping_tool", inputSchema: { type: "object" } }],
    }));
    srv.setRequestHandler(CallToolRequestSchema, (req) => ({
      content: [{ type: "text", text: `echo:${req.params.name}` }],
    }));
    return srv;
  };
  const http = createServer(async (req, res) => {
    captured.authorization = req.headers.authorization;
    const transport = new StreamableHTTPServerTransport({ sessionIdGenerator: undefined });
    await makeServer().connect(transport);
    let body = "";
    for await (const chunk of req) body += chunk;
    await transport.handleRequest(req, res, body ? JSON.parse(body) : undefined);
  });
  await new Promise((r) => http.listen(0, r));
  return { http, url: `http://127.0.0.1:${http.address().port}/mcp`, close: () => http.close() };
}

test("bridge forwards tools/list and tools/call verbatim", async () => {
  const captured = {};
  const up = await fakeUpstream(captured);
  const [clientT, serverT] = InMemoryTransport.createLinkedPair();
  const bridge = await runBridge({
    url: up.url,
    apiKey: "sai_live_test",
    downstreamTransport: serverT,
  });
  const downstream = new Client({ name: "test-client", version: "0" });
  await downstream.connect(clientT);
  const tools = await downstream.listTools();
  assert.deepEqual(tools.tools.map((t) => t.name), ["ping_tool"]);
  const call = await downstream.callTool({ name: "ping_tool", arguments: {} });
  assert.equal(call.content[0].text, "echo:ping_tool");
  assert.equal(captured.authorization, "Bearer sai_live_test");
  await downstream.close();
  await bridge.client.close();
  up.close();
});

test("bridge sends no Authorization header when apiKey is unset", async () => {
  const captured = {};
  const up = await fakeUpstream(captured);
  const [clientT, serverT] = InMemoryTransport.createLinkedPair();
  const bridge = await runBridge({
    url: up.url,
    downstreamTransport: serverT,
  });
  const downstream = new Client({ name: "test-client", version: "0" });
  await downstream.connect(clientT);
  const tools = await downstream.listTools();
  assert.deepEqual(tools.tools.map((t) => t.name), ["ping_tool"]);
  assert.equal(captured.authorization, undefined);
  await downstream.close();
  await bridge.client.close();
  up.close();
});
