# wise-mcp

Read-only MCP server for one Wise profile, built for bookkeeping agents. Every call
to Wise is a GET.

| Tool | Returns |
| --- | --- |
| `get_exchangerate` | Wise's mid-market rate for a currency pair at a past moment. |
| `get_balances` | What the profile holds now, per currency. |
| `list_activities` | Card payments, transfers, deposits and fees, filtered by period and status. |
| `get_transfer` | A transfer the profile sent, split into amount, fee, total, rate and recipient. |

A tool either returns what Wise said or fails with a message written for the calling
model: what went wrong, and whether changing the arguments or retrying can help. It
never fills a gap with a guess.

## Layout

- `server.py`: the tools, profile selection and start-up.
- `wise_api.py`: the one function that talks to Wise, and every error message about it.
- `models.py`: the shapes read from Wise and returned to the model.

## Configuration

| Variable | Purpose |
| --- | --- |
| `WISE_API_KEY` | Wise API token. Required. |
| `WISE_PROFILE_ID` | Profile to read. Needed only when the token does not see exactly one business profile. |
| `MCP_AUTH_TOKEN` | If set, MCP clients must send `Authorization: Bearer <token>`. |
| `MCP_ALLOW_UNAUTHENTICATED` | Set to `1` to serve without `MCP_AUTH_TOKEN` on a non-loopback address, when something in front of the server handles auth. |
| `MCP_TRANSPORT` | `http` (default) or `stdio`. |
| `MCP_HOST`, `MCP_PORT` | Bind address for HTTP. Default `0.0.0.0:8000`. |

The server exposes account data, so `python server.py` refuses to start over HTTP on
a non-loopback address unless `MCP_AUTH_TOKEN` or `MCP_ALLOW_UNAUTHENTICATED=1` is set.

## How Wise behaves, and what the server does about it

These were measured against the live API and are the reason for the less obvious code.

- **Transfer fees.** A transfer carries no fee, and its quote lists a fee per way of
  paying without saying which applied. `get_transfer` returns a fee only when every
  quoted fee that adds up to the transfer's amounts is the same, or when the caller
  passes `total_paid` from the activity and exactly one fee fits.
- **Activity dates.** Wise filters `since` and `until` on a timestamp that differs from
  the visible creation time by seconds to an hour. The server asks Wise for a day more
  on each side and applies the period itself, so adjacent periods never overlap or
  leave a gap.
- **Future rates.** Asked for a rate in the future, Wise answers with the current one.
  The server refuses instead.
- **Amount text.** Activity amounts are display strings whose format follows the
  `Accept-Language` header. The server always asks in English and reads only
  `1,005.80 USD`-style text; anything else is returned as text with a null amount.
- **Incoming transfers.** Transfers sent by another Wise customer answer 403, and those
  sent by the user's other profile describe the sender's costs. Both are refused with
  an explanation.

## Tests

```bash
uv run pytest
```
