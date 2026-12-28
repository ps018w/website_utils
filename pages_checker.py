#!/usr/bin/env python3
"""
Page checker - the FAST daily test (no crawling).

It reads the page list that page_lister.py made - the file  all_pages.csv  next to this script (or the newest
reports/all_pages_<date>.csv if there is no such file, or any file given with --list; columns: Site #,
Site Name, Site URL, Page URL, Status), opens every page and every external link on it, and reports what does
not load.

  * pages that only exist in sitemap.xml and that no page links to ("sitemap-only") are SKIPPED
    (add --include-sitemap-only to test them too);  links marked "hidden link; ignored" are skipped too
  * forms / links are only OPENED - nothing is filled in or submitted
  * SSL certificate errors (expired, wrong domain, incomplete chain ...): the URL is opened a second time with the
    certificate check BYPASSED, so its pages are still tested. The report says so, e.g.
      "SSL certificate problem (certificate expired) - page opens only with the SSL check bypassed"
    and it counts as an issue (visitors see a browser warning). Switch off with --no-ssl-bypass.

Output (folder ./reports):
  check_issues_<date>.csv     ALL issues of the run in ONE file   (also check_issues_latest.csv after a full run)
  check_results_<date>.csv    every row that was checked, with its new Status
  check_progress_<date>.csv   one line per site, added when that site is finished  (watch it while the run is going)
  check_by_site_<date>/       one file per site (all its rows with Status), written when that site is finished
  (a run for chosen sites, --site, adds _test to the names so a full run is never overwritten)

E-mail (OFF by default, same login settings as page_lister.py - config.env):
  one table with a row per site:  # | Website Name | Website URL | Status (OK / Not OK) | Issue (bullets) | Screenshot((bullets))((bullets))
  python page_checker.py --email
  python page_checker.py --site 1 --email        # TEST with one site

Usage:
  python page_checker.py                         # reads all_pages.csv, browser mode (like page_lister.py)
  python page_checker.py --http                  # plain HTTP, no browser (the AWS server)
  python page_checker.py --list my_pages.csv --site 1 2 3
"""
import argparse
import asyncio
import csv
import html as html_lib
import json
import logging
import re
import sys
import time
import zipfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx

ROOT = Path(__file__).resolve().parent
try:
    import page_lister as pl            # re-uses its fetchers, status rules and e-mail code
except Exception as _e:  # noqa
    sys.exit(f"page_checker.py needs page_lister.py in the same folder ({_e})")

_NEEDED = ("LiveCsv", "rewrite_sorted", "Fetcher", "BrowserFetcher", "start_browser", "status_text", "load_config", "apply_status_config",
           "tls_verify", "detect_proxy", "load_env_file", "email_settings", "send_email", "email_error_hint",
           "is_issue", "host_key", "classify_error", "UA")
_missing = [n for n in _NEEDED if not hasattr(pl, n)]
if _missing:
    sys.exit("page_lister.py in this folder is too old for page_checker.py (missing: " + ", ".join(_missing) + ")")

log = logging.getLogger("check")
MAX_BULLETS = 25            # bullets per site in the e-mail (the CSV has all of them)


# ------------------------------------------------------------------------------------------------ input
def default_list(report_dir: Path):
    """all_pages.csv next to the script (the file you keep in git); otherwise the newest report file"""
    root_file = ROOT / "all_pages.csv"
    return root_file if root_file.exists() else newest_list(report_dir)


def newest_list(report_dir: Path):
    strict = [p for p in report_dir.glob("all_pages_*.csv") if re.fullmatch(r"all_pages_\d{4}-\d{2}-\d{2}\.csv", p.name)]
    loose = [p for p in report_dir.glob("all_pages_*.csv") if "_test" not in p.name]
    pool = strict or loose
    return max(pool, key=lambda p: p.stat().st_mtime) if pool else None


def load_list(path: Path, include_sitemap_only: bool, check_external: bool):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    need = {"Site #", "Site Name", "Site URL", "Page URL"}
    if not rows or not need <= set(rows[0]):
        sys.exit(f"{path.name} does not look like a page list (needs the columns: {', '.join(sorted(need))}).")
    hosts = defaultdict(lambda: defaultdict(int))
    for r in rows:
        hosts[r["Site #"].strip()][pl.host_key(r["Site URL"])] += 1
    own_host = {sid: max(h, key=h.get) for sid, h in hosts.items()}
    own_urls = defaultdict(lambda: defaultdict(int))
    for r in rows:
        if pl.host_key(r["Page URL"]) == own_host[r["Site #"].strip()]:
            own_urls[r["Site #"].strip()][r["Site URL"].strip()] += 1
    own_url = {sid: (max(u, key=u.get) if u else "") for sid, u in own_urls.items()}
    items, seen = [], set()
    skipped_sm, skipped_hidden, names = defaultdict(int), defaultdict(int), {}
    stats = {"rows": len(rows), "duplicate": [], "invalid": [], "no_external": 0}
    for r in rows:
        sid, st = r["Site #"].strip(), (r.get("Status") or "")
        names[sid] = r["Site Name"].strip()
        if "hidden link" in st:
            skipped_hidden[sid] += 1
            continue
        if "sitemap-only page" in st and not include_sitemap_only:
            skipped_sm[sid] += 1
            continue
        url = r["Page URL"].strip()
        if not url.startswith("http"):
            stats["invalid"].append((sid, url))
            continue
        if (sid, url) in seen:
            stats["duplicate"].append((sid, url))
            continue
        internal = pl.host_key(url) == own_host[sid]
        if not internal and not check_external:
            stats["no_external"] += 1
            continue
        seen.add((sid, url))
        items.append({"sid": sid, "name": names[sid], "url": url, "internal": internal,
                      "found_on": "" if internal else r["Site URL"].strip(), "site_url": own_url.get(sid, "")})
    sites = {sid: {"id": sid, "name": names[sid], "url": own_url.get(sid, "")} for sid in own_host}
    return items, sites, skipped_sm, skipped_hidden, stats


# ------------------------------------------------------------------------------------------------ checking
SOFT = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


async def open_url(fetcher, url: str, browser: bool) -> dict:
    """open one URL (nothing is filled in) -> dict(status, error, final, title, body)"""
    if browser:
        return await fetcher.probe(url)
    res = await fetcher.get(url, body=True)
    text = res.get("text") or ""
    m = SOFT.search(text)
    body = re.sub(r"(?s)<(script|style).*?</\1>", " ", text)
    return {**res, "title": re.sub(r"\s+", " ", m.group(1)).strip() if m else "",
            "body": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body))[:800]}


SSL_PREFIX = "SSL certificate problem"


def is_problem(status: str) -> bool:
    """an issue worth reporting: not loading, a closed form, or an SSL certificate problem"""
    return pl.is_issue(status) or status.startswith(SSL_PREFIX)


def effective_status(item: dict, status: str) -> str:
    """apply the shared OK exceptions to a page/external-link result"""
    exception_status = pl.ok_exception_status(item["url"], item["found_on"], "")
    return exception_status or status


def transient(status: str) -> bool:
    """failures that are often temporary - worth one more try"""
    return (status.startswith("Not loading - Timeout") or status.startswith("Not loading - Connection Error")
            or bool(re.match(r"Not loading - HTTP (429|5\d\d)\b", status)))


class Checker:
    def __init__(self, fetcher, insecure_fetcher, browser: bool):
        self.f, self.fi, self.browser = fetcher, insecure_fetcher, browser
        self.cache: dict = {}
        self.done = 0

    async def status(self, url: str, internal: bool) -> str:
        key = (url, internal)
        if key not in self.cache:
            self.cache[key] = asyncio.ensure_future(self._run(url, internal))
        return await asyncio.shield(self.cache[key])

    async def _run(self, url: str, internal: bool) -> str:
        try:
            res = await open_url(self.f, url, self.browser)
            err = res.get("error") or ""
            if err.startswith("SSL Error") and self.fi is not None:
                return await self._bypass(url, internal, err)
            return pl.status_text(res, internal=internal, requested=url)
        except Exception as e:  # noqa
            return f"Not loading - {pl.classify_error(e)}"
        finally:
            self.done += 1

    async def _bypass(self, url: str, internal: bool, err: str) -> str:
        """SSL error: open the URL again WITHOUT the certificate check and say so in the status"""
        m = re.search(r"\((.*)\)", err)
        reason = m.group(1) if m else "certificate could not be verified"
        res2 = await open_url(self.fi, url, self.browser)
        if res2.get("error"):                                      # not even reachable without the check
            return f"Not loading - {err}"
        st2 = pl.status_text(res2, internal=internal, requested=url)
        if st2.startswith("OK"):
            return f"{SSL_PREFIX} ({reason}) - page opens only with the SSL check bypassed"
        return (f"{SSL_PREFIX} ({reason}) + {st2.replace('Not loading - ', '')} "
                f"- checked with the SSL check bypassed")

    def forget(self, url: str, internal: bool):
        self.cache.pop((url, internal), None)


# ------------------------------------------------------------------------------------------------ e-mail
def summarize(items, results, sites, skipped_sm, state_prev):
    per = defaultdict(lambda: {"pages": 0, "ext": 0, "issues": [], "unverified": 0, "ssl": 0})
    for it in items:
        st = effective_status(it, results[(it["url"], it["internal"])])
        p = per[it["sid"]]
        p["pages" if it["internal"] else "ext"] += 1
        if st.startswith("OK (HTTP"):
            p["unverified"] += 1
        if st.startswith(SSL_PREFIX):
            p["ssl"] += 1
        if is_problem(st):
            p["issues"].append({"url": it["url"], "status": st, "type": "Page" if it["internal"] else "External link",
                                "found_on": it["found_on"], "new": f"{it['sid']}|{it['url']}" not in state_prev})
    out = []
    for sid in sorted(sites, key=lambda x: int(x) if x.isdigit() else 9999):
        p = per[sid]
        s = sites[sid]
        bullets, ssl_groups = [], defaultdict(int)
        for i in p["issues"]:
            m = re.fullmatch(rf"{SSL_PREFIX} \((.*?)\) - page opens only with the SSL check bypassed", i["status"])
            if m:                                   # same certificate fault on every URL: ONE bullet in the e-mail
                ssl_groups[m.group(1)] += 1         # (the CSV still has one row per URL)
                continue
            why = i["status"].replace("Not loading - ", "")
            line = f"{i['url']} - {why}"
            if i["found_on"]:
                line += f" (link on {i['found_on']})"
            bullets.append(("[NEW] " if i["new"] and state_prev is not None and len(state_prev) > 0 else "") + line)
        for reason, n in ssl_groups.items():
            bullets.insert(0, f"SSL certificate problem ({reason}): {n} URL{'s' if n != 1 else ''} of this site open only "
                              f"with the SSL check bypassed - the website's certificate must be fixed "
                              f"(every URL is listed in the attached CSV)")
        desc = f"{p['pages']} page{'s' if p['pages'] != 1 else ''} and {p['ext']} external link{'s' if p['ext'] != 1 else ''} checked"
        if skipped_sm.get(sid):
            desc += f"; {skipped_sm[sid]} unlinked sitemap page{'s' if skipped_sm[sid] != 1 else ''} skipped"
        if p["ssl"]:
            desc += f"; {p['ssl']} URL{'s' if p['ssl'] != 1 else ''} opened with the SSL certificate check BYPASSED (certificate problem)"
        if p["unverified"]:
            desc += f"; {p['unverified']} link{'s' if p['unverified'] != 1 else ''} block automated checks (not verified)"
        out.append({"id": sid, "name": s["name"], "website": s["url"], "status": "Not OK" if bullets else "OK",
                    "bullets": bullets, "desc": desc, "n_issues": len(bullets), "screenshots": []})
    for r in out:
        numbered = []
        for issue_number, bullet in enumerate(r["bullets"], start=1):
            numbered.append(f"{issue_number} - {bullet}")
        r["bullets"] = numbered
        r["n_issues"] = len(numbered)
    return out


def render_email(summary, head, attach_names):
    esc = html_lib.escape
    from issue_screenshot import number_screenshot_names

    def header_html(line):
        prefix = "Google Sheets report: "
        if line.startswith(prefix):
            url = line[len(prefix):]
            return f"{prefix}<a href='{esc(url)}'>{esc(url)}</a>"
        return esc(line)

    text = list(head) + [""]
    for r in summary:
        text.append(f"{r['id']:>3}  {r['name']}  [{r['status']}]  {r['website']}")
        for b in r["bullets"][:MAX_BULLETS]:
            text.append(f"       {b}")
        if len(r["bullets"]) > MAX_BULLETS:
            text.append(f"       - ... and {len(r['bullets']) - MAX_BULLETS} more (all of them are in the attached CSV)")
        if r["bullets"]:
            screenshots = number_screenshot_names(
                str(r["id"]), r.get("screenshots", []),
            )
            if screenshots:
                text.append("       Screenshot:")
                text.extend(f"         {name}" for name in screenshots)
            else:
                text.append("       Screenshot: [add link manually]")
    text += ["", "All issues are in the attached CSV: " + ", ".join(attach_names)]

    th = "padding:6px 10px;background:#1F4E78;color:#ffffff;border:1px solid #999999;text-align:left;font-weight:bold"
    td = "padding:6px 10px;border:1px solid #bbbbbb;vertical-align:top"
    rows = []
    for r in summary:
        if r["bullets"]:
            lis = "".join(
                f"<li style='margin:2px 0'>{esc(b)}</li>"
                for b in r["bullets"][:MAX_BULLETS]
            )
            if len(r["bullets"]) > MAX_BULLETS:
                lis += f"<li><i>... and {len(r['bullets']) - MAX_BULLETS} more (all are in the attached CSV)</i></li>"
            issue = f"<ul style='margin:0;padding-left:18px;list-style:none'>{lis}</ul>"
        else:
            issue = "NO Issue"
        color = "#FFC7CE" if r["status"] == "Not OK" else "#C6EFCE"
        screenshot_names = number_screenshot_names(
            str(r["id"]), r.get("screenshots", []),
        )
        screenshot_items = ""
        for numbered_name in screenshot_names:
            number, value = numbered_name.split(" ", 1)
            if value.startswith(("http://", "https://")):
                screenshot_items += (
                    f"<li>{esc(number)} "
                    f"<a href='{esc(value)}'>{esc(value)}</a></li>"
                )
            else:
                screenshot_items += f"<li>{esc(numbered_name)}</li>"
        screenshot_cell = (
            f"<td data-screenshot-site='{esc(r['id'])}' style='{td}'>"
            f"<ul style='margin:0;padding-left:18px;list-style:none'>{screenshot_items}</ul></td>"
            if r["bullets"] else f"<td style='{td}'></td>"
        )
        rows.append(f"<tr><td style='{td}'>{esc(r['id'])}</td><td style='{td}'>{esc(r['name'])}</td>"
                    f"<td style='{td}'><a href='{esc(r['website'])}'>{esc(r['website'])}</a></td>"
                    f"<td style='{td};background:{color};font-weight:bold;text-align:center;white-space:nowrap'>{r['status']}</td>"
                    f"<td style='{td}'>{issue}</td>{screenshot_cell}</tr>")
    html = ("<html><body style='font-family:Calibri,Arial,sans-serif;font-size:14px'>"
            + "".join(f"<p style='margin:2px 0'>{header_html(h)}</p>" for h in head)
            + "<br><table style='border-collapse:collapse;font-size:13px'>"
              f"<tr><th style='{th}'>#</th><th style='{th}'>Website Name</th><th style='{th}'>Website URL</th>"
              f"<th style='{th}'>Status</th><th style='{th}'>Issue</th><th style='{th}'>Screenshot</th>"
              f"</tr>"
            + "".join(rows) + "</table>"
            f"<p>All issues are in the attached CSV: <b>{esc(', '.join(attach_names))}</b></p></body></html>")
    return "\n".join(text), html


def save_email_body(out_dir: Path, day: str, tag: str, text_body: str, html_body: str):
    """Save the rendered message for the follow-up screenshot email."""
    stem = f"check_email_body_{day}{tag}"
    paths = {
        out_dir / f"{stem}.txt": text_body,
        out_dir / f"{stem}.html": html_body,
    }
    if not tag:
        paths[out_dir / "check_email_body_latest.txt"] = text_body
        paths[out_dir / "check_email_body_latest.html"] = html_body
    for path, body in paths.items():
        path.write_text(body, encoding="utf-8")
    return tuple(paths)


# ------------------------------------------------------------------------------------------------ main
def make_http_client(args, cfg, verify, proxy):
    timeout = httpx.Timeout(cfg["timeout_seconds"], connect=10, pool=None)
    limits = httpx.Limits(max_connections=cfg["max_connections"], max_keepalive_connections=40)
    headers = {"User-Agent": pl.UA, "Accept": "text/html,*/*"}
    if args.ipv4:
        transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0", verify=verify, limits=limits, proxy=proxy)
        return httpx.AsyncClient(transport=transport, headers=headers, timeout=timeout)
    return httpx.AsyncClient(headers=headers, timeout=timeout, limits=limits, verify=verify, proxy=proxy)


async def amain(args):
    cfg = pl.load_config(ROOT / args.config)
    pl.apply_status_config(cfg)
    out_dir = ROOT / cfg["output_dir"]
    out_dir.mkdir(exist_ok=True)
    day = datetime.now().strftime("%Y-%m-%d")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(out_dir / f"check_{day}.log", encoding="utf-8")])
    logging.getLogger("httpx").setLevel(logging.WARNING)

    es = None
    if args.email:                                   # fail early, before a long run
        es = pl.email_settings(cfg, SimpleNamespace(email_to=args.email_to, email_debug=args.email_debug))
        if not es["custom_host"] and (not es["user"] or not es["pwd"]):
            sys.exit("E-mail is switched on (--email) but EMAIL_USER / EMAIL_APP_PASSWORD are not set.\n"
                     "Put them in config.env next to this script (same as for page_lister.py), or run:\n"
                     "  python page_lister.py --test-email      (shows the full instructions)")
    if args.gentle:
        cfg.update({"per_host": 2, "host_delay": 0.4, "max_connections": 30})
    if args.fast:
        cfg.update({"browser_probe_parallel": 16, "probe_goto_timeout_ms": 20000, "probe_load_wait_ms": 3000,
                    "probe_settle_seconds": 0.3, "max_connections": 120, "per_host": 6, "timeout_seconds": 15})
        log.info("FAST mode")

    list_path = Path(args.list) if args.list else default_list(out_dir)
    if list_path is None or not list_path.exists():
        sys.exit("No page list found. Put all_pages.csv next to this script (made by page_lister.py), "
                 "or give a file with --list file.csv")
    items, sites, skipped_sm, skipped_hidden, stats = load_list(list_path, args.include_sitemap_only, not args.no_external)
    # reconcile EVERY row of the file, so the numbers always add up
    n_all_pages = sum(i["internal"] for i in items)
    n_all_ext = len(items) - n_all_pages
    parts = [f"{n_all_pages} pages + {n_all_ext} external links tested"]
    if sum(skipped_sm.values()):
        parts.append(f"{sum(skipped_sm.values())} unlinked sitemap pages skipped")
    if sum(skipped_hidden.values()):
        parts.append(f"{sum(skipped_hidden.values())} hidden links skipped")
    if stats["no_external"]:
        parts.append(f"{stats['no_external']} external links skipped (--no-external)")
    if stats["duplicate"]:
        parts.append(f"{len(stats['duplicate'])} duplicate row(s) ignored")
    if stats["invalid"]:
        parts.append(f"{len(stats['invalid'])} row(s) without a web address ignored")
    log.info("%s has %d rows = %s = %d", list_path.name, stats["rows"], " + ".join(parts),
             n_all_pages + n_all_ext + sum(skipped_sm.values()) + sum(skipped_hidden.values())
             + stats["no_external"] + len(stats["duplicate"]) + len(stats["invalid"]))
    for kind, label in (("duplicate", "duplicate row"), ("invalid", "row without a web address")):
        for sid_, u in stats[kind][:5]:
            log.info("   %s: site %s  %s", label, sid_, u[:120])
    nums = sorted(int(x) for x in sites if x.isdigit())
    odd = sorted(x for x in sites if not x.isdigit())
    gaps = [n for n in range(1, (nums[-1] if nums else 0) + 1) if n not in nums]
    log.info("Sites in the list: %d (site numbers %s%s%s)", len(sites), f"{nums[0]} to {nums[-1]}" if nums else "-",
             f"; numbers missing in between: {gaps}" if gaps else "", f"; not a number: {odd}" if odd else "")
    excluded = {x.strip() for x in (args.exclude_sites or []) if x.strip() and x.strip().lower() != "none"}
    excluded -= {str(x) for x in (args.site or [])}                  # a site named with --site is always checked
    if excluded:
        dropped = sorted(excluded & set(sites), key=lambda x: int(x) if x.isdigit() else 9999)
        items = [i for i in items if i["sid"] not in excluded]
        sites = {k: v for k, v in sites.items() if k not in excluded}
        if dropped:
            log.info("Not checked here (excluded): site %s - use page_lister.py for them", ", ".join(dropped))
    if args.site:
        wanted = {str(s) for s in args.site}
        items = [i for i in items if i["sid"] in wanted]
        sites = {k: v for k, v in sites.items() if k in wanted}
        if not sites:
            sys.exit(f"Site(s) {' '.join(args.site)} not found in {list_path.name}")
    n_pages = sum(i["internal"] for i in items)
    n_ext = len(items) - n_pages
    log.info("List: %s | %d site(s) | %d pages + %d external links to check | skipped: %d unlinked sitemap pages, "
             "%d hidden links", list_path.name, len(sites), n_pages, n_ext,
             sum(v for k, v in skipped_sm.items() if k in sites), sum(v for k, v in skipped_hidden.items() if k in sites))
    tag = "_test" if args.site else ""
    if args.site:
        log.info("TEST RUN (--site): result files get the ending _test")

    t0 = time.monotonic()
    cleanup = []
    browser = not args.http
    if browser:
        first_url = items[0]["url"] if items else "https://example.com"
        proxy, pwhy = pl.detect_proxy(args.proxy, first_url)
        if proxy:
            log.info("Browser proxy: %s (%s)", proxy, pwhy)
        pw, brw, bctx, used = await pl.start_browser(args.insecure, args.show_browser, args.engine,
                                                     cfg["block_hosts"], proxy)
        log.info("Mode: BROWSER (%s)", used)
        fetcher = pl.BrowserFetcher(bctx, cfg)
        insecure_fetcher = None
        if not args.no_ssl_bypass:
            ictx_opts = {"user_agent": pl.UA, "viewport": {"width": 1366, "height": 768}, "ignore_https_errors": True}
            if proxy:
                ictx_opts["proxy"] = {"server": proxy}
            insecure_fetcher = pl.BrowserFetcher(await brw.new_context(**ictx_opts), cfg)     # certificate check OFF
        cleanup = [brw.close, pw.stop]
    else:
        verify, how = pl.tls_verify(args.insecure)
        proxy, pwhy = pl.detect_proxy(args.proxy, items[0]["url"] if items else "https://example.com")
        log.info("Mode: HTTP (fast). TLS: %s | Proxy: %s", how, proxy or "none")
        if args.ipv4:
            cfg["ipv4_only"] = True
        client = make_http_client(args, cfg, verify, proxy)
        fetcher = pl.Fetcher(client, cfg)
        cleanup = [client.aclose]
        insecure_fetcher = None
        if not args.no_ssl_bypass and verify is not False:
            client_i = make_http_client(args, cfg, False, proxy)       # certificate check OFF - used only after an SSL error
            insecure_fetcher = pl.Fetcher(client_i, cfg)
            cleanup.append(client_i.aclose)
    checker = Checker(fetcher, insecure_fetcher, browser)

    # ---- previous run (to mark NEW problems)
    state_file = out_dir / "check_state.json"
    try:
        state_prev = set(json.loads(state_file.read_text(encoding="utf-8")).get("issues", []))
    except Exception:
        state_prev = set()

    RES_COLS = ["Site #", "Site Name", "Site URL", "Page URL", "Status", "Type"]
    icols = ["Site #", "Site Name", "Website URL", "Type", "URL", "Status", "Found On", "Since", "Checked At"]
    PROG_COLS = ["Site #", "Site Name", "Website URL", "Status", "Pages", "External Links", "Issues", "Finished At"]
    sid_num = lambda x: int(x) if str(x).isdigit() else 9999  # noqa

    def write_csv(path: Path, cols, rows):
        try:
            fh = open(path, "w", newline="", encoding="utf-8-sig")
        except PermissionError:
            path = path.with_name(f"{path.stem}_{datetime.now():%H%M%S}.csv")
            fh = open(path, "w", newline="", encoding="utf-8-sig")
        with fh:
            w = csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)
        return path

    def make_rows(its, results):
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        res, iss = [], []
        for it in its:
            st = effective_status(it, results[(it["url"], it["internal"])])
            typ = "Page" if it["internal"] else "External link"
            res.append({"Site #": it["sid"], "Site Name": it["name"],
                        "Site URL": it["site_url"] if it["internal"] else it["found_on"],
                        "Page URL": it["url"], "Status": st, "Type": typ})
            if is_problem(st):
                iss.append({"Site #": it["sid"], "Site Name": it["name"], "Website URL": it["site_url"], "Type": typ,
                            "URL": it["url"], "Status": st, "Found On": it["found_on"],
                            "Since": "NEW" if (state_prev and f"{it['sid']}|{it['url']}" not in state_prev)
                                     else ("known" if state_prev else ""),
                            "Checked At": stamp})
        return res, iss

    fin_time: dict = {}                                    # real finishing time of every site (kept for the final rewrite)

    def prog_row(its, iss):
        fin_time.setdefault(its[0]["sid"], datetime.now().strftime("%H:%M:%S"))
        return {"Site #": its[0]["sid"], "Site Name": its[0]["name"], "Website URL": its[0]["site_url"],
                "Status": "Not OK" if iss else "OK", "Pages": sum(i["internal"] for i in its),
                "External Links": sum(not i["internal"] for i in its), "Issues": len(iss),
                "Finished At": fin_time[its[0]["sid"]]}

    def site_file(its):
        name = re.sub(r"[^A-Za-z0-9]+", "-", its[0]["name"]).strip("-")[:40] or "site"
        return f"{its[0]['sid']}_{name}.csv"

    by_sid = defaultdict(list)
    for it in items:
        by_sid[it["sid"]].append(it)
    order = sorted(by_sid, key=sid_num)
    check_dir = out_dir / f"check_by_site_{day}{tag}"
    check_dir.mkdir(exist_ok=True)
    live_res = pl.LiveCsv(out_dir / f"check_results_{day}{tag}.csv", RES_COLS)
    live_iss = pl.LiveCsv(out_dir / f"check_issues_{day}{tag}.csv", icols)
    live_prog = pl.LiveCsv(out_dir / f"check_progress_{day}{tag}.csv", PROG_COLS)
    log.info("Progress files (they grow as each site finishes):")
    log.info("   one line per finished site : %s", live_prog.path)
    log.info("   one file per site          : %s", check_dir)
    log.info("   all issues so far          : %s", live_iss.path)

    results: dict = {}
    finished = [0]
    sem = asyncio.Semaphore(cfg["browser_site_concurrency"] if browser else cfg["site_concurrency"])
    snapshot_lock = asyncio.Lock()
    snapshot_counts: dict[str, int] = {}
    snapshot_paths: list[Path] = []
    snapshots_by_site = defaultdict(list)
    snapshot_dir = out_dir / "issue_screenshots" / f"{day}{tag}"
    if args.withsnapshot:
        from issue_screenshot import prepare_screenshot_dir

        prepare_screenshot_dir(snapshot_dir)

    async def run_site(sid):
        async with sem:
            its = by_sid[sid]
            sts = await asyncio.gather(*(checker.status(i["url"], i["internal"]) for i in its))
            for i, st in zip(its, sts):
                results[(i["url"], i["internal"])] = st
            res_rows, iss_rows = make_rows(its, results)
            write_csv(check_dir / site_file(its), RES_COLS, res_rows)
            live_res.add(res_rows)
            live_iss.add(iss_rows)
            live_prog.add([prog_row(its, iss_rows)])
            if args.withsnapshot and iss_rows:
                from issue_screenshot import capture_issue_rows

                async with snapshot_lock:
                    capture_status, captured_paths = await capture_issue_rows(
                        iss_rows, snapshot_dir, counts=snapshot_counts,
                    )
                    snapshot_paths.extend(captured_paths)
                    if args.gdrive and captured_paths:
                        from upload_to_google_drive import upload_files

                        from issue_screenshot import screenshot_number

                        drive_names = {}
                        for path in captured_paths:
                            number = screenshot_number(path.name)
                            if number is None:
                                raise RuntimeError(
                                    f"Cannot assign a per-issue number to screenshot {path.name}"
                                )
                            drive_names[path.resolve()] = f"{number[0]}.{number[1]}_{path.name}"

                        try:
                            uploaded = await asyncio.to_thread(
                                upload_files,
                                captured_paths,
                                anyone_with_link=True,
                                file_names=drive_names,
                                today=day,
                            )
                        except (FileNotFoundError, RuntimeError, ValueError) as exc:
                            raise RuntimeError(
                                f"Google Drive screenshot upload failed for site #{sid}; "
                                f"email was not sent: {exc}"
                            ) from exc
                        snapshots_by_site[sid] = [
                            {
                                "name": path.name,
                                "value": uploaded[path.resolve()]["webViewLink"],
                            }
                            for path in captured_paths
                        ]
                        log.info("Uploaded %d screenshots to Google Drive for site #%s",
                                 len(captured_paths), sid)
                    else:
                        snapshots_by_site[sid] = [path.name for path in captured_paths]
                if capture_status:
                    log.error("Some issue screenshots failed for site #%s (%s)", sid, its[0]["name"])
            finished[0] += 1
            log.info("[%d/%d] site %-3s %-32s %-6s | %d pages, %d external links | %d issue(s)", finished[0], len(order),
                     sid, its[0]["name"][:32], "Not OK" if iss_rows else "OK", sum(i["internal"] for i in its),
                     sum(not i["internal"] for i in its), len(iss_rows))

    async def heartbeat(total):
        while True:
            await asyncio.sleep(30)
            log.info("... %.1f min | sites finished %d of %d | URLs checked %d of %d", (time.monotonic() - t0) / 60,
                     finished[0], len(order), checker.done, total)

    keys = list(dict.fromkeys((i["url"], i["internal"]) for i in items))
    hb = asyncio.create_task(heartbeat(len(keys)))
    try:
        await asyncio.gather(*(run_site(sid) for sid in order))
        again = [k for k, v in results.items() if transient(v)]          # one more try for temporary failures
        if again and args.recheck_wait >= 0:
            log.info("%d result(s) look temporary (timeouts / server errors) - checking them again in %ss "
                     "(the progress files show the first result until then)", len(again), args.recheck_wait)
            await asyncio.sleep(args.recheck_wait)
            for u, internal in again:
                checker.forget(u, internal)
            for k, v in zip(again, await asyncio.gather(*(checker.status(u, i) for u, i in again))):
                results[k] = v
    finally:
        hb.cancel()
        for fn in cleanup:
            try:
                await fn()
            except Exception:
                pass

    # ---- final files: sorted by site number, with the results of the re-check
    all_res, all_iss, all_prog = [], [], []
    for sid in order:
        its = by_sid[sid]
        r_rows, i_rows = make_rows(its, results)
        write_csv(check_dir / site_file(its), RES_COLS, r_rows)
        all_res += r_rows
        all_iss += i_rows
        all_prog.append(prog_row(its, i_rows))
    p_res = pl.rewrite_sorted(live_res, RES_COLS, all_res)
    p_iss = pl.rewrite_sorted(live_iss, icols, all_iss)
    pl.rewrite_sorted(live_prog, PROG_COLS, all_prog)
    issue_rows = all_iss
    if not args.site:
        write_csv(out_dir / "check_issues_latest.csv", icols, issue_rows)
        state_file.write_text(json.dumps({"date": day, "issues": sorted(f"{r['Site #']}|{r['URL']}" for r in issue_rows)}),
                              encoding="utf-8")

    summary = summarize(items, results, sites, skipped_sm, state_prev)
    n_ok = sum(r["status"] == "OK" for r in summary)
    n_bad = len(summary) - n_ok
    mins = (time.monotonic() - t0) / 60
    log.info("DONE in %.1f min | %d sites: %d OK, %d Not OK | %d issue(s) in total", mins, len(summary), n_ok, n_bad, len(issue_rows))
    for r in summary:
        if r["status"] != "OK":
            log.info("  #%s %s: %d issue(s)", r["id"], r["name"], r["n_issues"])
    log.info("All issues in one file: %s", p_iss)
    log.info("Every checked row     : %s", p_res)

    snapshot_zip_path = None
    if args.withsnapshot and snapshot_paths:
        snapshot_zip_path = out_dir / f"issue_screenshots_{day}{tag}.zip"
        try:
            with zipfile.ZipFile(snapshot_zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
                for image_path in dict.fromkeys(snapshot_paths):
                    archive.write(
                        image_path,
                        image_path.relative_to(snapshot_dir).as_posix(),
                    )
        except OSError as e:
            log.error("Could not create issue screenshot ZIP %s: %s", snapshot_zip_path, e)
            snapshot_zip_path = None
        else:
            log.info("Zipped issue screenshots: %s", snapshot_zip_path.name)
    elif args.withsnapshot:
        log.info("No issue screenshots were captured.")

    for row in summary:
        row["screenshots"] = snapshots_by_site.get(row["id"], [])

    if es is not None:
        head = [f"Website check finished on {datetime.now():%Y-%m-%d %H:%M} ({'TEST run - ' if args.site else ''}"
                f"{'browser' if browser else 'HTTP'} mode, {mins:.1f} min).",
                f"Sites checked: {len(summary)}   |   OK: {n_ok}   |   Not OK: {n_bad}   |   Issues in total: {len(issue_rows)}",
                f"Tested: {n_pages} pages and {n_ext} external links from {list_path.name} "
                f"(unlinked sitemap pages are skipped)."]
        n_ssl = sum(1 for st in results.values() if st.startswith(SSL_PREFIX))
        if n_ssl:
            head.append(f"SSL certificate problems: {n_ssl} URL(s) were opened with the SSL check BYPASSED "
                        f"(the certificate of the site is expired / invalid) - they are listed as issues below.")
        zip_path = out_dir / f"check_by_site_{day}{tag}.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for file_path in sorted(check_dir.glob("*.csv")):
                zf.write(file_path, file_path.name)
        log.info("Zipped per-site check files: %s (%d files)", zip_path.name,
                 len(list(check_dir.glob("*.csv"))))

        attachments = [p_iss, p_res, zip_path]
        if snapshot_zip_path is not None:
            attachments.insert(0, snapshot_zip_path)
        if args.gdrive:
            from upload_to_google_drive import create_report_sheet

            try:
                sheet_url = await asyncio.to_thread(
                    create_report_sheet,
                    summary,
                    head,
                    [path.name for path in attachments],
                    recipients=es["to"],
                    today=day,
                )
            except (FileNotFoundError, RuntimeError, ValueError) as exc:
                raise RuntimeError(
                    f"Google Sheets report creation failed; email was not sent: {exc}"
                ) from exc
            head.append(f"Google Sheets report: {sheet_url}")
        text_body, html_body = render_email(summary, head, [p.name for p in attachments])
        subject = (f"{'[TEST] ' if args.site else ''}Website check {day}: {n_ok}/{len(summary)} sites OK"
                   + (f", {n_bad} Not OK" if n_bad else ""))
        try:
            saved_body_paths = save_email_body(out_dir, day, tag, text_body, html_body)
            log.info("Saved reusable e-mail body: %s", ", ".join(p.name for p in saved_body_paths))
        except OSError as e:
            log.error("Could not save reusable e-mail body: %s", e)
        try:
            attachment_note = pl.send_email(es, subject, text_body, attachments, html=html_body)
            log.info("E-mail sent to %s (attached %s)", ", ".join(es["to"]),
                     ", ".join(p.name for p in attachments))
            if attachment_note:
                log.warning("E-mail attachment note: %s", attachment_note)
        except Exception as e:  # noqa
            log.error("E-mail FAILED (the CSV files are saved, nothing is lost): %s\n%s", e, pl.email_error_hint(e))


def main():
    ap = argparse.ArgumentParser(description="Fast daily test of every page and link in the page list.")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--list", help="page list CSV (default: all_pages.csv next to this script)")
    ap.add_argument("--exclude-sites", nargs="*", default=[], metavar="N",
                    help="site numbers that are NOT checked here (default: none), e.g. --exclude-sites 30")
    ap.add_argument("--no-ssl-bypass", action="store_true",
                    help="do not re-open a URL without the certificate check after an SSL error")
    ap.add_argument("--site", nargs="*", help="only these site numbers (a test run)")
    ap.add_argument("--http", action="store_true", help="plain HTTP mode, no browser (for the AWS server)")
    ap.add_argument("--engine", choices=["auto", "edge", "chromium"], default="auto")
    ap.add_argument("--show-browser", action="store_true")
    ap.add_argument("--proxy")
    ap.add_argument("--insecure", action="store_true",
                    help="never check certificates at all (not needed: SSL errors are bypassed AND reported automatically)")
    ap.add_argument("--ipv4", action="store_true", help="HTTP mode: connect over IPv4 only")
    ap.add_argument("--fast", action="store_true", help="more tabs / connections at once")
    ap.add_argument("--gentle", action="store_true", help="slower and kinder to fragile servers")
    ap.add_argument("--include-sitemap-only", action="store_true", help="also test the pages no other page links to")
    ap.add_argument("--no-external", action="store_true", help="test only the pages of the sites")
    ap.add_argument("--withsnapshot", action="store_true",
                    help="capture issue screenshots as each site finishes checking")
    ap.add_argument("--gdrive", action="store_true",
                    help="upload captured screenshots to Google Drive and include their links in the email")
    ap.add_argument("--recheck-wait", type=int, default=45, metavar="SEC",
                    help="seconds to wait before re-testing temporary failures (-1 = do not re-test; default 45)")
    ap.add_argument("--email", action="store_true", help="e-mail the result table + issues CSV (default: OFF)")
    ap.add_argument("--email-to")
    ap.add_argument("--email-debug", action="store_true")
    pl.load_env_file(ROOT / "config.env")
    args = ap.parse_args()
    if args.gdrive and not args.withsnapshot:
        ap.error("--gdrive requires --withsnapshot")
    if args.gdrive and not args.email:
        ap.error("--gdrive requires --email")
    asyncio.run(amain(args))


if __name__ == "__main__":
    main()