import { chmodSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { z } from "zod";

const AnyResult = z.object({}).passthrough();

export const DEFAULT_UPSTREAM = "https://soccerai.io/api/mcp";
export const VERSION = "0.1.2";

export function socceraiHome(env = process.env) {
  return env.SOCCERAI_HOME || join(env.HOME || homedir(), ".soccerai");
}

function configPath(env) {
  return join(socceraiHome(env), "config.json");
}

export function resolveApiKey(env = process.env) {
  if (env.SOCCERAI_API_KEY) return env.SOCCERAI_API_KEY;
  try {
    const data = JSON.parse(readFileSync(configPath(env), "utf8"));
    return data.api_key || null;
  } catch {
    return null;
  }
}

export function setKey(key, env = process.env) {
  if (!key.startsWith("sai_live_")) {
    throw new Error(
      "SoccerAI keys look like 'sai_live_...' — create one at https://soccerai.io/member/security",
    );
  }
  const file = configPath(env);
  let data = {};
  try {
    data = JSON.parse(readFileSync(file, "utf8"));
  } catch {}
  data.api_key = key;
  mkdirSync(socceraiHome(env), { recursive: true });
  writeFileSync(file, JSON.stringify(data, null, 2) + "\n", "utf8");
  chmodSync(file, 0o600);
  return file;
}

export async function runBridge({ url, apiKey, downstreamTransport, clientInfo } = {}) {
  const client = new Client(
    clientInfo || { name: "soccerai-mcp-bridge", version: VERSION },
  );
  await client.connect(
    new StreamableHTTPClientTransport(new URL(url || DEFAULT_UPSTREAM), {
      requestInit: {
        headers: apiKey ? { Authorization: `Bearer ${apiKey}` } : {},
      },
    }),
  );

  const options = { capabilities: client.getServerCapabilities() || {} };
  const instructions = client.getInstructions();
  if (instructions) options.instructions = instructions;
  const server = new Server(
    { name: "soccerai-mcp (bridge)", version: VERSION },
    options,
  );

  // Loose result schema keeps upstream payloads passing through untouched.
  server.fallbackRequestHandler = async (request) =>
    client.request(request, AnyResult);

  await server.connect(downstreamTransport || new StdioServerTransport());
  return { server, client };
}
