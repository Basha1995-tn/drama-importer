import os
import re
import json
import time
import subprocess
import requests
import boto3
from botocore.client import Config

APISHORT_BASE = "https://apishort.com"
APISHORT_KEY = os.environ["APISHORT_API_KEY"].strip()
HEADERS = {"X-API-Key": APISHORT_KEY}
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36"
}

R2_ACCOUNT_ID = os.environ["R2_ACCOUNT_ID"].strip()
R2_ACCESS_KEY = os.environ["R2_ACCESS_KEY_ID"].strip()
R2_SECRET_KEY = os.environ["R2_SECRET_ACCESS_KEY"].strip()
R2_BUCKET = os.environ["R2_BUCKET_NAME"].strip()
R2_PUBLIC_URL = os.environ["R2_PUBLIC_URL"].strip().rstrip("/")

s3 = boto3.client(
    "s3",
    endpoint_url=f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
    aws_access_key_id=R2_ACCESS_KEY,
    aws_secret_access_key=R2_SECRET_KEY,
    config=Config(signature_version="s3v4"),
    region_name="auto",
)

def make_folder_name(title, fallback_id):
    clean = re.sub(r"[^\w\s-]", "", title.lower()).strip()
    clean = re.sub(r"[-\s]+", "-", clean)
    # Add the vid so two dramas never share the same folder
    return f"{clean}-{fallback_id}" if clean else f"stardust-{fallback_id}"

def upload_to_r2(local_path, r2_key, content_type):
    s3.upload_file(local_path, R2_BUCKET, r2_key, ExtraArgs={"ContentType": content_type})
    if os.path.exists(local_path):
        os.remove(local_path)
    return f"{R2_PUBLIC_URL}/{r2_key}"

def srt_to_vtt(raw_bytes):
    text = raw_bytes.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
    if not text.startswith("WEBVTT"):
        text = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", text)
        text = "WEBVTT\n\n" + text
    return text.encode("utf-8")

def import_stardust(vid, lang="en"):
    print(f"Fetching all episodes for StardustTV vid={vid}...")
    res = requests.get(
        f"{APISHORT_BASE}/v1/stardusttv/video/episodes",
        params={"vid": vid},
        headers=HEADERS,
        timeout=25
    )
    print(f"API status: {res.status_code}")
    if res.status_code != 200:
        print(f"API error: {res.text[:500]}")
        raise SystemExit(1)
    res = res.json()
    if isinstance(res.get("data"), dict):
        res = res["data"]

    title = res.get("name") or f"Stardust {vid}"
    folder_name = make_folder_name(title, vid)
    series_id = f"stardust-{vid}"

    cover_url = res.get("cover") or ""
    episodes_raw = res.get("episodes") or []
    if not episodes_raw:
        print(f"No episodes found for vid={vid}. API response: {str(res)[:500]}")
        raise SystemExit(1)
    first_intro = (
        res.get("intro")
        or res.get("description")
        or next((ep.get("intro") or ep.get("description") for ep in episodes_raw if (ep.get("intro") or ep.get("description"))), "")
        or f"Watch {title} — a short drama series with {len(episodes_raw)} episodes."
    )

    print(f"Series Title: {title}")
    print(f"R2 Folder Name: dramas/{folder_name}/")
    print(f"Description: {first_intro[:100]}...")

    cover_r2_url = cover_url
    if cover_url:
        try:
            img_res = requests.get(cover_url, headers=BROWSER_HEADERS, timeout=15)
            if img_res.status_code == 200 and len(img_res.content) > 1000:
                with open("cover.jpg", "wb") as f:
                    f.write(img_res.content)
                cover_r2_url = upload_to_r2("cover.jpg", f"dramas/{folder_name}/cover.jpg", "image/jpeg")
        except Exception as e:
            print(f"Cover upload failed: {e}")

    saved_episodes = []

    for idx, ep in enumerate(episodes_raw, start=1):
        try:
            ep_num = int(ep.get("episode") or idx)
        except (TypeError, ValueError):
            ep_num = idx
        ep_title = ep.get("name") or f"Episode {ep_num}"
        m3u8_url = ep.get("m3u8")
        sub_url = ep.get("subtitle")

        if not m3u8_url:
            continue

        print(f"Downloading & uploading episode {ep_num}/{len(episodes_raw)}...")
        local_mp4 = f"ep_{ep_num}.mp4"
        try:
            subprocess.run(
                ["yt-dlp", "-o", local_mp4, "--merge-output-format", "mp4",
                 "--user-agent", BROWSER_HEADERS["User-Agent"], m3u8_url],
                check=True
            )
            video_r2_url = upload_to_r2(local_mp4, f"dramas/{folder_name}/ep_{ep_num}.mp4", "video/mp4")
        except Exception as e:
            print(f"Failed video ep {ep_num}: {e}")
            continue

        saved_subs = []
        if sub_url:
            try:
                sub_bytes = requests.get(sub_url, headers=BROWSER_HEADERS, timeout=15).content
                local_vtt = f"ep_{ep_num}_{lang}.vtt"
                with open(local_vtt, "wb") as f:
                    f.write(srt_to_vtt(sub_bytes))
                sub_r2_url = upload_to_r2(local_vtt, f"dramas/{folder_name}/{local_vtt}", "text/vtt; charset=utf-8")
                saved_subs.append({"language": lang, "label": lang.upper(), "url": sub_r2_url})
            except Exception as sub_err:
                print(f"Subtitle error ep {ep_num}: {sub_err}")

        saved_episodes.append({
            "episode": ep_num,
            "title": ep_title,
            "description": ep.get("intro", ""),
            "videoUrl": video_r2_url,
            "subtitles": saved_subs
        })
        time.sleep(0.5)

    manifest = {
        "id": series_id,
        "folder": folder_name,
        "provider": "stardusttv",
        "title": title,
        "description": first_intro,
        "cover": cover_r2_url,
        "language": lang,
        "genres": [],
        "totalEpisodes": len(saved_episodes),
        "episodes": saved_episodes
    }
    with open("info.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    info_url = upload_to_r2("info.json", f"dramas/{folder_name}/info.json", "application/json; charset=utf-8")

    catalog_key = "dramas/catalog.json"
    try:
        existing = s3.get_object(Bucket=R2_BUCKET, Key=catalog_key)
        catalog = json.loads(existing["Body"].read().decode("utf-8"))
    except Exception:
        catalog = []

    catalog = [item for item in catalog if item.get("id") != series_id]
    catalog.insert(0, {
        "id": series_id,
        "folder": folder_name,
        "provider": "stardusttv",
        "title": title,
        "description": first_intro,
        "cover": cover_r2_url,
        "genres": [],
        "totalEpisodes": len(saved_episodes),
        "infoUrl": info_url
    })
    with open("catalog.json", "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=2)
    catalog_url = upload_to_r2("catalog.json", catalog_key, "application/json; charset=utf-8")

    print(f"Done! {len(saved_episodes)} episodes uploaded to dramas/{folder_name}/")
    print(f"Info URL: {info_url}")
    print(f"Catalog URL: {catalog_url}")



if __name__ == "__main__":
    vid = os.environ.get("VID", "").strip()
    if not vid:
        print("Error: VID is not set")
        raise SystemExit(1)
    import_stardust(vid, (os.environ.get("SUB_LANG") or "en").strip())
