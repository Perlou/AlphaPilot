"""MCP server：research 与 ops 两个 profile，支持 stdio 与 streamable-http（M2）。"""

from alphapilot.mcp.auth import (
    ALLOWED_MCP_ROLES,
    FORBIDDEN_MCP_SCOPES,
    ApiKeyMiddleware,
    ApiKeyRecord,
    ApiKeyRepository,
    InMemoryApiKeyRepository,
    current_mcp_actor,
    hash_api_key,
)
from alphapilot.mcp.gateway import MCPGateway
from alphapilot.mcp.schema import signature_from_model
from alphapilot.mcp.server import INSTRUCTIONS, McpProfile, build_http_app, build_server
from alphapilot.mcp.sessions import SessionRegistry

__all__ = [
    "ALLOWED_MCP_ROLES",
    "FORBIDDEN_MCP_SCOPES",
    "INSTRUCTIONS",
    "ApiKeyMiddleware",
    "ApiKeyRecord",
    "ApiKeyRepository",
    "InMemoryApiKeyRepository",
    "MCPGateway",
    "McpProfile",
    "SessionRegistry",
    "build_http_app",
    "build_server",
    "current_mcp_actor",
    "hash_api_key",
    "signature_from_model",
]
