import datetime
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
QUEUE = ROOT / "posts.json"
VIDEOS = ROOT / "videos"
RELEASE_TAG = "videos"
GRAPH = "https://graph.facebook.com/v23.0"
RUPLOAD = "https://rupload.facebook.com/ig-api-upload/v23.0"
YT_SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def log(msg):
    print(f"{datetime.datetime.utcnow():%Y-%m-%d %H:%M} UTC  {msg}", flush=True)


def load_queue():
    return json.loads(QUEUE.read_text(encoding="utf-8"))


def save_queue(q):
    QUEUE.write_text(json.dumps(q, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def release_assets():
    out = subprocess.run(["gh", "release", "view", RELEASE_TAG, "--json", "assets", "-q", ".assets[].name"],
                         check=True, capture_output=True, text=True).stdout
    return set(out.split())


def download(name):
    VIDEOS.mkdir(exist_ok=True)
    path = VIDEOS / name
    if not path.exists():
        subprocess.run(["gh", "release", "download", RELEASE_TAG, "-p", name, "-D", str(VIDEOS)], check=True)
    return path


def cleanup(name):
    for n in (name, Path(name).stem + "_ig.mp4"):
        r = subprocess.run(["gh", "release", "delete-asset", RELEASE_TAG, n, "-y"], capture_output=True, text=True)
        log(f"Cleanup {'OK' if r.returncode == 0 else 'skipped'}: {n}")


def run_cleanup():
    assets = release_assets()
    for i in load_queue()["queue"]:
        if i.get("done") and (i["file"] in assets or Path(i["file"]).stem + "_ig.mp4" in assets):
            cleanup(i["file"])
    return 0


def yt_service():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_info(json.loads(os.environ["YT_TOKEN"]), YT_SCOPES)
    if not creds.valid:
        creds.refresh(Request())
    return build("youtube", "v3", credentials=creds)


def post_youtube(video, meta):
    from googleapiclient.http import MediaFileUpload

    body = {
        "snippet": {
            "title": meta["title"][:100],
            "description": meta["description"],
            "tags": meta["tags"],
            "categoryId": "1",
        },
        "status": {"privacyStatus": meta.get("privacy", "public")},
    }
    media = MediaFileUpload(str(video), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    req = yt_service().videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    return resp["id"], resp.get("status", {}).get("privacyStatus", "?")


def check(r, step=""):
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram {step} {r.status_code}: {r.text[:500]}")
    return r.json()


def ig_page_token(ig_id, token):
    r = requests.get(f"{GRAPH}/me/accounts", params={"fields": "name,access_token,instagram_business_account", "access_token": token}, timeout=60)
    pages = check(r, "page lookup").get("data", [])
    for p in pages:
        if p.get("instagram_business_account", {}).get("id") == ig_id:
            return p["access_token"], p.get("name")
    raise RuntimeError(f"No Facebook Page linked to Instagram {ig_id} (pages seen: {[p.get('name') for p in pages]})")


def instagram_copy(video):
    out = video.with_name(video.stem + "_ig.mp4")
    if not out.exists():
        subprocess.run([
            "ffmpeg", "-y", "-loglevel", "error", "-i", str(video),
            "-c:v", "libx264", "-profile:v", "high", "-level", "4.1", "-pix_fmt", "yuv420p",
            "-b:v", "8M", "-maxrate", "10M", "-bufsize", "16M",
            "-r", "30", "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
            "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart", str(out),
        ], check=True)
    return out


def post_instagram(video, meta):
    video = instagram_copy(video)
    ig_id = os.environ["IG_USER_ID"]
    token, page = ig_page_token(ig_id, os.environ["IG_TOKEN"])
    log(f"Instagram using Page token: {page}")
    subprocess.run(["gh", "release", "upload", RELEASE_TAG, str(video), "--clobber"], check=True)
    public_url = f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/releases/download/{RELEASE_TAG}/{video.name}"
    direct_url = requests.head(public_url, allow_redirects=True, timeout=60).url
    log(f"Instagram fetching from: {public_url}")
    c = check(requests.post(f"{GRAPH}/{ig_id}/media", data={
        "media_type": "REELS",
        "video_url": direct_url,
        "caption": meta["caption"],
        "share_to_feed": "true",
        "access_token": token,
    }, timeout=120), "container")
    cid = c["id"]
    for _ in range(90):
        s = check(requests.get(f"{GRAPH}/{cid}", params={"fields": "status_code,status", "access_token": token}, timeout=60), "status")
        code = s.get("status_code")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram processing failed: {s}")
        log(f"Instagram processing: {code}")
        time.sleep(10)
    else:
        raise RuntimeError("Instagram processing timed out")
    p = check(requests.post(f"{GRAPH}/{ig_id}/media_publish", data={"creation_id": cid, "access_token": token}, timeout=60), "publish")
    return p["id"]


def run_check():
    ok = True
    try:
        yt_service()
        log("CHECK YouTube login: OK")
    except Exception as e:
        ok = False
        log(f"CHECK YouTube login: FAILED - {e}")
    try:
        r = check(requests.get(f"{GRAPH}/{os.environ['IG_USER_ID']}",
                               params={"fields": "username", "access_token": os.environ["IG_TOKEN"]}, timeout=60))
        log(f"CHECK Instagram: OK (@{r.get('username')})")
    except Exception as e:
        ok = False
        log(f"CHECK Instagram: FAILED - {e}")
    try:
        assets = release_assets()
    except Exception as e:
        assets = set()
        ok = False
        log(f"CHECK release '{RELEASE_TAG}': FAILED - {e}")
    for i in load_queue()["queue"]:
        if i.get("done"):
            continue
        found = i["file"] in assets
        ok = ok and found
        log(f"CHECK video: {i['file']} - {'found' if found else 'MISSING in release'}")
    log("CHECK result: " + ("ALL OK" if ok else "PROBLEMS FOUND"))
    return 0 if ok else 1


def main():
    if "--check" in sys.argv:
        return run_check()
    if "--cleanup" in sys.argv:
        return run_cleanup()

    q = load_queue()
    item = next((i for i in q["queue"] if not i.get("done")), None)
    if not item:
        log("Queue empty - nothing to post.")
        return 0
    video = download(item["file"])

    ok = True
    if not item.get("youtube_id"):
        try:
            vid, privacy = post_youtube(video, item["youtube"])
            item["youtube_id"] = vid
            save_queue(q)
            log(f"YouTube OK: {item['file']} -> https://youtube.com/shorts/{vid} ({privacy})")
        except Exception as e:
            ok = False
            log(f"YouTube FAILED: {item['file']}: {e}")
    if not item.get("instagram_id"):
        try:
            item["instagram_id"] = post_instagram(video, item["instagram"])
            save_queue(q)
            log(f"Instagram OK: {item['file']} -> media {item['instagram_id']}")
        except Exception as e:
            ok = False
            log(f"Instagram FAILED: {item['file']}: {e}")

    if ok:
        item["done"] = True
        item["posted_at"] = f"{datetime.datetime.utcnow():%Y-%m-%d %H:%M} UTC"
        save_queue(q)
        log(f"Done: {item['file']}")
        cleanup(item["file"])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
