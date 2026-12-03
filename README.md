# wise-mcp

Read-only MCP server for Wise: exchange rates, balances, the activity feed and
transfer detail. Every call to Wise is a GET.

## Configuration

| Variable | Purpose |
| --- | --- |
| `WISE_API_KEY` | Wise API token. Required. |
| `WISE_PROFILE_ID` | Profile to read. Defaults to the first BUSINESS profile. |
| `MCP_AUTH_TOKEN` | If set, MCP clients must send `Authorization: Bearer <token>`. |
| `MCP_ALLOW_UNAUTHENTICATED` | Set to `1` to serve without `MCP_AUTH_TOKEN` on a non-loopback address, when something in front of the server handles auth. |
| `MCP_TRANSPORT` | `http` (default) or `stdio`. |
| `MCP_HOST`, `MCP_PORT` | Bind address for HTTP. Default `0.0.0.0:8000`. |

The server exposes account data, so `python server.py` refuses to start over
HTTP on a non-loopback address unless `MCP_AUTH_TOKEN` or
`MCP_ALLOW_UNAUTHENTICATED=1` is set.

## Tests

```bash
uv run pytest
```
