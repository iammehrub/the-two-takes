#!/usr/bin/env python3
"""Schedule the already-rendered Two Takes Short that was skipped by a manual Monday run."""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta, time
from pathlib import Path
from zoneinfo import ZoneInfo

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

DHAKA = ZoneInfo("Asia/Dhaka")
UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact-dir", type=Path, required=True)
    parser.add_argument("--episode-url", required=True)
    parser.add_argument("--record-dir", type=Path, default=Path("data/youtube_short_schedules"))
    args = parser.parse_args()

    required = ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN")
    missing = [key for key in required if not os.environ.get(key, "").strip()]
    if missing:
        raise SystemExit("Missing YouTube secrets: " + ", ".join(missing))

    manifest_path = args.artifact_dir / "shorts" / "shorts_manifest.json"
    if not manifest_path.is_file():
        raise SystemExit(f"Shorts manifest not found: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, list) or len(manifest) != 1:
        raise SystemExit("Expected exactly one unposted Short in the recovery artifact.")

    item = manifest[0]
    filename = str(item.get("file", "")).strip()
    if not filename or Path(filename).name != filename:
        raise SystemExit("Manifest contains an invalid Short filename.")
    video_path = args.artifact_dir / "shorts" / filename
    if not video_path.is_file() or video_path.stat().st_size < 100_000:
        raise SystemExit(f"Rendered Short is missing or too small: {video_path}")

    try:
        duration = float(item.get("duration_seconds", 0))
    except (TypeError, ValueError):
        duration = 0
    if not 18 <= duration <= 35:
        raise SystemExit(f"Short duration {duration:.2f}s is outside 18–35 seconds.")

    now = datetime.now(DHAKA)
    publish_at = datetime.combine(
        now.date() + timedelta(days=1),
        time(hour=8, minute=0),
        tzinfo=DHAKA,
    )
    if publish_at <= now:
        publish_at += timedelta(days=1)
    publish_utc = publish_at.astimezone(ZoneInfo("UTC")).isoformat(timespec="seconds").replace("+00:00", "Z")

    args.record_dir.mkdir(parents=True, exist_ok=True)
    record_path = args.record_dir / f"two-takes-short-{publish_at.date().isoformat()}.json"
    if record_path.exists():
        existing = json.loads(record_path.read_text(encoding="utf-8"))
        print("RECOVERY_ALREADY_RECORDED " + json.dumps(existing, ensure_ascii=False))
        return 0

    credentials = Credentials(
        token=None,
        refresh_token=os.environ["YOUTUBE_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["YOUTUBE_CLIENT_ID"],
        client_secret=os.environ["YOUTUBE_CLIENT_SECRET"],
        scopes=[UPLOAD_SCOPE],
    )
    credentials.refresh(Request())
    youtube = build("youtube", "v3", credentials=credentials, cache_discovery=False)

    title = str(item.get("title") or item.get("topic") or "Everyday English").strip()[:86].rstrip()
    if "#shorts" not in title.lower():
        title = (title + " #Shorts")[:100]
    hashtags = item.get("hashtag_suggestions", [])
    if not isinstance(hashtags, list):
        hashtags = []
    tags = [str(x).strip() for x in hashtags if str(x).strip().startswith("#")][:4]
    if "#Shorts" not in tags:
        tags.insert(0, "#Shorts")

    description = (
        str(item.get("description") or "Practice everyday English with Two Takes Podcast.")
        + "\\n\\nWatch the full conversation: " + args.episode_url
        + "\\n\\n" + " ".join(dict.fromkeys(tags))
    )[:4900]
    body = {
        "snippet": {
            "title": title,
            "description": description,
            "categoryId": "27",
            "tags": ["Two Takes Podcast", "English learning", "English conversation",
                     "spoken English", "English speaking practice", "Shorts"],
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": publish_utc,
            "selfDeclaredMadeForKids": False,
        },
    }

    print(f"SCHEDULING_RECOVERED_SHORT for {publish_at.isoformat(timespec='minutes')} Asia/Dhaka")
    response = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=MediaFileUpload(str(video_path), mimetype="video/mp4",
                                  chunksize=8 * 1024 * 1024, resumable=True),
    ).execute(num_retries=5)
    video_id = str(response.get("id", "")).strip()
    if not video_id:
        raise RuntimeError("YouTube accepted no video ID in the upload response.")

    record = {
        "video_id": video_id,
        "title": title,
        "kind": "Short",
        "link": f"https://youtube.com/shorts/{video_id}",
        "source_episode": args.episode_url,
        "source_artifact_run_id": 48998581657,
        "scheduled_for": publish_at.isoformat(timespec="seconds"),
        "publish_at_utc": publish_utc,
        "timezone": "Asia/Dhaka",
        "file": filename,
        "duration_seconds": duration,
    }
    record_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8")
    print("SHORT_SCHEDULED " + json.dumps(record, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
