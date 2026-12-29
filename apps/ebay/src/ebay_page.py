"""Read one signed-in eBay page through Aside (BUI-1482).

eBay retires the Trading API on 2027-06-30 and offers no replacement for a
buyer's watchlist or orders, so those readers use the My eBay pages. Aside is
the browser on the Mac Mini that holds Hsu Ken's eBay sign-in. This module
opens one page in a new tab, runs a caller's read function in it, and closes
the tab. It never clicks or types.

The sign-in can lapse at any time, so a page that is not proven to be the
right one is an error, never an empty answer:

    EXIT_SIGNED_OUT (7)  eBay asked for a sign-in (sign in to eBay in Aside)
    EXIT_NETWORK (5)     Aside missing, hung, or silent; a bot check; the wrong
                         page; or a page whose read function never answered

A caller's read function returns null until the page is ready. It must return
positive evidence for an empty list (the page's own "nothing here" text), not
just zero rows. Error messages never carry page text, which can hold an address.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

ASIDE_ENV = "ASIDE_BIN"
DEFAULT_ASIDE = Path.home() / ".local" / "bin" / "aside"
EXIT_NETWORK = 5
EXIT_SIGNED_OUT = 7
SIGN_IN_HINT = "sign in to eBay in Aside on the Mac Mini, then run this again"
DEFAULT_WAIT_S = 45
CLOSE_GRACE_S = 25  # time past the page deadline for Aside to start and close the tab
MAX_WAIT_S = 90     # Aside stops a call at 120 s

_SCRIPT = r"""{
  const args = __ARGS__;
  const end = Date.now() + args.ms;
  const inTime = (p) => Promise.race([p, sleep(Math.max(0, end - Date.now())).then(() => { throw new Error("timed out"); })]);
  const out = { state: "not_ready", data: null, error: null, left: 0 };
  let opening = null;
  try {
    opening = openTab(args.url);
    const tab = await inTime(opening);
    for (;;) {
      try {
        const got = await inTime(tab.evaluate(async () => {
          const host = location.hostname, path = location.pathname;
          if (/^signin\./.test(host) || /^\/(signin|ws\/eBayISAPI\.dll)/i.test(path) && document.querySelector("input[type=password], #userid")) return { state: "signed_out" };
          if (/captcha|splashui/i.test(host + path) || /^(pardon our interruption|security measure)/i.test(document.title)) return { state: "blocked" };
          if (host !== __HOST__ || !path.startsWith(__PATH__)) return { state: "wrong_page" };
          if (document.readyState === "loading") return { state: "not_ready" };
          const data = await (__READ__)();
          return data === null || data === undefined ? { state: "not_ready" } : { state: "ok", data };
        }));
        Object.assign(out, { data: null, error: null }, got);
      } catch (e) {
        // The page can move on while it is read, so try again until the deadline.
        out.error = String((e && e.name) || "Error");
        if (Date.now() >= end) throw e;
      }
      if (out.state === "ok" || out.state === "signed_out") break;
      if (Date.now() + 1000 >= end) break;
      await sleep(1000);
    }
  } catch (e) {
    out.error = String((e && e.message) || e) === "timed out" ? "timed out" : String((e && e.name) || "Error");
  } finally {
    // A tab joins `tabs` once it has opened, so give a late one a moment.
    if (opening && !tabs.length) await Promise.race([opening.catch(() => null), sleep(5000)]);
    for (const t of [...tabs]) { try { await closeTab(t); } catch (e) { /* counted below */ } }
    out.left = tabs.length;
  }
  console.log(args.mark + JSON.stringify(out));
}
"""

_STATE_REASONS = {
    "blocked": "eBay showed a bot check",
    "wrong_page": "eBay sent the tab to a different page",
    "not_ready": "the page never showed what this reads (its layout may have changed)",
}


class PageError(Exception):
    def __init__(self, message, exit_code=EXIT_NETWORK):
        super().__init__(message)
        self.exit_code = exit_code


def build_script(url, read_js, mark, wait_s):
    """`read_js` is the source of a zero-argument function, run inside the page."""
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if parts.scheme != "https" or not (parts.hostname or "").endswith(".ebay.com"):
        raise ValueError(f"not an eBay https address: {parts.hostname}")
    # read_js goes in last: it may hold any text, including another placeholder.
    return (_SCRIPT
            .replace("__ARGS__", json.dumps({"url": url, "ms": int(wait_s * 1000), "mark": mark}))
            .replace("__HOST__", json.dumps(parts.hostname))
            .replace("__PATH__", json.dumps(parts.path))
            .replace("__READ__", read_js))


def read_page(url, read_js, *, what, wait_s=DEFAULT_WAIT_S):
    """Return what `read_js` returned. Raises PageError on anything else.

    `what` names the page in error messages, for example "eBay watchlist".
    """
    wait_s = min(wait_s, MAX_WAIT_S)
    mark = f"EBAY_PAGE_{secrets.token_hex(8)}:"
    binary = os.environ.get(ASIDE_ENV) or str(DEFAULT_ASIDE)
    try:
        proc = subprocess.run(
            [binary, "repl", "--agent", "claude-code", "--title", f"Read the {what}", "--file", "-"],
            input=build_script(url, read_js, mark, wait_s),
            capture_output=True, encoding="utf-8", errors="replace", timeout=wait_s + CLOSE_GRACE_S,
        )
    except subprocess.TimeoutExpired:
        raise PageError(f"{what}: Aside gave no answer in {wait_s + CLOSE_GRACE_S} seconds; "
                        "its tab may still be open") from None
    except OSError as exc:
        raise PageError(f"{what}: could not run Aside at {binary}: {type(exc).__name__}") from None

    # The mark is random per call, so nothing the page prints can pass for the answer.
    # Split on "\n" only: page data may hold U+2028, which splitlines() breaks at.
    lines = [ln.split(mark, 1)[1] for ln in proc.stdout.split("\n") if mark in ln]
    if len(lines) != 1:
        raise PageError(f"{what}: Aside returned no answer (exit {proc.returncode})")
    try:
        out = json.loads(lines[0])
        state = out["state"]
    except (ValueError, KeyError, TypeError):
        raise PageError(f"{what}: Aside returned an unreadable answer") from None
    if out.get("left"):
        print(f"warning: {what}: {out['left']} Aside tab(s) did not close", file=sys.stderr)
    if state == "ok" and out.get("data") is not None:
        return out["data"]
    if state == "signed_out":
        raise PageError(f"{what}: eBay is signed out; {SIGN_IN_HINT}", EXIT_SIGNED_OUT)
    reason = _STATE_REASONS.get(state, f"unexpected state {state!r}")
    detail = f" ({out['error']})" if out.get("error") else ""
    raise PageError(f"{what}: {reason}{detail}")
