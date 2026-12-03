import datetime as dt
import ipaddress
import os
from decimal import Decimal
from typing import Annotated

from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from pydantic import Field

from models import (
    ActivityPage,
    ActivityStatus,
    Balance,
    Balances,
    ExchangeRate,
    Money,
    Recipient,
    Transfer,
    WiseProfile,
    WiseQuote,
    WiseTransfer,
)
from wise_api import TELL_THE_USER, WiseError, fetch

PROFILE_ID = os.environ.get("WISE_PROFILE_ID")
AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN")

UTC = dt.UTC
NOON = dt.time(12)
START_OF_DAY = dt.time.min
END_OF_DAY = dt.time.max
CLOCK_TOLERANCE = dt.timedelta(minutes=1)
WISE_DATE_FILTER_IMPRECISION = dt.timedelta(days=1)
EARLIEST_SINCE_WISE_ACCEPTS = dt.datetime(1970, 1, 1, tzinfo=UTC)
LATEST_MOMENT = dt.datetime.max.replace(tzinfo=UTC)

READ_ONLY = {"readOnlyHint": True}

CurrencyCode = Annotated[str, Field(pattern=r"^[A-Za-z]{3}$", description="ISO 4217 code such as USD.")]
OneRate = Annotated[list[ExchangeRate], Field(min_length=1, max_length=1)]

mcp = FastMCP(
    "wise-mcp",
    instructions=(
        "Read-only view of one Wise profile, for bookkeeping. list_activities shows what "
        "happened; get_transfer splits a transfer the profile sent into amount, fee and "
        "total; get_balances shows what is held now; get_exchangerate prices a currency "
        "pair at a past moment. Amounts are decimal strings paired with their currency. "
        "When a tool fails, its message says what went wrong and whether changing the "
        "arguments or retrying can help. Never replace a failed lookup with an estimate."
    ),
    auth=(
        StaticTokenVerifier({AUTH_TOKEN: {"client_id": "wise-mcp-client", "scopes": []}})
        if AUTH_TOKEN
        else None
    ),
)

_profile_in_use: WiseProfile | None = None


async def _profile() -> WiseProfile:
    global _profile_in_use
    if _profile_in_use is None:
        visible = await fetch(
            "/v2/profiles", list[WiseProfile], "the profiles this server's Wise API token can see"
        )
        _profile_in_use = _chosen(visible)
    return _profile_in_use


def _chosen(visible: list[WiseProfile]) -> WiseProfile:
    if PROFILE_ID:
        wanted = [profile for profile in visible if str(profile.id) == PROFILE_ID]
        problem = f"WISE_PROFILE_ID={PROFILE_ID} is not one of the profiles its API token can see"
    else:
        wanted = [profile for profile in visible if profile.type == "BUSINESS"]
        problem = (
            f"its API token can see {len(wanted)} business profiles and WISE_PROFILE_ID "
            "does not say which to use"
        )
    if len(wanted) != 1:
        seen = ", ".join(f"{profile.id} ({profile.type})" for profile in visible) or "none"
        raise WiseError(
            f"This server cannot tell which Wise profile to read: {problem}. "
            f"Profiles it can see: {seen}. {TELL_THE_USER}"
        )
    return wanted[0]


def _moment(text: str, argument: str, time_of_whole_day: dt.time) -> dt.datetime:
    text = text.strip()
    try:
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        raise WiseError(
            f'{argument}="{text}" is neither a date like 2026-11-01 nor an ISO 8601 time '
            "like 2026-11-01T14:30:00+01:00."
        ) from None
    if len(text) <= len("2026-11-01"):
        moment = dt.datetime.combine(moment, time_of_whole_day)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _past_moment_to_price(when: str | float) -> dt.datetime:
    if isinstance(when, str):
        moment = _moment(when, "datetime", NOON)
    else:
        try:
            moment = dt.datetime.fromtimestamp(when, UTC)
        except (OverflowError, OSError, ValueError):
            raise WiseError(f"datetime={when} is not a Unix time in seconds.") from None
    if moment > dt.datetime.now(UTC) + CLOCK_TOLERANCE:
        raise WiseError(
            f"datetime={when!r} is {moment:%Y-%m-%d %H:%M} UTC, which has not happened yet "
            "(a date alone means 12:00 UTC). Wise would answer with the current rate "
            "instead, so nothing is returned. Ask for a moment that has passed."
        )
    return moment


def _for_wise_feed(moment: dt.datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@mcp.tool(annotations=READ_ONLY)
async def get_exchangerate(
    datetime: str | int | float,
    from_currency: CurrencyCode,
    to_currency: CurrencyCode,
) -> ExchangeRate:
    """Get the Wise mid-market exchange rate between two currencies at a past moment.

    Args:
        datetime: The moment to price: a date ("2026-06-26", priced at 12:00 UTC), an
            ISO 8601 time ("2026-06-26T14:53:01+02:00", UTC when it has no offset), or a
            Unix time in seconds as a number. It must not be in the future.
        from_currency: The currency one unit of which is priced, e.g. "USD".
        to_currency: The currency the price is expressed in, e.g. "SEK".
    """
    source, target = from_currency.upper(), to_currency.upper()
    asked = _past_moment_to_price(datetime).strftime("%Y-%m-%dT%H:%M:%S+0000")
    [rate] = await fetch(
        "/v1/rates",
        OneRate,
        f"the {source}/{target} rate at {asked}",
        meanings={
            400: f"Wise does not price {source}/{target}; check both currency codes.",
            404: (
                f"Wise has no {source}/{target} rate for that moment, most likely because "
                "it lies before the start of Wise's rate history."
            ),
        },
        source=source,
        target=target,
        time=asked,
    )
    if (rate.source, rate.target) != (source, target):
        raise WiseError(
            f"Wise was asked for {source}/{target} but answered with {rate.source}/"
            f"{rate.target}, so nothing is returned. {TELL_THE_USER}"
        )
    return rate


@mcp.tool(annotations=READ_ONLY)
async def get_balances() -> Balances:
    """Get what the Wise profile holds right now, per currency.

    Wise gives current balances only, not balances at a past date.
    """
    profile = await _profile()
    balances = await fetch(
        f"/v4/profiles/{profile.id}/balances",
        list[Balance],
        "the balances",
        types="STANDARD,SAVINGS",
    )
    return Balances(balances=balances)


@mcp.tool(annotations=READ_ONLY)
async def list_activities(
    since: str | None = None,
    until: str | None = None,
    status: ActivityStatus | None = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 100,
    cursor: str | None = None,
) -> ActivityPage:
    """List what happened on the Wise profile: card payments, transfers, deposits, fees.

    Entries come roughly newest first. Keep calling with next_cursor until it is null;
    a page can hold fewer entries than limit, even none.

    Args:
        since: Only entries created at or after this: a date ("2026-11-01", from 00:00
            UTC) or an ISO 8601 time (UTC when it has no offset).
        until: Only entries created at or before this: a date ("2026-11-30", through the
            end of that day in UTC) or an ISO 8601 time.
        status: Only entries in this state.
        limit: Entries Wise is asked for per page.
        cursor: next_cursor of the previous page. Keep the other arguments unchanged.
    """
    first = _moment(since, "since", START_OF_DAY) if since else None
    last = _moment(until, "until", END_OF_DAY) if until else None
    profile = await _profile()
    page = await fetch(
        f"/v1/profiles/{profile.id}/activities",
        ActivityPage,
        "the activity feed",
        meanings={
            400: (
                "Wise rejected the request. A cursor must be the next_cursor of the "
                "previous page, used with the same other arguments."
            )
        },
        since=first and _for_wise_feed(_widened_start(first)),
        until=last and _for_wise_feed(_widened_end(last)),
        status=status,
        size=limit,
        nextCursor=cursor,
    )
    in_period = [
        activity
        for activity in page.activities
        if (first is None or first <= activity.created)
        and (last is None or activity.created <= last)
    ]
    return page.model_copy(update={"activities": in_period})


def _widened_start(first: dt.datetime) -> dt.datetime:
    imprecision = WISE_DATE_FILTER_IMPRECISION
    return max(first, EARLIEST_SINCE_WISE_ACCEPTS + imprecision) - imprecision


def _widened_end(last: dt.datetime) -> dt.datetime:
    imprecision = WISE_DATE_FILTER_IMPRECISION
    return min(last, LATEST_MOMENT - imprecision) + imprecision


@mcp.tool(annotations=READ_ONLY)
async def get_transfer(
    transfer_id: Annotated[int, Field(gt=0)],
    total_paid: Annotated[Decimal, Field(gt=0)] | None = None,
) -> Transfer:
    """Break one transfer the profile sent into amount, fee, total, rate and recipient.

    Wise records the fees it quoted for each way of paying, not which one applied. The
    fee is returned only when it is certain: when every quoted fee that adds up to the
    transfer is the same, or when total_paid singles one out. Otherwise the call fails
    and says what to pass.

    Incoming payments cannot be broken down, because their details belong to the
    sender: book those from the activity.

    Args:
        transfer_id: resource_id of an activity whose resource_type is TRANSFER.
        total_paid: What the transfer cost in its source currency, fee included, as
            shown on its activity: the activity's secondary_amount when it has one,
            otherwise its amount. Pass it whenever you have the activity.
    """
    profile = await _profile()
    transfer = await fetch(
        f"/v1/transfers/{transfer_id}",
        WiseTransfer,
        f"transfer {transfer_id}",
        meanings={
            403: (
                "The transfer belongs to another Wise customer, so it is an incoming "
                "payment whose breakdown only its sender can see. Book it from the "
                "amount on its activity instead."
            ),
            404: (
                "No transfer with that id belongs to this Wise user. Use the resource_id "
                "of an activity whose resource_type is TRANSFER."
            ),
        },
    )
    if not transfer.sent_by(profile):
        raise WiseError(
            f"Transfer {transfer_id} was sent by another profile of the same Wise user, so "
            "for this profile it is an incoming payment: its fee and source amount were "
            "paid by the sender. Book it from the amount on its activity instead."
        )
    quote = await fetch(
        f"/v3/profiles/{profile.id}/quotes/{transfer.quote_uuid}",
        WiseQuote,
        f"the quote behind transfer {transfer_id}",
    )
    fee = _certain_fee(transfer, quote, total_paid)
    recipient, recipient_error = await _recipient(transfer)
    return Transfer(
        id=transfer.id,
        status=transfer.status,
        created=transfer.created,
        reference=transfer.reference or None,
        source_amount=transfer.in_source_currency(transfer.source_value),
        target_amount=Money(value=transfer.target_value, currency=transfer.target_currency),
        rate=transfer.rate,
        fee=transfer.in_source_currency(fee),
        total_paid=transfer.in_source_currency(transfer.source_value + fee),
        recipient=recipient,
        recipient_error=recipient_error,
    )


def _certain_fee(transfer: WiseTransfer, quote: WiseQuote, total_paid: Decimal | None) -> Decimal:
    quoted = quote.fees_that_add_up_to(transfer)
    fitting = {
        fee for fee in quoted if total_paid is None or transfer.source_value + fee == total_paid
    }
    if len(fitting) == 1:
        return next(iter(fitting))

    currency = transfer.source_currency
    totals = ", ".join(format(transfer.source_value + fee, "f") for fee in sorted(quoted))
    if not quoted:
        problem = (
            "none of the fees Wise quoted for it adds up to its amounts, so its fee cannot "
            f"be determined. Do not estimate it. {TELL_THE_USER}"
        )
    elif total_paid is None:
        problem = (
            f"Wise quoted {len(quoted)} different fees for it, one per way of paying, and "
            "does not record which applied. Call again with total_paid: the "
            f"{currency} amount, fee included, shown on the transfer's activity (its "
            f"secondary_amount when it has one). It should be one of: {totals}."
        )
    else:
        problem = (
            f"total_paid={format(total_paid, 'f')} does not fit: with the fees Wise quoted "
            f"for it, the total would be one of: {totals}. Pass the {currency} amount "
            "shown on the transfer's activity. If that is none of these, do not estimate "
            "the fee; tell the user."
        )
    raise WiseError(
        f"Transfer {transfer.id} ({transfer.status}) sent {format(transfer.source_value, 'f')} "
        f"{currency} before fees, but {problem}"
    )


async def _recipient(transfer: WiseTransfer) -> tuple[Recipient | None, str | None]:
    if transfer.target_account is None:
        return None, "Wise lists no recipient account for this transfer."
    try:
        recipient = await fetch(
            f"/v2/accounts/{transfer.target_account}",
            Recipient,
            f"the recipient of transfer {transfer.id}",
        )
    except WiseError as error:
        return None, str(error)
    return recipient, None


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _refuse_to_expose_account_data(host: str) -> None:
    protected = mcp.auth is not None or os.environ.get("MCP_ALLOW_UNAUTHENTICATED") == "1"
    if not protected and not _is_loopback(host):
        raise SystemExit(
            f"Refusing to serve Wise account data on {host} without authentication. Set "
            "MCP_AUTH_TOKEN to require a bearer token, bind MCP_HOST to 127.0.0.1, or set "
            "MCP_ALLOW_UNAUTHENTICATED=1 if a gateway in front of this server handles auth."
        )


def main() -> None:
    transport = os.environ.get("MCP_TRANSPORT", "http")
    if transport == "stdio":
        mcp.run()
        return
    host = os.environ.get("MCP_HOST", "0.0.0.0")
    _refuse_to_expose_account_data(host)
    mcp.run(transport=transport, host=host, port=int(os.environ.get("MCP_PORT", "8000")))


if __name__ == "__main__":
    main()
