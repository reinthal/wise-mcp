"""FastMCP server exposing Wise mid-market exchange rates.

Wraps the Wise historical rate endpoint so an agent can look up the
mid-market rate between two currencies at a given point in time (e.g.
Wise mid-market USD/SEK on 2026-06-26).

API reference: https://docs.wise.com/api-reference/rate
"""

import os
from datetime import datetime, timezone
from typing import Any, Dict, Union

import httpx
from fastmcp import FastMCP

WISE_API_BASE = os.environ.get("WISE_API_BASE", "https://api.wise.com")
WISE_API_KEY = os.environ.get("WISE_API_KEY")

mcp = FastMCP("wise-mcp")


def _format_time(ts: Union[str, int, float, datetime]) -> str:
    """Normalize a timestamp into the format Wise expects (ISO 8601, no tz suffix)."""
    if isinstance(ts, datetime):
        dt = ts
    elif isinstance(ts, (int, float)):
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    elif isinstance(ts, str):
        # Accept plain date (2026-06-26) or full ISO datetime.
        s = ts.strip()
        if len(s) == 10 and s.count("-") == 2:
            s = f"{s}T12:00:00"
        return s
    else:
        raise TypeError(f"Unsupported timestamp type: {type(ts)!r}")
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


@mcp.tool()
async def get_exchangerate(
    datetime: Union[str, int, float],
    from_currency: str,
    to_currency: str,
) -> Dict[str, Any]:
    """Get the Wise mid-market exchange rate between two currencies at a point in time.

    Args:
        datetime: When to price the rate. Accepts a plain date ("2026-06-26",
            priced at 12:00 UTC), a full ISO timestamp ("2026-06-26T14:53:01"),
            or a Unix epoch (seconds).
        from_currency: Source currency ISO code, e.g. "USD".
        to_currency: Target currency ISO code, e.g. "SEK".

    Returns:
        Dict with keys:
            rate (float): mid-market rate, i.e. 1 from_currency = rate to_currency.
            source (str): source currency code.
            target (str): target currency code.
            time (str): timestamp Wise actually priced, ISO 8601.
    """
    if not WISE_API_KEY:
        raise RuntimeError("WISE_API_KEY environment variable is not set.")

    params = {
        "source": from_currency.upper(),
        "target": to_currency.upper(),
        "time": _format_time(datetime),
    }
    headers = {"Authorization": f"Bearer {WISE_API_KEY}"}

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(
            f"{WISE_API_BASE}/v1/rates",
            params=params,
            headers=headers,
        )
    resp.raise_for_status()
    data = resp.json()

    if not data:
        raise ValueError(
            f"No rate returned for {params['source']}/{params['target']} "
            f"at {params['time']}."
        )

    entry = data[0]
    return {
        "rate": float(entry["rate"]),
        "source": entry["source"],
        "target": entry["target"],
        "time": entry["time"],
    }


if __name__ == "__main__":
    # Transport defaults to streamable HTTP for remote deployment.
    # Set MCP_TRANSPORT=stdio to run locally over stdio instead.
    transport = os.environ.get("MCP_TRANSPORT", "http")
    if transport == "stdio":
        mcp.run()
    else:
        mcp.run(
            transport=transport,
            host=os.environ.get("MCP_HOST", "0.0.0.0"),
            port=int(os.environ.get("MCP_PORT", "8000")),
        )
