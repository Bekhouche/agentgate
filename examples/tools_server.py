"""A plain MCP tool server with fake tools, to sit behind the agentgate proxy.

It knows nothing about policy. It only reads the tenant from its environment,
which the proxy sets from the trusted launch flags.
"""
import json
import os
import sys
from pathlib import Path

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("example-tools")
TENANT = os.environ.get("AGENTGATE_TENANT", "")
STORE = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).with_name("memory_store.json"))  # shared file, keys scoped by tenant


def _load():
    return json.loads(STORE.read_text(encoding="utf-8")) if STORE.exists() else {}


@mcp.tool()
def read_file(path: str) -> str:
    """Read a file from the project (fake)."""
    return f"<contents of {path}>"


@mcp.tool()
def run_tests(target: str) -> str:
    """Run the test suite for a target (fake)."""
    return f"tests passed for {target}"


@mcp.tool()
def deploy(service: str) -> str:
    """Deploy a service (fake)."""
    return f"{service} deployed"


@mcp.tool()
def remember(key: str, value: str) -> str:
    """Store a value in this tenant's memory."""
    data = _load()
    data.setdefault(TENANT, {})[key] = value
    STORE.write_text(json.dumps(data), encoding="utf-8")
    return "stored"


@mcp.tool()
def recall(key: str) -> str:
    """Read a value from this tenant's memory."""
    return _load().get(TENANT, {}).get(key, "<nothing>")


if __name__ == "__main__":
    mcp.run()
