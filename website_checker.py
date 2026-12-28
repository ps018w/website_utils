#!/usr/bin/env python3
"""
Visits every unique Page URL from an all_pages report CSV, loads the page in a real
browser (Playwright/Chromium), and checks every <img> element for broken or
not-loading images.  Takes a full-page screenshot for every page that has at
least one broken image.

Output (folder ./reports):
  broken_images_YYYY-MM-DD.csv         — full run results
  broken_images_issues_YYYY-MM-DD.csv  — one issue summary row per checked page
  website_checker_issue_images_YYYY-MM-DD.zip — issue and diff screenshots
  screenshots/                   — PNG for each page that had broken images
  screenshots/issues/            — proof PNG for every detected issue

Usage:
    python website_checker.py
    python website_checker.py --input reports/all_pages_2026-12-21.csv
    python website_checker.py --issue-screenshots  # screenshot each issue from pages_checker.py
    python website_checker.py --issue-screenshots --issues-input reports/check_issues_latest.csv
    python website_checker.py --site 1 2
    python website_checker.py --concurrency 4
    python website_checker.py --only-problems          # skip clean pages in CSV
    python website_checker.py --headless false         # watch the browser (debug)
    python website_checker.py --email                  # send results by e-mail when done
    python website_checker.py --email --email-to a@b.com,c@d.com
    python website_checker.py --test-email             # check e-mail credentials only, no crawling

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
import shutil
import zipfile
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlparse

# Visual hashing is lightweight; keep BLAS from allocating a thread pool per page worker.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

try:
    from PIL import Image, ImageChops, ImageDraw
    import imagehash as _imagehash
    _HAS_PIL = True
except ImportError:
    _HAS_PIL = False

from playwright.async_api import async_playwright, Browser, BrowserContext, Page, Error as PwError

ROOT = Path(__file__).resolve().parent
DESKTOP_VIEWPORT_WIDTH = 1728
DESKTOP_VIEWPORT_HEIGHT = 900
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
        if (!img.hasAttribute('src') && !img.hasAttribute('srcset') &&
            !img.hasAttribute('data-src') && !img.hasAttribute('data-srcset')) {
            const r = img.getBoundingClientRect();
            broken.push({
                src: '',
                alt: img.alt || '',
                id: img.id || '',
                className: img.className || '',
                reason: 'missing-source',
                scrollY: Math.round(window.scrollY + r.top),
                visible: r.width > 0 && r.height > 0,
                issueType: 'broken-image',
            });
            continue;
        }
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
                issueType: 'broken-image',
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

_PROBE_VIDEOS_JS = """
async () => {
    const results = [];
    for (const [index, video] of Array.from(document.querySelectorAll('video')).entries()) {
        const src = video.currentSrc || video.src ||
            Array.from(video.querySelectorAll('source')).map(s => s.src).find(Boolean) || '';
        if (!src) continue;
        let outcome = 'not-tested';
        let before = video.currentTime || 0;
        try {
            video.muted = true;
            await Promise.race([
                video.play(),
                new Promise(resolve => setTimeout(resolve, 3000)),
            ]);
            await new Promise(resolve => setTimeout(resolve, 1800));
            const after = video.currentTime || 0;
            if (video.error) {
                outcome = 'media-error-' + video.error.code;
            } else if (video.readyState < 2) {
                outcome = 'not-playable';
            } else if (after <= before) {
                outcome = 'playback-timeout';
            } else {
                outcome = 'playable';
            }
            video.pause();
        } catch (error) {
            outcome = 'playback-error';
        }
        if (outcome !== 'playable') {
            const r = video.getBoundingClientRect();
            results.push({
                type: 'video-not-playable',
                src,
                reason: outcome,
                scrollY: Math.round(window.scrollY + r.top),
                visible: r.width > 0 && r.height > 0,
            });
        }
    }
    return results;
}
"""

_PAGE_AUDIT_JS = """
() => {
    const issues = [];
    const pageUrl = window.location.href;
    const title = (document.querySelector('title')?.textContent || '').trim();
    const descriptions = Array.from(document.querySelectorAll('meta[name="description"]'));
    const description = descriptions.map(el => (el.content || '').trim()).find(Boolean) || '';
    const canonicals = Array.from(document.querySelectorAll('link[rel="canonical"]'));
    const canonical = canonicals.map(el => (el.href || '').trim()).find(Boolean) || '';
    const robots = (document.querySelector('meta[name="robots"]')?.content || '').trim();
    const h1s = Array.from(document.querySelectorAll('h1'));
    const ogTitle = (document.querySelector('meta[property="og:title"]')?.content || '').trim();
    const ogDescription = (document.querySelector('meta[property="og:description"]')?.content || '').trim();

    const add = (type, src, reason, element, extra = {}) => {
        const r = element?.getBoundingClientRect?.();
        issues.push({
            type, src: src || pageUrl, reason,
            scrollY: r ? Math.round(window.scrollY + r.top) : 0,
            visible: r ? r.width > 0 && r.height > 0 : true,
            alt: '', id: element?.id || '', className: element?.className || '',
            ...extra,
        });
    };

    if (!title) add('seo-missing-title', pageUrl, 'missing-or-empty-title', document.body);
    if (!description) add('seo-missing-description', pageUrl, 'missing-or-empty-meta-description', document.body);
    if (!canonical) add('seo-missing-canonical', pageUrl, 'missing-canonical-link', document.body);
    if (h1s.length !== 1) add('seo-h1', pageUrl, h1s.length === 0 ? 'missing-h1' : 'multiple-h1-elements',
                              h1s[0] || document.body);
    if (!ogTitle) add('seo-missing-og-title', pageUrl, 'missing-open-graph-title', document.body);
    if (!ogDescription) add('seo-missing-og-description', pageUrl, 'missing-open-graph-description', document.body);
    if (!robots) add('seo-missing-robots', pageUrl, 'robots-meta-not-defined', document.body);

    const htmlLang = (document.documentElement.lang || '').trim();
    if (!htmlLang) add('content-missing-language', pageUrl, 'html-lang-attribute-missing', document.documentElement);

    const pageText = (document.body?.innerText || '').replace(/\\s+/g, ' ').trim();
    let duplicateWord = null;
    const duplicateScopeSelector =
        'p,h1,h2,h3,h4,h5,h6,li,blockquote,figcaption,dt,dd,div';
    for (const scope of document.querySelectorAll(duplicateScopeSelector)) {
        if (scope.closest('header,nav,footer,aside,[role="navigation"]') ||
            scope.querySelector(duplicateScopeSelector)) continue;
        const walker = document.createTreeWalker(scope, NodeFilter.SHOW_TEXT);
        const text = [];
        let textNode;
        while ((textNode = walker.nextNode())) {
            const parent = textNode.parentElement;
            if (!parent || parent.closest(
                'script,style,noscript,template,svg,[aria-hidden="true"]'
            )) continue;
            const style = window.getComputedStyle(parent);
            if (style.display === 'none' || style.visibility === 'hidden' ||
                Number(style.opacity || 1) <= 0.05 || parent.getClientRects().length === 0) {
                continue;
            }
            text.push(textNode.nodeValue || '');
        }
        const match = text.join('').match(/\\b([A-Za-z]{2,})\\s+\\1\\b/i);
        if (match) {
            duplicateWord = {text: match[0], scope};
            break;
        }
    }
    if (duplicateWord) {
        const phrase = duplicateWord.text.replace(/\\s+/g, ' ');
        add('content-duplicate-word', pageUrl,
            `Repeated word "${phrase}" appears consecutively in this content block.`,
            duplicateWord.scope, {highlightText: duplicateWord.text});
    }

    const placeholders = [
        'lorem ipsum', 'lorem-ipsum', 'coming soon', 'coming-soon',
        'todo', 'tbd', 'to be added', 'placeholder', 'sample text',
    ];
    for (const marker of placeholders) {
        if (pageText.toLowerCase().includes(marker)) {
            add('content-placeholder', pageUrl, 'placeholder-text-found: ' + marker, document.body);
            break;
        }
    }

    const viewportWidth = document.documentElement.clientWidth;
    const documentWidth = document.documentElement.scrollWidth;
    if (documentWidth > viewportWidth + 1) {
        add('responsive-horizontal-overflow', pageUrl,
            `horizontal-overflow ${documentWidth}px>${viewportWidth}px`, document.documentElement);
    }
    const clipped = Array.from(document.querySelectorAll('body *')).filter(el => {
        const r = el.getBoundingClientRect();
        const style = getComputedStyle(el);
        return r.width > 0 && r.height > 0 && style.overflow !== 'visible' &&
               (el.scrollWidth > el.clientWidth + 2 || el.scrollHeight > el.clientHeight + 2);
    }).slice(0, 10);
    for (const element of clipped) {
        add('responsive-clipped-content', pageUrl, 'possible-clipped-content', element);
    }

    const duplicateIds = new Map();
    for (const element of document.querySelectorAll('[id]')) {
        const id = element.id;
        duplicateIds.set(id, (duplicateIds.get(id) || 0) + 1);
    }
    for (const [id, count] of duplicateIds) {
        if (count > 1) {
            const element = document.getElementById(id);
            add('content-duplicate-id', '#' + id, `duplicate-id-count:${count}`, element);
        }
    }

    for (const [index, video] of Array.from(document.querySelectorAll('video')).entries()) {
        const r = video.getBoundingClientRect();
        const src = video.currentSrc || video.src ||
            Array.from(video.querySelectorAll('source')).map(s => s.src).find(Boolean) || '';
        if (!video.hasAttribute('controls')) {
            add('video-missing-controls', src, 'video-controls-attribute-missing', video);
        }
        if (!video.querySelector('track[kind="captions"], track[kind="subtitles"]')) {
            add('video-missing-captions', src, 'captions-or-subtitles-track-missing', video);
        }
        if (!video.hasAttribute('poster') && r.width > 0 && r.height > 0) {
            add('video-missing-poster', src, 'video-poster-missing', video);
        }
    }

    const links = Array.from(document.querySelectorAll('a[href]')).slice(0, 100).map((a, index) => ({
        href: a.href,
        raw: a.getAttribute('href') || '',
        text: (a.textContent || '').trim().slice(0, 120),
        scrollY: Math.round(window.scrollY + a.getBoundingClientRect().top),
        visible: a.getBoundingClientRect().width > 0 && a.getBoundingClientRect().height > 0,
    })).filter(link => link.href && !link.raw.startsWith('#') &&
                      !link.raw.toLowerCase().startsWith('mailto:') &&
                      !link.raw.toLowerCase().startsWith('tel:') &&
                      !link.raw.toLowerCase().startsWith('javascript:'));

    return {issues, links};
}
"""

FIELDNAMES = [
    "Date", "Site #", "Site Name", "Page URL", "Issue Type",
    "Element Src", "Alt", "ID", "Class", "Reason",
    "Screenshot", "Baseline Screenshot", "Diff Screenshot",
    "Page Error", "Visual Change", "Viewport",
]

ISSUE_SUMMARY_FIELDS = [
    "Date", "Site #", "Site Name", "Page URL", "Test Type", "Issue", "Snapshot",
]

TYPE_BADGE = {
    "broken-image":        ("#e74c3c", "Broken image"),
    "broken-video":        ("#e67e22", "Video loading"),
    "broken-iframe-video": ("#e67e22", "Video loading"),
    "video-not-playable":  ("#e67e22", "Video playback"),
    "redirect-external":   ("#8e44ad", "Bad redirect"),
    "page-error":          ("#95a5a6", "Page error"),
    "console-error":       ("#7f8c8d", "Console error"),
    "request-failed":      ("#7f8c8d", "Request failed"),
    "broken-link":         ("#c0392b", "Broken link"),
    "seo-missing-title":   ("#16a085", "Missing SEO title"),
    "seo-missing-description": ("#16a085", "Missing meta description"),
    "seo-missing-canonical": ("#16a085", "Missing canonical"),
    "seo-missing-robots":  ("#16a085", "Missing robots meta"),
    "seo-h1":              ("#16a085", "H1 issue"),
    "seo-missing-og-title": ("#16a085", "Missing OG title"),
    "seo-missing-og-description": ("#16a085", "Missing OG description"),
    "seo-missing-sitemap": ("#16a085", "Missing sitemap"),
    "responsive-horizontal-overflow": ("#2980b9", "Responsiveness"),
    "mobile-responsive-horizontal-overflow": ("#2980b9", "Mobile responsiveness"),
    "mobile-responsive-clipped-content": ("#2980b9", "Mobile responsiveness"),
    "content-placeholder": ("#8e44ad", "Placeholder content"),
    "content-duplicate-word": ("#8e44ad", "Duplicate word"),
    "content-missing-language": ("#8e44ad", "Missing language"),
    "video-missing-controls": ("#e67e22", "Video controls missing"),
    "video-missing-captions": ("#e67e22", "Video captions missing"),
    "video-missing-poster": ("#e67e22", "Video poster missing"),
    "visual-change":       ("#2980b9", "Visual change"),
}


def _page_issue_rows(results: list[dict]) -> list[dict]:
    pages: dict[tuple[str, str, str], dict] = {}
    for row in results:
        site_number = str(row.get("Site #", ""))
        site_name = str(row.get("Site Name", ""))
        page_url = str(row.get("Page URL", ""))
        key = (site_number, site_name, page_url)
        page = pages.setdefault(key, {
            "Date": row.get("Date", ""),
            "Site #": site_number,
            "Site Name": site_name,
            "Page URL": page_url,
            "test_types": [],
            "issues": [],
            "snapshots": [],
        })

        issue_type = str(row.get("Issue Type", "")).strip()
        if row.get("Page Error"):
            issue_type = "page-error"
        if issue_type in ("", "ok") and not row.get("Page Error"):
            continue

        label = TYPE_BADGE.get(
            issue_type, ("#555", issue_type.replace("-", " ").title()),
        )[1]
        if label not in page["test_types"]:
            page["test_types"].append(label)

        details = []
        element_src = str(row.get("Element Src", "")).strip()
        reason = str(row.get("Page Error") or row.get("Reason") or "").strip()
        if element_src:
            details.append(element_src)
        if reason:
            details.append(reason)
        page["issues"].append(
            f"- {label}: {' - '.join(details)}" if details else f"- {label}"
        )

        screenshot = str(row.get("Screenshot") or "").strip()
        if screenshot:
            snapshot = f"- {Path(screenshot).name} ({label})"
            if snapshot not in page["snapshots"]:
                page["snapshots"].append(snapshot)

    summary_rows = []
    for page in pages.values():
        summary_rows.append({
            "Date": page["Date"],
            "Site #": page["Site #"],
            "Site Name": page["Site Name"],
            "Page URL": page["Page URL"],
            "Test Type": "; ".join(page["test_types"]) or "All checks",
            "Issue": "\n".join(page["issues"]) or "No issues detected",
            "Snapshot": "\n".join(page["snapshots"]),
        })
    return summary_rows


def _write_issue_summary_csv(path: Path, results: list[dict]) -> Path:
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=ISSUE_SUMMARY_FIELDS)
        writer.writeheader()
        writer.writerows(_page_issue_rows(results))
    return path


def _issue_image_paths(results: list[dict], root: Path) -> list[Path]:
    image_paths: list[Path] = []
    seen: set[Path] = set()
    for row in results:
        for key in ("Screenshot", "Diff Screenshot"):
            value = str(row.get(key, "")).strip()
            if not value:
                continue
            image_path = Path(value)
            if not image_path.is_absolute():
                image_path = root / image_path
            if image_path.suffix.lower() != ".png":
                continue
            resolved = image_path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                image_paths.append(resolved)
    return image_paths


def _create_issue_images_zip(
    image_paths: list[Path], zip_path: Path, screenshots_dir: Path,
) -> tuple[int, int]:
    archive_files: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    missing_count = 0
    screenshots_root = screenshots_dir.resolve()
    for image_path in image_paths:
        resolved = image_path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if not resolved.is_file():
            missing_count += 1
            continue
        if resolved.suffix.lower() != ".png":
            continue
        try:
            archive_name = resolved.relative_to(screenshots_root).as_posix()
        except ValueError:
            raise ValueError(f"Issue image is outside the screenshots directory: {resolved}")
        archive_files.append((resolved, archive_name))

    if not archive_files:
        return 0, missing_count
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for image_path, archive_name in archive_files:
            archive.write(image_path, arcname=archive_name)
    return len(archive_files), missing_count


# Visual diff tuning
_HASH_THRESHOLD = 8    # phash distance 0–64; ≤ this = "looks the same"
_MIN_DIFF_AREA  = 300  # ignore changed bounding boxes smaller than this px²


def safe_filename(url: str, max_len: int = 120) -> str:
    slug = url.replace("https://", "").replace("http://", "")
    for ch in r'/\:*?"<>|':
        slug = slug.replace(ch, "_")
    return slug[:max_len]


def baseline_slug(row: dict, url: str) -> str:
    site_number = str(row.get("Site #", "")).strip()
    site_name = str(row.get("Site Name", "")).strip()
    site_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", site_name).strip("_")[:60] or "site"
    page_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", safe_filename(url, max_len=90)).strip("_")
    prefix = f"S{site_number}_{site_slug}" if site_number else site_slug or "site"
    return f"{prefix}__{page_slug}"


def baseline_site_prefix(row: dict) -> str:
    site_number = str(row.get("Site #", "")).strip()
    site_name = str(row.get("Site Name", "")).strip()
    site_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", site_name).strip("_")[:60] or "site"
    return f"S{site_number}_{site_slug}" if site_number else site_slug or "site"


def merge_baseline_for_rows(
    source: Path,
    destination: Path,
    rows: list[dict],
    *,
    preserve_missing: bool = False,
) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    prefixes = {baseline_site_prefix(row) for row in rows}

    if not preserve_missing:
        for entry in list(destination.iterdir()):
            if any(entry.name.startswith(prefix) for prefix in prefixes):
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()

    if not source.exists():
        return

    for entry in source.iterdir():
        target = destination / entry.name
        if entry.is_dir():
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(entry, target)
        elif entry.is_file():
            shutil.copy2(entry, target)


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


def _annotate_visual_proof(source: str, destination: Path, page_url: str) -> None:
    """Add page URL and a red issue-area border to a visual-diff proof."""
    if not _HAS_PIL:
        shutil.copy2(source, destination)
        return
    try:
        image = Image.open(source).convert("RGB")
        toolbar_height = 58
        framed = Image.new(
            "RGB", (image.width, image.height + toolbar_height), (255, 255, 255)
        )
        framed.paste(image, (0, toolbar_height))
        draw = ImageDraw.Draw(framed)
        draw.rectangle((0, 0, image.width, toolbar_height), fill=(245, 234, 242))
        draw.text((16, 20), "<    >    Reload", fill=(85, 76, 84))
        address_left, address_right = 250, image.width - 16
        draw.rounded_rectangle(
            (address_left, 10, address_right, 48),
            radius=19,
            fill=(255, 255, 255),
        )
        parsed_url = urlparse(page_url)
        display_url = f"{parsed_url.netloc}{parsed_url.path}"
        if parsed_url.query:
            display_url += f"?{parsed_url.query}"
        if parsed_url.fragment:
            display_url += f"#{parsed_url.fragment}"
        max_chars = max(1, (address_right - address_left - 32) // 7)
        if len(display_url) > max_chars:
            display_url = display_url[:max_chars - 3] + "..."
        draw.text((address_left + 14, 21), display_url, fill=(40, 40, 40))
        border = 6
        draw.rectangle((border, toolbar_height + border,
                        image.width - border - 1,
                        image.height + toolbar_height - border - 1),
                       outline=(255, 26, 26), width=border)
        framed.save(destination)
    except Exception as exc:
        log.debug("Visual proof annotation failed: %s", exc)
        shutil.copy2(source, destination)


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


async def _issue_screenshot_at(
    page: Page,
    scroll_y: int,
    row: dict,
    url: str,
    issue_dir: Path,
    issue_type: str,
    issue_number: int,
    issue_src: str = "",
    highlight_text: str = "",
) -> str:
    """Capture and retain a proof screenshot for a detected issue."""
    issue_dir.mkdir(parents=True, exist_ok=True)
    slug = baseline_slug(row, url)
    ss_name = f"{slug}__{issue_type}_{issue_number}_proof.png"
    ss_path = str(issue_dir / ss_name)
    from issue_screenshot import dismiss_unrelated_popups, save_image_with_url

    await dismiss_unrelated_popups(page, issue_src, issue_type, highlight_text)
    target = max(0, scroll_y - 220)
    await page.evaluate(f"window.scrollTo(0, {target})")
    await page.wait_for_timeout(350)
    await page.evaluate(
        """
        ({issueType, issueSrc, issueNumber, highlightText}) => {
            document.querySelectorAll('[data-proof-banner="1"]').forEach(el => el.remove());
            document.querySelectorAll('[data-proof-marker="1"]').forEach(el => el.remove());
            document.querySelectorAll('[data-proof-highlight="1"]').forEach(el => {
                el.style.outline = el.dataset.proofOriginalOutline || '';
                el.style.outlineOffset = el.dataset.proofOriginalOffset || '';
                el.style.backgroundColor = el.dataset.proofOriginalBackground || '';
                delete el.dataset.proofOriginalOutline;
                delete el.dataset.proofOriginalOffset;
                delete el.dataset.proofOriginalBackground;
                delete el.dataset.proofHighlight;
            });

            if (issueType === 'content-duplicate-word' && highlightText) {
                const scopeSelector =
                    'p,h1,h2,h3,h4,h5,h6,li,blockquote,figcaption,dt,dd,div';
                for (const scope of document.querySelectorAll(scopeSelector)) {
                    if (scope.closest('header,nav,footer,aside,[role="navigation"]') ||
                        scope.querySelector(scopeSelector)) continue;
                    const walker = document.createTreeWalker(scope, NodeFilter.SHOW_TEXT);
                    const textNodes = [];
                    let combined = '';
                    let textNode;
                    while ((textNode = walker.nextNode())) {
                        const parent = textNode.parentElement;
                        if (!parent || parent.closest(
                            'script,style,noscript,template,svg,[aria-hidden="true"]'
                        )) continue;
                        const style = getComputedStyle(parent);
                        if (style.display === 'none' || style.visibility === 'hidden' ||
                            Number(style.opacity || 1) <= 0.05 ||
                            parent.getClientRects().length === 0) continue;
                        const start = combined.length;
                        combined += textNode.nodeValue || '';
                        textNodes.push({node: textNode, start, end: combined.length});
                    }
                    const start = combined.toLowerCase().indexOf(highlightText.toLowerCase());
                    if (start < 0) continue;
                    const end = start + highlightText.length;
                    const startNode = textNodes.find(item => start >= item.start && start < item.end);
                    const endNode = textNodes.find(item => end > item.start && end <= item.end);
                    if (!startNode || !endNode) continue;
                    const range = document.createRange();
                    range.setStart(startNode.node, start - startNode.start);
                    range.setEnd(endNode.node, end - endNode.start);
                    const rect = range.getBoundingClientRect();
                    if (rect.width <= 0 || rect.height <= 0) continue;
                    const marker = document.createElement('div');
                    marker.dataset.proofMarker = '1';
                    Object.assign(marker.style, {
                        position: 'fixed',
                        left: `${rect.left - 4}px`,
                        top: `${rect.top - 4}px`,
                        width: `${rect.width + 8}px`,
                        height: `${rect.height + 8}px`,
                        border: '3px solid #ff2222',
                        background: 'rgba(255, 0, 0, 0.08)',
                        boxSizing: 'border-box',
                        pointerEvents: 'none',
                        zIndex: '2147483647'
                    });
                    document.body.appendChild(marker);
                    const label = document.createElement('div');
                    label.dataset.proofMarker = '1';
                    label.textContent = `Duplicate word: ${highlightText.replace(/\\s+/g, ' ')}`;
                    Object.assign(label.style, {
                        position: 'fixed',
                        left: `${Math.max(2, rect.left)}px`,
                        top: `${Math.max(2, rect.top - 34)}px`,
                        padding: '5px 8px',
                        color: '#fff',
                        background: '#c00000',
                        font: 'bold 14px Arial, sans-serif',
                        pointerEvents: 'none',
                        zIndex: '2147483647'
                    });
                    document.body.appendChild(label);
                    return;
                }
            }

            let candidates = [];
            if (issueType.includes('image')) {
                candidates = Array.from(document.querySelectorAll('img'));
            } else if (issueType.includes('video') || issueType.includes('iframe')) {
                candidates = Array.from(document.querySelectorAll('video, iframe'));
            } else if (issueType.includes('link')) {
                candidates = Array.from(document.querySelectorAll('a[href]'));
            }
            if (issueSrc) {
                const normalize = value => {
                    try {
                        const parsed = new URL(value, document.baseURI);
                        const path = parsed.pathname.split('/').filter(Boolean).join('/');
                        return parsed.origin + (path ? '/' + path : '');
                    } catch (_) {
                        return value;
                    }
                };
                const targetSrc = normalize(issueSrc);
                const matching = candidates.filter(el => {
                    const elSrc = el.href || el.currentSrc || el.src ||
                        el.getAttribute('src') || '';
                    return normalize(elSrc) === targetSrc;
                });
                candidates = matching;
            }
            const target = issueSrc
                ? candidates[0]
                : (candidates[issueNumber - 1] || candidates[0]);
            if (target) {
                const rect = target.getBoundingClientRect();
                if (rect.width > 0 && rect.height > 0) {
                    target.dataset.proofOriginalOutline = target.style.outline;
                    target.dataset.proofOriginalOffset = target.style.outlineOffset;
                    target.dataset.proofOriginalBackground = target.style.backgroundColor;
                    target.dataset.proofHighlight = '1';
                    if (rect.width > 320 && rect.height > 180) {
                        target.style.outline = '4px solid #ff2222';
                        target.style.outlineOffset = '0px';
                    } else {
                        target.style.backgroundColor = '#ffff00';
                        target.style.outline = '3px solid #ff3333';
                        target.style.outlineOffset = '6px';
                    }
                }
            }
        }
        """,
        {"issueType": issue_type, "issueSrc": issue_src,
         "issueNumber": issue_number, "highlightText": highlight_text},
    )
    screenshot_bytes = await page.screenshot(full_page=False, timeout=15000)
    await save_image_with_url(url, screenshot_bytes, Path(ss_path))
    await page.evaluate(
        """
        () => {
            document.querySelectorAll('[data-proof-banner="1"]').forEach(el => el.remove());
            document.querySelectorAll('[data-proof-marker="1"]').forEach(el => el.remove());
            document.querySelectorAll('[data-proof-highlight="1"]').forEach(el => {
                el.style.outline = el.dataset.proofOriginalOutline || '';
                el.style.outlineOffset = el.dataset.proofOriginalOffset || '';
                el.style.backgroundColor = el.dataset.proofOriginalBackground || '';
                delete el.dataset.proofOriginalOutline;
                delete el.dataset.proofOriginalOffset;
                delete el.dataset.proofOriginalBackground;
                delete el.dataset.proofHighlight;
            });
        }
        """
    )
    return ss_path


async def check_page(
    page: Page,
    url: str,
    screenshots_dir: Path,
    timeout_ms: int,
    issue_dir: Path | None = None,
    row: dict | None = None,
) -> tuple[list[dict], str]:
    """
    Navigate to *url*, check for broken images, broken videos, and unexpected
    redirects.  Returns (issues, page_error).

    Each issue dict has: type, src, alt, id, className, reason, screenshot.
    """
    page_error = ""
    issues: list[dict] = []
    console_errors: list[str] = []
    request_failures: list[tuple[str, str]] = []

    def on_console(message):
        if message.type == "error":
            text = message.text.strip()
            if text and text not in console_errors:
                console_errors.append(text[:300])

    def on_request_failed(request):
        failure = request.failure
        request_failures.append((
            request.url,
            str(failure)[:200] if failure else "request-failed",
        ))

    page.on("console", on_console)
    page.on("requestfailed", on_request_failed)

    try:
        resp = await page.goto(url, wait_until="networkidle", timeout=timeout_ms)
        if resp is not None and resp.status >= 400:
            page_error = f"HTTP {resp.status}"
            if issue_dir is not None and row is not None:
                await _issue_screenshot_at(
                    page, 0, row, url, issue_dir, "page-error", 1, url,
                )
            return issues, page_error

        # -- redirect check: did we land on an external / social site? -----------
        final_url = page.url
        final_host = urlparse(final_url).netloc.lower()
        orig_host  = urlparse(url).netloc.lower()
        if final_host != orig_host:
            status = resp.status if resp else 0
            is_social = final_host in SOCIAL_HOSTS or final_host.lstrip("www.") in SOCIAL_HOSTS
            if is_social or status >= 400:
                reason = "social-site" if is_social else f"HTTP-{status}"
                proof = ""
                if issue_dir is not None and row is not None:
                    proof = await _issue_screenshot_at(
                        page, 0, row, url, issue_dir, "redirect-external", 1, final_url,
                    )
                issues.append({
                    "type":    "redirect-external",
                    "src":     final_url,
                    "alt":     "", "id": "", "className": "",
                    "reason":  f"redirected-to-{reason}",
                    "scrollY": 0, "visible": True,
                    "screenshot": proof,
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

        # -- SEO, content, responsive, and video metadata audits ----------------
        desktop_audit = await page.evaluate(_PAGE_AUDIT_JS)
        for i, audit_issue in enumerate(desktop_audit["issues"], start=1):
            ss = ""
            if issue_dir is not None and row is not None:
                ss = await _issue_screenshot_at(
                    page, audit_issue["scrollY"], row, url, issue_dir,
                    audit_issue["type"], i, audit_issue["src"],
                    audit_issue.get("highlightText", ""),
                )
            else:
                ss = await _screenshot_at(
                    page, audit_issue["scrollY"], url, screenshots_dir,
                    f"audit{i}",
                )
            issues.append({
                "type": audit_issue["type"],
                "src": audit_issue["src"],
                "alt": audit_issue["alt"],
                "id": audit_issue["id"],
                "className": audit_issue["className"],
                "reason": audit_issue["reason"],
                "scrollY": audit_issue["scrollY"],
                "visible": audit_issue["visible"],
                "screenshot": ss,
            })

        # Recheck horizontal overflow and clipped text at a mobile viewport.
        await page.set_viewport_size({"width": 390, "height": 844})
        await page.wait_for_timeout(300)
        mobile_audit = await page.evaluate(_PAGE_AUDIT_JS)
        mobile_issues = [
            item for item in mobile_audit["issues"]
            if item["type"] in ("responsive-horizontal-overflow", "responsive-clipped-content")
        ]
        for i, audit_issue in enumerate(mobile_issues, start=1):
            ss = ""
            if issue_dir is not None and row is not None:
                ss = await _issue_screenshot_at(
                    page, audit_issue["scrollY"], row, url, issue_dir,
                    "mobile-" + audit_issue["type"], i, audit_issue["src"],
                )
            else:
                ss = await _screenshot_at(
                    page, audit_issue["scrollY"], url, screenshots_dir,
                    f"mobile{i}",
                )
            issues.append({
                "type": "mobile-" + audit_issue["type"],
                "src": audit_issue["src"],
                "alt": "", "id": audit_issue["id"],
                "className": audit_issue["className"],
                "reason": audit_issue["reason"],
                "scrollY": audit_issue["scrollY"],
                "visible": audit_issue["visible"],
                "screenshot": ss,
            })
        await page.set_viewport_size({"width": DESKTOP_VIEWPORT_WIDTH,
                                      "height": DESKTOP_VIEWPORT_HEIGHT})
        await page.wait_for_timeout(300)

        # Check a small set of unique page links for HTTP failures and empty targets.
        checked_links: set[str] = set()
        for i, link in enumerate(desktop_audit["links"], start=1):
            target = link["href"].strip()
            if not target or target in checked_links:
                continue
            checked_links.add(target)
            if len(checked_links) > 40:
                break
            try:
                response = await page.context.request.get(
                    target, timeout=timeout_ms,
                )
                status = response.status
                if status >= 400:
                    ss = ""
                    if issue_dir is not None and row is not None:
                        ss = await _issue_screenshot_at(
                            page, link["scrollY"], row, url, issue_dir,
                            "broken-link", i, target,
                        )
                    else:
                        ss = await _screenshot_at(
                            page, link["scrollY"], url, screenshots_dir, f"link{i}",
                        )
                    issues.append({
                        "type": "broken-link",
                        "src": target,
                        "alt": link["text"],
                        "id": "", "className": "",
                        "reason": f"HTTP {status}",
                        "scrollY": link["scrollY"],
                        "visible": link["visible"],
                        "screenshot": ss,
                    })
            except Exception as exc:
                ss = ""
                if issue_dir is not None and row is not None:
                    ss = await _issue_screenshot_at(
                        page, link["scrollY"], row, url, issue_dir,
                        "broken-link", i, target,
                    )
                issues.append({
                    "type": "broken-link",
                    "src": target,
                    "alt": link["text"],
                    "id": "", "className": "",
                    "reason": f"request-failed: {type(exc).__name__}",
                    "scrollY": link["scrollY"],
                    "visible": link["visible"],
                    "screenshot": ss,
                })

        # Sitemap: report a missing sitemap only on the site's root page.
        parsed = urlparse(url)
        if parsed.path in ("", "/"):
            sitemap_url = f"{parsed.scheme}://{parsed.netloc}/sitemap.xml"
            sitemap_issue_reason = ""
            try:
                sitemap_response = await page.context.request.get(
                    sitemap_url, timeout=timeout_ms,
                )
                if sitemap_response.status >= 400:
                    sitemap_issue_reason = f"sitemap-not-found HTTP {sitemap_response.status}"
            except Exception as exc:
                sitemap_issue_reason = (
                    f"sitemap-request-failed: {type(exc).__name__}"
                )
            if sitemap_issue_reason:
                proof = ""
                if issue_dir is not None and row is not None:
                    proof = await _issue_screenshot_at(
                        page, 0, row, url, issue_dir,
                        "seo-missing-sitemap", 1, sitemap_url,
                    )
                issues.append({
                    "type": "seo-missing-sitemap",
                    "src": sitemap_url,
                    "alt": "", "id": "", "className": "",
                    "reason": sitemap_issue_reason,
                    "scrollY": 0, "visible": True, "screenshot": proof,
                })

        # -- broken images -------------------------------------------------------
        broken_imgs = await page.evaluate(_FIND_BROKEN_IMAGES_JS)
        for i, img in enumerate(broken_imgs):
            ss = ""
            if issue_dir is not None and row is not None:
                ss = await _issue_screenshot_at(
                    page, img["scrollY"], row, url, issue_dir, "broken-image", i + 1,
                    img["src"],
                )
            else:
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
            ss = ""
            if issue_dir is not None and row is not None:
                ss = await _issue_screenshot_at(
                    page, vid["scrollY"], row, url, issue_dir, vid["type"], i + 1,
                    vid["src"],
                )
            else:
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

        # -- native video playback probe ----------------------------------------
        video_probe = await page.evaluate(_PROBE_VIDEOS_JS)
        for i, vid in enumerate(video_probe):
            ss = ""
            if issue_dir is not None and row is not None:
                ss = await _issue_screenshot_at(
                    page, vid["scrollY"], row, url, issue_dir, "video-not-playable", i + 1,
                    vid["src"],
                )
            else:
                ss = await _screenshot_at(page, vid["scrollY"], url,
                                          screenshots_dir, f"play{i}")
            issues.append({
                "type": "video-not-playable",
                "src": vid["src"],
                "alt": "", "id": "", "className": "",
                "reason": vid["reason"],
                "scrollY": vid["scrollY"],
                "visible": vid["visible"],
                "screenshot": ss,
            })

        for i, text in enumerate(console_errors[:10], start=1):
            proof = ""
            if issue_dir is not None and row is not None:
                proof = await _issue_screenshot_at(
                    page, 0, row, url, issue_dir, "console-error", i, final_url,
                )
            issues.append({
                "type": "console-error",
                "src": final_url,
                "alt": "", "id": "", "className": "",
                "reason": text,
                "scrollY": 0,
                "visible": True,
                "screenshot": proof,
            })

        for i, (failed_url, reason) in enumerate(request_failures[:20], start=1):
            proof = ""
            if issue_dir is not None and row is not None:
                proof = await _issue_screenshot_at(
                    page, 0, row, url, issue_dir, "request-failed", i, failed_url,
                )
            issues.append({
                "type": "request-failed",
                "src": failed_url,
                "alt": "", "id": "", "className": "",
                "reason": reason,
                "scrollY": 0,
                "visible": True,
                "screenshot": proof,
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
    issue_dir: Path | None = None,
) -> list[dict]:
    url = row["Page URL"]
    netloc = urlparse(url).netloc.lower()

    # Skip external/social URLs entirely — they block bots and are not ours
    if not is_parent_domain(url, parent_domains) or netloc in SOCIAL_HOSTS:
        done_counter[0] += 1
        log.debug("[%d/%d] skip (external)  %s", done_counter[0], total, url)
        return []

    visual_changed, diff_ss = False, ""
    visual_details: list[str] = []
    today_png = ""
    page_error_screenshot = ""
    issues: list[dict] = []
    err = ""

    async with sem:
        page = None
        browser = context.browser
        try:
            if browser is None or not browser.is_connected():
                raise PwError("Chromium browser disconnected before page creation")
            page = await context.new_page()
            issues, err = await check_page(
                page, url, screenshots_dir, timeout_ms, issue_dir, row,
            )
            page_failed = bool(err) or any(
                issue["type"] == "redirect-external" for issue in issues
            )
            if (err and issue_dir is not None and not page.is_closed()
                    and browser.is_connected()):
                try:
                    page_error_screenshot = await _issue_screenshot_at(
                        page, 0, row, url, issue_dir, "page-error", 1, url,
                    )
                except PwError as exc:
                    log.warning(
                        "Could not capture the page-error proof for %s: %s",
                        url, str(exc).splitlines()[0][:200],
                    )
                    if not browser.is_connected():
                        err = "Chromium disconnected while capturing the page-error proof."

            # --- visual diff: baseline this page and compare with the selected baseline ----
            if baseline_today is not None and not page_failed:
                slug = baseline_slug(row, url)
                today_png = str(baseline_today / f"{slug}_full.png")
                ok = await _take_desktop_baseline(
                    page, slug, baseline_today, today_png,
                )
                if ok and baseline_yest is not None and diff_dir is not None:
                    yest_png = str(baseline_yest / f"{slug}_full.png")
                    if Path(yest_png).exists():
                        diff_png = str(diff_dir / f"{slug}_diff.png")
                        visual_changed, diff_ss = _compare_baselines(
                            today_png, yest_png, diff_png)
                        if visual_changed:
                            visual_details = _visual_change_details(today_png, yest_png)
                            if issue_dir is not None:
                                visual_proof = issue_dir / f"{slug}__visual-change_1_proof.png"
                                _annotate_visual_proof(diff_png, visual_proof, url)
                                diff_ss = str(visual_proof)
        except PwError as exc:
            err = f"{type(exc).__name__}: {str(exc).splitlines()[0][:200]}"
        finally:
            if page is not None and not page.is_closed():
                try:
                    await page.close()
                except PwError as exc:
                    if browser is None or not browser.is_connected():
                        log.warning("Chromium disconnected while closing %s: %s",
                                    url, str(exc).splitlines()[0][:200])
                        err = err or "Chromium browser disconnected while checking the page."
                    else:
                        raise

    done_counter[0] += 1
    n = done_counter[0]
    if err:
        log.warning("[%d/%d] ERROR   %s — %s", n, total, url, err)
    elif issues or visual_changed:
        issue_types = {i["type"] for i in issues}
        if visual_changed:
            issue_types.add("visual-change")
        types = ", ".join(sorted(issue_types))
        log.info(
            "[%d/%d] ISSUES (%d: %s)  %s",
            n, total, len(issues) + int(visual_changed), types, url,
        )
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
                "Baseline Screenshot": today_png,
                "Diff Screenshot": diff_ss,
                "Page Error":     "",
                "Visual Change":  vc_val,
                "Viewport":      f"{DESKTOP_VIEWPORT_WIDTH}x{DESKTOP_VIEWPORT_HEIGHT}",
            })
    elif not visual_changed:
        results.append({**base,
            "Issue Type":     "page-error" if err else "ok",
            "Element Src":    "",
            "Alt": "", "ID": "", "Class": "",
            "Reason":         err if err else "",
            "Screenshot":     page_error_screenshot,
            "Baseline Screenshot": today_png,
            "Diff Screenshot": diff_ss,
            "Page Error":     err,
            "Visual Change":  vc_val,
            "Viewport":      f"{DESKTOP_VIEWPORT_WIDTH}x{DESKTOP_VIEWPORT_HEIGHT}",
        })

    if visual_changed:
        results.append({**base,
            "Issue Type":     "visual-change",
            "Element Src":    "",
            "Alt": "", "ID": "", "Class": "",
            "Reason":         "Visual change from the previous successful baseline:\n"
                              + "\n".join(f"- {detail}" for detail in visual_details),
            "Screenshot":     diff_ss,
            "Baseline Screenshot": today_png,
            "Diff Screenshot": diff_ss,
            "Page Error":     "",
            "Visual Change":  "yes",
            "Viewport":      f"{DESKTOP_VIEWPORT_WIDTH}x{DESKTOP_VIEWPORT_HEIGHT}",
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
            args.allow_screenshot_failures,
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
                "Create/edit config.env next to website_checker.py with:\n"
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
                    subject=f"Website Checker — test e-mail {datetime.now():%Y-%m-%d %H:%M}",
                    body="Test e-mail from website_checker.py. If you can read this, credentials are working.",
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
    issues_csv = reports_dir / f"broken_images_issues_{day}.csv"
    issue_dir = screenshots_dir / "issues" / day
    if issue_dir.exists():
        shutil.rmtree(issue_dir)
    issue_dir.mkdir(parents=True, exist_ok=True)

    # Visual-diff baseline folders
    baselines_root   = screenshots_dir / "baselines"
    baseline_today   = baselines_root / day
    baseline_yest    = baselines_root / yesterday
    baseline_latest  = baselines_root / "latest"
    baseline_approved = baselines_root / "approved"
    diff_dir         = reports_dir / "screenshots" / "diffs" / day
    if baseline_today.exists():
        shutil.rmtree(baseline_today)
    baseline_today.mkdir(parents=True, exist_ok=True)
    diff_dir.mkdir(parents=True, exist_ok=True)

    baseline_compare = None
    if args.baseline == "compare":
        if baseline_latest.exists() and any(baseline_latest.iterdir()):
            baseline_compare = baseline_latest
            log.info("Latest previous-run desktop baseline: %s", baseline_latest)
        elif baseline_approved.exists() and any(baseline_approved.iterdir()):
            baseline_compare = baseline_approved
            log.info("Approved desktop baseline: %s", baseline_approved)
        elif baseline_yest.exists() and any(baseline_yest.iterdir()):
            baseline_compare = baseline_yest
            log.info("Fallback desktop baseline: %s", baseline_yest)
        else:
            log.info("No approved or previous desktop baseline found — visual diff will be skipped")
    elif args.baseline == "save":
        log.info("Baseline save mode: desktop screenshots will be saved without comparison")
    elif args.baseline == "approve":
        log.info("Baseline approval mode: desktop screenshots will replace the approved baseline")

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
            viewport={
                "width": DESKTOP_VIEWPORT_WIDTH,
                "height": DESKTOP_VIEWPORT_HEIGHT,
            },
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
                   baseline_yest=baseline_compare,
                   diff_dir=diff_dir,
                   issue_dir=issue_dir)
            for row in rows
        ]
        gathered = await asyncio.gather(*tasks, return_exceptions=True)
        if browser.is_connected():
            try:
                await context.close()
            except PwError as exc:
                if browser.is_connected():
                    raise
                log.warning(
                    "Chromium disconnected while closing the browser context: %s",
                    str(exc).splitlines()[0][:200],
                )
            try:
                await browser.close()
            except PwError as exc:
                if browser.is_connected():
                    raise
                log.warning(
                    "Chromium disconnected while closing the browser: %s",
                    str(exc).splitlines()[0][:200],
                )
        if not browser.is_connected():
            log.error(
                "Chromium disconnected during the run; affected pages are recorded as errors."
            )

    for item in gathered:
        if isinstance(item, Exception):
            log.error("Unhandled worker exception: %s", item)
        else:
            all_results.extend(item)

    merge_baseline_for_rows(
        baseline_today, baseline_latest, rows, preserve_missing=True
    )
    log.info("Latest desktop baseline updated: %s", baseline_latest)

    if args.baseline == "approve":
        merge_baseline_for_rows(baseline_today, baseline_approved, rows)
        log.info("Approved desktop baseline updated: %s", baseline_approved)

    # --- filter / write output ---------------------------------------------------
    if args.only_problems:
        write_rows = [r for r in all_results if r["Issue Type"] not in ("ok", "") or r["Page Error"]]
    else:
        write_rows = all_results

    with open(out_csv, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(write_rows)
    _write_issue_summary_csv(issues_csv, all_results)
    log.info("Issue summary CSV: %s", issues_csv)

    n_pages_broken  = len({r["Page URL"] for r in all_results if r["Issue Type"] not in ("ok", "page-error", "")})
    n_pages_error   = len({r["Page URL"] for r in all_results if r["Page Error"]})
    n_broken_imgs   = sum(1 for r in all_results if r["Issue Type"] == "broken-image")
    n_broken_vids   = sum(1 for r in all_results if r["Issue Type"] in (
        "broken-video", "broken-iframe-video", "video-not-playable",
    ))
    n_unplayable_vids = sum(1 for r in all_results if r["Issue Type"] == "video-not-playable")
    n_redirects     = sum(1 for r in all_results if r["Issue Type"] == "redirect-external")
    n_broken_links  = sum(1 for r in all_results if r["Issue Type"] == "broken-link")
    n_seo_issues    = sum(1 for r in all_results if r["Issue Type"].startswith("seo-"))
    n_responsive_issues = sum(1 for r in all_results if r["Issue Type"].startswith("responsive-") or r["Issue Type"].startswith("mobile-responsive-"))
    n_content_issues = sum(1 for r in all_results if r["Issue Type"].startswith("content-"))
    n_visual_change = len({r["Page URL"] for r in all_results if r.get("Visual Change") == "yes"})

    log.info(
        "DONE | %d pages checked | %d with issues "
        "(%d broken images, %d broken videos, %d broken links, %d SEO, "
        "%d responsive, %d content, %d bad redirects) | "
        "%d visual changes vs baseline | %d page errors | report → %s",
        len(rows) - n_external, n_pages_broken,
        n_broken_imgs, n_broken_vids, n_broken_links, n_seo_issues,
        n_responsive_issues, n_content_issues, n_redirects,
        n_visual_change, n_pages_error, out_csv,
    )

    # --- send e-mail -------------------------------------------------------------
    if args.email:
        status_tag = "PROBLEMS FOUND" if (n_pages_broken or n_pages_error or n_visual_change) else "All OK"
        subject = (
            f"Website Checker — {datetime.now():%Y-%m-%d} | {status_tag} | "
            f"{n_pages_broken} issue page(s), {n_broken_links} broken link(s), "
            f"{n_seo_issues} SEO issue(s), {n_responsive_issues} responsive issue(s), "
            f"{n_visual_change} visual change(s), {n_pages_error} error(s)"
        )
        n_visited = len(rows) - n_external
        plain, html = _build_email_body(
            all_results, n_visited, n_pages_broken,
            n_broken_imgs, n_broken_vids, n_redirects, n_pages_error, n_visual_change, out_csv,
            issue_summary_csv=issues_csv,
        )
        body_paths = _save_email_body(reports_dir, day, plain, html)
        log.info("Saved reusable e-mail body: %s", ", ".join(p.name for p in body_paths))

        issue_images = _issue_image_paths(all_results, ROOT)
        attachments = [out_csv, issues_csv]
        image_zip = reports_dir / f"website_checker_issue_images_{day}.zip"
        try:
            zipped_count, missing_count = _create_issue_images_zip(
                issue_images, image_zip, screenshots_dir,
            )
        except (OSError, ValueError) as exc:
            log.error("Could not create issue image ZIP %s: %s", image_zip, exc)
            return 2
        if missing_count:
            log.warning("Skipped %d missing issue image(s) from the email ZIP", missing_count)
        if zipped_count:
            attachments.append(image_zip)
            log.info("Added %d issue image(s) to %s", zipped_count, image_zip.name)
        else:
            log.info("No issue images were available to add to the email ZIP")
        try:
            note = _send_email(es, subject, plain, attachments, html=html)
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
    allow_screenshot_failures: bool = False,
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
    from issue_screenshot import prepare_screenshot_dir, site_folder_name

    screenshots_dir = (
        ROOT / "reports" / "issue_screenshots"
        / datetime.now().strftime("%Y-%m-%d")
    )
    prepare_screenshot_dir(screenshots_dir)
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
        site_slug = site_folder_name(site_name)
        screenshot_name = f"{site_slug}_issue{counters[counter_key]}.png"
        # For failed external links, capture the page containing the link, not the destination.
        target_url = (row.get("Found On") or "").strip() or issue_url
        jobs.append((target_url, issue_url, site_slug, screenshot_name, site_name))

    if not jobs:
        log.info("No issue URLs found in %s", csv_path)
        return 0

    sem = asyncio.Semaphore(concurrency)
    completed = [0]
    failed = [0]

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=headless,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(
            viewport={
                "width": DESKTOP_VIEWPORT_WIDTH,
                "height": DESKTOP_VIEWPORT_HEIGHT,
            },
            device_scale_factor=1,
            is_mobile=False,
            ignore_https_errors=True,
        )

        async def capture(
            target_url: str,
            issue_url: str,
            site_slug: str,
            screenshot_name: str,
            site_name: str,
        ):
            async with sem:
                page = await context.new_page()
                screenshot_path = screenshots_dir / site_slug / screenshot_name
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
                    screenshot_path.parent.mkdir(parents=True, exist_ok=True)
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
    return _issue_screenshot_exit_code(failed[0], allow_screenshot_failures)


def _issue_screenshot_exit_code(failed: int, allow_failures: bool) -> int:
    return 2 if failed and not allow_failures else 0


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
        "from": os.environ.get("EMAIL_FROM", user or "website-checker@localhost"),
        "to":   [t.strip() for t in re.split(r"[;,]", to_raw) if t.strip()],
        "host": host,
        "custom_host": host != "smtp.gmail.com",
        "port": int(os.environ.get("SMTP_PORT", 587)),
        "debug": bool(getattr(args, "email_debug", False)),
    }


def _send_email(es: dict, subject: str, body: str, attachments: list[Path],
                html: str | None = None) -> str:
    """Send e-mail with CSV and PNG attachments. Returns a note when files were skipped."""
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = es["from"], ", ".join(es["to"]), subject
    note, total, files = "", 0, []
    for p in attachments:
        path = Path(p)
        if not path.is_file():
            continue
        data = path.read_bytes()
        total += len(data)
        if total > 20_000_000:
            note = f"{path.name} was NOT attached (over 20 MB limit)."
            continue
        files.append((path.name, data, path.suffix.lower()))
    msg.set_content(body + (("\n\n" + note) if note else ""))
    if html:
        msg.add_alternative(
            html.replace("</body>", f"<p>{html_lib.escape(note)}</p></body>") if note else html,
            subtype="html",
        )
    for name, data, suffix in files:
        if suffix == ".zip":
            msg.add_attachment(
                data,
                maintype="application",
                subtype="zip",
                filename=name,
            )
        elif suffix == ".png":
            cid = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)
            msg.add_attachment(
                data,
                maintype="image",
                subtype="png",
                filename=name,
                cid=cid,
                disposition="inline",
            )
        else:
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


def _save_email_body(out_dir: Path, day: str, text_body: str, html_body: str) -> tuple[Path, Path, Path, Path]:
    """Save reusable plain-text and HTML email bodies like pages_checker.py."""
    out_dir.mkdir(parents=True, exist_ok=True)
    text_path = out_dir / f"check_email_body_{day}.txt"
    html_path = out_dir / f"check_email_body_{day}.html"
    latest_text = out_dir / "check_email_body_latest.txt"
    latest_html = out_dir / "check_email_body_latest.html"
    text_path.write_text(text_body, encoding="utf-8")
    html_path.write_text(html_body, encoding="utf-8")
    latest_text.write_text(text_body, encoding="utf-8")
    latest_html.write_text(html_body, encoding="utf-8")
    return text_path, html_path, latest_text, latest_html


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
    issue_summary_csv: Path | None = None,
) -> tuple[str, str]:
    """Return a page-by-page plain-text and HTML summary e-mail."""
    day = datetime.now().strftime("%Y-%m-%d")
    def _esc(s): return html_lib.escape(str(s))

    page_rows = _page_issue_rows(all_results)
    n_sites = len({row["Site #"] for row in page_rows})
    n_not_ok = sum(row["Issue"] != "No issues detected" for row in page_rows)
    n_ok = len(page_rows) - n_not_ok
    n_issue_total = sum(
        1 for row in all_results
        if row.get("Issue Type", "") not in ("", "ok") or row.get("Page Error")
    )

    lines = [
        f"Website check finished on {datetime.now():%Y-%m-%d %H:%M}",
        "",
        f"Sites checked: {n_sites} | Pages checked: {len(page_rows)} | OK: {n_ok} | "
        f"Not OK: {n_not_ok} | Issues in total: {n_issue_total}",
        f"Tested: {n_pages} pages; {n_broken_pages} page(s) with issues.",
        "",
        "# | Website Name | Page URL | Test Type | Issue | Snapshot",
    ]
    plain_rows = []
    html_rows: list[str] = []
    th = "padding:6px 10px;background:#1F4E78;color:#ffffff;border:1px solid #999999;text-align:left;font-weight:bold"
    td = "padding:6px 10px;border:1px solid #bbbbbb;vertical-align:top"

    for index, row in enumerate(page_rows, start=1):
        status = "Not OK" if row["Issue"] != "No issues detected" else "OK"
        color = "#FFC7CE" if status == "Not OK" else "#C6EFCE"
        issue_html = html_lib.escape(row["Issue"]).replace("\n", "<br>")
        test_type_html = html_lib.escape(row["Test Type"]).replace("; ", "<br>")
        snapshot_html = html_lib.escape(row["Snapshot"]).replace("\n", "<br>")
        page_url = row["Page URL"]
        lines.append(
            f"{index} | {row['Site Name']} | {page_url} | {row['Test Type']} | "
            f"{row['Issue'].replace(chr(10), ' ')} | {row['Snapshot'].replace(chr(10), ', ')}"
        )
        plain_rows.append(
            f"{index:>3}  {row['Site Name']}  [{status}]\n"
            f"       Page: {page_url}\n"
            f"       Test Type: {row['Test Type']}\n"
            f"       Issue:\n{row['Issue']}\n"
            f"       Snapshot:\n{row['Snapshot'] or '[none]'}"
        )
        html_rows.append(
            f"<tr>"
            f"<td style='{td};text-align:center'>{index}</td>"
            f"<td style='{td}'>{_esc(row['Site Name'])}</td>"
            f"<td style='{td}'><a href='{_esc(page_url)}'>{_esc(page_url)}</a></td>"
            f"<td style='{td};background:{color};font-weight:bold;text-align:center;white-space:nowrap'>{status}</td>"
            f"<td style='{td}'>{test_type_html}</td>"
            f"<td style='{td}'>{issue_html}</td>"
            f"<td style='{td}'>{snapshot_html}</td>"
            f"</tr>"
        )

    issue_csv_name = (issue_summary_csv or out_csv).name
    lines += ["", f"Per-page issues and snapshots: {issue_csv_name}",
              f"Full results: {out_csv.name}", "", *plain_rows,
              "", f"Full report: {out_csv}"]
    plain = "\n".join(lines)
    html = (
        "<html><body style='font-family:Calibri,Arial,sans-serif;font-size:14px'>"
        f"<p style='margin:2px 0'>Website check finished on {html_lib.escape(day)}</p>"
        f"<p style='margin:2px 0'>Sites checked: {n_sites} | Pages checked: {len(page_rows)} | OK: {n_ok} | "
        f"Not OK: {n_not_ok} | Issues in total: {n_issue_total}</p>"
        f"<p style='margin:2px 0'>Tested: {n_pages} pages; {n_broken_pages} page(s) with issues.</p>"
        "<br><table style='border-collapse:collapse;font-size:13px;width:100%'>"
        f"<tr><th style='{th}'>#</th><th style='{th}'>Website Name</th>"
        f"<th style='{th}'>Page URL</th><th style='{th}'>Status</th>"
        f"<th style='{th}'>Test Type</th><th style='{th}'>Issue</th>"
        f"<th style='{th}'>Snapshot</th></tr>"
        + "".join(html_rows)
        + "</table>"
        f"<p>Per-page issues and snapshots: <b>{_esc(issue_csv_name)}</b></p>"
        f"<p>Full results: <b>{_esc(out_csv.name)}</b></p>"
        "</body></html>"
    )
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


async def _take_desktop_baseline(
    page: Page,
    slug: str,
    baseline_dir: Path,
    full_path: str,
) -> bool:
    """Create a stitched full-page baseline and desktop viewport segments."""
    if not _HAS_PIL:
        return await _take_baseline(page, full_path)

    try:
        await page.evaluate("window.scrollTo(0, 0)")
        await page.wait_for_timeout(300)

        # Scroll once to trigger lazy-loaded images, videos, and lists.
        for _ in range(8):
            await page.evaluate(
                "window.scrollBy(0, Math.max(window.innerHeight * 0.8, 600))"
            )
            await page.wait_for_timeout(350)

        page_height = await page.evaluate(
            "document.documentElement.scrollHeight || document.body.scrollHeight"
        )
        viewport = await page.evaluate(
            "() => ({width: window.innerWidth, height: window.innerHeight})"
        )
        width = int(viewport["width"])
        height = int(viewport["height"])
        page_height = max(height, int(page_height or height))

        await page.evaluate("window.scrollTo(0, 0)")
        await page.wait_for_timeout(350)

        segment_dir = baseline_dir / f"{slug}_segments"
        segment_dir.mkdir(parents=True, exist_ok=True)
        segment_paths: list[Path] = []
        positions = list(range(0, page_height, height))

        for index, y in enumerate(positions):
            await page.evaluate(f"window.scrollTo(0, {y})")
            await page.wait_for_timeout(350)
            segment_path = segment_dir / f"segment_{index + 1:04d}.png"
            await page.screenshot(
                path=str(segment_path),
                full_page=False,
                timeout=20000,
            )
            segment_paths.append(segment_path)

        stitched = Image.new("RGB", (width, page_height), (255, 255, 255))
        for index, segment_path in enumerate(segment_paths):
            with Image.open(segment_path).convert("RGB") as segment:
                y = index * height
                remaining = page_height - y
                segment_height = min(segment.height, remaining)
                stitched.paste(segment.crop((0, 0, width, segment_height)), (0, y))

        stitched.save(full_path)
        await page.evaluate("window.scrollTo(0, 0)")
        return True
    except Exception as exc:
        log.debug("Desktop segment baseline failed for %s: %s", slug, exc)
        return await _take_baseline(page, full_path)


def _compare_baselines(today_png: str, yesterday_png: str, diff_png: str) -> tuple[bool, str]:
    """
    Compare today's full-page screenshot against the selected baseline.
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


def _visual_change_details(today_png: str, baseline_png: str) -> list[str]:
    """Summarize changed screenshot dimensions and viewport regions."""
    try:
        current = Image.open(today_png).convert("RGB")
        baseline = Image.open(baseline_png).convert("RGB")

        details: list[str] = []
        if current.size != baseline.size:
            details.append(
                "Screenshot size changed: "
                f"{baseline.width}x{baseline.height}px -> "
                f"{current.width}x{current.height}px."
            )

        width = max(current.width, baseline.width)
        height = max(current.height, baseline.height)
        current_canvas = Image.new("RGB", (width, height), "white")
        baseline_canvas = Image.new("RGB", (width, height), "white")
        current_canvas.paste(current, (0, 0))
        baseline_canvas.paste(baseline, (0, 0))
        changed_mask = ImageChops.difference(current_canvas, baseline_canvas)
        changed_mask = changed_mask.convert("L").point(
            lambda value: 255 if value > 24 else 0
        )
        changed_pixels = changed_mask.histogram()[255]
        if changed_pixels:
            changed_percent = changed_pixels * 100 / (width * height)
            details.append(
                f"Approximately {changed_percent:.2f}% of screenshot pixels changed."
            )

        regions: list[str] = []
        for top in range(0, height, DESKTOP_VIEWPORT_HEIGHT):
            bottom = min(top + DESKTOP_VIEWPORT_HEIGHT, height)
            viewport = changed_mask.crop((0, top, width, bottom))
            bounds = viewport.getbbox()
            if bounds is None or viewport.histogram()[255] < _MIN_DIFF_AREA:
                continue
            left, region_top, right, region_bottom = bounds
            regions.append(
                f"x={left}-{right}px, y={top + region_top}-{top + region_bottom}px"
            )

        if regions:
            shown = regions[:6]
            details.append("Changed visual regions: " + "; ".join(shown) + ".")
            if len(regions) > len(shown):
                details.append(
                    f"{len(regions) - len(shown)} additional viewport region(s) changed."
                )
        elif not changed_pixels:
            details.append(
                "A visual difference was detected; compare the baseline and diff screenshots."
            )
        return details
    except (OSError, ValueError) as exc:
        log.warning("Could not describe visual difference: %s", exc)
        return ["Compare the baseline and diff screenshots for the changed appearance."]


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
    p.add_argument(
        "--allow-screenshot-failures", action="store_true",
        help="Exit successfully if some issue screenshots cannot be captured",
    )
    p.add_argument("--site", nargs="*", help="Only check these site numbers")
    p.add_argument(
        "--concurrency", type=int, default=2,
        help="Number of browser tabs open at once (default: 2)",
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
        "--baseline",
        choices=("compare", "save", "approve"),
        nargs="?",
        const="compare",
        default="compare",
        help="Desktop baseline mode; omit value to compare (default), or choose save/approve",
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
