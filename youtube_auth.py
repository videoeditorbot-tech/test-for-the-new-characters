import os
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

BASE_DIR = Path(__file__).resolve().parent
CLIENT_FILE = BASE_DIR / "client_secrets.json"
TOKEN_FILE = BASE_DIR / "youtube_token.json"

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]


def main():
    if not CLIENT_FILE.is_file():
        raise FileNotFoundError("client_secrets.json is missing")

    credentials = None

    if TOKEN_FILE.exists():
        credentials = Credentials.from_authorized_user_file(
            str(TOKEN_FILE), SCOPES
        )

    if credentials and credentials.expired and credentials.refresh_token:
        print("Refreshing Google authorization...")
        credentials.refresh(Request())

    if not credentials or not credentials.valid:
        print("Starting Google authorization...")
        flow = InstalledAppFlow.from_client_secrets_file(
            str(CLIENT_FILE), SCOPES
        )
        credentials = flow.run_local_server(
            host="127.0.0.1",
            port=0,
            open_browser=False,
            authorization_prompt_message=(
                "Open this link in your phone browser:\n{url}"
            ),
            success_message="Google authorization completed. You can close this page.",
            access_type="offline",
            prompt="consent",
        )

    TOKEN_FILE.write_text(credentials.to_json(), encoding="utf-8")
    os.chmod(TOKEN_FILE, 0o600)

    youtube = build("youtube", "v3", credentials=credentials)

    response = youtube.channels().list(
        part="snippet",
        mine=True
    ).execute()

    channels = response.get("items", [])

    if not channels:
        raise RuntimeError(
            "No YouTube channel found for this Google account."
        )

    for channel in channels:
        print("Connected channel:", channel["snippet"]["title"])
        print("Channel ID:", channel["id"])

    print("Authorization saved successfully.")


if __name__ == "__main__":
    main()
