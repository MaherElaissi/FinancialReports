"""YouTube Data API v3 upload (resumable)."""
from __future__ import annotations

import logging
import random
import time
from pathlib import Path

log = logging.getLogger(__name__)
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube"]
RETRY_STATUS = {500, 502, 503, 504}


def get_service(client_secrets: Path, token_file: Path, interactive: bool = False):
    """interactive=True always opens the Google sign-in, so you can pick another channel."""
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = None
    if token_file.exists() and not interactive:
        creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as exc:
            # invalid_grant: expired (consent screen in "Testing" = 7-day tokens) or revoked
            raise RuntimeError(f"YouTube token expired or revoked ({exc.args[0] if exc.args else exc}) - "
                               "run: python -m e2v.pipeline auth-youtube") from exc
    if not creds or not creds.valid:
        if not interactive:
            raise RuntimeError("YouTube token missing/invalid - run: python -m e2v.pipeline auth-youtube")
        flow = InstalledAppFlow.from_client_secrets_file(str(client_secrets), SCOPES)
        # select_account: show the account/channel picker even if already signed in
        creds = flow.run_local_server(port=0, prompt="select_account consent")
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(creds.to_json(), encoding="utf-8")
    return build("youtube", "v3", credentials=creds)


def channel(service) -> tuple[str, str]:
    """(channel_id, channel_title) the token uploads to."""
    items = service.channels().list(part="snippet", mine=True).execute().get("items", [])
    if not items:
        raise RuntimeError("This YouTube login has no channel")
    return items[0]["id"], items[0]["snippet"]["title"]


def check_channel(service, ycfg) -> str:
    """Refuse to upload unless the token's channel is youtube.channel_name (when set)."""
    cid, title = channel(service)
    expected = (ycfg.get("channel_name") or "").strip()
    if expected and title.strip().casefold() != expected.casefold():
        raise RuntimeError(f"YouTube login is for channel '{title}', not '{expected}'. Run "
                           f"`python -m e2v.pipeline auth-youtube` and pick '{expected}'.")
    log.info("Uploading to YouTube channel '%s' (%s)", title, cid)
    return title


def upload_video(service, path: Path, meta: dict, ycfg) -> str:
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    body = {
        "snippet": {
            "title": meta["title"],
            "description": meta["description"],
            "tags": meta["tags"],
            "categoryId": str(ycfg.get("category_id", "25")),
            "defaultLanguage": "en",
            "defaultAudioLanguage": "en",
        },
        "status": {
            "privacyStatus": ycfg.get("privacy", "public"),
            "selfDeclaredMadeForKids": bool(ycfg.get("made_for_kids", False)),
            "containsSyntheticMedia": bool(ycfg.get("contains_synthetic_media", True)),
        },
    }
    media = MediaFileUpload(str(path), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    request = service.videos().insert(
        part="snippet,status", body=body, media_body=media,
        notifySubscribers=bool(ycfg.get("notify_subscribers", True)))

    response, attempt = None, 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                log.info("Upload %s: %d%%", path.name, int(status.progress() * 100))
        except HttpError as exc:
            if exc.resp.status not in RETRY_STATUS or attempt >= 6:
                raise
            attempt += 1
            sleep = (2 ** attempt) + random.random()
            log.warning("Upload error %s, retrying in %.1fs", exc.resp.status, sleep)
            time.sleep(sleep)
    video_id = response["id"]
    log.info("Uploaded %s -> https://youtu.be/%s", path.name, video_id)
    return video_id


def add_to_playlist(service, playlist_id: str, video_id: str) -> bool:
    """Add the video to the playlist unless it is in it already. True if it was added."""
    found = service.playlistItems().list(part="id", playlistId=playlist_id, videoId=video_id,
                                         maxResults=1).execute().get("items", [])
    if found:
        log.info("%s is already in playlist %s", video_id, playlist_id)
        return False
    service.playlistItems().insert(part="snippet", body={"snippet": {
        "playlistId": playlist_id,
        "resourceId": {"kind": "youtube#video", "videoId": video_id}}}).execute()
    log.info("Added %s to playlist %s", video_id, playlist_id)
    return True


def set_thumbnail(service, video_id: str, path: Path) -> None:
    """Replace the video's thumbnail (the channel must be verified to use custom thumbnails)."""
    from googleapiclient.http import MediaFileUpload

    service.thumbnails().set(videoId=video_id,
                             media_body=MediaFileUpload(str(path), mimetype="image/jpeg")).execute()
    log.info("Thumbnail set on %s from %s", video_id, path.name)
