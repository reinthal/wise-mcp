import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    AliasPath,
    AwareDatetime,
    BaseModel,
    Field,
    PlainSerializer,
    computed_field,
)


def _in_plain_digits(number: Decimal) -> str:
    return format(number, "f")


def _naive_means_utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def without_tags(text: str) -> str:
    return re.sub(r"</?[a-z]+>", "", text).strip()


Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
Amount = Annotated[
    Decimal, Field(allow_inf_nan=False), PlainSerializer(_in_plain_digits, return_type=str)
]
UtcDatetime = Annotated[datetime, AfterValidator(_naive_means_utc)]
PlainText = Annotated[str, AfterValidator(without_tags)]
ActivityStatus = Literal["REQUIRES_ATTENTION", "IN_PROGRESS", "UPCOMING", "COMPLETED", "CANCELLED"]


class Money(BaseModel):
    value: Amount
    currency: Currency


DISPLAYED_AMOUNT = re.compile(
    r"(\+\s?)?(?P<number>(\d{1,3}(,\d{3})+|\d+)(\.\d+)?)\s(?P<currency>[A-Z]{3})"
)


def displayed_money(text: str | None) -> Money | None:
    shown = DISPLAYED_AMOUNT.fullmatch(text or "")
    return shown and Money(
        value=Decimal(shown["number"].replace(",", "")), currency=shown["currency"]
    )


class ExchangeRate(BaseModel):
    rate: float = Field(gt=0, allow_inf_nan=False, description="Mid-market: 1 source = rate target.")
    source: Currency
    target: Currency
    time: AwareDatetime = Field(description="The moment Wise priced.")


class Balance(BaseModel):
    id: int
    currency: Currency
    type: str = Field(description="STANDARD or SAVINGS.")
    name: str | None = Field(None, description="Set on savings balances.")
    available: Money = Field(validation_alias="amount")
    reserved: Money = Field(validation_alias="reservedAmount")
    total: Money = Field(validation_alias="totalWorth", description="Total worth as Wise reports it.")


class Balances(BaseModel):
    balances: list[Balance]


class Activity(BaseModel):
    id: str
    type: str = Field(description="For example CARD_PAYMENT, TRANSFER, BALANCE_DEPOSIT, CARD_CHECK.")
    status: str = Field(
        description=(
            "COMPLETED, CANCELLED, IN_PROGRESS, UPCOMING or REQUIRES_ATTENTION. "
            "CANCELLED entries, such as card checks, did not go through."
        )
    )
    title: PlainText = Field(description="Counterparty or merchant.")
    description: PlainText | None = None
    created: AwareDatetime = Field(validation_alias="createdOn")
    updated: AwareDatetime | None = Field(None, validation_alias="updatedOn")
    resource_type: str = Field(validation_alias=AliasPath("resource", "type"))
    resource_id: str = Field(
        validation_alias=AliasPath("resource", "id"),
        description="The transfer_id for get_transfer when resource_type is TRANSFER.",
    )
    amount_text: PlainText | None = Field(
        None,
        validation_alias="primaryAmount",
        description='The amount exactly as Wise displays it, for example "+ 500 EUR".',
    )
    secondary_amount_text: PlainText | None = Field(
        None,
        validation_alias="secondaryAmount",
        description='Wise\'s second line, an amount or a note such as "USD, SEK".',
    )

    @computed_field(
        description=(
            "amount_text as a number, without sign. Null when Wise shows no amount or "
            "one this server does not read with certainty."
        )
    )
    @property
    def amount(self) -> Money | None:
        return displayed_money(self.amount_text)

    @computed_field(
        description=(
            "secondary_amount_text as a number, when it is one. On a transfer to another "
            "currency: what the transfer cost in the currency it was paid from, fee "
            "included. On a deposit: what was paid in before Wise's fee. On a card "
            "payment: the same payment expressed in another currency."
        )
    )
    @property
    def secondary_amount(self) -> Money | None:
        return displayed_money(self.secondary_amount_text)

    @computed_field(
        description=(
            '"in" when Wise shows the amount with a plus sign, otherwise "out". It '
            "describes how Wise displays the entry, not whether money moved: check "
            "status. Null when amount is null."
        )
    )
    @property
    def direction(self) -> Literal["in", "out"] | None:
        if self.amount is None:
            return None
        return "in" if self.amount_text.startswith("+") else "out"


class ActivityPage(BaseModel):
    activities: list[Activity]
    next_cursor: str | None = Field(
        None,
        validation_alias="cursor",
        description="Pass as cursor for the next page. Null on the last page.",
    )


class WiseProfile(BaseModel):
    id: int
    type: str


class WiseTransfer(BaseModel):
    id: int
    status: str
    created: UtcDatetime
    reference: str | None = Field(None, validation_alias=AliasPath("details", "reference"))
    business_profile: int | None = Field(None, validation_alias="business")
    source_currency: Currency = Field(validation_alias="sourceCurrency")
    source_value: Amount = Field(validation_alias="sourceValue")
    target_currency: Currency = Field(validation_alias="targetCurrency")
    target_value: Amount = Field(validation_alias="targetValue")
    rate: Amount = Field(gt=0)
    quote_uuid: str = Field(validation_alias="quoteUuid")
    target_account: int | None = Field(None, validation_alias="targetAccount")

    def sent_by(self, profile: WiseProfile) -> bool:
        return self.business_profile == (profile.id if profile.type == "BUSINESS" else None)

    def in_source_currency(self, value: Decimal) -> Money:
        return Money(value=value, currency=self.source_currency)


class WisePaymentOption(BaseModel):
    source_currency: Currency = Field(validation_alias="sourceCurrency")
    target_currency: Currency = Field(validation_alias="targetCurrency")
    source_amount: Amount = Field(validation_alias="sourceAmount")
    target_amount: Amount = Field(validation_alias="targetAmount")
    fee: Amount = Field(ge=0, validation_alias=AliasPath("fee", "total"))

    def adds_up_to(self, transfer: WiseTransfer) -> bool:
        return (
            self.source_currency == transfer.source_currency
            and self.target_currency == transfer.target_currency
            and self.source_amount - self.fee == transfer.source_value
            and self.target_amount == transfer.target_value
        )


class WiseQuote(BaseModel):
    payment_options: list[WisePaymentOption] = Field(validation_alias="paymentOptions")

    def fees_that_add_up_to(self, transfer: WiseTransfer) -> set[Decimal]:
        return {option.fee for option in self.payment_options if option.adds_up_to(transfer)}


class Recipient(BaseModel):
    name: str = Field(validation_alias=AliasPath("name", "fullName"))
    currency: Currency
    type: str
    own_account: bool = Field(
        validation_alias="ownedByCustomer",
        description="True when the recipient is the profile owner's own account or balance.",
    )


class Transfer(BaseModel):
    id: int
    status: str = Field(
        description=(
            "Wise's state of the transfer. outgoing_payment_sent means delivered; "
            "cancelled and funds_refunded mean the money did not stay sent."
        )
    )
    created: AwareDatetime
    reference: str | None
    source_amount: Money = Field(description="What was sent on to the recipient, before the fee.")
    target_amount: Money = Field(description="What the recipient received.")
    rate: Amount = Field(description="1 unit of the source currency in the target currency.")
    fee: Money
    total_paid: Money = Field(description="source_amount plus fee: what the transfer cost.")
    recipient: Recipient | None = Field(
        description="Null when Wise did not give the recipient; recipient_error says why."
    )
    recipient_error: str | None
