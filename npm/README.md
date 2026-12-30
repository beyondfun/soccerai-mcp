# soccerai-mcp (npm)

stdio↔HTTP bridge for [SoccerAI](https://soccerai.io) — exposes
`https://soccerai.io/api/mcp` to stdio-only MCP clients. No Python
required.

```json
{ "mcpServers": { "soccerai": { "command": "npx", "args": ["-y", "soccerai-mcp"] } } }
```

API key: `SOCCERAI_API_KEY` env, or `npx soccerai-mcp set-key sai_live_...`
(writes `~/.soccerai/config.json`, shared with the `uvx soccerai-mcp`
Python dist). Anonymous mode works for match/dossier/filter tools; the
bet journal needs a key (remote `auth_required` — unlike the Python
dist's local journal).
