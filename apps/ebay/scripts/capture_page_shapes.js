// BUI-1482: capture the LAYOUT of the signed-in eBay pages, with every value masked.
//   aside repl --agent claude-code --title "eBay page shapes" --file apps/ebay/scripts/capture_page_shapes.js
// Read-only: opens the watchlist, the purchase history, and up to three order
// pages, one tab at a time, and closes each. No click, no typing. Text comes out
// as x's and 9's except for the label words in KEEP, so the output holds no
// name, address, order number, tracking number, or title.
{
  const PAGES = [
    ["watchlist", "https://www.ebay.com/mye/myebay/watchlist"],
    ["purchases", "https://www.ebay.com/mye/myebay/purchase"],
  ];
  const MAX_ORDERS = 3;
  const PAGE_MS = 20000;

  // Runs inside the page. It must not close over anything outside itself.
  const capture = async () => {
    const KEEP = new Set((
      "tracking track number no carrier shipped ship shipping delivered delivery estimated arrived arriving package packages " +
      "order orders ordered placed date paid payment total subtotal item items price tax taxes refund refunded refunds " +
      "cancelled canceled cancel return returned seller sold by from to view details more show all load next previous page of " +
      "usps ups fedex dhl ontrac amazon other status time left ends ended ending bid bids auction buy it now or best offer " +
      "free quantity qty watchlist watching purchases history active filter sort results used new us usd label on the for in " +
      "today tomorrow d h m s"
    ).split(" "));
    const mask = (t) => (t || "").replace(/\s+/g, " ").replace(/[\p{L}\p{M}]+|\p{N}/gu, (w) =>
      /^\p{N}$/u.test(w) ? "9" : (KEEP.has(w.toLowerCase()) ? w : "x".repeat(Math.min(w.length, 12))));
    const digits = (t) => (t || "").replace(/\p{N}/gu, "9");
    const SEG = new Set(["itm", "usr", "str", "mye", "myebay", "purchase", "watchlist", "ord", "show", "vod",
      "FetchOrderDetails", "ws", "eBayISAPI.dll", "ship", "trk", "tracking", "track", "order", "details", "fdbk", "cnt"]);
    const maskUrl = (raw) => {
      let u;
      try { u = new URL(raw, location.href); } catch (e) { return "(bad url)"; }
      if (!/^https?:$/.test(u.protocol)) return u.protocol;
      const path = u.pathname.split("/").map((s) => (SEG.has(s) ? s : mask(s))).join("/");
      const query = [...u.searchParams.keys()].map((k) => `${digits(k).slice(0, 40)}=${mask(u.searchParams.get(k)).slice(0, 24)}`).join("&");
      return u.host + path + (query ? "?" + query : "");
    };
    const DROP = new Set(["SCRIPT", "STYLE", "SVG", "NOSCRIPT", "IFRAME", "LINK", "TEMPLATE"]);
    const outline = (node, budget) => {
      if (budget.n <= 0) return "";
      if (node.nodeType === 3) {
        const t = mask(node.textContent).trim();
        budget.n -= t.length;
        return t;
      }
      if (node.nodeType !== 1 || DROP.has(node.tagName.toUpperCase())) return "";
      const tag = node.tagName.toLowerCase();
      let attrs = "";
      for (const a of node.attributes) {
        if (["class", "id", "role", "data-testid", "itemprop"].includes(a.name)) attrs += ` ${a.name}="${digits(a.value).slice(0, 90)}"`;
        else if (a.name === "href") attrs += ` href="${maskUrl(a.value)}"`;
        else if (["aria-label", "title", "datetime"].includes(a.name) || a.name.startsWith("data-")) attrs += ` ${digits(a.name)}="${mask(a.value).slice(0, 60)}"`;
      }
      budget.n -= tag.length * 2 + 5 + attrs.length;
      let inner = "";
      for (const c of node.childNodes) inner += outline(c, budget);
      return `<${tag}${attrs}>${inner}</${tag}>`;
    };
    const itemId = (a) => (a.href.match(/\/itm\/(?:[^/?]+\/)?(\d{9,})/) || a.href.match(/[?&]item(?:id)?=(\d{9,})/i) || [])[1];
    const ids = () => new Set([...document.querySelectorAll("a[href]")].map(itemId).filter(Boolean));

    const before = ids().size;
    for (let i = 0; i < 12; i++) {
      window.scrollBy(0, 2000);
      await new Promise((r) => setTimeout(r, 250));
    }
    const all = ids();

    // One "card" per item: climb from a link while the parent still holds one item id.
    const cards = [];
    for (const id of all) {
      let el = [...document.querySelectorAll("a[href]")].find((a) => itemId(a) === id);
      const held = (n) => new Set([...n.querySelectorAll("a[href]")].map(itemId).filter(Boolean)).size;
      while (el.parentElement && el.parentElement !== document.body && held(el.parentElement) <= 1) el = el.parentElement;
      cards.push(el);
      if (cards.length >= 3) break;
    }

    // Key paths of any JSON the page carries, with types only.
    const shapes = [];
    const walk = (v, path, out, depth) => {
      if (out.size > 400 || depth > 14) return;
      if (Array.isArray(v)) { out.add(`${path}[] (${v.length})`); v.slice(0, 2).forEach((x) => walk(x, path + "[]", out, depth + 1)); return; }
      if (v && typeof v === "object") { for (const k of Object.keys(v)) walk(v[k], path + "." + (/^[A-Za-z_$]+$/.test(k) && k.length < 40 ? k : mask(k)), out, depth + 1); return; }
      out.add(`${path}: ${v === null ? "null" : typeof v}`);
    };
    const WANT = /track|carrier|itemid|listingid|orderid|endtime|enddate|timeleft|seller|refund|shipp/i;
    for (const s of document.querySelectorAll("script:not([src])")) {
      const t = s.textContent;
      if (t.length < 200 || !WANT.test(t)) continue;
      const info = { type: s.type || "", length: t.length, start: mask(t.slice(0, 80)) };
      let parsed;
      for (const [from, to] of [[t.indexOf("{"), t.lastIndexOf("}")], [t.indexOf("["), t.lastIndexOf("]")]]) {
        if (parsed === undefined && from >= 0 && to > from) { try { parsed = JSON.parse(t.slice(from, to + 1)); } catch (e) { /* not plain JSON */ } }
      }
      if (parsed !== undefined) {
        const out = new Set();
        walk(parsed, "$", out, 0);
        info.paths = [...out];
      } else {
        info.keys = [...new Set((t.match(/"[A-Za-z_]{3,40}"\s*:/g) || []).map((k) => k.replace(/[":\s]/g, "")))].filter((k) => WANT.test(k)).slice(0, 60);
      }
      shapes.push(info);
    }

    const links = {};
    for (const a of document.querySelectorAll("a[href]")) {
      const m = maskUrl(a.href);
      if (/order|ord\/|track|page|offset|vod/i.test(m)) links[m] = (links[m] || 0) + 1;
    }
    const isOrder = /\/ord\/show|FetchOrderDetails/i.test(location.pathname);
    const main = document.querySelector("main, [role=main], #mainContent") || document.body;
    return {
      url: maskUrl(location.href), title: mask(document.title),
      signedOut: /signin\./.test(location.host), itemsBeforeScroll: before, itemsAfterScroll: all.size,
      headings: [...document.querySelectorAll("h1,h2,h3")].slice(0, 15).map((h) => mask(h.textContent).trim().slice(0, 80)),
      links: Object.entries(links).slice(0, 40), json: shapes.slice(0, 6),
      html: isOrder ? [outline(main, { n: 30000 })] : cards.map((c) => outline(c, { n: 9000 })),
      pager: [...document.querySelectorAll("nav[class*=pag], [class*=pagination], [class*=load-more]")].slice(0, 2).map((p) => outline(p, { n: 2500 })),
    };
  };
  // Order-page addresses are used here to open the pages and are never printed.
  const orderUrls = () => [...new Set([...document.querySelectorAll("a[href]")].map((a) => a.href)
    .filter((h) => /\/ord\/show|FetchOrderDetails/i.test(h) && new URL(h).host.endsWith("ebay.com")))];

  const visit = async (name, url, after) => {
    let tab = null;
    const row = { page: name };
    const limit = (p) => Promise.race([p, sleep(PAGE_MS).then(() => { throw new Error("timed out"); })]);
    try {
      tab = await limit(openTab(url));
      await sleep(4000);
      Object.assign(row, await limit(tab.evaluate(capture)));
      if (after) row.orderLinks = (after.urls = await tab.evaluate(orderUrls)).length;
    } catch (e) {
      row.error = String((e && e.message) || e).replace(/https?:\S+/g, "(url)").replace(/\d/g, "9").slice(0, 200);
    } finally {
      if (tab) await closeTab(tab);
    }
    console.log(JSON.stringify(row, null, 1));
    return row;
  };

  const found = { urls: [] };
  for (const [name, url] of PAGES) {
    const row = await visit(name, url, name === "purchases" ? found : null);
    if (row.signedOut) { console.log("SIGNED OUT: sign in to eBay in Aside, then run this again."); break; }
  }
  // Spread the picks so they cover a recent, a middle, and an older order.
  const n = found.urls.length;
  const picks = [...new Set([0, Math.floor(n / 2), n - 1])].filter((i) => i >= 0 && i < n).slice(0, MAX_ORDERS);
  for (const i of picks) await visit(`order ${i + 1} of ${n}`, found.urls[i], null);
}
