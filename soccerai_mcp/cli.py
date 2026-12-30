"""soccerai-mcp CLI — stdio MCP server entry point.

`soccerai-mcp` runs the FastMCP server over stdio (local mode: anonymous
bets use a local journal, keyed calls sync with soccerai.io).
`soccerai-mcp set-key <sai_live_...>` stores the key in
~/.soccerai/config.json (0600) for users who prefer file config over the
SOCCERAI_API_KEY env var.
"""
import argparse
import json
import os
from pathlib import Path
from typing import Optional

from . import __version__
from .server import _soccerai_home, build_mcp_server


def _write_key(key: str) -> Path:
    cfg = _soccerai_home() / "config.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data["api_key"] = key
    cfg.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.chmod(cfg, 0o600)
    return cfg


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(
        prog="soccerai-mcp",
        description="SoccerAI MCP server over stdio (local mode).",
    )
    parser.add_argument(
        "--version", action="version", version=f"soccerai-mcp {__version__}"
    )
    sub = parser.add_subparsers(dest="command")
    set_key = sub.add_parser(
        "set-key",
        help="Store a sai_live_* API key in ~/.soccerai/config.json",
    )
    set_key.add_argument("key")
    args = parser.parse_args(argv)
    if args.command == "set-key":
        if not args.key.startswith("sai_live_"):
            parser.exit(
                2,
                "error: SoccerAI keys look like 'sai_live_...' — create one "
                "at https://soccerai.io/member/security\n",
            )
        cfg = _write_key(args.key)
        print(f"API key saved to {cfg} (permissions 0600)")
        return
    build_mcp_server(mode="local").run(transport="stdio")


if __name__ == "__main__":
    main()
