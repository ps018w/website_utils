#!/usr/bin/env python3
"""
Visits every unique Page URL from an all_pages report CSV, loads the page in a real
browser (Playwright/Chromium), and checks every <img> element for broken or
not-loading images.  Takes a full-page screenshot for every page that has at
least one broken image.

Output (folder ./reports):
  broken_images_YYYY-MM-DD.csv   — one row per broken image found
  screenshots/                   — PNG for each page that had broken images

Usage:
    python image_checker.py
    python image_checker.py --input reports/all_pages_2026-12-21.csv
    python image_checker.py --issue-screenshots  # screenshot each issue from pages_checker.py
    python image_checker.py --issue-screenshots --issues-input reports/check_issues_latest.csv
    python image_checker.py --site 1 2
    python image_checker.py --concurrency 4
    python image_checker.py --only-problems          # skip rows with no broken images in CSV
    python image_checker.py --headless false         # watch the browser (debug)
    python image_checker.py --email                  # send results by e-mail when done
    python image_checker.py --email --email-to a@b.com,c@d.com
    python image_checker.py --test-email             # check e-mail credentials only, no crawling

E-mail needs two environment variables:
  EMAIL_USER          the Gmail address that sends the mail
  EMAIL_APP_PASSWORD  a Gmail App password (NOT the normal password)
                      Create one at https://myaccount.google.com/apppasswords

Exit codes:  0 = success, 1 = broken images found, 2 = fatal error
"""

import argparse
import asyncio
import csv
import html as html_lib
import logging
import os
import re
import smtplib
import ssl
import sys
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlparse

try:
    from PIL import Image, ImageChops
    import imagehash as _imagehash
    _HAS_PIL = True
except ImportError:
    _HAS_PIL = False

from playwright.async_api import async_playwright, Browser, BrowserContext, Page, Error as PwError

ROOT = Path(__file__).resolve().parent
log = logging.getLogger("imgchk")

# Social / bot-blocking hosts that are external to the client's own sites.
# URLs on these domains are skipped entirely — they block automation and are
# not part of the client's web estate.
SOCIAL_HOSTS: frozenset[str] = frozenset([
    "linkedin.com", "www.linkedin.com",
    "instagram.com", "www.instagram.com",
    "facebook.com", "www.facebook.com", "fb.com",
    "twitter.com", "x.com",
    "youtube.com", "www.youtube.com", "youtu.be",
    "wa.me", "whatsapp.com", "api.whatsapp.com",
    "t.me", "telegram.me",
    "maps.app.goo.gl", "goo.gl",
    "forms.gle",
])

# ---------------------------------------------------------------------------
# JS snippets
# ---------------------------------------------------------------------------

# Broken <img> elements — returns scrollY of the element so we can scroll to it.
_FIND_BROKEN_IMAGES_JS = """
() => {
    const broken = [];
    for (const img of document.querySelectorAll('img')) {
        const src = img.currentSrc || img.src || img.getAttribute('src') || '';
        if (src.startsWith('data:') && img.naturalWidth <= 1) continue;
        const failed = img.complete && img.naturalWidth === 0;
        const noSrc  = !src || src === window.location.href;
        if (failed || noSrc) {
            const r = img.getBoundingClientRect();
            broken.push({
                src,
                alt:       img.alt       || '',
                id:        img.id        || '',
                className: img.className || '',
                reason:    noSrc ? 'no-src' : 'load-failed',
                scrollY:   Math.round(window.scrollY + r.top),
                visible:   r.width > 0 && r.height > 0,
            });
        }
    }
    return broken;
}
"""

# Broken <video> elements and YouTube/Vimeo <iframe> embeds with zero size.
_FIND_BROKEN_VIDEO_JS = """
() => {
    const VIDEO_HOSTS = ['youtube.com', 'youtu.be', 'vimeo.com',
                         'dailymotion.com', 'wistia.com', 'jwplatform.com'];
    const issues = [];

    for (const v of document.querySelectorAll('video')) {
        const src = v.currentSrc || v.src || v.getAttribute('src') ||
                    Array.from(v.querySelectorAll('source')).map(s => s.src).find(Boolean) || '';
        if (!src) continue;
        const hasErr = v.error !== null;
        const noSrc  = v.networkState === 3;   // NETWORK_NO_SOURCE
        const empty  = v.readyState === 0;      // HAVE_NOTHING after page settled
        if (hasErr || noSrc || empty) {
            const r = v.getBoundingClientRect();
            issues.push({
                type: 'broken-video', src,
                reason: hasErr ? ('media-error-' + (v.error?.code ?? '?'))
                               : noSrc ? 'no-source' : 'not-loaded',
                scrollY:  Math.round(window.scrollY + r.top),
                visible:  r.width > 0 && r.height > 0,
            });
        }
    }

    for (const f of document.querySelectorAll('iframe')) {
        const src = f.src || f.getAttribute('src') || f.getAttribute('data-src') || '';
        if (!VIDEO_HOSTS.some(h => src.includes(h))) continue;
        const r = f.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) {
            issues.push({
                type: 'broken-iframe-video', src,
                reason: 'zero-dimensions',
                scrollY: Math.round(window.scrollY + r.top),
                visible: false,
            });
        }
    }

    return issues;
}
"""

FIELDNAMES = [
    "Date", "Site #", "Site Name", "Page URL", "Issue Type",
    "Element Src", "Alt", "ID", "Class", "Reason",
    "Screenshot", "Page Error", "Visual Change", "Diff Screenshot",
]

# Visual diff tuning
_HASH_THRESHOLD = 8    # phash distance 0–64; ≤ this = "looks the same"
_MIN_DIFF_AREA  = 300  # ignore changed bounding boxes smaller than this px²


def safe_filename(url: str, max_len: int = 120) -> str:
    slug = url.replace("https://", "").replace("http://", "")
    for ch in r'/\:*?"<>|':
        slug = slug.replace(ch, "_")
    return slug[:max_len]


def load_parent_domains(sites_csv: Path) -> set[str]:
    """Return every netloc from sites.csv, with and without 'www.' prefix."""
    domains: set[str] = set()
    if not sites_csv.exists():
        log.warning("sites.csv not found at %s — all URLs will be checked", sites_csv)
        return domains
    with open(sites_csv, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            url = row.get("Website URL", "").strip()
            if not url:
                continue
            netloc = urlparse(url).netloc.lower()
            domains.add(netloc)
            if netloc.startswith("www."):
                domains.add(netloc[4:])
            else:
                domains.add("www." + netloc)
    return domains


def is_parent_domain(url: str, parent_domains: set[str]) -> bool:
    """True if the URL belongs to one of the client's own sites."""
    if not parent_domains:
        return True  # no filter: treat everything as parent
    return urlparse(url).netloc.lower() in parent_domains


async def _screenshot_at(page: Page, scroll_y: int, url: str,
                          screenshots_dir: Path, suffix: str) -> str:
    """Scroll to scroll_y, then take a viewport screenshot of that area."""
    ss_name = safe_filename(url) + f"_{suffix}.png"
    ss_path = str(screenshots_dir / ss_name)
    target = max(0, scroll_y - 220)  # put element ~220 px from top
    await page.evaluate(f"window.scrollTo(0, {target})")
    await page.wait_for_timeout(350)
    await page.screenshot(path=ss_path, full_page=False, timeout=15000)
    return ss_path


async def check_page(
    page: Page,
    url: str,
    screenshots_dir: Path,
    timeout_ms: int,
) -> tuple[list[dict], str]:
    """
    Navigate to *url*, check for broken images, broken videos, and unexpected
    redirects.  Returns (issues, page_error).

    Each issue dict has: type, src, alt, id, className, reason, screenshot.
    """
    page_error = ""
    issues: list[dict] = []

    try:
        resp = await page.goto(url, wait_until="networkidle", timeout=timeout_ms)

        # -- redirect check: did we land on an external / social site? -----------
        final_url = page.url
        final_host = urlparse(final_url).netloc.lower()
        orig_host  = urlparse(url).netloc.lower()
        if final_host != orig_host:
            status = resp.status if resp else 0
            is_social = final_host in SOCIAL_HOSTS or final_host.lstrip("www.") in SOCIAL_HOSTS
            if is_social or status >= 400:
                reason = "social-site" if is_social else f"HTTP-{status}"
                issues.append({
                    "type":    "redirect-external",
                    "src":     final_url,
                    "alt":     "", "id": "", "className": "",
                    "reason":  f"redirected-to-{reason}",
                    "scrollY": 0, "visible": True,
                })
                return issues, page_error  # no point checking images on wrong site

        # -- wait for lazy content -----------------------------------------------
        try:
            await page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await page.wait_for_timeout(1500)
        await page.evaluate("window.scrollTo(0, 0)")
        await page.wait_for_timeout(300)

        # -- broken images -------------------------------------------------------
        broken_imgs = await page.evaluate(_FIND_BROKEN_IMAGES_JS)
        for i, img in enumerate(broken_imgs):
            ss = await _screenshot_at(page, img["scrollY"], url,
                                      screenshots_dir, f"img{i}")
            issues.append({
                "type":      "broken-image",
                "src":       img["src"],
                "alt":       img["alt"],
                "id":        img["id"],
                "className": img["className"],
                "reason":    img["reason"],
                "scrollY":   img["scrollY"],
                "visible":   img["visible"],
                "screenshot": ss,
            })

        # -- broken videos / iframes ---------------------------------------------
        broken_vids = await page.evaluate(_FIND_BROKEN_VIDEO_JS)
        for i, vid in enumerate(broken_vids):
            ss = await _screenshot_at(page, vid["scrollY"], url,
                                      screenshots_dir, f"vid{i}")
            issues.append({
                "type":      vid["type"],
                "src":       vid["src"],
                "alt":       "", "id": "", "className": "",
                "reason":    vid["reason"],
                "scrollY":   vid["scrollY"],
                "visible":   vid["visible"],
                "screenshot": ss,
            })

    except PwError as exc:
        page_error = str(exc).splitlines()[0][:200]
    except Exception as exc:
        page_error = f"{type(exc).__name__}: {str(exc)[:150]}"

    return issues, page_error


async def worker(
    sem: asyncio.Semaphore,
    context: BrowserContext,
    row: dict,
    screenshots_dir: Path,
    timeout_ms: int,
    done_counter: list,
    total: int,
    parent_domains: set[str],
    baseline_today: Path | None = None,
    baseline_yest: Path | None = None,
    diff_dir: Path | None = None,
) -> list[dict]:
    url = row["Page URL"]
    netloc = urlparse(url).netloc.lower()

    # Skip external/social URLs entirely — they block bots and are not ours
    if not is_parent_domain(url, parent_domains) or netloc in SOCIAL_HOSTS:
        done_counter[0] += 1
        log.debug("[%d/%d] skip (external)  %s", done_counter[0], total, url)
        return []

    visual_changed, diff_ss = False, ""

    async with sem:
        page = await context.new_page()
        try:
            issues, err = await check_page(page, url, screenshots_dir, timeout_ms)

            # --- visual diff: baseline this page and compare with yesterday ----
            if baseline_today is not None:
                slug = safe_filename(url)
                today_png = str(baseline_today / f"{slug}_full.png")
                ok = await _take_baseline(page, today_png)
                if ok and baseline_yest is not None and diff_dir is not None:
                    yest_png = str(baseline_yest / f"{slug}_full.png")
                    if Path(yest_png).exists():
                        diff_png = str(diff_dir / f"{slug}_diff.png")
                        visual_changed, diff_ss = _compare_baselines(
                            today_png, yest_png, diff_png)
        finally:
            await page.close()

    done_counter[0] += 1
    n = done_counter[0]
    if err:
        log.warning("[%d/%d] ERROR   %s — %s", n, total, url, err)
    elif issues:
        types = ", ".join(sorted({i["type"] for i in issues}))
        log.info("[%d/%d] ISSUES (%d: %s)  %s", n, total, len(issues), types, url)
    else:
        log.info("[%d/%d] ok      %s", n, total, url)

    day = datetime.now().strftime("%Y-%m-%d")
    base = {
        "Date": day,
        "Site #": row.get("Site #", ""),
        "Site Name": row.get("Site Name", ""),
        "Page URL": url,
    }
    results: list[dict] = []

    vc_val = ("yes" if visual_changed else "no") if (baseline_yest is not None) else ""

    if issues:
        for iss in issues:
            results.append({**base,
                "Issue Type":     iss["type"],
                "Element Src":    iss["src"],
                "Alt":            iss.get("alt", ""),
                "ID":             iss.get("id", ""),
                "Class":          iss.get("className", ""),
                "Reason":         iss["reason"],
                "Screenshot":     iss.get("screenshot", ""),
                "Page Error":     "",
                "Visual Change":  vc_val,
                "Diff Screenshot": diff_ss,
            })
    else:
        results.append({**base,
            "Issue Type":     "page-error" if err else "ok",
            "Element Src":    "",
            "Alt": "", "ID": "", "Class": "",
            "Reason":         err if err else "",
            "Screenshot":     "",
            "Page Error":     err,
            "Visual Change":  vc_val,
            "Diff Screenshot": diff_ss,
        })

    return results


async def amain(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("playwright").setLevel(logging.WARNING)

    if args.issue_screenshots:
        return await _capture_issue_screenshots(
            args.issues_input, args.timeout, args.concurrency,
            args.headless.lower() not in ("false", "no", "0"),
        )

    # --- e-mail settings (resolved early so --test-email can exit before crawling) -
    es = _email_settings(args) if (args.test_email or args.email) else {}

    if args.test_email or args.email:
        if not es["user"] or not es["pwd"]:
            cfgfile = ROOT / "config.env"
            miss = [k for k, v in (("EMAIL_USER", es["user"]), ("EMAIL_APP_PASSWORD", es["pwd"])) if not v]
            log.error(
                "E-mail is on but %s not set.\n"
                "config.env %s at %s\n\n"
                "Create/edit config.env next to image_checker.py with:\n"
                "  EMAIL_USER=premshaw.ai@gmail.com\n"
                "  EMAIL_APP_PASSWORD=abcdefghijklmnop\n\n"
                "Or set them for this PowerShell session:\n"
                "  $env:EMAIL_USER = 'premshaw.ai@gmail.com'\n"
                "  $env:EMAIL_APP_PASSWORD = 'abcd efgh ijkl mnop'\n\n"
                "Get a Gmail App password (not your normal password) at:\n"
                "  https://myaccount.google.com/apppasswords",
                " and ".join(miss),
                "EXISTS" if cfgfile.exists() else "NOT FOUND",
                cfgfile,
            )
            return 2
        if args.test_email:
            try:
                _send_email(
                    es,
                    subject=f"Image Checker — test e-mail {datetime.now():%Y-%m-%d %H:%M}",
                    body="Test e-mail from image_checker.py. If you can read this, credentials are working.",
                    attachments=[],
                )
                log.info("Test e-mail sent to %s", ", ".join(es["to"]))
            except Exception as exc:
                log.error("E-mail failed: %s\n%s", exc, _email_error_hint(exc))
                return 2
            return 0

    # --- load CSV ----------------------------------------------------------------
    csv_path = Path(args.input)
    if not csv_path.is_absolute():
        csv_path = ROOT / csv_path
    if not csv_path.exists():
        log.error("Input file not found: %s", csv_path)
        return 2

    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        all_rows = list(csv.DictReader(f))

    # Filter by site if requested
    if args.site:
        wanted = {str(s) for s in args.site}
        all_rows = [r for r in all_rows if r.get("Site #", "") in wanted]

    # Deduplicate: keep one representative row per unique Page URL.
    # Normalise trailing slash so https://example.com and https://example.com/
    # are not checked twice.
    def _normalise(u: str) -> str:
        p = urlparse(u)
        path = p.path.rstrip("/") or "/"
        return p._replace(path=path, fragment="").geturl()

    seen: set[str] = set()
    rows: list[dict] = []
    n_sitemap_only = 0
    for r in all_rows:
        url = r.get("Page URL", "").strip()
        if not url:
            continue
        # Skip URLs that are clearly not web pages (anchors, mailto, tel, javascript)
        scheme = urlparse(url).scheme.lower()
        if scheme not in ("http", "https", ""):
            continue
        # Skip sitemap-only pages (not linked from anywhere — not user-facing)
        if "sitemap-only" in r.get("Status", "").lower():
            n_sitemap_only += 1
            continue
        key = _normalise(url)
        if key in seen:
            continue
        seen.add(key)
        rows.append(r)

    log.info("Loaded %d unique page URLs from %s (skipped %d sitemap-only)",
             len(rows), csv_path.name, n_sitemap_only)

    # --- parent domains (from sites.csv) -----------------------------------------
    parent_domains = load_parent_domains(ROOT / "sites.csv")
    n_external = sum(1 for r in rows
                     if not is_parent_domain(r["Page URL"], parent_domains)
                     or urlparse(r["Page URL"]).netloc.lower() in SOCIAL_HOSTS)
    log.info("Parent domains: %d | URLs to visit: %d | skipping %d external",
             len(parent_domains) // 2, len(rows) - n_external, n_external)

    # --- output paths ------------------------------------------------------------
    day       = datetime.now().strftime("%Y-%m-%d")
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    reports_dir = ROOT / "reports"
    reports_dir.mkdir(exist_ok=True)
    screenshots_dir = reports_dir / "screenshots"
    screenshots_dir.mkdir(exist_ok=True)
    out_csv = reports_dir / f"broken_images_{day}.csv"

    # Visual-diff baseline folders
    baselines_root   = reports_dir / "screenshots" / "baselines"
    baseline_today   = baselines_root / day
    baseline_yest    = baselines_root / yesterday
    diff_dir         = reports_dir / "screenshots" / "diffs" / day
    baseline_today.mkdir(parents=True, exist_ok=True)
    diff_dir.mkdir(parents=True, exist_ok=True)
    has_yesterday = baseline_yest.exists() and any(baseline_yest.iterdir())
    if not has_yesterday:
        log.info("No yesterday baseline found (%s) — visual diff will be skipped this run", baseline_yest)
    else:
        log.info("Yesterday baseline: %s — visual diff enabled", baseline_yest)

    # --- run Playwright ----------------------------------------------------------
    headless = args.headless.lower() not in ("false", "no", "0")
    timeout_ms = args.timeout * 1000
    sem = asyncio.Semaphore(args.concurrency)
    done_counter = [0]

    all_results: list[dict] = []

    async with async_playwright() as pw:
        browser: Browser = await pw.chromium.launch(
            headless=headless,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context: BrowserContext = await browser.new_context(
            viewport={"width": 1440, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            ignore_https_errors=True,
        )

        tasks = [
            worker(sem, context, row, screenshots_dir, timeout_ms,
                   done_counter, len(rows), parent_domains,
                   baseline_today=baseline_today,
                   baseline_yest=baseline_yest if has_yesterday else None,
                   diff_dir=diff_dir)
            for row in rows
        ]
        gathered = await asyncio.gather(*tasks, return_exceptions=True)
        await context.close()
        await browser.close()

    for item in gathered:
        if isinstance(item, Exception):
            log.error("Unhandled worker exception: %s", item)
        else:
            all_results.extend(item)

    # --- filter / write output ---------------------------------------------------
    if args.only_problems:
        write_rows = [r for r in all_results if r["Issue Type"] not in ("ok", "") or r["Page Error"]]
    else:
        write_rows = all_results

    with open(out_csv, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(write_rows)

    n_pages_broken  = len({r["Page URL"] for r in all_results if r["Issue Type"] not in ("ok", "page-error", "")})
    n_pages_error   = len({r["Page URL"] for r in all_results if r["Page Error"]})
    n_broken_imgs   = sum(1 for r in all_results if r["Issue Type"] == "broken-image")
    n_broken_vids   = sum(1 for r in all_results if r["Issue Type"] in ("broken-video", "broken-iframe-video"))
    n_redirects     = sum(1 for r in all_results if r["Issue Type"] == "redirect-external")
    n_visual_change = len({r["Page URL"] for r in all_results if r.get("Visual Change") == "yes"})

    log.info(
        "DONE | %d pages checked | %d with media issues "
        "(%d broken images, %d broken videos, %d bad redirects) | "
        "%d visual changes vs yesterday | %d page errors | report → %s",
        len(rows) - n_external, n_pages_broken,
        n_broken_imgs, n_broken_vids, n_redirects,
        n_visual_change, n_pages_error, out_csv,
    )

    # --- send e-mail -------------------------------------------------------------
    if args.email:
        status_tag = "PROBLEMS FOUND" if (n_pages_broken or n_pages_error or n_visual_change) else "All OK"
        subject = (
            f"Image Checker — {datetime.now():%Y-%m-%d} | {status_tag} | "
            f"{n_pages_broken} broken-image page(s), {n_visual_change} visual change(s), {n_pages_error} error(s)"
        )
        n_visited = len(rows) - n_external
        plain, html = _build_email_body(
            all_results, n_visited, n_pages_broken,
            n_broken_imgs, n_broken_vids, n_redirects, n_pages_error, n_visual_change, out_csv
        )
        try:
            note = _send_email(es, subject, plain, [out_csv], html=html)
            log.info("E-mail sent to %s%s", ", ".join(es["to"]),
                     f" (note: {note})" if note else "")
        except Exception as exc:
            log.error("E-mail failed: %s\n%s", exc, _email_error_hint(exc))

    return 1 if n_pages_broken or n_pages_error else 0


def _find_issues_csv(input_path: str | None) -> Path | None:
    if input_path:
        path = Path(input_path)
        return path if path.is_absolute() else ROOT / path

    for path in (ROOT / "reports" / "check_issues_latest.csv",
                 ROOT / "check_issues_latest.csv"):
        if path.exists():
            return path

    dated = []
    for folder in (ROOT / "reports", ROOT):
        dated.extend(
            path for path in folder.glob("check_issues_*.csv")
            if re.fullmatch(r"check_issues_\d{4}-\d{2}-\d{2}\.csv", path.name)
        )
    return max(dated, key=lambda path: path.stat().st_mtime) if dated else None


async def _capture_issue_screenshots(
    input_path: str | None, timeout_seconds: int, concurrency: int, headless: bool,
) -> int:
    csv_path = _find_issues_csv(input_path)
    if csv_path is None or not csv_path.exists():
        log.error("No pages-checker issue CSV found. Run pages_checker.py first or use --issues-input.")
        return 2

    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        columns = set(reader.fieldnames or [])
        rows = list(reader)
    required = {"Site Name", "URL"}
    if not required.issubset(columns):
        log.error("%s is not an issues CSV (needs columns: Site Name, URL)", csv_path)
        return 2
    if not rows:
        log.info("No issue rows found in %s", csv_path)
        return 0

    counters: dict[str, int] = {}
    jobs = []
    for row in rows:
        issue_url = (row.get("URL") or "").strip()
        if not issue_url:
            log.warning("Skipping issue row without URL for site %s", row.get("Site Name", ""))
            continue
        site_name = (row.get("Site Name") or "").strip() or "site"
        site_id = (row.get("Site #") or "").strip()
        counter_key = site_id or site_name
        counters[counter_key] = counters.get(counter_key, 0) + 1
        site_slug = re.sub(r"[^A-Za-z0-9]+", "-", site_name).strip("-")[:80] or "site"
        screenshot_name = f"{site_slug}_{counters[counter_key]}.png"
        # For failed external links, capture the page containing the link, not the destination.
        target_url = (row.get("Found On") or "").strip() or issue_url
        jobs.append((target_url, issue_url, screenshot_name, site_name))

    if not jobs:
        log.info("No issue URLs found in %s", csv_path)
        return 0

    screenshots_dir = ROOT / "reports" / "issue_screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(concurrency)
    completed = [0]
    failed = [0]

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=headless,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(
            viewport={"width": 1440, "height": 900},
            device_scale_factor=1,
            is_mobile=False,
            ignore_https_errors=True,
        )

        async def capture(target_url: str, issue_url: str, screenshot_name: str, site_name: str):
            async with sem:
                page = await context.new_page()
                screenshot_path = screenshots_dir / screenshot_name
                navigation_error = ""
                try:
                    await page.goto(
                        target_url, wait_until="domcontentloaded",
                        timeout=timeout_seconds * 1000,
                    )
                except PwError as exc:
                    navigation_error = str(exc).splitlines()[0][:200]

                try:
                    if not page.url.startswith(("http://", "https://")):
                        raise PwError(navigation_error or "Page did not navigate to a web URL")
                    if target_url != issue_url:
                        await page.evaluate(
                            """target => {
                                const broken = new URL(target);
                                const link = Array.from(document.querySelectorAll('a[href]')).find(a => {
                                    try {
                                        const href = new URL(a.href);
                                        return href.hostname === broken.hostname &&
                                               href.pathname === broken.pathname;
                                    } catch (_) {
                                        return false;
                                    }
                                });
                                if (link) link.scrollIntoView({block: 'center'});
                            }""",
                            issue_url,
                        )
                    await page.wait_for_timeout(1000)
                    await page.screenshot(
                        path=str(screenshot_path), full_page=False, timeout=20000,
                    )
                    completed[0] += 1
                    log.info("Screenshot %d/%d | %s | %s", completed[0], len(jobs),
                             site_name, screenshot_path.name)
                    if navigation_error:
                        log.warning("Captured after navigation warning for %s: %s",
                                    target_url, navigation_error)
                except PwError as exc:
                    failed[0] += 1
                    log.error("Screenshot failed for %s (%s): %s",
                              target_url, screenshot_name, str(exc).splitlines()[0][:200])
                finally:
                    await page.close()

        try:
            await asyncio.gather(*(capture(*job) for job in jobs))
        finally:
            await context.close()
            await browser.close()

    log.info("Issue screenshots: %d captured, %d failed | %s",
             completed[0], failed[0], screenshots_dir)
    return 2 if failed[0] else 0


# ---------------------------------------------------------------------------
# config.env loader  (same logic as page_lister.py)
# ---------------------------------------------------------------------------

def load_env_file(path: Path):
    """Read KEY="value" lines from config.env into the environment.
    Variables already set in the terminal always win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        val = val.strip()
        if val[:1] in ('"', "'"):
            end = val.find(val[0], 1)
            val = val[1:end] if end != -1 else val[1:]
        else:
            val = val.split(" #")[0].strip().strip("\"'")
        if key and key not in os.environ:
            os.environ[key] = val


# ---------------------------------------------------------------------------
# E-mail helpers  (same logic as page_lister.py)
# ---------------------------------------------------------------------------

def _email_settings(args) -> dict:
    user = os.environ.get("EMAIL_USER", "").strip()
    pwd  = os.environ.get("EMAIL_APP_PASSWORD", "").replace(" ", "").strip().strip("\"'")
    to_raw = (getattr(args, "email_to", None) or os.environ.get("EMAIL_TO", "")
              or "premshaw.ai@gmail.com,rajnandni.ai@gmail.com")
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    return {
        "user": user, "pwd": pwd,
        "from": os.environ.get("EMAIL_FROM", user or "image-checker@localhost"),
        "to":   [t.strip() for t in re.split(r"[;,]", to_raw) if t.strip()],
        "host": host,
        "custom_host": host != "smtp.gmail.com",
        "port": int(os.environ.get("SMTP_PORT", 587)),
        "debug": bool(getattr(args, "email_debug", False)),
    }


def _send_email(es: dict, subject: str, body: str, attachments: list[Path],
                html: str | None = None) -> str:
    """Send e-mail with optional CSV attachments. Returns a note when files were skipped."""
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = es["from"], ", ".join(es["to"]), subject
    note, total, files = "", 0, []
    for p in attachments:
        data = Path(p).read_bytes()
        total += len(data)
        if total > 20_000_000:
            note = f"{Path(p).name} was NOT attached (over 20 MB limit)."
            continue
        files.append((Path(p).name, data))
    msg.set_content(body + (("\n\n" + note) if note else ""))
    if html:
        msg.add_alternative(
            html.replace("</body>", f"<p>{html_lib.escape(note)}</p></body>") if note else html,
            subtype="html",
        )
    for name, data in files:
        msg.add_attachment(data, maintype="text", subtype="csv", filename=name)

    try:
        import truststore
        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        ctx = ssl.create_default_context()

    def _only_plain(srv):
        if "auth" in getattr(srv, "esmtp_features", {}):
            srv.esmtp_features["auth"] = "PLAIN"

    def _deliver(port: int):
        if port == 465:
            with smtplib.SMTP_SSL(es["host"], port, timeout=60, context=ctx) as srv:
                if es["debug"]: srv.set_debuglevel(1)
                if es["user"] and es["pwd"]:
                    _only_plain(srv); srv.login(es["user"], es["pwd"])
                srv.send_message(msg)
        else:
            with smtplib.SMTP(es["host"], port, timeout=60) as srv:
                if es["debug"]: srv.set_debuglevel(1)
                srv.ehlo()
                if srv.has_extn("starttls"):
                    srv.starttls(context=ctx); srv.ehlo()
                if es["user"] and es["pwd"]:
                    _only_plain(srv); srv.login(es["user"], es["pwd"])
                srv.send_message(msg)

    net_errs = (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, ConnectionError, TimeoutError)
    try:
        _deliver(es["port"])
    except net_errs as first:
        if es["port"] == 587 and not es["custom_host"]:
            log.warning("Port 587 failed (%s) — retrying on port 465 ...", first)
            _deliver(465)
        else:
            raise
    return note


def _email_error_hint(e: Exception) -> str:
    m, ml = str(e), str(e).lower()
    if "534" in m or "535" in m or "badcredentials" in ml or "application-specific" in ml:
        return ("Gmail refused the login. Use an App password, not your normal password. "
                "Create one at https://myaccount.google.com/apppasswords")
    if "timed out" in ml or isinstance(e, (TimeoutError, ConnectionError, OSError)):
        return "Could not reach the mail server — check that outbound SMTP (587/465) is not blocked."
    return "See the error above."


def _build_email_body(
    all_results: list[dict],
    n_pages: int,
    n_broken_pages: int,
    n_broken_imgs: int,
    n_broken_vids: int,
    n_redirects: int,
    n_error_pages: int,
    n_visual_changes: int,
    out_csv: Path,
) -> tuple[str, str]:
    """Return (plain_text, html) for the summary e-mail."""
    day = datetime.now().strftime("%Y-%m-%d")
    has_issues = bool(n_broken_pages or n_error_pages)

    issue_rows   = [r for r in all_results if r["Issue Type"] not in ("ok", "page-error", "")]
    error_rows   = [r for r in all_results if r["Page Error"] and r["Issue Type"] == "page-error"]
    visual_rows  = [r for r in all_results if r.get("Visual Change") == "yes"]

    # ---- plain text ----
    lines = [
        f"Image Checker report — {day}", "",
        f"  Pages checked        : {n_pages}",
        f"  Pages with issues    : {n_broken_pages}",
        f"    broken images      : {n_broken_imgs}",
        f"    broken videos      : {n_broken_vids}",
        f"    bad redirects      : {n_redirects}",
        f"  Visual changes (vs yesterday) : {n_visual_changes}",
        f"  Page errors          : {n_error_pages}", "",
    ]
    if issue_rows:
        lines += ["ISSUES", "-" * 60]
        for r in issue_rows:
            lines.append(f"  [{r['Issue Type']}]  {r['Page URL']}")
            lines.append(f"    src: {r['Element Src'][:100]}")
            lines.append(f"    reason: {r['Reason']}" +
                         (f"  alt: {r['Alt']}" if r["Alt"] else ""))
            if r["Screenshot"]:
                lines.append(f"    screenshot: {r['Screenshot']}")
        lines.append("")
    if error_rows:
        lines += ["PAGE ERRORS", "-" * 60]
        for r in error_rows:
            lines.append(f"  {r['Page URL']}")
            lines.append(f"    {r['Page Error']}")
        lines.append("")
    if not issue_rows and not error_rows:
        lines.append("No issues found.")
    lines.append(f"Full report: {out_csv}")
    plain = "\n".join(lines)

    # ---- html ----
    def _esc(s): return html_lib.escape(str(s))
    status_color = "#c0392b" if has_issues else "#27ae60"
    status_text  = (f"{n_broken_pages} page(s) with issues" if has_issues else "All pages OK")

    TYPE_BADGE = {
        "broken-image":        ("#e74c3c", "Broken image"),
        "broken-video":        ("#e67e22", "Broken video"),
        "broken-iframe-video": ("#e67e22", "Video not loading"),
        "redirect-external":   ("#8e44ad", "Bad redirect"),
        "page-error":          ("#95a5a6", "Page error"),
        "visual-change":       ("#2980b9", "Visual change"),
    }

    rows_html = ""
    for r in issue_rows:
        col, label = TYPE_BADGE.get(r["Issue Type"], ("#555", r["Issue Type"]))
        badge = f"<span style='background:{col};color:#fff;padding:2px 6px;border-radius:3px;font-size:11px'>{label}</span>"
        ss = (f'<a href="file:///{_esc(r["Screenshot"])}">screenshot</a>'
              if r["Screenshot"] else "")
        rows_html += (
            f"<tr><td>{badge}</td>"
            f"<td>{_esc(r['Site Name'])}</td>"
            f"<td><a href='{_esc(r['Page URL'])}'>{_esc(r['Page URL'][:60])}</a></td>"
            f"<td style='font-size:11px'>{_esc(r['Element Src'][:70])}</td>"
            f"<td>{_esc(r['Reason'])}</td>"
            f"<td>{ss}</td></tr>\n"
        )
    for r in error_rows:
        badge = "<span style='background:#95a5a6;color:#fff;padding:2px 6px;border-radius:3px;font-size:11px'>Error</span>"
        rows_html += (
            f"<tr><td>{badge}</td>"
            f"<td>{_esc(r['Site Name'])}</td>"
            f"<td><a href='{_esc(r['Page URL'])}'>{_esc(r['Page URL'][:60])}</a></td>"
            f"<td colspan='2' style='color:#c0392b'>{_esc(r['Page Error'])}</td>"
            f"<td></td></tr>\n"
        )

    seen_vc: set[str] = set()
    for r in visual_rows:
        if r["Page URL"] in seen_vc:
            continue
        seen_vc.add(r["Page URL"])
        badge = "<span style='background:#2980b9;color:#fff;padding:2px 6px;border-radius:3px;font-size:11px'>Visual change</span>"
        ds = r.get("Diff Screenshot", "")
        ss = f'<a href="file:///{_esc(ds)}">diff</a>' if ds else "(no diff image)"
        rows_html += (
            f"<tr><td>{badge}</td>"
            f"<td>{_esc(r['Site Name'])}</td>"
            f"<td><a href='{_esc(r['Page URL'])}'>{_esc(r['Page URL'][:60])}</a></td>"
            f"<td colspan='2'>Page looks different from yesterday</td>"
            f"<td>{ss}</td></tr>\n"
        )

    table = ""
    if rows_html:
        table = f"""
<table border="1" cellpadding="5" cellspacing="0"
       style="border-collapse:collapse;font-size:13px;width:100%;margin-top:12px">
  <thead style="background:#2c3e50;color:#fff">
    <tr><th>Type</th><th>Site</th><th>Page</th><th>Element src</th><th>Reason</th><th>Screenshot</th></tr>
  </thead>
  <tbody>{rows_html}</tbody>
</table>"""

    html = f"""<!DOCTYPE html><html><body style="font-family:Arial,sans-serif;font-size:14px">
<h2 style="color:#2c3e50">Image Checker — {_esc(day)}</h2>
<table cellpadding="4">
  <tr><td><b>Pages visited</b></td><td>{n_pages}</td></tr>
  <tr><td><b>Pages with issues</b></td><td style="color:{status_color}">{n_broken_pages}</td></tr>
  <tr><td><b>Broken images</b></td><td>{n_broken_imgs}</td></tr>
  <tr><td><b>Broken videos</b></td><td>{n_broken_vids}</td></tr>
  <tr><td><b>Bad redirects</b></td><td>{n_redirects}</td></tr>
  <tr><td><b>Visual changes (vs yesterday)</b></td><td style="color:#2980b9"><b>{n_visual_changes}</b></td></tr>
  <tr><td><b>Page errors</b></td><td>{n_error_pages}</td></tr>
  <tr><td><b>Status</b></td><td style="color:{status_color}"><b>{_esc(status_text)}</b></td></tr>
</table>
{table}
<p style="color:#7f8c8d;font-size:11px">Full CSV attached — {_esc(str(out_csv))}</p>
</body></html>"""

    return plain, html


# ---------------------------------------------------------------------------


async def _take_baseline(page: Page, path: str) -> bool:
    """Take a full-page screenshot for visual-diff baseline. Returns True on success."""
    try:
        await page.evaluate("window.scrollTo(0, 0)")
        await page.wait_for_timeout(300)
        await page.screenshot(path=path, full_page=True, timeout=20000)
        return True
    except Exception as exc:
        log.debug("Baseline screenshot failed for %s: %s", path, exc)
        return False


def _compare_baselines(today_png: str, yesterday_png: str, diff_png: str) -> tuple[bool, str]:
    """
    Compare today's full-page screenshot against yesterday's.
    Returns (changed, diff_screenshot_path).
    diff_png is the path where the cropped changed region will be saved.
    """
    if not _HAS_PIL:
        return False, ""
    try:
        img_now  = Image.open(today_png).convert("RGB")
        img_prev = Image.open(yesterday_png).convert("RGB")

        # Quick perceptual hash check first
        if (_imagehash.phash(img_now) - _imagehash.phash(img_prev)) <= _HASH_THRESHOLD:
            return False, ""

        # Pad both to the same canvas size for a pixel-level diff
        w = max(img_now.width,  img_prev.width)
        h = max(img_now.height, img_prev.height)
        if img_now.size != (w, h):
            c = Image.new("RGB", (w, h), (255, 255, 255))
            c.paste(img_now, (0, 0))
            img_now = c
        if img_prev.size != (w, h):
            c = Image.new("RGB", (w, h), (255, 255, 255))
            c.paste(img_prev, (0, 0))
            img_prev = c

        bbox = ImageChops.difference(img_now, img_prev).getbbox()
        if bbox is None:
            return False, ""

        x1, y1, x2, y2 = bbox
        if (x2 - x1) * (y2 - y1) < _MIN_DIFF_AREA:
            return False, ""

        # Pad the crop so there's context around the change
        pad = 60
        x1 = max(0, x1 - pad)
        y1 = max(0, y1 - pad)
        x2 = min(w, x2 + pad)
        y2 = min(h, y2 + pad)
        img_now.crop((x1, y1, x2, y2)).save(diff_png)
        return True, diff_png
    except Exception as exc:
        log.debug("Visual diff comparison failed: %s", exc)
        return False, ""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Check every page URL for broken images using a real browser.",
    )
    # Prefer all_pages.csv (persistent canonical list) at the repo root;
    # fall back to the newest dated reports/all_pages_*.csv.
    if (ROOT / "all_pages.csv").exists():
        default_input = "all_pages.csv"
    else:
        latest = sorted(ROOT.glob("reports/all_pages_*.csv"))
        default_input = str(latest[-1].relative_to(ROOT)) if latest else "all_pages.csv"

    p.add_argument(
        "--input", default=default_input,
        help=f"Path to the all_pages report CSV (default: {default_input})",
    )
    p.add_argument(
        "--issue-screenshots", action="store_true",
        help="Capture desktop screenshots for pages-checker issues instead of checking media",
    )
    p.add_argument(
        "--issues-input",
        help="Pages-checker issue CSV (default: newest check_issues CSV in reports/ or this folder)",
    )
    p.add_argument("--site", nargs="*", help="Only check these site numbers")
    p.add_argument(
        "--concurrency", type=int, default=5,
        help="Number of browser tabs open at once (default: 5)",
    )
    p.add_argument(
        "--timeout", type=int, default=30,
        help="Per-page navigation timeout in seconds (default: 30)",
    )
    p.add_argument(
        "--only-problems", action="store_true",
        help="Write only pages with broken images or errors to the CSV",
    )
    p.add_argument(
        "--headless", default="true",
        help="Run browser headlessly — pass 'false' to watch it (default: true)",
    )
    p.add_argument(
        "--email", action="store_true",
        help="Send a summary e-mail with the CSV attached when the check finishes",
    )
    p.add_argument(
        "--email-to", default="",
        help="Recipient address(es), comma-separated (default: EMAIL_TO env var or EMAIL_USER)",
    )
    p.add_argument(
        "--test-email", action="store_true",
        help="Check e-mail credentials only — no crawling",
    )
    p.add_argument("--email-debug", action="store_true", help=argparse.SUPPRESS)
    return p


if __name__ == "__main__":
    load_env_file(ROOT / "config.env")
    sys.exit(asyncio.run(amain(build_parser().parse_args())))
