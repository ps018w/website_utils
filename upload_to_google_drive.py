#!/usr/bin/env python3

import argparse
import logging
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

DEFAULT_FILE = (
    Path("reports/issue_screenshots")
    / datetime.now().strftime("%Y-%m-%d")
    / "SNN Estates"
    / "SNN Estates_issue1_proof.png"
)
SCOPES = [
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/spreadsheets",
]
FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
SPREADSHEET_MIME_TYPE = "application/vnd.google-apps.spreadsheet"
SNAPSHOT_FOLDER_PROPERTY = "website_utils_snapshot_folder"
SNAPSHOT_FOLDER_MARKER = "pages_checker"
SNAPSHOT_RETENTION_DAYS = 15
REPORT_SPREADSHEET_PROPERTY = "website_utils_report_spreadsheet"
REPORT_SPREADSHEET_MARKER = "pages_checker"
REPORT_SPREADSHEET_NAME = "Website Check Reports"
REPORT_HEADERS = [
    "#", "Website Name", "Website URL", "Status", "Issue", "Description",
    "Issue Screenshot",
]
log = logging.getLogger(__name__)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Upload a screenshot to Google Drive."
    )
    parser.add_argument(
        "file",
        nargs="?",
        type=Path,
        default=DEFAULT_FILE,
        help="Local file to upload",
    )
    parser.add_argument(
        "--credentials",
        type=Path,
        default=Path(os.environ.get("GOOGLE_DRIVE_CREDENTIALS", "credentials.json")),
        help="Service-account or OAuth desktop credential JSON",
    )
    parser.add_argument(
        "--token",
        type=Path,
        default=Path(os.environ.get("GOOGLE_DRIVE_TOKEN", "token.json")),
        help="OAuth token cache path",
    )
    parser.add_argument(
        "--folder-id",
        default=os.environ.get("GOOGLE_DRIVE_FOLDER_ID"),
        help="Optional Google Drive destination folder ID",
    )
    parser.add_argument(
        "--name",
        help="Optional name to use in Google Drive",
    )
    parser.add_argument(
        "--anyone-with-link",
        action="store_true",
        help="Allow anyone with the link to view the uploaded file",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate the local file and options without uploading",
    )
    return parser.parse_args()


def build_service(
    credentials_path: Path,
    token_path: Path,
    api_name: str = "drive",
    api_version: str = "v3",
):
    try:
        from google.oauth2 import service_account
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from google.auth.transport.requests import Request
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise RuntimeError(
            "Google Drive dependencies are missing. Install them with "
            "`pip install -r requirements.txt`."
        ) from exc

    import json

    token_path = token_path.resolve()
    credentials_path = credentials_path.resolve()

    # 1. If a valid OAuth token.json exists (e.g. from GitHub Actions secret), use it first
    if token_path.is_file():
        credentials = Credentials.from_authorized_user_file(str(token_path))
        if not credentials.valid and credentials.expired and credentials.refresh_token:
            credentials.refresh(Request())
            token_path.write_text(credentials.to_json(), encoding="utf-8")
        if credentials.valid:
            return build(api_name, api_version, credentials=credentials)

    # 2. Otherwise fall back to credentials.json (service account or local OAuth login)
    if not credentials_path.is_file():
        raise FileNotFoundError(
            f"Credential file not found: {credentials_path}\n"
            "Set --credentials or GOOGLE_DRIVE_CREDENTIALS."
        )

    with credentials_path.open("r", encoding="utf-8") as credentials_file:
        credential_data = json.load(credentials_file)

    if credential_data.get("type") == "service_account":
        credentials = service_account.Credentials.from_service_account_file(
            str(credentials_path),
            scopes=SCOPES,
        )
    else:
        credentials = None
        if token_path.is_file():
            credentials = Credentials.from_authorized_user_file(str(token_path))
        if credentials and not credentials.has_scopes(SCOPES):
            credentials = None
        if not credentials or not credentials.valid:
            if credentials and credentials.expired and credentials.refresh_token:
                credentials.refresh(Request())
            else:
                flow = InstalledAppFlow.from_client_secrets_file(
                    str(credentials_path),
                    SCOPES,
                )
                credentials = flow.run_local_server(
                    port=0,
                    open_browser=True,
                )
            token_path.parent.mkdir(parents=True, exist_ok=True)
            token_path.write_text(credentials.to_json(), encoding="utf-8")

    return build(api_name, api_version, credentials=credentials)


def _upload_with_service(
    drive,
    file_path: Path,
    folder_id: str | None,
    name: str | None,
    anyone_with_link: bool,
):
    try:
        import mimetypes
        from googleapiclient.errors import HttpError
        from googleapiclient.http import MediaFileUpload
    except ImportError as exc:
        raise RuntimeError(
            "Google Drive dependencies are missing. Install them with "
            "`pip install -r requirements.txt`."
        ) from exc

    file_path = file_path.resolve()
    if not file_path.is_file():
        raise FileNotFoundError(f"Upload file not found: {file_path}")

    metadata = {"name": name or file_path.name}
    if folder_id:
        metadata["parents"] = [folder_id]

    mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    media = MediaFileUpload(
        str(file_path),
        mimetype=mime_type,
        resumable=True,
    )
    try:
        uploaded = (
            drive.files()
            .create(
                body=metadata,
                media_body=media,
                fields="id,name,webViewLink",
                supportsAllDrives=True,
            )
            .execute()
        )
        if anyone_with_link:
            drive.permissions().create(
                fileId=uploaded["id"],
                body={"type": "anyone", "role": "reader"},
                fields="id",
                supportsAllDrives=True,
            ).execute()
    except HttpError as exc:
        raise RuntimeError(
            f"Google Drive upload or sharing failed for {file_path.name}: {exc}"
        ) from exc

    if not uploaded.get("webViewLink"):
        uploaded["webViewLink"] = f"https://drive.google.com/file/d/{uploaded['id']}/view"
    return uploaded


def upload_file(
    file_path: Path,
    credentials_path: Path,
    token_path: Path,
    folder_id: str | None,
    name: str | None,
    anyone_with_link: bool = False,
):
    file_path = file_path.resolve()
    if not file_path.is_file():
        raise FileNotFoundError(f"Upload file not found: {file_path}")
    drive = build_service(credentials_path, token_path)
    return _upload_with_service(drive, file_path, folder_id, name, anyone_with_link)


def prepare_snapshot_folder(
    drive,
    parent_folder_id: str | None,
    today: str | None = None,
    retention_days: int = SNAPSHOT_RETENTION_DAYS,
) -> tuple[str, int]:
    from googleapiclient.errors import HttpError

    current_date = date.fromisoformat(today) if today else datetime.now().date()
    cutoff = current_date - timedelta(days=retention_days)
    parent_query = f"'{parent_folder_id}' in parents" if parent_folder_id else "'root' in parents"
    query = (
        f"{parent_query} and mimeType='{FOLDER_MIME_TYPE}' and trashed=false"
    )
    folders = []
    page_token = None
    try:
        while True:
            response = (
                drive.files()
                .list(
                    q=query,
                    fields="nextPageToken,files(id,name,appProperties)",
                    pageSize=1000,
                    pageToken=page_token,
                    corpora="allDrives",
                    includeItemsFromAllDrives=True,
                    supportsAllDrives=True,
                )
                .execute()
            )
            folders.extend(response.get("files", []))
            page_token = response.get("nextPageToken")
            if not page_token:
                break

        today_folders = []
        old_folders = []
        for folder in folders:
            properties = folder.get("appProperties") or {}
            if properties.get(SNAPSHOT_FOLDER_PROPERTY) != SNAPSHOT_FOLDER_MARKER:
                continue
            try:
                folder_date = date.fromisoformat(str(folder.get("name") or ""))
            except ValueError:
                continue
            if folder_date < cutoff:
                old_folders.append(folder)
            elif folder_date == current_date:
                today_folders.append(folder)

        if len(today_folders) > 1:
            raise RuntimeError(
                f"Multiple managed Google Drive folders exist for {current_date.isoformat()}."
            )

        for folder in old_folders:
            drive.files().update(
                fileId=folder["id"],
                body={"trashed": True},
                fields="id,trashed",
                supportsAllDrives=True,
            ).execute()

        if today_folders:
            folder_id = today_folders[0]["id"]
            log.info("Using Google Drive snapshot folder %s (%s)", current_date, folder_id)
            return folder_id, len(old_folders)

        metadata = {
            "name": current_date.isoformat(),
            "mimeType": FOLDER_MIME_TYPE,
            "appProperties": {SNAPSHOT_FOLDER_PROPERTY: SNAPSHOT_FOLDER_MARKER},
        }
        if parent_folder_id:
            metadata["parents"] = [parent_folder_id]
        created = (
            drive.files()
            .create(body=metadata, fields="id,name", supportsAllDrives=True)
            .execute()
        )
    except HttpError as exc:
        raise RuntimeError(f"Google Drive snapshot-folder operation failed: {exc}") from exc

    if not created.get("id"):
        raise RuntimeError("Google Drive did not return an ID for the snapshot folder.")
    log.info("Created Google Drive snapshot folder %s (%s)", current_date, created["id"])
    return created["id"], len(old_folders)


def upload_files(
    file_paths: list[Path],
    credentials_path: Path | None = None,
    token_path: Path | None = None,
    folder_id: str | None = None,
    anyone_with_link: bool = False,
    name_prefix: str = "",
    file_names: dict[Path, str] | None = None,
    today: str | None = None,
) -> dict[Path, dict]:
    credentials_path = credentials_path or Path(
        os.environ.get("GOOGLE_DRIVE_CREDENTIALS", "credentials.json")
    )
    token_path = token_path or Path(os.environ.get("GOOGLE_DRIVE_TOKEN", "token.json"))
    folder_id = folder_id or os.environ.get("GOOGLE_DRIVE_FOLDER_ID")
    resolved_paths = [path.resolve() for path in file_paths]
    for path in resolved_paths:
        if not path.is_file():
            raise FileNotFoundError(f"Upload file not found: {path}")

    drive = build_service(credentials_path, token_path)
    snapshot_folder_id, old_folder_count = prepare_snapshot_folder(
        drive, folder_id, today=today, retention_days=SNAPSHOT_RETENTION_DAYS,
    )
    if old_folder_count:
        log.info(
            "Moved %d Google Drive snapshot folder(s) older than %d days to trash",
            old_folder_count, SNAPSHOT_RETENTION_DAYS,
        )

    uploaded = {}
    for path in resolved_paths:
        uploaded[path] = _upload_with_service(
            drive, path, snapshot_folder_id,
            (file_names or {}).get(path, f"{name_prefix}{path.name}"),
            anyone_with_link,
        )
    return uploaded


def _sheet_screenshot_cell(site: dict) -> dict:
    from issue_screenshot import number_screenshot_names

    screenshots = site.get("screenshots", [])
    numbered = number_screenshot_names(str(site["id"]), screenshots)
    text_format_runs = []
    text = ""
    for screenshot, entry in zip(screenshots, numbered):
        label, value = entry.split(" ", 1)
        if text:
            text += "\n"
        text += f"{label} "
        start_index = len(text)
        text += value
        if isinstance(screenshot, dict) and value.startswith(("https://", "http://")):
            text_format_runs.append({
                "startIndex": start_index,
                "endIndex": len(text),
                "format": {"link": {"uri": value}},
            })

    cell = {"userEnteredValue": {"stringValue": text}}
    if text_format_runs:
        cell["textFormatRuns"] = text_format_runs
    return cell


def _sheet_rows(summary: list[dict]) -> list[dict]:
    rows = [{
        "values": [
            {"userEnteredValue": {"stringValue": value}}
            for value in REPORT_HEADERS
        ],
    }]

    for site in summary:
        website = str(site["website"])
        bullets = site["bullets"]
        issue_count = len(bullets)
        issue_summary = (
            f"{issue_count} issue{'s' if issue_count != 1 else ''} found"
            if issue_count else "No issues found"
        )
        rows.append({
            "values": [
                {"userEnteredValue": {"stringValue": str(site["id"])}},
                {"userEnteredValue": {"stringValue": str(site["name"])}},
                {
                    "userEnteredValue": {"stringValue": website},
                    "textFormatRuns": [
                        {"startIndex": 0, "format": {"link": {"uri": website}}},
                    ],
                },
                {"userEnteredValue": {"stringValue": str(site["status"])}},
                {"userEnteredValue": {"stringValue": issue_summary}},
                {"userEnteredValue": {"stringValue": "\n".join(bullets)}},
                _sheet_screenshot_cell(site),
            ],
        })

    return rows


def _find_report_spreadsheet(drive, parent_folder_id: str | None) -> dict | None:
    parent_query = (
        f"'{parent_folder_id}' in parents"
        if parent_folder_id else "'root' in parents"
    )
    query = f"{parent_query} and mimeType='{SPREADSHEET_MIME_TYPE}' and trashed=false"
    files = []
    page_token = None
    while True:
        response = (
            drive.files()
            .list(
                q=query,
                fields="nextPageToken,files(id,name,webViewLink,appProperties)",
                pageSize=1000,
                pageToken=page_token,
                corpora="allDrives",
                includeItemsFromAllDrives=True,
                supportsAllDrives=True,
            )
            .execute()
        )
        files.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break

    managed = [
        item for item in files
        if (item.get("appProperties") or {}).get(REPORT_SPREADSHEET_PROPERTY)
        == REPORT_SPREADSHEET_MARKER
    ]
    if len(managed) > 1:
        raise RuntimeError(
            "Multiple managed website-check spreadsheets exist in the configured Drive folder."
        )
    return managed[0] if managed else None


def _share_report_spreadsheet(drive, spreadsheet_id: str, recipients: list[str]) -> None:
    response = (
        drive.permissions()
        .list(
            fileId=spreadsheet_id,
            fields="permissions(type,emailAddress)",
            supportsAllDrives=True,
        )
        .execute()
    )
    existing = {
        str(permission.get("emailAddress", "")).casefold()
        for permission in response.get("permissions", [])
        if permission.get("type") == "user"
    }
    for address in recipients:
        if address.casefold() in existing:
            continue
        drive.permissions().create(
            fileId=spreadsheet_id,
            body={
                "type": "user",
                "role": "reader",
                "emailAddress": address,
            },
            fields="id",
            sendNotificationEmail=False,
            supportsAllDrives=True,
        ).execute()


def create_report_sheet(
    summary: list[dict],
    recipients: list[str],
    today: str | None = None,
    credentials_path: Path | None = None,
    token_path: Path | None = None,
    folder_id: str | None = None,
) -> str:
    recipient_addresses = list(dict.fromkeys(
        address.strip() for address in recipients if address.strip()
    ))
    if not recipient_addresses:
        raise ValueError("At least one email recipient is required to share the report sheet.")

    try:
        from googleapiclient.errors import HttpError
    except ImportError as exc:
        raise RuntimeError(
            "Google Sheets dependencies are missing. Install them with "
            "`pip install -r requirements.txt`."
        ) from exc

    credentials_path = credentials_path or Path(
        os.environ.get("GOOGLE_DRIVE_CREDENTIALS", "credentials.json")
    )
    token_path = token_path or Path(os.environ.get("GOOGLE_DRIVE_TOKEN", "token.json"))
    folder_id = folder_id or os.environ.get("GOOGLE_DRIVE_FOLDER_ID")
    try:
        drive = build_service(credentials_path, token_path)
        _, old_folder_count = prepare_snapshot_folder(
            drive, folder_id, today=today,
            retention_days=SNAPSHOT_RETENTION_DAYS,
        )
        if old_folder_count:
            log.info(
                "Moved %d Google Drive snapshot folder(s) older than %d days to trash",
                old_folder_count, SNAPSHOT_RETENTION_DAYS,
            )

        current_date = date.fromisoformat(today) if today else datetime.now().date()
        current_tab = current_date.isoformat()
        spreadsheet_file = _find_report_spreadsheet(drive, folder_id)
        created_spreadsheet = spreadsheet_file is None
        if created_spreadsheet:
            metadata = {
                "name": REPORT_SPREADSHEET_NAME,
                "mimeType": SPREADSHEET_MIME_TYPE,
                "appProperties": {
                    REPORT_SPREADSHEET_PROPERTY: REPORT_SPREADSHEET_MARKER,
                },
            }
            if folder_id:
                metadata["parents"] = [folder_id]
            spreadsheet_file = (
                drive.files()
                .create(
                    body=metadata,
                    fields="id,webViewLink",
                    supportsAllDrives=True,
                )
                .execute()
            )
            log.info("Created persistent Google Sheets report.")

        spreadsheet_id = spreadsheet_file.get("id")
        if not spreadsheet_id:
            raise RuntimeError("Google Drive did not return an ID for the report spreadsheet.")
        _share_report_spreadsheet(drive, spreadsheet_id, recipient_addresses)

        sheets = build_service(
            credentials_path, token_path, api_name="sheets", api_version="v4",
        )
        spreadsheet = (
            sheets.spreadsheets()
            .get(
                spreadsheetId=spreadsheet_id,
                fields="sheets(properties(sheetId,title,gridProperties))",
            )
            .execute()
        )
        spreadsheet_sheets = [
            sheet["properties"] for sheet in spreadsheet.get("sheets", [])
        ]
        if not spreadsheet_sheets:
            raise RuntimeError("The report spreadsheet has no sheets to update.")

        existing_tab = next(
            (sheet for sheet in spreadsheet_sheets if sheet.get("title") == current_tab),
            None,
        )
        date_tabs = []
        for sheet in spreadsheet_sheets:
            try:
                tab_date = date.fromisoformat(str(sheet.get("title") or ""))
            except ValueError:
                continue
            date_tabs.append((tab_date, sheet))
        tab_cutoff = current_date - timedelta(days=15)
        old_tabs = [
            sheet for tab_date, sheet in date_tabs
            if tab_date < tab_cutoff and sheet is not existing_tab
        ]

        rename_tab = False
        if existing_tab:
            sheet_id = existing_tab["sheetId"]
        elif created_spreadsheet or (
            len(spreadsheet_sheets) == 1
            and spreadsheet_sheets[0].get("title") == "Sheet1"
            and not date_tabs
        ):
            sheet_id = spreadsheet_sheets[0]["sheetId"]
            rename_tab = True
        else:
            added = (
                sheets.spreadsheets()
                .batchUpdate(
                    spreadsheetId=spreadsheet_id,
                    body={
                        "requests": [{
                            "addSheet": {
                                "properties": {
                                    "title": current_tab,
                                    "gridProperties": {
                                        "rowCount": max(1, len(_sheet_rows(summary))),
                                        "columnCount": len(REPORT_HEADERS),
                                    },
                                },
                            },
                        }],
                    },
                )
                .execute()
            )
            try:
                sheet_id = added["replies"][0]["addSheet"]["properties"]["sheetId"]
            except (KeyError, IndexError, TypeError) as exc:
                raise RuntimeError("Google Sheets did not return the new daily tab ID.") from exc

        report_rows = _sheet_rows(summary)
        end_row = len(report_rows)
        requests = [{
            "updateCells": {
                "range": {"sheetId": sheet_id},
                "fields": "userEnteredValue,chipRuns,textFormatRuns",
            },
        }]
        property_update = {
            "properties": {
                "sheetId": sheet_id,
                "gridProperties": {
                    "rowCount": max(1, len(report_rows)),
                    "columnCount": len(REPORT_HEADERS),
                },
            },
            "fields": "gridProperties.rowCount,gridProperties.columnCount",
        }
        if rename_tab:
            property_update["properties"]["title"] = current_tab
            property_update["fields"] = "title," + property_update["fields"]
        requests.extend([
            {"updateSheetProperties": property_update},
            {
                "updateCells": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 0,
                        "startColumnIndex": 0,
                    },
                    "rows": report_rows,
                    "fields": "userEnteredValue,chipRuns,textFormatRuns",
                },
            },
            {
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 0,
                        "endRowIndex": 1,
                        "startColumnIndex": 0,
                        "endColumnIndex": 7,
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "backgroundColor": {
                                "red": 0.122,
                                "green": 0.306,
                                "blue": 0.471,
                            },
                            "textFormat": {
                                "foregroundColor": {
                                    "red": 1,
                                    "green": 1,
                                    "blue": 1,
                                },
                                "bold": True,
                            },
                            "verticalAlignment": "MIDDLE",
                        },
                    },
                    "fields": "userEnteredFormat",
                },
            },
            {
                "repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": 1,
                        "endRowIndex": max(1, end_row),
                        "startColumnIndex": 0,
                        "endColumnIndex": 7,
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "verticalAlignment": "TOP",
                            "wrapStrategy": "WRAP",
                        },
                    },
                    "fields": "userEnteredFormat",
                },
            },
        ])
        for column, width in enumerate((55, 210, 300, 100, 560, 300, 300)):
            requests.append({
                "updateDimensionProperties": {
                    "range": {
                        "sheetId": sheet_id,
                        "dimension": "COLUMNS",
                        "startIndex": column,
                        "endIndex": column + 1,
                    },
                    "properties": {"pixelSize": width},
                    "fields": "pixelSize",
                },
            })
        requests.extend(
            {"deleteSheet": {"sheetId": sheet["sheetId"]}}
            for sheet in old_tabs
        )
        sheets.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": requests},
        ).execute()
    except HttpError as exc:
        raise RuntimeError(f"Google Sheets report creation failed: {exc}") from exc

    sheet_url = spreadsheet_file.get("webViewLink")
    if not sheet_url:
        sheet_url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"
    log.info(
        "Updated Google Sheets tab %s; deleted %d tab(s) older than 15 days",
        current_tab, len(old_tabs),
    )
    return sheet_url


def main() -> int:
    args = parse_args()
    script_root = Path(__file__).resolve().parent

    file_path = args.file
    if not file_path.is_absolute():
        file_path = script_root / file_path

    if not file_path.is_file():
        print(f"Error: upload file not found: {file_path}", file=sys.stderr)
        return 1

    print(f"File: {file_path}")
    print(f"Credentials: {args.credentials}")
    print(f"Folder ID: {args.folder_id or '(My Drive root)'}")

    if args.dry_run:
        print("Dry run: file is ready; no upload performed.")
        return 0

    try:
        uploaded = upload_file(
            file_path,
            args.credentials,
            args.token,
            args.folder_id,
            args.name,
            args.anyone_with_link,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Uploaded: {uploaded['name']} ({uploaded['id']})")
    if uploaded.get("webViewLink"):
        print(uploaded["webViewLink"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
