"""Tests for ebay-bid-status (BUI-1346). Token and HTTP are mocked."""

import json

import pytest
import requests

import ebay_bid_status as bs
import ebay_user_token as eut

TIE_ITEM = "188733995492"


def gql(status, value="25.0", currency="USD", converted=None):
    amount = {"original": {"value": value, "currency": currency}}
    if converted:
        amount["converted"] = {"value": converted, "currency": "USD"}
    return {"data": {"itemBiddingActivity": {"itemBiddingActivity": {
        "leadingBid": {"bidAmount": amount},
        "bidderAuctionDetails": {"userBiddingStatus": status},
        "item": {"itemId": TIE_ITEM},
    }}}}


FORBIDDEN = {"errors": [{"extensions": {"errorCode": "FORBIDDEN"},
                         "message": "Insufficient permissions to fulfill the request."}],
             "data": None}


class FakeResp:
    def __init__(self, *, json_body=None, content=b"", status=200):
        self._json = json_body
        self.content = content
        self.status_code = status

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json


@pytest.fixture
def http(monkeypatch):
    """Queue responses per endpoint; record calls."""
    queues = {bs.GRAPHQL_ENDPOINT: []}
    calls = []

    def post(url, **kw):
        calls.append(url)
        nxt = queues[url].pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    monkeypatch.setattr(bs.requests, "post", post)
    monkeypatch.setattr(bs.time, "sleep", lambda s: None)
    monkeypatch.setattr(eut, "get_user_access_token", lambda: "tok")
    return queues, calls


def run(capsys, *ids):
    code = bs.main([*ids, "--json"])
    out = capsys.readouterr()
    return code, (json.loads(out.out) if out.out else None), out.err


def test_tie_reports_outbid_via_graphql(http, capsys):
    queues, calls = http
    queues[bs.GRAPHQL_ENDPOINT].append(FakeResp(json_body=gql("OUTBID")))
    code, res, _ = run(capsys, TIE_ITEM)
    assert code == 0
    assert res == [{"item_id": TIE_ITEM, "resolved": True, "status": "OUTBID",
                    "final_price": 25.0, "currency": "USD", "source": "itemBiddingActivity"}]
    assert calls == [bs.GRAPHQL_ENDPOINT]


def test_null_status_is_resolved_none(http, capsys):
    http[0][bs.GRAPHQL_ENDPOINT].append(FakeResp(json_body=gql(None)))
    _, res, _ = run(capsys, TIE_ITEM)
    assert res[0]["resolved"] is True and res[0]["status"] is None


def test_converted_amount_preferred(http, capsys):
    http[0][bs.GRAPHQL_ENDPOINT].append(
        FakeResp(json_body=gql("WINNING", value="30", currency="GBP", converted="38.5")))
    _, res, _ = run(capsys, TIE_ITEM)
    assert res[0]["final_price"] == 38.5 and res[0]["currency"] == "USD"


def test_scope_error_stops_graphql_and_leaves_rest_unresolved(http, capsys):
    """Base-scope token: GraphQL FORBIDDEN once, nothing else is called."""
    queues, calls = http
    queues[bs.GRAPHQL_ENDPOINT].append(FakeResp(json_body=FORBIDDEN))
    code, res, err = run(capsys, TIE_ITEM)
    assert code == bs.EXIT_NETWORK and res is None
    assert calls == [bs.GRAPHQL_ENDPOINT]
    assert "unavailable" in err


def test_mid_batch_auth_error_stops_but_keeps_answered_item(http, capsys):
    """A answered, B refused (FORBIDDEN), C never asked: exit 0, partial results."""
    queues, calls = http
    queues[bs.GRAPHQL_ENDPOINT].append(FakeResp(json_body=gql("OUTBID")))
    queues[bs.GRAPHQL_ENDPOINT].append(FakeResp(json_body=FORBIDDEN))
    code, res, err = run(capsys, "111", "222", "333")
    assert code == 0
    assert res[0]["item_id"] == "111" and res[0]["resolved"] is True and res[0]["status"] == "OUTBID"
    assert [r["resolved"] for r in res[1:]] == [False, False]
    assert calls == [bs.GRAPHQL_ENDPOINT] * 2
    assert "unavailable" in err


def test_http_403_exits_5(http, capsys):
    http[0][bs.GRAPHQL_ENDPOINT].append(FakeResp(json_body={}, status=403))
    code, res, _ = run(capsys, TIE_ITEM)
    assert code == bs.EXIT_NETWORK and res is None


def test_network_error_exits_5(http, capsys):
    http[0][bs.GRAPHQL_ENDPOINT].append(requests.ConnectionError("down"))
    code, _, _ = run(capsys, TIE_ITEM)
    assert code == bs.EXIT_NETWORK


def test_per_item_graphql_error_is_unresolved(http, capsys):
    queues, _ = http
    queues[bs.GRAPHQL_ENDPOINT].append(FakeResp(json_body={"errors": [{"message": "bad item"}], "data": None}))
    queues[bs.GRAPHQL_ENDPOINT].append(FakeResp(json_body=gql("OUTBID")))
    code, res, _ = run(capsys, "111", TIE_ITEM)
    assert code == 0
    assert res[0]["resolved"] is False and res[0]["status"] is None and res[0]["source"] is None
    assert res[1]["status"] == "OUTBID"


def test_all_items_unresolved_still_exits_0(http, capsys):
    http[0][bs.GRAPHQL_ENDPOINT].append(FakeResp(json_body={"data": None}))
    code, res, _ = run(capsys, TIE_ITEM)
    assert code == 0 and res[0]["resolved"] is False


def test_unknown_status_is_unresolved(http, capsys):
    http[0][bs.GRAPHQL_ENDPOINT].append(FakeResp(json_body=gql("LEADING")))
    _, res, _ = run(capsys, TIE_ITEM)
    assert res[0]["resolved"] is False


def test_no_trading_api_left():
    assert not hasattr(bs, "TRADING_ENDPOINT") and not hasattr(bs, "fetch_trading_lists")


def test_token_error_exits_with_its_code(monkeypatch, capsys):
    def boom():
        raise eut.UserTokenError("expired; run `ebay-auth login`", eut.EXIT_RELOGIN)
    monkeypatch.setattr(eut, "get_user_access_token", boom)
    assert bs.main([TIE_ITEM, "--json"]) == eut.EXIT_RELOGIN
    assert capsys.readouterr().out == ""


def test_non_numeric_item_id_is_usage_error(capsys):
    assert bs.main(["abc", "--json"]) == bs.EXIT_USAGE


def test_never_calls_user_bidding_activity():
    assert "userBiddingActivity" not in bs.ITEM_QUERY
