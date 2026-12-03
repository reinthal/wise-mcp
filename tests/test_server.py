import asyncio
import importlib.util
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

import models
import server
import wise_api

BUSINESS = 7
PERSONAL = 3
ACTIVITIES = f"/v1/profiles/{BUSINESS}/activities"
BALANCES = f"/v4/profiles/{BUSINESS}/balances"
QUOTE = f"/v3/profiles/{BUSINESS}/quotes/q-1"


@pytest.fixture
def wise(monkeypatch):
    routes: dict = {
        "/v2/profiles": [{"id": PERSONAL, "type": "PERSONAL"}, {"id": BUSINESS, "type": "BUSINESS"}]
    }
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = routes.get(request.url.path)
        if isinstance(body, Exception):
            raise body
        if body is None:
            return httpx.Response(404, text="not found")
        if isinstance(body, httpx.Response):
            return body
        return httpx.Response(200, text=body if isinstance(body, str) else json.dumps(body))

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        wise_api.httpx,
        "AsyncClient",
        lambda **options: real_client(transport=httpx.MockTransport(answer), **options),
    )
    monkeypatch.setattr(wise_api, "API_KEY", "test-key")
    monkeypatch.setattr(server, "PROFILE_ID", None)
    monkeypatch.setattr(server, "_profile_in_use", None)
    return SimpleNamespace(routes=routes, seen=seen)


def call(name: str, arguments: dict | None = None) -> dict:
    async def run():
        async with Client(server.mcp) as client:
            return (await client.call_tool(name, arguments or {})).structured_content

    return asyncio.run(run())


def failure(name: str, arguments: dict | None = None) -> str:
    with pytest.raises(ToolError) as raised:
        call(name, arguments)
    return str(raised.value)


def requested(wise, path: str) -> list[httpx.Request]:
    return [request for request in wise.seen if request.url.path == path]


# ------------------------------------------------------------------ transfers

TRANSFER = (
    '{"id": 5, "status": "outgoing_payment_sent", "created": "2026-12-02 10:00:00",'
    ' "business": 7, "reference": "", "details": {"reference": "Invoice 42"},'
    ' "sourceCurrency": "USD", "sourceValue": 1001.79,'
    ' "targetCurrency": "SEK", "targetValue": 10500.50, "rate": 10.4817,'
    ' "quoteUuid": "q-1", "targetAccount": 9}'
)
RECIPIENT = {"name": {"fullName": "Acme AB"}, "currency": "SEK", "type": "Iban", "ownedByCustomer": False}


def option(pay_in: str, fee: str, source_amount: str, target_amount: str, **overrides) -> str:
    fields = {
        "payIn": json.dumps(pay_in),
        "payOut": '"BANK_TRANSFER"',
        "disabled": "false",
        "sourceCurrency": '"USD"',
        "targetCurrency": '"SEK"',
        "sourceAmount": source_amount,
        "targetAmount": target_amount,
        "fee": f'{{"transferwise": {fee}, "payIn": 0, "discount": 0, "total": {fee}}}',
    } | overrides
    return "{" + ", ".join(f'"{name}": {value}' for name, value in fields.items()) + "}"


def quote(*options: str) -> str:
    return (
        '{"sourceCurrency": "USD", "targetCurrency": "SEK", "payOut": "BANK_TRANSFER",'
        ' "preferredPayIn": "BALANCE", "paymentOptions": [' + ", ".join(options) + "]}"
    )


FIXED_TARGET_QUOTE = quote(
    option("BALANCE", "4.01", "1005.80", "10500.50"),
    option("BANK_TRANSFER", "9.55", "1011.34", "10500.50"),
    option("CARD", "73.93", "1075.72", "10500.50"),
)
FIXED_SOURCE_QUOTE = quote(
    option("BALANCE", "4.01", "1005.80", "10500.50"),
    option("RECEIVE_SWIFT", "4.01", "1005.80", "10500.50"),
    option("BANK_TRANSFER", "9.55", "1005.80", "10442.43"),
    option("CARD", "73.93", "1005.80", "9767.51"),
)


def transfer_routes(wise, quote_body: str = FIXED_SOURCE_QUOTE, transfer: str = TRANSFER) -> None:
    wise.routes["/v1/transfers/5"] = transfer
    wise.routes[QUOTE] = quote_body
    wise.routes["/v2/accounts/9"] = RECIPIENT


def test_transfer_is_broken_down_when_only_one_quoted_fee_adds_up(wise):
    transfer_routes(wise)
    assert call("get_transfer", {"transfer_id": 5}) == {
        "id": 5,
        "status": "outgoing_payment_sent",
        "created": "2026-12-02T10:00:00Z",
        "reference": "Invoice 42",
        "source_amount": {"value": "1001.79", "currency": "USD"},
        "target_amount": {"value": "10500.50", "currency": "SEK"},
        "rate": "10.4817",
        "fee": {"value": "4.01", "currency": "USD"},
        "total_paid": {"value": "1005.80", "currency": "USD"},
        "recipient": {"name": "Acme AB", "currency": "SEK", "type": "Iban", "own_account": False},
        "recipient_error": None,
    }


def test_transfer_with_several_possible_fees_asks_for_total_paid(wise):
    transfer_routes(wise, FIXED_TARGET_QUOTE)
    message = failure("get_transfer", {"transfer_id": 5})
    assert message == (
        "Transfer 5 (outgoing_payment_sent) sent 1001.79 USD before fees, but Wise quoted 3 "
        "different fees for it, one per way of paying, and does not record which applied. "
        "Call again with total_paid: the USD amount, fee included, shown on the transfer's "
        "activity (its secondary_amount when it has one). It should be one of: 1005.80, "
        "1011.34, 1075.72."
    )


@pytest.mark.parametrize("total_paid", ["1005.80", "1005.8", "1005.8000", 1005.8])
def test_total_paid_singles_out_the_fee(wise, total_paid):
    transfer_routes(wise, FIXED_TARGET_QUOTE)
    transfer = call("get_transfer", {"transfer_id": 5, "total_paid": total_paid})
    assert transfer["fee"] == {"value": "4.01", "currency": "USD"}
    assert transfer["total_paid"] == {"value": "1005.80", "currency": "USD"}


def test_total_paid_selects_the_fee_wise_did_not_prefer(wise):
    transfer_routes(wise, FIXED_TARGET_QUOTE)
    transfer = call("get_transfer", {"transfer_id": 5, "total_paid": "1011.34"})
    assert transfer["fee"]["value"] == "9.55"


@pytest.mark.parametrize("quote_body", [FIXED_TARGET_QUOTE, FIXED_SOURCE_QUOTE])
def test_total_paid_that_does_not_add_up_is_refused(wise, quote_body):
    transfer_routes(wise, quote_body)
    message = failure("get_transfer", {"transfer_id": 5, "total_paid": "1001.79"})
    assert "total_paid=1001.79 does not fit" in message
    assert "1005.80" in message
    assert "do not estimate the fee" in message


def test_transfer_whose_amounts_no_quoted_fee_explains_is_refused(wise):
    unfunded = TRANSFER.replace('"sourceValue": 1001.79', '"sourceValue": 0').replace(
        "outgoing_payment_sent", "incoming_payment_waiting"
    )
    transfer_routes(wise, FIXED_TARGET_QUOTE, unfunded)
    message = failure("get_transfer", {"transfer_id": 5, "total_paid": "1005.80"})
    assert message.startswith("Transfer 5 (incoming_payment_waiting) sent 0 USD before fees")
    assert "none of the fees Wise quoted for it adds up to its amounts" in message


def test_quote_in_other_currencies_explains_nothing(wise):
    transfer_routes(wise, FIXED_SOURCE_QUOTE.replace('"targetCurrency": "SEK"', '"targetCurrency": "EUR"'))
    assert "none of the fees Wise quoted" in failure("get_transfer", {"transfer_id": 5})


def test_transfer_amounts_keep_the_digits_wise_sent(wise):
    transfer_routes(wise)
    transfer = call("get_transfer", {"transfer_id": 5})
    assert transfer["target_amount"]["value"] == "10500.50"


def test_numbers_in_scientific_notation_come_out_in_plain_digits(wise):
    transfer_routes(wise, transfer=TRANSFER.replace('"rate": 10.4817', '"rate": 1.05E-7'))
    assert call("get_transfer", {"transfer_id": 5})["rate"] == "0.000000105"


def test_transfer_sent_by_another_profile_of_the_user_is_refused(wise):
    transfer_routes(wise, transfer=TRANSFER.replace('"business": 7', '"business": null'))
    message = failure("get_transfer", {"transfer_id": 5})
    assert "sent by another profile of the same Wise user" in message
    assert "Book it from the amount on its activity" in message
    assert requested(wise, QUOTE) == []


def test_personal_profile_reads_the_transfers_it_sent(wise, monkeypatch):
    monkeypatch.setattr(server, "PROFILE_ID", str(PERSONAL))
    transfer_routes(wise, transfer=TRANSFER.replace('"business": 7', '"business": null'))
    wise.routes[f"/v3/profiles/{PERSONAL}/quotes/q-1"] = FIXED_SOURCE_QUOTE
    assert call("get_transfer", {"transfer_id": 5})["fee"]["value"] == "4.01"


def test_incoming_transfer_from_another_customer_is_explained(wise):
    wise.routes["/v1/transfers/5"] = httpx.Response(
        403, text='{"errors":[{"message":"You do not have permission to access this transfer"}]}'
    )
    message = failure("get_transfer", {"transfer_id": 5})
    assert message.startswith("Wise answered HTTP 403 when asked for transfer 5.")
    assert "incoming payment whose breakdown only its sender can see" in message
    assert "You do not have permission to access this transfer" in message


def test_unknown_transfer_id_is_explained(wise):
    wise.routes["/v1/transfers/5"] = httpx.Response(404, text="transfer.not.found")
    message = failure("get_transfer", {"transfer_id": 5})
    assert "No transfer with that id belongs to this Wise user" in message
    assert "resource_type is TRANSFER" in message


def test_strong_authentication_is_not_mistaken_for_an_incoming_payment(wise):
    wise.routes["/v1/transfers/5"] = httpx.Response(403, headers={"x-2fa-approval-result": "REJECTED"})
    message = failure("get_transfer", {"transfer_id": 5})
    assert "strong customer authentication" in message
    assert "incoming payment" not in message
    assert message.endswith("Wise said: nothing more")


def test_wise_outage_is_not_mistaken_for_an_incoming_payment(wise):
    wise.routes["/v1/transfers/5"] = httpx.Response(500, text="upstream said 403 somewhere")
    message = failure("get_transfer", {"transfer_id": 5})
    assert "Wise failed on its side. Retry later." in message
    assert "incoming payment" not in message


def test_missing_quote_is_named(wise):
    transfer_routes(wise)
    wise.routes[QUOTE] = httpx.Response(404, text="error.quote.not.found")
    message = failure("get_transfer", {"transfer_id": 5})
    assert message.startswith("Wise answered HTTP 404 when asked for the quote behind transfer 5.")


def test_transfer_without_a_quote_id_names_the_missing_field(wise):
    transfer_routes(wise, transfer=TRANSFER.replace('"quoteUuid": "q-1",', ""))
    message = failure("get_transfer", {"transfer_id": 5})
    assert "Wise's answer for transfer 5 is not shaped the way this server relies on" in message
    assert "quoteUuid: Field required" in message
    assert "errors.pydantic.dev" not in message


def test_unreadable_recipient_does_not_hide_the_amounts(wise):
    transfer_routes(wise)
    wise.routes["/v2/accounts/9"] = httpx.Response(403, text="Unauthorized")
    transfer = call("get_transfer", {"transfer_id": 5})
    assert transfer["recipient"] is None
    assert transfer["recipient_error"].startswith(
        "Wise answered HTTP 403 when asked for the recipient of transfer 5."
    )
    assert transfer["total_paid"]["value"] == "1005.80"


def test_malformed_recipient_does_not_hide_the_amounts(wise):
    transfer_routes(wise)
    wise.routes["/v2/accounts/9"] = {"name": {}, "currency": "SEK", "type": "Iban"}
    transfer = call("get_transfer", {"transfer_id": 5})
    assert transfer["recipient"] is None
    assert "name.fullName: Field required" in transfer["recipient_error"]
    assert transfer["fee"]["value"] == "4.01"


def test_transfer_without_recipient_account(wise):
    transfer_routes(wise, transfer=TRANSFER.replace('"targetAccount": 9', '"targetAccount": null'))
    transfer = call("get_transfer", {"transfer_id": 5})
    assert transfer["recipient"] is None
    assert transfer["recipient_error"] == "Wise lists no recipient account for this transfer."


def test_empty_reference_is_null(wise):
    transfer_routes(wise, transfer=TRANSFER.replace('"Invoice 42"', '""'))
    assert call("get_transfer", {"transfer_id": 5})["reference"] is None


# ----------------------------------------------------------------- activities


def activity(number: int, **overrides) -> dict:
    return {
        "id": f"act-{number}",
        "type": "TRANSFER",
        "resource": {"type": "TRANSFER", "id": str(number)},
        "title": "<strong>Acme AB</strong>",
        "description": "",
        "primaryAmount": "100 USD",
        "secondaryAmount": "",
        "status": "COMPLETED",
        "createdOn": "2026-11-15T10:00:00.000Z",
        "updatedOn": "2026-11-15T10:00:05.000Z",
    } | overrides


def feed(wise, *activities: dict, cursor: str | None = None) -> None:
    wise.routes[ACTIVITIES] = {"cursor": cursor, "activities": list(activities)}


def test_activity_is_reported_in_full(wise):
    feed(wise, activity(1, primaryAmount="10,500.50 SEK", secondaryAmount="1,005.80 USD"))
    assert call("list_activities") == {
        "activities": [
            {
                "id": "act-1",
                "type": "TRANSFER",
                "status": "COMPLETED",
                "title": "Acme AB",
                "description": "",
                "created": "2026-11-15T10:00:00Z",
                "updated": "2026-11-15T10:00:05Z",
                "resource_type": "TRANSFER",
                "resource_id": "1",
                "amount_text": "10,500.50 SEK",
                "secondary_amount_text": "1,005.80 USD",
                "amount": {"value": "10500.50", "currency": "SEK"},
                "secondary_amount": {"value": "1005.80", "currency": "USD"},
                "direction": "out",
            }
        ],
        "next_cursor": None,
    }


def test_incoming_amount_is_marked_in(wise):
    feed(wise, activity(1, type="BALANCE_DEPOSIT", primaryAmount="<positive>+ 500 EUR</positive>"))
    (entry,) = call("list_activities")["activities"]
    assert entry["amount"] == {"value": "500", "currency": "EUR"}
    assert entry["amount_text"] == "+ 500 EUR"
    assert entry["direction"] == "in"


@pytest.mark.parametrize(
    "displayed",
    [
        "", None, "Free", "12,50 USD", "1 005,80 USD", "1\N{NO-BREAK SPACE}005,80 USD",
        "1.005,80 USD", "100 USDC", "USD, SEK", "- 100 USD",
    ],
)
def test_amount_that_is_not_read_with_certainty_is_null_and_kept_as_text(wise, displayed):
    feed(wise, activity(1), activity(2, type="CARD_ORDER", primaryAmount=displayed))
    usual, unusual = call("list_activities")["activities"]
    assert usual["amount"] == {"value": "100", "currency": "USD"}
    assert unusual["amount"] is None
    assert unusual["direction"] is None
    assert unusual["amount_text"] == displayed


def test_activity_without_amount_fields(wise):
    bare = activity(1)
    del bare["primaryAmount"], bare["secondaryAmount"], bare["description"], bare["updatedOn"]
    feed(wise, bare)
    (entry,) = call("list_activities")["activities"]
    assert (entry["amount"], entry["amount_text"], entry["secondary_amount"]) == (None, None, None)
    assert (entry["description"], entry["updated"]) == (None, None)


def test_secondary_line_that_is_not_an_amount_is_kept_as_text(wise):
    feed(wise, activity(1, secondaryAmount="USD, SEK"))
    (entry,) = call("list_activities")["activities"]
    assert entry["secondary_amount"] is None
    assert entry["secondary_amount_text"] == "USD, SEK"


def test_markup_is_removed_but_other_angle_brackets_stay(wise):
    feed(
        wise,
        activity(
            1,
            status="CANCELLED",
            title="<strong>A < B > C</strong>",
            description="<negative>Refused</negative>",
            primaryAmount="<strikethrough>100 USD</strikethrough>",
        ),
    )
    (entry,) = call("list_activities")["activities"]
    assert entry["title"] == "A < B > C"
    assert entry["description"] == "Refused"
    assert entry["amount"]["value"] == "100"
    assert entry["status"] == "CANCELLED"


def test_activity_missing_what_the_server_relies_on_names_the_field(wise):
    broken = activity(1)
    del broken["createdOn"]
    feed(wise, activity(0), broken)
    message = failure("list_activities")
    assert "Wise's answer for the activity feed is not shaped" in message
    assert "activities.1.createdOn: Field required" in message


def test_period_is_applied_exactly_whatever_wise_returns(wise):
    feed(
        wise,
        activity(1, createdOn="2026-12-01T00:00:00.000Z"),
        activity(2, createdOn="2026-11-30T23:59:59.999Z"),
        activity(3, createdOn="2026-11-01T00:00:00.000Z"),
        activity(4, createdOn="2026-10-31T23:59:59.999Z"),
    )
    page = call("list_activities", {"since": "2026-11-01", "until": "2026-11-30"})
    assert [entry["id"] for entry in page["activities"]] == ["act-2", "act-3"]


def test_wise_is_asked_for_a_wider_period_than_requested(wise):
    feed(wise)
    call("list_activities", {"since": "2026-11-01", "until": "2026-11-30", "limit": 50})
    assert dict(wise.seen[-1].url.params) == {
        "since": "2026-10-31T00:00:00.000Z",
        "until": "2026-12-01T23:59:59.999Z",
        "size": "50",
    }


def test_times_with_an_offset_are_converted_to_utc(wise):
    feed(
        wise,
        activity(1, createdOn="2026-10-31T23:30:00.000Z"),
        activity(2, createdOn="2026-10-31T22:30:00.000Z"),
    )
    page = call("list_activities", {"since": "2026-11-01T00:00:00+01:00"})
    assert [entry["id"] for entry in page["activities"]] == ["act-1"]
    assert wise.seen[-1].url.params["since"] == "2026-10-30T23:00:00.000Z"


def test_time_without_offset_is_utc(wise):
    feed(wise)
    call("list_activities", {"until": "2026-11-30T12:00"})
    assert wise.seen[-1].url.params["until"] == "2026-12-01T12:00:00.000Z"


@pytest.mark.parametrize(
    ("arguments", "sent"),
    [
        ({"since": "0001-01-01"}, {"since": "1970-01-01T00:00:00.000Z"}),
        ({"since": "1970-01-01"}, {"since": "1970-01-01T00:00:00.000Z"}),
        ({"until": "9999-12-31"}, {"until": "9999-12-31T23:59:59.999Z"}),
    ],
)
def test_extreme_periods_stay_within_what_wise_accepts(wise, arguments, sent):
    feed(wise, activity(1))
    assert len(call("list_activities", arguments)["activities"]) == 1
    assert dict(wise.seen[-1].url.params) == sent | {"size": "100"}


def test_cursor_and_status_are_passed_on(wise):
    feed(wise, activity(1), cursor="next-1")
    page = call("list_activities", {"status": "CANCELLED", "cursor": "abc"})
    assert page["next_cursor"] == "next-1"
    assert dict(wise.seen[-1].url.params) == {"status": "CANCELLED", "size": "100", "nextCursor": "abc"}


def test_page_emptied_by_the_period_still_leads_to_the_next_page(wise):
    feed(wise, activity(1, createdOn="2026-12-01T08:00:00.000Z"), cursor="next-1")
    page = call("list_activities", {"until": "2026-11-30"})
    assert page == {"activities": [], "next_cursor": "next-1"}


@pytest.mark.parametrize("argument", ["since", "until"])
@pytest.mark.parametrize("text", ["last tuesday", "2026-13-45", "01/11/2026", "1782485581"])
def test_unreadable_period_is_explained_without_calling_wise(wise, argument, text):
    message = failure("list_activities", {argument: text})
    assert message == (
        f'{argument}="{text}" is neither a date like 2026-11-01 nor an ISO 8601 time like '
        "2026-11-01T14:30:00+01:00."
    )
    assert wise.seen == []


@pytest.mark.parametrize("arguments", [{"status": "PENDING"}, {"limit": 0}, {"limit": 101}])
def test_arguments_wise_would_reject_without_explanation_are_caught_first(wise, arguments):
    failure("list_activities", arguments)
    assert wise.seen == []


def test_rejected_cursor_is_explained(wise):
    wise.routes[ACTIVITIES] = httpx.Response(
        400, text='{"code":"INVALID_CURSOR","message":"There was an error while search for the next page"}'
    )
    message = failure("list_activities", {"cursor": "stale"})
    assert "A cursor must be the next_cursor of the previous page" in message
    assert "INVALID_CURSOR" in message


# ------------------------------------------------------------------- balances

BALANCE = (
    '{"id": 1, "currency": "USD", "type": "STANDARD", "name": null,'
    ' "amount": {"value": 2500.10, "currency": "USD"},'
    ' "reservedAmount": {"value": 0, "currency": "USD"},'
    ' "cashAmount": {"value": 2500.10, "currency": "USD"},'
    ' "totalWorth": {"value": 2500.10, "currency": "USD"}}'
)


def test_balances(wise):
    wise.routes[BALANCES] = f"[{BALANCE}]"
    assert call("get_balances") == {
        "balances": [
            {
                "id": 1,
                "currency": "USD",
                "type": "STANDARD",
                "name": None,
                "available": {"value": "2500.10", "currency": "USD"},
                "reserved": {"value": "0", "currency": "USD"},
                "total": {"value": "2500.10", "currency": "USD"},
            }
        ]
    }
    assert dict(wise.seen[-1].url.params) == {"types": "STANDARD,SAVINGS"}


def test_balance_without_an_amount_names_the_field(wise):
    wise.routes[BALANCES] = "[" + BALANCE.replace('{"value": 0, "currency": "USD"}', "null") + "]"
    assert "0.reservedAmount: Input should be a valid dictionary" in failure("get_balances")


def test_answer_of_the_wrong_kind_is_explained(wise):
    wise.routes[BALANCES] = {"error": "unexpected"}
    assert "the answer: Input should be a valid list" in failure("get_balances")


def test_many_problems_are_summarised(wise):
    wise.routes[BALANCES] = [{} for _ in range(3)]
    message = failure("get_balances")
    assert "0.id: Field required" in message
    assert message.count("Field required") == 5
    assert "and 13 more" in message


# ------------------------------------------------------------------- profiles


def test_the_only_business_profile_is_used_and_looked_up_once(wise):
    wise.routes[BALANCES] = "[]"
    call("get_balances")
    call("get_balances")
    assert len(requested(wise, "/v2/profiles")) == 1
    assert len(requested(wise, BALANCES)) == 2


def test_configured_profile_is_used(wise, monkeypatch):
    monkeypatch.setattr(server, "PROFILE_ID", str(PERSONAL))
    wise.routes[f"/v4/profiles/{PERSONAL}/balances"] = "[]"
    assert call("get_balances") == {"balances": []}


def test_configured_profile_the_token_cannot_see_is_explained(wise, monkeypatch):
    monkeypatch.setattr(server, "PROFILE_ID", "999")
    assert failure("get_balances") == (
        "This server cannot tell which Wise profile to read: WISE_PROFILE_ID=999 is not one "
        "of the profiles its API token can see. Profiles it can see: 3 (PERSONAL), "
        "7 (BUSINESS). Retrying will not help; tell the user."
    )


@pytest.mark.parametrize(
    ("profiles", "count"),
    [
        ([{"id": 3, "type": "PERSONAL"}], 0),
        ([{"id": 7, "type": "BUSINESS"}, {"id": 8, "type": "BUSINESS"}], 2),
    ],
)
def test_no_single_business_profile_is_explained_instead_of_guessed(wise, profiles, count):
    wise.routes["/v2/profiles"] = profiles
    message = failure("get_balances")
    assert f"its API token can see {count} business profiles and WISE_PROFILE_ID does not say" in message
    assert requested(wise, BALANCES) == []


# ---------------------------------------------------------------------- rates

RATE = {"rate": 10.4567, "source": "USD", "target": "SEK", "time": "2025-06-26T11:59:01+0000"}
RATE_ARGUMENTS = {"datetime": "2025-06-26", "from_currency": "usd", "to_currency": "sek"}


def test_rate_stays_a_json_number(wise):
    wise.routes["/v1/rates"] = [RATE]
    rate = call("get_exchangerate", RATE_ARGUMENTS)
    assert rate == {"rate": 10.4567, "source": "USD", "target": "SEK", "time": "2025-06-26T11:59:01Z"}
    assert isinstance(rate["rate"], float)
    assert dict(wise.seen[-1].url.params) == {
        "source": "USD",
        "target": "SEK",
        "time": "2025-06-26T12:00:00+0000",
    }
    assert requested(wise, "/v2/profiles") == []


@pytest.mark.parametrize(
    ("given", "sent"),
    [
        ("2025-06-26T14:53:01", "2025-06-26T14:53:01+0000"),
        ("2025-06-26T14:53:01Z", "2025-06-26T14:53:01+0000"),
        ("2025-06-26T16:53:01+02:00", "2025-06-26T14:53:01+0000"),
        ("2025-06-26 14:53", "2025-06-26T14:53:00+0000"),
        (1750949581, "2025-06-26T14:53:01+0000"),
        (1750949581.9, "2025-06-26T14:53:01+0000"),
    ],
)
def test_rate_moment_is_sent_to_wise_in_utc(wise, given, sent):
    wise.routes["/v1/rates"] = [RATE]
    call("get_exchangerate", RATE_ARGUMENTS | {"datetime": given})
    assert wise.seen[-1].url.params["time"] == sent


@pytest.mark.parametrize("future", ["2999-01-01", "2999-01-01T00:00:00Z", 32472144000])
def test_future_rate_is_refused_because_wise_would_answer_with_the_current_one(wise, future):
    wise.routes["/v1/rates"] = [RATE]
    message = failure("get_exchangerate", RATE_ARGUMENTS | {"datetime": future})
    assert "which has not happened yet" in message
    assert "Wise would answer with the current rate instead" in message
    assert wise.seen == []


def test_refused_future_moment_is_shown_in_utc(wise):
    message = failure("get_exchangerate", RATE_ARGUMENTS | {"datetime": "2999-01-01T00:30:00+02:00"})
    assert message.startswith("datetime='2999-01-01T00:30:00+02:00' is 2998-12-31 22:30 UTC, which")


@pytest.mark.parametrize("unreadable", ["garbage", "26/06/2025", "2025-6-26", "", "1750949581"])
def test_unreadable_rate_moment_is_explained_without_calling_wise(wise, unreadable):
    message = failure("get_exchangerate", RATE_ARGUMENTS | {"datetime": unreadable})
    assert message.startswith(f'datetime="{unreadable}" is neither a date like 2026-11-01')
    assert wise.seen == []


def test_unix_time_in_milliseconds_is_explained(wise):
    message = failure("get_exchangerate", RATE_ARGUMENTS | {"datetime": 1750949581000})
    assert message == "datetime=1750949581000 is not a Unix time in seconds."


def test_currency_that_is_not_a_code_is_rejected_before_calling_wise(wise):
    failure("get_exchangerate", RATE_ARGUMENTS | {"from_currency": "US Dollar"})
    assert wise.seen == []


def test_unknown_currency_is_explained(wise):
    wise.routes["/v1/rates"] = httpx.Response(400, text='{"message":"Invalid parameters"}')
    message = failure("get_exchangerate", RATE_ARGUMENTS | {"from_currency": "XXX"})
    assert message == (
        "Wise answered HTTP 400 when asked for the XXX/SEK rate at 2025-06-26T12:00:00+0000. "
        "Wise does not price XXX/SEK; check both currency codes. "
        'Wise said: {"message":"Invalid parameters"}'
    )


def test_moment_before_wise_rate_history_is_explained(wise):
    wise.routes["/v1/rates"] = httpx.Response(404, text='{"message":"Rate(s) not found"}')
    message = failure("get_exchangerate", RATE_ARGUMENTS | {"datetime": "2012-01-01"})
    assert "most likely because it lies before the start of Wise's rate history" in message


def test_rate_for_another_pair_is_refused(wise):
    wise.routes["/v1/rates"] = [RATE | {"target": "EUR"}]
    message = failure("get_exchangerate", RATE_ARGUMENTS)
    assert "Wise was asked for USD/SEK but answered with USD/EUR" in message


@pytest.mark.parametrize("rate", [0, None, -1, "NaN"])
def test_rate_that_cannot_be_a_rate_is_refused(wise, rate):
    wise.routes["/v1/rates"] = [RATE | {"rate": rate}]
    assert "0.rate: " in failure("get_exchangerate", RATE_ARGUMENTS)


@pytest.mark.parametrize("rates", [[], [RATE, RATE]])
def test_anything_but_exactly_one_rate_is_refused(wise, rates):
    wise.routes["/v1/rates"] = rates
    assert "the answer: List should have at" in failure("get_exchangerate", RATE_ARGUMENTS)


# ------------------------------------------------------------ talking to wise


def test_rejected_api_token_is_explained(wise):
    wise.routes["/v1/rates"] = httpx.Response(401, text='{"error":"invalid_token"}')
    message = failure("get_exchangerate", RATE_ARGUMENTS)
    assert "Wise rejected this server's API token (WISE_API_KEY)" in message
    assert "Retrying will not help; tell the user." in message
    assert "invalid_token" in message


def test_missing_api_token_is_explained_without_calling_wise(wise, monkeypatch):
    monkeypatch.setattr(wise_api, "API_KEY", None)
    message = failure("get_exchangerate", RATE_ARGUMENTS)
    assert message.startswith("This server has no Wise API token (WISE_API_KEY is not set)")
    assert wise.seen == []


def test_rate_limit_is_explained(wise):
    wise.routes["/v1/rates"] = httpx.Response(429, text="slow down")
    assert "Wise is rate limiting this server. Wait a minute, then retry." in failure(
        "get_exchangerate", RATE_ARGUMENTS
    )


@pytest.mark.parametrize("error", [httpx.ReadTimeout(""), httpx.ConnectError("Name or service not known")])
def test_unreachable_wise_is_explained(wise, error):
    wise.routes["/v1/rates"] = error
    message = failure("get_exchangerate", RATE_ARGUMENTS)
    assert message.startswith("Could not reach Wise to fetch the USD/SEK rate at")
    assert type(error).__name__ in message
    assert message.endswith("Nothing was returned; retry in a moment.")


@pytest.mark.parametrize("body", ["<html>maintenance</html>", ""])
def test_answer_that_is_not_json_is_explained(wise, body):
    wise.routes["/v1/rates"] = httpx.Response(200, text=body)
    assert "with something that is not JSON" in failure("get_exchangerate", RATE_ARGUMENTS)


def test_wise_is_asked_in_english_with_the_api_token(wise):
    wise.routes["/v1/rates"] = [RATE]
    call("get_exchangerate", RATE_ARGUMENTS)
    assert wise.seen[-1].headers["authorization"] == "Bearer test-key"
    assert wise.seen[-1].headers["accept-language"] == "en"


# ---------------------------------------------------------- what clients see


def tools() -> dict:
    async def run():
        async with Client(server.mcp) as client:
            return {tool.name: tool for tool in await client.list_tools()}, client.initialize_result

    return asyncio.run(run())


def test_every_tool_is_declared_read_only():
    listed, _ = tools()
    assert set(listed) == {"get_exchangerate", "get_balances", "list_activities", "get_transfer"}
    assert all(tool.annotations.readOnlyHint for tool in listed.values())


def test_schemas_show_the_names_tools_return_and_the_values_they_accept():
    listed, session = tools()
    entry = listed["list_activities"].outputSchema["properties"]["activities"]["items"]["properties"]
    assert {"created", "resource_id", "amount", "secondary_amount", "direction"} <= set(entry)
    assert not {"createdOn", "primaryAmount", "resource"} & set(entry)
    assert {"available", "reserved", "total"} <= set(
        listed["get_balances"].outputSchema["properties"]["balances"]["items"]["properties"]
    )
    status = listed["list_activities"].inputSchema["properties"]["status"]
    assert status["anyOf"][0]["enum"] == list(models.ActivityStatus.__args__)
    assert "Never replace a failed lookup with an estimate" in session.instructions


# ----------------------------------------------------------------------- auth


def load_server_with_env(monkeypatch, name: str, **env):
    for key in ("MCP_AUTH_TOKEN", "MCP_ALLOW_UNAUTHENTICATED"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location(name, Path(server.__file__))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def test_http_requires_the_bearer_token_when_one_is_configured(monkeypatch):
    secured = load_server_with_env(monkeypatch, "server_secured", MCP_AUTH_TOKEN="s3cret")
    with TestClient(secured.mcp.http_app()) as http:
        assert http.post("/mcp", json=INITIALIZE, headers=MCP_HEADERS).status_code == 401
        wrong = MCP_HEADERS | {"Authorization": "Bearer nope"}
        assert http.post("/mcp", json=INITIALIZE, headers=wrong).status_code == 401
        right = MCP_HEADERS | {"Authorization": "Bearer s3cret"}
        assert http.post("/mcp", json=INITIALIZE, headers=right).status_code == 200


def test_http_is_open_without_a_token(monkeypatch):
    unsecured = load_server_with_env(monkeypatch, "server_open")
    assert unsecured.mcp.auth is None
    with TestClient(unsecured.mcp.http_app()) as http:
        assert http.post("/mcp", json=INITIALIZE, headers=MCP_HEADERS).status_code == 200


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "::", "wise.example.com", ""])
def test_refuses_to_listen_publicly_without_authentication(monkeypatch, host):
    unsecured = load_server_with_env(monkeypatch, "server_open")
    with pytest.raises(SystemExit, match="without authentication"):
        unsecured._refuse_to_expose_account_data(host)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_listens_on_loopback_without_authentication(monkeypatch, host):
    load_server_with_env(monkeypatch, "server_open")._refuse_to_expose_account_data(host)


def test_listens_publicly_with_a_token(monkeypatch):
    secured = load_server_with_env(monkeypatch, "server_secured", MCP_AUTH_TOKEN="s3cret")
    secured._refuse_to_expose_account_data("0.0.0.0")


def test_listens_publicly_when_told_a_gateway_handles_authentication(monkeypatch):
    behind_gateway = load_server_with_env(monkeypatch, "server_open", MCP_ALLOW_UNAUTHENTICATED="1")
    behind_gateway._refuse_to_expose_account_data("0.0.0.0")


def test_main_refuses_before_starting_the_server(monkeypatch):
    unsecured = load_server_with_env(monkeypatch, "server_open")
    monkeypatch.delenv("MCP_TRANSPORT", raising=False)
    monkeypatch.delenv("MCP_HOST", raising=False)
    monkeypatch.setattr(unsecured.mcp, "run", lambda **options: pytest.fail("server started"))
    with pytest.raises(SystemExit, match="Refusing to serve Wise account data on 0.0.0.0"):
        unsecured.main()


# ------------------------------------------------------------ displayed money


@pytest.mark.parametrize(
    ("text", "value", "currency"),
    [
        ("1,005.80 USD", "1005.80", "USD"),
        ("1,234,567.89 SEK", "1234567.89", "SEK"),
        ("1005.80 USD", "1005.80", "USD"),
        ("150 JPY", "150", "JPY"),
        ("+ 500 EUR", "500", "EUR"),
        ("+500 EUR", "500", "EUR"),
        ("0 USD", "0", "USD"),
    ],
)
def test_displayed_money_is_read(text, value, currency):
    assert models.displayed_money(text) == models.Money(value=Decimal(value), currency=currency)


@pytest.mark.parametrize(
    "text",
    [
        None, "", "Free", "USD", "100", "100 usd", "1.2.3 USD", "USD 100",
        "12,50 USD", "1,00 USD", "1,0000 USD", "- 5 USD", "5  USD",
    ],
)
def test_displayed_money_that_could_be_misread_is_not_read(text):
    assert models.displayed_money(text) is None
