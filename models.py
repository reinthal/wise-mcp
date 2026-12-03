"""Pydantic models for the Wise API (inbound) and the MCP tools (outbound).

Inbound models describe the subset of each Wise response that the tools rely
on. Every field we need is required: if Wise omits it, sends null, or sends the
wrong type, validation fails and the tool call errors instead of quietly
returning partial or wrong numbers. Fields we do not use are ignored.

Money is Decimal throughout, so amounts are never rounded through floats.
"""

import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal, Optional

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
)

# --------------------------------------------------------------------------
# Shared types
# --------------------------------------------------------------------------

Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$", description="ISO 4217 code, e.g. USD")]
Amount = Annotated[Decimal, Field(allow_inf_nan=False)]
NonNegativeAmount = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
FeeSource = Literal["pay_in", "preferred_pay_in", "all_options_agree"]
PositiveRate = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]


def _assume_utc(dt: datetime) -> datetime:
    """Wise sends some timestamps without an offset; those are UTC."""
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


UtcDatetime = Annotated[datetime, AfterValidator(_assume_utc)]


class WiseModel(BaseModel):
    """Base for Wise responses: ignore unknown fields, never coerce silently."""

    model_config = ConfigDict(extra="ignore", frozen=True, populate_by_name=True)


class ToolModel(BaseModel):
    """Base for tool outputs: the schema the agent sees is exactly this."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class Money(ToolModel):
    value: NonNegativeAmount
    currency: Currency


# --------------------------------------------------------------------------
# Wise responses
# --------------------------------------------------------------------------


class WiseRate(WiseModel):
    """Item of GET /v1/rates."""

    rate: PositiveRate
    source: Currency
    target: Currency
    time: AwareDatetime


class WiseProfile(WiseModel):
    """Item of GET /v2/profiles."""

    id: PositiveInt
    type: Literal["PERSONAL", "BUSINESS"]


class WiseAmount(WiseModel):
    value: Amount
    currency: Currency


class WiseBalance(WiseModel):
    """Item of GET /v4/profiles/{id}/balances."""

    id: PositiveInt
    currency: Currency
    type: Literal["STANDARD", "SAVINGS"]
    name: Optional[str] = None
    amount: WiseAmount
    reserved_amount: WiseAmount = Field(alias="reservedAmount")
    total_worth: WiseAmount = Field(alias="totalWorth")


class WiseActivityResource(WiseModel):
    type: str = Field(min_length=1)
    id: str = Field(min_length=1)


class WiseActivity(WiseModel):
    """Item of GET /v1/profiles/{id}/activities."""

    id: str = Field(min_length=1)
    type: str = Field(min_length=1)
    resource: WiseActivityResource
    title: str
    description: Optional[str] = None
    # Display strings. Not every activity carries an amount (e.g. card orders).
    primary_amount: Optional[str] = Field(default=None, alias="primaryAmount")
    secondary_amount: Optional[str] = Field(default=None, alias="secondaryAmount")
    status: str = Field(min_length=1)
    created_on: AwareDatetime = Field(alias="createdOn")
    updated_on: Optional[AwareDatetime] = Field(default=None, alias="updatedOn")


class WiseActivityPage(WiseModel):
    activities: list[WiseActivity]
    cursor: Optional[str] = None


class WiseTransfer(WiseModel):
    """GET /v1/transfers/{id}."""

    id: PositiveInt
    status: str = Field(min_length=1)
    created: UtcDatetime
    reference: Optional[str] = None
    source_currency: Currency = Field(alias="sourceCurrency")
    source_value: NonNegativeAmount = Field(alias="sourceValue")
    target_currency: Currency = Field(alias="targetCurrency")
    target_value: NonNegativeAmount = Field(alias="targetValue")
    rate: PositiveRate
    quote_uuid: str = Field(alias="quoteUuid", min_length=1)
    target_account: PositiveInt = Field(alias="targetAccount")


class WiseQuoteFee(WiseModel):
    total: NonNegativeAmount


class WiseQuotePaymentOption(WiseModel):
    pay_in: str = Field(alias="payIn")
    pay_out: str = Field(alias="payOut")
    disabled: bool = False
    fee: WiseQuoteFee


class WiseQuote(WiseModel):
    """GET /v3/profiles/{id}/quotes/{uuid}."""

    source_currency: Currency = Field(alias="sourceCurrency")
    target_currency: Currency = Field(alias="targetCurrency")
    pay_in: Optional[str] = Field(default=None, alias="payIn")
    preferred_pay_in: Optional[str] = Field(default=None, alias="preferredPayIn")
    pay_out: str = Field(alias="payOut", min_length=1)
    payment_options: list[WiseQuotePaymentOption] = Field(alias="paymentOptions", min_length=1)

    def applied_fee(self) -> tuple[Decimal, FeeSource]:
        """The fee for the pay-in/pay-out used, and how it was determined.

        A quote lists ~30 payment options with very different fees, so picking
        the wrong one silently would book a wrong fee. Raises if no single
        option can be pinned down. "preferred_pay_in" is the weakest basis: it
        is what was asked for when the quote was created, which is not
        necessarily how the transfer ended up being funded.
        """
        options = [
            o for o in self.payment_options if o.pay_out == self.pay_out and not o.disabled
        ]
        pay_in = self.pay_in or self.preferred_pay_in
        if pay_in:
            source: FeeSource = "pay_in" if self.pay_in else "preferred_pay_in"
            matches = [o for o in options if o.pay_in == pay_in]
            if len(matches) != 1:
                raise ValueError(
                    f"Expected exactly one {pay_in}->{self.pay_out} payment option on the "
                    f"quote, found {len(matches)}."
                )
            return matches[0].fee.total, source
        fees = {o.fee.total for o in options}
        if len(fees) != 1:
            raise ValueError(
                f"Quote does not say how the transfer was paid in, and the "
                f"{self.pay_out} options disagree on the fee ({sorted(fees)})."
            )
        return fees.pop(), "all_options_agree"


class WiseAccountName(WiseModel):
    full_name: str = Field(alias="fullName", min_length=1)


class WiseRecipientAccount(WiseModel):
    """GET /v2/accounts/{id}."""

    name: WiseAccountName
    currency: Currency
    type: str = Field(min_length=1)
    owned_by_customer: bool = Field(alias="ownedByCustomer")


# --------------------------------------------------------------------------
# Tool outputs
# --------------------------------------------------------------------------


class ExchangeRate(ToolModel):
    # A JSON number, as this tool has always returned (it predates the others).
    rate: float = Field(
        gt=0, allow_inf_nan=False, description="Mid-market rate: 1 source = rate target."
    )
    source: Currency
    target: Currency
    time: AwareDatetime = Field(description="Timestamp Wise actually priced.")


class Balance(ToolModel):
    balance_id: PositiveInt
    currency: Currency
    type: Literal["STANDARD", "SAVINGS"]
    name: Optional[str] = Field(description="Set for savings jars.")
    amount: Amount = Field(description="Available.")
    reserved: Amount
    total: Amount = Field(description="Available plus reserved.")


class Balances(ToolModel):
    profile_id: PositiveInt
    balances: list[Balance]


class Activity(ToolModel):
    id: str
    type: str = Field(description="e.g. CARD_PAYMENT, TRANSFER, BALANCE_DEPOSIT, CARD_CHECK.")
    resource_type: str
    resource_id: str = Field(
        description="For an outgoing TRANSFER, pass to get_transfer."
    )
    title: str = Field(description="Counterparty or merchant.")
    description: str
    status: str
    created: AwareDatetime
    updated: Optional[AwareDatetime]
    direction: Optional[Literal["in", "out"]] = Field(
        description=(
            '"in" if Wise marks the amount as incoming, otherwise "out". This is a '
            "display hint, not a ledger fact: cancelled or failed entries (see status) "
            'and moves between own balances (e.g. INTERBALANCE) also show as "out". '
            "None for zero-amount entries such as card checks, or when amount is None."
        )
    )
    amount: Optional[Money] = Field(
        description=(
            "Parsed primary amount, unsigned. None if the activity has no amount or "
            "Wise's text is not a plain amount; see primary_amount_text."
        )
    )
    secondary: Optional[Money] = Field(
        description=(
            "Cross-currency TRANSFER: what left the balance incl. fee. "
            "BALANCE_DEPOSIT: gross before Wise's fee. Otherwise usually None. "
            "Also None if the text is not a plain amount; see secondary_amount_text."
        )
    )
    primary_amount_text: str
    secondary_amount_text: Optional[str]


class ActivityPage(ToolModel):
    profile_id: PositiveInt
    activities: list[Activity]
    next_cursor: Optional[str] = Field(description="Pass back as cursor for the next page.")


class Recipient(ToolModel):
    name: str
    currency: Currency
    type: str
    own_account: bool


class Transfer(ToolModel):
    id: PositiveInt
    status: str
    created: AwareDatetime
    reference: Optional[str]
    source_currency: Currency
    source_amount: NonNegativeAmount = Field(description="Amount converted, excluding fee.")
    target_currency: Currency
    target_amount: NonNegativeAmount
    rate: PositiveRate = Field(description="Wise's applied rate.")
    fee: Money = Field(description="In source currency.")
    fee_source: FeeSource = Field(
        description=(
            "How the fee was picked from the quote's payment options. "
            '"preferred_pay_in" is not certain to be how the transfer was funded: '
            "only trust the fee then if fee_verified is true."
        )
    )
    fee_verified: bool = Field(
        description="True if total_debited matched the expected_total_debited you passed."
    )
    total_debited: NonNegativeAmount = Field(description="source_amount + fee.")
    recipient: Optional[Recipient] = Field(
        description="None if Wise would not return the recipient; see recipient_error."
    )
    recipient_error: Optional[str]


# --------------------------------------------------------------------------
# Display-amount parsing for the activity feed
# --------------------------------------------------------------------------

_AMOUNT_RE = re.compile(r"^[+\-−]?\s*(\d[\d,]*(?:\.\d+)?)\s+([A-Z]{3})$")
_TAG_RE = re.compile(r"<[^>]+>")


def strip_tags(text: Optional[str]) -> str:
    return _TAG_RE.sub("", text or "").strip()


def parse_display_amount(text: Optional[str]) -> Optional[Money]:
    """Parse '1,005.80 USD' or '<positive>+ 500 EUR</positive>'.

    Returns None for anything that is not exactly one plain amount (no amount,
    'Free', a currency list like 'USD, SEK', an unknown number format). The
    caller keeps the raw text, so nothing is guessed and nothing is lost.
    """
    m = _AMOUNT_RE.match(strip_tags(text))
    if not m:
        return None
    num, cur = m.groups()
    return Money(value=Decimal(num.replace(",", "")), currency=cur)


def display_direction(
    text: Optional[str], amount: Optional[Money]
) -> Optional[Literal["in", "out"]]:
    """Wise wraps incoming money in <positive> and prefixes '+'."""
    if amount is None or amount.value == 0:
        return None
    if "<positive>" in (text or "") or strip_tags(text).startswith("+"):
        return "in"
    return "out"
