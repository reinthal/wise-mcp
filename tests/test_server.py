"""Tool behaviour against mocked Wise responses. Nothing here touches the network."""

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

PID = 7


@pytest.fixture
def wise(monkeypatch):
    """Route table for a fake Wise API: path -> JSON body, raw text, or httpx.Response."""
    routes: dict = {}
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = routes.get(request.url.path)
        if body is None:
            return httpx.Response(404, text="not found")
        if isinstance(body, httpx.Response):
            return body
        return httpx.Response(200, text=body if isinstance(body, str) else json.dumps(body))

    real_client = httpx.AsyncClient

    def fake_client(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(server.httpx, "AsyncClient", fake_client)
    monkeypatch.setattr(server, "WISE_API_KEY", "test-key")
    monkeypatch.setattr(server, "WISE_PROFILE_ID", str(PID))
    return SimpleNamespace(routes=routes, seen=seen)


def call(name: str, args: dict | None = None) -> dict:
    async def run():
        async with Client(server.mcp) as client:
            return (await client.call_tool(name, args or {})).structured_content

    return asyncio.run(run())


def activity(n: int, **overrides) -> dict:
    base = {
        "id": f"act-{n}",
        "type": "TRANSFER",
        "resource": {"type": "TRANSFER", "id": str(n)},
        "title": "<strong>Acme AB</strong>",
        "description": "",
        "primaryAmount": "100 USD",
        "secondaryAmount": "",
        "status": "COMPLETED",
        "createdOn": "2026-12-02T10:00:00.000Z",
    }
    return base | overrides


# The transfer the PR was checked against live: 1001.79 + 4.01 = 1005.80 USD.
TRANSFER_JSON = (
    '{"id": 5, "status": "outgoing_payment_sent", "created": "2026-12-02 10:00:00",'
    ' "reference": "", "sourceCurrency": "USD", "sourceValue": 1001.79,'
    ' "targetCurrency": "SEK", "targetValue": 10500.50, "rate": 10.4817,'
    ' "quoteUuid": "q-1", "targetAccount": 9}'
)
ACCOUNT = {"name": {"fullName": "Acme AB"}, "currency": "SEK", "type": "iban", "ownedByCustomer": False}


def quote(**overrides) -> dict:
    base = {
        "sourceCurrency": "USD",
        "targetCurrency": "SEK",
        "payOut": "BANK_TRANSFER",
        "payIn": "BALANCE",
        "paymentOptions": [
            {"payIn": "BALANCE", "payOut": "BANK_TRANSFER", "fee": {"total": 4.01}},
            {"payIn": "BANK_TRANSFER", "payOut": "BANK_TRANSFER", "fee": {"total": 9.55}},
            {"payIn": "CARD", "payOut": "BANK_TRANSFER", "fee": {"total": 73.93}},
        ],
    }
    return base | overrides


def transfer_routes(wise, **quote_overrides) -> None:
    wise.routes["/v1/transfers/5"] = TRANSFER_JSON
    wise.routes[f"/v3/profiles/{PID}/quotes/q-1"] = quote(**quote_overrides)
    wise.routes["/v2/accounts/9"] = ACCOUNT


# ---------------------------------------------------------------- get_transfer


def test_transfer_fee_from_actual_pay_in(wise):
    transfer_routes(wise)
    t = call("get_transfer", {"transfer_id": 5})
    assert t["fee"] == {"value": "4.01", "currency": "USD"}
    assert t["fee_source"] == "pay_in"
    assert t["fee_verified"] is False
    assert t["total_debited"] == "1005.80"
    assert t["recipient"]["name"] == "Acme AB"
    assert t["recipient_error"] is None
    assert t["created"] == "2026-12-02T10:00:00Z"


def test_transfer_amounts_keep_wises_digits(wise):
    """10500.50 must not become 10500.5 on the way through."""
    transfer_routes(wise)
    t = call("get_transfer", {"transfer_id": 5})
    assert t["target_amount"] == "10500.50"
    assert t["source_amount"] == "1001.79"


def test_transfer_fee_from_preferred_pay_in_is_flagged(wise):
    transfer_routes(wise, payIn=None, preferredPayIn="BANK_TRANSFER")
    t = call("get_transfer", {"transfer_id": 5})
    assert t["fee"]["value"] == "9.55"
    assert t["fee_source"] == "preferred_pay_in"
    assert t["fee_verified"] is False


def test_transfer_wrong_fee_is_caught_by_expected_total(wise):
    """Funded from balance (4.01) but the quote only records a BANK_TRANSFER preference."""
    transfer_routes(wise, payIn=None, preferredPayIn="BANK_TRANSFER")
    with pytest.raises(ToolError, match=r"1011\.34, not the expected 1005\.80"):
        call("get_transfer", {"transfer_id": 5, "expected_total_debited": "1005.80"})


@pytest.mark.parametrize("expected", ["1005.80", "1005.8", 1005.8])
def test_transfer_expected_total_match_verifies_fee(wise, expected):
    transfer_routes(wise)
    t = call("get_transfer", {"transfer_id": 5, "expected_total_debited": expected})
    assert t["fee_verified"] is True
    assert t["total_debited"] == "1005.80"


def test_transfer_fee_when_all_options_agree(wise):
    options = [
        {"payIn": "BALANCE", "payOut": "BANK_TRANSFER", "fee": {"total": 4.01}},
        {"payIn": "CARD", "payOut": "BANK_TRANSFER", "fee": {"total": 4.01}},
    ]
    transfer_routes(wise, payIn=None, paymentOptions=options)
    t = call("get_transfer", {"transfer_id": 5})
    assert (t["fee"]["value"], t["fee_source"]) == ("4.01", "all_options_agree")


def test_transfer_ambiguous_fee_raises(wise):
    transfer_routes(wise, payIn=None)
    with pytest.raises(ToolError, match="options disagree on the fee"):
        call("get_transfer", {"transfer_id": 5})


def test_transfer_missing_payment_option_raises(wise):
    transfer_routes(wise, payIn="SWIFT")
    with pytest.raises(ToolError, match="Expected exactly one SWIFT->BANK_TRANSFER"):
        call("get_transfer", {"transfer_id": 5})


def test_transfer_disabled_option_is_not_used(wise):
    options = quote()["paymentOptions"]
    options[0]["disabled"] = True
    transfer_routes(wise, paymentOptions=options)
    with pytest.raises(ToolError, match="found 0"):
        call("get_transfer", {"transfer_id": 5})


def test_transfer_quote_currency_mismatch_raises(wise):
    transfer_routes(wise, targetCurrency="EUR")
    with pytest.raises(ToolError, match="USD->SEK but its quote is USD->EUR"):
        call("get_transfer", {"transfer_id": 5})


def test_transfer_wrong_id_returned_raises(wise):
    transfer_routes(wise)
    wise.routes["/v1/transfers/6"] = TRANSFER_JSON
    with pytest.raises(ToolError, match="Asked for transfer 6, Wise returned 5"):
        call("get_transfer", {"transfer_id": 6})


def test_transfer_missing_quote_uuid_raises(wise):
    transfer_routes(wise)
    wise.routes["/v1/transfers/5"] = TRANSFER_JSON.replace('"quoteUuid": "q-1",', "")
    with pytest.raises(ToolError, match="quoteUuid"):
        call("get_transfer", {"transfer_id": 5})


def test_transfer_recipient_failure_keeps_amounts(wise):
    transfer_routes(wise)
    wise.routes["/v2/accounts/9"] = httpx.Response(404, text="recipient gone")
    t = call("get_transfer", {"transfer_id": 5})
    assert t["recipient"] is None
    assert "404" in t["recipient_error"] and "recipient gone" in t["recipient_error"]
    assert t["fee"]["value"] == "4.01"
    assert t["total_debited"] == "1005.80"


def test_transfer_malformed_recipient_keeps_amounts(wise):
    transfer_routes(wise)
    wise.routes["/v2/accounts/9"] = {"name": {}, "currency": "SEK", "type": "iban"}
    t = call("get_transfer", {"transfer_id": 5})
    assert t["recipient"] is None
    assert "fullName" in t["recipient_error"]


def test_transfer_403_explains_incoming_and_keeps_wise_body(wise):
    wise.routes["/v1/transfers/5"] = httpx.Response(403, text='{"error": "forbidden"}')
    with pytest.raises(ToolError) as e:
        call("get_transfer", {"transfer_id": 5})
    assert "usual cause is an incoming payment" in str(e.value)
    assert '{"error": "forbidden"}' in str(e.value)


def test_transfer_sca_403_is_not_called_incoming(wise):
    wise.routes["/v1/transfers/5"] = httpx.Response(
        403, text="sca", headers={"x-2fa-approval-result": "REJECTED"}
    )
    with pytest.raises(ToolError) as e:
        call("get_transfer", {"transfer_id": 5})
    assert "strong customer authentication" in str(e.value)
    assert "incoming payment" not in str(e.value)


def test_transfer_500_mentioning_403_is_not_called_incoming(wise):
    wise.routes["/v1/transfers/5"] = httpx.Response(500, text="upstream said 403 somewhere")
    with pytest.raises(ToolError) as e:
        call("get_transfer", {"transfer_id": 5})
    assert "Wise API 500" in str(e.value)
    assert "incoming payment" not in str(e.value)


# ------------------------------------------------------------- list_activities


def test_activities_parse_amounts_and_direction(wise):
    wise.routes[f"/v1/profiles/{PID}/activities"] = {
        "cursor": "next-1",
        "activities": [
            activity(1, primaryAmount="10,500.50 SEK", secondaryAmount="1,005.80 USD"),
            activity(2, type="BALANCE_DEPOSIT", primaryAmount="<positive>+ 500 EUR</positive>"),
            activity(3, type="CARD_CHECK", primaryAmount="0 USD"),
        ],
    }
    page = call("list_activities")
    a, b, c = page["activities"]
    assert a["title"] == "Acme AB"
    assert a["amount"] == {"value": "10500.50", "currency": "SEK"}
    assert a["secondary"] == {"value": "1005.80", "currency": "USD"}
    assert a["direction"] == "out"
    assert (b["amount"]["value"], b["direction"]) == ("500", "in")
    assert c["direction"] is None
    assert page["next_cursor"] == "next-1"
    assert page["profile_id"] == PID


@pytest.mark.parametrize("primary", ["", None, "Free", "1 005,80 USD", "100 USDC", "USD, SEK"])
def test_activity_without_plain_amount_does_not_break_the_page(wise, primary):
    odd = activity(2, type="CARD_ORDER", primaryAmount=primary)
    wise.routes[f"/v1/profiles/{PID}/activities"] = {"activities": [activity(1), odd]}
    normal, odd_out = call("list_activities")["activities"]
    assert normal["amount"] == {"value": "100", "currency": "USD"}
    assert odd_out["amount"] is None
    assert odd_out["direction"] is None
    assert odd_out["primary_amount_text"] == (primary or "")


def test_activity_missing_primary_amount_key(wise):
    odd = activity(2)
    del odd["primaryAmount"]
    wise.routes[f"/v1/profiles/{PID}/activities"] = {"activities": [odd]}
    (out,) = call("list_activities")["activities"]
    assert out["amount"] is None and out["primary_amount_text"] == ""


def test_activity_secondary_that_is_not_an_amount_keeps_text(wise):
    wise.routes[f"/v1/profiles/{PID}/activities"] = {
        "activities": [activity(1, secondaryAmount="USD, SEK")]
    }
    (out,) = call("list_activities")["activities"]
    assert out["secondary"] is None
    assert out["secondary_amount_text"] == "USD, SEK"


def test_cancelled_activity_keeps_status_and_strips_markup(wise):
    wise.routes[f"/v1/profiles/{PID}/activities"] = {
        "activities": [
            activity(1, status="CANCELLED", primaryAmount="<strikethrough>100 USD</strikethrough>")
        ]
    }
    (out,) = call("list_activities")["activities"]
    assert out["status"] == "CANCELLED"
    assert out["amount"]["value"] == "100"
    assert out["primary_amount_text"] == "100 USD"


def test_activity_missing_timestamp_still_raises(wise):
    broken = activity(1)
    del broken["createdOn"]
    wise.routes[f"/v1/profiles/{PID}/activities"] = {"activities": [broken]}
    with pytest.raises(ToolError, match="createdOn"):
        call("list_activities")


def test_activities_send_period_and_paging_params(wise):
    wise.routes[f"/v1/profiles/{PID}/activities"] = {"cursor": "ignored", "activities": []}
    page = call(
        "list_activities",
        {"since": "2026-11-01", "until": "2026-11-30", "limit": 50, "cursor": "abc"},
    )
    assert page["next_cursor"] is None  # empty page ends the paging
    params = dict(wise.seen[-1].url.params)
    assert params == {
        "since": "2026-11-01T00:00:00.000Z",
        "until": "2026-11-30T23:59:59.999Z",
        "size": "50",
        "nextCursor": "abc",
    }


def test_activities_reject_bad_date(wise):
    with pytest.raises(ToolError):
        call("list_activities", {"since": "last tuesday"})


# ---------------------------------------------------------------- get_balances


def balance(**overrides) -> dict:
    base = {
        "id": 1,
        "currency": "USD",
        "type": "STANDARD",
        "amount": {"value": 2500.10, "currency": "USD"},
        "reservedAmount": {"value": 0, "currency": "USD"},
        "totalWorth": {"value": 2500.10, "currency": "USD"},
    }
    return base | overrides


def test_balances(wise):
    wise.routes[f"/v4/profiles/{PID}/balances"] = (
        '[{"id": 1, "currency": "USD", "type": "STANDARD",'
        ' "amount": {"value": 2500.10, "currency": "USD"},'
        ' "reservedAmount": {"value": 0, "currency": "USD"},'
        ' "totalWorth": {"value": 2500.10, "currency": "USD"}}]'
    )
    out = call("get_balances")
    assert out == {
        "profile_id": PID,
        "balances": [
            {
                "balance_id": 1,
                "currency": "USD",
                "type": "STANDARD",
                "name": None,
                "amount": "2500.10",
                "reserved": "0",
                "total": "2500.10",
            }
        ],
    }


def test_balance_currency_mismatch_raises(wise):
    wise.routes[f"/v4/profiles/{PID}/balances"] = [
        balance(totalWorth={"value": 1, "currency": "EUR"})
    ]
    with pytest.raises(ToolError, match="is USD but reports an amount in EUR"):
        call("get_balances")


def test_balance_null_amount_raises(wise):
    wise.routes[f"/v4/profiles/{PID}/balances"] = [balance(amount=None)]
    with pytest.raises(ToolError, match="amount"):
        call("get_balances")


def test_profile_falls_back_to_first_business_profile(wise, monkeypatch):
    monkeypatch.setattr(server, "WISE_PROFILE_ID", None)
    monkeypatch.setattr(server, "_profile_cache", None)
    wise.routes["/v2/profiles"] = [{"id": 3, "type": "PERSONAL"}, {"id": 42, "type": "BUSINESS"}]
    wise.routes["/v4/profiles/42/balances"] = []
    assert call("get_balances") == {"profile_id": 42, "balances": []}


def test_no_business_profile_raises(wise, monkeypatch):
    monkeypatch.setattr(server, "WISE_PROFILE_ID", None)
    monkeypatch.setattr(server, "_profile_cache", None)
    wise.routes["/v2/profiles"] = [{"id": 3, "type": "PERSONAL"}]
    with pytest.raises(ToolError, match="No BUSINESS profile"):
        call("get_balances")


# ------------------------------------------------------------ get_exchangerate

RATE = {"rate": 10.4567, "source": "USD", "target": "SEK", "time": "2026-06-26T12:00:00+0000"}
RATE_ARGS = {"datetime": "2026-06-26", "from_currency": "usd", "to_currency": "sek"}


def test_rate_is_a_json_number(wise):
    """Existing consumers do arithmetic on rate; it must stay a number, not a string."""
    wise.routes["/v1/rates"] = [RATE]
    out = call("get_exchangerate", RATE_ARGS)
    assert out == {"rate": 10.4567, "source": "USD", "target": "SEK", "time": "2026-06-26T12:00:00Z"}
    assert isinstance(out["rate"], float)
    assert dict(wise.seen[-1].url.params) == {
        "source": "USD",
        "target": "SEK",
        "time": "2026-06-26T12:00:00",
    }


@pytest.mark.parametrize(
    ("given", "sent"),
    [
        ("2026-06-26T14:53:01", "2026-06-26T14:53:01"),
        (1782485581, "2026-06-26T14:53:01"),
    ],
)
def test_rate_time_formats(wise, given, sent):
    wise.routes["/v1/rates"] = [RATE]
    call("get_exchangerate", RATE_ARGS | {"datetime": given})
    assert wise.seen[-1].url.params["time"] == sent


@pytest.mark.parametrize("bad", ["garbage", "26/06/2026", "2026-6-26", ""])
def test_rate_rejects_bad_datetime_without_calling_wise(wise, bad):
    wise.routes["/v1/rates"] = [RATE]
    with pytest.raises(ToolError, match="Unrecognised datetime"):
        call("get_exchangerate", RATE_ARGS | {"datetime": bad})
    assert wise.seen == []


def test_rate_wrong_pair_raises(wise):
    wise.routes["/v1/rates"] = [RATE | {"target": "EUR"}]
    with pytest.raises(ToolError, match="Asked Wise for USD/SEK but got USD/EUR"):
        call("get_exchangerate", RATE_ARGS)


@pytest.mark.parametrize("rate", [0, None, -1])
def test_rate_zero_or_missing_raises(wise, rate):
    wise.routes["/v1/rates"] = [RATE | {"rate": rate}]
    with pytest.raises(ToolError, match="rate"):
        call("get_exchangerate", RATE_ARGS)


def test_rate_empty_list_raises(wise):
    wise.routes["/v1/rates"] = []
    with pytest.raises(ToolError, match="No rate returned"):
        call("get_exchangerate", RATE_ARGS)


# ------------------------------------------------------------------- transport


def test_401_points_at_the_api_key(wise):
    wise.routes["/v1/rates"] = httpx.Response(401, text="invalid_token")
    with pytest.raises(ToolError, match="check WISE_API_KEY") as e:
        call("get_exchangerate", RATE_ARGS)
    assert "invalid_token" in str(e.value)


def test_non_json_response_raises(wise):
    wise.routes["/v1/rates"] = "<html>maintenance</html>"
    with pytest.raises(ToolError, match="non-JSON"):
        call("get_exchangerate", RATE_ARGS)


def test_missing_api_key_raises(wise, monkeypatch):
    monkeypatch.setattr(server, "WISE_API_KEY", None)
    with pytest.raises(ToolError, match="WISE_API_KEY environment variable is not set"):
        call("get_exchangerate", RATE_ARGS)
    assert wise.seen == []


def test_api_key_is_sent_as_bearer(wise):
    wise.routes["/v1/rates"] = [RATE]
    call("get_exchangerate", RATE_ARGS)
    assert wise.seen[-1].headers["authorization"] == "Bearer test-key"


# ------------------------------------------------------------------------ auth


def load_server_with_env(monkeypatch, name: str, **env):
    for key in ("MCP_AUTH_TOKEN", "MCP_ALLOW_UNAUTHENTICATED"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location(name, Path(server.__file__))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


INIT = {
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


def test_http_requires_bearer_token_when_configured(monkeypatch):
    secured = load_server_with_env(monkeypatch, "server_secured", MCP_AUTH_TOKEN="s3cret")
    with TestClient(secured.mcp.http_app()) as http:
        assert http.post("/mcp", json=INIT, headers=MCP_HEADERS).status_code == 401
        wrong = MCP_HEADERS | {"Authorization": "Bearer nope"}
        assert http.post("/mcp", json=INIT, headers=wrong).status_code == 401
        right = MCP_HEADERS | {"Authorization": "Bearer s3cret"}
        assert http.post("/mcp", json=INIT, headers=right).status_code == 200


def test_http_is_open_without_token(monkeypatch):
    open_server = load_server_with_env(monkeypatch, "server_open")
    assert open_server.mcp.auth is None
    with TestClient(open_server.mcp.http_app()) as http:
        assert http.post("/mcp", json=INIT, headers=MCP_HEADERS).status_code == 200


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "::", "wise.example.com"])
def test_refuses_public_bind_without_auth(monkeypatch, host):
    open_server = load_server_with_env(monkeypatch, "server_open")
    with pytest.raises(SystemExit, match="without authentication"):
        open_server._check_exposure(host)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_allows_loopback_without_auth(monkeypatch, host):
    load_server_with_env(monkeypatch, "server_open")._check_exposure(host)


def test_allows_public_bind_with_token(monkeypatch):
    secured = load_server_with_env(monkeypatch, "server_secured", MCP_AUTH_TOKEN="s3cret")
    secured._check_exposure("0.0.0.0")


def test_allows_public_bind_with_explicit_override(monkeypatch):
    overridden = load_server_with_env(monkeypatch, "server_open", MCP_ALLOW_UNAUTHENTICATED="1")
    overridden._check_exposure("0.0.0.0")


# --------------------------------------------------------------------- parsing


@pytest.mark.parametrize(
    ("text", "value", "currency"),
    [
        ("1,005.80 USD", "1005.80", "USD"),
        ("<positive>+ 500 EUR</positive>", "500", "EUR"),
        ("- 12.5 SEK", "12.5", "SEK"),
        ("−3 GBP", "3", "GBP"),
    ],
)
def test_parse_display_amount(text, value, currency):
    assert models.parse_display_amount(text) == models.Money(value=Decimal(value), currency=currency)


@pytest.mark.parametrize("text", [None, "", "Free", "USD", "100", "100 usd", "1.2.3 USD", "USD 100"])
def test_parse_display_amount_rejects(text):
    assert models.parse_display_amount(text) is None
