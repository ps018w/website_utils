import asyncio
import csv
from datetime import datetime, timedelta
from io import BytesIO
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
from playwright.async_api import async_playwright

from issue_screenshot import (
    BROWSER_BAR_HEIGHT,
    SCREENSHOT_HEIGHT,
    SCREENSHOT_WIDTH,
    _default_screenshot_dir,
    _create_zip,
    _issue_image_path,
    _merge_saved_email_body,
    _proof_image_path,
    _resolve_input,
    prepare_screenshot_dir,
    save_image_with_url,
)
from pages_checker import render_email
from upload_to_google_drive import _sheet_screenshot_cell
from website_checker import (
    _PAGE_AUDIT_JS,
    _annotate_visual_proof,
    _build_email_body,
    _create_issue_images_zip,
    _issue_image_paths,
    _issue_screenshot_at,
    _send_email,
    _visual_change_details,
    merge_baseline_for_rows,
    _write_issue_summary_csv,
    worker,
)


class EmailAttachmentTests(unittest.TestCase):
    def test_google_sheet_screenshot_cell_uses_links_without_drive_chip_limit(self):
        screenshots = [
            {"name": f"site_issue{number}.png", "value": f"https://drive.example/{number}"}
            for number in range(1, 13)
        ]

        cell = _sheet_screenshot_cell({"id": "1", "screenshots": screenshots})

        self.assertNotIn("chipRuns", cell)
        self.assertEqual(len(cell["textFormatRuns"]), 12)
        self.assertTrue(all("endIndex" not in run for run in cell["textFormatRuns"]))
        self.assertIn("https://drive.example/12", cell["userEnteredValue"]["stringValue"])

    def test_issue_summary_csv_includes_pages_with_types_bullets_and_snapshot_names(self):
        rows = [
            {
                "Date": "2026-12-26", "Site #": "1", "Site Name": "Example",
                "Page URL": "https://example.com/projects/",
                "Issue Type": "broken-image", "Element Src": "hero.jpg",
                "Reason": "image-not-loaded", "Screenshot": "proof-image.png",
            },
            {
                "Date": "2026-12-26", "Site #": "1", "Site Name": "Example",
                "Page URL": "https://example.com/projects/",
                "Issue Type": "broken-link", "Element Src": "https://bad.example",
                "Reason": "HTTP 404", "Screenshot": "proof-link.png",
            },
            {
                "Date": "2026-12-26", "Site #": "1", "Site Name": "Example",
                "Page URL": "https://example.com/",
                "Issue Type": "ok", "Page Error": "",
            },
            {
                "Date": "2026-12-26", "Site #": "2", "Site Name": "Other",
                "Page URL": "https://other.example/",
                "Issue Type": "page-error", "Page Error": "navigation failed",
                "Reason": "navigation failed", "Screenshot": "page-error.png",
            },
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            path = _write_issue_summary_csv(Path(temp_dir) / "issues.csv", rows)
            with path.open(encoding="utf-8-sig", newline="") as f:
                written_rows = list(csv.DictReader(f))

        self.assertEqual(len(written_rows), 3)
        project_row = written_rows[0]
        self.assertEqual(
            project_row["Test Type"], "Broken image; Broken link",
        )
        self.assertIn("- Broken image: hero.jpg - image-not-loaded", project_row["Issue"])
        self.assertIn("- Broken link: https://bad.example - HTTP 404", project_row["Issue"])
        self.assertEqual(
            project_row["Snapshot"],
            "- proof-image.png (Broken image)\n- proof-link.png (Broken link)",
        )
        self.assertEqual(written_rows[1]["Test Type"], "All checks")
        self.assertEqual(written_rows[1]["Issue"], "No issues detected")
        self.assertIn("Page error: navigation failed", written_rows[2]["Issue"])

    def test_email_lists_each_page_with_test_types_issue_bullets_and_snapshots(self):
        plain, html = _build_email_body(
            [
                {
                    "Site #": "1", "Site Name": "Example",
                    "Page URL": "https://example.com/projects/",
                    "Issue Type": "broken-image", "Element Src": "hero.jpg",
                    "Reason": "image-not-loaded", "Screenshot": "proof-image.png",
                },
                {
                    "Site #": "1", "Site Name": "Example",
                    "Page URL": "https://example.com/projects/",
                    "Issue Type": "responsive-horizontal-overflow",
                    "Reason": "content exceeds viewport",
                    "Screenshot": "proof-responsive.png",
                },
                {
                    "Site #": "1", "Site Name": "Example",
                    "Page URL": "https://example.com/",
                    "Issue Type": "ok",
                },
            ],
            n_pages=2,
            n_broken_pages=1,
            n_broken_imgs=1,
            n_broken_vids=0,
            n_redirects=0,
            n_error_pages=0,
            n_visual_changes=0,
            out_csv=Path("report.csv"),
            issue_summary_csv=Path("issues.csv"),
        )

        self.assertIn("https://example.com/projects/", plain)
        self.assertIn("Test Type: Broken image; Responsiveness", plain)
        self.assertIn("- Broken image: hero.jpg - image-not-loaded", plain)
        self.assertIn("- proof-image.png (Broken image)", plain)
        self.assertIn("https://example.com/", plain)
        self.assertIn("All checks", html)
        self.assertIn("proof-responsive.png (Responsiveness)", html)
        self.assertIn("issues.csv", plain)
        self.assertIn("report.csv", html)

    def test_issue_images_zip_contains_unique_proofs_and_diffs_only(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            screenshots = root / "reports" / "screenshots"
            issue_image = screenshots / "issues" / "2026-12-26" / "issue.png"
            diff_image = screenshots / "diffs" / "2026-12-26" / "diff.png"
            baseline_image = screenshots / "baselines" / "baseline.png"
            for image in (issue_image, diff_image, baseline_image):
                image.parent.mkdir(parents=True, exist_ok=True)
                image.write_bytes(b"png")
            missing_image = screenshots / "issues" / "missing.png"

            selected = _issue_image_paths([{
                "Screenshot": str(issue_image),
                "Diff Screenshot": str(diff_image),
                "Baseline Screenshot": str(baseline_image),
            }, {
                "Screenshot": str(issue_image),
            }], root)
            zip_path = root / "reports" / "website_checker_issue_images_2026-12-26.zip"
            count, missing_count = _create_issue_images_zip(
                [*selected, missing_image], zip_path, screenshots,
            )

            with zipfile.ZipFile(zip_path) as archive:
                names = set(archive.namelist())

        self.assertEqual(count, 2)
        self.assertEqual(missing_count, 1)
        self.assertEqual(names, {
            "issues/2026-12-26/issue.png",
            "diffs/2026-12-26/diff.png",
        })

    def test_email_attaches_zip_with_application_zip_mime_type(self):
        sent_messages = []

        class FakeSMTP:
            def __init__(self, host, port, timeout):
                self.esmtp_features = {}

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def ehlo(self):
                return None

            def has_extn(self, extension):
                return False

            def send_message(self, message):
                sent_messages.append(message)

        with tempfile.TemporaryDirectory() as temp_dir:
            csv_path = Path(temp_dir) / "run.csv"
            zip_path = Path(temp_dir) / "issue_images.zip"
            csv_path.write_text("Issue Type\nbroken-image\n", encoding="utf-8")
            zip_path.write_bytes(b"zip data")

            with patch("website_checker.smtplib.SMTP", FakeSMTP):
                _send_email(
                    {
                        "from": "sender@example.com",
                        "to": ["recipient@example.com"],
                        "user": "",
                        "pwd": "",
                        "host": "smtp.example.com",
                        "port": 25,
                        "custom_host": True,
                        "debug": False,
                    },
                    "subject",
                    "body",
                    [csv_path, zip_path],
                )

        attachments = list(sent_messages[0].iter_attachments())
        self.assertEqual(
            [(part.get_filename(), part.get_content_type()) for part in attachments],
            [("run.csv", "text/csv"), ("issue_images.zip", "application/zip")],
        )


class VisualBaselineTests(unittest.TestCase):
    def test_visual_proof_uses_browser_url_bar_and_retains_issue_border(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "diff.png"
            destination = Path(temp_dir) / "proof.png"
            Image.new("RGB", (400, 80), "white").save(source)

            _annotate_visual_proof(
                str(source), destination, "https://example.com/changed",
            )

            with Image.open(destination) as proof:
                self.assertEqual(proof.size, (400, 138))
                self.assertEqual(proof.getpixel((0, 0)), (245, 234, 242))
                self.assertEqual(proof.getpixel((6, 64)), (255, 26, 26))

    def test_visual_details_report_changed_page_region(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            baseline_path = Path(temp_dir) / "baseline.png"
            current_path = Path(temp_dir) / "current.png"
            Image.new("RGB", (100, 100), "white").save(baseline_path)
            current = Image.new("RGB", (100, 100), "white")
            ImageDraw.Draw(current).rectangle((10, 10, 50, 50), fill="black")
            current.save(current_path)

            details = _visual_change_details(str(current_path), str(baseline_path))

        self.assertTrue(any("Changed visual regions:" in detail for detail in details))

    def test_visual_details_report_changed_screenshot_dimensions(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            baseline_path = Path(temp_dir) / "baseline.png"
            current_path = Path(temp_dir) / "current.png"
            Image.new("RGB", (100, 100), "white").save(baseline_path)
            Image.new("RGB", (120, 100), "white").save(current_path)

            details = _visual_change_details(str(current_path), str(baseline_path))

        self.assertTrue(any("Screenshot size changed:" in detail for detail in details))

    def test_merging_successful_pages_preserves_baseline_for_unloaded_pages(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "today"
            destination = root / "latest"
            source.mkdir()
            destination.mkdir()
            failed_page = destination / "S1_Example__failed_page_full.png"
            successful_page = source / "S1_Example__successful_page_full.png"
            failed_page.write_bytes(b"previous successful screenshot")
            successful_page.write_bytes(b"current screenshot")

            merge_baseline_for_rows(
                source,
                destination,
                [{"Site #": "1", "Site Name": "Example"}],
                preserve_missing=True,
            )

            self.assertTrue(failed_page.exists())
            self.assertEqual(
                (destination / successful_page.name).read_bytes(),
                b"current screenshot",
            )

    def test_visual_issue_bullets_are_included_in_email(self):
        reason = (
            "Visual change from the previous successful baseline:\n"
            "- Changed visual regions: x=10-50px, y=10-50px."
        )
        plain, html = _build_email_body(
            [{
                "Site Name": "Example",
                "Page URL": "https://example.com/",
                "Issue Type": "visual-change",
                "Reason": reason,
                "Visual Change": "yes",
            }],
            n_pages=1,
            n_broken_pages=1,
            n_broken_imgs=0,
            n_broken_vids=0,
            n_redirects=0,
            n_error_pages=0,
            n_visual_changes=1,
            out_csv=Path("report.csv"),
        )

        self.assertIn("- Changed visual regions:", plain)
        self.assertIn("<br>- Changed visual regions:", html)


class DuplicateWordProofTests(unittest.TestCase):
    def test_duplicate_word_is_explained_and_marked_without_navigation_false_positive(self):
        async def verify_in_browser():
            async with async_playwright() as playwright:
                if not Path(playwright.chromium.executable_path).exists():
                    self.skipTest("Chromium is not installed")
                browser = await playwright.chromium.launch(headless=True)
                context = await browser.new_context(
                    viewport={"width": 1728, "height": 900},
                )
                page = await context.new_page()
                await page.set_content(
                    """<style>
                    body { font: 20px Arial; }
                    .chat { position: fixed; right: 20px; bottom: 20px;
                            width: 340px; height: 300px; background: white; }
                    </style>
                    <header><nav><a>projects</a></nav></header>
                    <h1>Projects</h1>
                    <div style="margin-top:200px">
                      <p>Very <strong>very</strong> important content.</p>
                    </div>
                    <div class="chat">
                      <button style="width:36px;height:36px;float:right"
                        onclick="this.parentElement.remove()">
                        <svg width="14" height="14"><path d="M0 0L14 14"/></svg>
                      </button>
                    </div>"""
                )
                audit = await page.evaluate(_PAGE_AUDIT_JS)
                duplicate_issues = [
                    issue for issue in audit["issues"]
                    if issue["type"] == "content-duplicate-word"
                ]
                self.assertEqual(len(duplicate_issues), 1)
                issue = duplicate_issues[0]
                self.assertEqual(issue["highlightText"].lower(), "very very")
                self.assertIn("Repeated word", issue["reason"])

                await page.set_content(
                    "<header><nav><a>projects</a></nav></header><h1>Projects</h1>"
                )
                audit = await page.evaluate(_PAGE_AUDIT_JS)
                self.assertFalse(any(
                    issue["type"] == "content-duplicate-word"
                    for issue in audit["issues"]
                ))

                await page.set_content(
                    """<style>
                    body { font: 20px Arial; }
                    .chat { position: fixed; right: 20px; bottom: 20px;
                            width: 340px; height: 300px; background: white; }
                    </style>
                    <div style="margin-top:200px">
                      <p>Very <strong>very</strong> important content.</p>
                    </div>
                    <div class="chat">
                      <button style="width:36px;height:36px;float:right"
                        onclick="this.parentElement.remove()">
                        <svg width="14" height="14"><path d="M0 0L14 14"/></svg>
                      </button>
                    </div>"""
                )
                with tempfile.TemporaryDirectory() as temp_dir:
                    screenshot_path = await _issue_screenshot_at(
                        page, issue["scrollY"], {"Site Name": "Example"},
                        "https://example.test/", Path(temp_dir),
                        issue["type"], 1, issue["src"], issue["highlightText"],
                    )
                    self.assertEqual(await page.locator(".chat").count(), 0)
                    with Image.open(screenshot_path) as screenshot:
                        self.assertEqual(screenshot.size, (1728, 958))
                        image = screenshot.convert("RGB")
                        red_marker_found = any(
                            (pixel := image.getpixel((x, y)))[0] > 180 and
                            pixel[1] < 80 and pixel[2] < 80
                            for y in range(100, 400, 2)
                            for x in range(0, 1728, 2)
                        )
                        self.assertTrue(red_marker_found)
                await browser.close()

        asyncio.run(verify_in_browser())

    def test_worker_reports_browser_disconnect_without_cascading_playwright_errors(self):
        async def verify_in_browser():
            async with async_playwright() as playwright:
                if not Path(playwright.chromium.executable_path).exists():
                    self.skipTest("Chromium is not installed")
                browser = await playwright.chromium.launch(headless=True)
                context = await browser.new_context()
                await browser.close()

                results = await worker(
                    asyncio.Semaphore(1),
                    context,
                    {"Page URL": "https://example.com/", "Site Name": "Example"},
                    Path("screenshots"),
                    1000,
                    [0],
                    1,
                    {"example.com"},
                )

                self.assertEqual(len(results), 1)
                self.assertEqual(results[0]["Issue Type"], "page-error")
                self.assertIn("disconnected", results[0]["Page Error"].lower())

        asyncio.run(verify_in_browser())


class IssueReportSelectionTests(unittest.TestCase):
    def test_default_screenshot_output_is_dated(self):
        today = datetime.now().strftime("%Y-%m-%d")
        self.assertEqual(
            _default_screenshot_dir(),
            f"reports/issue_screenshots/{today}",
        )

    def test_resolver_prefers_current_day_report(self):
        today = datetime.now().strftime("%Y-%m-%d")
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            reports = root / "reports"
            reports.mkdir()
            current_report = root / f"check_issues_{today}.csv"
            current_report.touch()
            (reports / f"check_issues_{yesterday}.csv").touch()

            with patch("issue_screenshot.ROOT", root):
                selected = _resolve_input(None)

        self.assertEqual(selected, current_report)

    def test_resolver_falls_back_to_newest_non_test_report(self):
        newest = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        older = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            reports = root / "reports"
            reports.mkdir()
            newest_report = reports / f"check_issues_{newest}.csv"
            newest_report.touch()
            (root / f"check_issues_{older}.csv").touch()
            (reports / f"check_issues_{newest}_test.csv").touch()

            with patch("issue_screenshot.ROOT", root):
                selected = _resolve_input(None)

        self.assertEqual(selected, newest_report)


class ScreenshotEmailTests(unittest.TestCase):
    def test_browser_url_frame_is_composed_without_a_browser_page(self):
        async def verify():
            source = BytesIO()
            Image.new("RGB", (SCREENSHOT_WIDTH, SCREENSHOT_HEIGHT), "#123456").save(
                source, format="PNG",
            )
            with tempfile.TemporaryDirectory() as temp_dir:
                image_path = Path(temp_dir) / "proof.png"
                await save_image_with_url(
                    "https://example.com/projects/", source.getvalue(), image_path,
                )
                with Image.open(image_path) as framed:
                    self.assertEqual(
                        framed.size,
                        (SCREENSHOT_WIDTH, SCREENSHOT_HEIGHT + BROWSER_BAR_HEIGHT),
                    )
                    self.assertEqual(framed.getpixel((0, 0)), (245, 234, 242))
                    self.assertEqual(
                        framed.getpixel((0, BROWSER_BAR_HEIGHT)),
                        (18, 52, 86),
                    )

        asyncio.run(verify())

    def test_preparing_screenshot_directory_cleans_previous_run(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output_dir = Path(temp_dir) / "issue_screenshots" / "2026-12-26"
            output_dir.mkdir(parents=True)
            (output_dir / "old.png").write_bytes(b"old screenshot")

            prepare_screenshot_dir(output_dir)

            self.assertTrue(output_dir.is_dir())
            self.assertEqual(list(output_dir.iterdir()), [])

    def test_issue_screenshot_names_include_site_and_issue_number(self):
        image = _issue_image_path(Path("screenshots"), "Amberstone Group", 1)
        proof = _proof_image_path(image)

        self.assertEqual(image.parent.name, "Amberstone Group")
        self.assertEqual(image.name, "Amberstone Group_issue1.png")
        self.assertEqual(proof.name, "Amberstone Group_issue1_proof.png")

    def test_screenshot_zip_preserves_site_folder(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir) / "2026-12-26"
            image = base_dir / "Amberstone Group" / "Amberstone Group_issue1.png"
            image.parent.mkdir(parents=True)
            image.write_bytes(b"screenshot")
            zip_path = Path(temp_dir) / "screenshots.zip"

            _create_zip([image], zip_path, base_dir)

            with zipfile.ZipFile(zip_path) as archive:
                self.assertEqual(
                    archive.namelist(),
                    ["Amberstone Group/Amberstone Group_issue1.png"],
                )

    def test_saved_pages_checker_body_uses_numbered_screenshot_bullets(self):
        text = (
            "  1  Amberstone Group  [Not OK]  https://example.com\n"
            "       Screenshot: [add link manually]\n"
        )
        html = (
            "<td data-screenshot-site='1' style='padding:6px'>"
            "[add link manually]</td>"
        )
        rows = [{
            "Site #": "1",
            "Website Name": "Amberstone Group",
            "Screenshot": "Amberstone Group_issue1.png, Amberstone Group_issue1_proof.png",
            "_screenshot_names": [
                "Amberstone Group_issue1.png",
                "Amberstone Group_issue1_proof.png",
            ],
        }]

        merged = _merge_saved_email_body(text, html, rows)

        self.assertIsNotNone(merged)
        merged_text, merged_html = merged
        self.assertIn("1.1 Amberstone Group_issue1.png", merged_text)
        self.assertIn("1.2 Amberstone Group_issue1_proof.png", merged_text)
        self.assertIn("<li>1.1 Amberstone Group_issue1.png</li>", merged_html)
        self.assertIn("<li>1.2 Amberstone Group_issue1_proof.png</li>", merged_html)

    def test_pages_checker_email_numbers_screenshot_column_entries(self):
        summary = [{
            "id": "1",
            "name": "Amberstone Group",
            "website": "https://example.com",
            "status": "Not OK",
            "bullets": ["Broken link"],
            "desc": "1 page checked",
            "n_issues": 1,
            "screenshots": [
                "Amberstone Group_issue1.png",
                "Amberstone Group_issue1_proof.png",
            ],
        }]

        text, html = render_email(summary, [], [])

        self.assertIn("1.1 Amberstone Group_issue1.png", text)
        self.assertIn("1.2 Amberstone Group_issue1_proof.png", text)
        self.assertIn("<li>1.1 Amberstone Group_issue1.png</li>", html)
        self.assertIn("<li>1.2 Amberstone Group_issue1_proof.png</li>", html)


if __name__ == "__main__":
    unittest.main()
