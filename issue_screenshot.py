#!/usr/bin/env python3
"""Capture desktop screenshots for every issue in a pages-checker CSV."""

import argparse
import asyncio
import csv
import html
from io import BytesIO
import logging
import re
import shutil
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent
SCREENSHOT_WIDTH = 1728
SCREENSHOT_HEIGHT = 900
BROWSER_BAR_HEIGHT = 58
log = logging.getLogger("issue_screenshot")


def _default_report_path() -> Path:
    today = datetime.now().strftime("%Y-%m-%d")
    for path in (
        ROOT / "reports" / f"check_issues_{today}.csv",
        ROOT / f"check_issues_{today}.csv",
    ):
        if path.exists():
            return path

    dated_reports = []
    for priority, folder in enumerate((ROOT / "reports", ROOT)):
        for path in folder.glob("check_issues_*.csv"):
            match = re.fullmatch(r"check_issues_(\d{4}-\d{2}-\d{2})", path.stem)
            if match:
                dated_reports.append((match.group(1), -priority, path))
    if dated_reports:
        return max(dated_reports)[2]

    return ROOT / "reports" / f"check_issues_{today}.csv"


def _resolve_input(input_path: str | None) -> Path:
    if input_path:
        path = Path(input_path)
        return path if path.is_absolute() else ROOT / path

    return _default_report_path()


def _default_screenshot_dir() -> str:
    return f"reports/issue_screenshots/{datetime.now():%Y-%m-%d}"


def prepare_screenshot_dir(output_dir: Path) -> None:
    if output_dir.exists():
        if not output_dir.is_dir():
            raise NotADirectoryError(f"Screenshot output path is not a directory: {output_dir}")
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)


def site_folder_name(site_name: str) -> str:
    safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", site_name).strip(" .-")
    return safe_name or "site"


def _issue_image_path(output_dir: Path, site_name: str, issue_number: int) -> Path:
    site_dir = site_folder_name(site_name)
    return output_dir / site_dir / f"{site_dir}_issue{issue_number}.png"


def screenshot_number(name: str) -> tuple[int, int] | None:
    match = re.search(r"_issue(\d+)(?:_(proof))?\.png$", Path(name).name, re.IGNORECASE)
    if not match:
        return None
    return int(match.group(1)), 2 if match.group(2) else 1


def number_screenshot_names(
    _site_id: str, names: list[str | dict], start: int = 1,
) -> list[str]:
    numbered = []
    fallback_issue = start
    for item in names:
        if isinstance(item, dict):
            name = str(item.get("name") or "")
            value = str(item.get("value") or name)
        else:
            name = value = str(item)
        number = screenshot_number(name)
        if number is None:
            number = (fallback_issue, 1)
            fallback_issue += 1
        numbered.append(f"{number[0]}.{number[1]} {value}")
    return numbered


def _http_url(value: str) -> bool:
    return urlparse(value).scheme.lower() in ("http", "https")


def _parse_row_range(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d+)-(\d+)", value.strip())
    if not match:
        raise argparse.ArgumentTypeError("use an inclusive range such as 5-10")
    start, end = (int(part) for part in match.groups())
    if start < 1 or end < start:
        raise argparse.ArgumentTypeError("range must start at 1 or higher and end after start")
    return start, end


def _display_url(browser_url: str) -> str:
    parsed_url = urlparse(browser_url)
    return (
        f"{parsed_url.netloc}{parsed_url.path}"
        f"{'?' + parsed_url.query if parsed_url.query else ''}"
        f"{'#' + parsed_url.fragment if parsed_url.fragment else ''}"
    ) or browser_url


def _proof_image_path(image_path: Path) -> Path:
    return image_path.with_name(f"{image_path.stem}_proof{image_path.suffix}")


def _unavailable_page_html(browser_url: str, reason: str) -> str:
    return f"""<!doctype html><html><head><meta charset="utf-8"><style>
body {{ margin: 0; padding: 110px 16%; color: #333; font: 16px Arial, sans-serif; }}
h1 {{ font-size: 24px; font-weight: 500; }}
.url {{ color: #1a73e8; overflow-wrap: anywhere; }}
.reason {{ color: #666; font-size: 13px; }}
</style></head><body>
<h1>This site can't be reached</h1>
<p>The webpage at <span class="url">{html.escape(browser_url)}</span> could not be loaded.</p>
<p class="reason">{html.escape(reason)}</p>
</body></html>"""


async def save_image_with_url(browser_url: str, image_bytes: bytes, image_path: Path):
    with Image.open(BytesIO(image_bytes)) as source:
        page_image = source.convert("RGB").resize(
            (SCREENSHOT_WIDTH, SCREENSHOT_HEIGHT), Image.Resampling.LANCZOS,
        )

    framed_image = Image.new(
        "RGB", (SCREENSHOT_WIDTH, SCREENSHOT_HEIGHT + BROWSER_BAR_HEIGHT), "#ffffff",
    )
    draw = ImageDraw.Draw(framed_image)
    draw.rectangle((0, 0, SCREENSHOT_WIDTH, BROWSER_BAR_HEIGHT), fill="#f5eaf2")

    # Draw browser controls without creating a second page in Chromium.
    draw.line(((29, 29), (17, 29), (24, 22)), fill="#554c54", width=2)
    draw.line(((17, 29), (24, 36)), fill="#554c54", width=2)
    draw.line(((53, 22), (61, 29), (53, 36)), fill="#554c54", width=2)
    draw.arc((75, 20, 96, 39), start=35, end=315, fill="#554c54", width=2)
    draw.polygon(((94, 19), (100, 22), (94, 25)), fill="#554c54")

    address_box = (116, 10, SCREENSHOT_WIDTH - 16, 48)
    draw.rounded_rectangle(address_box, radius=19, fill="#ffffff")
    try:
        font = ImageFont.truetype("arial.ttf", 17)
    except OSError:
        font = ImageFont.load_default(size=17)
    display_url = _display_url(browser_url)
    max_text_width = address_box[2] - address_box[0] - 32
    while display_url and draw.textbbox((0, 0), display_url, font=font)[2] > max_text_width:
        display_url = display_url[:-1]
    if display_url != _display_url(browser_url):
        display_url = display_url.rstrip() + "..."
    draw.text((address_box[0] + 16, 19), display_url, fill="#554c54", font=font)

    framed_image.paste(page_image, (0, BROWSER_BAR_HEIGHT))
    framed_image.save(image_path, format="PNG")


async def dismiss_unrelated_popups(
    page, issue_url: str = "", issue_type: str = "", issue_text: str = "",
) -> None:
    dismissed = await page.evaluate(
        """
        ({issueUrl, issueType, issueText}) => {
            const visible = element => {
                const rect = element.getBoundingClientRect();
                const style = getComputedStyle(element);
                return rect.width > 0 && rect.height > 0 &&
                    style.display !== 'none' && style.visibility !== 'hidden' &&
                    Number(style.opacity || 1) > 0.05;
            };
            const selector =
                '[role="dialog"],[aria-modal="true"],[class*="modal"],[id*="modal"],' +
                '[class*="popup"],[id*="popup"],[class*="lightbox"],[id*="lightbox"],' +
                '[class*="fancybox"],[class*="mfp"]';
            const closeSelector =
                'button,[role="button"],a,[aria-label],[title],[class*="close"],[id*="close"]';
            const isCloseButton = element => {
                const label = [
                    element.getAttribute('aria-label'), element.getAttribute('title'),
                    element.className, element.id, element.textContent,
                ].join(' ').trim();
                return /close|dismiss|(?:^|\\s)[x×✕✖](?:\\s|$)/i.test(label);
            };
            const popups = new Set(
                Array.from(document.querySelectorAll(selector)).filter(visible)
            );
            for (const control of document.querySelectorAll('button,[role="button"]')) {
                if (!visible(control)) continue;
                let ancestor = control.parentElement;
                for (let depth = 0; ancestor && ancestor !== document.body && depth < 8;
                     depth++, ancestor = ancestor.parentElement) {
                    const rect = ancestor.getBoundingClientRect();
                    const style = getComputedStyle(ancestor);
                    const floating = ['fixed', 'sticky'].includes(style.position) &&
                        rect.width >= 90 && rect.height >= 50 &&
                        rect.width < innerWidth * 0.85 &&
                        rect.height < innerHeight * 0.95 &&
                        (rect.right >= innerWidth * 0.65 || rect.left <= innerWidth * 0.35) &&
                        (rect.bottom >= innerHeight * 0.65 || rect.top <= innerHeight * 0.35);
                    const controlRect = control.getBoundingClientRect();
                    const upperRightControl = controlRect.width <= 64 &&
                        controlRect.height <= 64 &&
                        controlRect.top <= rect.top + Math.min(100, rect.height * 0.25) &&
                        controlRect.right >= rect.right - 80;
                    if (floating && (isCloseButton(control) || upperRightControl)) {
                        popups.add(ancestor);
                        break;
                    }
                }
            }
            const popupList = Array.from(popups).filter(visible);

            if (issueUrl && /link|image|video|iframe/i.test(issueType)) {
                const targetSelector = issueType.includes('link')
                    ? 'a[href]'
                    : 'img[src],img[srcset],video[src],iframe[src]';
                const normalize = value => {
                    try {
                        const url = new URL(value, location.href);
                        const path = url.pathname.split('/').filter(Boolean).join('/');
                        return url.origin + (path ? '/' + path : '');
                    } catch (_) {
                        return value;
                    }
                };
                const target = normalize(issueUrl);
                const issueElements = Array.from(
                    document.querySelectorAll(targetSelector)
                ).filter(element => {
                    const value = element.href || element.currentSrc || element.src ||
                        element.getAttribute('src') || '';
                    const candidate = normalize(value);
                    return candidate && candidate === target;
                });
                const issueIsInPopup = popupList.some(popup => {
                    const rect = popup.getBoundingClientRect();
                    return (
                        popup.matches('[role="dialog"],[aria-modal="true"]') ||
                        rect.width * rect.height < innerWidth * innerHeight * 0.95
                    ) && issueElements.some(element => popup.contains(element));
                });
                if (issueIsInPopup) return false;
            }
            if (issueText) {
                const normalizedText = issueText.replace(/\\s+/g, ' ').trim().toLowerCase();
                const issueIsInPopup = popupList.some(popup =>
                    (popup.innerText || '').replace(/\\s+/g, ' ').toLowerCase()
                        .includes(normalizedText)
                );
                if (issueIsInPopup) return false;
            }

            let count = 0;
            for (const popup of popupList) {
                if (!visible(popup)) continue;
                const controls = Array.from(popup.querySelectorAll(
                    'button,[role="button"]'
                )).filter(visible);
                const popupRect = popup.getBoundingClientRect();
                const closeButton = controls.find(isCloseButton) ||
                    controls.filter(element => {
                        const rect = element.getBoundingClientRect();
                        return rect.width <= 64 && rect.height <= 64 &&
                            rect.top <= popupRect.top + Math.min(100, popupRect.height * 0.25) &&
                            rect.right >= popupRect.right - 80;
                    }).sort((left, right) =>
                        right.getBoundingClientRect().right -
                        left.getBoundingClientRect().right
                    )[0];
                if (closeButton) {
                    closeButton.click();
                } else {
                    popup.style.setProperty('display', 'none', 'important');
                }
                count++;
            }
            const backdrops = Array.from(document.querySelectorAll(
                '[class*="backdrop"],[id*="backdrop"],[class*="overlay"],[id*="overlay"]'
            )).filter(visible);
            for (const backdrop of backdrops) {
                const rect = backdrop.getBoundingClientRect();
                const style = getComputedStyle(backdrop);
                if (style.position === 'fixed' &&
                    rect.width >= innerWidth * 0.75 &&
                    rect.height >= innerHeight * 0.6) {
                    backdrop.style.setProperty('display', 'none', 'important');
                    count++;
                }
            }
            return count > 0;
        }
        """,
        {"issueUrl": issue_url, "issueType": issue_type, "issueText": issue_text},
    )
    if dismissed:
        await page.wait_for_timeout(400)


def _create_zip(image_paths: list[Path], zip_path: Path, base_dir: Path) -> None:
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for image_path in image_paths:
            archive.write(image_path, arcname=image_path.relative_to(base_dir).as_posix())


def _merge_saved_email_body(
    text_body: str, html_body: str, rows: list[dict],
) -> tuple[str, str] | None:
    screenshots_by_site: dict[str, dict] = {}
    for row in rows:
        site_id = str(row.get("Site #") or row.get("#") or "").strip()
        if not site_id:
            return None
        site = screenshots_by_site.setdefault(
            site_id, {"name": str(row.get("Website Name") or ""), "screenshots": []},
        )
        names = row.get("_screenshot_names")
        if names is None:
            names = [
                name.strip()
                for name in str(row.get("Screenshot") or "").split(",")
                if name.strip()
            ]
        site["screenshots"].extend(names)

    matched_sites = set()

    def replace_screenshot_cell(match: re.Match) -> str:
        site_id = html.unescape(match.group(1))
        site = screenshots_by_site.get(site_id)
        if site is None:
            return match.group(0)
        matched_sites.add(site_id)
        numbered_names = number_screenshot_names(site_id, site["screenshots"])
        items = "".join(
            f"<li>{html.escape(name)}</li>" for name in numbered_names
        )
        return (
            f"<td{match.group(2)}>"
            f"<ul style='margin:0;padding-left:18px;list-style:none'>{items}</ul>"
            "</td>"
        )

    html_body, _ = re.subn(
        r"<td data-screenshot-site='([^']*)'([^>]*)>.*?</td>",
        replace_screenshot_cell,
        html_body,
        flags=re.DOTALL,
    )
    if matched_sites != set(screenshots_by_site):
        return None

    lines = text_body.splitlines()
    for site_id, site in screenshots_by_site.items():
        heading = f"{site_id:>3}  {site['name']}  ["
        site_start = next(
            (index for index, line in enumerate(lines) if line.startswith(heading)),
            None,
        )
        if site_start is None:
            return None
        site_end = next(
            (
                index for index in range(site_start + 1, len(lines))
                if re.match(r"^\s*\S+\s{2}.*\s\[(?:OK|Not OK)\]\s", lines[index])
            ),
            len(lines),
        )
        screenshot_line = next(
            (
                index for index in range(site_start + 1, site_end)
                if lines[index].startswith("       Screenshot: ")
            ),
            None,
        )
        if screenshot_line is None:
            return None
        numbered_names = number_screenshot_names(site_id, site["screenshots"])
        lines[screenshot_line] = "       Screenshot:"
        lines[screenshot_line + 1:screenshot_line + 1] = [
            f"         {name}" for name in numbered_names
        ]

    return "\n".join(lines), html_body


def _saved_email_body_paths(report_path: Path) -> list[tuple[Path, Path]]:
    directories = list(dict.fromkeys((report_path.parent, ROOT / "reports")))
    match = re.fullmatch(r"check_issues_(\d{4}-\d{2}-\d{2}(?:_test)?)", report_path.stem)
    stems = [f"check_email_body_{match.group(1)}"] if match else []
    stems.append("check_email_body_latest")
    return [
        (directory / f"{stem}.txt", directory / f"{stem}.html")
        for stem in stems
        for directory in directories
    ]


def _load_saved_email_body(
    report_path: Path, rows: list[dict],
) -> tuple[str, str] | None:
    for text_path, html_path in _saved_email_body_paths(report_path):
        if not text_path.is_file() or not html_path.is_file():
            continue
        try:
            text_body = text_path.read_text(encoding="utf-8")
            html_body = html_path.read_text(encoding="utf-8")
        except OSError as exc:
            log.warning("Could not read saved pages-checker email body %s: %s", html_path, exc)
            continue
        merged = _merge_saved_email_body(text_body, html_body, rows)
        if merged is not None:
            log.info("Using saved pages-checker email body: %s", html_path)
            return merged
        log.warning(
            "Saved pages-checker email body does not match the issue rows: %s",
            html_path,
        )
    return None


async def _capture_all(
    jobs: list[tuple[str, str, Path, Path | None, str]],
    timeout_seconds: int,
    concurrency: int,
    output_dir: Path,
) -> tuple[int, list[Path]]:
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import async_playwright

    output_dir.mkdir(parents=True, exist_ok=True)
    semaphore = asyncio.Semaphore(concurrency)
    captured = [0]
    failed = [0]
    captured_paths = []

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        context = await browser.new_context(
            viewport={"width": SCREENSHOT_WIDTH, "height": SCREENSHOT_HEIGHT},
            device_scale_factor=1,
            is_mobile=False,
            ignore_https_errors=True,
        )

        async def capture(
            target_url: str, issue_url: str, image_path: Path,
            proof_path: Path | None, site_name: str,
        ):
            async with semaphore:
                page = None
                navigation_error = ""
                try:
                    page = await context.new_page()
                    try:
                        await page.goto(
                            target_url,
                            wait_until="domcontentloaded",
                            timeout=timeout_seconds * 1000,
                        )
                    except PlaywrightError as exc:
                        navigation_error = str(exc).splitlines()[0][:200]

                    if not page.url.startswith(("http://", "https://")):
                        raise PlaywrightError(
                            navigation_error or "Page did not navigate to a web URL"
                        )

                    await dismiss_unrelated_popups(
                        page,
                        issue_url if target_url != issue_url else "",
                        "broken-link" if target_url != issue_url else "",
                    )
                    image_path.parent.mkdir(parents=True, exist_ok=True)
                    if target_url != issue_url:
                        await page.evaluate(
                            "document.documentElement.style.scrollBehavior = 'auto';"
                            "document.body.style.scrollBehavior = 'auto';"
                            "window.scrollTo(0, 0);"
                        )
                        try:
                            await page.wait_for_function(
                                """target => {
                                    const broken = new URL(target);
                                    return Array.from(document.querySelectorAll('a[href]')).some(a => {
                                        try {
                                            const href = new URL(a.href);
                                            return href.hostname === broken.hostname &&
                                                   href.pathname === broken.pathname;
                                        } catch (_) {
                                            return false;
                                        }
                                    });
                                }""",
                                arg=issue_url,
                                timeout=10000,
                            )
                        except PlaywrightError:
                            log.warning("Issue link not found on source page before capture: %s",
                                        issue_url)
                        marker = await page.evaluate(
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
                                if (!link) return false;
                                const before = link.getBoundingClientRect();
                                const top = Math.max(
                                    0,
                                    window.scrollY + before.top -
                                        Math.max(0, (window.innerHeight - before.height) / 2)
                                );
                                window.scrollTo(0, top);
                                const bounds = link.getBoundingClientRect();
                                const isCard = bounds.width > 320 && bounds.height > 180;
                                if (isCard) {
                                    link.style.removeProperty('background-color');
                                    link.style.setProperty('outline', '4px solid #ff2222', 'important');
                                    link.style.setProperty('outline-offset', '0px', 'important');
                                    link.style.setProperty('border-radius', '0px', 'important');
                                } else {
                                    link.style.setProperty('background-color', '#ffff00', 'important');
                                    link.style.setProperty('outline', '3px solid #ff3333', 'important');
                                    link.style.setProperty('outline-offset', '6px', 'important');
                                    link.style.setProperty('border-radius', '8px', 'important');
                                }
                                return true;
                            }""",
                            issue_url,
                        )
                        if not marker:
                            log.warning("Issue link could not be marked on source page: %s", issue_url)
                        else:
                            await page.wait_for_timeout(800)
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
                                    if (!link) return;
                                    const bounds = link.getBoundingClientRect();
                                    const top = Math.max(
                                        0,
                                        window.scrollY + bounds.top -
                                            Math.max(0, (window.innerHeight - bounds.height) / 2)
                                    );
                                    window.scrollTo(0, top);
                                }""",
                                issue_url,
                            )

                    await page.wait_for_timeout(300)
                    page_image = await page.screenshot(full_page=False, timeout=20000)
                    await save_image_with_url(target_url, page_image, image_path)
                    captured[0] += 1
                    captured_paths.append(image_path)
                    log.info("Captured %s | %s", site_name, image_path.name)
                    if navigation_error:
                        log.warning("Page load warning for %s: %s", target_url, navigation_error)

                    if proof_path is not None:
                        proof_page = await context.new_page()
                        try:
                            proof_error = ""
                            response = None
                            try:
                                response = await proof_page.goto(
                                    issue_url,
                                    wait_until="domcontentloaded",
                                    timeout=timeout_seconds * 1000,
                                )
                            except PlaywrightError as exc:
                                proof_error = str(exc).splitlines()[0][:200]

                            if response is not None and response.status >= 400:
                                proof_error = f"HTTP {response.status}"

                            if proof_error:
                                if proof_page.url.startswith(("http://", "https://")):
                                    await dismiss_unrelated_popups(proof_page)
                                try:
                                    page_text = await proof_page.locator("body").inner_text(timeout=1500)
                                except PlaywrightError:
                                    page_text = ""
                                if not page_text.strip():
                                    await proof_page.goto("about:blank")
                                    await proof_page.set_content(
                                        _unavailable_page_html(issue_url, proof_error),
                                        wait_until="load",
                                    )
                                proof_image = await proof_page.screenshot(
                                    full_page=False, timeout=20000,
                                )
                                await save_image_with_url(
                                    issue_url, proof_image, proof_path,
                                )
                                captured[0] += 1
                                captured_paths.append(proof_path)
                                log.info("Captured failure proof | %s", proof_path.name)
                            else:
                                log.info("Issue destination loaded; no failure proof needed | %s",
                                         issue_url)
                        finally:
                            await proof_page.close()
                    return
                except PlaywrightError as exc:
                    failed[0] += 1
                    log.error(
                        "Could not capture %s (%s): %s",
                        target_url, image_path.name, str(exc).splitlines()[0][:200],
                    )
                finally:
                    if page is not None:
                        await page.close()

        try:
            results = await asyncio.gather(
                *(capture(*job) for job in jobs),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, Exception):
                    failed[0] += 1
                    log.error("Unexpected screenshot failure: %s", result)
        finally:
            await context.close()
            await browser.close()

    log.info("Screenshots complete: %d captured, %d failed (%s)",
             captured[0], failed[0], output_dir)
    return (2 if failed[0] else 0), captured_paths


async def capture_issue_rows(
    rows: list[dict],
    output_dir: Path,
    timeout_seconds: int = 45,
    concurrency: int = 4,
    counts: dict[str, int] | None = None,
) -> tuple[int, list[Path]]:
    counts = counts if counts is not None else {}
    jobs = []
    for row in rows:
        issue_url = (row.get("URL") or "").strip()
        if not _http_url(issue_url):
            log.warning("Skipping issue with invalid URL: %s", issue_url)
            continue

        site_name = (row.get("Site Name") or "").strip() or "site"
        site_slug = site_folder_name(site_name)
        counts[site_slug] = counts.get(site_slug, 0) + 1
        image_path = _issue_image_path(output_dir, site_name, counts[site_slug])
        found_on = (row.get("Found On") or "").strip()
        target_url = found_on if _http_url(found_on) else issue_url
        proof_path = _proof_image_path(image_path) if target_url != issue_url else None
        jobs.append((target_url, issue_url, image_path, proof_path, site_name))

    if not jobs:
        return 0, []

    status, captured_paths = await _capture_all(
        jobs, timeout_seconds, concurrency, output_dir,
    )
    captured = set(captured_paths)
    ordered_paths = []
    for _, _, image_path, proof_path, _ in jobs:
        if image_path in captured:
            ordered_paths.append(image_path)
        if proof_path is not None and proof_path in captured:
            ordered_paths.append(proof_path)
    return status, ordered_paths


async def main(args: argparse.Namespace) -> int:
    csv_path = _resolve_input(args.input)
    if not csv_path.exists():
        log.error("Issue report not found: %s", csv_path)
        return 2

    with open(csv_path, newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source)
        columns = set(reader.fieldnames or [])
        rows = list(reader)

    required = {"Site Name", "URL"}
    if not required.issubset(columns):
        log.error("%s must contain columns: Site Name, URL", csv_path)
        return 2

    default_output_dir = ROOT / _default_screenshot_dir()
    if args.output is None:
        output_dir = default_output_dir
    else:
        default_output_dir = ROOT / _default_screenshot_dir()
        output_dir = Path(args.output)
        if not output_dir.is_absolute():
            output_dir = ROOT / output_dir

    if not rows:
        if output_dir == default_output_dir:
            prepare_screenshot_dir(output_dir)
        log.info("No issues found in %s", csv_path)
        return 0

    counts: dict[str, int] = {}
    jobs = []
    report_rows = []
    row_range = args.rows
    for row_number, row in enumerate(rows, start=1):
        selected = row_range is None or row_range[0] <= row_number <= row_range[1]
        issue_url = (row.get("URL") or "").strip()
        if not _http_url(issue_url):
            if selected:
                log.warning("Skipping issue row %d with invalid URL: %s", row_number, issue_url)
            continue

        site_name = (row.get("Site Name") or "").strip() or "site"
        site_slug = site_folder_name(site_name)
        counts[site_slug] = counts.get(site_slug, 0) + 1
        site_issue_number = counts[site_slug]
        if not selected:
            continue
        image_path = _issue_image_path(output_dir, site_name, site_issue_number)

        found_on = (row.get("Found On") or "").strip()
        target_url = found_on if _http_url(found_on) else issue_url
        proof_path = _proof_image_path(image_path) if target_url != issue_url else None
        jobs.append((target_url, issue_url, image_path, proof_path, site_name))
        report_rows.append({
            "#": str(site_issue_number),
            "Site #": (row.get("Site #") or "").strip(),
            "Website Name": site_name,
            "Website URL": (row.get("Website URL") or "").strip(),
            "Status": "Not OK",
            "Issue": f"{(row.get('Type') or 'Issue').strip()}: {issue_url}",
            "Screenshot": image_path.name,
            "_screenshot_names": [image_path.name],
            "_issue_url": issue_url,
        })

    if not jobs:
        if row_range:
            log.info("No valid issues in selected CSV rows %d-%d", *row_range)
        else:
            log.info("No issue rows with valid URLs in %s", csv_path)
        if output_dir == default_output_dir:
            prepare_screenshot_dir(output_dir)
        return 0

    if row_range:
        log.info("Reading CSV issue rows %d-%d (%d issue(s)) from %s",
                 *row_range, len(jobs), csv_path)
    else:
        log.info("Reading %d issue(s) from %s", len(jobs), csv_path)
    email_helpers = None
    email_settings = None
    send_email = args.email or not args.no_email
    if send_email:
        try:
            import page_lister as email_helpers
        except ImportError as exc:
            log.error("Email requires page_lister.py and its dependencies: %s", exc)
            return 2

        email_helpers.load_env_file(ROOT / "config.env")
        config = email_helpers.load_config(ROOT / "config.yaml")
        email_settings = email_helpers.email_settings(
            config,
            SimpleNamespace(email_to=args.email_to, email_debug=args.email_debug),
        )
        if not email_settings["custom_host"] and (
            not email_settings["user"] or not email_settings["pwd"]
        ):
            log.error(
                "Email is enabled but EMAIL_USER or EMAIL_APP_PASSWORD is missing. "
                "Set them in config.env or pass --no-email to skip sending."
            )
            return 2

    if output_dir == default_output_dir:
        prepare_screenshot_dir(output_dir)
    capture_status, captured_paths = await _capture_all(
        jobs, args.timeout, args.concurrency, output_dir,
    )
    if capture_status:
        return capture_status

    image_paths = []
    captured_path_set = set(captured_paths)
    for job, report_row in zip(jobs, report_rows):
        image_path, proof_path = job[2], job[3]
        if image_path in captured_path_set:
            image_paths.append(image_path)
        screenshot_names = [image_path.name]
        if proof_path is not None and proof_path in captured_path_set:
            image_paths.append(proof_path)
            screenshot_names.append(proof_path.name)
        report_row["Screenshot"] = ", ".join(screenshot_names)
        report_row["_screenshot_names"] = screenshot_names

    zip_dir = ROOT / "reports" if args.output is None else output_dir.parent
    zip_path = zip_dir / f"issue_screenshots_{datetime.now():%Y-%m-%d}.zip"
    try:
        _create_zip(image_paths, zip_path, output_dir)
    except OSError as exc:
        log.error("Could not create screenshot ZIP %s: %s", zip_path, exc)
        return 2
    log.info("Screenshot ZIP created: %s", zip_path)

    if send_email and email_helpers is not None and email_settings is not None:
        if zip_path.stat().st_size > 20_000_000:
            log.error(
                "Screenshot ZIP is larger than the 20 MB e-mail attachment limit: %s",
                zip_path,
            )
            return 2
        saved_body = _load_saved_email_body(csv_path, report_rows)
        if saved_body is None:
            log.warning(
                "No matching saved pages-checker email body found; "
                "using the standalone issue email format."
            )
            plain, html_body = _render_email(report_rows, csv_path, zip_path)
        else:
            plain, html_body = saved_body
        subject = f"Website issue screenshots — {datetime.now():%Y-%m-%d} ({len(report_rows)} issues)"
        try:
            note = email_helpers.send_email(
                email_settings, subject, plain, [zip_path], html=html_body
            )
            log.info(
                "Email sent to %s%s",
                ", ".join(email_settings["to"]),
                f" (note: {note})" if note else "",
            )
        except Exception as exc:
            log.error("Email failed: %s\n%s", exc, email_helpers.email_error_hint(exc))
            return 2
    return 0


def _render_email(
    rows: list[dict], report_path: Path, zip_path: Path,
) -> tuple[str, str]:
    columns = [
        "#", "Website Name", "Website URL", "Status", "Issue", "Screenshot",
    ]
    plain_lines = [
        f"Website issue screenshots — {datetime.now():%Y-%m-%d}",
        f"Issue report: {report_path}",
        f"Screenshot archive attached: {zip_path.name}",
        "",
        "\t".join(columns),
    ]
    html_rows = []
    screenshot_counts: dict[str, int] = {}
    for row in rows:
        values = [str(row.get(column, "")) for column in columns]
        site_id = str(row.get("Site #") or row.get("#") or "").strip()
        names = row.get("_screenshot_names")
        if names is None:
            names = [name.strip() for name in values[5].split(",") if name.strip()]
        start = screenshot_counts.get(site_id, 0) + 1
        numbered_names = number_screenshot_names(site_id, names, start)
        screenshot_counts[site_id] = start + len(names) - 1
        values[5] = "\n".join(numbered_names)
        plain_lines.append("\t".join(values))
        escaped = [html.escape(value, quote=True) for value in values]
        issue_url = str(row.get("_issue_url", ""))
        issue_link = f"<a href=\"{html.escape(issue_url, quote=True)}\">{escaped[4]}</a>"
        screenshot_html = "<br>".join(html.escape(name) for name in numbered_names)
        html_rows.append(
            "<tr>"
            f"<td>{escaped[0]}</td><td>{escaped[1]}</td>"
            f"<td><a href=\"{escaped[2]}\">{escaped[2]}</a></td>"
            f"<td>{escaped[3]}</td><td>{issue_link}</td>"
            f"<td>{screenshot_html}</td>"
            "</tr>"
        )

    headers = "".join(f"<th>{html.escape(column)}</th>" for column in columns)
    table = (
        "<table style=\"border-collapse:collapse;font:13px Arial,sans-serif;width:100%\">"
        f"<thead><tr>{headers}</tr></thead>"
        f"<tbody>{''.join(html_rows)}</tbody></table>"
    )
    html_body = (
        "<html><body style=\"font:14px Arial,sans-serif\">"
        f"<h3>Website issue screenshots — {datetime.now():%Y-%m-%d}</h3>"
        f"<p>Issue report: {html.escape(str(report_path))}</p>"
        f"<p>All screenshots are attached in <b>{html.escape(zip_path.name)}</b>.</p>"
        f"{table}</body></html>"
    )
    return "\n".join(plain_lines), html_body


def main_cli() -> int:
    parser = argparse.ArgumentParser(
        description="Capture one desktop screenshot for every issue in a pages-checker CSV."
    )
    parser.add_argument(
        "--input",
        help="Issue CSV (default: today's report, falling back to the newest dated report)",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Screenshot output folder (default: reports/issue_screenshots/<today>)",
    )
    parser.add_argument(
        "--rows", type=_parse_row_range,
        help="Capture an inclusive range of issue rows, excluding the CSV header (e.g. 5-10)",
    )
    parser.add_argument("--timeout", type=int, default=45, help="Navigation timeout in seconds")
    parser.add_argument("--concurrency", type=int, default=4, help="Browser tabs at once")
    parser.add_argument(
        "--email-to",
        default="",
        help="Recipient address(es), separated by commas (default: config.env or page_lister settings)",
    )
    email_group = parser.add_mutually_exclusive_group()
    email_group.add_argument(
        "--email", action="store_true",
        help="Send the email report (email is sent by default)",
    )
    email_group.add_argument(
        "--no-email", action="store_true",
        help="Create screenshots and ZIP without sending email",
    )
    parser.add_argument("--email-debug", action="store_true", help=argparse.SUPPRESS)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    return asyncio.run(main(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main_cli())
