"""Unit tests for gixen_client.py and cli.py — all network calls are mocked."""

import json
import pytest
from decimal import Decimal
from unittest.mock import patch, MagicMock, PropertyMock

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from click.testing import CliRunner

import requests

from gixen_client import (
    GixenClient,
    GixenError,
    GixenLoginError,
    GixenConnectionError,
    GixenSessionExpiredError,
    GixenItemError,
    GixenSnipeNotFoundError,
    GixenParseError,
    GixenAddNotConfirmedError,
    GixenModifyNotConfirmedError,
    find_sibling_cleanup_targets,
    parse_listed_max_bid,
    parse_listed_snipe_group,
)


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------

LOGIN_REDIRECT_HTML = (
    '<html><head>'
    '<META http-equiv="REFRESH" content="1; '
    'url=https://www.gixen.com/main/home_2.php?sessionid=99887766">'
    '</head><body>Please wait...</body></html>'
)

# BUI-1511: Gixen's login reply since 2026-12-13. The redirect is bare, and
# the session arrives as a ``sessionid`` cookie instead.
LOGIN_REDIRECT_COOKIE_HTML = (
    '<html><head>'
    '<META http-equiv="REFRESH" content="1; '
    'url=https://www.gixen.com/main/home_2.php">'
    '</head><body><div class="please"><h2>Please wait...</h2></div></body></html>'
)

LOGIN_FAILED_HTML = (
    '<html><body>'
    '<form name="login"><input name="username"><input name="password">'
    '<input name="signin" type="submit">'
    '</form></body></html>'
)


def _make_snipe_row(item_id, dbidid, max_bid="10", title="Test Item",
                    current_bid="5.00 USD", status="SCHEDULED",
                    status_mirror=None,
                    seller="testseller", time_to_end="1 h, 2 m, 3 s",
                    offset="6", group="0", include_mobile_block=True):
    """Build HTML for one snipe row: the labelled **mobile block** followed
    by the positional **desktop table** — Gixen renders both for every
    snipe (BUI-587). Previously this fixture rendered the desktop table
    only, so the labelled block that `_parse_snipe_table` reads `status` /
    `status_mirror` from never existed in any fixture, and those regexes
    had zero test coverage.

    group=None omits the editsnipegroup hidden input entirely (a layout
    drift / parse-miss shape, BUI-383).

    A grouped snipe (group not in (None, "", "0")) renders its detail row's
    leading cell as `<td align="right">Group: N</td>` rather than the empty
    `<td></td>` an ungrouped one gets — the real Gixen shape that BUI-580's
    positional parse tripped over.

    status_mirror defaults to `status` (Gixen's mirror bid usually reports
    the same status as main); pass a distinct value to exercise the two
    fields independently.

    include_mobile_block=False omits the entire labelled block, simulating
    the layout-drift regression the canary at gixen_client.py:1084-1087
    exists to catch — status must parse to "" (loud) and the warning must
    fire, never a silent value borrowed from elsewhere."""
    if status_mirror is None:
        status_mirror = status
    group_input = (
        f'<input name="editsnipegroup_{item_id}" type="hidden" '
        f'id="editsnipegroup" value="{group}" size="14" />\n'
        if group is not None else ''
    )
    group_cell = (
        f'<td align="right">Group: {group}</td>'
        if group not in (None, "", "0") else '<td></td>'
    )
    group_display = group if group is not None else ""
    # The mobile block: its OWN item anchor (distinct from the desktop
    # table's anchor below), then labelled cells. BUI-580's span-bounding
    # relies on there being two anchors per item on the real page — this is
    # what stops a snipe's mobile_span from running on into its own desktop
    # table, let alone the next snipe's block.
    mobile_block = (
        f'<tr class=d0>\n'
        f'<td><img src="thumb.jpg" height="50px" width="50px"><br />'
        f'<a target="_blank" href="http://www.ebay.com/itm/{item_id}">{item_id}</a></td>\n'
        f'<td>{title} <i>(by <a target=_blank '
        f'href="http://www.ebay.com/usr/{seller}/">{seller}</a>)</i></td>\n'
        f'</tr>\n'
        f'<tr class=d0>\n'
        f'<td colspan=2>Group: {group_display}</td></tr>\n'
        f'<tr class=d0>\n'
        f'<td colspan=2>Time to end: {time_to_end}</td></tr>\n'
        f'<tr class=d0>\n'
        f'<td>Max bid: {max_bid} USD</td>\n'
        f'<td>Current bid: {current_bid}</td>\n'
        f'</tr><tr class=d0>\n'
        f'<td colspan=2>Offset (main): {offset}</td></tr>\n'
        f'<tr class=d0>\n'
        f'<td>Status (main): </td><td>{status}</td>\n'
        f'</tr><tr class=d0>\n'
        f'<td>Status (mirror): </td><td>{status_mirror}</td>\n'
        f'</tr>\n'
    )
    desktop_part = (
        f'<tr class=d1>\n'
        f'<td rowspan="2"><input type="checkbox" name="dbidid_{dbidid}" value="{dbidid}" /></td>'
        f'<td><img src="thumb.jpg" height="50px" width="50px"><br />'
        f'<a target="_blank" href="http://www.ebay.com/itm/{item_id}">{item_id}</a></td>\n'
        f'<td colspan="4">{title} <i>(by <a target=_blank href="http://www.ebay.com/usr/{seller}/">{seller}</a>)</i>'
        f'<table><tr><td></td></tr></table></td>\n'
        f'<td class="fix">'
        f'<input name="edititemid_{item_id}" type="hidden" id="edititemid" value="{item_id}" size="14" />\n'
        f'<input name="editbidoffset_{item_id}" type="hidden" id="editbidoffset" value="{offset}" size="14" />\n'
        f'<input name="editbidoffsetmirror_{item_id}" type="hidden" id="editbidoffsetmirror" value="{offset}" size="14" />\n'
        f'{group_input}'
        f'<input name="editmaxbid_{item_id}" type="hidden" id="editmaxbid" value="{max_bid}" size="14" />\n'
        f'<input name="editcomment_{item_id}" type="hidden" id="editcomment" value="" size="128" />\n'
        f'<input name="username" type="hidden" id="username" value="testuser" size="14" />'
        f'<input name="edit_{item_id}" type="submit" value="Edit" onclick="document.pressed=this.value"/>\n'
        f'</td>\n'
        f'<td>\n'
        f'<input name="delete_{dbidid}" type="submit" value="Delete" onclick="document.pressed=this.value"/>\n'
        f'</td>\n'
        f'</tr>\n'
        f'<tr class=d1>\n'
        f'{group_cell}\n'
        f'<td>{time_to_end}</td>\n'
        f'<td>{max_bid}</td>\n'
        f'<td>{current_bid}</td>\n'
        f'<td>{status}</td>\n'
        f'</tr>\n'
    )
    if not include_mobile_block:
        return desktop_part
    return mobile_block + desktop_part


def _wrap_table(*rows):
    """Wrap snipe rows in the desktop table/form structure."""
    return (
        '<html><body>'
        '<form name="bids" method="post" onsubmit="return onsubmitform();">'
        '<input name="username" type="hidden" value="testuser" />'
        '<table class="main-desktop test">'
        '<tr class=dhead><td></td><td>eBay Item Number</td></tr>\n'
        + "\n".join(rows)
        + '</table></form>'
        '<form name="addsnipe" method="post" action="home_2.php?sessionid=99887766">'
        '<input name="newitemid" type="text" id="newitemid" />'
        '</form>'
        '</body></html>'
    )


@pytest.fixture(autouse=True)
def _reset_throttle_state():
    """The throttle's last-post timestamp is keyed by username on the class
    (so multiple GixenClient instances sharing an account serialize against
    Gixen's per-account rate limit). Tests share `testuser`, so this state
    leaks between tests if not reset."""
    GixenClient._last_post_at_by_user.clear()
    yield
    GixenClient._last_post_at_by_user.clear()


def _client():
    return GixenClient(username="testuser", password="testpass")


# ---------------------------------------------------------------------------
# Timeout configuration (BUI-699)
# ---------------------------------------------------------------------------

class TestClientTimeout:
    """The 15s default left ~2s of margin on a home_2.php fetch measured at
    12.95s (2026-08-07 probe). It must be raised with real headroom and be
    overridable via GIXEN_CLIENT_TIMEOUT without a code change, and that
    default must actually reach the login/get/post calls that hit
    home_2.php."""

    def test_default_timeout_has_real_headroom_over_measured_good_case(self):
        client = GixenClient(username="user", password="pass")
        # The measured good-case fetch was 12.95s; the default must clear it
        # with a comfortable margin, not just barely exceed it.
        assert client.timeout >= 60.0

    def test_client_default_timeout_matches_module_constant(self):
        """The default flows from the module-level constant into the
        instance — not a second, independently-drifting literal."""
        import gixen_client as gc_module

        client = GixenClient(username="user", password="pass")
        assert client.timeout == gc_module._DEFAULT_TIMEOUT

    def test_env_var_overrides_default_timeout(self, monkeypatch):
        """Exercises the exact resolution function backing the module-level
        default (avoids importlib.reload, which mints duplicate exception
        classes and breaks isinstance/except checks in other test modules
        that already imported the originals)."""
        from gixen_client import _default_client_timeout

        monkeypatch.setenv("GIXEN_CLIENT_TIMEOUT", "45")
        assert _default_client_timeout() == 45.0

    def test_no_env_var_falls_back_to_60s(self, monkeypatch):
        from gixen_client import _default_client_timeout

        monkeypatch.delenv("GIXEN_CLIENT_TIMEOUT", raising=False)
        assert _default_client_timeout() == 60.0

    def test_explicit_timeout_kwarg_still_overrides_default(self):
        client = GixenClient(username="user", password="pass", timeout=5.0)
        assert client.timeout == 5.0

    @patch("gixen_client.requests.Session")
    def test_default_timeout_reaches_home_page_get(self, MockSession):
        """login()/_get_home_page() must pass the client's (raised) timeout
        through to the underlying session call, not some other constant."""
        session = MockSession.return_value
        login_resp = MagicMock()
        login_resp.text = LOGIN_REDIRECT_HTML
        session.post.return_value = login_resp
        home_resp = MagicMock(status_code=200, text="<html>snipes</html>")
        session.get.return_value = home_resp

        client = GixenClient(username="user", password="pass")
        client.session = session
        client._get_home_page()

        assert session.get.call_args.kwargs["timeout"] == client.timeout
        assert client.timeout >= 60.0


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------

class TestLogin:
    @patch("gixen_client.requests.Session")
    def test_login_success(self, MockSession):
        session = MockSession.return_value
        resp = MagicMock()
        resp.text = LOGIN_REDIRECT_HTML
        session.post.return_value = resp

        client = GixenClient(username="user", password="pass")
        client.session = session
        sid = client.login()

        assert sid == "99887766"
        assert client.session_id == "99887766"
        session.post.assert_called_once()
        call_kwargs = session.post.call_args
        assert call_kwargs[1]["data"]["username"] == "user"
        assert call_kwargs[1]["data"]["password"] == "pass"
        assert call_kwargs[1]["data"]["signin"] == "signin"

    @patch("gixen_client.requests.Session")
    def test_login_bad_credentials(self, MockSession):
        session = MockSession.return_value
        resp = MagicMock()
        resp.text = LOGIN_FAILED_HTML
        session.post.return_value = resp

        client = GixenClient(username="bad", password="wrong")
        client.session = session

        with pytest.raises(GixenLoginError, match="Login failed"):
            client.login()

    def test_login_unreachable_host_raises_connection_error(self):
        """A transport-level failure (black-holed host, BUI-77) classifies as
        connectivity, not credentials."""
        session = MagicMock()
        session.post.side_effect = requests.ConnectTimeout("connect timed out")

        client = GixenClient(username="user", password="pass")
        client.session = session

        with pytest.raises(GixenConnectionError, match="connectivity problem"):
            client.login()
        # Not misattributed to credentials.
        assert client._login_failed_at is not None

    def test_login_empty_response_is_connectivity_not_credentials(self):
        """An empty body with no sessionid means a truncated/flapping host,
        not an auth rejection (which returns the login HTML)."""
        session = MagicMock()
        resp = MagicMock()
        resp.text = ""
        session.post.return_value = resp

        client = GixenClient(username="user", password="pass")
        client.session = session

        with pytest.raises(GixenConnectionError, match="empty response"):
            client.login()

    def test_login_session_from_cookie(self):
        """BUI-1511: Gixen now answers a good login with a bare redirect and
        sets the session in a ``sessionid`` cookie. Login must take it from
        there, and the home URL must drop ``?sessionid=`` (Gixen 302s it)."""
        session = MagicMock()
        resp = MagicMock()
        resp.text = LOGIN_REDIRECT_COOKIE_HTML
        resp.cookies = {"sessionid": "123456789012345678"}
        session.post.return_value = resp

        client = GixenClient(username="user", password="pass")
        client.session = session

        assert client.login() == "123456789012345678"
        assert client._home_url() == "https://www.gixen.com/main/home_2.php"

    def test_login_session_in_url_keeps_url_parameter(self):
        """The legacy shape still works and still sends ?sessionid=."""
        session = MagicMock()
        resp = MagicMock()
        resp.text = LOGIN_REDIRECT_HTML
        resp.cookies = {}
        session.post.return_value = resp

        client = GixenClient(username="user", password="pass")
        client.session = session
        client.login()

        assert client._home_url().endswith("home_2.php?sessionid=99887766")

    def test_login_rejected_with_no_session_cookie(self):
        """A rejection page sets no session cookie, so it stays a login error."""
        session = MagicMock()
        resp = MagicMock()
        resp.text = LOGIN_FAILED_HTML
        resp.cookies = {"sessionid": "deleted"}
        session.post.return_value = resp

        client = GixenClient(username="user", password="wrong")
        client.session = session

        with pytest.raises(GixenLoginError, match="Login failed"):
            client.login()

    def test_curl_session_parses_set_cookie(self):
        """_CurlSession exposes the cookies a response set, from its headers."""
        from gixen_client import _CurlSession

        sess = _CurlSession()
        raw = (
            "HTTP/1.1 200 OK\r\n"
            "Set-Cookie: sessionid=123456789012345678; path=/\r\n"
            "set-cookie: other=x\r\n"
            "Content-Type: text/html\r\n\r\n"
            "<html>Please wait...</html>"
        )
        completed = MagicMock(returncode=0, stdout=raw, stderr="")
        with patch("gixen_client.subprocess.run", return_value=completed):
            resp = sess.post("https://www.gixen.com/main/home_1.php", data={})

        assert resp.cookies == {"sessionid": "123456789012345678", "other": "x"}
        assert resp.text == "<html>Please wait...</html>"

    def test_curl_session_raises_on_transport_failure(self):
        """_CurlSession surfaces a non-zero curl exit as a connection error
        instead of fabricating a 200 with an empty body (the root of the
        BUI-77 misleading 'check your credentials')."""
        from gixen_client import _CurlSession

        sess = _CurlSession()
        completed = MagicMock(returncode=28, stdout="", stderr="curl: (28) timed out")
        with patch("gixen_client.subprocess.run", return_value=completed):
            with pytest.raises(requests.ConnectTimeout):
                sess.get("https://www.gixen.com/main/home_1.php")

        completed_conn = MagicMock(returncode=7, stdout="", stderr="curl: (7) failed to connect")
        with patch("gixen_client.subprocess.run", return_value=completed_conn):
            with pytest.raises(requests.ConnectionError):
                sess.get("https://www.gixen.com/main/home_1.php")


# ---------------------------------------------------------------------------
# Login cooldown (BUI-118)
# ---------------------------------------------------------------------------

class TestLoginCooldown:
    """A single transient login blip must not lock writes for the full 300s
    cooldown, while a real credentials rejection or a sustained outage still
    backs off fully (BUI-118)."""

    def _transient_session(self):
        session = MagicMock()
        session.post.side_effect = requests.ConnectTimeout("connect timed out")
        return session

    def test_single_transient_blip_does_not_block_next_write_for_full_cooldown(self):
        """One ConnectionError/Timeout arms only the short transient cooldown,
        so the next login attempt a few seconds later is allowed (not blocked
        for the full 300s)."""
        from gixen_client import _TRANSIENT_LOGIN_COOLDOWN, _LOGIN_COOLDOWN

        client = _client()
        client.session = self._transient_session()

        clock = {"t": 1000.0}
        with patch("gixen_client.time.monotonic", side_effect=lambda: clock["t"]):
            with pytest.raises(GixenConnectionError):
                client.login()
            # Only the short cooldown is armed, not the full 300s.
            assert client._login_cooldown_secs == _TRANSIENT_LOGIN_COOLDOWN
            assert client._login_cooldown_secs < _LOGIN_COOLDOWN

            # A retry just past the short cooldown is NOT blocked by the gate —
            # it proceeds to actually hit the network again (and fails on the
            # connection, not on the cooldown).
            clock["t"] = 1000.0 + _TRANSIENT_LOGIN_COOLDOWN + 0.1
            with pytest.raises(GixenConnectionError):
                client.login()

    def test_retry_within_short_window_still_blocked(self):
        """Within the short transient window the gate still trips — the blip
        gets a brief, not zero, backoff."""
        client = _client()
        client.session = self._transient_session()

        clock = {"t": 0.0}
        with patch("gixen_client.time.monotonic", side_effect=lambda: clock["t"]):
            with pytest.raises(GixenConnectionError):
                client.login()
            clock["t"] = 1.0  # well inside _TRANSIENT_LOGIN_COOLDOWN
            with pytest.raises(GixenLoginError, match="cooldown active"):
                client.login()

    def test_sustained_transient_failures_arm_full_cooldown(self):
        """Repeated transient failures (a real outage, not a blip) escalate to
        the full 300s cooldown once the threshold is crossed — no regression to
        the IP-rate-limit protection."""
        from gixen_client import (
            _LOGIN_COOLDOWN,
            _TRANSIENT_LOGIN_COOLDOWN,
            _TRANSIENT_FAILURE_THRESHOLD,
        )

        client = _client()
        client.session = self._transient_session()

        clock = {"t": 0.0}
        with patch("gixen_client.time.monotonic", side_effect=lambda: clock["t"]):
            for i in range(1, _TRANSIENT_FAILURE_THRESHOLD + 1):
                with pytest.raises(GixenConnectionError):
                    client.login()
                if i < _TRANSIENT_FAILURE_THRESHOLD:
                    assert client._login_cooldown_secs == _TRANSIENT_LOGIN_COOLDOWN
                else:
                    assert client._login_cooldown_secs == _LOGIN_COOLDOWN
                # Advance past the (short) cooldown so the next login attempt
                # reaches the network instead of being gated.
                clock["t"] += _TRANSIENT_LOGIN_COOLDOWN + 0.1

            # After the threshold the full cooldown is armed: a write well inside
            # the 300s window (but past the short window) is now blocked.
            assert client._transient_login_failures >= _TRANSIENT_FAILURE_THRESHOLD
            with pytest.raises(GixenLoginError, match="cooldown active"):
                client.login()

    def test_credentials_rejection_arms_full_cooldown_immediately(self):
        """A genuine auth rejection (a login page with no session id) arms the
        full 300s cooldown on the very first failure — the IP-rate-limit case
        the cooldown exists to protect against."""
        from gixen_client import _LOGIN_COOLDOWN

        session = MagicMock()
        resp = MagicMock()
        resp.text = LOGIN_FAILED_HTML
        session.post.return_value = resp

        client = _client()
        client.session = session

        clock = {"t": 0.0}
        with patch("gixen_client.time.monotonic", side_effect=lambda: clock["t"]):
            with pytest.raises(GixenLoginError, match="Login failed"):
                client.login()
            assert client._login_cooldown_secs == _LOGIN_COOLDOWN
            # A retry inside the full window (but past the short one) is blocked.
            clock["t"] = 10.0
            with pytest.raises(GixenLoginError, match="cooldown active"):
                client.login()

    def test_successful_login_resets_transient_streak(self):
        """A clean login clears the transient-failure streak and resets the
        armed cooldown back to the full default for the next genuine failure."""
        from gixen_client import _LOGIN_COOLDOWN, _TRANSIENT_LOGIN_COOLDOWN

        session = MagicMock()
        # First call: transient blip. Second: success.
        ok_resp = MagicMock()
        ok_resp.text = LOGIN_REDIRECT_HTML
        session.post.side_effect = [
            requests.ConnectTimeout("blip"),
            ok_resp,
        ]

        client = _client()
        client.session = session

        clock = {"t": 0.0}
        with patch("gixen_client.time.monotonic", side_effect=lambda: clock["t"]):
            with pytest.raises(GixenConnectionError):
                client.login()
            assert client._transient_login_failures == 1
            assert client._login_cooldown_secs == _TRANSIENT_LOGIN_COOLDOWN

            clock["t"] = _TRANSIENT_LOGIN_COOLDOWN + 0.1
            sid = client.login()
            assert sid == "99887766"
            assert client._transient_login_failures == 0
            assert client._login_cooldown_secs == _LOGIN_COOLDOWN
            assert client._login_failed_at is None


# ---------------------------------------------------------------------------
# List snipes
# ---------------------------------------------------------------------------

class TestListSnipes:
    def test_parse_single_snipe(self):
        client = _client()
        client.session_id = "99887766"

        html = _wrap_table(
            _make_snipe_row("111222333", "5001", max_bid="25", title="Cool Widget",
                            seller="widgetseller", status="SCHEDULED")
        )

        with patch.object(client, "_get_home_page", return_value=html):
            snipes = client.list_snipes()

        assert len(snipes) == 1
        assert snipes[0]["item_id"] == "111222333"
        assert snipes[0]["max_bid"] == "25"
        assert snipes[0]["dbidid"] == "5001"
        assert snipes[0]["bid_offset"] == "6"
        assert snipes[0]["snipe_group"] == "0"
        assert snipes[0]["seller"] == "widgetseller"

    def test_parse_snipe_group_miss_is_none_not_zero(self):
        """BUI-383: a missing editsnipegroup input (layout drift) parses as
        None ('unknown'), never '0' — '0' is a positive no-group claim that
        the server's sync mirror would trust and use to durably CLEAR real
        group membership (N → 0), weakening BUI-371 group-cancel evidence."""
        client = _client()
        client.session_id = "99887766"

        html = _wrap_table(
            _make_snipe_row("111222333", "5001", group=None),
        )

        with patch.object(client, "_get_home_page", return_value=html):
            snipes = client.list_snipes()

        assert len(snipes) == 1
        assert snipes[0]["snipe_group"] is None

    def test_parse_snipe_group_real_values_pass_through(self):
        """A matched value passes through verbatim: '0' (genuinely ungrouped),
        a real group number, and an empty value attr (which the server
        treats as unknown, same as None)."""
        client = _client()
        client.session_id = "99887766"

        html = _wrap_table(
            _make_snipe_row("111", "5001", group="0"),
            _make_snipe_row("222", "5002", group="3"),
            _make_snipe_row("333", "5003", group=""),
        )

        with patch.object(client, "_get_home_page", return_value=html):
            snipes = client.list_snipes()

        assert [s["snipe_group"] for s in snipes] == ["0", "3", ""]

    def test_grouped_snipe_reads_its_own_bid_and_clock(self):
        """BUI-580: a grouped row must not inherit the next row's cells.

        Gixen renders a grouped snipe's detail row with `<td align="right">
        Group: N</td>` where an ungrouped one has an empty `<td></td>`. The
        positional parse required the empty cell, missed the grouped row, and
        — scanning on unbounded — captured the FOLLOWING snipe's current bid
        and time-to-end instead. Live, X-Men #101 (group 1) reported $9.65 and
        its neighbour's clock while the real auction sat at $291.00 with 38
        fewer minutes to run. Both fields are load-bearing: current_bid
        becomes winning_bid on WON/LOST, and time_to_end sets auction_end_at,
        which the local sniper fires on.
        """
        client = _client()
        client.session_id = "99887766"

        html = _wrap_table(
            _make_snipe_row("111", "5001", group="1",
                            current_bid="291.00 USD", time_to_end="2 d, 11 h"),
            _make_snipe_row("222", "5002", group="0",
                            current_bid="9.65 USD", time_to_end="2 d, 12 h"),
        )

        with patch.object(client, "_get_home_page", return_value=html):
            snipes = client.list_snipes()

        by_id = {s["item_id"]: s for s in snipes}
        assert by_id["111"]["current_bid"] == "291.00 USD"
        assert by_id["111"]["time_to_end"] == "2 d, 11 h"
        assert by_id["222"]["current_bid"] == "9.65 USD"
        assert by_id["222"]["time_to_end"] == "2 d, 12 h"

    def test_parse_status_and_status_mirror_from_labelled_block(self):
        """BUI-587: `status`/`status_mirror` are read from Gixen's labelled
        mobile block (`Status (main): ...` / `Status (mirror): ...`), not
        the desktop table. Before this fixture rendered that block, these
        regexes never matched anything and `status` always parsed to "" —
        this is the first test that asserts a real parsed value, including
        a mirror that differs from main.
        """
        client = _client()
        client.session_id = "99887766"

        html = _wrap_table(
            _make_snipe_row("111", "5001", status="SCHEDULED", status_mirror="WON"),
        )

        with patch.object(client, "_get_home_page", return_value=html):
            snipes = client.list_snipes()

        assert snipes[0]["status"] == "SCHEDULED"
        assert snipes[0]["status_mirror"] == "WON"

    def test_status_span_bounded_to_own_snipe(self):
        """BUI-580's span-bounding must hold for status too: a snipe reads
        its OWN 'Status (main)'/'Status (mirror)' row from its own mobile
        block, never a neighbour's (BUI-587 acceptance criterion)."""
        client = _client()
        client.session_id = "99887766"

        html = _wrap_table(
            _make_snipe_row("111", "5001", status="WON", status_mirror="WON"),
            _make_snipe_row("222", "5002", status="SCHEDULED", status_mirror="LOST"),
        )

        with patch.object(client, "_get_home_page", return_value=html):
            snipes = client.list_snipes()

        by_id = {s["item_id"]: s for s in snipes}
        assert by_id["111"]["status"] == "WON"
        assert by_id["111"]["status_mirror"] == "WON"
        assert by_id["222"]["status"] == "SCHEDULED"
        assert by_id["222"]["status_mirror"] == "LOST"

    def test_missing_mobile_block_logs_empty_status_warning(self, caplog):
        """The canary itself needs coverage (BUI-587 acceptance criterion):
        if Gixen's labelled block ever goes missing (a layout drift), status
        must parse to "" — loud, never a value borrowed from elsewhere — and
        the `_parse_snipe_table: no Status (main) row near edititemid_%s`
        warning must fire so the regression is visible somewhere other than
        a silently wrong `''`.
        """
        client = _client()
        client.session_id = "99887766"

        html = _wrap_table(
            _make_snipe_row("111", "5001", status="WON", include_mobile_block=False),
        )

        with caplog.at_level("WARNING"):
            with patch.object(client, "_get_home_page", return_value=html):
                snipes = client.list_snipes()

        assert snipes[0]["status"] == ""
        assert snipes[0]["status_mirror"] == ""
        assert "no Status (main) row near edititemid_111" in caplog.text

    def test_parse_status_mirror_na_when_no_mirror_snipe(self):
        """BUI-589: literal vocabulary captured from a live, read-only fetch of
        the real Gixen main page (2026-07-31, 32 live snipes). One snipe (no
        mirror bid configured) showed a new literal for `Status (mirror)`:
        "N/A" — every other snipe's mirror status mirrored its `SCHEDULED`
        main status. This locks in that real value; it must parse as a plain
        string, not get coerced to "" or None.

        The finished-state vocabulary that capture could not reach (no snipe
        on the page had ended yet) was captured on 2026-08-02 and is fixtured
        in `test_parse_ended_snipe_vocabulary_from_live_capture` below."""
        client = _client()
        client.session_id = "99887766"

        html = _wrap_table(
            _make_snipe_row("111", "5001", status="SCHEDULED",
                             status_mirror="N/A"),
        )

        with patch.object(client, "_get_home_page", return_value=html):
            snipes = client.list_snipes()

        assert snipes[0]["status"] == "SCHEDULED"
        assert snipes[0]["status_mirror"] == "N/A"

    def test_parse_ended_snipe_vocabulary_from_live_capture(self):
        """BUI-589: the finished-snipe vocabulary, captured read-only from the
        real Gixen main page on 2026-08-02 once three auctions had actually
        ended (item ids 137544111777, 137544114146, 147456544560 — 2 won,
        1 lost). Until this capture the parser had coverage for the
        *scheduled* vocabulary only, and the ticket's stop condition
        (correctly) forbade guessing the rest.

        The literals, verbatim from the mobile block:

            Time to end: ENDED   Status (main): WON                      mirror: WON
            Time to end: ENDED   Status (main): BID UNDER ASKING PRICE   mirror: N/A

        Two things worth locking in beyond the strings themselves:

        * A finished snipe still renders a full row with its edit form and
          hidden inputs intact — it is parsed by the same path as a live one,
          not a separate "completed" layout. Gixen keeps it on the page until
          an explicit purge.
        * `Status (main)` for the loss is the **bare** "BID UNDER ASKING
          PRICE". `Status (mirror)` is where Gixen appends an explanatory
          suffix ("BID UNDER ASKING PRICE: EBAY BID INCREMENT RULE NOT MET",
          seen on 30 historical rows in the live `bids` table) — main did not
          carry one. That matters because `_map_terminal_status` does an
          exact-key lookup on the *main* status, which a suffixed value would
          miss.
        """
        client = _client()
        client.session_id = "99887766"

        html = _wrap_table(
            _make_snipe_row("137544111777", "133727891", max_bid="30.00",
                            current_bid="15.05 USD", time_to_end="ENDED",
                            status="WON", status_mirror="WON"),
            _make_snipe_row("147456544560", "133727895", max_bid="15.00",
                            current_bid="15.05 USD", time_to_end="ENDED",
                            status="BID UNDER ASKING PRICE",
                            status_mirror="N/A"),
        )

        with patch.object(client, "_get_home_page", return_value=html):
            snipes = client.list_snipes()

        by_id = {s["item_id"]: s for s in snipes}

        won = by_id["137544111777"]
        assert won["time_to_end"] == "ENDED"
        assert won["status"] == "WON"
        assert won["status_mirror"] == "WON"
        # The ended row's other fields must survive too — a finished snipe is
        # where winning_bid gets read from.
        assert won["current_bid"] == "15.05 USD"

        lost = by_id["147456544560"]
        assert lost["time_to_end"] == "ENDED"
        assert lost["status"] == "BID UNDER ASKING PRICE"
        assert lost["status_mirror"] == "N/A"

    def test_parse_status_main_strips_trailing_newline(self):
        """BUI-589: the live page renders the WON status cell as
        `<td>WON\\n</td>` — a trailing newline inside the cell, captured
        verbatim on 2026-08-02. The `[^<]+` capture takes the newline with
        it, so the `.strip()` at gixen_client.py:1120 is load-bearing, not
        defensive tidiness.

        Which consumers it actually protects, since they differ:

        * `cli.py`'s purge dry-run count tests `s["status"] in
          GIXEN_RAW_TERMINAL_STATUSES` (cli.py:1054) — exact membership, no
          re-normalization of its own. "WON\\n" misses, and a completed snipe
          goes uncounted. This one breaks.
        * `_map_terminal_status` re-applies `.upper().strip()` before its
          dict lookup, and `record_win_prep.filter_ended_won` uses a
          substring test — both survive an unstripped value. They are not
          the reason this strip exists.

        A fixture that rendered the value with no surrounding whitespace —
        the obvious thing to write from a guess — would pass whether or not
        the strip existed, which is exactly the false confidence this ticket
        set out to avoid."""
        client = _client()
        client.session_id = "99887766"

        html = _wrap_table(
            _make_snipe_row("137544111777", "133727891", time_to_end="ENDED",
                            status="WON\n", status_mirror="WON"),
        )

        with patch.object(client, "_get_home_page", return_value=html):
            snipes = client.list_snipes()

        assert snipes[0]["status"] == "WON"

    def test_captured_ended_statuses_all_map_to_terminal(self):
        """BUI-589's third acceptance criterion: check whether any downstream
        consumer string-matches on status values that don't exist — and,
        symmetrically, whether a value that DOES exist goes unmatched.

        Every `Status (main)` literal observed on a finished snipe in the
        2026-08-02 capture must resolve through `GIXEN_TERMINAL_MAP`, the
        single vocabulary `server/main.py` (live classification) and
        `cli.py` (purge dry-run count) both consume since BUI-595. A literal
        that parses fine but maps to nothing would silently fall through to
        the generic ENDED branch and lean on the eBay fallback."""
        from gixen_client import GIXEN_TERMINAL_MAP, GIXEN_RAW_TERMINAL_STATUSES

        captured_main_statuses = {"WON": "WON", "BID UNDER ASKING PRICE": "LOST"}

        for literal, expected in captured_main_statuses.items():
            assert GIXEN_TERMINAL_MAP.get(literal.upper().strip()) == expected
            assert literal in GIXEN_RAW_TERMINAL_STATUSES

        # "SCHEDULED" is the live vocabulary and must stay OUT of the terminal
        # map — mapping it would tombstone every active snipe.
        assert "SCHEDULED" not in GIXEN_TERMINAL_MAP

    def test_unparseable_row_yields_empty_not_neighbour_values(self):
        """A row whose shape we don't recognize must fail loudly (empty), never
        silently borrow the next snipe's bid — the defect class behind BUI-580.
        """
        client = _client()
        client.session_id = "99887766"

        broken = _make_snipe_row("111", "5001", current_bid="1.00 USD")
        # Drop the detail row's leading cell entirely: an unmatched shape.
        broken = broken.replace("<td></td>\n<td>1 h, 2 m, 3 s</td>", "")
        html = _wrap_table(broken,
                           _make_snipe_row("222", "5002",
                                           current_bid="999.00 USD"))

        with patch.object(client, "_get_home_page", return_value=html):
            snipes = client.list_snipes()

        by_id = {s["item_id"]: s for s in snipes}
        assert by_id["111"]["current_bid"] == ""
        assert by_id["111"]["time_to_end"] == ""
        assert by_id["222"]["current_bid"] == "999.00 USD"

    def test_parse_multiple_snipes(self):
        client = _client()
        client.session_id = "99887766"

        html = _wrap_table(
            _make_snipe_row("111", "5001", max_bid="10"),
            _make_snipe_row("222", "5002", max_bid="20"),
            _make_snipe_row("333", "5003", max_bid="30"),
        )

        with patch.object(client, "_get_home_page", return_value=html):
            snipes = client.list_snipes()

        assert len(snipes) == 3
        assert [s["item_id"] for s in snipes] == ["111", "222", "333"]
        assert [s["max_bid"] for s in snipes] == ["10", "20", "30"]

    def test_parse_empty_list(self):
        client = _client()
        client.session_id = "99887766"

        html = _wrap_table()  # No rows

        with patch.object(client, "_get_home_page", return_value=html):
            snipes = client.list_snipes()

        assert snipes == []

    def test_parse_error_no_table(self):
        client = _client()
        client.session_id = "99887766"

        html = "<html><body>Maintenance in progress</body></html>"

        # BUI-115: a missing table now triggers one re-login + retry. Mock the
        # re-login so it succeeds but the retried fetch still has no table — the
        # bounded retry is exhausted and the parse error surfaces.
        with patch.object(client, "_get_home_page", return_value=html):
            with patch.object(client, "login", return_value="99887766"):
                with pytest.raises(GixenParseError, match="Could not find snipe table"):
                    client.list_snipes()

    def test_parse_error_non_numeric_bid(self):
        client = _client()
        client.session_id = "99887766"

        html = _wrap_table(
            _make_snipe_row("111", "5001", max_bid="abc")
        )

        with patch.object(client, "_get_home_page", return_value=html):
            with pytest.raises(GixenParseError, match="Non-numeric max bid"):
                client.list_snipes()


# ---------------------------------------------------------------------------
# Add snipe
# ---------------------------------------------------------------------------

class TestAddSnipe:
    def test_add_success(self):
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0  # disable throttle for test speed

        with patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post, \
             patch.object(client, "list_snipes", return_value=[{"item_id": "444555666", "dbidid": "5001"}]):
            result = client.add_snipe("444555666", Decimal("15.00"))

        assert result is True
        data = mock_post.call_args[0][0]
        assert data["newitemid"] == "444555666"
        assert data["newmaxbid"] == "15.00"
        assert data["newbidoffset"] == "6"
        assert data["newsnipegroup"] == "0"
        assert data["username"] == "testuser"

    def test_add_with_options(self):
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0

        with patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post, \
             patch.object(client, "list_snipes", return_value=[{"item_id": "444", "dbidid": "5001"}]):
            client.add_snipe("444", Decimal("5"), bid_offset=3, snipe_group=2)

        data = mock_post.call_args[0][0]
        assert data["newbidoffset"] == "3"
        assert data["newsnipegroup"] == "2"

    def test_add_item_not_found(self):
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0

        with patch.object(client, "_post_home", side_effect=GixenItemError(299, "The specified item Id was not found.")):
            with pytest.raises(GixenItemError) as exc_info:
                client.add_snipe("999", Decimal("1.00"))
            assert exc_info.value.code == 299

    def test_add_duplicate(self):
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0

        with patch.object(client, "_post_home", side_effect=GixenItemError(202, "ITEM ALREADY PRESENT")):
            with pytest.raises(GixenItemError) as exc_info:
                client.add_snipe("111", Decimal("5"))
            assert exc_info.value.code == 202

    def test_add_silent_failure_retries_then_succeeds(self):
        """Gixen accepts the POST but drops the snipe. First verify fails,
        retry POST + verify succeeds, no exception raised."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0
        client._add_retry_backoff = 0  # skip sleep in test

        # list_snipes: first verify (empty -> absent), second verify after retry (present)
        list_calls = [[], [{"item_id": "777", "dbidid": "5099"}]]

        with patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post, \
             patch.object(client, "list_snipes", side_effect=list_calls):
            result = client.add_snipe("777", Decimal("10.00"))

        assert result is True
        # Two POSTs: original + retry
        assert mock_post.call_count == 2

    def test_add_silent_failure_persists_raises(self):
        """Snipe absent after both initial and retry verify -> raises GixenAddNotConfirmedError."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0
        client._add_retry_backoff = 0

        with patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post, \
             patch.object(client, "list_snipes", return_value=[]):
            with pytest.raises(GixenAddNotConfirmedError) as exc_info:
                client.add_snipe("888", Decimal("12.00"))

        assert "888" in str(exc_info.value)
        # Initial POST + one retry POST
        assert mock_post.call_count == 2

    def test_add_not_confirmed_error_is_gixen_error(self):
        assert issubclass(GixenAddNotConfirmedError, GixenError)

    def test_add_handles_202_duplicate_on_retry_as_success(self):
        """Race: first POST landed but list_snipes verify missed it. Retry
        POST raises GixenItemError(202) (already present). We re-check the
        list and find the item — return True instead of bubbling the 202."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0
        client._add_retry_backoff = 0

        # POST 1 succeeds, POST 2 raises 202 (item already present).
        post_calls = ["<html>OK</html>", GixenItemError(202, "ITEM ALREADY PRESENT")]
        # list_snipes: first verify empty (missed it), retry list shows item.
        list_calls = [[], [{"item_id": "777", "dbidid": "5099"}]]

        def post_side_effect(*args, **kwargs):
            result = post_calls.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        with patch.object(client, "_post_home", side_effect=post_side_effect), \
             patch.object(client, "list_snipes", side_effect=list_calls):
            result = client.add_snipe("777", Decimal("10.00"))

        assert result is True

    def test_add_raises_add_not_confirmed_when_list_snipes_parse_fails(self):
        """If list_snipes raises GixenParseError between POST and verify,
        treat as unconfirmed and raise GixenAddNotConfirmedError immediately
        rather than double-POSTing."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0
        client._add_retry_backoff = 0

        with patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post, \
             patch.object(client, "list_snipes", side_effect=GixenParseError("HTML drift")):
            with pytest.raises(GixenAddNotConfirmedError):
                client.add_snipe("999", Decimal("10.00"))

        # Critical: only one POST. We must NOT retry when verify failed —
        # that's the double-POST risk the safety guard exists to prevent.
        assert mock_post.call_count == 1

    def test_add_raises_add_not_confirmed_when_list_snipes_http_fails(self):
        """Network error on verify: treat as unconfirmed, no double-POST."""
        import requests as _req
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0
        client._add_retry_backoff = 0

        with patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post, \
             patch.object(client, "list_snipes", side_effect=_req.HTTPError("502")):
            with pytest.raises(GixenAddNotConfirmedError):
                client.add_snipe("999", Decimal("10.00"))
        assert mock_post.call_count == 1

    def test_post_home_throttles_consecutive_posts(self):
        """Two _post_home calls in quick succession sleep to enforce minimum gap."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 1.5

        sleep_calls: list = []

        def fake_sleep(seconds):
            sleep_calls.append(seconds)

        # monotonic returns: first call captures last_post_at after POST 1,
        # second call computes elapsed at start of POST 2, then captures last_post_at.
        monotonic_values = iter([0.0, 0.1, 0.1])

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.text = "<html>OK</html>"
        ok_resp.raise_for_status = MagicMock()
        client.session.post = MagicMock(return_value=ok_resp)

        with patch("gixen_client.time.sleep", side_effect=fake_sleep), \
             patch("gixen_client.time.monotonic", side_effect=lambda: next(monotonic_values)):
            client._post_home({"a": "1"})
            client._post_home({"b": "2"})

        # Elapsed = 0.1 - 0.0 = 0.1, remaining = 1.5 - 0.1 = 1.4
        assert sleep_calls, "Expected at least one throttle sleep"
        assert any(s >= 1.0 for s in sleep_calls), (
            f"Expected a throttle sleep >= 1.0s but got {sleep_calls}"
        )

    def test_post_home_throttle_shared_across_instances_for_same_user(self):
        """Two GixenClient instances sharing a username (e.g. _api_client +
        _sync_client) must serialize against Gixen's account rate limit, not
        each maintain its own throttle clock."""
        c1 = GixenClient(username="testuser", password="x")
        c2 = GixenClient(username="testuser", password="x")
        c1.session_id = "99887766"
        c2.session_id = "99887766"
        c1._min_post_gap = 1.5
        c2._min_post_gap = 1.5

        sleeps: list = []

        def fake_sleep(seconds):
            sleeps.append(seconds)

        # c1 posts at t=0; c2 posts at t=0.1 — should sleep for the gap.
        monotonic_values = iter([0.0, 0.1, 0.1])

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.text = "<html>OK</html>"
        ok_resp.raise_for_status = MagicMock()
        c1.session.post = MagicMock(return_value=ok_resp)
        c2.session.post = MagicMock(return_value=ok_resp)

        with patch("gixen_client.time.sleep", side_effect=fake_sleep), \
             patch("gixen_client.time.monotonic", side_effect=lambda: next(monotonic_values)):
            c1._post_home({"a": "1"})
            c2._post_home({"b": "2"})

        assert sleeps, (
            "expected c2's _post_home to throttle off c1's post; throttle "
            "state must be account-level not instance-level"
        )

    def test_post_home_throttle_cleared_after_login(self):
        """Login already takes seconds (HTTP round trip); the recursion path
        in _post_home (500 → relogin → retry) should not double-sleep on top
        of that. Verify the throttle clock is cleared by login()."""
        client = _client()
        client._min_post_gap = 1.5

        # Seed a recent post timestamp so the next throttle check would fire.
        with patch("gixen_client.time.monotonic", return_value=100.0):
            client._last_post_at = 100.0

        # Login resp returns valid session HTML.
        login_resp = MagicMock()
        login_resp.text = LOGIN_REDIRECT_HTML
        client.session.post = MagicMock(return_value=login_resp)

        client.login()
        assert client._last_post_at is None, (
            "login() must clear _last_post_at so a subsequent _post_home "
            "doesn't stack throttle on top of login latency"
        )

    def test_post_home_no_throttle_when_gap_exceeded(self):
        """If enough time has passed since last POST, no throttle sleep occurs."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 1.5

        sleep_calls: list = []

        def fake_sleep(seconds):
            sleep_calls.append(seconds)

        monotonic_values = iter([0.0, 10.0, 10.0])

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.text = "<html>OK</html>"
        ok_resp.raise_for_status = MagicMock()
        client.session.post = MagicMock(return_value=ok_resp)

        with patch("gixen_client.time.sleep", side_effect=fake_sleep), \
             patch("gixen_client.time.monotonic", side_effect=lambda: next(monotonic_values)):
            client._post_home({"a": "1"})
            client._post_home({"b": "2"})

        assert sleep_calls == [], f"Expected no sleeps but got {sleep_calls}"


# ---------------------------------------------------------------------------
# Modify snipe
# ---------------------------------------------------------------------------

class TestModifySnipe:
    def test_modify_success(self):
        client = _client()
        client.session_id = "99887766"

        # BUI-115: modify re-lists AFTER the POST to confirm the change landed.
        # First list (dbidid lookup) shows the old bid; second (verify) shows new.
        old = [{"item_id": "111", "dbidid": "5001", "max_bid": "10"}]
        new = [{"item_id": "111", "dbidid": "5001", "max_bid": "20.00"}]

        with patch.object(client, "list_snipes", side_effect=[old, new]):
            with patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post:
                result = client.modify_snipe("111", Decimal("20.00"))

        assert result is True
        data = mock_post.call_args[0][0]
        assert data["newitemid"] == "111"
        assert data["newmaxbid"] == "20.00"
        assert data["dbidid"] == "5001"
        assert data["ismodified"] == "1"

    def test_modify_item_not_found(self):
        client = _client()
        client.session_id = "99887766"

        with patch.object(client, "list_snipes", return_value=[]):
            with pytest.raises(GixenSnipeNotFoundError, match="111"):
                client.modify_snipe("111", Decimal("20"))

    def test_modify_format_tolerant_confirmation(self):
        """Gixen may echo 40 as 40.00 (or vice versa) — confirmation compares
        as Decimal, so a formatting difference is not a false silent-drop."""
        client = _client()
        client.session_id = "99887766"
        old = [{"item_id": "111", "dbidid": "5001", "max_bid": "10"}]
        verify = [{"item_id": "111", "dbidid": "5001", "max_bid": "40"}]  # no decimals

        with patch.object(client, "list_snipes", side_effect=[old, verify]):
            with patch.object(client, "_post_home", return_value="<html>OK</html>"):
                assert client.modify_snipe("111", Decimal("40.00")) is True

    def test_max_bid_matches_tolerates_formatting(self):
        # currency suffix, trailing zeros, whitespace all compare equal
        assert GixenClient._max_bid_matches("40.00 USD", Decimal("40.00")) is True
        assert GixenClient._max_bid_matches("40", Decimal("40.00")) is True
        assert GixenClient._max_bid_matches(" 40.00 ", Decimal("40")) is True
        # genuine mismatches and junk compare unequal (never a false-positive)
        assert GixenClient._max_bid_matches("41.00", Decimal("40.00")) is False
        assert GixenClient._max_bid_matches("", Decimal("40")) is False
        assert GixenClient._max_bid_matches(None, Decimal("40")) is False

    def test_modify_confirm_with_usd_suffix(self):
        """Gixen echoing the bid with a ' USD' suffix still confirms (no false
        silent-drop that would 503 a modify that actually landed)."""
        client = _client()
        client.session_id = "99887766"
        old = [{"item_id": "111", "dbidid": "5001", "max_bid": "10"}]
        verify = [{"item_id": "111", "dbidid": "5001", "max_bid": "40.00 USD"}]
        with patch.object(client, "list_snipes", side_effect=[old, verify]):
            with patch.object(client, "_post_home", return_value="<html>OK</html>"):
                assert client.modify_snipe("111", Decimal("40.00")) is True

    def test_modify_silent_drop_retries_then_succeeds(self):
        client = _client()
        client.session_id = "99887766"
        old = [{"item_id": "111", "dbidid": "5001", "max_bid": "10"}]
        still_old = [{"item_id": "111", "dbidid": "5001", "max_bid": "10"}]
        new = [{"item_id": "111", "dbidid": "5001", "max_bid": "20.00"}]

        with patch("gixen_client.time.sleep"):
            with patch.object(client, "list_snipes", side_effect=[old, still_old, new]):
                with patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post:
                    assert client.modify_snipe("111", Decimal("20.00")) is True
        # POST issued twice: original + one retry after the unconfirmed first attempt
        assert mock_post.call_count == 2

    def test_modify_never_confirms_raises(self):
        client = _client()
        client.session_id = "99887766"
        old = [{"item_id": "111", "dbidid": "5001", "max_bid": "10"}]

        with patch("gixen_client.time.sleep"):
            # dbidid lookup, then verify x2 both still showing the old value
            with patch.object(client, "list_snipes", side_effect=[old, old, old]):
                with patch.object(client, "_post_home", return_value="<html>OK</html>"):
                    with pytest.raises(GixenModifyNotConfirmedError):
                        client.modify_snipe("111", Decimal("20.00"))

    def test_modify_snipe_vanishes_after_post_raises(self):
        client = _client()
        client.session_id = "99887766"
        old = [{"item_id": "111", "dbidid": "5001", "max_bid": "10"}]
        gone = []  # snipe absent from the post-POST list

        with patch("gixen_client.time.sleep"):
            with patch.object(client, "list_snipes", side_effect=[old, gone, gone]):
                with patch.object(client, "_post_home", return_value="<html>OK</html>"):
                    with pytest.raises(GixenModifyNotConfirmedError):
                        client.modify_snipe("111", Decimal("20.00"))


# ---------------------------------------------------------------------------
# Remove snipe
# ---------------------------------------------------------------------------

class TestRemoveSnipe:
    def test_remove_success(self):
        client = _client()
        client.session_id = "99887766"

        snipes = [{"item_id": "111", "dbidid": "5001"}]

        # First call returns the snipe list; second call (post-delete verification) returns empty.
        with patch.object(client, "list_snipes", side_effect=[snipes, []]):
            with patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post:
                result = client.remove_snipe("111")

        assert result is True
        data = mock_post.call_args[0][0]
        assert data["delete_5001"] == "Delete"

    def test_remove_item_not_found(self):
        client = _client()
        client.session_id = "99887766"

        with patch.object(client, "list_snipes", return_value=[]):
            with pytest.raises(GixenSnipeNotFoundError, match="999"):
                client.remove_snipe("999")


# ---------------------------------------------------------------------------
# Purge
# ---------------------------------------------------------------------------

class TestPurge:
    def test_purge_success(self):
        client = _client()
        client.session_id = "99887766"

        with patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post:
            result = client.purge_completed()

        assert result is True
        data = mock_post.call_args[0][0]
        assert data["purgecompleted"] == "1"
        assert data["gixenlinkcontinue"] == "1"


# ---------------------------------------------------------------------------
# Session expiration
# ---------------------------------------------------------------------------

class TestSessionExpiration:
    def test_auto_relogin_on_expired_session(self):
        client = _client()
        client.session_id = "old_session"

        expired_resp = MagicMock()
        expired_resp.status_code = 200  # 200 OK with a login-page body
        expired_resp.text = LOGIN_FAILED_HTML  # looks like login form
        expired_resp.raise_for_status = MagicMock()

        fresh_html = _wrap_table(_make_snipe_row("111", "5001"))
        fresh_resp = MagicMock()
        fresh_resp.status_code = 200
        fresh_resp.text = fresh_html
        fresh_resp.raise_for_status = MagicMock()

        # First GET returns expired session, second returns fresh page
        client.session.get = MagicMock(side_effect=[expired_resp, fresh_resp])

        login_resp = MagicMock()
        login_resp.text = LOGIN_REDIRECT_HTML
        client.session.post = MagicMock(return_value=login_resp)

        snipes = client.list_snipes()
        assert len(snipes) == 1
        assert client.session_id == "99887766"

    def test_auto_relogin_on_invalidated_session_id(self):
        # Regression: when Gixen invalidates the session_id server-side, the
        # response is the homepage with a "Could not log you in. (33)"
        # wrong-alert div — no <form name="signin">. Without explicit
        # detection, the parser raises GixenParseError and re-login never
        # fires, leaving the persistent client wedged. Observed in production:
        # 145+ consecutive _sync_loop failures and PATCH /api/bids returning
        # 503.
        client = _client()
        client.session_id = "dead_session"

        invalidated_html = (
            '<html><body>'
            '<div class="wrong-alert">'
            'Password is not a match. Could not log you in. (33)'
            '</div>'
            '</body></html>'
        )
        invalidated_resp = MagicMock()
        invalidated_resp.status_code = 200  # 200 OK with a "could not log you in" body
        invalidated_resp.text = invalidated_html
        invalidated_resp.raise_for_status = MagicMock()

        fresh_resp = MagicMock()
        fresh_resp.status_code = 200
        fresh_resp.text = _wrap_table(_make_snipe_row("222", "5002"))
        fresh_resp.raise_for_status = MagicMock()

        client.session.get = MagicMock(side_effect=[invalidated_resp, fresh_resp])

        login_resp = MagicMock()
        login_resp.text = LOGIN_REDIRECT_HTML
        client.session.post = MagicMock(return_value=login_resp)

        snipes = client.list_snipes()
        assert len(snipes) == 1
        assert client.session_id == "99887766"

    def test_relogin_fails_raises_error(self):
        client = _client()
        client.session_id = "old_session"

        expired_resp = MagicMock()
        expired_resp.status_code = 200
        expired_resp.text = LOGIN_FAILED_HTML
        expired_resp.raise_for_status = MagicMock()

        # Both GETs return expired
        client.session.get = MagicMock(return_value=expired_resp)

        # Login also fails
        login_fail_resp = MagicMock()
        login_fail_resp.text = LOGIN_FAILED_HTML
        client.session.post = MagicMock(return_value=login_fail_resp)

        with pytest.raises((GixenLoginError, GixenSessionExpiredError)):
            client.list_snipes()


# ---------------------------------------------------------------------------
# Error detection from HTML
# ---------------------------------------------------------------------------

class TestErrorDetection:
    def test_item_error_in_html(self):
        html = (
            '<html><body>'
            '<b><font color="red">Error (299): \'The specified item Id was not found.\'</font></b>'
            '</body></html>'
        )
        with pytest.raises(GixenItemError) as exc_info:
            GixenClient._check_html_error(html)
        assert exc_info.value.code == 299

    def test_duplicate_error(self):
        html = '<font color="red">Error (202): \'Item already present\'</font>'
        with pytest.raises(GixenItemError) as exc_info:
            GixenClient._check_html_error(html)
        assert exc_info.value.code == 202

    def test_suspended_account(self):
        html = '<font color="red">Error (115): \'Account suspended\'</font>'
        with pytest.raises(GixenLoginError, match="suspended"):
            GixenClient._check_html_error(html)

    def test_no_error(self):
        html = "<html><body>Normal page</body></html>"
        GixenClient._check_html_error(html)  # Should not raise


# ---------------------------------------------------------------------------
# Exception hierarchy
# ---------------------------------------------------------------------------

class TestExceptionHierarchy:
    def test_all_inherit_from_gixen_error(self):
        assert issubclass(GixenLoginError, GixenError)
        assert issubclass(GixenSessionExpiredError, GixenError)
        assert issubclass(GixenItemError, GixenError)
        assert issubclass(GixenSnipeNotFoundError, GixenError)
        assert issubclass(GixenParseError, GixenError)
        assert issubclass(GixenAddNotConfirmedError, GixenError)

    def test_item_error_has_code(self):
        err = GixenItemError(299, "Not found")
        assert err.code == 299
        assert err.message == "Not found"
        assert "299" in str(err)

    def test_gixen_error_str_redacts_sessionid(self):
        """BUI-558: the base class redacts sessionid=<digits> out of str(),
        so every subclass gets the protection without repeating the regex."""
        err = GixenError("failed at ?sessionid=127104536873641522 during POST")
        assert "127104536873641522" not in str(err)
        assert "sessionid=REDACTED" in str(err)

    def test_connection_error_redacts_sessionid_from_embedded_url(self):
        """The realistic path: GixenConnectionError wraps a URL (via
        _connection_error/_home_url) that carries a live session id."""
        err = GixenConnectionError(
            "Could not reach Gixen at "
            "https://www.gixen.com/main/home_2.php?sessionid=999888777: "
            "connection refused."
        )
        assert "999888777" not in str(err)
        assert "sessionid=REDACTED" in str(err)

    def test_gixen_error_str_redaction_does_not_break_args_or_repr(self):
        """Overriding __str__ must not touch .args, chaining, or repr() —
        those still carry the raw message; only the rendered string output
        is redacted."""
        raw = "boom at sessionid=123456"
        err = GixenError(raw)
        assert err.args == (raw,)
        assert "sessionid=REDACTED" in str(err)
        # repr() uses args, not __str__ — unaffected by the override.
        assert "sessionid=123456" in repr(err)

        # Exception chaining (`raise ... from e`) survives untouched.
        try:
            try:
                raise err
            except GixenError as e:
                raise RuntimeError("wrapped") from e
        except RuntimeError as outer:
            assert outer.__cause__ is err
            assert "sessionid=REDACTED" in str(outer.__cause__)

    def test_gixen_error_str_does_not_recurse(self):
        """A pathological message with no sessionid still renders once,
        proving __str__ isn't calling itself."""
        err = GixenError("plain message, no secrets here")
        assert str(err) == "plain message, no secrets here"


# ---------------------------------------------------------------------------
# CLI: add duplicate detection
# ---------------------------------------------------------------------------

class TestCliAddDuplicate:
    def test_add_warns_on_existing_snipe(self):
        from cli import cli

        runner = CliRunner()
        existing_snipes = [{"item_id": "111222333", "max_bid": "465", "dbidid": "5001"}]

        with patch("cli._make_client") as mock_make, \
             patch("cli._server_url", return_value=None):
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = existing_snipes
            mock_make.return_value = mock_client

            result = runner.invoke(cli, ["add", "111222333", "440"])

        assert result.exit_code == 1
        assert "already exists" in result.output
        assert "465" in result.output
        assert "edit" in result.output
        mock_client.add_snipe.assert_not_called()

    def test_add_succeeds_when_no_duplicate(self):
        from cli import cli

        runner = CliRunner()

        with patch("cli._make_client") as mock_make, \
             patch("cli._record_add") as mock_record, \
             patch("cli._server_url", return_value=None):
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = []
            mock_make.return_value = mock_client

            result = runner.invoke(cli, ["add", "444555666", "15.00"])

        assert result.exit_code == 0
        assert "Added snipe" in result.output
        mock_client.add_snipe.assert_called_once()
        mock_record.assert_called_once_with("444555666")


# ---------------------------------------------------------------------------
# CLI: server-mode add created-vs-updated signal (BUI-67)
# ---------------------------------------------------------------------------

class TestCliServerAddCreatedFlag:
    def test_records_add_and_says_added_on_create(self):
        from cli import cli

        runner = CliRunner()
        with patch("cli._server_url", return_value="http://srv"), \
             patch("cli._server_request",
                   return_value={"item_id": "444", "max_bid": 20.0, "created": True}), \
             patch("cli._record_add") as mock_record:
            result = runner.invoke(cli, ["add", "444", "20.00"])

        assert result.exit_code == 0, result.output
        assert "Added snipe" in result.output
        mock_record.assert_called_once_with("444")

    def test_skips_record_and_says_updated_on_in_place_update(self):
        from cli import cli

        runner = CliRunner()
        with patch("cli._server_url", return_value="http://srv"), \
             patch("cli._server_request",
                   return_value={"item_id": "444", "max_bid": 20.0, "created": False}), \
             patch("cli._record_add") as mock_record:
            result = runner.invoke(cli, ["add", "444", "20.00"])

        assert result.exit_code == 0, result.output
        assert "updated existing snipe" in result.output.lower()
        # A re-add (in-place update) must NOT reset the add-history timestamp.
        mock_record.assert_not_called()

    def test_updated_and_linked_on_in_place_update(self):
        from cli import cli

        runner = CliRunner()

        def fake_request(method, path, **kwargs):
            if path == "/api/bids":
                return {"item_id": "444", "max_bid": 10.0, "created": False}
            return {}  # link-fmv ok

        with patch("cli._server_url", return_value="http://srv"), \
             patch("cli._server_request", side_effect=fake_request), \
             patch("cli._record_add") as mock_record:
            result = runner.invoke(
                cli, ["add", "444", "10.00", "--comic-id", "187", "--grade", "5.0"]
            )

        assert result.exit_code == 0, result.output
        assert "Updated existing snipe + linked" in result.output  # not "Added + linked"
        mock_record.assert_not_called()

    def test_updated_but_link_failed_warns(self):
        from cli import cli

        runner = CliRunner()

        def fake_request(method, path, **kwargs):
            if path == "/api/bids":
                return {"item_id": "444", "max_bid": 10.0, "created": False}
            raise SystemExit(1)  # link-fmv fails

        with patch("cli._server_url", return_value="http://srv"), \
             patch("cli._server_request", side_effect=fake_request), \
             patch("cli._record_add"):
            result = runner.invoke(
                cli, ["add", "444", "10.00", "--comic-id", "187", "--grade", "5.0"]
            )

        assert "Snipe updated but FMV link failed" in result.output


# ---------------------------------------------------------------------------
# CLI: add --comic-id / --catalog-id link-fmv routing (server mode)
# ---------------------------------------------------------------------------

class TestCliAddLinkFmv:
    def test_comic_id_sends_comic_id_in_link_body(self):
        from cli import cli

        runner = CliRunner()
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append((method, path, kwargs.get("json")))
            return {}

        with patch("cli._server_url", return_value="http://srv"), \
             patch("cli._server_request", side_effect=fake_request), \
             patch("cli._record_add"):
            result = runner.invoke(
                cli, ["add", "444", "10.00", "--comic-id", "187", "--grade", "5.0"]
            )

        assert result.exit_code == 0, result.output
        link_calls = [c for c in calls if c[1].endswith("/link-fmv")]
        assert len(link_calls) == 1
        assert link_calls[0] == ("post", "/api/bids/444/link-fmv",
                                 {"comic_id": 187, "grade": 5.0})
        assert "✅ Added + linked" in result.output

    def test_catalog_id_still_sends_locg_id(self):
        from cli import cli

        runner = CliRunner()
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append((method, path, kwargs.get("json")))
            return {}

        with patch("cli._server_url", return_value="http://srv"), \
             patch("cli._server_request", side_effect=fake_request), \
             patch("cli._record_add"):
            result = runner.invoke(
                cli, ["add", "444", "10.00", "--catalog-id", "9001", "--grade", "8.5"]
            )

        assert result.exit_code == 0, result.output
        link_calls = [c for c in calls if c[1].endswith("/link-fmv")]
        assert len(link_calls) == 1
        assert link_calls[0] == ("post", "/api/bids/444/link-fmv",
                                 {"locg_id": 9001, "grade": 8.5})
        assert "✅ Added + linked" in result.output

    def test_comic_id_takes_precedence_over_catalog_id(self):
        from cli import cli

        runner = CliRunner()
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append((method, path, kwargs.get("json")))
            return {}

        with patch("cli._server_url", return_value="http://srv"), \
             patch("cli._server_request", side_effect=fake_request), \
             patch("cli._record_add"):
            result = runner.invoke(cli, [
                "add", "444", "10.00",
                "--comic-id", "187",
                "--catalog-id", "9001",
                "--grade", "5.0",
            ])

        assert result.exit_code == 0, result.output
        link_calls = [c for c in calls if c[1].endswith("/link-fmv")]
        assert len(link_calls) == 1
        assert link_calls[0] == ("post", "/api/bids/444/link-fmv",
                                 {"comic_id": 187, "grade": 5.0})
        assert "ignoring --catalog-id" in result.output
        assert "9001" in result.output

    def test_no_link_call_when_grade_missing(self):
        from cli import cli

        runner = CliRunner()
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append((method, path, kwargs.get("json")))
            return {}

        with patch("cli._server_url", return_value="http://srv"), \
             patch("cli._server_request", side_effect=fake_request), \
             patch("cli._record_add"):
            result = runner.invoke(
                cli, ["add", "444", "10.00", "--comic-id", "187"]
            )

        assert result.exit_code == 0, result.output
        assert not any(c[1].endswith("/link-fmv") for c in calls)
        assert "Added snipe" in result.output

    def test_help_disambiguates_flags(self):
        from cli import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["add", "--help"])

        assert result.exit_code == 0
        assert "--comic-id" in result.output
        assert "--catalog-id" in result.output
        assert "locg_id" in result.output
        assert "comics.id" in result.output


# ---------------------------------------------------------------------------
# CLI: list --json
# ---------------------------------------------------------------------------

class TestCliListJson:
    def test_list_json_output(self):
        from cli import cli

        runner = CliRunner()
        snipes = [
            {"item_id": "111", "max_bid": "10", "title": "Widget",
             "current_bid": "5.00 USD", "time_to_end": "1 h", "status": "SCHEDULED"},
        ]

        # Pin _server_url so the test is hermetic w.r.t. an ambient
        # COMICS_SERVER_URL/GIXEN_SERVER_URL — otherwise the BUI-220 deprecation
        # warning (stderr) mixes into CliRunner's captured output and breaks the
        # JSON parse.
        with patch("cli._make_client") as mock_make, \
             patch("cli._server_url", return_value="http://localhost:8080"), \
             patch("cli._server_request", return_value=snipes):
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_make.return_value = mock_client

            result = runner.invoke(cli, ["list", "--json"])

        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert len(parsed) == 1
        assert parsed[0]["item_id"] == "111"

    def test_list_json_empty(self):
        from cli import cli

        runner = CliRunner()

        with patch("cli._make_client") as mock_make, \
             patch("cli._server_url", return_value="http://localhost:8080"), \
             patch("cli._server_request", return_value=[]):
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = []
            mock_make.return_value = mock_client

            result = runner.invoke(cli, ["list", "--json"])

        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert parsed == []


# ---------------------------------------------------------------------------
# CLI: list --added-since
# ---------------------------------------------------------------------------

class TestCliListAddedSince:
    def test_filters_by_add_history(self):
        from cli import cli
        from datetime import datetime, timezone

        runner = CliRunner()
        now = datetime.now(timezone.utc).timestamp()
        history = {"111": now, "222": now - 7200}  # 222 added 2 hours ago

        snipes = [
            {"item_id": "111", "max_bid": "10", "time_to_end": "1 h"},
            {"item_id": "222", "max_bid": "20", "time_to_end": "2 h"},
            {"item_id": "333", "max_bid": "30", "time_to_end": "3 h"},
        ]

        with patch("cli._make_client") as mock_make, \
             patch("cli._load_add_history", return_value=history), \
             patch("cli._server_request", return_value=snipes):
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_make.return_value = mock_client

            # Only show items added since 1 hour ago
            since = datetime.fromtimestamp(now - 3600, tz=timezone.utc)
            since_str = since.strftime("%Y-%m-%dT%H:%M:%S")
            result = runner.invoke(cli, ["list", "--json", "--added-since", since_str])

        assert result.exit_code == 0
        parsed = json.loads(result.output)
        assert len(parsed) == 1
        assert parsed[0]["item_id"] == "111"

    def test_added_since_no_matches_shows_empty(self):
        from cli import cli
        from datetime import datetime, timezone

        runner = CliRunner()
        now = datetime.now(timezone.utc).timestamp()
        # All adds are old
        history = {"111": now - 7200}

        snipes = [
            {"item_id": "111", "max_bid": "10", "time_to_end": "1 h"},
        ]

        with patch("cli._make_client") as mock_make, \
             patch("cli._server_request", return_value=snipes), \
             patch("cli._load_add_history", return_value=history):
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_make.return_value = mock_client

            since = datetime.fromtimestamp(now - 3600, tz=timezone.utc)
            since_str = since.strftime("%Y-%m-%dT%H:%M:%S")
            result = runner.invoke(cli, ["list", "--added-since", since_str])

        assert result.exit_code == 0
        assert "No snipes found" in result.output


# ---------------------------------------------------------------------------
# CLI: _server_request_result (BUI-360 — real implementation, mocked at the
# `requests` boundary rather than replaced wholesale, unlike every add-batch
# test elsewhere which patches this function directly)
# ---------------------------------------------------------------------------

class TestServerRequestResult:
    def test_sets_a_default_timeout(self):
        from cli import _server_request_result
        fake_resp = MagicMock()
        fake_resp.json.return_value = {"ok": True}
        with patch("cli._server_url", return_value="http://srv"), \
             patch("requests.get", return_value=fake_resp) as mock_get:
            ok, data, err = _server_request_result("get", "/health")

        assert ok is True
        assert data == {"ok": True}
        # BUI-697: raised 15 -> 60. 15s sat below the CLI→server→Gixen chain's
        # worst case and fired while writes were still in flight.
        assert mock_get.call_args.kwargs["timeout"] == 60

    def test_timeout_returns_the_indeterminate_marker(self):
        """BUI-697: the seam between cli.py and add_batch.py. Every add_batch
        test hand-rolls this tuple, so this is the one place that proves a
        real `requests.Timeout` actually produces the structured marker
        add_batch branches on — a `data=None` here would silently downgrade
        every timed-out row back to FAILED."""
        from cli import _server_request_result
        with patch("cli._server_url", return_value="http://srv"), \
             patch("requests.post", side_effect=requests.Timeout("read timed out")):
            ok, data, err = _server_request_result("post", "/api/bids", json={})

        assert ok is False
        assert data == {"indeterminate": True, "reason": "timeout"}
        assert "may still have committed" in err

    def test_connection_error_is_not_marked_indeterminate(self):
        """The marker is scoped to timeouts on purpose — a refused connection
        is a determinate "did not land"."""
        from cli import _server_request_result
        with patch("cli._server_url", return_value="http://srv"), \
             patch("requests.post", side_effect=requests.ConnectionError("refused")):
            ok, data, err = _server_request_result("post", "/api/bids", json={})

        assert ok is False
        assert data is None

    def test_explicit_timeout_kwarg_is_not_overridden(self):
        from cli import _server_request_result
        fake_resp = MagicMock()
        fake_resp.json.return_value = {}
        with patch("cli._server_url", return_value="http://srv"), \
             patch("requests.get", return_value=fake_resp) as mock_get:
            _server_request_result("get", "/health", timeout=5)

        assert mock_get.call_args.kwargs["timeout"] == 5

    def test_malformed_json_200_response_is_a_clean_failure_not_a_crash(self):
        """BUI-360 hardening: a 2xx response with a non-JSON body must
        degrade to (False, None, <message>) like any other server failure —
        not raise ValueError/JSONDecodeError up through a batch loop."""
        from cli import _server_request_result
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.side_effect = ValueError("Expecting value: line 1 column 1")
        with patch("cli._server_url", return_value="http://srv"), \
             patch("requests.get", return_value=fake_resp):
            ok, data, err = _server_request_result("get", "/health")

        assert ok is False
        assert data is None
        assert "not valid JSON" in err
        assert "200" in err


# ---------------------------------------------------------------------------
# CLI: add history helpers
# ---------------------------------------------------------------------------

class TestAddHistory:
    def test_load_missing_file(self, tmp_path):
        from cli import _load_add_history
        with patch("cli.HISTORY_FILE", tmp_path / "nonexistent.json"):
            assert _load_add_history() == {}

    def test_load_corrupt_file(self, tmp_path):
        from cli import _load_add_history
        bad_file = tmp_path / "bad.json"
        bad_file.write_text("not json{{{")
        with patch("cli.HISTORY_FILE", bad_file):
            assert _load_add_history() == {}

    def test_record_and_load_roundtrip(self, tmp_path):
        from cli import _record_add, _load_add_history
        hist_file = tmp_path / "history.json"
        with patch("cli.HISTORY_FILE", hist_file):
            _record_add("111")
            _record_add("222")
            history = _load_add_history()

        assert "111" in history
        assert "222" in history
        assert isinstance(history["111"], float)
        assert history["222"] >= history["111"]

    def test_record_adds_bulk_writes_once(self, tmp_path):
        """add-batch's bulk recorder (BUI-360) — one read-modify-write for
        the whole list, same net effect as calling _record_add per item_id."""
        from cli import _record_adds, _load_add_history
        hist_file = tmp_path / "history.json"
        with patch("cli.HISTORY_FILE", hist_file):
            _record_adds(["111", "222"])
            history = _load_add_history()

        assert set(history) == {"111", "222"}
        assert isinstance(history["111"], float)

    def test_record_adds_empty_list_is_a_noop(self, tmp_path):
        """An empty list must not even touch the history file (no
        read-modify-write for a batch that created nothing new)."""
        from cli import _record_adds
        hist_file = tmp_path / "history.json"
        with patch("cli.HISTORY_FILE", hist_file):
            _record_adds([])
        assert not hist_file.exists()


# ---------------------------------------------------------------------------
# find_sibling_cleanup_targets
# ---------------------------------------------------------------------------

def _snipe(item_id, status="SCHEDULED", group="0", title=""):
    """Build a minimal snipe dict for cleanup-target tests."""
    return {
        "item_id": item_id,
        "status": status,
        "snipe_group": group,
        "title": title,
    }


class TestFindSiblingCleanupTargets:
    def test_empty_input(self):
        assert find_sibling_cleanup_targets([]) == []

    def test_no_groups_even_with_won(self):
        # WON snipe in group "0" — group "0" is "no group" and is ignored.
        snipes = [
            _snipe("111", status="WON", group="0"),
            _snipe("222", status="SCHEDULED", group="0"),
        ]
        assert find_sibling_cleanup_targets(snipes) == []

    def test_won_with_two_scheduled_siblings(self):
        snipes = [
            _snipe("111", status="WON", group="1"),
            _snipe("222", status="SCHEDULED", group="1"),
            _snipe("333", status="SCHEDULED", group="1"),
        ]
        result = find_sibling_cleanup_targets(snipes)
        assert [s["item_id"] for s in result] == ["222", "333"]

    def test_won_with_mixed_non_won_siblings(self):
        snipes = [
            _snipe("111", status="WON", group="1"),
            _snipe("222", status="LOST", group="1"),
            _snipe("333", status="SCHEDULED", group="1"),
        ]
        result = find_sibling_cleanup_targets(snipes)
        assert [s["item_id"] for s in result] == ["222", "333"]

    def test_group_without_a_winner_is_left_alone(self):
        snipes = [
            _snipe("111", status="SCHEDULED", group="2"),
            _snipe("222", status="SCHEDULED", group="2"),
        ]
        assert find_sibling_cleanup_targets(snipes) == []

    def test_only_winning_groups_siblings_returned(self):
        snipes = [
            _snipe("111", status="WON", group="1"),
            _snipe("222", status="SCHEDULED", group="1"),
            _snipe("333", status="SCHEDULED", group="2"),  # group 2 has no win
            _snipe("444", status="SCHEDULED", group="2"),
        ]
        result = find_sibling_cleanup_targets(snipes)
        assert [s["item_id"] for s in result] == ["222"]

    def test_two_groups_each_with_a_win(self):
        snipes = [
            _snipe("111", status="WON", group="1"),
            _snipe("222", status="SCHEDULED", group="1"),
            _snipe("333", status="WON", group="2"),
            _snipe("444", status="SCHEDULED", group="2"),
        ]
        result = find_sibling_cleanup_targets(snipes)
        # Input order is preserved.
        assert [s["item_id"] for s in result] == ["222", "444"]

    def test_two_wins_in_same_group_neither_is_a_target(self):
        snipes = [
            _snipe("111", status="WON", group="1"),
            _snipe("222", status="WON", group="1"),
            _snipe("333", status="SCHEDULED", group="1"),
        ]
        result = find_sibling_cleanup_targets(snipes)
        assert [s["item_id"] for s in result] == ["333"]

    def test_input_order_is_preserved(self):
        snipes = [
            _snipe("999", status="SCHEDULED", group="1"),
            _snipe("111", status="WON", group="1"),
            _snipe("555", status="LOST", group="1"),
        ]
        result = find_sibling_cleanup_targets(snipes)
        assert [s["item_id"] for s in result] == ["999", "555"]

    def test_empty_string_group_is_not_a_won_group(self):
        """BUI-383 audit: an empty-string group (an empty value attr in
        Gixen's HTML) must not register as a won group — these targets get
        REMOVED from Gixen, so two ''-group snipes are not siblings."""
        snipes = [
            _snipe("111", status="WON", group=""),
            _snipe("222", status="SCHEDULED", group=""),
        ]
        assert find_sibling_cleanup_targets(snipes) == []

    def test_none_group_is_not_a_won_group(self):
        """BUI-383: a parse miss now arrives as None ('unknown') — never
        treated as a group, in either the winner or the sibling position."""
        snipes = [
            _snipe("111", status="WON", group=None),
            _snipe("222", status="SCHEDULED", group=None),
            # And an unknown-group snipe is never matched into a REAL won group.
            _snipe("333", status="WON", group="2"),
            _snipe("444", status="SCHEDULED", group=None),
        ]
        assert find_sibling_cleanup_targets(snipes) == []

    def test_unparseable_group_is_not_a_won_group(self):
        """A scrape quirk like 'N/A' is not a group claim."""
        snipes = [
            _snipe("111", status="WON", group="N/A"),
            _snipe("222", status="SCHEDULED", group="N/A"),
        ]
        assert find_sibling_cleanup_targets(snipes) == []

    def test_group_numbers_are_normalized_for_matching(self):
        """'01' and '1' are the same group number."""
        snipes = [
            _snipe("111", status="WON", group="01"),
            _snipe("222", status="SCHEDULED", group="1"),
        ]
        result = find_sibling_cleanup_targets(snipes)
        assert [s["item_id"] for s in result] == ["222"]


class TestCanonicalSnipeGroup:
    """BUI-383: the group-canonicalizer behind find_sibling_cleanup_targets."""

    def test_none_blank_zero_and_nonnumeric_are_not_groups(self):
        from gixen_client import _canonical_snipe_group
        for v in (None, "", "   ", "0", "00", "N/A", "abc", "1.5", "-1"):
            assert _canonical_snipe_group(v) is None, v

    def test_positive_numbers_canonicalize(self):
        from gixen_client import _canonical_snipe_group
        assert _canonical_snipe_group("1") == "1"
        assert _canonical_snipe_group("01") == "1"   # normalized
        assert _canonical_snipe_group(" 3 ") == "3"  # stripped
        assert _canonical_snipe_group(7) == "7"      # int input


# ---------------------------------------------------------------------------
# CLI: purge with sibling cleanup
# ---------------------------------------------------------------------------

class TestCliPurge:
    def test_no_siblings_preserves_original_behavior(self):
        from cli import cli

        runner = CliRunner()
        snipes = [
            _snipe("111", status="WON", group="0"),
            _snipe("222", status="SCHEDULED", group="0"),
        ]

        with patch("cli._make_client") as mock_make, \
             patch("cli._server_url", return_value=None):
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_make.return_value = mock_client

            result = runner.invoke(cli, ["purge"])

        assert result.exit_code == 0
        assert result.output == "Purged completed snipes\n"
        mock_client.purge_completed.assert_called_once()
        mock_client.remove_snipe.assert_not_called()

    def test_siblings_with_no_prompt_aborts(self):
        from cli import cli

        runner = CliRunner()
        snipes = [
            _snipe("111", status="WON", group="1"),
            _snipe("222", status="SCHEDULED", group="1"),
        ]

        with patch("cli._make_client") as mock_make, \
             patch("cli._server_url", return_value=None):
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_make.return_value = mock_client

            # Answer "n" to the prompt
            result = runner.invoke(cli, ["purge"], input="n\n")

        assert result.exit_code == 0
        assert "Aborted" in result.output
        mock_client.purge_completed.assert_not_called()
        mock_client.remove_snipe.assert_not_called()

    def test_siblings_with_yes_skips_prompt_and_removes(self):
        from cli import cli

        runner = CliRunner()
        snipes = [
            _snipe("111", status="WON", group="1"),
            _snipe("222", status="SCHEDULED", group="1"),
            _snipe("333", status="SCHEDULED", group="1"),
        ]

        with patch("cli._make_client") as mock_make, \
             patch("cli._server_url", return_value=None):
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_make.return_value = mock_client

            result = runner.invoke(cli, ["purge", "--yes"])

        assert result.exit_code == 0
        mock_client.purge_completed.assert_called_once()
        removed_ids = [
            call.args[0] for call in mock_client.remove_snipe.call_args_list
        ]
        assert removed_ids == ["222", "333"]
        assert "Purged completed snipes" in result.output
        assert "Removed 2 sibling snipe(s)" in result.output

    def test_dry_run_does_nothing(self):
        from cli import cli

        runner = CliRunner()
        snipes = [
            _snipe("111", status="WON", group="1", title="ASM #300 CGC 9.8"),
            _snipe("222", status="SCHEDULED", group="1", title="ASM #300 raw"),
        ]

        with patch("cli._make_client") as mock_make, \
             patch("cli._server_url", return_value=None):
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_make.return_value = mock_client

            result = runner.invoke(cli, ["purge", "--dry-run"])

        assert result.exit_code == 0
        assert "Dry run" in result.output
        # Sibling is mentioned in the planned-removal listing
        assert "222" in result.output
        assert "ASM #300 raw" in result.output
        mock_client.purge_completed.assert_not_called()
        mock_client.remove_snipe.assert_not_called()

    def test_dry_run_with_no_siblings(self):
        from cli import cli

        runner = CliRunner()
        snipes = [_snipe("111", status="WON", group="0")]

        with patch("cli._make_client") as mock_make, \
             patch("cli._server_url", return_value=None):
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_make.return_value = mock_client

            result = runner.invoke(cli, ["purge", "--dry-run"])

        assert result.exit_code == 0
        assert "Would purge" in result.output
        mock_client.purge_completed.assert_not_called()
        mock_client.remove_snipe.assert_not_called()

    def test_dry_run_completed_count_includes_outbid_and_bid_under_asking(self):
        """BUI-595: the dry-run completed count must match the same raw
        terminal-status vocabulary as server/main.py's _GIXEN_TERMINAL_MAP —
        not a re-listed 4-status tuple that drifts from it. OUTBID and BID
        UNDER ASKING PRICE are real Gixen statuses for a lost auction and
        must be counted alongside WON/LOST/FAILED/ENDED."""
        from cli import cli

        runner = CliRunner()
        snipes = [
            # Triggers the sibling-cleanup branch (this test's dry-run
            # message only computes completed_count on that branch).
            _snipe("111", status="WON", group="1"),
            _snipe("222", status="SCHEDULED", group="1"),
            # Terminal, but NOT in the old 4-status tuple.
            _snipe("333", status="OUTBID", group="0"),
            _snipe("444", status="BID UNDER ASKING PRICE", group="0"),
        ]

        with patch("cli._make_client") as mock_make, \
             patch("cli._server_url", return_value=None):
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_make.return_value = mock_client

            result = runner.invoke(cli, ["purge", "--dry-run"])

        assert result.exit_code == 0
        # 111 (WON), 333 (OUTBID), 444 (BID UNDER ASKING PRICE) == 3.
        # Before the fix this echoed 1 (only WON counted).
        assert "This will purge 3 completed snipe(s)" in result.output
        mock_client.purge_completed.assert_not_called()
        mock_client.remove_snipe.assert_not_called()

    def test_remove_failure_continues_and_exits_nonzero(self):
        from cli import cli

        runner = CliRunner()
        snipes = [
            _snipe("111", status="WON", group="1"),
            _snipe("222", status="SCHEDULED", group="1"),
            _snipe("333", status="SCHEDULED", group="1"),
        ]

        def remove_side_effect(item_id):
            if item_id == "222":
                raise GixenError("network blew up")
            return True

        with patch("cli._make_client") as mock_make, \
             patch("cli._server_url", return_value=None):
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_client.remove_snipe.side_effect = remove_side_effect
            mock_make.return_value = mock_client

            result = runner.invoke(cli, ["purge", "--yes"])

        assert result.exit_code == 1
        # Both removals were attempted despite the first one failing.
        attempted_ids = [
            call.args[0] for call in mock_client.remove_snipe.call_args_list
        ]
        assert attempted_ids == ["222", "333"]
        assert "failed to remove 222" in result.output
        # The successful one is reported.
        assert "Removed 1 sibling snipe(s)" in result.output


# ---------------------------------------------------------------------------
# CLI: list shows snipe_group column
# ---------------------------------------------------------------------------

class TestCliListShowsGroup:
    def test_format_group_blank_for_zero_or_missing(self):
        from cli import _format_group
        assert _format_group("0") == ""
        assert _format_group("") == ""
        assert _format_group("1") == "1"
        assert _format_group("10") == "10"
        # BUI-383: a scrape miss now arrives as None (was "0"); the list
        # display must render it blank, not crash.
        assert _format_group(None) == ""

    def test_active_list_shows_group_column(self):
        from cli import cli

        runner = CliRunner()
        snipes = [
            {
                "item_id": "111",
                "title": "ASM #300 CGC 9.8",
                "current_bid": "5.00 USD",
                "max_bid": "75.00",
                "snipe_group": "1",
                "time_to_end": "2 h",
                "status": "SCHEDULED",
            },
            {
                "item_id": "222",
                "title": "Random other thing",
                "current_bid": "1.00 USD",
                "max_bid": "10.00",
                "snipe_group": "0",
                "time_to_end": "5 h",
                "status": "SCHEDULED",
            },
        ]

        with patch("cli._make_client") as mock_make, \
             patch("cli._server_request", return_value=snipes):
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_make.return_value = mock_client

            result = runner.invoke(cli, ["list"])

        assert result.exit_code == 0
        assert "Grp" in result.output
        # Grouped item shows its group; ungrouped item leaves the column blank.
        lines = result.output.splitlines()
        line_111 = next(l for l in lines if "111" in l and "ASM" in l)
        line_222 = next(l for l in lines if "222" in l and "Random" in l)
        # The "1" appears only in the Grp column for the grouped item.
        assert " 1 " in line_111
        # For the ungrouped item, between the max bid and time-left there are
        # only spaces where the group column lives.
        assert " 0 " not in line_222


# ---------------------------------------------------------------------------
# CLI: group command
# ---------------------------------------------------------------------------

class TestCliGroup:
    def test_assigns_group_preserving_bid_and_offset(self):
        from cli import cli

        runner = CliRunner()
        snipes = [
            {
                "item_id": "111",
                "max_bid": "75.00",
                "bid_offset": "4",
                "snipe_group": "0",
            },
            {
                "item_id": "222",
                "max_bid": "60.00",
                "bid_offset": "6",
                "snipe_group": "0",
            },
        ]

        with patch("cli._make_client") as mock_make:
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_make.return_value = mock_client

            result = runner.invoke(cli, ["group", "1", "111", "222"])

        assert result.exit_code == 0
        # Two modify_snipe calls, each preserving the original bid + offset
        # and assigning the new group.
        calls = mock_client.modify_snipe.call_args_list
        assert len(calls) == 2

        # Call 1: item 111 keeps max_bid 75 and offset 4
        args, kwargs = calls[0]
        assert args[0] == "111"
        assert args[1] == Decimal("75.00")
        assert kwargs == {"bid_offset": 4, "snipe_group": 1}

        # Call 2: item 222 keeps max_bid 60 and offset 6
        args, kwargs = calls[1]
        assert args[0] == "222"
        assert args[1] == Decimal("60.00")
        assert kwargs == {"bid_offset": 6, "snipe_group": 1}

        assert "Updated 2 of 2" in result.output

    def test_ungroup_with_zero(self):
        from cli import cli

        runner = CliRunner()
        snipes = [
            {
                "item_id": "111",
                "max_bid": "10",
                "bid_offset": "6",
                "snipe_group": "1",
            }
        ]

        with patch("cli._make_client") as mock_make:
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_make.return_value = mock_client

            result = runner.invoke(cli, ["group", "0", "111"])

        assert result.exit_code == 0
        kwargs = mock_client.modify_snipe.call_args.kwargs
        assert kwargs["snipe_group"] == 0

    def test_rejects_out_of_range_group(self):
        from cli import cli

        runner = CliRunner()

        with patch("cli._make_client") as mock_make:
            mock_make.return_value = MagicMock()
            result = runner.invoke(cli, ["group", "11", "111"])

        assert result.exit_code != 0
        # Click renders IntRange errors with the range in the message.
        assert "11" in result.output

    def test_aborts_when_any_item_id_missing(self):
        from cli import cli

        runner = CliRunner()
        snipes = [
            {
                "item_id": "111",
                "max_bid": "10",
                "bid_offset": "6",
                "snipe_group": "0",
            }
        ]

        with patch("cli._make_client") as mock_make:
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_make.return_value = mock_client

            result = runner.invoke(cli, ["group", "1", "111", "999"])

        assert result.exit_code == 1
        assert "999" in result.output
        # No modifications attempted when validation fails.
        mock_client.modify_snipe.assert_not_called()

    def test_per_item_failure_continues_and_exits_nonzero(self):
        from cli import cli

        runner = CliRunner()
        snipes = [
            {
                "item_id": "111",
                "max_bid": "10",
                "bid_offset": "6",
                "snipe_group": "0",
            },
            {
                "item_id": "222",
                "max_bid": "20",
                "bid_offset": "6",
                "snipe_group": "0",
            },
        ]

        def modify_side_effect(item_id, *_, **__):
            if item_id == "111":
                raise GixenError("network blew up")
            return True

        with patch("cli._make_client") as mock_make:
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_client.modify_snipe.side_effect = modify_side_effect
            mock_make.return_value = mock_client

            result = runner.invoke(cli, ["group", "1", "111", "222"])

        assert result.exit_code == 1
        # Both attempted despite the first failing.
        attempted = [c.args[0] for c in mock_client.modify_snipe.call_args_list]
        assert attempted == ["111", "222"]
        assert "Updated 1 of 2" in result.output

    def test_uses_direct_gixen_when_no_server_url_configured(self, monkeypatch):
        """BUI-710 kept the direct-Gixen branch as the fallback. With no
        COMICS_SERVER_URL (conftest clears it), nothing may touch the server."""
        from cli import cli

        monkeypatch.delenv("COMICS_SERVER_URL", raising=False)
        runner = CliRunner()
        snipes = [{"item_id": "111", "max_bid": "10", "bid_offset": "6",
                   "snipe_group": "0"}]

        with patch("cli._make_client") as mock_make, \
                patch("cli._server_request") as mock_req, \
                patch("cli._server_request_result") as mock_req_result:
            mock_client = MagicMock()
            mock_client.list_snipes.return_value = snipes
            mock_make.return_value = mock_client
            result = runner.invoke(cli, ["group", "1", "111"])

        assert result.exit_code == 0
        mock_client.modify_snipe.assert_called_once()
        mock_req.assert_not_called()
        mock_req_result.assert_not_called()


# ---------------------------------------------------------------------------
# BUI-710: CLI `group` in server mode — one PATCH per item through the same
# retrying, policy-checked write `edit` uses, carrying NO max_bid.
# ---------------------------------------------------------------------------

def _snipe_row(item_id, *, max_bid=50.0, snipe_group=0, status="PENDING"):
    return {"item_id": item_id, "max_bid": max_bid,
            "snipe_group": snipe_group, "status": status}


class TestCliGroupServerMode:
    def _run(self, monkeypatch, args, *, snipes, patch_results):
        from cli import cli

        monkeypatch.setenv("COMICS_SERVER_URL", "http://localhost:8080")
        runner = CliRunner()
        with patch("cli._make_client") as mock_make, \
                patch("cli._server_request", return_value=snipes) as mock_get, \
                patch("cli._server_request_result",
                      side_effect=patch_results) as mock_patch:
            result = runner.invoke(cli, args)
        return result, mock_make, mock_get, mock_patch

    def test_patches_each_item_with_no_max_bid_in_the_body(self, monkeypatch):
        """The whole real-money argument for routing `group` through a cap
        endpoint: the request carries no bid amount, so it cannot carry a
        wrong one. If this assertion ever has to be relaxed, re-read BUI-710."""
        result, mock_make, _, mock_patch = self._run(
            monkeypatch, ["group", "3", "111", "222"],
            snipes=[_snipe_row("111", max_bid=75.0),
                    _snipe_row("222", max_bid=60.0)],
            patch_results=[
                (True, {"item_id": "111", "max_bid": 75.0, "snipe_group": 3}, None),
                (True, {"item_id": "222", "max_bid": 60.0, "snipe_group": 3}, None),
            ],
        )
        assert result.exit_code == 0
        assert mock_patch.call_count == 2
        for call, iid in zip(mock_patch.call_args_list, ["111", "222"]):
            assert call.args[0] == "patch"
            assert call.args[1] == f"/api/bids/{iid}"
            assert call.kwargs["json"] == {"snipe_group": 3, "source": "cli"}
            assert "max_bid" not in call.kwargs["json"]
        # Server mode never opens a direct Gixen session.
        mock_make.assert_not_called()
        assert "Updated 2 of 2" in result.output

    def test_reads_api_snipes_for_the_freshness_mirror_not_api_bids(self, monkeypatch):
        """GET /api/snipes (not /api/bids) is load-bearing: only it runs
        _ensure_fresh_sync server-side, which re-mirrors each row's max_bid
        from Gixen before the server resolves caps from those rows."""
        _, _, mock_get, _ = self._run(
            monkeypatch, ["group", "1", "111"],
            snipes=[_snipe_row("111")],
            patch_results=[(True, {"max_bid": 50.0, "snipe_group": 1}, None)],
        )
        assert mock_get.call_args.args == ("get", "/api/snipes")

    def test_prints_the_unchanged_cap_per_item(self, monkeypatch):
        """The command promises not to move money; showing the resulting cap
        is what lets an operator verify that rather than trust it."""
        result, _, _, _ = self._run(
            monkeypatch, ["group", "2", "111"],
            snipes=[_snipe_row("111", max_bid=75.0)],
            patch_results=[(True, {"max_bid": 75.0, "snipe_group": 2}, None)],
        )
        assert "111: group -> 2 (max bid unchanged at $75.00)" in result.output

    def test_aborts_before_any_patch_when_an_item_is_not_live(self, monkeypatch):
        """All-or-nothing preflight, matching direct mode: a typo must not
        leave a half-formed group behind."""
        result, _, _, mock_patch = self._run(
            monkeypatch, ["group", "1", "111", "999"],
            snipes=[_snipe_row("111")],
            patch_results=[],
        )
        assert result.exit_code == 1
        assert "999" in result.output
        mock_patch.assert_not_called()

    def test_non_pending_row_counts_as_not_live(self, monkeypatch):
        """The server resolves the cap from the PENDING row only, so a
        terminal row would 422 mid-loop. Refuse up front, with a message that
        names the real problem."""
        result, _, _, mock_patch = self._run(
            monkeypatch, ["group", "1", "111"],
            snipes=[_snipe_row("111", status="WON")],
            patch_results=[],
        )
        assert result.exit_code == 1
        assert "111" in result.output
        mock_patch.assert_not_called()

    def test_per_item_failure_continues_and_exits_nonzero(self, monkeypatch):
        result, _, _, mock_patch = self._run(
            monkeypatch, ["group", "1", "111", "222"],
            snipes=[_snipe_row("111"), _snipe_row("222")],
            patch_results=[
                (False, None, "Server returned 503: gixen down"),
                (True, {"max_bid": 50.0, "snipe_group": 1}, None),
            ],
        )
        assert result.exit_code == 1
        # The second item is still attempted despite the first failing.
        assert [c.args[1] for c in mock_patch.call_args_list] == [
            "/api/bids/111", "/api/bids/222",
        ]
        assert "111: failed" in result.output
        assert "Updated 1 of 2" in result.output

    def test_timeout_is_reported_indeterminate_not_failed(self, monkeypatch):
        """BUI-697's lesson: the CLI stopped waiting; the server did not stop
        working. Reporting a flat failure is what lets an operator re-run
        against a queue that already changed."""
        result, _, _, _ = self._run(
            monkeypatch, ["group", "1", "111"],
            snipes=[_snipe_row("111")],
            patch_results=[(
                False,
                {"indeterminate": True, "reason": "timeout"},
                "Server timed out — the write may still have committed.",
            )],
        )
        assert result.exit_code == 1
        assert "INDETERMINATE" in result.output
        assert "may have landed" in result.output
        assert "Updated 0 of 1" in result.output

    def test_policy_block_renders_the_structured_envelope(self, monkeypatch):
        """`group` has no --ack-policy of its own; the 409 must at least say
        what blocked it (and name the fallback in the docs, not swallow it)."""
        result, _, _, _ = self._run(
            monkeypatch, ["group", "1", "111"],
            snipes=[_snipe_row("111")],
            patch_results=[(
                False,
                {"blocked": True, "message": "Blocked by exposure_ceiling.",
                 "advisories": [{"code": "exposure_ceiling", "message": "over"}]},
                "Server returned 409: ...",
            )],
        )
        assert result.exit_code == 1
        assert "blocked — Blocked by exposure_ceiling." in result.output
        assert "exposure_ceiling" in result.output

    def test_renders_advisories_from_a_successful_patch(self, monkeypatch):
        result, _, _, _ = self._run(
            monkeypatch, ["group", "1", "111"],
            snipes=[_snipe_row("111")],
            patch_results=[(True, {
                "max_bid": 50.0, "snipe_group": 1,
                "advisories": [{"code": "fmv_staleness", "message": "old FMV"}],
            }, None)],
        )
        assert result.exit_code == 0
        assert "fmv_staleness" in result.output

    def test_warns_but_does_not_fail_when_the_echoed_group_differs(self, monkeypatch):
        """BUI-709's Gixen-side confirm is the authority on whether the group
        landed. The read-back row here is not status-filtered, so a mismatch
        warns rather than manufacturing a false failure."""
        result, _, _, _ = self._run(
            monkeypatch, ["group", "5", "111"],
            snipes=[_snipe_row("111")],
            patch_results=[(True, {"max_bid": 50.0, "snipe_group": 2}, None)],
        )
        assert result.exit_code == 0
        assert "warning — server reports group 2, not 5" in result.output
        assert "Updated 1 of 1" in result.output

    def test_ungroup_with_zero_sends_explicit_zero(self, monkeypatch):
        """snipe_group=0 must ride in the body as a real un-group request, not
        be dropped as falsy — the exact bug BUI-392 fixed on the other side."""
        _, _, _, mock_patch = self._run(
            monkeypatch, ["group", "0", "111"],
            snipes=[_snipe_row("111", snipe_group=4)],
            patch_results=[(True, {"max_bid": 50.0, "snipe_group": 0}, None)],
        )
        assert mock_patch.call_args.kwargs["json"]["snipe_group"] == 0


# ---------------------------------------------------------------------------
# CLI thin-client mode tests
# ---------------------------------------------------------------------------

from click.testing import CliRunner
from unittest.mock import MagicMock, patch
from cli import cli as cli_app


def test_cli_add_posts_to_server(monkeypatch):
    """When COMICS_SERVER_URL is set, `add` POSTs to server."""
    monkeypatch.setenv("COMICS_SERVER_URL", "http://localhost:8080")
    monkeypatch.setenv("GIXEN_USERNAME", "u")
    monkeypatch.setenv("GIXEN_PASSWORD", "p")

    runner = CliRunner()
    with runner.isolated_filesystem():
        with patch("cli.requests") as mock_req:
            mock_resp = MagicMock()
            mock_resp.raise_for_status.return_value = None
            mock_resp.json.return_value = {
                "item_id": "123456789", "status": "PENDING", "max_bid": 50.0
            }
            mock_req.post.return_value = mock_resp
            mock_req.get.return_value = mock_resp

            result = runner.invoke(cli_app, ["add", "123456789", "50.00"])
            assert result.exit_code == 0
            assert "Added snipe" in result.output
            mock_req.post.assert_called_once()
            call_url = mock_req.post.call_args[0][0]
            assert "/api/bids" in call_url


def test_cli_add_accepts_deprecated_gixen_server_url(monkeypatch):
    """BUI-220: COMICS_SERVER_URL is canonical, but the deprecated
    GIXEN_SERVER_URL alias must still route to the server (with a one-line
    deprecation warning) when it's the only one set."""
    import cli as cli_mod
    monkeypatch.delenv("COMICS_SERVER_URL", raising=False)
    monkeypatch.setenv("GIXEN_SERVER_URL", "http://localhost:8080")
    monkeypatch.setattr(cli_mod, "_DEPRECATION_WARNED", False)

    runner = CliRunner()
    with runner.isolated_filesystem():
        with patch("cli.requests") as mock_req:
            mock_resp = MagicMock()
            mock_resp.raise_for_status.return_value = None
            mock_resp.json.return_value = {
                "item_id": "123456789", "status": "PENDING", "max_bid": 50.0
            }
            mock_req.post.return_value = mock_resp
            mock_req.get.return_value = mock_resp

            result = runner.invoke(cli_app, ["add", "123456789", "50.00"])
            assert result.exit_code == 0
            assert "Added snipe" in result.output
            assert "deprecated" in result.output.lower()
            mock_req.post.assert_called_once()
            assert "/api/bids" in mock_req.post.call_args[0][0]


def test_cli_server_unreachable_shows_error(monkeypatch):
    """When server is unreachable, add fails with clear message."""
    import requests as req_lib
    monkeypatch.setenv("COMICS_SERVER_URL", "http://localhost:8080")
    monkeypatch.setenv("GIXEN_USERNAME", "u")
    monkeypatch.setenv("GIXEN_PASSWORD", "p")

    runner = CliRunner()
    with runner.isolated_filesystem():
        with patch("cli.requests") as mock_req:
            # Make exception attributes real classes so except clauses work
            mock_req.ConnectionError = req_lib.ConnectionError
            mock_req.HTTPError = req_lib.HTTPError
            mock_req.post.side_effect = req_lib.ConnectionError("refused")
            result = runner.invoke(cli_app, ["add", "123456789", "50.00"])
            assert result.exit_code != 0
            assert "unreachable" in result.output.lower() or "error" in result.output.lower()


def test_cli_edit_patches_server(monkeypatch):
    """When COMICS_SERVER_URL is set, `edit` sends PATCH to /api/bids/{item_id}."""
    monkeypatch.setenv("COMICS_SERVER_URL", "http://localhost:8080")

    runner = CliRunner()
    with patch("cli.requests") as mock_req:
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {"item_id": "123456789", "max_bid": 75.0, "status": "PENDING"}
        mock_req.patch.return_value = mock_resp

        result = runner.invoke(cli_app, ["edit", "123456789", "75.00"])
        assert result.exit_code == 0
        mock_req.patch.assert_called_once()
        call_url = mock_req.patch.call_args[0][0]
        assert "/api/bids/123456789" in call_url


def test_cli_remove_deletes_server(monkeypatch):
    """When COMICS_SERVER_URL is set, `remove` sends DELETE to /api/bids/{item_id}."""
    monkeypatch.setenv("COMICS_SERVER_URL", "http://localhost:8080")

    runner = CliRunner()
    with patch("cli.requests") as mock_req:
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {"item_id": "123456789", "status": "REMOVED"}
        mock_req.delete.return_value = mock_resp

        result = runner.invoke(cli_app, ["remove", "123456789"])
        assert result.exit_code == 0
        mock_req.delete.assert_called_once()
        call_url = mock_req.delete.call_args[0][0]
        assert "/api/bids/123456789" in call_url
        assert "Removed snipe" in result.output


def test_cli_remove_202_reports_pending_not_removed(monkeypatch):
    """BUI-716: a 202 REMOVAL_PENDING (Gixen unreachable, intent persisted)
    must not print the unqualified "Removed snipe" — the Gixen cancel is
    unconfirmed, and claiming completion for an unconfirmed write is the
    BUI-697 honesty failure in the other direction."""
    monkeypatch.setenv("COMICS_SERVER_URL", "http://localhost:8080")

    runner = CliRunner()
    with patch("cli.requests") as mock_req:
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.status_code = 202
        mock_resp.json.return_value = {
            "item_id": "123456789",
            "status": "REMOVAL_PENDING",
            "detail": "Gixen unreachable",
        }
        mock_req.delete.return_value = mock_resp

        result = runner.invoke(cli_app, ["remove", "123456789"])
        assert result.exit_code == 0
        assert "Removal accepted" in result.output
        assert "Removed snipe" not in result.output


def test_cli_purge_posts_to_server(monkeypatch):
    """When COMICS_SERVER_URL is set, `purge` sends POST to /api/purge."""
    monkeypatch.setenv("COMICS_SERVER_URL", "http://localhost:8080")

    runner = CliRunner()
    with patch("cli.requests") as mock_req:
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {"purged_completed": 2, "removed_siblings": 0}
        mock_req.post.return_value = mock_resp

        result = runner.invoke(cli_app, ["purge"])
        assert result.exit_code == 0
        mock_req.post.assert_called_once()
        call_url = mock_req.post.call_args[0][0]
        assert "/api/purge" in call_url


def test_cli_purge_dry_run_server_mode(monkeypatch):
    """purge --dry-run in server mode prints a message and makes no HTTP request."""
    monkeypatch.setenv("COMICS_SERVER_URL", "http://localhost:8080")

    runner = CliRunner()
    with patch("cli.requests") as mock_req:
        result = runner.invoke(cli_app, ["purge", "--dry-run"])
        assert result.exit_code == 0
        assert "would purge" in result.output.lower()
        mock_req.post.assert_not_called()


# ---------------------------------------------------------------------------
# BUI-114: failing-response capture
# ---------------------------------------------------------------------------

from gixen_client import _response_snippet


def test_response_snippet_truncates_to_limit():
    body = "x" * 500
    assert len(_response_snippet(body, limit=200)) == 200


def test_response_snippet_redacts_sessionid():
    body = 'redirect url=home_2.php?sessionid=127104536873641522 next'
    out = _response_snippet(body)
    assert "127104536873641522" not in out
    assert "sessionid=REDACTED" in out


def test_response_snippet_redacts_username():
    body = "Welcome back hsukenooi, your snipes are below"
    out = _response_snippet(body, username="hsukenooi")
    assert "hsukenooi" not in out
    assert "REDACTED_USER" in out


def test_response_snippet_collapses_whitespace_to_one_line():
    body = "line one\n\n   line two\ttabbed"
    out = _response_snippet(body)
    assert "\n" not in out
    assert out == "line one line two tabbed"


def test_response_snippet_handles_empty_and_none():
    assert _response_snippet("") == ""
    assert _response_snippet(None) == ""


def test_parse_snipe_table_logs_body_snippet_when_table_missing(caplog):
    """When Gixen returns a page without the snipe form, the parser logs a
    redacted snippet of the body before raising GixenParseError (BUI-114)."""
    client = GixenClient(username="hsukenooi", password="pw")
    bad_body = (
        "<html><body>Could not log you in. "
        "sessionid=999888777 please retry hsukenooi</body></html>"
    )
    with caplog.at_level("WARNING"):
        with pytest.raises(GixenParseError):
            client._parse_snipe_table(bad_body)
    msg = caplog.text
    assert "snipe table not found" in msg
    # secrets are redacted in the captured snippet
    assert "999888777" not in msg
    assert "hsukenooi" not in msg


# ---------------------------------------------------------------------------
# BUI-115: GET-path session recovery (U1) + parse-failure recovery (U2)
# ---------------------------------------------------------------------------

class TestGetPathRecovery:
    def _login_resp(self):
        r = MagicMock()
        r.text = LOGIN_REDIRECT_HTML  # yields session_id 99887766
        return r

    # ---- U1: HTTP 500 on the GET path -> re-login + retry ----

    def test_get_500_triggers_relogin_and_retry(self):
        client = _client()
        client.session_id = "stale"

        resp500 = MagicMock()
        resp500.status_code = 500
        resp500.text = "<html>500 Internal Server Error</html>"

        table_resp = MagicMock()
        table_resp.status_code = 200
        table_resp.text = _wrap_table(_make_snipe_row("111", "5001"))
        table_resp.raise_for_status = MagicMock()

        client.session.get = MagicMock(side_effect=[resp500, table_resp])
        client.session.post = MagicMock(return_value=self._login_resp())

        snipes = client.list_snipes()
        assert len(snipes) == 1
        assert client.session_id == "99887766"     # session refreshed
        assert client.session.get.call_count == 2   # original + retry
        assert client.session.post.call_count == 1   # exactly one re-login

    def test_get_500_twice_propagates(self):
        client = _client()
        client.session_id = "stale"

        def make_500():
            r = MagicMock()
            r.status_code = 500
            r.text = "<html>500</html>"
            r.raise_for_status = MagicMock(side_effect=requests.HTTPError("HTTP 500"))
            return r

        client.session.get = MagicMock(side_effect=[make_500(), make_500()])
        client.session.post = MagicMock(return_value=self._login_resp())

        with pytest.raises(requests.HTTPError):
            client.list_snipes()
        # original + exactly one retry, then it gives up (no infinite loop)
        assert client.session.get.call_count == 2

    def test_get_500_no_retry_when_flag_false(self):
        client = _client()
        client.session_id = "stale"

        resp500 = MagicMock()
        resp500.status_code = 500
        resp500.text = "<html>500</html>"
        resp500.raise_for_status = MagicMock(side_effect=requests.HTTPError("HTTP 500"))

        client.session.get = MagicMock(return_value=resp500)
        client.session.post = MagicMock(return_value=self._login_resp())

        with pytest.raises(requests.HTTPError):
            client._get_home_page(retry_on_expired=False)
        client.session.post.assert_not_called()  # no re-login attempted

    # ---- U2: 200 non-table body -> re-login + re-fetch once ----

    def _non_table_resp(self):
        # A 200 body that is neither the snipe table nor matched by
        # _is_session_expired (no login form, no wrong-alert).
        r = MagicMock()
        r.status_code = 200
        r.text = "<html><body>Service temporarily unavailable, please retry.</body></html>"
        r.raise_for_status = MagicMock()
        return r

    def _table_resp(self, item_id="222", dbidid="5002"):
        r = MagicMock()
        r.status_code = 200
        r.text = _wrap_table(_make_snipe_row(item_id, dbidid))
        r.raise_for_status = MagicMock()
        return r

    def test_non_table_body_triggers_relogin_and_retry(self):
        client = _client()
        client.session_id = "stale"

        client.session.get = MagicMock(side_effect=[self._non_table_resp(), self._table_resp()])
        client.session.post = MagicMock(return_value=self._login_resp())

        snipes = client.list_snipes()
        assert len(snipes) == 1
        assert client.session_id == "99887766"
        assert client.session.get.call_count == 2
        assert client.session.post.call_count == 1

    def test_non_table_body_twice_raises_parse_error(self):
        client = _client()
        client.session_id = "stale"

        client.session.get = MagicMock(side_effect=[self._non_table_resp(), self._non_table_resp()])
        client.session.post = MagicMock(return_value=self._login_resp())

        with pytest.raises(GixenParseError):
            client.list_snipes()
        assert client.session.get.call_count == 2  # bounded, no loop

    def test_valid_table_first_try_no_relogin(self):
        client = _client()
        client.session_id = "good"

        client.session.get = MagicMock(side_effect=[self._table_resp()])
        client.session.post = MagicMock(return_value=self._login_resp())

        snipes = client.list_snipes()
        assert len(snipes) == 1
        assert client.session.get.call_count == 1   # single fetch on success path
        client.session.post.assert_not_called()

    def test_500_then_non_table_then_table_stays_bounded(self):
        """U1 + U2 compose: a 500, then a non-table 200, then a valid table.
        GETs stay bounded at 3 (one re-fetch per recovery layer). BUI-117: the
        two recovery layers' re-logins now collapse to a single real login —
        the U2 table-missing re-login lands inside the throttle window opened by
        the U1 GET-500 re-login, so it reuses that session instead of
        re-authenticating."""
        client = _client()
        client.session_id = "stale"

        resp500 = MagicMock()
        resp500.status_code = 500
        resp500.text = "<html>500</html>"

        client.session.get = MagicMock(
            side_effect=[resp500, self._non_table_resp(), self._table_resp()]
        )
        client.session.post = MagicMock(return_value=self._login_resp())

        snipes = client.list_snipes()
        assert len(snipes) == 1
        assert client.session.get.call_count == 3
        assert client.session.post.call_count == 1  # BUI-117: re-logins collapse


# ---------------------------------------------------------------------------
# BUI-117: successful-login throttle bounds the per-edit re-login cascade
# ---------------------------------------------------------------------------

class TestLoginThrottle:
    def _login_resp(self):
        r = MagicMock()
        r.text = LOGIN_REDIRECT_HTML  # yields session_id 99887766
        return r

    def test_second_login_within_window_reuses_session(self):
        """A successful login within _login_throttle reuses the session instead
        of re-authenticating (AC: assert the login POST count)."""
        client = _client()
        client.session.post = MagicMock(return_value=self._login_resp())

        sid1 = client.login()
        sid2 = client.login()  # immediate → inside the throttle window

        assert sid1 == sid2 == "99887766"
        assert client.session.post.call_count == 1  # only the first authenticates

    def test_throttle_restores_session_id_nulled_by_recovery_caller(self):
        """The GET-500 / table-missing recovery paths set session_id = None
        before calling login(). When the throttle skips the real login it must
        restore the last good session id, or the next request has no session."""
        client = _client()
        client.session.post = MagicMock(return_value=self._login_resp())

        client.login()             # real login, caches the session
        client.session_id = None   # simulate a recovery caller nulling it
        sid = client.login()       # throttled

        assert sid == "99887766"
        assert client.session_id == "99887766"  # restored, not left None
        assert client.session.post.call_count == 1

    def test_login_outside_window_reauthenticates(self):
        """Past the throttle window a real login fires again — the throttle only
        collapses within-edit bursts, it does not pin a session forever."""
        client = _client()
        client.session.post = MagicMock(return_value=self._login_resp())

        clock = {"t": 100.0}
        with patch("gixen_client.time.monotonic", side_effect=lambda: clock["t"]):
            client.login()                       # records t=100
            clock["t"] = 100.0 + client._login_throttle + 1.0
            client.login()                       # past window → real login

        assert client.session.post.call_count == 2

    def test_repeated_list_relogins_collapse_to_one_login(self):
        """AC #1 mechanism: during a persistent flap every list_snipes GET 500s
        and would force its own re-login. Across three list_snipes attempts (the
        most a single modify_snipe issues) only the first authenticates for real;
        the rest reuse the recent session. The edit still fails (the session is
        genuinely dead) but the login load is bounded to one."""
        client = _client()
        client.session_id = "stale"

        def make_500(*_a, **_k):
            r = MagicMock()
            r.status_code = 500
            r.text = "<html>500</html>"
            r.raise_for_status = MagicMock(side_effect=requests.HTTPError("HTTP 500"))
            return r

        client.session.get = MagicMock(side_effect=make_500)
        client.session.post = MagicMock(return_value=self._login_resp())

        for _ in range(3):
            with pytest.raises(requests.HTTPError):
                client.list_snipes()

        # Without the throttle this would be three logins (one per list_snipes).
        assert client.session.post.call_count == 1


# ---------------------------------------------------------------------------
# BUI-116: cached-dbidid fast path on modify/remove
# ---------------------------------------------------------------------------

class TestCachedDbidid:
    def test_modify_with_dbidid_skips_pre_post_lookup(self):
        client = _client()
        client.session_id = "99887766"
        # Only the post-POST verify should call list_snipes (1 call), not the
        # pre-POST lookup (which would make it 2).
        verify = [{"item_id": "111", "dbidid": "5001", "max_bid": "20.00"}]
        with patch.object(client, "list_snipes", side_effect=[verify]) as mock_list:
            with patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post:
                assert client.modify_snipe("111", Decimal("20.00"), dbidid="5001") is True
        assert mock_list.call_count == 1                 # verify only
        assert mock_post.call_args[0][0]["dbidid"] == "5001"

    def test_modify_without_dbidid_still_lists_first(self):
        client = _client()
        client.session_id = "99887766"
        old = [{"item_id": "111", "dbidid": "5001", "max_bid": "10"}]
        new = [{"item_id": "111", "dbidid": "5001", "max_bid": "20.00"}]
        with patch.object(client, "list_snipes", side_effect=[old, new]) as mock_list:
            with patch.object(client, "_post_home", return_value="<html>OK</html>"):
                assert client.modify_snipe("111", Decimal("20.00")) is True
        assert mock_list.call_count == 2                 # pre-POST lookup + verify

    def test_modify_with_stale_dbidid_raises_not_confirmed(self):
        client = _client()
        client.session_id = "99887766"
        still_old = [{"item_id": "111", "dbidid": "5001", "max_bid": "10"}]
        with patch("gixen_client.time.sleep"):
            with patch.object(client, "list_snipes", side_effect=[still_old, still_old]):
                with patch.object(client, "_post_home", return_value="<html>OK</html>"):
                    with pytest.raises(GixenModifyNotConfirmedError):
                        client.modify_snipe("111", Decimal("20.00"), dbidid="stale")

    def test_remove_with_dbidid_skips_pre_post_lookup(self):
        client = _client()
        client.session_id = "99887766"
        # Post-delete verify list shows the item gone -> success. Only 1 list call.
        with patch.object(client, "list_snipes", side_effect=[[]]) as mock_list:
            with patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post:
                assert client.remove_snipe("111", dbidid="5001") is True
        assert mock_list.call_count == 1
        assert "delete_5001" in mock_post.call_args[0][0]

    def test_remove_with_stale_dbidid_still_present_raises(self):
        client = _client()
        client.session_id = "99887766"
        still_there = [{"item_id": "111", "dbidid": "5001", "max_bid": "10"}]
        with patch.object(client, "list_snipes", side_effect=[still_there]):
            with patch.object(client, "_post_home", return_value="<html>OK</html>"):
                with pytest.raises(GixenError):
                    client.remove_snipe("111", dbidid="stale")


class TestParseListedMaxBid:
    """BUI-555. The consumer writes bids.max_bid, which _sniper_loop fires real
    money from, so the "None means unknown" contract is load-bearing: a value
    we can't read must leave the DB alone, never be coerced to a number."""

    @pytest.mark.parametrize("raw,expected", [
        ("25.00 USD", 25.0),
        ("25", 25.0),
        ("25.00", 25.0),
        ("  40.50  ", 40.5),
        ("1,250.00 USD", 1250.0),   # thousands separator, like _max_bid_matches
        ("$335.00", 335.0),
        (12.5, 12.5),
    ])
    def test_reads_a_real_cap(self, raw, expected):
        assert parse_listed_max_bid(raw) == expected

    @pytest.mark.parametrize("raw", [
        None, "", "   ", "N/A", "-", ".", "USD", "--",
        "0", "0.00", "-5.00",           # never a real cap: parse artifacts
        "1.2.3",                        # unparseable Decimal
    ])
    def test_unknown_or_nonsense_is_none(self, raw):
        assert parse_listed_max_bid(raw) is None

    def test_agrees_with_max_bid_matches_on_formatting_drift(self):
        """The two helpers must not disagree about what the same number is —
        one decides a modify is confirmed, the other decides whether to
        rewrite the DB's cap off the very same scraped cell."""
        for raw in ("40", "40.00", "40.00 USD", " 40.00 "):
            assert GixenClient._max_bid_matches(raw, Decimal("40.00")) is True
            assert parse_listed_max_bid(raw) == 40.0


class TestParseListedSnipeGroup:
    """BUI-709. Same "None means unknown, never coerce to 0" contract as
    `parse_listed_max_bid` above and `server.fallback._parse_snipe_group` —
    duplicated here (not imported) because gixen_client.py carries no
    dependency on server/."""

    @pytest.mark.parametrize("raw,expected", [
        ("0", 0), ("5", 5), (" 5 ", 5), (3, 3), (0, 0),
    ])
    def test_reads_a_real_group(self, raw, expected):
        assert parse_listed_snipe_group(raw) == expected

    @pytest.mark.parametrize("raw", [None, "", "   ", "N/A", "abc"])
    def test_unknown_or_nonsense_is_none(self, raw):
        assert parse_listed_snipe_group(raw) is None


class TestGroupMatches:
    """BUI-709: unit coverage for the comparison `_confirmed()`/
    `_verify_present()` both delegate to."""

    def test_matching_group_is_true(self):
        assert GixenClient._group_matches("5", 5) is True

    def test_different_group_is_false(self):
        assert GixenClient._group_matches("3", 5) is False

    @pytest.mark.parametrize("raw", [None, "", "N/A"])
    def test_unparseable_or_missing_is_none_not_false(self, raw):
        """None (unknown) is a distinct outcome from False (confirmed
        mismatch) — callers must warn-and-pass on None, not raise on it."""
        assert GixenClient._group_matches(raw, 5) is None


# ---------------------------------------------------------------------------
# BUI-700: `newsnipegroup` on every Gixen write path
#
# A bid group is only real once Gixen itself accepts it: _sync_gixen mirrors the
# listed group back onto every PENDING row each cycle (refresh_snipe_group), so
# a local-only group write is erased on the next sync. The one field that
# carries a group to Gixen is the `newsnipegroup` form key — these tests pin it
# on BOTH write verbs, because the open question after the 2026-08-07/08
# home_2.php outage was whether the modify path applied `group` at all.
# ---------------------------------------------------------------------------

class TestNewSnipeGroupOnEveryWritePath:
    def test_add_snipe_posts_newsnipegroup(self):
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0

        with patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post, \
             patch.object(client, "list_snipes",
                          return_value=[{"item_id": "700000001", "dbidid": "5001"}]):
            assert client.add_snipe(
                "700000001", Decimal("42.00"), bid_offset=6, snipe_group=5,
            ) is True

        data = mock_post.call_args[0][0]
        assert data["newsnipegroup"] == "5"
        assert data["newitemid"] == "700000001"
        assert data["newmaxbid"] == "42.00"
        # An add is not a modify: no ismodified flag in the payload.
        assert "ismodified" not in data

    def test_modify_snipe_posts_newsnipegroup(self):
        """The list-lookup modify path (dbidid=None) — what the comics server's
        POST /api/bids upsert of an existing PENDING row uses."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0

        old = [{"item_id": "700000002", "dbidid": "5002", "max_bid": "40.00"}]
        new = [{"item_id": "700000002", "dbidid": "5002", "max_bid": "40.00"}]

        with patch.object(client, "list_snipes", side_effect=[old, new]), \
             patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post:
            assert client.modify_snipe(
                "700000002", Decimal("40.00"), bid_offset=6, snipe_group=5,
            ) is True

        data = mock_post.call_args[0][0]
        assert data["newsnipegroup"] == "5"
        assert data["dbidid"] == "5002"
        assert data["ismodified"] == "1"
        # A pure regroup still re-POSTs the cap — there is no group-only Gixen
        # verb, so every regroup rewrites max_bid to whatever the caller passed.
        assert data["newmaxbid"] == "40.00"

    def test_modify_snipe_posts_newsnipegroup_on_the_cached_dbidid_fast_path(self):
        """The dbidid fast path (the comics server's PATCH /api/bids/{id})
        carries the group too, and skips the pre-POST list_snipes() — one fewer
        home_2.php read than the lookup path above."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0

        verify = [{"item_id": "700000003", "dbidid": "cached-9", "max_bid": "40.00"}]

        with patch.object(client, "list_snipes", side_effect=[verify]) as mock_list, \
             patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post:
            assert client.modify_snipe(
                "700000003", Decimal("40.00"), bid_offset=6, snipe_group=5,
                dbidid="cached-9",
            ) is True

        data = mock_post.call_args[0][0]
        assert data["newsnipegroup"] == "5"
        assert data["dbidid"] == "cached-9"
        # Exactly one list_snipes(): the post-POST confirm, not a pre-POST lookup.
        assert mock_list.call_count == 1

    def test_modify_snipe_zero_group_is_an_explicit_ungroup(self):
        """snipe_group=0 is a positive claim ("ungrouped"), not "unknown" — it
        POSTs newsnipegroup=0 and really does un-group the snipe. This is why a
        re-run of an add-batch row that omits `group` un-groups it:
        add_batch.build_bid_payload always sends snipe_group, defaulting to 0."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0

        old = [{"item_id": "700000004", "dbidid": "5004", "max_bid": "40.00"}]
        new = [{"item_id": "700000004", "dbidid": "5004", "max_bid": "40.00"}]

        with patch.object(client, "list_snipes", side_effect=[old, new]), \
             patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post:
            client.modify_snipe("700000004", Decimal("40.00"), snipe_group=0)

        assert mock_post.call_args[0][0]["newsnipegroup"] == "0"

    def test_a_confirmed_modify_now_proves_the_group_landed(self):
        """BUI-709: modify_snipe's post-POST confirm now compares snipe_group
        too, not just max_bid. A cap-matches-but-group-never-took modify is
        NOT confirmed — it retries once, and when the listed group still
        doesn't match after the retry, raises GixenModifyNotConfirmedError
        instead of reporting success with a lying group."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0

        pre_post_lookup = [{"item_id": "700000006", "dbidid": "5006",
                             "max_bid": "40.00", "snipe_group": "0"}]
        # Cap matches both times; group never takes (stays "0" though 5 was
        # sent) — persists through the one retry this method allows.
        still_ungrouped = [{"item_id": "700000006", "dbidid": "5006",
                             "max_bid": "40.00", "snipe_group": "0"}]

        with patch("gixen_client.time.sleep"), \
             patch.object(client, "list_snipes",
                          side_effect=[pre_post_lookup, still_ungrouped, still_ungrouped]), \
             patch.object(client, "_post_home", return_value="<html>OK</html>") as mock_post:
            with pytest.raises(GixenModifyNotConfirmedError):
                client.modify_snipe("700000006", Decimal("40.00"), snipe_group=5)

        # Initial POST + one retry POST, same shape as the cap-mismatch case.
        assert mock_post.call_count == 2

    def test_modify_snipe_group_mismatch_after_retry_still_raises(self):
        """A DIFFERENT (not just missing) listed group after the retry is
        exactly as unconfirmed as a group that never appeared at all —
        confirms the EM-decided "different parsed group -> NOT confirmed"
        policy isn't limited to the "stayed the same" case."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0

        pre_post_lookup = [{"item_id": "700000007", "dbidid": "5007",
                             "max_bid": "40.00", "snipe_group": "2"}]
        # Sent group=5 both times; Gixen keeps applying some OTHER group (3),
        # never the one we sent.
        wrong_group = [{"item_id": "700000007", "dbidid": "5007",
                         "max_bid": "40.00", "snipe_group": "3"}]

        with patch("gixen_client.time.sleep"), \
             patch.object(client, "list_snipes",
                          side_effect=[pre_post_lookup, wrong_group, wrong_group]), \
             patch.object(client, "_post_home", return_value="<html>OK</html>"):
            with pytest.raises(GixenModifyNotConfirmedError):
                client.modify_snipe("700000007", Decimal("40.00"), snipe_group=5)

    def test_modify_snipe_unparseable_listed_group_confirms_on_cap_alone(self):
        """BUI-709's EM-decided parser-drift carve-out: an unparseable/blank
        listed snipe_group (a BUI-383 regex miss) must not fail every grouped
        modify closed — it warns and confirms on the cap match alone, same as
        the pre-BUI-709 status quo."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0

        pre_post_lookup = [{"item_id": "700000008", "dbidid": "5008",
                             "max_bid": "40.00", "snipe_group": None}]
        confirm = [{"item_id": "700000008", "dbidid": "5008",
                    "max_bid": "40.00", "snipe_group": None}]

        with patch.object(client, "list_snipes",
                          side_effect=[pre_post_lookup, confirm]), \
             patch.object(client, "_post_home", return_value="<html>OK</html>"), \
             patch("gixen_client.logger") as mock_logger:
            assert client.modify_snipe(
                "700000008", Decimal("40.00"), snipe_group=5,
            ) is True

        assert mock_logger.warning.called

    def test_add_snipe_group_mismatch_raises_not_confirmed(self):
        """BUI-709: add_snipe's verify now checks the listed group too when
        the add carried one — an item present but under the WRONG group is
        not a confirmed add, not just "present"."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0
        client._add_retry_backoff = 0

        # Present both times (initial verify + retry verify), but always
        # under group 3 even though we asked for group 5.
        wrong_group = [{"item_id": "700000009", "dbidid": "5009",
                         "snipe_group": "3"}]

        with patch.object(client, "_post_home", return_value="<html>OK</html>"), \
             patch.object(client, "list_snipes",
                          side_effect=[wrong_group, wrong_group]):
            with pytest.raises(GixenAddNotConfirmedError):
                client.add_snipe("700000009", Decimal("10.00"), snipe_group=5)

    def test_add_snipe_group_zero_only_verifies_presence(self):
        """A group=0 add has nothing extra to verify — 0 there means "no
        group requested" for a fresh create, so presence alone still
        confirms it even when the listed group is something else entirely
        (e.g. this item_id was previously grouped and the row simply hasn't
        been re-scraped as ungrouped yet)."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0

        present = [{"item_id": "700000010", "dbidid": "5010",
                    "snipe_group": "7"}]

        with patch.object(client, "_post_home", return_value="<html>OK</html>"), \
             patch.object(client, "list_snipes", return_value=present):
            assert client.add_snipe("700000010", Decimal("10.00"), snipe_group=0) is True

    def test_add_snipe_unparseable_listed_group_confirms_on_presence_alone(self):
        """Same BUI-709 parser-drift carve-out as modify_snipe's: an
        unparseable/missing listed group must not fail every grouped add
        closed — it warns and confirms on presence alone."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0

        present_unparseable_group = [{"item_id": "700000011", "dbidid": "5011",
                                       "snipe_group": "N/A"}]

        with patch.object(client, "_post_home", return_value="<html>OK</html>"), \
             patch.object(client, "list_snipes", return_value=present_unparseable_group), \
             patch("gixen_client.logger") as mock_logger:
            assert client.add_snipe(
                "700000011", Decimal("10.00"), snipe_group=5,
            ) is True

        assert mock_logger.warning.called

    def test_add_snipe_202_retry_arm_applies_group_check(self):
        """BUI-709's named edge case: the 202-RETRY arm (retry POST hits
        ITEM ALREADY PRESENT, then re-verifies) must apply the same group
        check as the ordinary verify path — otherwise a wrong-group add
        sneaks through exactly there. Mirrors
        test_add_handles_202_duplicate_on_retry_as_success's shape, but the
        202-arm's re-verify finds the item under the WRONG group."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0
        client._add_retry_backoff = 0

        # POST 1 succeeds but the snipe doesn't land in the first verify;
        # POST 2 (the retry) raises 202 (item already present) because POST 1
        # actually landed — but under group 3, not the group 5 we sent.
        post_calls = ["<html>OK</html>", GixenItemError(202, "ITEM ALREADY PRESENT")]
        list_calls = [
            [],  # first verify: not yet visible
            [{"item_id": "777", "dbidid": "5099", "snipe_group": "3"}],  # 202-arm re-verify
        ]

        def post_side_effect(*args, **kwargs):
            result = post_calls.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        with patch.object(client, "_post_home", side_effect=post_side_effect), \
             patch.object(client, "list_snipes", side_effect=list_calls):
            with pytest.raises(GixenAddNotConfirmedError):
                client.add_snipe("777", Decimal("10.00"), snipe_group=5)

    def test_a_failed_modify_posts_nothing_and_cannot_carry_a_group(self):
        """The 2026-08-08 outage shape (BUI-700): the pre-POST list_snipes()
        read of home_2.php raises, so no newsnipegroup ever reaches Gixen. The
        group did not "fail to apply" — the write never happened at all."""
        client = _client()
        client.session_id = "99887766"
        client._min_post_gap = 0

        with patch.object(client, "list_snipes",
                          side_effect=GixenConnectionError("curl exit 28: timeout")), \
             patch.object(client, "_post_home") as mock_post:
            with pytest.raises(GixenConnectionError):
                client.modify_snipe("700000005", Decimal("40.00"), snipe_group=5)

        mock_post.assert_not_called()
