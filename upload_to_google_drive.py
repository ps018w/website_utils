#!/usr/bin/env python3

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path


DEFAULT_FILE = (
    Path("reports/issue_screenshots")
    / datetime.now().strftime("%Y-%m-%d")
    / "SNN Estates"
    / "SNN Estates_issue1_proof.png"
)
SCOPES = ["https://www.googleapis.com/auth/drive.file"]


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
        "--dry-run",
        action="store_true",
        help="Validate the local file and options without uploading",
    )
    return parser.parse_args()


def build_service(credentials_path: Path, token_path: Path):
    try:
        from google.oauth2 import service_account
        from google_auth_oauthlib.flow import InstalledAppFlow
        from google.auth.transport.requests import Request
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise RuntimeError(
            "Google Drive dependencies are missing. Install them with "
            "`pip install -r requirements.txt`."
        ) from exc

    credentials_path = credentials_path.resolve()
    if not credentials_path.is_file():
        raise FileNotFoundError(
            f"Credential file not found: {credentials_path}\n"
            "Set --credentials or GOOGLE_DRIVE_CREDENTIALS."
        )

    import json

    with credentials_path.open("r", encoding="utf-8") as credentials_file:
        credential_data = json.load(credentials_file)

    if credential_data.get("type") == "service_account":
        credentials = service_account.Credentials.from_service_account_file(
            str(credentials_path),
            scopes=SCOPES,
        )
    else:
        from google.oauth2.credentials import Credentials

        credentials = None
        token_path = token_path.resolve()
        if token_path.is_file():
            credentials = Credentials.from_authorized_user_file(
                str(token_path),
                SCOPES,
            )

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

    return build("drive", "v3", credentials=credentials)


def upload_file(
    file_path: Path,
    credentials_path: Path,
    token_path: Path,
    folder_id: str | None,
    name: str | None,
):
    try:
        import mimetypes
        from googleapiclient.http import MediaFileUpload
    except ImportError as exc:
        raise RuntimeError(
            "Google Drive dependencies are missing. Install them with "
            "`pip install -r requirements.txt`."
        ) from exc

    file_path = file_path.resolve()
    if not file_path.is_file():
        raise FileNotFoundError(f"Upload file not found: {file_path}")

    drive = build_service(credentials_path, token_path)
    metadata = {"name": name or file_path.name}
    if folder_id:
        metadata["parents"] = [folder_id]

    mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    media = MediaFileUpload(
        str(file_path),
        mimetype=mime_type,
        resumable=True,
    )
    uploaded = (
        drive.files()
        .create(
            body=metadata,
            media_body=media,
            fields="id,name,webViewLink",
        )
        .execute()
    )
    return uploaded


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
