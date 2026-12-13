"""PS5 restock bot: model picker, retailer directory, self-scanning detection, phone dashboard.
Run: python app.py"""
import collections
import hmac
import ipaddress
import json
import os
import queue
import random
import re
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote_plus, unquote, urlparse

import requests
from flask import Flask, Response, abort, jsonify, request, send_file
from playwright.sync_api import sync_playwright
from waitress import serve

from sites import (COOLDOWN, KNOWN_URLS, MODELS, NTFY_TOPIC_DEFAULT, RESOLVE_RETRY, RETAILERS,
                   ROUND_DELAY, SITE_DELAY)

DATA = Path(os.getenv("DATA_DIR", "data"))
SHOTS = DATA / "shots"
SHOTS.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA / "session.json"
PROFILE_FILE = DATA / "profile.json"
CONFIG_FILE = DATA / "config.json"
PURCHASE_FILE = DATA / "purchase.json"  # exists once a real order was placed: bot stays off
LIVE_FILE = SHOTS / "_live.png"
NTFY_TOPIC = os.getenv("NTFY_TOPIC", NTFY_TOPIC_DEFAULT)
DASH_URL = os.getenv("DASH_URL", "")
DASH_USER = os.getenv("DASH_USER", "admin")
DASH_PASS = os.getenv("DASH_PASS", "")
PORT = int(os.getenv("PORT", "8080"))
SCAN_EVERY = float(os.getenv("SCAN_HOURS", "6")) * 3600
PROXY_URL = os.getenv("PROXY_URL", "").strip()  # optional: http://user:pass@host:port
if len(DASH_PASS) < 12:
    sys.exit("Set DASH_PASS to a password of 12+ characters.")

CTX_ARGS = {"viewport": {"width": 430, "height": 900},
            "user_agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")}
LAUNCH_ARGS = ["--no-sandbox", "--disable-dev-shm-usage"]

# Wording the bot looks for (by what pages say, not how they're built).
PS_PAT = r"playstation\W{0,3}5|ps5"
ADD_PAT = r"^\W*(add to (cart|bag|basket)|pre-?order( now)?)\b[^a-z]*$"
SOLD_PAT = (r"sold out|out of stock|currently unavailable|unavailable|coming soon|"
            r"not available|notify me|temporarily out|check back")
BLOCK_PAT = r"captcha|verify you are (a )?human|access denied|unusual traffic|are you a robot|press & hold"
CART_PAT = r"(view|go to|open)\s+(my\s+)?(shopping\s+)?(cart|bag)|^\W*(shopping\s+)?(cart|bag)\b"
CHECKOUT_PAT = r"check\s?out"
CONTINUE_PAT = r"^\W*(save (and|&) )?continue( to (payment|review|shipping|delivery|billing))?\W*$"
PLACE_PAT = r"place (your |my )?order|submit (my )?order|complete (my )?(order|purchase)|pay now|confirm order"
DISMISS_PAT = r"^\W*(no,? thanks?|no thank you|decline|not now|skip|continue without( \w+)*)\W*$"
REFURB_PAT = r"refurb|certified|recertified"
USED_PAT = r"refurb|certified|recertified|pre-?owned|\bused\b|renewed|open[- ]?box"

INSPECT_JS = r"""
(a) => {
  const add = new RegExp(a.add, 'i'), ps = new RegExp(a.ps, 'i');
  const sold = new RegExp(a.sold, 'i'), block = new RegExp(a.block, 'i');
  const incs = (a.inc || []).map(r => new RegExp(r, 'i')), excs = (a.exc || []).map(r => new RegExp(r, 'i'));
  const vis = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const absY = e => e.getBoundingClientRect().top + window.scrollY;
  const label = e => (e.innerText || e.value || e.getAttribute('aria-label') || '').trim().replace(/\s+/g, ' ');
  document.querySelectorAll('[data-psbot]').forEach(e => e.removeAttribute('data-psbot'));
  const h1 = [...document.querySelectorAll('h1')].find(h => ps.test(h.innerText || ''));
  const titleOk = !!h1 || ps.test(document.title || '');
  const y0 = h1 ? absY(h1) : 0;
  const hay = ((h1 ? h1.innerText : '') + ' ' + (document.title || '')).toLowerCase();
  const modelOk = incs.every(r => r.test(hay)) && !excs.some(r => r.test(hay));

  // Buy button: the add-to-cart button closest to the product title (ignores nav and carousels).
  let best = null;
  for (const e of document.querySelectorAll('button,input[type=submit],input[type=button],[role=button]')) {
    if (!vis(e)) continue;
    const n = label(e);
    if (!n || n.length > 40 || !add.test(n)) continue;
    if (e.closest('nav,header,footer')) continue;
    const y = absY(e);
    if (h1 && (y < y0 - 100 || y > y0 + 1000)) continue;
    const above = [...document.querySelectorAll('h2,h3,h4')].filter(h => vis(h) && absY(h) > y0 && absY(h) < y).pop();
    if (above && /also|related|recommend|similar|sponsored|frequently|more from|compare|viewed|bought|might like/i.test(above.innerText || '')) continue;
    const d = Math.abs(y - y0);
    if (!best || d < best.d) best = {e, n, d};
  }
  let addInfo = null;
  if (best) {
    best.e.setAttribute('data-psbot', 'add');
    addInfo = {label: best.n, enabled: !best.e.disabled && best.e.getAttribute('aria-disabled') !== 'true'};
  }

  // Price: visible, not struck through, $200-$1500, preferring price-like elements near the title.
  const priceRx = /^\$\s?(\d{1,3}(,\d{3})+|\d+)(\.\d{2})?$/;
  const struck = e => { for (let i = 0; i < 3 && e; i++, e = e.parentElement)
    if ((getComputedStyle(e).textDecorationLine || '').includes('line-through')) return true; return false; };
  let bp = null;
  for (const e of document.body.querySelectorAll('*')) {
    if (!vis(e)) continue;
    const t = (e.innerText || '').trim();
    if (t.length > 12 || !priceRx.test(t)) continue;
    if ([...e.children].some(c => priceRx.test((c.innerText || '').trim()))) continue;
    const v = parseFloat(t.replace(/[$,\s]/g, ''));
    if (!(v >= 200 && v <= 1500) || struck(e)) continue;
    const meta = ((e.className || '') + ' ' + (e.getAttribute('data-test') || '') + ' ' + (e.id || '')).toString().toLowerCase();
    if (/(^|[\s_-])(was|old|strike|compare|regular|list|save|monthly)([\s_-]|$)/.test(meta)) continue;
    const score = (/price/.test(meta) ? 0 : 1) * 10000 + (/\.\d{2}$/.test(t) ? 0 : 500) + Math.abs(absY(e) - y0);
    if (!bp || score < bp.score) bp = {e, v, score};
  }
  if (bp) bp.e.setAttribute('data-psbot', 'price');

  const body = (document.body.innerText || '').slice(0, 60000);
  return {titleOk, modelOk, title: (h1 ? h1.innerText : (document.title || '')).slice(0, 200), add: addInfo, price: bp ? bp.v : null,
          sold: sold.test(body), blocked: block.test(body) && !titleOk};
}
"""

BAD_PAT = (r"headset|pulse|charging|stand\b|cover|faceplate|gift card|portal|skin|case\b|camera|remote|"
           r"\bssd\b|memory card|warranty|protection|steering|earbud|\bedge\b|subscription|plus\b")
NEED_PAT = r"console|digital edition"

RESOLVE_JS = r"""
(a) => {
  const ps = new RegExp(a.ps, 'i'), bad = new RegExp(a.bad, 'i'), need = new RegExp(a.need, 'i');
  const incs = (a.inc || []).map(r => new RegExp(r, 'i')), excs = (a.exc || []).map(r => new RegExp(r, 'i'));
  const out = [], seen = new Set();
  for (const e of document.querySelectorAll('a[href]')) {
    const r = e.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    const text = ((e.innerText || '') + ' ' + (e.getAttribute('aria-label') || '') + ' ' + (e.getAttribute('title') || ''))
      .replace(/\s+/g, ' ').trim().toLowerCase();
    if (!text || text.length > 400 || !ps.test(text) || !need.test(text) || bad.test(text)) continue;
    if (!incs.every(x => x.test(text)) || excs.some(x => x.test(text))) continue;
    if (seen.has(e.href)) continue;
    seen.add(e.href);
    out.push({href: e.href, text: text.slice(0, 100), y: r.top + window.scrollY});
  }
  out.sort((x, y) => x.y - y.y);
  return out.slice(0, 30);
}
"""

lock = threading.Lock()
CMDS = queue.Queue()
S = {"paused": os.getenv("AUTOSTART", "false").lower() != "true", "done": False,
     "result": "", "round": 0, "setup": False, "live": 0, "held_at": 0, "scan_now": False, "last_scan": 0,
     "dry_run": os.getenv("DRY_RUN", "true").lower() != "false"}
SITE_STATE = {}
STREAK = collections.defaultdict(int)
BUY_LOCK = threading.Lock()  # only one purchase flow at a time, across all browsers
BACKOFF = {}  # page id -> time before which we skip it (protects against bans)
FAST_SITE_DELAY, FAST_ROUND_DELAY = (1.5, 3.0), (2.0, 4.0)


def speed() -> str:
    return CFG.get("speed", "normal")


def proxy_cfg():
    """Playwright proxy settings from PROXY_URL (every browser uses it, so logins stay on one IP)."""
    if not PROXY_URL or not CFG.get("proxy_on", True):
        return None
    u = urlparse(PROXY_URL)
    if not u.hostname or u.scheme not in ("http", "https", "socks5"):
        return None
    if u.scheme == "socks5" and u.username:
        return None  # Chrome can't do authenticated SOCKS5; use an http:// proxy instead
    cfg = {"server": f"{u.scheme}://{u.hostname}" + (f":{u.port}" if u.port else "")}
    if u.username:
        cfg["username"] = unquote(u.username)
    if u.password:
        cfg["password"] = unquote(u.password)
    return cfg


def proxy_label():
    if not PROXY_URL:
        return None
    u = urlparse(PROXY_URL)
    return (u.hostname or "invalid") + (f":{u.port}" if u.port else "")  # never expose credentials


def workers() -> int:
    return max(1, min(4, int(CFG.get("workers", 1))))


def delays():
    return (FAST_SITE_DELAY, FAST_ROUND_DELAY) if speed() == "fast" else (SITE_DELAY, ROUND_DELAY)
LOG = collections.deque(maxlen=150)
RET = {r["name"]: r for r in RETAILERS}
CFG = {}


def log(msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    with lock:
        LOG.appendleft(line)


def notify(msg: str, link: bool = False) -> None:
    log(msg)
    if NTFY_TOPIC:
        body = msg + (f"\n{DASH_URL}" if link and DASH_URL else "")
        def send():
            try:
                requests.post(f"https://ntfy.sh/{NTFY_TOPIC}", data=body.encode(), timeout=10)
            except Exception as e:
                log(f"notify failed: {e}")
        threading.Thread(target=send, daemon=True).start()


def slug(name: str) -> str:
    return re.sub(r"\W+", "_", name).strip("_").lower()


def st(key):  # call with lock held
    return SITE_STATE.setdefault(key, {"status": "pending", "detail": "", "checked": None,
                                       "price": None, "shot": None, "add_label": None, "scanned": None})


def set_site(key, **kw):
    with lock:
        st(key).update(kw, checked=time.time())


def shot(page, site):
    try:
        page.screenshot(path=str(SHOTS / f"{slug(site['id'])}.png"))
        with lock:
            st(site["id"])["shot"] = int(time.time())
    except Exception as e:
        log(f"screenshot failed: {e}")


# ---------------- config (models + retailers + found pages), editable from the dashboard ----------------
def default_cfg():
    return {"models": {k: {"enabled": k == "slim_digital", "cap_new": m["cap_new"],
                           "cap_refurb": m["cap_refurb"]} for k, m in MODELS.items()},
            "retailers": {r["name"]: True for r in RETAILERS}, "urls": {}, "speed": "normal", "workers": 1, "proxy_on": True}


def load_config():
    cfg = default_cfg()
    try:
        saved = json.loads(CONFIG_FILE.read_text())
        for k, v in saved.get("models", {}).items():
            if k in cfg["models"]:
                for f in ("enabled", "cap_new", "cap_refurb"):
                    if f in v:
                        cfg["models"][k][f] = v[f]
        for k, v in saved.get("retailers", {}).items():
            if k in cfg["retailers"]:
                cfg["retailers"][k] = bool(v)
        if isinstance(saved.get("urls"), dict):
            cfg["urls"] = saved["urls"]
        if saved.get("speed") in ("normal", "fast"):
            cfg["speed"] = saved["speed"]
        if isinstance(saved.get("proxy_on"), bool):
            cfg["proxy_on"] = saved["proxy_on"]
        if isinstance(saved.get("workers"), int) and 1 <= saved["workers"] <= 4:
            cfg["workers"] = saved["workers"]
    except FileNotFoundError:
        pass
    except Exception as e:
        print("config load failed, using defaults:", e)
    return cfg


def save_config():  # call with lock held
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(CFG))
    tmp.replace(CONFIG_FILE)


def derive():
    """Every page to watch = ticked retailer x ticked model x condition with a price cap. (lock held)"""
    out = []
    for rt in RETAILERS:
        if not CFG["retailers"].get(rt["name"], True):
            continue
        for mk, m in MODELS.items():
            mc = CFG["models"][mk]
            if not mc["enabled"]:
                continue
            for cond in ("new", "refurb"):
                if cond == "refurb" and not rt.get("search_refurb"):
                    continue  # certified refurbished is a Sony-only option
                cap = mc.get("cap_" + cond)
                if not cap:
                    continue  # no cap = not buying this condition
                tid = f"{slug(rt['name'])}-{mk}-{cond}"
                saved = CFG["urls"].get(tid) or {}
                url = saved.get("url") or KNOWN_URLS.get(tid)
                source = saved.get("source") if saved.get("url") else ("catalog" if tid in KNOWN_URLS else None)
                inc = [m["inc"]] if m["inc"] else []
                exc = [m["exc"]] if m["exc"] else []
                (inc if cond == "refurb" else exc).append(REFURB_PAT if cond == "refurb" else USED_PAT)
                out.append({"id": tid, "retailer": rt["name"], "model": mk, "condition": cond,
                            "name": f"{rt['name']} - {m['label']} ({'refurbished' if cond == 'refurb' else 'new'})",
                            "url": url, "source": source, "max_price": cap, "inc": inc, "exc": exc,
                            "cart_url": rt.get("cart_url")})
    return out


def derive_all():
    with lock:
        return derive()


def active_targets():
    return [s for s in derive_all() if s["url"]]


def site_by_id(tid):
    return next((s for s in derive_all() if s["id"] == tid and s["url"]), None)


def load_profile():
    try:
        saved = json.loads(PROFILE_FILE.read_text())
        with lock:
            for key, v in saved.items():
                st(key).update(add_label=v.get("add_label"), scanned=v.get("scanned"))
    except Exception:
        pass


def save_profile():
    try:
        with lock:
            data = {k: {"add_label": s["add_label"], "scanned": s["scanned"]}
                    for k, s in SITE_STATE.items()}
        PROFILE_FILE.write_text(json.dumps(data))
    except Exception as e:
        log(f"profile save failed: {e}")


# ---------------- page inspection ----------------
def settle(page):
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(400 if speed() == "fast" else 1200)


def inspect(page, site):
    fast = speed() == "fast"
    if fast:
        page.wait_for_timeout(600)
    else:
        try:
            page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass
        page.wait_for_timeout(500)
    args = {"add": ADD_PAT, "ps": PS_PAT, "sold": SOLD_PAT, "block": BLOCK_PAT,
            "inc": site["inc"], "exc": site["exc"]}
    info = page.evaluate(INSPECT_JS, args)
    if fast and classify(info) == "unknown":  # maybe still rendering: look once more
        page.wait_for_timeout(1500)
        info = page.evaluate(INSPECT_JS, args)
    return info


def classify(info) -> str:
    if info["blocked"]:
        return "blocked"
    if not info["titleOk"]:
        return "unknown"  # not a PS5 page: redirect, error page, or layout changed
    if not info["modelOk"]:
        return "mismatch"  # a PS5 page, but not the model/condition you selected
    if info["add"] and info["add"]["enabled"]:
        return "in_stock"
    if info["add"] or info["sold"]:
        return "out"
    return "unknown"


def find(page, pat, roles=("button", "link")):
    rx = re.compile(pat, re.I)
    for role in roles:
        loc = page.get_by_role(role, name=rx)
        for i in range(min(loc.count(), 6)):
            e = loc.nth(i)
            try:
                if e.is_visible() and e.is_enabled():
                    return e
            except Exception:
                pass
    return None


def has_ps5(page) -> bool:
    return bool(re.search(PS_PAT, page.inner_text("body")[:80000], re.I))


class Abort(Exception):
    pass


# ---------------- finding the right product page automatically ----------------
RESOLVE_TRY = {}


def resolve_target(page, site):
    rt = RET[site["retailer"]]
    m = MODELS[site["model"]]
    start = rt["search_refurb"] if site["condition"] == "refurb" else rt["search"]
    start = start.replace("{q}", quote_plus(m["search"]))
    page.goto(start, wait_until="domcontentloaded", timeout=30000)
    try:
        page.wait_for_load_state("networkidle", timeout=10000)
    except Exception:
        pass
    page.wait_for_timeout(1500)
    inc = [m["inc"]] if m["inc"] else []
    exc = ([m["exc"]] if m["exc"] else []) + ([USED_PAT] if site["condition"] == "new" else [])
    cands = page.evaluate(RESOLVE_JS, {"ps": PS_PAT, "bad": BAD_PAT, "need": NEED_PAT,
                                       "inc": inc, "exc": exc})
    urls = []
    for c in cands:
        u = c["href"].split("#")[0].split("?")[0]
        host = (urlparse(u).hostname or "").lower()
        if host.endswith(rt["domain"]) and u not in urls:
            urls.append(u)
        if len(urls) >= 4:
            break
    for u in urls:  # verify each candidate by opening it and reading it like a real check
        try:
            page.goto(u, wait_until="domcontentloaded", timeout=30000)
            info = inspect(page, site)
        except Exception:
            continue
        if classify(info) in ("blocked", "unknown", "mismatch"):
            continue
        if not re.search(r"console", info.get("title", ""), re.I):
            continue  # skips accessories such as a disc drive or controller
        price = info["price"]
        if price is not None and price > site["max_price"] * 1.25:
            continue  # likely a bundle or a reseller listing
        if price is None and not (info["add"] or info["sold"]):
            continue
        return u
    return None


def attempt_resolve(page, site):
    key = site["id"]
    RESOLVE_TRY[key] = time.time()
    set_site(key, status="finding", detail="Looking for the right product page...")
    try:
        url = resolve_target(page, site)
    except Exception as e:
        url = None
        log(f"Page search failed for {site['name']}: {str(e).split(chr(10))[0][:100]}")
    if url:
        with lock:
            CFG["urls"][key] = {"url": url, "source": "auto", "found": int(time.time())}
            save_config()
        set_site(key, status="pending", detail="Page found")
        log(f"Found page for {site['name']}: {url[:90]}")
    else:
        set_site(key, status="no_link",
                 detail="Couldn't find the page automatically. Tap 'Set link' to paste it.")


# ---------------- buying ----------------
def try_buy(page, site) -> bool:
    if PURCHASE_FILE.exists():
        raise Abort("an order was already placed, so I will not buy again")
    page.click('[data-psbot="add"]', timeout=8000)
    settle(page)
    for _ in range(2):  # decline warranty / add-on popups
        e = find(page, DISMISS_PAT, ("button",))
        if e:
            e.click()
            settle(page)
    if site.get("cart_url"):
        page.goto(site["cart_url"], wait_until="domcontentloaded", timeout=30000)
        settle(page)
    else:
        e = find(page, CART_PAT)
        if not e:
            raise Abort("couldn't find the cart button")
        e.click()
        settle(page)
    if not has_ps5(page):
        raise Abort("the cart doesn't show a PS5, so I stopped")
    e = find(page, CHECKOUT_PAT)
    if not e:
        raise Abort("couldn't find the checkout button")
    e.click()
    settle(page)
    place = None
    for _ in range(6):  # step through shipping/payment/review screens
        place = find(page, PLACE_PAT, ("button",))
        if place:
            break
        e = find(page, CONTINUE_PAT, ("button",))
        if e:
            e.click()
            settle(page)
        else:
            page.wait_for_timeout(1500)
    if not place:
        raise Abort("stuck before the final order button (may need a card code or address)")
    if not has_ps5(page):
        raise Abort("the final page doesn't show a PS5, so I stopped")
    if S["dry_run"]:
        shot(page, site)
        S["result"] = f"Dry run reached the final order button: {site['name']}"
        notify(f"DRY RUN: reached the final order button at {site['name']}. "
               "The console is in your cart. Finish manually now!", link=True)
        return True
    place.click()
    PURCHASE_FILE.write_text(json.dumps({"site": site["name"], "time": int(time.time())}))
    settle(page)
    page.wait_for_timeout(2500)
    confirmed = re.search(r"thank you|order (confirmed|placed|number|received)|confirmation",
                          page.inner_text("body")[:80000], re.I)
    shot(page, site)
    S["result"] = (f"Order placed: {site['name']}" if confirmed else
                   f"Clicked Place Order ({site['name']}) but saw no confirmation; check your email/app")
    notify(S["result"], link=True)
    return True


def check_site(page, site, last_alert, allow_buy=True, full=False) -> bool:
    key, name, cap = site["id"], site["name"], site["max_price"]
    page.goto(site["url"], wait_until="domcontentloaded", timeout=30000)
    info = inspect(page, site)
    state = classify(info)
    price = info["price"]
    upd = {"price": price}
    if info["add"]:
        upd["add_label"] = info["add"]["label"]
    if full:
        upd["scanned"] = int(time.time())
        shot(page, site)
        log(f"Scan {name}: page={state}, button={info['add']['label'] if info['add'] else 'none'}, "
            f"price={price}")
    with lock:
        st(key).update(upd)

    if state in ("blocked", "unknown", "mismatch"):
        STREAK[key] += 1
        msg = {"blocked": "Blocked or captcha",
               "unknown": "Page not recognised (layout changed, redirect, or error)",
               "mismatch": "Page doesn't match the model/condition you selected (check the link)"}[state]
        set_site(key, status=state, detail=msg)
        if state == "blocked":
            BACKOFF[key] = time.time() + min(600, 30 * 2 ** min(STREAK[key], 5))
        if STREAK[key] == 3:
            shot(page, site)
            if site.get("source") == "auto":  # self-heal: forget the link and search again
                with lock:
                    CFG["urls"].pop(key, None)
                    save_config()
                RESOLVE_TRY[key] = 0
                notify(f"{name}: the page changed. Searching for the right page again.", link=True)
            else:
                notify(f"WARNING {name}: {msg}. I may miss restocks here until it's fixed.", link=True)
        return False
    STREAK[key] = 0
    BACKOFF.pop(key, None)

    if state == "out":
        set_site(key, status="out", detail="Out of stock")
        return False

    if price is None and not site.get("allow_unverified_price"):
        set_site(key, status="unverified", detail="In stock, but I can't read the price")
        if time.time() - last_alert.get(key, 0) > COOLDOWN:
            last_alert[key] = time.time()
            shot(page, site)
            notify(f"IN STOCK at {name} but I can't verify the price, so I did not buy. "
                   f"Check manually: {site['url']}", link=True)
        return False
    if price is not None and price > cap:
        set_site(key, status="over_cap", detail=f"In stock at ${price} (your cap is ${cap})")
        return False
    set_site(key, status="in_stock", detail="IN STOCK" + (f" at ${price}" if price else ""))
    if time.time() - last_alert.get(key, 0) < COOLDOWN or not allow_buy:
        return False
    last_alert[key] = time.time()
    notify(f"IN STOCK: {name}: {site['url']}", link=True)
    with BUY_LOCK:
        if S["done"] or PURCHASE_FILE.exists():
            return False  # another browser already bought one
        try:
            ok = try_buy(page, site)
            if ok:
                S["done"] = True
            return ok
        except Exception as e:
            return fail_buy(page, site, key, name, last_alert, e)


def fail_buy(page, site, key, name, last_alert, e):
    reason = str(e).split("\n")[0][:140]
    last_alert[key] = time.time() + 3000  # no auto-retry here for ~1h: an item may already be in the cart
    shot(page, site)
    set_site(key, status="error", detail=f"Buy flow stopped: {reason}")
    notify(f"BUY FLOW STOPPED at {name}: {reason}. If the console was added, it's in your "
           "cart. Open the retailer app now!", link=True)
    return False


# ---------------- browser worker (owns Playwright) ----------------
def stopping():
    return S["done"] or S["setup"] or S["paused"] or S["scan_now"]


def lean(route):  # fast mode: skip images/video/fonts so pages load sooner
    if speed() == "fast" and route.request.resource_type in ("image", "media", "font"):
        return route.abort()
    return route.continue_()


def watch_thread(idx, n, last_alert):
    """One browser. With n browsers, each one watches every n-th page, all at the same time."""
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=LAUNCH_ARGS, proxy=proxy_cfg())
            ctx = browser.new_context(storage_state=str(STATE_FILE), **CTX_ARGS)
            ctx.route("**/*", lean)
            page = ctx.new_page()
            last_full = 0.0
            while not stopping():
                all_t = derive_all()  # re-read each round so dashboard changes apply
                if not all_t:
                    time.sleep(3)
                    continue
                if idx == 0:  # the first browser also finds missing product pages
                    pending = [s for s in all_t if not s["url"]
                               and time.time() - RESOLVE_TRY.get(s["id"], 0) > RESOLVE_RETRY]
                    for site in pending[:2]:
                        if stopping():
                            break
                        attempt_resolve(page, site)
                mine = active_targets()[idx::n]
                if not mine:
                    time.sleep(3)
                    continue
                if idx == 0:
                    S["round"] += 1
                full = time.time() - last_full > SCAN_EVERY
                if full:
                    last_full = S["last_scan"] = time.time()
                for site in mine:
                    if stopping():
                        break
                    if time.time() < BACKOFF.get(site["id"], 0):
                        continue  # recently blocked here: give it a rest
                    try:
                        if check_site(page, site, last_alert, full=full):
                            set_site(site["id"], status="bought", detail=S["result"])
                            break
                    except Exception as e:
                        set_site(site["id"], status="error", detail=str(e).split("\n")[0][:160])
                        log(f"{site['name']} error: {str(e).split(chr(10))[0][:120]}")
                    time.sleep(random.uniform(*delays()[0]))
                if full:
                    save_profile()
                time.sleep(random.uniform(*delays()[1]))
            browser.close()
    except Exception as e:
        log(f"browser {idx + 1} crashed: {str(e).split(chr(10))[0][:100]}")


def run_watch(last_alert):
    if S["paused"] or not STATE_FILE.exists():
        time.sleep(2)
        return
    n = workers()
    notify(f"PS5 monitor started ({n} browser{'s' if n > 1 else ''} in parallel).")

    def start(i):
        t = threading.Thread(target=watch_thread, args=(i, n, last_alert), daemon=True)
        t.start()
        return t

    threads = [start(i) for i in range(n)]
    while not stopping():
        time.sleep(1)
        for i, t in enumerate(threads):
            if not t.is_alive() and not stopping():
                log(f"Restarting browser {i + 1}")
                time.sleep(5)
                threads[i] = start(i)
    for t in threads:
        t.join(timeout=30)
    if S["paused"]:
        log("Stopped.")


def run_scan_once():
    """Manual 'Scan now': find any missing pages, inspect every page, buy nothing."""
    log("Manual scan started.")
    if not derive_all():
        log("Nothing selected. Tick a model and a retailer first.")
    else:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=LAUNCH_ARGS, proxy=proxy_cfg())
            kw = dict(CTX_ARGS)
            if STATE_FILE.exists():
                kw["storage_state"] = str(STATE_FILE)
            page = browser.new_context(**kw).new_page()
            for site in [s for s in derive_all() if not s["url"]]:
                attempt_resolve(page, site)
            for site in active_targets():
                try:
                    check_site(page, site, {}, allow_buy=False, full=True)
                except Exception as e:
                    set_site(site["id"], status="error", detail=str(e).split("\n")[0][:160])
                time.sleep(2)
            browser.close()
        S["last_scan"] = time.time()
        save_profile()
    S["scan_now"] = False
    log("Manual scan finished.")


def snap(page):
    try:
        page.screenshot(path=str(LIVE_FILE))
        S["live"] = time.time()
    except Exception as e:
        log(f"snapshot failed: {str(e)[:80]}")


def handle(page, ctx, c):
    cmd = c["cmd"]
    if cmd == "open":
        site = site_by_id(c["site"])
        if not site:
            raise Abort("unknown page")
        page.goto(site["url"], wait_until="domcontentloaded", timeout=30000)
        info = inspect(page, site)
        log(f"Opened {site['name']}: page={classify(info)}, "
            f"buy button={info['add']['label'] if info['add'] else 'none'}, price={info['price']}")
    elif cmd == "myip":
        page.goto("https://api.ipify.org", wait_until="domcontentloaded", timeout=30000)
        log("Your address as retailers see it is shown in the picture.")
    elif cmd == "down":  # press and hold (for "press & hold" checks you complete yourself)
        page.mouse.move(c["x"], c["y"])
        page.mouse.down()
        S["held_at"] = time.time()
    elif cmd == "up":
        page.mouse.up()
        S["held_at"] = 0
    elif cmd == "tap":
        page.mouse.click(c["x"], c["y"])
        page.wait_for_timeout(600)
    elif cmd == "type":
        page.keyboard.type(c["text"], delay=40)  # never logged: may be a password or card number
        log(f"typed {len(c['text'])} characters")
    elif cmd == "key":
        page.keyboard.press(c["key"])
        page.wait_for_timeout(400)
    elif cmd == "scroll":
        page.mouse.wheel(0, c["dy"])
        page.wait_for_timeout(300)
    elif cmd == "back":
        page.go_back(wait_until="domcontentloaded")
    elif cmd == "save":
        tmp = STATE_FILE.with_suffix(".tmp")
        ctx.storage_state(path=str(tmp))
        tmp.replace(STATE_FILE)
        log("Session saved.")


def run_setup():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=LAUNCH_ARGS, proxy=proxy_cfg())
        kw = dict(CTX_ARGS)
        if STATE_FILE.exists():
            kw["storage_state"] = str(STATE_FILE)
        ctx = browser.new_context(**kw)
        page = ctx.new_page()
        page.set_content("<body style='font:20px sans-serif;padding:24px'>Remote browser ready. "
                         "Pick a page above and tap Open.</body>")
        snap(page)
        while S["setup"]:
            try:
                c = CMDS.get(timeout=1)
            except queue.Empty:
                if S["held_at"] and time.time() - S["held_at"] > 25:
                    try:
                        page.mouse.up()
                    except Exception:
                        pass
                    S["held_at"] = 0
                snap(page)  # show loading bars and progress without needing a tap
                continue
            try:
                handle(page, ctx, c)
            except Exception as e:
                log(f"setup action failed: {str(e)[:100]}")
            snap(page)
        browser.close()


def worker() -> None:
    last_alert = {}
    while True:
        try:
            if S["setup"]:
                run_setup()
            elif S["scan_now"]:
                run_scan_once()
            elif S["done"]:
                time.sleep(2)
            else:
                run_watch(last_alert)
        except Exception as e:
            S["scan_now"] = False
            log(f"browser error, retrying in 20s: {str(e).split(chr(10))[0][:120]}")
            time.sleep(20)


# ---------------- web ----------------
app = Flask(__name__)
FAILS = collections.deque(maxlen=50)


@app.before_request
def auth():
    now = time.time()
    if sum(1 for t in FAILS if now - t < 600) >= 10:
        return Response("Too many failed logins. Try again in 10 minutes.", 429)
    a = request.authorization
    if not a:
        return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="ps5bot"'})
    ok = (hmac.compare_digest((a.username or "").encode(), DASH_USER.encode())
          and hmac.compare_digest((a.password or "").encode(), DASH_PASS.encode()))
    if not ok:
        FAILS.append(now)
        return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="ps5bot"'})


@app.after_request
def no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/api/status")
def status():
    with lock:
        sites = []
        for s in derive():
            state = dict(st(s["id"]))
            if not s["url"] and state["status"] == "pending":
                state.update(status="finding", detail="Looking for the right product page...")
            sites.append({"id": s["id"], "name": s["name"], "url": s["url"], "source": s["source"],
                          "max_price": s["max_price"], "slug": slug(s["id"]), **state})
        return jsonify(paused=S["paused"], done=S["done"], result=S["result"], round=S["round"],
                       dry_run=S["dry_run"], setup=S["setup"], session=STATE_FILE.exists(), speed=speed(), workers=workers(), proxy=proxy_label(), proxy_on=bool(CFG.get("proxy_on", True)),
                       scan_now=S["scan_now"], last_scan=S["last_scan"], active=len(sites),
                       scan_hours=SCAN_EVERY / 3600, sites=sites, log=list(LOG)[:60])


@app.get("/api/config")
def get_config():
    with lock:
        models = [{"key": k, "label": m["label"], "msrp_new": m["cap_new"], "msrp_refurb": m["cap_refurb"],
                   **CFG["models"][k]} for k, m in MODELS.items()]
        retailers = [{"name": r["name"], "tag": r["tag"], "notes": r["notes"], "links": r["links"],
                      "refurb": bool(r.get("search_refurb")),
                      "enabled": CFG["retailers"].get(r["name"], True)} for r in RETAILERS]
        pages = [{"id": s["id"], "name": s["name"], "url": s["url"], "source": s["source"]}
                 for s in derive()]
    return jsonify(models=models, retailers=retailers, pages=pages)


def parse_cap(v):
    if v in (None, ""):
        return None
    cap = round(float(v), 2)
    if not 100 <= cap <= 2000:
        raise ValueError("price cap must be between 100 and 2000")
    return cap


def valid_url(u, domain) -> bool:
    if not isinstance(u, str) or len(u) > 800:
        return False
    p = urlparse(u.strip())
    host = (p.hostname or "").lower()
    return p.scheme == "https" and (host == domain or host.endswith("." + domain))


@app.post("/api/config")
def set_config():
    d = request.get_json(silent=True) or {}
    op = d.get("op")
    try:
        with lock:
            if op == "model":
                m = CFG["models"].get(d.get("model"))
                if m is None:
                    abort(400)
                if "enabled" in d:
                    m["enabled"] = bool(d["enabled"])
                for f in ("cap_new", "cap_refurb"):
                    if f in d:
                        m[f] = parse_cap(d[f])
            elif op == "retailer":
                if d.get("name") not in RET:
                    abort(400)
                CFG["retailers"][d["name"]] = bool(d.get("enabled"))
            elif op in ("link", "relink"):
                s = next((s for s in derive() if s["id"] == d.get("id")), None)
                if s is None:
                    abort(404)
                if op == "link":
                    if not valid_url(d.get("url"), RET[s["retailer"]]["domain"]):
                        abort(400)
                    CFG["urls"][s["id"]] = {"url": d["url"].strip(), "source": "manual",
                                            "found": int(time.time())}
                    STREAK[s["id"]] = 0
                else:
                    CFG["urls"].pop(s["id"], None)  # back to the built-in page, or search again
                    RESOLVE_TRY[s["id"]] = 0
                    STREAK[s["id"]] = 0
            else:
                abort(400)
            save_config()
    except ValueError as e:
        return Response(str(e), 400)
    return jsonify(ok=True)


@app.post("/api/control")
def control():
    d = request.get_json(silent=True) or {}
    action = d.get("action")
    if action == "start":
        if not STATE_FILE.exists():
            abort(409)
        S["paused"], S["setup"] = False, False
    elif action == "stop":
        S["paused"] = True
    elif action in ("proxy_on", "proxy_off"):
        with lock:
            CFG["proxy_on"] = action == "proxy_on"
            save_config()
    elif action == "workers":
        try:
            v = int(d.get("value"))
        except (TypeError, ValueError):
            abort(400)
        if not 1 <= v <= 4:
            abort(400)
        with lock:
            CFG["workers"] = v
            save_config()
    elif action in ("speed_fast", "speed_normal"):
        with lock:
            CFG["speed"] = "fast" if action == "speed_fast" else "normal"
            save_config()
    elif action == "dry_run_on":
        S["dry_run"] = True
    elif action == "dry_run_off":
        S["dry_run"] = False
    elif action == "reset":
        PURCHASE_FILE.unlink(missing_ok=True)
        S["done"], S["result"], S["paused"] = False, "", True
    elif action == "scan":
        if S["setup"]:
            abort(409)
        S["scan_now"] = True
    elif action == "setup_start":
        S["paused"], S["setup"] = True, True
    elif action == "setup_end":
        S["setup"] = False
        while not CMDS.empty():
            CMDS.get_nowait()
    else:
        abort(400)
    log(f"control: {action}")
    return jsonify(ok=True)


KEYS = {"Enter", "Tab", "Backspace", "Escape", "ArrowDown", "ArrowUp"}


@app.post("/api/setup")
def setup_cmd():
    d = request.get_json(silent=True) or {}
    c = d.get("cmd")
    if not S["setup"]:
        abort(409)
    try:
        if c == "open" and site_by_id(d.get("site")):
            msg = {"cmd": c, "site": d["site"]}
        elif c in ("tap", "down"):
            msg = {"cmd": c, "x": float(d["x"]), "y": float(d["y"])}
        elif c == "type" and isinstance(d.get("text"), str) and len(d["text"]) <= 200:
            msg = {"cmd": c, "text": d["text"]}
        elif c == "key" and d.get("key") in KEYS:
            msg = {"cmd": c, "key": d["key"]}
        elif c == "scroll" and d.get("dy") in (-500, 500):
            msg = {"cmd": c, "dy": d["dy"]}
        elif c in ("back", "save", "myip", "up"):
            msg = {"cmd": c}
        else:
            abort(400)
    except (KeyError, ValueError, TypeError):
        abort(400)
    CMDS.put(msg)
    return jsonify(ok=True)


@app.get("/live.png")
def live():
    if not LIVE_FILE.exists():
        abort(404)
    return send_file(LIVE_FILE, mimetype="image/png", max_age=0)


@app.get("/shot/<name>.png")
def get_shot(name):
    path = SHOTS / f"{slug(name)}.png"
    if name.startswith("_") or not path.exists():
        abort(404)
    return send_file(path, mimetype="image/png", max_age=0)


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>PS5 Bot</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--tx:#14181f;--mut:#667085;--bd:#e4e7ec;--ok:#12805c;--warn:#b54708;--bad:#c01048;--run:#175cd3}
@media(prefers-color-scheme:dark){:root{--bg:#0e1116;--card:#181c23;--tx:#eef0f3;--mut:#98a2b3;--bd:#2a303a;--ok:#4cd0a0;--warn:#f5a85a;--bad:#ff7a9c;--run:#7aa7ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.4 system-ui,sans-serif;padding:max(12px,env(safe-area-inset-top)) 12px max(12px,env(safe-area-inset-bottom))}
.wrap{max-width:560px;margin:0 auto}h1{font-size:18px;margin:14px 0 8px}
.tabs{display:flex;gap:6px;position:sticky;top:0;background:var(--bg);padding:6px 0;z-index:2}
.tabs button{flex:1;padding:10px 6px;font-size:14px}.tabs button.on{background:var(--run);color:#fff;border-color:var(--run)}
.banner{padding:12px 14px;border-radius:12px;font-weight:600;color:#fff;margin-bottom:10px}
.banner.run{background:var(--run)}.banner.warn{background:var(--warn)}.banner.ok{background:var(--ok)}
.pill{display:inline-block;padding:3px 9px;border-radius:99px;font-size:12px;border:1px solid var(--bd);color:var(--mut)}.pill.live{color:var(--bad);border-color:var(--bad);font-weight:600}
.row{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0;align-items:center}
button,select,input[type=text],input[type=password],input[type=number],a.btn{flex:1;min-width:90px;padding:12px;border-radius:10px;border:1px solid var(--bd);background:var(--card);color:var(--tx);font-size:16px;text-align:center;text-decoration:none;display:block}
input[type=checkbox]{width:20px;height:20px;vertical-align:middle;margin-right:8px}
button:disabled{opacity:.5}
.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:12px;margin:8px 0}
.top{display:flex;justify-content:space-between;gap:8px;align-items:center}.name{font-weight:600}
.badge{font-size:12px;padding:2px 8px;border-radius:99px;border:1px solid var(--bd);white-space:nowrap}
.s-in_stock,.s-bought{color:var(--ok);border-color:var(--ok)}.s-error,.s-over_cap,.s-blocked,.s-mismatch,.s-no_link{color:var(--bad);border-color:var(--bad)}.s-unknown,.s-unverified,.s-finding{color:var(--warn);border-color:var(--warn)}.s-out{color:var(--mut)}
.mut{color:var(--mut);font-size:13px;margin-top:4px;word-break:break-word}a{color:var(--run)}
ul{margin:6px 0 0;padding-left:18px;font-size:14px}
.capbox{flex:1;min-width:130px}.capbox label{display:block;font-size:12px;color:var(--mut);margin-bottom:2px}
#live{-webkit-touch-callout:none;-webkit-user-select:none;user-select:none;width:100%;border:1px solid var(--bd);border-radius:10px;display:block;background:#fff;touch-action:manipulation}
pre{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:10px;font-size:12px;overflow-x:auto;max-height:260px;white-space:pre-wrap;word-break:break-word}
#off{display:none;background:var(--bad);color:#fff;padding:8px;border-radius:8px;margin-bottom:8px}
.sm{flex:0 0 auto;min-width:0;padding:8px 12px;font-size:14px}
</style></head><body><div class="wrap">
<h1>PS5 restock bot</h1><div id="off">Connection lost, retrying...</div>
<div class="tabs"><button data-t="monitor" class="on">Monitor</button><button data-t="models">Models</button><button data-t="retailers">Retailers</button></div>

<section id="t-monitor">
<div id="banner" class="banner run">Loading...</div>
<span id="mode" class="pill"></span> <span id="sess" class="pill"></span> <span id="scan" class="pill"></span>
<div class="row"><button id="bp"></button><button id="bd"></button></div>
<div class="row"><button id="sc"></button></div>
<div class="row"><button id="spd"></button></div>
<div class="mut" id="spdnote"></div>
<div class="row" id="pxrow" style="display:none"><button id="px"></button></div>
<div class="mut" id="pxnote"></div>
<div class="row"><select id="wk"><option value="1">1 browser (checks pages one by one)</option><option value="2">2 browsers in parallel</option><option value="3">3 browsers in parallel</option><option value="4">4 browsers in parallel</option></select></div>
<div class="mut">More browsers = every retailer checked at the same time. Each one needs about 0.3GB of memory, and the change applies the next time you tap Start. 3+ browsers needs the 4GB machine in fly.toml.</div>
<div id="sites"></div>
<h1>Log in to retailers</h1>
<div class="card"><div class="mut">Opens a private remote browser on the server. Tap the picture to click, use the box to type. Nothing you type is stored or logged; only the login cookies are saved.</div>
<div class="row"><button id="su"></button></div>
<div id="setup" style="display:none">
<div class="row"><select id="site"></select><button id="open">Open</button></div>
<img id="live" alt="remote browser">
<div class="row"><input id="txt" type="text" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="Type here, then Send"><button id="send">Send</button></div>
<label class="mut"><input type="checkbox" id="mask"> Hide text (passwords)</label>
<div class="row"><button data-k="Enter">Enter</button><button data-k="Tab">Tab</button><button data-k="Backspace">Delete</button></div>
<div class="row"><button id="up">Scroll up</button><button id="dn">Scroll down</button><button id="back">Back</button></div>
<div class="row"><button id="hold">Hold mode: OFF</button><button id="rel">Release</button></div>
<div class="mut">For a "press and hold" check: turn Hold mode on, tap and keep the button pressed on the picture, watch the bar fill, then tap Release. It lets go by itself after 25 seconds.</div>
<div class="row"><button id="myip">Check my IP</button><button id="save">Save session</button></div></div></div>
<h1>Log</h1><pre id="log"></pre>
</section>

<section id="t-models" hidden>
<h1>Which PlayStation to buy</h1>
<div class="mut">Tick the models you want and set the most you will pay. Leave a price blank to skip that condition. The bot finds the right product page at each ticked retailer by itself. After one successful purchase it stops.</div>
<div id="models"></div>
<h1>Pages it will watch</h1>
<div id="pages"></div>
</section>

<section id="t-retailers" hidden>
<h1>Where to buy a PS5</h1>
<div class="card"><div class="name">Retail price check</div><div id="msrp" class="mut"></div>
<div class="mut">Anything well above these is almost always a third-party reseller. Tick the retailers you want watched.</div></div>
<div id="retailers"></div>
</section>
</div>
<script>
const $=s=>document.querySelector(s);
const el=(t,c,x)=>{const e=document.createElement(t);if(c)e.className=c;if(x!==undefined)e.textContent=x;return e};
const ago=t=>{if(!t)return'never';const s=Math.round(Date.now()/1000-t);return s<60?s+'s ago':s<3600?Math.round(s/60)+'m ago':Math.round(s/3600)+'h ago'};
const money=v=>v?'$'+Number(v).toFixed(2):'not set';
const SRC={auto:'found automatically',manual:'link set by you',catalog:'built-in Sony page'};
let cur={},CFGD=null;
const J={'Content-Type':'application/json'};

document.querySelectorAll('.tabs button').forEach(b=>b.onclick=()=>{
 document.querySelectorAll('.tabs button').forEach(x=>x.classList.toggle('on',x===b));
 ['monitor','models','retailers'].forEach(t=>$('#t-'+t).hidden=(t!==b.dataset.t));
 if(b.dataset.t!=='monitor')loadCfg();window.scrollTo(0,0)});

async function control(a){await fetch('/api/control',{method:'POST',headers:J,body:JSON.stringify({action:a})});load()}
async function cmd(c,x={}){await fetch('/api/setup',{method:'POST',headers:J,body:JSON.stringify({cmd:c,...x})})}
async function cfgOp(op,x={}){const r=await fetch('/api/config',{method:'POST',headers:J,body:JSON.stringify({op,...x})});
 if(!r.ok){alert(r.status==400?'That value was not accepted. Links must be https and on the same retailer; prices 100-2000.':'Could not save.')}
 await loadCfg();load()}
$('#bp').onclick=()=>{if(cur.done){if(confirm('Reset lets the bot buy another console. Only do this if you want one more. Continue?'))control('reset')}else control(cur.paused?'start':'stop')};
$('#bd').onclick=()=>{if(cur.dry_run){if(confirm('Switch to LIVE? The bot will place real orders.'))control('dry_run_off')}else control('dry_run_on')};
$('#sc').onclick=()=>control('scan');
$('#wk').onchange=()=>fetch('/api/control',{method:'POST',headers:J,body:JSON.stringify({action:'workers',value:+$('#wk').value})}).then(load);
$('#px').onclick=()=>control(cur.proxy_on?'proxy_off':'proxy_on');
$('#spd').onclick=()=>control(cur.speed==='fast'?'speed_normal':'speed_fast');
$('#su').onclick=()=>control(cur.setup?'setup_end':'setup_start');
$('#open').onclick=()=>cmd('open',{site:$('#site').value});
$('#send').onclick=async()=>{const t=$('#txt').value;if(!t)return;await cmd('type',{text:t});$('#txt').value=''};
$('#mask').onchange=e=>{$('#txt').type=e.target.checked?'password':'text'};
document.querySelectorAll('[data-k]').forEach(b=>b.onclick=()=>cmd('key',{key:b.dataset.k}));
$('#up').onclick=()=>cmd('scroll',{dy:-500});$('#dn').onclick=()=>cmd('scroll',{dy:500});
$('#myip').onclick=()=>cmd('myip');$('#back').onclick=()=>cmd('back');$('#save').onclick=()=>cmd('save');
let holdMode=false;
$('#hold').onclick=()=>{holdMode=!holdMode;$('#hold').textContent='Hold mode: '+(holdMode?'ON':'OFF')};
$('#rel').onclick=()=>cmd('up');
$('#live').onclick=e=>{const i=e.target,r=i.getBoundingClientRect();
cmd(holdMode?'down':'tap',{x:(e.clientX-r.left)*i.naturalWidth/r.width,y:(e.clientY-r.top)*i.naturalHeight/r.height})};

function render(d){cur=d;const b=$('#banner');
b.className='banner '+(d.done?'ok':(d.paused||!d.active)?'warn':'run');
b.textContent=d.done?('Finished: '+d.result):d.setup?'Setup mode (bot stopped)':!d.active?'Nothing selected: tick a model (Models) and a retailer (Retailers)':d.paused?'Stopped':'Watching '+d.active+' page(s) - round '+d.round;
const m=$('#mode');m.textContent=d.dry_run?'DRY RUN (no order placed)':'LIVE (places real orders)';m.className='pill'+(d.dry_run?'':' live');
$('#sess').textContent=d.session?'logins saved':'no logins saved yet';
$('#scan').textContent='auto-scan every '+d.scan_hours+'h, last '+ago(d.last_scan);
$('#bp').textContent=d.done?'Reset':d.paused?'Start':'Stop';$('#bp').disabled=!d.done&&d.paused&&!d.session;
$('#bd').textContent=d.dry_run?'Switch to LIVE':'Switch to dry run';
$('#sc').textContent=d.scan_now?'Scanning pages...':'Scan pages now';$('#sc').disabled=d.scan_now||d.setup||!d.active;
if(document.activeElement!==$('#wk'))$('#wk').value=d.workers;
$('#pxrow').style.display=d.proxy?'flex':'none';$('#px').textContent=d.proxy_on?'Proxy ON (tap to turn off)':'Proxy OFF (tap to turn on)';
$('#pxnote').textContent=d.proxy?('Proxy '+d.proxy+(d.proxy_on?' is used by every browser, including the login browser. Applies next Start.':' is set but switched off.')):'No proxy set. Traffic leaves from the Fly server address.';
$('#spd').textContent=d.speed==='fast'?'Fast mode ON (tap for normal)':'Normal speed (tap for fast mode)';
$('#spdnote').textContent=d.speed==='fast'?'Checks every few seconds, loads pages without images. Faster, but retailers may block you; the bot backs off if they do.':'Checks each page about once a minute. Gentler on retailers.';
$('#su').textContent=d.setup?'Exit login mode':'Open login browser';
$('#setup').style.display=d.setup?'block':'none';
const withUrl=d.sites.filter(s=>s.url),sel=$('#site'),ids=withUrl.map(s=>s.id).join();
if(sel.dataset.ids!==ids){sel.dataset.ids=ids;sel.replaceChildren();withUrl.forEach(s=>{const o=el('option',null,s.name);o.value=s.id;sel.append(o)})}
const box=$('#sites');box.replaceChildren();
d.sites.forEach(s=>{const c=el('div','card'),t=el('div','top');
const nm=s.url?el('a','name',s.name):el('span','name',s.name);
if(s.url){nm.href=s.url;nm.target='_blank';nm.rel='noopener noreferrer'}
t.append(nm,el('span','badge s-'+s.status,s.status.replace('_',' ')));c.append(t);
c.append(el('div','mut',(s.detail||'-')+' | cap '+money(s.max_price)+(s.url?' | checked '+ago(s.checked):'')));
if(s.url){c.append(el('div','mut','Found: button "'+(s.add_label||'not seen yet')+'", price '+(s.price?'$'+s.price:'not seen')+' | full scan '+ago(s.scanned)));
if(s.shot){const l=el('a','mut','view screenshot ('+ago(s.shot)+')');l.href='/shot/'+s.slug+'.png?t='+s.shot;l.target='_blank';c.append(l)}}
box.append(c)});
$('#log').textContent=d.log.join('\\n')}
async function load(){try{const r=await fetch('/api/status');render(await r.json());$('#off').style.display='none'}catch(e){$('#off').style.display='block'}}

function renderCfg(){const d=CFGD;
 const mb=$('#models');mb.replaceChildren();
 d.models.forEach(m=>{const c=el('div','card'),top=el('div','top'),lab=el('label','name');
  const cb=document.createElement('input');cb.type='checkbox';cb.checked=m.enabled;
  cb.onchange=()=>cfgOp('model',{model:m.key,enabled:cb.checked});
  lab.append(cb,document.createTextNode(m.label));top.append(lab);c.append(top);
  c.append(el('div','mut','Sony US price: '+money(m.msrp_new)+' new'+(m.msrp_refurb?' | '+money(m.msrp_refurb)+' certified refurbished':' | refurbished price not confirmed')));
  const row=el('div','row');
  [['cap_new','Max price - new'],['cap_refurb','Max price - refurbished']].forEach(([f,t])=>{
   const w=el('div','capbox');w.append(el('label',null,t));
   const i=document.createElement('input');i.type='number';i.step='0.01';i.inputMode='decimal';i.placeholder='not buying';i.value=m[f]??'';
   i.onchange=()=>cfgOp('model',{model:m.key,[f]:i.value});w.append(i);row.append(w)});
  c.append(row);mb.append(c)});
 const pb=$('#pages');pb.replaceChildren();
 if(!d.pages.length)pb.append(el('div','mut','Nothing yet. Tick a model above and a retailer on the Retailers tab.'));
 d.pages.forEach(p=>{const c=el('div','card');c.append(el('div','name',p.name));
  if(p.url){const a=el('a','mut',p.url.length>64?p.url.slice(0,64)+'...':p.url);a.href=p.url;a.target='_blank';a.rel='noopener noreferrer';c.append(a);
   c.append(el('div','mut',SRC[p.source]||''))}
  else c.append(el('div','mut','Looking for the right product page automatically...'));
  const row=el('div','row');
  const f=el('button','sm','Find again');f.onclick=()=>cfgOp('relink',{id:p.id});
  const s=el('button','sm','Set link');s.onclick=()=>{const u=prompt('Paste the exact product page link (https):');if(u)cfgOp('link',{id:p.id,url:u.trim()})};
  row.append(f,s);c.append(row);pb.append(c)});
 $('#msrp').textContent=d.models.map(m=>m.label+': '+money(m.msrp_new)).join(' | ');
 const rb=$('#retailers');rb.replaceChildren();
 d.retailers.forEach(r=>{const c=el('div','card'),top=el('div','top'),lab=el('label','name');
  const cb=document.createElement('input');cb.type='checkbox';cb.checked=r.enabled;
  cb.onchange=()=>cfgOp('retailer',{name:r.name,enabled:cb.checked});
  lab.append(cb,document.createTextNode(r.name));top.append(lab,el('span','badge',r.tag));c.append(top);
  const ul=el('ul');r.notes.forEach(n=>ul.append(el('li',null,n)));if(r.refurb)ul.append(el('li',null,'Certified refurbished consoles are available here.'));c.append(ul);
  const row=el('div','row');r.links.forEach(([t,u])=>{const a=el('a','btn',t);a.href=u;a.target='_blank';a.rel='noopener noreferrer';row.append(a)});
  c.append(row);rb.append(c)})}
async function loadCfg(){try{CFGD=await (await fetch('/api/config')).json();renderCfg()}catch(e){}}
function refreshLive(){if(!cur.setup)return;const i=new Image();i.onload=()=>{$('#live').src=i.src};i.src='/live.png?t='+Date.now()}
load();loadCfg();setInterval(load,2500);setInterval(refreshLive,1000);
</script></body></html>"""


if __name__ == "__main__":
    CFG.update(load_config())
    with lock:
        if not CONFIG_FILE.exists():
            save_config()
    load_profile()
    if PURCHASE_FILE.exists():
        S["done"], S["paused"] = True, True
        try:
            S["result"] = "Order already placed at " + json.loads(PURCHASE_FILE.read_text()).get("site", "a retailer")
        except Exception:
            S["result"] = "Order already placed"
    threading.Thread(target=worker, daemon=True).start()
    log(f"Dashboard on :{PORT}")
    serve(app, host="0.0.0.0", port=PORT, threads=6)
