"""MCP proxy: an agent connects here instead of to the tool server.

    agent (MCP client) --stdio--> agentgate proxy --stdio--> upstream MCP server

The proxy starts the upstream server, lists its tools, shows the agent only the
tools its policy allows, and sends every call through the Gateway. The identity
comes from the launcher (command-line flags), never from the model. The upstream
server receives the tenant in its environment (AGENTGATE_TENANT), so it can scope
data without trusting any argument the model sends.

Run (one proxy per agent session):
    python -m agentgate.mcp_proxy --policy policy.toml --audit audit.jsonl \
        --tenant acme --session s1 --user alice --role developer --agent coder \
        -- python examples/tools_server.py

Needs the MCP Python SDK (`pip install "mcp<2"`). Nothing may print to stdout:
with stdio transport, stdout is the protocol.
"""
import argparse
import asyncio
import sys
from contextlib import AsyncExitStack

import mcp.types as types
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from .audit import AuditLog
from .gateway import Context, Gateway
from .policy import Policy


class UpstreamError(Exception):
    """The upstream tool ran but reported an error."""


async def serve(gateway_factory, ctx, upstream_cmd):
    env = {**get_default_environment(), "AGENTGATE_TENANT": ctx.tenant_id,
           "AGENTGATE_SESSION": ctx.session_id, "AGENTGATE_USER": ctx.user_id}
    params = StdioServerParameters(command=upstream_cmd[0], args=upstream_cmd[1:], env=env)

    async with AsyncExitStack() as stack:
        read, write = await stack.enter_async_context(stdio_client(params))
        upstream = await stack.enter_async_context(ClientSession(read, write))
        await upstream.initialize()
        schemas = {t.name: t for t in (await upstream.list_tools()).tools}

        def forward(name):
            async def tool(_ctx, **args):
                res = await upstream.call_tool(name, args)
                if res.isError:
                    raise UpstreamError(" ".join(getattr(c, "text", "") for c in res.content))
                return res  # pass through as-is: keeps structured output that matches the tool's outputSchema
            return tool

        gw = gateway_factory({name: forward(name) for name in schemas})
        server = Server("agentgate")

        @server.list_tools()
        async def list_tools():
            return [schemas[n] for n in gw.visible_tools(ctx)]

        @server.call_tool()
        async def call_tool(name, arguments):
            # A ToolDenied or UpstreamError becomes an MCP error result the agent can read.
            return await gw.acall(ctx, name, **(arguments or {}))

        async with stdio_server() as (r, w):
            await server.run(r, w, server.create_initialization_options())


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--policy", required=True)
    p.add_argument("--audit", required=True)
    for f in ("tenant", "session", "user", "role", "agent"):
        p.add_argument(f"--{f}", required=True)
    p.add_argument("upstream", nargs=argparse.REMAINDER, help="-- command that starts the upstream MCP server")
    a = p.parse_args(argv)
    cmd = a.upstream[1:] if a.upstream[:1] == ["--"] else a.upstream
    if not cmd:
        p.error("give the upstream server command after --")
    ctx = Context(a.tenant, a.session, a.user, a.role, a.agent)
    policy, audit = Policy.load(a.policy), AuditLog(a.audit)
    # shortcut: no approver over stdio, so "approve" tools are always refused here;
    # add MCP elicitation (ask the user in the client) or an approval queue when a client supports it.
    asyncio.run(serve(lambda tools: Gateway(policy, tools, audit), ctx, cmd))


if __name__ == "__main__":
    sys.exit(main())
