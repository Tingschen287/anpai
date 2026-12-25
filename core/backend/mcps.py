"""Read-only catalog of locally configured MCP servers behind GET /v1/mcps."""
from core.connectors.mcp_catalog import discover_local_mcps

from .registry import caller


def index(backend, params, query, body, headers):
    caller(headers)
    return 200, {'items': discover_local_mcps()}


OPERATIONS = {'get_mcps': index}
