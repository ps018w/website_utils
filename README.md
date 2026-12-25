# website_utils

After running `pages_checker.py`, capture desktop screenshots for each reported
issue with:

```powershell
python image_checker.py --issue-screenshots
```

Screenshots are saved in `reports/issue_screenshots/` as
`Site-Name_1.png`, with the issue number counted per site. For external-link issues, the screenshot is taken
on the page containing the link (`Found On`); otherwise it is taken on the issue
URL. Use `--issues-input path\to\check_issues.csv` to select a specific report.
The pages-checker email table includes a blank Screenshot column for manually
adding uploaded links.

To capture screenshots during the same Pages Checker run, use:

```powershell
python pages_checker.py --withsnapshot --email
```

As each site finishes checking, screenshots are captured for its issues using
`issue_screenshot.py` and saved under `reports/issue_screenshots/`. The email
Screenshot cell lists the captured image names, and the images are attached in
a ZIP. In GitHub Actions, enable **Capture snapshots during checking** when
manually running the Pages Checker workflow.

When `pages_checker.py --email` runs, it also saves the plain-text and HTML
email bodies in `reports/check_email_body_<date>.txt` and `.html` (with
`_test` for a `--site` run). The latest full-run body is also saved as
`check_email_body_latest.txt` and `check_email_body_latest.html`.
`issue_screenshot.py` uses the matching saved body
when available, fills the Screenshot cell for sites with captured issues, and
leaves the other rows unchanged. If no matching body is available, it sends its
standalone issue table instead.

To capture screenshots from the dated issue CSV with a dedicated script, run:

```powershell
python issue_screenshot.py
```

It reads `reports\check_issues_2026-12-25.csv` (falling back to the same file
beside the script), and saves files such as `SNN Estates_issue1.png` and
`SNN Estates_issue2.png` under `reports\issue_screenshots\`. Use `--input` to
choose another issue CSV. It emails a per-issue table with the screenshot
filenames and attaches all captured images in a ZIP. Email settings are read
from `config.env` using the same settings as `page_lister.py`; use `--no-email`
to create the screenshots and ZIP without sending an email. `--email` is also
accepted to make email sending explicit.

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
the workflow defaults to `check_issues_2026-12-25.csv`. You can optionally
select an inclusive row range and disable email. The screenshots and ZIP are
uploaded as a workflow artifact. Sending email requires the repository secrets
`EMAIL_USER` and `EMAIL_APP_PASSWORD`.