#!/usr/bin/env node
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { DEFAULT_UPSTREAM, resolveApiKey, runBridge, setKey } from "../src/bridge.mjs";

const pkg = JSON.parse(
  readFileSync(join(dirname(fileURLToPath(import.meta.url)), "../package.json"), "utf8"),
);
const args = process.argv.slice(2);

if (args.includes("--version")) {
  console.log(`soccerai-mcp ${pkg.version}`); // ok: not a protocol session
  process.exit(0);
}

if (args[0] === "set-key") {
  if (!args[1]) {
    console.error("usage: soccerai-mcp set-key sai_live_...");
    process.exit(2);
  }
  try {
    const file = setKey(args[1]);
    console.log(`API key saved to ${file} (permissions 0600)`);
  } catch (err) {
    console.error(`error: ${err.message}`);
    process.exit(2);
  }
  process.exit(0);
}

const apiKey = resolveApiKey();
const url = process.env.SOCCERAI_MCP_URL || DEFAULT_UPSTREAM;
await runBridge({ url, apiKey });
