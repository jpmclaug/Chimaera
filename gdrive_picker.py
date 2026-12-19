"""Google Drive Picker v3 API client for Chimera inventory imports."""

from typing import Any, Dict, Optional
import requests

SHEET_MIME = "application/vnd.google-apps.spreadsheet"
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024


class DrivePickerError(Exception):
    """Raised when a Google Drive Picker operation fails with a user-actionable error."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class DriveClient:
    """Thin HTTP client for Google Drive v3 API and OAuth2 token verification."""

    def __init__(self, session: Optional[requests.Session] = None):
        self.session = session or requests.Session()

    def verify_token(self, access_token: str, expected_aud: str) -> None:
        """Verifies the GIS access token is valid and issued for our Google Client ID."""
        if not access_token:
            raise DrivePickerError("Missing Google Drive access token.")
        resp = self.session.get(
            "https://oauth2.googleapis.com/tokeninfo",
            params={"access_token": access_token},
            timeout=10,
        )
        if resp.status_code != 200:
            raise DrivePickerError("Google Drive authorization expired or invalid. Please pick the file again.")
        info = resp.json()
        aud = str(info.get("aud") or "").strip()
        if expected_aud and aud != expected_aud:
            raise DrivePickerError("Google access token audience mismatch.")

    def get_metadata(self, file_id: str, access_token: str) -> Dict[str, Any]:
        """Fetches lightweight file metadata (id, name, mimeType, size, modifiedTime)."""
        resp = self.session.get(
            f"https://www.googleapis.com/drive/v3/files/{file_id}",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"fields": "id,name,mimeType,size,modifiedTime"},
            timeout=15,
        )
        if resp.status_code == 404:
            raise DrivePickerError("Drive file not found or access was not granted.", status_code=404)
        if resp.status_code == 401:
            raise DrivePickerError("Google Drive permission denied. Please re-select the file.", status_code=401)
        if resp.status_code == 403:
            raise DrivePickerError("Google Drive permission denied. Please re-select the file.", status_code=403)
        if resp.status_code != 200:
            raise DrivePickerError(f"Google Drive metadata error ({resp.status_code}).", status_code=resp.status_code)
        return resp.json()

    def download_csv_text(
        self,
        file_id: str,
        mime_type: Optional[str],
        access_token: str,
    ) -> str:
        """Downloads a CSV file (or exports a Google Sheet to CSV) and returns decoded text."""
        is_sheet = (mime_type or "").strip().lower() == SHEET_MIME
        if is_sheet:
            url = f"https://www.googleapis.com/drive/v3/files/{file_id}/export"
            params = {"mimeType": "text/csv"}
        else:
            url = f"https://www.googleapis.com/drive/v3/files/{file_id}"
            params = {"alt": "media"}

        with self.session.get(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
            params=params,
            stream=True,
            timeout=(15, 120),
        ) as resp:
            if resp.status_code != 200:
                if is_sheet and resp.status_code == 403:
                    raise DrivePickerError(
                        "Google Sheet export failed (Sheets exports are capped at 10 MB; upload as .csv for larger files).",
                        status_code=403,
                    )
                if resp.status_code == 401:
                    raise DrivePickerError(f"Failed to download Drive file ({resp.status_code}).", status_code=401)
                raise DrivePickerError(f"Failed to download Drive file ({resp.status_code}).", status_code=resp.status_code)

            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > MAX_DOWNLOAD_BYTES:
                    raise DrivePickerError(
                        f"Drive file exceeds the maximum allowed size ({MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB)."
                    )

        return bytes(buf).decode("utf-8-sig", errors="replace")

    def list_csv_files(
        self,
        access_token: str,
        query: str = "",
        show_all: bool = False,
        page_size: int = 30,
    ) -> list[Dict[str, Any]]:
        """Lists recent CSV/Google Sheet (or all non-folder) files from Google Drive v3."""
        if show_all:
            q_parts = [
                "trashed = false",
                "mimeType != 'application/vnd.google-apps.folder'",
            ]
        else:
            q_parts = [
                "trashed = false",
                "(mimeType = 'text/csv' or mimeType = 'text/comma-separated-values' or mimeType = 'application/csv' or mimeType = 'text/plain' or mimeType = 'application/vnd.google-apps.spreadsheet' or name contains '.csv')",
            ]
        if query and query.strip():
            q_esc = query.strip().replace("\\", "\\\\").replace("'", "\\'")
            q_parts.append(f"name contains '{q_esc}'")

        resp = self.session.get(
            "https://www.googleapis.com/drive/v3/files",
            headers={"Authorization": f"Bearer {access_token}"},
            params={
                "q": " and ".join(q_parts),
                "orderBy": "modifiedTime desc",
                "pageSize": min(max(1, int(page_size)), 50),
                "fields": "files(id,name,mimeType,size,modifiedTime)",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
            timeout=15,
        )
        if resp.status_code == 401:
            raise DrivePickerError("Google Drive session expired. Please reconnect Google Drive.", status_code=401)
        if resp.status_code == 403:
            text_l = (resp.text or "").lower()
            if (
                "accessnotconfigured" in text_l
                or "drive api has not been used" in text_l
                or "has not been used in project" in text_l
                or "disabled" in text_l
            ):
                raise DrivePickerError(
                    "Google Drive API is not enabled on your Chimaera Google Cloud project yet. Enable 'Google Drive API' in Google Cloud Console, or use the Paste Google Drive Link option below.",
                    status_code=403,
                )
            raise DrivePickerError("Google Drive permission denied. Please reconnect Google Drive.", status_code=403)
        if resp.status_code != 200:
            raise DrivePickerError(f"Google Drive file list error ({resp.status_code}).", status_code=resp.status_code)
        return resp.json().get("files", [])
