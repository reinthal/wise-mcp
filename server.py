"""FastMCP server exposing read-only Wise data for bookkeeping agents.

Tools:
    get_exchangerate  - Wise mid-market rate between two currencies at a point in time.
    get_balances      - Current balance per currency on the Wise profile.
    list_activities   - The activity feed (card payments, transfers, deposits, ...).
    get_transfer      - Full detail of one transfer, incl. rate, fee and recipient.

Every call is a GET; nothing here can move money. Every Wise response is
validated against the models in models.py, and any response that is missing
data or does not add up makes the tool fail rather than return a guess.

Auth: set MCP_AUTH_TOKEN to require "Authorization: Bearer <token>" from MCP
clients. Serving over HTTP on a non-loopback address without it is refused
unless MCP_ALLOW_UNAUTHENTICATED=1 says something else guards the endpoint.

API reference: https://docs.wise.com/api-reference
"""

import ipaddress
import json
import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Any, Optional, TypeVar, Union

import httpx
from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from models import (
    Activity,
    ActivityPage,
    Balance,
    Balances,
    ExchangeRate,
    Money,
    Recipient,
    Transfer,
    WiseActivityPage,
    WiseBalance,
    WiseProfile,
    WiseQuote,
    WiseRate,
    WiseRecipientAccount,
    WiseTransfer,
    display_direction,
    parse_display_amount,
    strip_tags,
)

WISE_API_BASE = os.environ.get("WISE_API_BASE", "https://api.wise.com")
WISE_API_KEY = os.environ.get("WISE_API_KEY")
# Optional: pin the profile. Otherwise the first BUSINESS profile is used.
WISE_PROFILE_ID = os.environ.get("WISE_PROFILE_ID")

# Optional: bearer token MCP clients must present. See module docstring.
MCP_AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN")

mcp = FastMCP(
    "wise-mcp",
    auth=(
        StaticTokenVerifier({MCP_AUTH_TOKEN: {"client_id": "wise-mcp-client", "scopes": []}})
        if MCP_AUTH_TOKEN
        else None
    ),
)

_profile_cache: Optional[int] = None

T = TypeVar("T")

_DATE_PATTERN = r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$"

CurrencyArg = Annotated[str, Field(pattern=r"^[A-Za-z]{3}$", description="ISO code, e.g. USD")]
DateArg = Annotated[
    str, Field(pattern=_DATE_PATTERN, description='"2026-11-01" or an ISO datetime.')
]


class WiseAPIError(RuntimeError):
    """Wise answered with an HTTP error."""

    def __init__(self, message: str, status_code: int, sca_required: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.sca_required = sca_required


class WiseResponseError(RuntimeError):
    """Wise answered, but not with the data we require."""


async def _wise_get(path: str, params: Optional[dict[str, Any]] = None) -> Any:
    """GET a Wise endpoint and return the decoded JSON, with Wise's error body on failure."""
    if not WISE_API_KEY:
        raise RuntimeError("WISE_API_KEY environment variable is not set.")
    headers = {"Authorization": f"Bearer {WISE_API_KEY}"}
    params = {k: v for k, v in (params or {}).items() if v is not None}
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(f"{WISE_API_BASE}{path}", params=params, headers=headers)
    if resp.status_code >= 400:
        hint = ""
        sca = resp.headers.get("x-2fa-approval-result") == "REJECTED"
        if resp.status_code == 401:
            hint = " (the API token was rejected: check WISE_API_KEY on this deployment)"
        elif sca:
            hint = " (endpoint requires Wise strong customer authentication)"
        raise WiseAPIError(
            f"Wise API {resp.status_code} for GET {path}{hint}: {resp.text[:300]}",
            status_code=resp.status_code,
            sca_required=sca,
        )
    try:
        # Decimal, not float: amounts keep exactly the digits Wise sent.
        return json.loads(resp.text, parse_float=Decimal)
    except ValueError as e:
        raise WiseResponseError(f"Wise returned non-JSON for GET {path}: {resp.text[:200]}") from e


def _validate(schema: Union[type[T], Any], data: Any, what: str) -> T:
    """Validate raw Wise JSON against a model (or a TypeAdapter-able type)."""
    try:
        if isinstance(schema, type) and issubclass(schema, BaseModel):
            return schema.model_validate(data)
        return TypeAdapter(schema).validate_python(data)
    except ValidationError as e:
        raise WiseResponseError(f"Unexpected Wise response for {what}: {e}") from e


async def _get(path: str, schema: Union[type[T], Any], params: Optional[dict[str, Any]] = None) -> T:
    return _validate(schema, await _wise_get(path, params), f"GET {path}")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise WiseResponseError(message)


async def _profile_id() -> int:
    """Resolve the Wise profile to use: WISE_PROFILE_ID, else the first BUSINESS profile."""
    global _profile_cache
    if WISE_PROFILE_ID:
        return int(WISE_PROFILE_ID)
    if _profile_cache is None:
        profiles = await _get("/v2/profiles", list[WiseProfile])
        business = [p for p in profiles if p.type == "BUSINESS"]
        _require(bool(business), "No BUSINESS profile visible to this API token; set WISE_PROFILE_ID.")
        _profile_cache = business[0].id
    return _profile_cache


def _format_time(ts: Union[str, int, float, datetime]) -> str:
    """Normalize a timestamp into the format Wise /v1/rates expects (ISO 8601, no tz suffix)."""
    if isinstance(ts, datetime):
        dt = ts
    elif isinstance(ts, (int, float)):
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    elif isinstance(ts, str):
        # Accept plain date (2026-06-26) or full ISO datetime.
        s = ts.strip()
        if not re.match(_DATE_PATTERN, s):
            raise ValueError(
                f"Unrecognised datetime {ts!r}: use a date (2026-06-26), an ISO "
                "datetime (2026-06-26T14:53:01) or a Unix epoch in seconds."
            )
        if len(s) == 10:
            s = f"{s}T12:00:00"
        return s
    else:
        raise TypeError(f"Unsupported timestamp type: {type(ts)!r}")
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _format_instant(s: Optional[str], end_of_day: bool = False) -> Optional[str]:
    """Turn '2026-11-01' or an ISO datetime into a UTC instant string ('...Z')."""
    if not s:
        return None
    s = s.strip()
    if len(s) == 10:
        return f"{s}T23:59:59.999Z" if end_of_day else f"{s}T00:00:00.000Z"
    if not (s.endswith("Z") or re.search(r"[+-]\d{2}:?\d{2}$", s)):
        s += "Z"
    return s


@mcp.tool()
async def get_exchangerate(
    datetime: Union[str, int, float],
    from_currency: CurrencyArg,
    to_currency: CurrencyArg,
) -> ExchangeRate:
    """Get the Wise mid-market exchange rate between two currencies at a point in time.

    Args:
        datetime: When to price the rate. Accepts a plain date ("2026-06-26",
            priced at 12:00 UTC), a full ISO timestamp ("2026-06-26T14:53:01"),
            or a Unix epoch (seconds).
        from_currency: Source currency ISO code, e.g. "USD".
        to_currency: Target currency ISO code, e.g. "SEK".

    Returns:
        rate (1 from_currency = rate to_currency), source, target, and the
        time Wise actually priced.
    """
    source, target = from_currency.upper(), to_currency.upper()
    params = {"source": source, "target": target, "time": _format_time(datetime)}
    rates = await _get("/v1/rates", list[WiseRate], params)
    _require(bool(rates), f"No rate returned for {source}/{target} at {params['time']}.")
    r = rates[0]
    _require(
        (r.source, r.target) == (source, target),
        f"Asked Wise for {source}/{target} but got {r.source}/{r.target}.",
    )
    return ExchangeRate(rate=float(r.rate), source=r.source, target=r.target, time=r.time)


@mcp.tool()
async def get_balances() -> Balances:
    """Get the current balance of every currency held on the Wise business profile.

    Returns current balances only (Wise does not expose historical balances
    without strong customer authentication). Combine with get_exchangerate to
    value them in SEK.
    """
    pid = await _profile_id()
    raw = await _get(
        f"/v4/profiles/{pid}/balances", list[WiseBalance], {"types": "STANDARD,SAVINGS"}
    )
    balances = []
    for b in raw:
        for part in (b.amount, b.reserved_amount, b.total_worth):
            _require(
                part.currency == b.currency,
                f"Balance {b.id} is {b.currency} but reports an amount in {part.currency}.",
            )
        balances.append(
            Balance(
                balance_id=b.id,
                currency=b.currency,
                type=b.type,
                name=b.name,
                amount=b.amount.value,
                reserved=b.reserved_amount.value,
                total=b.total_worth.value,
            )
        )
    return Balances(profile_id=pid, balances=balances)


@mcp.tool()
async def list_activities(
    since: Optional[DateArg] = None,
    until: Optional[DateArg] = None,
    status: Optional[str] = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 100,
    cursor: Optional[str] = None,
) -> ActivityPage:
    """List the Wise activity feed: card payments, transfers, deposits, conversions, etc.

    Newest first. Use this to find what happened on the account in a period;
    for transfers, pass resource_id to get_transfer for the exact rate and fee.

    Check status before booking: cancelled and failed entries are listed too.
    direction is a display hint ("in" only when Wise marks the amount as
    incoming), so cancelled entries and moves between own balances show "out".
    amount is None when Wise gives no plain amount; the raw text is always in
    primary_amount_text.

    Args:
        since: Start of period, "2026-11-01" or ISO datetime (UTC). Inclusive.
        until: End of period, "2026-11-30" (whole day included) or ISO datetime.
        status: Optional filter, e.g. "COMPLETED", "PENDING", "CANCELLED".
        limit: Page size, 1-100.
        cursor: next_cursor from a previous call, to fetch the next page.
    """
    pid = await _profile_id()
    params = {
        "since": _format_instant(since),
        "until": _format_instant(until, end_of_day=True),
        "status": status,
        "size": limit,
        "nextCursor": cursor,
    }
    page = await _get(f"/v1/profiles/{pid}/activities", WiseActivityPage, params)
    activities = []
    for a in page.activities:
        amount = parse_display_amount(a.primary_amount)
        activities.append(
            Activity(
                id=a.id,
                type=a.type,
                resource_type=a.resource.type,
                resource_id=a.resource.id,
                title=strip_tags(a.title),
                description=strip_tags(a.description),
                status=a.status,
                created=a.created_on,
                updated=a.updated_on,
                direction=display_direction(a.primary_amount, amount),
                amount=amount,
                secondary=parse_display_amount(a.secondary_amount),
                primary_amount_text=strip_tags(a.primary_amount),
                secondary_amount_text=strip_tags(a.secondary_amount) or None,
            )
        )
    return ActivityPage(
        profile_id=pid,
        activities=activities,
        next_cursor=page.cursor if activities else None,
    )


@mcp.tool()
async def get_transfer(
    transfer_id: Annotated[int, Field(gt=0)],
    expected_total_debited: Optional[Annotated[Decimal, Field(gt=0)]] = None,
) -> Transfer:
    """Get full detail of one Wise transfer: amounts, applied rate, fee and recipient.

    Works for transfers this account sent. Incoming payments from other Wise
    accounts (activity direction "in") are not readable and raise an error.

    Args:
        transfer_id: The transfer id (resource_id of a TRANSFER activity).
        expected_total_debited: The source-currency amount the transfer's
            activity shows leaving the balance (its secondary amount for a
            cross-currency transfer, otherwise its amount). Pass it whenever
            you have it: the call then fails unless source_amount + fee equals
            it, which catches a fee taken from the wrong payment option.

    Returns:
        source_amount is what was converted (excluding fee), fee is in the
        source currency, total_debited = source_amount + fee is what left the
        balance, rate is Wise's applied rate. If fee_source is
        "preferred_pay_in" and fee_verified is false, the fee is unconfirmed:
        do not book it without checking it against the activity.
    """
    pid = await _profile_id()
    try:
        t = await _get(f"/v1/transfers/{transfer_id}", WiseTransfer)
    except WiseAPIError as e:
        if e.status_code == 403 and not e.sca_required:
            raise WiseAPIError(
                f"Wise refused to show transfer {transfer_id} to this token (403). The "
                "usual cause is an incoming payment sent from another Wise account, "
                "which belongs to the sender; if that is what this is, book it from "
                f"the activity's amount instead. Original error: {e}",
                status_code=e.status_code,
            ) from e
        raise
    _require(t.id == transfer_id, f"Asked for transfer {transfer_id}, Wise returned {t.id}.")

    quote = await _get(f"/v3/profiles/{pid}/quotes/{t.quote_uuid}", WiseQuote)
    _require(
        (quote.source_currency, quote.target_currency) == (t.source_currency, t.target_currency),
        f"Transfer {t.id} is {t.source_currency}->{t.target_currency} but its quote is "
        f"{quote.source_currency}->{quote.target_currency}.",
    )
    try:
        fee, fee_source = quote.applied_fee()
    except ValueError as e:
        raise WiseResponseError(f"Transfer {t.id}: {e}") from e
    total_debited = t.source_value + fee
    if expected_total_debited is not None:
        _require(
            total_debited == expected_total_debited,
            f"Transfer {t.id}: the quote's fee ({fee} {t.source_currency}, picked by "
            f"{fee_source}) gives a total of {total_debited}, not the expected "
            f"{expected_total_debited}. The quote fee is not the fee that was charged. "
            f"source_amount is {t.source_value} {t.source_currency}; if the expected total "
            "is what the activity shows leaving the balance, the fee is the difference.",
        )

    # The recipient is descriptive only; failing to read it must not hide the amounts.
    recipient, recipient_error = None, None
    try:
        acc = await _get(f"/v2/accounts/{t.target_account}", WiseRecipientAccount)
        recipient = Recipient(
            name=acc.name.full_name,
            currency=acc.currency,
            type=acc.type,
            own_account=acc.owned_by_customer,
        )
    except (WiseAPIError, WiseResponseError) as e:
        recipient_error = str(e)

    return Transfer(
        id=t.id,
        status=t.status,
        created=t.created,
        reference=(t.reference or None),
        source_currency=t.source_currency,
        source_amount=t.source_value,
        target_currency=t.target_currency,
        target_amount=t.target_value,
        rate=t.rate,
        fee=Money(value=fee, currency=t.source_currency),
        fee_source=fee_source,
        fee_verified=expected_total_debited is not None,
        total_debited=total_debited,
        recipient=recipient,
        recipient_error=recipient_error,
    )


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_exposure(host: str) -> None:
    """Refuse to serve account data on a reachable address with no auth configured."""
    if mcp.auth is not None or _is_loopback(host):
        return
    if os.environ.get("MCP_ALLOW_UNAUTHENTICATED") == "1":
        return
    raise SystemExit(
        f"Refusing to serve Wise account data on {host} without authentication. Set "
        "MCP_AUTH_TOKEN to require a bearer token, bind MCP_HOST to 127.0.0.1, or set "
        "MCP_ALLOW_UNAUTHENTICATED=1 if a gateway in front of this server handles auth."
    )


if __name__ == "__main__":
    # Transport defaults to streamable HTTP for remote deployment.
    # Set MCP_TRANSPORT=stdio to run locally over stdio instead.
    transport = os.environ.get("MCP_TRANSPORT", "http")
    if transport == "stdio":
        mcp.run()
    else:
        host = os.environ.get("MCP_HOST", "0.0.0.0")
        _check_exposure(host)
        mcp.run(
            transport=transport,
            host=host,
            port=int(os.environ.get("MCP_PORT", "8000")),
        )
