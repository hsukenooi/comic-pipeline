"""ebay_page: a page not proven right is an error, never an empty answer (BUI-1482)."""
import json
import re
import stat

import pytest

import ebay_page as ep

URL = "https://www.ebay.com/mye/myebay/watchlist"


@pytest.fixture
def aside(monkeypatch, tmp_path):
    """A stand-in `aside` that saves its input and prints a prepared answer."""
    def make(answer, exit_code=0, copies=1, prefix=""):
        body = answer if isinstance(answer, str) else json.dumps(answer)
        (tmp_path / "answer").write_text(body)
        path = tmp_path / "aside"
        path.write_text(
            "#!/usr/bin/env python3\n"
            "import re, sys, pathlib\n"
            f"d = pathlib.Path({str(tmp_path)!r})\n"
            "src = sys.stdin.read()\n(d / 'input').write_text(src)\n"
            "mark = re.search(r'EBAY_PAGE_[0-9a-f]+:', src).group()\n"
            "print('noise EBAY_PAGE_0000:{\"state\":\"ok\",\"data\":[]}')\n"
            f"for _ in range({copies}): print({prefix!r} + mark + (d / 'answer').read_text())\n"
            f"sys.exit({exit_code})\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv(ep.ASIDE_ENV, str(path))
        return tmp_path
    return make


def read():
    return ep.read_page(URL, "() => null", what="eBay watchlist", wait_s=1)


def test_ok_returns_data(aside):
    aside({"state": "ok", "data": {"ids": ["1"]}})
    assert read() == {"ids": ["1"]}


def test_line_separator_in_data_and_a_tab_left_open(aside, capsys):
    aside('{"state": "ok", "data": {"t": "a\u2028b"}, "left": 1}')
    assert read() == {"t": "a\u2028b"}
    assert "did not close" in capsys.readouterr().err


def test_signed_out_has_its_own_code_and_says_what_to_do(aside):
    aside({"state": "signed_out", "data": None})
    with pytest.raises(ep.PageError, match="sign in to eBay in Aside") as e:
        read()
    assert e.value.exit_code == ep.EXIT_SIGNED_OUT


@pytest.mark.parametrize("answer", [
    {"state": "blocked"}, {"state": "wrong_page"}, {"state": "not_ready", "error": "timed out"},
    {"state": "ok", "data": None}, {"state": "??"}, {}, "not json", "[]",
])
def test_everything_else_fails(aside, answer):
    aside(answer)
    with pytest.raises(ep.PageError) as e:
        read()
    assert e.value.exit_code == ep.EXIT_NETWORK


@pytest.mark.parametrize("copies", [0, 2])
def test_needs_exactly_one_marked_answer(aside, copies):
    aside({"state": "ok", "data": []}, copies=copies)
    with pytest.raises(ep.PageError, match="no answer"):
        read()


def test_missing_aside(monkeypatch, tmp_path):
    monkeypatch.setenv(ep.ASIDE_ENV, str(tmp_path / "nope"))
    with pytest.raises(ep.PageError, match="could not run Aside"):
        read()


def test_hung_aside(monkeypatch, tmp_path):
    path = tmp_path / "aside"
    path.write_text("#!/bin/sh\nexec sleep 30\n")
    path.chmod(0o755)
    monkeypatch.setenv(ep.ASIDE_ENV, str(path))
    monkeypatch.setattr(ep, "CLOSE_GRACE_S", 0)
    with pytest.raises(ep.PageError, match="no answer in 1 seconds"):
        read()


def test_script_checks_host_and_path_and_keeps_read_function():
    src = ep.build_script(URL + "?page=2", "() => '__ARGS__'", "M:", 5)
    assert '"www.ebay.com"' in src and '"/mye/myebay/watchlist"' in src
    assert "() => '__ARGS__'" in src
    assert not re.search(r"\.(click|fill|type|press)\(", src)


@pytest.mark.parametrize("url", ["http://www.ebay.com/x", "https://ebay.com.evil.test/x", "https://evilebay.com/x"])
def test_only_ebay_addresses(url):
    with pytest.raises(ValueError):
        ep.build_script(url, "() => 1", "M:", 5)
