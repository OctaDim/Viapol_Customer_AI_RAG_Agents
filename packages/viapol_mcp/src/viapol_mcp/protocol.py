"""Streamable HTTP endpoints and client sessions for the Viapol services."""

import hmac
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult
from starlette.datastructures import Headers
from starlette.responses import Response

from .models import MCPModel, StructuredResult

LOOPBACK = {"127.0.0.1", "localhost", "::1"}


@dataclass(frozen=True)
class Peer:
    url: str
    token: str = field(repr=False)


def peer(role: str, port: int) -> Peer:
    url = os.environ.get(f"VIAPOL_MCP_{role}_URL", f"http://127.0.0.1:{port}/mcp")
    parts = urlsplit(url)
    if (parts.scheme not in {"http", "https"} or not parts.hostname
            or (parts.scheme == "http" and parts.hostname not in LOOPBACK)
            or parts.username or parts.password or parts.query or parts.fragment or parts.path != "/mcp"):
        raise ValueError("Invalid private MCP address")
    _ = parts.port
    return Peer(url, token_for(role))


def token_for(role: str) -> str:
    key = os.environ.get(f"VIAPOL_MCP_{role}_TOKEN", "")
    other = os.environ.get("VIAPOL_MCP_DOMAIN_TOKEN" if role == "SOURCE" else "VIAPOL_MCP_SOURCE_TOKEN")
    other_roles = {os.environ.get(f"VIAPOL_{name}_SERVICE_TOKEN") for name in ("PUBLIC", "STAFF", "AIRFLOW")}
    if not key or key in other_roles | {other} or not key.isascii() or any(c.isspace() for c in key):
        raise ValueError("Expected distinct private MCP credentials")
    return key


def create_server(label: str, role: str, port: int, *, progress=False) -> FastMCP:
    public_host = os.environ.get(f"VIAPOL_MCP_{role}_HOST", "127.0.0.1")
    if not public_host or not all(c.isascii() and (c.isalnum() or c in ".-") for c in public_host):
        raise ValueError("Invalid MCP host")
    return FastMCP(
        label, stateless_http=True, json_response=not progress,
        host=os.environ.get(f"VIAPOL_MCP_{role}_BIND", "127.0.0.1"),
        port=int(os.environ.get(f"VIAPOL_MCP_{role}_PORT", str(port))),
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[public_host, f"{public_host}:*"], allowed_origins=[],
        ),
    )


class RequireToken:
    def __init__(self, app, token: str):
        self.app = app
        self.expected = ("Bearer " + token).encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            if headers.getlist("origin"):
                await Response(status_code=403)(scope, receive, send)
                return
            supplied = headers.getlist("authorization")
            if len(supplied) != 1 or not hmac.compare_digest(supplied[0].encode(), self.expected):
                await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
        await self.app(scope, receive, send)


def protected_app(server: FastMCP, role: str):
    app = server.streamable_http_app()
    app.add_middleware(RequireToken, token=token_for(role))
    return app


@asynccontextmanager
async def session(endpoint: Peer, timeout: float):
    async with (
        httpx.AsyncClient(
            headers={"Authorization": f"Bearer {endpoint.token}"},
            timeout=timeout, follow_redirects=False, trust_env=False,
        ) as http,
        streamable_http_client(endpoint.url, http_client=http) as (read, write, _),
        ClientSession(read, write) as client,
    ):
        await client.initialize()
        yield client


async def discover(client: ClientSession):
    page = await client.list_tools()
    tools = list(page.tools)
    while page.nextCursor:
        page = await client.list_tools(cursor=page.nextCursor)
        tools.extend(page.tools)
    return tools


def decode[T: MCPModel](result: CallToolResult, model: type[T]) -> StructuredResult[T]:
    if result.isError or result.structuredContent is None:
        raise ValueError("MCP tool did not provide a structured result")
    return StructuredResult(structured_content=model.model_validate(result.structuredContent))
