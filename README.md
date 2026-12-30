# soccerai-mcp

<!-- mcp-name: io.soccerai/soccerai -->

MCP server for [SoccerAI](https://soccerai.io) — football predictions
(model win/draw/lose probabilities), a 37-field match screener, 30-day
strategy verification, and a bet journal, exposed as 11 tools and 3
prompts for LLM agents.

Three ways to connect — remote is recommended, no install needed:

## Remote (hosted) — recommended

Point any MCP client at the stateless Streamable HTTP endpoint:

    https://soccerai.io/api/mcp

```json
{
  "mcpServers": {
    "soccerai": {
      "url": "https://soccerai.io/api/mcp",
      "headers": { "Authorization": "Bearer sai_live_..." }
    }
  }
}
```

One-click installs:

- **Cursor:** `cursor://anysphere.cursor-deeplink/mcp/install?name=soccerai&config=eyJ1cmwiOiJodHRwczovL3NvY2NlcmFpLmlvL2FwaS9tY3AifQ==`
  (config = base64 of `{"url":"https://soccerai.io/api/mcp"}`)
- **VS Code:** `vscode:mcp/install?%7B%22name%22%3A%22soccerai%22%2C%22url%22%3A%22https%3A%2F%2Fsoccerai.io%2Fapi%2Fmcp%22%7D`

Anonymous remote callers can list leagues, screen matches, read dossiers
and see the public signal teaser. Journal tools answer `auth_required`
until a `sai_live_*` key is sent via `Authorization: Bearer <key>` or
`X-API-Key: <key>`.

## npx (stdio bridge — no Python)

```json
{ "mcpServers": { "soccerai": { "command": "npx", "args": ["-y", "soccerai-mcp"] } } }
```

## Local stdio (Python)

```bash
uvx soccerai-mcp
```

In stdio mode the Python dist keeps a **local** anonymous bet journal
(`SOCCERAI_HOME` overrides the data directory) with automatic scoreline
settlement; the npx bridge and remote modes need a `sai_live_*` key for
journal tools (`auth_required` otherwise).

## API key (`sai_live_*`)

A free key unlocks the cloud journal, saved filters, strategy
verification and your plan's features:

1. Sign in at https://soccerai.io and open
   https://soccerai.io/member/security to mint a key.
2. Provide it to the local server either way:
   - `SOCCERAI_API_KEY=sai_live_... uvx soccerai-mcp`
   - `npx soccerai-mcp set-key sai_live_...` (or `uvx soccerai-mcp set-key ...`
     for the Python dist) — writes `~/.soccerai/config.json`
     with 0600 permissions
   - Remote callers send it as `Authorization: Bearer` or `X-API-Key`.

`set-key` and `~/.soccerai/config.json` are shared by the npx and uvx
distributions.

Keys never go in URLs — headers or the env var only.

## Tools

`list_leagues_and_bookmakers`, `filter_matches`, `get_match_dossier`,
`verify_strategy_30d`, `manage_saved_filters`, `get_signals`,
`run_backtest`, `bet_log_record`, `bet_log_list`, `bet_log_manage`,
`account_status` — plus prompts `analyze_match`, `find_value_edges` and
`review_bet_journal`. An agent skill file is also provided for
skill-capable clients.

## Links

- Site: https://soccerai.io
- Key management: https://soccerai.io/member/security
- Pricing / plans: https://soccerai.io/pricing

## Releasing (maintainers)

All three channels publish at the same version (`X.Y.Z`):

1. **PyPI** — bump `pyproject.toml` + `soccerai_mcp/__init__.py`, then
   `cd mcp && python -m build && twine upload dist/soccerai_mcp-X.Y.Z*`.
   The registry verifies the `mcp-name:` comment above against the PyPI
   README, so the marker must ship in the uploaded release.
2. **npm** — `cd mcp/npm && npm version X.Y.Z --no-git-tag-version`,
   bump `VERSION` in `src/bridge.mjs`, then `npm publish` (public).
   `package.json`'s `mcpName` is the registry ownership proof.
3. **Official MCP Registry** — `server.json` here declares the
   `io.soccerai/soccerai` namespace plus the remote endpoint and both
   packages. Install `mcp-publisher`
   (`brew install mcp-publisher` or the GitHub release binary), then:
   - `mcp-publisher login dns` — creates an Ed25519 keypair and prints
     the DNS TXT record to add under `soccerai.io` (one-time).
     `mcp-publisher login github` works too but restricts the name to
     `io.github.<account>/...`.
   - `mcp-publisher publish mcp/server.json` — after *both* packages
     are live at the pinned versions, or it fails package validation.
