#!/usr/bin/env python3
"""Daily GitHub Actions refresh — best-effort asking prices for every asset
that carries a `ci` block in data.json: Cars.com medians for the cars, and
(since 2026-07-20) Chrono24 lowest-credible asks for the watches
(`ci.type == "chrono24"`). The 12Cilindri group and the personalized 997.2
FMV are NOT touched here — those only move when the local trackers publish.

Resilient by design: if a source blocks the runner or returns too few prices,
that asset keeps its last-good point. Run by .github/workflows/refresh.yml.
"""
import json, os, re, statistics, subprocess, sys, urllib.request
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data.json")
PRICE_RE = re.compile(r"\$([0-9]{2,3},[0-9]{3})")
# CarGurus embeds each listing as JSON with an integer `price`. Parsing that
# instead of page-wide "$NN,NNN" text avoids picking up filter-dropdown values,
# and yields ~8x more real listings per page.
CARGURUS_PRICE_RE = re.compile(r'"price"\s*:\s*([0-9]{4,7})(?:\.0)?\b')
TODAY = datetime.now(timezone.utc).strftime("%Y-%m-%d")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
     "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
VIEWPORT = {"width": 1400, "height": 1000}


def prices_in_window(html, lo, hi):
    out = []
    for m in PRICE_RE.findall(html):
        v = int(m.replace(",", "")) / 1000.0   # -> $000s
        if lo <= v <= hi:
            out.append(v)
    return out


def value_n_days_ago(series, days):
    if not series:
        return None
    cutoff = (datetime.strptime(series[-1]["date"], "%Y-%m-%d") - timedelta(days=days)).strftime("%Y-%m-%d")
    prior = [p for p in series if p["date"] <= cutoff]
    return prior[-1]["price"] if prior else None


def pct(cur, base):
    return round((cur / base - 1) * 100, 1) if (cur and base) else None


BAT_JSON_RE = re.compile(r"auctionsCompletedInitialData\s*=\s*(\{.*?\});", re.S)
YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")


def comp_tag(title, rules):
    """First matching rule from a `bat.tags` list wins. A rule matches when all
    its `match` substrings appear in the title AND the title's model year falls
    inside its year_min/year_max (e.g. the R8: '6-speed' → Gated 6MT, otherwise
    ≤2013 → R-tronic, ≥2014 → S-tronic)."""
    tl = title.lower()
    ym = YEAR_RE.search(title)
    yr = int(ym.group(0)) if ym else None
    for r in rules:
        if r.get("match") and not all(w.lower() in tl for w in r["match"]):
            continue
        if (r.get("year_min") or r.get("year_max")) and yr is None:
            continue
        if yr is not None and not (r.get("year_min", 0) <= yr <= r.get("year_max", 9999)):
            continue
        return r["label"]
    return None


def bat_recent_sold(page, bat):
    """Median of recent Bring a Trailer SOLD results for a `bat` block, plus the
    individual comps behind it (for the dashboard's expanded card view).

    Reserve-not-met ('Bid to') results are excluded. Titles are filtered by
    include/exclude keyword lists and an optional model-year range, prices by
    the lo/hi window ($k, same convention as `ci`). The window widens until it
    has enough sales: 90d needs 3, 180d needs 2, 365d takes 1. Returns
    (sold_dict, comps) — comps is every matching sale in the last 365d (newest
    first, capped at 40), each tagged via `bat.tags` when rules are configured.
    """
    page.goto(bat["url"], wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(1500)
    m = BAT_JSON_RE.search(page.content())
    if not m:
        return None, []
    items = json.loads(m.group(1)).get("items", [])
    inc = [w.lower() for w in bat.get("include", [])]
    exc = [w.lower() for w in bat.get("exclude", [])]
    now = datetime.now(timezone.utc).timestamp()
    sold = []
    for it in items:
        title = it.get("title") or ""
        tl = title.lower()
        st = it.get("sold_text") or ""
        if "sold for" not in st.lower():
            continue                                  # reserve not met / withdrawn
        if inc and not all(w in tl for w in inc):
            continue
        if any(w in tl for w in exc):
            continue
        ym = YEAR_RE.search(title)
        if ym and not (bat.get("year_min", 0) <= int(ym.group(0)) <= bat.get("year_max", 9999)):
            continue
        pm = re.search(r"\$([0-9,]+)", st)
        ts = it.get("timestamp_end") or 0
        if not pm or not ts:
            continue
        v = int(pm.group(1).replace(",", ""))
        if not (bat["lo"] <= v / 1000.0 <= bat["hi"]):
            continue
        sold.append((ts, v, it))
    comps = []
    for ts, v, it in sorted(sold, reverse=True)[:40]:
        if now - ts > 365 * 86400:
            break
        c = {"date": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d"),
             "price": v, "title": it.get("title"), "url": it.get("url")}
        t = comp_tag(it.get("title") or "", bat.get("tags", []))
        if t:
            c["tag"] = t
        comps.append(c)
    for days, need in ((90, 3), (180, 2), (365, 1)):
        w = [(ts, v, it) for ts, v, it in sold if now - ts <= days * 86400]
        if len(w) >= need:
            ts, v, it = max(w)                      # newest sale in the window → the linkable comp
            return {"median": round(statistics.median([x[1] for x in w])), "n": len(w),
                    "days": days, "updated": TODAY, "src": "bat",
                    "latest": {"url": it.get("url"), "title": it.get("title"), "price": v,
                               "date": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")}}, comps
    return None, comps


# One price per listing card, keyed by the listing id in the href (each card
# carries 2+ anchors to the same listing, so a page-wide regex double-counts).
CHRONO24_JS = """
() => {
  const out = {};
  for (const a of document.querySelectorAll("a[href*='--id']")) {
    const idm = a.href.match(/--id(\\d+)/);
    if (!idm) continue;
    const pm = a.innerText.match(/\\$\\s?([0-9][0-9,]{4,})/);
    if (pm && !(idm[1] in out)) out[idm[1]] = parseInt(pm[1].replace(/,/g, ''));
  }
  return out;
}
"""


def chrono24_prices(browser, ci):
    """Per-listing asks (raw dollars, ascending) from a Chrono24 search page.

    Fresh context per attempt: the second navigation in a shared context
    reliably trips Cloudflare's challenge, while a fresh one usually sails
    through. If challenged anyway, the challenge JS gets up to 30s to clear
    itself, and the whole fetch is retried a couple of times.
    """
    for attempt in range(3):
        ctx = browser.new_context(user_agent=UA, viewport=VIEWPORT, locale="en-US",
                                  timezone_id="America/Los_Angeles")
        page = ctx.new_page()
        try:
            page.goto(ci["url"], wait_until="domcontentloaded", timeout=60000)
            for _ in range(15):
                if "just a moment" not in (page.title() or "").lower():
                    break
                page.wait_for_timeout(2000)
            page.wait_for_timeout(3500)
            title = page.title()
            listing = page.evaluate(CHRONO24_JS)
        finally:
            ctx.close()
        vals = sorted(v for v in listing.values() if ci["lo"] <= v / 1000.0 <= ci["hi"])
        if vals:
            return vals
        print(f"  chrono24 attempt {attempt + 1}: 0 listings (title={title!r})")
    return []


def cargurus_prices(ci):
    """Sorted in-window listing prices (raw dollars) from a CarGurus SEO page."""
    req = urllib.request.Request(ci["url"], headers={
        "User-Agent": UA, "Accept": "text/html,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9", "Accept-Encoding": "identity"})
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            html = r.read().decode("utf-8", "ignore")
    except Exception as e:
        print(f"  cargurus fetch failed: {e.__class__.__name__}")
        return []
    lo, hi = ci["lo"] * 1000, ci["hi"] * 1000
    return sorted(v for v in (int(m) for m in CARGURUS_PRICE_RE.findall(html)) if lo <= v <= hi)


def watch_headline(vals):
    """Headline = lowest credible ask — the local Selenium tracker's rule:
    MAD-filter outliers, then take the lowest unless it sits >8% below the
    second-lowest (a likely mispriced/gray listing), in which case take that."""
    med = statistics.median(vals)
    mad = statistics.median([abs(v - med) for v in vals])
    kept = sorted(v for v in vals
                  if mad == 0 or abs(0.6745 * (v - med) / mad) <= 3.5) or [round(med)]
    if len(kept) >= 2 and (kept[1] - kept[0]) / kept[0] > 0.08:
        return kept[1]
    return kept[0]


# ── Smoothed asking price (CarGurus assets only) ──────────────────────────────
# One CarGurus page is a small, reshuffled sample of the listings, so the daily
# median jumps 6-12% day to day with no market move behind it (R8: $86k, $135k,
# $85k on three consecutive days). The headline ask is therefore the median of
# the last SMOOTH_K daily readings, none older than SMOOTH_DAYS.
# Walk-forward check on the stored history (2026-11-09, predict the next reading
# from the past only, mean abs error, last reading -> 7-reading median):
#   R8 16.3% -> 10.1%, 992 GT3T 5.9% -> 4.5%, 991.1 GTS 8.5% -> 6.9%,
#   V12 Vantage S 15.6% -> 13.1%, V12 Vantage 6MT 13.2% -> 13.3% (tie).
# The same test says the opposite for the Chrono24 watches and the locally
# published trackers (their last reading is the better predictor), so those are
# deliberately NOT smoothed. The raw daily readings stay in `series` untouched.
SMOOTH_K, SMOOTH_DAYS = 7, 14


def _d(s):
    return datetime.strptime(s, "%Y-%m-%d")


def smoothed_ask(series, upto=None):
    """(median, n) of the last SMOOTH_K readings dated <= `upto` (default: the
    newest reading) and within SMOOTH_DAYS of the newest of them. (None, 0) when
    there is no reading that early."""
    pts = [p for p in series if upto is None or p["date"] <= upto]
    if not pts:
        return None, 0
    floor = (_d(pts[-1]["date"]) - timedelta(days=SMOOTH_DAYS)).strftime("%Y-%m-%d")
    w = [p["price"] for p in pts[-SMOOTH_K:] if p["date"] >= floor]
    return round(statistics.median(w)), len(w)


def apply_smoothing(a):
    """Set ask_smooth / ask_smooth_n / smooth and recompute `change` from the
    smoothed level, so a 7d/30d chip compares two 7-reading medians rather than
    two single noisy pages. `all` stays anchored on the first stored reading."""
    s = a.get("series") or []
    if (a.get("ci") or {}).get("type") != "cargurus" or len(s) < 2:
        for k in ("ask_smooth", "ask_smooth_n", "smooth"):
            a.pop(k, None)
        return
    cur, n = smoothed_ask(s)
    a["ask_smooth"], a["ask_smooth_n"] = cur, n
    a["smooth"] = {"k": SMOOTH_K, "days": SMOOTH_DAYS}
    last = _d(s[-1]["date"])

    def back(days):
        v, _ = smoothed_ask(s, (last - timedelta(days=days)).strftime("%Y-%m-%d"))
        return pct(cur, v)
    a["change"] = {"d7": back(7), "d30": back(30), "d90": back(90),
                   "all": pct(cur, s[0]["price"])}


# ── Headline-value log: what moved since the last refresh ─────────────────────
# One entry per change of an asset's headline `value` (not one per run), so the
# page can show what actually moved over 7/30 days - including the cars mirrored
# from car-value-tracker, whose annual series cannot say. Append-only, capped.
VALUE_LOG_CAP = 800


def log_value(a):
    v = a.get("value")
    if v is None:
        return
    log = a.setdefault("value_log", [])
    if log and log[-1]["date"] == TODAY:
        log[-1]["value"] = v
        if len(log) > 1 and log[-2]["value"] == v:
            log.pop()                       # moved and moved back within the day
    elif not log or log[-1]["value"] != v:
        log.append({"date": TODAY, "value": v})
    del log[:-VALUE_LOG_CAP]


def value_days_ago(log, days):
    """Headline value `days` ago, or None when the log does not reach that far
    back (never extrapolate a window the history does not cover)."""
    cutoff = (_d(TODAY) - timedelta(days=days)).strftime("%Y-%m-%d")
    if not log or log[0]["date"] > cutoff:
        return None
    return [e for e in log if e["date"] <= cutoff][-1]["value"]


# Headline value: sold-weighted blend. Transactions beat asking prices (dealer asks
# on these cars run +10-46% over hammer), so the sold median dominates — weighted by
# how fresh the sold window is. Assets with no sold data fall back to the ask.
SOLD_WEIGHT = {90: 0.75, 180: 0.65, 365: 0.50}


ASK_STALE_DAYS = 14


def blended_value(a):
    s = a.get("sold")
    # An asking price that stopped updating is not evidence any more. Once it is
    # more than ASK_STALE_DAYS old, drop it out of the blend rather than quietly
    # anchoring the headline to a number from weeks ago.
    ask_age = None
    if a.get("updated"):
        try:
            ask_age = (datetime.strptime(TODAY, "%Y-%m-%d")
                       - datetime.strptime(a["updated"], "%Y-%m-%d")).days
        except ValueError:
            ask_age = None
    stale = ask_age is not None and ask_age > ASK_STALE_DAYS
    ask = a.get("ask_smooth") or a["latest"]
    how = f" ({a['ask_smooth_n']}-reading median)" if a.get("ask_smooth") else ""

    if s and s.get("median"):
        if stale:
            a["value"] = s["median"]
            a["value_note"] = f"BaT sold median only — asking price {ask_age}d stale"
        else:
            w = SOLD_WEIGHT.get(s.get("days"), 0.5)
            a["value"] = round(w * s["median"] + (1 - w) * ask)
            a["value_note"] = f"{int(w*100)}% sold ({s['days']}d) + {int((1-w)*100)}% asking{how}"
    else:
        a["value"] = ask
        a["value_note"] = (f"asking median{how} (no recent sold data)" if not stale
                           else f"asking median — {ask_age}d stale, no sold data")


def finalize(d):
    """Derived fields for every asset, recomputed from stored data on each run
    (so they self-heal after a local publish_trackers.py rewrite)."""
    for a in d["assets"]:
        if a.get("mirrored_from"):
            # sync_cvt.py owns these: value == latest == car-value-tracker's
            # figure, and its value_note says what that figure is. Running the
            # blend here used to relabel every BaT sold median "asking median
            # (no recent sold data)".
            log_value(a)
            vl = a.get("value_log", [])
            a.setdefault("change", {}).update({k: pct(a.get("value"), value_days_ago(vl, n))
                                for k, n in (("d7", 7), ("d30", 30), ("d90", 90))})
            continue
        apply_smoothing(a)
        blended_value(a)
        log_value(a)
    # Always re-sum: a stale ask dropping out of a blend moves `value` even on a
    # run where no source returned anything new.
    d["summary"]["portfolio_value"] = sum(a.get("value", a["latest"]) for a in d["assets"])


def main():
    with open(DATA) as f:
        d = json.load(f)

    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        print("Playwright unavailable:", e); return 0

    log, changed = [], False
    with sync_playwright() as p:
        # channel="chromium" = full Chromium in new-headless mode — a real
        # browser fingerprint that passes Cloudflare where the default
        # headless shell gets challenged. Fall back if it isn't installed.
        try:
            browser = p.chromium.launch(args=["--no-sandbox"], channel="chromium")
        except Exception:
            browser = p.chromium.launch(args=["--no-sandbox"])
        ctx = browser.new_context(user_agent=UA, viewport=VIEWPORT)
        page = ctx.new_page()
        for a in d["assets"]:
            # ── BaT sold-results median (assets with a `bat` block) ──
            bat = a.get("bat")
            if bat:
                try:
                    s, comps = bat_recent_sold(page, bat)
                    if comps and comps != a.get("comps"):
                        a["comps"] = comps
                        changed = True
                    if s:
                        if s != a.get("sold"):
                            changed = True
                        a["sold"] = s
                        ser = a.setdefault("sold_series", [])
                        pt = {"date": TODAY, "price": s["median"], "n": s["n"], "days": s["days"]}
                        if ser and ser[-1]["date"] == TODAY:
                            ser[-1] = pt
                        else:
                            ser.append(pt)
                        log.append(f"{a['short']}: BaT sold median ${s['median']:,} (n={s['n']} in {s['days']}d)")
                    else:
                        log.append(f"{a['short']}: no matching BaT solds — kept last-known")
                except Exception as e:
                    log.append(f"{a['short']}: BaT failed ({e.__class__.__name__}) — kept last-known")

            ci = a.get("ci")
            if not ci:
                continue
            try:
                if ci.get("type") == "chrono24":
                    vals_usd = chrono24_prices(browser, ci)
                    if len(vals_usd) < ci.get("min_n", 3):
                        log.append(f"{a['short']}: only {len(vals_usd)} listings — kept last-good ${a['latest']:,}")
                        continue
                    # perrun semantics (same as the local CSVs): headline =
                    # lowest credible ask, band = raw min/max of the sample
                    price, lo, hi = watch_headline(vals_usd), vals_usd[0], vals_usd[-1]
                    vals = vals_usd
                elif ci.get("type") == "cargurus":
                    # CarGurus answers a datacenter IP with plain HTTP (cars.com and
                    # chrono24 both return a Cloudflare interstitial), so no browser
                    # is needed. URL shape: /Cars/l-Used-<Make>-<Model>-<City>-d<model>_L<loc>
                    # — the _L code pins geography, otherwise the runner's IP
                    # geolocates it to Wyoming and returns the wrong inventory.
                    vals_usd = cargurus_prices(ci)
                    if len(vals_usd) < ci.get("min_n", 3):
                        log.append(f"{a['short']}: cargurus returned {len(vals_usd)} in-window prices — kept last-good ${a['latest']:,}")
                        continue
                    price = round(statistics.median(vals_usd))
                    lo = vals_usd[max(0, int(0.25 * (len(vals_usd) - 1)))]
                    hi = vals_usd[min(len(vals_usd) - 1, int(0.75 * (len(vals_usd) - 1)))]
                    vals = vals_usd
                else:
                    page.goto(ci["url"], wait_until="domcontentloaded", timeout=60000)
                    try:
                        page.wait_for_selector("[data-test='vehicleCard'], .vehicle-card, [class*='listing']", timeout=15000)
                    except Exception:
                        pass
                    page.wait_for_timeout(2500)
                    html = page.content()
                    vals = prices_in_window(html, ci["lo"], ci["hi"])
                    # min_n: rare variants (e.g. the ~100 US manual V12 Vantage S coupes)
                    # legitimately have 1-2 national listings, so 3 would freeze them forever
                    if len(vals) < ci.get("min_n", 3):
                        # Log enough to tell a bot-block from an empty result set: a
                        # challenge/deny page is short and has a giveaway title, while a
                        # genuinely empty search is full-size with 0 in-window prices.
                        log.append(f"{a['short']}: only {len(vals)} prices — kept last-good "
                                   f"${a['latest']:,} [title={page.title()!r} html={len(html)}b "
                                   f"any$={len(PRICE_RE.findall(html))}]")
                        continue
                    price = round(statistics.median(vals) * 1000)
                    lo = round(sorted(vals)[max(0, int(0.25 * (len(vals) - 1)))] * 1000)
                    hi = round(sorted(vals)[min(len(vals) - 1, int(0.75 * (len(vals) - 1)))] * 1000)
                pt = {"date": TODAY, "price": price, "n": len(vals), "lo": lo, "hi": hi, "src": "ci"}
                s = a["series"]
                if s and s[-1]["date"] == TODAY:
                    s[-1] = pt
                else:
                    s.append(pt)
                a["latest"], a["n_listings"] = price, len(vals)
                a["range_lo"], a["range_hi"], a["updated"] = lo, hi, TODAY
                a["points"] = len(s)
                a["change"] = {
                    "d7": pct(price, value_n_days_ago(s, 7)),
                    "d30": pct(price, value_n_days_ago(s, 30)),
                    "d90": pct(price, value_n_days_ago(s, 90)),
                    "all": pct(price, s[0]["price"]),
                }
                changed = True
                stat = "lowest ask" if ci.get("type") == "chrono24" else "median"
                log.append(f"{a['short']}: n={len(vals)} {stat} ${price:,}")
            except Exception as e:
                log.append(f"{a['short']}: failed ({e.__class__.__name__}) — kept last-good")
        browser.close()

    finalize(d)
    d["updated"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    with open(DATA, "w") as f:
        json.dump(d, f, indent=2)
    print("\n".join(log) or "no CI-enabled assets")
    print("changed:", changed)

    # Running this locally is the workaround for the two Cloudflare-blocked watch
    # sources: chrono24 answers a residential IP fine, it only refuses the CI
    # runner. The script itself never pushed (the workflow's commit step did), so
    # a local run only rewrote data.json on disk. --push closes that gap.
    if "--push" in sys.argv:
        # the repo holds data.json only in encrypted form (scripts/vault.py)
        enc = os.path.join(ROOT, "data.enc.json")
        subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "vault.py"), "seal"], check=True)
        if subprocess.run(["git", "diff", "--quiet", "--", enc], cwd=ROOT).returncode:
            msg = "data: local refresh " + datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
            for cmd in (["git", "add", enc], ["git", "commit", "-m", msg], ["git", "push"]):
                r = subprocess.run(cmd, cwd=ROOT)
                if r.returncode:
                    print(f"push aborted at: {' '.join(cmd)}"); break
            else:
                print("pushed — GitHub Pages will redeploy in ~1 min")
        else:
            print("--push: data.json unchanged, nothing to publish")

    # Staleness report. Every source failure above is caught and swallowed so one
    # dead scraper can't lose the whole run — which also means the job goes green
    # while assets quietly freeze. Print an explicit roll-up so that is visible.
    stale = []
    for a in d["assets"]:
        if not a.get("ci"):
            continue                      # local-tracker assets: staleness is by design
        age = (datetime.strptime(TODAY, "%Y-%m-%d")
               - datetime.strptime(a.get("updated", TODAY), "%Y-%m-%d")).days
        if age >= 3:
            stale.append(f"  {a['short']}: ask side {age}d old (last {a['updated']})")
    if stale:
        print(f"\n::warning::{len(stale)} CI-enabled asset(s) have a stale asking price")
        print("\n".join(stale))
    return 0


if __name__ == "__main__":
    sys.exit(main())
