import os
import time
import httplib2
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

BASE_DIR = Path(__file__).resolve().parent
TOKEN_FILE = BASE_DIR / "youtube_token.json"

EXPECTED_CHANNEL_ID = "UCi_5rPVaBTf4_NClCN6lcUw"

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]


def get_youtube_service():
    if not TOKEN_FILE.is_file():
        raise FileNotFoundError("YouTube authorization is missing.")

    credentials = Credentials.from_authorized_user_file(
        str(TOKEN_FILE), SCOPES
    )

    if credentials.expired and credentials.refresh_token:
        credentials.refresh(Request())
        TOKEN_FILE.write_text(credentials.to_json(), encoding="utf-8")
        os.chmod(TOKEN_FILE, 0o600)

    if not credentials.valid:
        raise RuntimeError("YouTube authorization is invalid. Re-authorize.")

    youtube = build("youtube", "v3", credentials=credentials)

    response = youtube.channels().list(
        part="id,snippet",
        mine=True
    ).execute()

    channels = response.get("items", [])

    if not channels:
        raise RuntimeError("No YouTube channel found.")

    channel = channels[0]

    if channel["id"] != EXPECTED_CHANNEL_ID:
        raise RuntimeError(
            "Wrong YouTube channel. Upload cancelled."
        )

    return youtube


def upload_video(
    video_path,
    title,
    description="",
    thumbnail_path=None,
    category_id="22",
    privacy_status="private",
    publish_at=None,
):
    video_path = Path(video_path)

    if not video_path.is_file() or video_path.stat().st_size == 0:
        raise FileNotFoundError("Video file is missing or empty.")

    if privacy_status != "private":
        raise ValueError("Only private YouTube uploads are allowed.")

    if publish_at and privacy_status != "private":
        raise ValueError("Scheduled videos must be private.")

    youtube = get_youtube_service()

    body = {
        "snippet": {
            "title": title[:100],
            "description": description,
            "categoryId": category_id,
        },
        "status": {
            "privacyStatus": privacy_status,
        },
    }

    if publish_at:
        body["status"]["publishAt"] = publish_at

    media = MediaFileUpload(
        str(video_path),
        mimetype="video/mp4",
        chunksize=8 * 1024 * 1024,
        resumable=True,
    )

    request = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media,
        notifySubscribers=False,
    )

    response = None
    consecutive_failures = 0

    while response is None:
        try:
            status, response = request.next_chunk(num_retries=3)
            consecutive_failures = 0

            if status:
                print(f"YouTube upload: {int(status.progress() * 100)}%")

        except (httplib2.HttpLib2Error, OSError) as exc:
            consecutive_failures += 1

            if consecutive_failures >= 5:
                raise RuntimeError(
                    "YouTube upload interrupted after 5 attempts. "
                    "Do not start a new upload until checking YouTube."
                ) from exc

            delay = min(2 ** consecutive_failures, 30)
            print(
                f"YouTube connection interrupted. "
                f"Resuming same upload in {delay} seconds "
                f"(attempt {consecutive_failures}/5)..."
            )
            time.sleep(delay)

    video_id = response["id"]

    thumbnail_error = None

    if thumbnail_path:
        try:
            thumbnail_path = Path(thumbnail_path)

            if not thumbnail_path.is_file():
                raise FileNotFoundError("Thumbnail file is missing.")

            extension = thumbnail_path.suffix.lower()
            mime_type = {
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".png": "image/png",
            }.get(extension)

            if not mime_type:
                raise ValueError("Unsupported thumbnail format.")

            thumbnail_media = MediaFileUpload(
                str(thumbnail_path),
                mimetype=mime_type,
            )
            youtube.thumbnails().set(
                videoId=video_id,
                media_body=thumbnail_media,
            ).execute()

        except Exception as exc:
            thumbnail_error = str(exc)[:250]

    return {
        "video_id": video_id,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "privacy_status": privacy_status,
        "thumbnail_error": thumbnail_error,
    }
