#!/usr/bin/env python3
"""
Re-check the rows that page_lister.py reported as NOT OK.

Reads   C:\\Users\\preshaw\\Downloads\\files\\reports\\issues_2026-12-22.csv   (or the file you give with --input)
Opens every URL again in a REAL browser (same kind of check as when you open it by hand), waiting 1-2 s between
two hits to the same website so its firewall does not block you.

Needs page_lister.py in the SAME folder (it is used to say where on the page each link sits - "Found At").

Writes next to the input file:
  recheck_<date>.csv                 every row with the NEW result
  recheck_still_failing_<date>.csv   only rows that still fail (or need a manual look)

Result column:s
  WORKING          opens fine now
  STILL FAILING    real problem (404, DNS error, timeout, SSL error, 5xx ...) - also seen by the browser
  CHECK MANUALLY   the site refuses automated tools (HTTP 401/403/429, Facebook, X ...) - open it by hand

One-time setup:
    pip install playwright
    python -m playwright install chromium

Usage:
    python recheck_issues.py
    python recheck_issues.py --input "D:\\other\\issues_latest.csv"
    python recheck_issues.py --site 39 63          # only these site numbers
    python recheck_issues.py --show-browser        # watch it work (handy when a site shows a bot check)
    python recheck_issues.py --engine edge         # use the installed Microsoft Edge
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import logging
import random
import re
import sys
import time
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urldefrag, urlparse

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
BOT_CODES = (401, 403, 429, 999)
SOCIAL_HOSTS = ("facebook.com", "fb.com", "instagram.com", "linkedin.com", "x.com", "twitter.com",
                "wa.me", "whatsapp.com", "t.me")
SOCIAL_CODES = (400, 401, 403, 429, 999)
SOFT_ERROR_RE = re.compile(r"\b(404|403|502|503)\b|page not found|not found|access denied|forbidden|"
                           r"bad gateway|service unavailable", re.I)
OUT_COLS = ["Site #", "Site Name", "Page URL", "Type", "Old Status", "New Status", "Result", "HTTP",
            "Final URL", "Rechecked At", "Found On", "Found At"]

log = logging.getLogger("recheck")

try:                                   # "Found At" needs page_lister.py in the same folder as this script
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from page_lister import describe_where, locate_map
    HAVE_LOCATOR = True
except Exception:  # noqa
    try:
        from page_lister_v1 import describe_where, locate_map
        HAVE_LOCATOR = True
    except Exception:  # noqa
        HAVE_LOCATOR = False


# ------------------------------------------------------------------ input
def read_rows(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8-sig")
    first = text.splitlines()[0] if text else ""
    delim = max((",", "\t", ";"), key=first.count)
    rows = []
    for r in csv.DictReader(text.splitlines(), delimiter=delim):
        r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
        if r.get("Page URL", "").startswith("http"):
            rows.append(r)
    if not rows:
        sys.exit(f"No rows with a 'Page URL' column found in {path}")
    return rows


# ------------------------------------------------------------------ polite gap per website
class HostGate:
    """two requests to the same host start at least lo..hi seconds apart"""

    def __init__(self, lo: float, hi: float):
        self.lo, self.hi = lo, hi
        self.next_at: dict[str, float] = {}
        self.lock = asyncio.Lock()

    async def wait(self, url: str):
        host = urlparse(url).hostname or ""
        loop = asyncio.get_running_loop()
        async with self.lock:
            now = loop.time()
            slot = max(now, self.next_at.get(host, 0))
            self.next_at[host] = slot + random.uniform(self.lo, self.hi)
        if slot > now:
            await asyncio.sleep(slot - now)


# ------------------------------------------------------------------ browser
def classify_error(e: Exception) -> str:
    m = str(e)
    ml = m.lower()
    if "err_name_not_resolved" in ml:
        return "DNS Error"
    if "timeout" in ml or "timed_out" in ml or "timed out" in ml:
        return "Timeout"
    if "err_cert" in ml or "err_ssl" in ml or "ssl" in ml:
        return "SSL Error"
    if "err_too_many_redirects" in ml:
        return "Redirect Loop"
    if "err_connection" in ml or "err_internet" in ml or "err_proxy" in ml or "err_tunnel" in ml:
        return "Connection Error"
    m = re.search(r"net::(ERR_[A-Z_]+)", m)
    return m.group(1) if m else (type(e).__name__ + ": " + " ".join(str(e).split())[:80])


async def start_browser(engine: str, show: bool, proxy: str | None):
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    safe = ["--disable-extensions", "--no-first-run", "--no-default-browser-check"]
    own = [("Python's own Chromium", dict(headless=not show, args=safe))]
    edge = [("Microsoft Edge", dict(channel="msedge", headless=not show, args=safe))]
    attempts = {"chromium": own, "edge": edge}.get(engine, own + edge)
    browser, used, errors = None, None, []
    for label, opts in attempts:
        try:
            browser = await pw.chromium.launch(**opts)
            used = label
            break
        except Exception as e:  # noqa
            errors.append(f"- {label}: {' '.join(str(e).split())[:300]}")
            log.warning("Could not start %s - trying the next one...", label)
    if browser is None:
        await pw.stop()
        sys.exit("No browser could be started:\n" + "\n".join(errors) +
                 "\n\nRun once:  python -m playwright install chromium    (or use --engine edge)")
    ctx_opts = {"user_agent": UA, "viewport": {"width": 1366, "height": 768}, "locale": "en-US"}
    if proxy:
        ctx_opts["proxy"] = {"server": proxy}
    ctx = await browser.new_context(**ctx_opts)

    async def block_heavy(route):                 # images / fonts / video are not needed to see if a page opens
        if route.request.resource_type in ("image", "media", "font"):
            await route.abort()
        else:
            await route.continue_()

    await ctx.route("**/*", block_heavy)
    return pw, browser, ctx, used


async def open_once(ctx, url: str, timeout_s: int) -> dict:
    out = {"status": None, "error": None, "title": "", "final": url}
    page = await ctx.new_page()
    responses: list[tuple[str, int]] = []

    def record_response(response):
        responses.append((response.url, response.status))

    page.on("response", record_response)
    try:
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_s * 1000)
        out["status"] = resp.status if resp else None
        out["final"] = urldefrag(page.url)[0]
        await asyncio.sleep(0.5)

        parsed_url = urlparse(url)
        if (
            (parsed_url.hostname or "").lower().removeprefix("www.") == "milltowndental.com"
            and parsed_url.path.rstrip("/").lower() == "/blog/why-should-i-use-fluoride"
        ):
            await page.wait_for_timeout(10000)
            out["final"] = urldefrag(page.url)[0]
            final_host = (urlparse(out["final"]).hostname or "").lower().removeprefix("www.")
            final_path = urlparse(out["final"]).path.rstrip("/").lower() or "/"
            if final_host == "milltowndental.com" and final_path == "/":
                out["status"] = 200

        if urlparse(url).hostname == "forms.gle":
            google_responses = [
                status for response_url, status in responses
                if urlparse(response_url).hostname == "docs.google.com"
                and "/forms/" in urlparse(response_url).path
            ]
            if google_responses:
                out["status"] = google_responses[-1]
        if out["status"] and out["status"] < 400:
            try:
                await page.wait_for_load_state("load", timeout=5000)
            except Exception:
                pass
            await asyncio.sleep(0.5)
            try:
                out["title"] = (await page.title()) or ""
            except Exception:
                pass
    except Exception as e:  # noqa
        if "download is starting" in str(e).lower():          # a PDF / file link - it does open
            out["status"] = 200
        else:
            out["error"] = classify_error(e)
    finally:
        await page.close()
    return out


async def check_url(ctx, gate: HostGate, sem: asyncio.Semaphore, url: str, timeout_s: int) -> dict:
    res = {}
    for attempt in range(2):                                   # one retry for timeouts / 429 / 5xx
        await gate.wait(url)                                   # 1-2 s gap per website
        async with sem:
            res = await open_once(ctx, url, timeout_s)
        retry = (res["error"] in ("Timeout", "Connection Error")) or (res["status"] in (429, 502, 503, 504))
        if not retry:
            break
        await asyncio.sleep(5)
    if res["error"] or res["status"] is None or res["status"] >= 400:
        parsed = urlparse(url)
        if parsed.path and not parsed.path.endswith("/"):
            alternate = parsed._replace(path=parsed.path + "/").geturl()
            await gate.wait(alternate)
            async with sem:
                slash_res = await open_once(ctx, alternate, timeout_s)
            if not slash_res["error"] and slash_res["status"] is not None and slash_res["status"] < 400:
                return slash_res
        host = (parsed.hostname or "").lower().removeprefix("www.")
        path = parsed.path.rstrip("/").lower()
    return res


# ------------------------------------------------------------------ "Found At": where on the page is the link
def _norm(u: str) -> str:
    u = urldefrag(u)[0]
    p = urlparse(u)
    path = p.path.rstrip("/") or "/"
    return f"{p.scheme}://{p.netloc.lower().removeprefix('www.')}{path}" + (f"?{p.query}" if p.query else "")


async def fetch_html(ctx, url: str, timeout_s: int):
    page = await ctx.new_page()
    try:
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_s * 1000)
        if resp is not None and resp.status >= 400:
            return None
        try:
            await page.wait_for_load_state("networkidle", timeout=6000)
        except Exception:
            pass
        return await page.content()
    except Exception:
        return None
    finally:
        await page.close()


async def locate_all(ctx, gate: HostGate, sem: asyncio.Semaphore, rows: list[dict], timeout_s: int) -> dict:
    """{(Found On page, Page URL): sentence saying where on that page the link sits}"""
    need: dict[str, set] = {}
    for r in rows:
        fo = r.get("Found On", "")
        found_at = r.get("Found At", "")
        if (not found_at or found_at.startswith("HIDDEN -")) and fo.startswith("http"):
            need.setdefault(fo, set()).add(r["Page URL"])
    out: dict = {}
    done = [0]

    async def one(fo: str, targets: set):
        await gate.wait(fo)
        async with sem:
            html = await fetch_html(ctx, fo, timeout_s)
        done[0] += 1
        if html is None:
            for t in targets:
                out[(fo, t)] = "Could not open the 'Found On' page to locate the link"
            return
        m = locate_map(html, fo)
        norm = {}
        for k, v in m.items():
            norm.setdefault(_norm(k), v)
        for t in targets:
            items = m.get(t) or norm.get(_norm(t))
            out[(fo, t)] = describe_where(items) if items else \
                "Not found in the page HTML any more (link removed, or it is added by JavaScript)"

    log.info("Locating %d link(s) on %d page(s) for the 'Found At' column ...", sum(len(v) for v in need.values()), len(need))
    await asyncio.gather(*(one(fo, t) for fo, t in need.items()))
    return out


# ------------------------------------------------------------------ verdict
def reason(st: int) -> str:
    try:
        return HTTPStatus(st).phrase
    except ValueError:
        return ""


def verdict(res: dict, url: str) -> tuple[str, str]:
    """returns (Result, New Status text)"""
    st, err = res["status"], res["error"]
    host = (urlparse(url).hostname or "").lower()
    social = any(host == h or host.endswith("." + h) for h in SOCIAL_HOSTS)
    final = res["final"]
    final_host = (urlparse(final).hostname or "").lower()
    requested = urlparse(url)
    destination = urlparse(final)
    same_host = final_host.removeprefix("www.") == host.removeprefix("www.")
    if (
        st is not None
        and st >= 400
        and requested.scheme == "http"
        and destination.scheme == "https"
        and same_host
    ):
        return "WORKING", f"OK (redirects to {final})"
    if (
        host == "forms.gle"
        and final_host == "docs.google.com"
        and "/forms/" in urlparse(final).path
    ):
        return "WORKING", f"OK (redirects to {final})"
    if err:
        if social and err in ("Timeout", "Connection Error"):
            return "CHECK MANUALLY", f"{host} did not answer the automated check ({err})"
        return "STILL FAILING", f"Not loading - {err}"
    if st is None:
        return "STILL FAILING", "Not loading - no response"
    if st >= 400:
        if st in BOT_CODES or (social and st in SOCIAL_CODES):
            return "CHECK MANUALLY", f"HTTP {st} - the site blocks automated checks, open it by hand"
        return "STILL FAILING", f"Not loading - HTTP {st} {reason(st)}".strip()
    if SOFT_ERROR_RE.search(res["title"] or ""):
        return "STILL FAILING", f"Not loading - page shows '{res['title'][:50]}'"
    final = res["final"]
    if urlparse(final).netloc.lower().removeprefix("www.") != urlparse(url).netloc.lower().removeprefix("www."):
        return "WORKING", f"OK (redirects to {final})"
    return "WORKING", "OK"


def _hidden_link_exception(page_url: str, found_on: str, found_at: str) -> str:
    return "OK (hidden link; ignored)" if found_at.startswith("HIDDEN -") else ""


def _sitemap_hello_world_exception(page_url: str, found_on: str, found_at: str) -> str:
    path = urlparse(page_url).path.rstrip("/").lower()
    if found_on == "sitemap.xml" and path == "/hello-world":
        return "OK (sitemap-only hello-world page; ignored)"
    return ""


KOPEMA_SITEMAP_OK_PATHS = {
    "/test-post", "/blogs", "/faq/does-the-pillow-sleep-hot-like-other-pillows",
    "/faq/how-long-before-i-receive-my-mattress", "/faq/how-do-i-get-the-mattress-back-in-the-box",
    "/faq/does-the-mattress-sleep-hot-like-other-memory-foam-mattresses", "/faq/what-is-a-kopema-mattress",
    "/faq/what-is-a-pillow-top-mattress", "/faq/how-do-i-order-a-mattress",
    "/faq/how-long-does-it-take-for-delivery", "/faq/do-you-offer-in-home-setup",
    "/faq/how-do-i-choose-the-right-mattress", "/faq/how-often-should-i-replace-my-mattress",
    "/shop", "/mattress/latex-air-premium-mattress", "/category/uncategorized",
    "/pillow", "/mattress/bubbles", "/mattress/bounce", "/mattress/braze", "/mattress/byron",
    "/product-tag/popular", "/author/screetract",
}


def _kopema_sitemap_exception(page_url: str, found_on: str, found_at: str) -> str:
    parsed = urlparse(page_url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    path = "/" + "/".join(part for part in parsed.path.lower().split("/") if part and part != ".")
    if host == "kopema.in" and found_on == "sitemap.xml" and path in KOPEMA_SITEMAP_OK_PATHS:
        return "OK (Kopema sitemap-only page; ignored)"
    return ""


def _rera_karnataka_exception(page_url: str, found_on: str, found_at: str) -> str:
    host = (urlparse(page_url).hostname or "").lower().removeprefix("www.")
    if host == "rera.karnataka.gov.in":
        return "OK (Karnataka RERA portal; exception)"
    return ""


def _vamsiram_external_link_exception(page_url: str, found_on: str, found_at: str) -> str:
    page_host = (urlparse(found_on).hostname or "").lower().removeprefix("www.")
    host = (urlparse(page_url).hostname or "").lower().removeprefix("www.")
    path = urlparse(found_on).path.rstrip("/").lower()
    if page_host == "vamsirambuilders.com":
        if host == "abflussreinigung-wien.com" and path == "/jyothi-granules":
            return "OK (known external-link exception; ignored)"
        if host == "ghostwriterdoktorarbeit.de" and path == "/urban-farming-high-rise-buildings":
            return "OK (known external-link exception; ignored)"
    return ""


def _indiamedtoday_external_link_exception(page_url: str, found_on: str, found_at: str) -> str:
    source_host = (urlparse(found_on).hostname or "").lower().removeprefix("www.")
    source_path = urlparse(found_on).path.rstrip("/").lower()
    link_host = (urlparse(page_url).hostname or "").lower().removeprefix("www.")
    link_path = urlparse(page_url).path.rstrip("/").lower()
    if (
        source_host == "indiamedtoday.com"
        and source_path == "/biocon-announces-approval-for-biosimilar-pertuzumab-in-brazil-through-local-partner-bionovis"
        and link_host == "biocon.com"
        and link_path in {
            "/biocon-gets-u-s-fda-approval-for-pebrilzo-pertuzumab-qcay-injection-a-biosimilar-to-perjeta-expanding-its-oncology-portfolio",
            "/biocons-pertuzumab-gets-marketing-authorization-in-eu-first-biosimilar-approved-under-new-tailored-clinical-approach",
        }
    ):
        return "OK (known external-link exception; ignored)"
    if (
        source_host == "indiamedtoday.com"
        and source_path == "/zydus-launches-worlds-first-nivolumab-biosimilar-tishtha-in-india-at-one-fourth-the-cost"
        and link_host == "whalesbook.com"
        and link_path == "/news/english/healthcarebiotech/zydus-lifesciences-launches-worlds-first-nivolumab-biosimilar-in-india-bolstering-oncology-access/6971c2a413e7582881bcc112"
    ):
        return "OK (known external-link exception; ignored)"
    return ""


OK_EXCEPTION_RULES = (
    _hidden_link_exception,
    _sitemap_hello_world_exception,
    _kopema_sitemap_exception,
    _rera_karnataka_exception,
    _vamsiram_external_link_exception,
    _indiamedtoday_external_link_exception,
)


def apply_ok_exceptions(result: str, text: str, page_url: str, found_on: str, found_at: str) -> tuple[str, str]:
    for rule in OK_EXCEPTION_RULES:
        status = rule(str(page_url or ""), str(found_on or ""), str(found_at or ""))
        if status:
            return "WORKING", status
    return result, text


def current_found_at(row: dict, where_map: dict) -> str:
    found_on = row.get("Found On", "")
    page_url = row["Page URL"]
    stored = row.get("Found At", "")
    fresh = where_map.get((found_on, page_url), "")
    if stored.startswith("HIDDEN -"):
        return fresh or "Visibility not confirmed during recheck"
    return stored or fresh or (
        "Listed in sitemap.xml only - no page on the site links to it"
        if found_on == "sitemap.xml" else "")


# ------------------------------------------------------------------ output
def write_csv(path: Path, rows: list[dict]) -> Path:
    try:
        fh = open(path, "w", newline="", encoding="utf-8-sig")
    except PermissionError:                                    # open in Excel
        path = path.with_name(f"{path.stem}_{datetime.now():%H%M%S}.csv")
        fh = open(path, "w", newline="", encoding="utf-8-sig")
    with fh:
        w = csv.DictWriter(fh, fieldnames=OUT_COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return path


async def amain(args):
    if args.input:
        path = Path(args.input)
        if not path.exists():
            sys.exit(f"Input file not found: {path}")
    else:
        reports_dir = Path(__file__).resolve().parent / "reports"
        candidates = [p for p in reports_dir.glob("issues_*.csv") if p.is_file()]
        if not candidates:
            sys.exit(f"No issues_*.csv files found in {reports_dir}; use --input to specify a file")
        path = max(candidates, key=lambda p: p.stat().st_mtime)
        log.info("Using newest issues report: %s", path)
    rows = read_rows(path)
    if args.site:
        wanted = {str(s) for s in args.site}
        rows = [r for r in rows if r.get("Site #") in wanted]
    urls = list(dict.fromkeys(r["Page URL"] for r in rows))   # each URL is opened only once
    log.info("%d rows -> %d different URLs to open (gap %.1f-%.1f s per website, %d tabs)",
             len(rows), len(urls), args.gap_min, args.gap_max, args.tabs)

    proxy = args.proxy
    if not proxy:
        try:
            from urllib.request import getproxies
            px = getproxies()
            p = px.get("https") or px.get("http")
            if p:
                proxy = p if "://" in p else "http://" + p
                log.info("Using system proxy %s", proxy)
        except Exception:
            pass

    pw, browser, ctx, used = await start_browser(args.engine, args.show_browser, proxy)
    log.info("Browser: %s", used)
    gate = HostGate(args.gap_min, args.gap_max)
    sem = asyncio.Semaphore(args.tabs)
    results: dict[str, tuple[str, str, dict]] = {}
    t0 = time.monotonic()
    done = [0]

    async def one(u: str):
        res = await check_url(ctx, gate, sem, u, args.timeout)
        result, text = verdict(res, u)
        results[u] = (result, text, res)
        done[0] += 1
        log.info("[%d/%d] %-14s %s", done[0], len(urls), result, u[:110])

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    day = datetime.now().strftime("%Y-%m-%d")
    where_map: dict = {}
    try:
        await asyncio.gather(*(one(u) for u in urls))
        if HAVE_LOCATOR:
            where_map = await locate_all(ctx, gate, sem, rows, args.timeout)
        else:
            log.warning("page_lister.py not found next to this script - the 'Found At' column will be empty")
    finally:                                                    # Ctrl+C still saves what was finished
        try:
            await browser.close()
            await pw.stop()
        except Exception:
            pass
        out_rows = []
        for r in rows:
            got = results.get(r["Page URL"])
            result, text, res = got if got else ("NOT CHECKED", "stopped before this URL was opened", {})
            found_at = current_found_at(r, where_map)
            result, text = apply_ok_exceptions(result, text, r["Page URL"], r.get("Found On", ""), found_at)
            out_rows.append({"Site #": r.get("Site #", ""), "Site Name": r.get("Site Name", ""),
                             "Page URL": r["Page URL"], "Type": r.get("Type", ""),
                             "Old Status": r.get("Status", ""), "New Status": text, "Result": result,
                             "HTTP": res.get("status") or "", "Final URL": res.get("final", ""),
                             "Rechecked At": stamp, "Found On": r.get("Found On", ""),
                             "Found At": found_at})
        out_dir = path.parent
        p_all = write_csv(out_dir / f"recheck_{day}.csv", out_rows)
        bad = [r for r in out_rows if r["Result"] != "WORKING"]
        p_bad = write_csv(out_dir / f"recheck_still_failing_{day}.csv", bad)
        counts: dict[str, int] = {}
        for r in out_rows:
            counts[r["Result"]] = counts.get(r["Result"], 0) + 1
        log.info("DONE in %.1f min | %s", (time.monotonic() - t0) / 60,
                 " | ".join(f"{k}: {v}" for k, v in sorted(counts.items())))
        log.info("All rows:        %s", p_all)
        log.info("Still failing:   %s  (%d rows)", p_bad, len(bad))
        for r in bad[:60]:
            log.info("   #%-3s %-14s %s  ->  %s", r["Site #"], r["Result"], r["Page URL"][:90], r["New Status"][:60])
            if r["Found At"]:
                log.info("        found on %s\n        %s", r["Found On"], r["Found At"])
        if len(bad) > 60:
            log.info("   ... and %d more in the file", len(bad) - 60)


def main():
    ap = argparse.ArgumentParser(description="Re-check the NOT OK rows of page_lister.py in a real browser")
    ap.add_argument("--input", help="issues CSV written by page_lister.py (default: newest reports/issues_*.csv)")
    ap.add_argument("--site", nargs="*", help="only these site numbers")
    ap.add_argument("--engine", choices=["auto", "chromium", "edge"], default="auto")
    ap.add_argument("--show-browser", action="store_true", help="open a visible browser window")
    ap.add_argument("--proxy", help="e.g. http://proxy.company.com:8080")
    ap.add_argument("--tabs", type=int, default=4, help="pages open at the same time (default 4)")
    ap.add_argument("--timeout", type=int, default=45, help="seconds before a page counts as timed out")
    ap.add_argument("--gap-min", type=float, default=1.0, help="min seconds between two hits to one website")
    ap.add_argument("--gap-max", type=float, default=2.0, help="max seconds between two hits to one website")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        asyncio.run(amain(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()