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
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = None
    if token_file.exists():
        creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    if not creds or not creds.valid:
        if not interactive:
            raise RuntimeError("YouTube token missing/invalid - run: python -m e2v.pipeline auth-youtube")
        flow = InstalledAppFlow.from_client_secrets_file(str(client_secrets), SCOPES)
        creds = flow.run_local_server(port=0)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(creds.to_json(), encoding="utf-8")
    return build("youtube", "v3", credentials=creds)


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

    if ycfg.get("playlist_id"):
        service.playlistItems().insert(part="snippet", body={"snippet": {
            "playlistId": ycfg["playlist_id"],
            "resourceId": {"kind": "youtube#video", "videoId": video_id}}}).execute()
    return video_id
