"""Google Drive Picker v3 API client for Chimera inventory imports."""

from typing import Any, Dict, Optional
import requests

SHEET_MIME = "application/vnd.google-apps.spreadsheet"
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024


class DrivePickerError(Exception):
    """Raised when a Google Drive Picker operation fails with a user-actionable error."""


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
            raise DrivePickerError("Drive file not found or access was not granted.")
        if resp.status_code in (401, 403):
            raise DrivePickerError("Google Drive permission denied. Please re-select the file.")
        if resp.status_code != 200:
            raise DrivePickerError(f"Google Drive metadata error ({resp.status_code}).")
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
                        "Google Sheet export failed (Sheets exports are capped at 10 MB; upload as .csv for larger files)."
                    )
                raise DrivePickerError(f"Failed to download Drive file ({resp.status_code}).")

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
