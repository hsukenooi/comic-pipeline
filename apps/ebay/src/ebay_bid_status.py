"""ebay-bid-status: eBay's own verdict on ended auctions you bid on (BUI-1346).

Gixen marks a snipe WON when its max bid equals the final price, but eBay
gives an exact tie to the earlier bidder, so a tie is a phantom win. This
script asks eBay directly. The comics server shells out to it
(server/win_confirm.py) and reverses a Gixen WON only on a positive OUTBID.

Source: Auction GraphQL `itemBiddingActivity` (needs the user token to carry
`sell.auction.read`). It answers WINNING, OUTBID, or null (no bid of ours)
plus the final price, for about 90 days after an auction ends.
`userBiddingActivity` is FORBIDDEN on this keyset and is never called. The
Trading `GetMyeBayBuying` fallback was removed (BUI-1482): eBay retires the
Trading API on 2027-06-30.

Output (`--json`): one object per requested item, in request order:

    {"item_id": "...", "resolved": true|false,
     "status": "WINNING"|"OUTBID"|null, "final_price": 12.5|null,
     "currency": "USD"|null, "source": "itemBiddingActivity"|null}

`resolved: false` means eBay gave no definitive answer (failed or missing
lookup); a caller must change nothing for it. Exit codes:

    0  ran (some items may be unresolved)
    2  usage error
    3  user token missing/expired (run `ebay-auth login`)
    5  the source failed (network, HTTP, or auth/scope error)
"""

import argparse
import importlib.metadata
import json
import sys
import time

import requests

import ebay_user_token as eut

GRAPHQL_ENDPOINT = "https://graphqlapi.ebay.com/graphql"
GRAPHQL_PAUSE_S = 0.3
EXIT_USAGE = 2
EXIT_NETWORK = 5
SOURCE_GRAPHQL = "itemBiddingActivity"
STATUSES = ("WINNING", "OUTBID")

_AMT = "original { value currency } converted { value currency }"
ITEM_QUERY = (
    "query($id: ID!) { itemBiddingActivity(input: {itemId: $id}) { itemBiddingActivity {"
    f" leadingBid {{ bidAmount {{ {_AMT} }} }}"
    " bidderAuctionDetails { userBiddingStatus }"
    " item { itemId }"
    " } } }"
)


def _version_string() -> str:
    try:
        pkg_version = importlib.metadata.version("ebay-tools")
    except importlib.metadata.PackageNotFoundError:
        pkg_version = "unknown"
    try:
        from _ebay_build_stamp import GIT_DATE, GIT_SHA
    except ImportError:
        GIT_SHA, GIT_DATE = "unknown", "unknown"
    return f"ebay-bid-status {pkg_version} (git {GIT_SHA}, {GIT_DATE})"


class SourceUnavailable(Exception):
    """The whole source is unusable this run (auth/scope error, network, HTTP)."""


def _unresolved(item_id):
    return {
        "item_id": item_id, "resolved": False, "status": None,
        "final_price": None, "currency": None, "source": None,
    }


def _to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _is_auth_error(errors):
    for err in errors or []:
        code = ((err or {}).get("extensions") or {}).get("errorCode") or ""
        if code.upper() in ("FORBIDDEN", "UNAUTHENTICATED", "UNAUTHORIZED"):
            return True
    return False


def parse_graphql_item(item_id, body):
    """Return a result dict for one itemBiddingActivity response body.

    Raises SourceUnavailable on an auth/scope error (it applies to every item,
    so the caller stops asking GraphQL). Any other error, a null payload, or
    an unknown status string is an unresolved item, never a guess.
    """
    errors = body.get("errors") if isinstance(body, dict) else None
    if errors and _is_auth_error(errors):
        raise SourceUnavailable("itemBiddingActivity refused the token (auth/scope)")
    data = (body or {}).get("data") if isinstance(body, dict) else None
    act = ((data or {}).get("itemBiddingActivity") or {}).get("itemBiddingActivity")
    if errors or not isinstance(act, dict):
        return _unresolved(item_id)
    status = (act.get("bidderAuctionDetails") or {}).get("userBiddingStatus")
    if status is not None and status not in STATUSES:
        return _unresolved(item_id)
    amount = ((act.get("leadingBid") or {}).get("bidAmount") or {})
    money = amount.get("converted") or amount.get("original") or {}
    return {
        "item_id": item_id, "resolved": True, "status": status,
        "final_price": _to_float(money.get("value")), "currency": money.get("currency"),
        "source": SOURCE_GRAPHQL,
    }


def fetch_graphql_item(token, item_id):
    try:
        resp = requests.post(
            GRAPHQL_ENDPOINT,
            json={"query": ITEM_QUERY, "variables": {"id": item_id}},
            headers={
                "Authorization": f"Bearer {token}",
                "X-EBAY-C-MARKETPLACE-ID": "EBAY_US",
                "Content-Type": "application/json",
            },
            timeout=15,
        )
    except requests.RequestException as exc:
        raise SourceUnavailable(f"network error calling {GRAPHQL_ENDPOINT}: {type(exc).__name__}") from None
    if resp.status_code in (401, 403):
        raise SourceUnavailable(f"HTTP {resp.status_code} from {GRAPHQL_ENDPOINT} (auth/scope)")
    try:
        body = resp.json()
    except ValueError:
        return _unresolved(item_id)
    if resp.status_code != 200 and not (isinstance(body, dict) and body.get("errors")):
        return _unresolved(item_id)
    return parse_graphql_item(item_id, body)


def lookup(token, item_ids, *, sleep=time.sleep, log=lambda m: print(m, file=sys.stderr)):
    """Return (results in request order, source_worked).

    An item with no answer stays unresolved: absence is never evidence.
    source_worked is False only when GraphQL was refused for the whole run
    (auth/scope, network, HTTP) before any item got an answer.
    """
    results = {iid: _unresolved(iid) for iid in item_ids}
    graphql_ok = False
    for i, iid in enumerate(item_ids):
        try:
            results[iid] = fetch_graphql_item(token, iid)
            graphql_ok = True
        except SourceUnavailable as exc:
            log(f"ebay-bid-status: itemBiddingActivity unavailable: {exc}")
            break
        if i + 1 < len(item_ids):
            sleep(GRAPHQL_PAUSE_S)
    return [results[iid] for iid in item_ids], graphql_ok


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ebay-bid-status", description=__doc__.split("\n\n")[0])
    ap.add_argument("--version", action="version", version=_version_string())
    ap.add_argument("item_ids", nargs="+", help="eBay item IDs of ended auctions")
    ap.add_argument("--json", action="store_true", help="print JSON (the only output format)")
    args = ap.parse_args(argv)
    item_ids = list(dict.fromkeys(i.strip() for i in args.item_ids if i.strip()))
    if not item_ids or not all(i.isdigit() for i in item_ids):
        print("ebay-bid-status: item IDs must be numeric", file=sys.stderr)
        return EXIT_USAGE
    try:
        token = eut.get_user_access_token()
    except eut.UserTokenError as exc:
        print(f"ebay-bid-status: {exc}", file=sys.stderr)
        return exc.exit_code
    results, ok = lookup(token, item_ids)
    if not ok:
        print("ebay-bid-status: itemBiddingActivity failed for every item", file=sys.stderr)
        return EXIT_NETWORK
    print(json.dumps(results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
