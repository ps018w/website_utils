# website_utils

## Website Checker workflow

The **Website Checker** GitHub Actions workflow runs daily at 7:30 AM and
8:00 PM IST and can also be started manually. It checks media, links, SEO,
overflow, accessibility, and visual changes against the latest desktop
screenshot baseline.

Manual runs support:

- All sites or a site-number list
- `compare`, `save`, or `approve` baseline mode
- Optional email report
- Browser concurrency (default: 2) and timeout
- A `only-problems` CSV option

Reports and screenshots are uploaded as a workflow artifact. Email sending
requires the `EMAIL_USER` and `EMAIL_APP_PASSWORD` repository secrets.
Successfully loaded pages update the desktop baseline, which persists between
workflow runs. Pages that fail to load keep their last successful baseline.
The next run reports detected visual changes as a `visual-change` issue with
bullet-point details about changed screenshot areas and dimensions.

After running `pages_checker.py`, capture desktop screenshots for each reported
issue with:

```powershell
python website_checker.py --issue-screenshots
```

Duplicate-word findings identify the repeated phrase in the issue description
and mark that phrase with a red rectangle in the proof screenshot.
Screenshots are saved under `reports/issue_screenshots/<date>/<site-name>/` as
`<site-name>_issue1.png`, with the issue number counted per site. For
external-link issues, the screenshot is taken on the page containing the link
(`Found On`); otherwise it is taken on the issue URL. Use
`--issues-input path\to\check_issues.csv` to select a specific report.
The pages-checker email table includes a blank Screenshot column for manually
adding uploaded links. In the GitHub Actions workflow, screenshot capture is
best-effort: pages that time out are logged as failures, while successfully
captured screenshots and the checker reports are still uploaded.

To capture screenshots during the same Pages Checker run, use:

```powershell
python pages_checker.py --withsnapshot --email
```

As each site finishes checking, screenshots are captured for its issues using
`issue_screenshot.py` and saved under
`reports/issue_screenshots/<date>/<site-name>/`. The
email Screenshot column lists each image as a numbered entry (for example,
`1.1 Amberstone Group_issue1.png` and
`1.2 Amberstone Group_issue1_proof.png`), and the images are attached in a ZIP.
Unrelated pop-up overlays are dismissed before capture; if the reported issue
is inside a pop-up, it is kept visible and the issue is highlighted.
In GitHub Actions, enable **Capture snapshots during checking** when manually
running the Pages Checker workflow.

When `pages_checker.py --email` runs, it also saves the plain-text and HTML
email bodies in `reports/check_email_body_<date>.txt` and `.html` (with
`_test` for a `--site` run). The latest full-run body is also saved as
`check_email_body_latest.txt` and `check_email_body_latest.html`.
`issue_screenshot.py` uses the matching saved body
when available, fills the Screenshot cell for sites with captured issues, and
leaves the other rows unchanged. If no matching body is available, it sends its
standalone issue table instead. The Screenshot column lists images in
site-based serial order.

To capture screenshots from the dated issue CSV with a dedicated script, run:

```powershell
python issue_screenshot.py
```

It reads today's `check_issues_<date>.csv` from `reports\` or the repository
root. If today's report is not available, it uses the newest dated, non-test
issue report. It saves files such as `SNN Estates_issue1.png` and
`SNN Estates_issue2.png` under
`reports\issue_screenshots\<date>\SNN Estates\`. Use `--input` to choose another
issue CSV. It emails a per-issue table with the screenshot
filenames and attaches all captured images in a ZIP. Email settings are read
from `config.env` using the same settings as `page_lister.py`; use `--no-email`
to create the screenshots and ZIP without sending an email. `--email` is also
accepted to make email sending explicit. Re-running on the same day clears
that day's screenshot folder before capturing the new results.

Screenshots use a 1728-pixel desktop viewport with a browser-style URL bar.
Clickable cards get a transparent red outline; smaller text links are highlighted
yellow. To capture only issue rows 5 through 10 (inclusive, excluding the CSV
header), run:

```powershell
python issue_screenshot.py --email --rows 5-10
```

For an external-link issue, the script also opens the destination URL and adds
a second `_proof.png` screenshot when it still fails to load or returns an HTTP
error. Proof images are included in the email's Screenshot column and ZIP.

To run this script manually in GitHub Actions, use the **Issue Screenshots
(Manual)** workflow. The selected issue CSV must be committed to the repository;
leave the report path blank to automatically select today's or the newest dated
report. You can optionally select an inclusive row range and disable email.
The screenshots and ZIP are uploaded as a workflow artifact. Sending email
requires the repository secrets `EMAIL_USER` and `EMAIL_APP_PASSWORD`.

## Desktop page baselines

Create or update an approved desktop baseline for all pages:

```powershell
python website_checker.py --baseline approve
```

Create or update a baseline for one site:

```powershell
python website_checker.py --site 1 --baseline approve
```

Baselines use a 1440×900 desktop viewport and are stored under
`reports/screenshots/baselines/`. Files use the site name and page URL,
for example `S1_Genesis_Planners__genesisplanners_com_full.png`. Long pages
also contain viewport files in a matching `_segments` folder.

Issue proof screenshots are stored under `reports/screenshots/issues/YYYY-MM-DD/`
for every mode (`compare`, `save`, and `approve`). Every detected issue gets a
proof image named with the site, page, issue type, and issue number. The
`Screenshot` column in `reports/broken_images_YYYY-MM-DD.csv` points to this proof.
Proof images include the checked page URL and element URL, with a red square
around the detected issue area when a matching page element is available.

The image checker also audits:

- Broken internal and external links, including HTTP 4xx/5xx responses
- SEO titles, descriptions, canonical tags, robots directives, H1 structure,
  Open Graph metadata, and `/sitemap.xml`
- Desktop and mobile horizontal overflow and clipped content
- Placeholder text, duplicated words/IDs, missing HTML language, and duplicate H1
  or missing H1 structure
- Video controls, captions/subtitles, posters, playback, and broken media

When `--email` is used, the image checker sends a Pages-Checker-style HTML and
plain-text summary with one row per checked page, including its test types,
bulleted issues, and proof screenshot filenames. The email attaches the
full per-check results CSV, the per-page
`broken_images_issues_YYYY-MM-DD.csv` summary (including clean pages), and a
`website_checker_issue_images_YYYY-MM-DD.zip` containing the proof and diff
screenshots. Images are not attached individually. Reusable email bodies are
saved as `reports/check_email_body_YYYY-MM-DD.txt/.html` plus
`reports/check_email_body_latest.txt/.html`.

Compare a later run with the previous successful run:

```powershell
python website_checker.py --baseline
python website_checker.py --baseline compare
```

Only successfully loaded pages are added to the baseline. HTTP errors, browser
navigation failures, and redirected pages are not stored as baseline images.

## Upload a screenshot to Google Drive

To upload today's `SNN Estates_issue1_proof.png` from
`reports/issue_screenshots/<date>/SNN Estates/`:

```powershell
python upload_to_google_drive.py --credentials credentials.json
```

To capture screenshots during a Pages Checker run, upload them to Drive, and
include shareable Drive links in the email:

```powershell
python pages_checker.py --withsnapshot --gdrive --email
```

`--gdrive` requires `--withsnapshot` and `--email`. It uploads each captured
image, grants anyone-with-the-link viewer access, and uses the Drive URL in the
email instead of the local filename. Images are placed under a `YYYY-MM-DD`
folder inside the configured Drive folder. Managed date folders older than
15 days are moved to Drive trash; other folders are left untouched. For
inline snapshots, each site's images are uploaded immediately after that site's
capture, before the checker continues to build the final email. Drive image
names are prefixed per site and issue (`1.1_` for the issue screenshot,
`1.2_` for its proof, then `2.1_` / `2.2_` for the next issue); issue and
screenshot numbering restarts for each website. The run also creates a
Google Sheet in the configured parent Drive folder, with a dated tab for each
run. It reuses the same spreadsheet each day, keeps tabs from the last 15 days,
and removes older dated tabs. Screenshot folders also remain for 15 days so
their chips continue working while the corresponding tabs are kept. The sheet
has a Drive file smart chip for each screenshot and its link is added to the
email. It is shared as a viewer with the configured email recipients;
screenshot files retain their anyone-with-the-link viewer setting. Enable the
Google Sheets API in the Google Cloud project used by the Drive credentials.
The sheet contains only the
`#`, `Website Name`, `Website URL`, `Status`, `Issue`, `Description`, and
`Issue Screenshot` columns. `Issue` is a brief issue count; `Description`
contains the full numbered issue details. For
scheduled GitHub Actions runs, add
`GOOGLE_DRIVE_CREDENTIALS_JSON` as a repository secret containing a Google
service-account JSON key, and `GOOGLE_DRIVE_FOLDER_ID` to a destination folder
accessible to that account. Scheduled runs use Drive uploads when both values
are present. Manual runs have an optional **Upload snapshots to Google Drive**
checkbox, which also enables email and inline snapshot capture.

Set `GOOGLE_DRIVE_FOLDER_ID` to upload into a specific Drive folder, or pass
`--folder-id`. For OAuth desktop credentials, the first run opens a browser and
stores the reusable token in `token.json`. For service-account credentials,
the target Drive folder must be shared with the service account.

The default credential path is `credentials.json`, and the default token path
is `token.json`. Both are ignored by Git. Use `--dry-run` to verify the local
file and options without uploading.