import os
import re
import glob
import json
import time
import subprocess
import requests
import boto3
from botocore.client import Config

API_BASE = "https://dramaapi.live"
API_KEY = os.environ["DRAMA_API_KEY"].strip()
HEADERS = {"X-API-Key": API_KEY}

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
}

R2_ACCOUNT_ID = os.environ["R2_ACCOUNT_ID"].strip()
R2_ACCESS_KEY = os.environ["R2_ACCESS_KEY_ID"].strip()
R2_SECRET_KEY = os.environ["R2_SECRET_ACCESS_KEY"].strip()
R2_BUCKET = os.environ["R2_BUCKET_NAME"].strip()
R2_PUBLIC_URL = os.environ["R2_PUBLIC_URL"].strip().rstrip("/")

ALLOWED_SUB_LANGS = {
    "ar": "العربية",
    "en": "English",
    "es": "Español",
    "fr": "Français",
}

s3 = boto3.client(
    "s3",
    endpoint_url=f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
    aws_access_key_id=R2_ACCESS_KEY,
    aws_secret_access_key=R2_SECRET_KEY,
    config=Config(signature_version="s3v4"),
    region_name="auto",
)

def upload_to_r2(local_path, r2_key, content_type):
    s3.upload_file(
        local_path,
        R2_BUCKET,
        r2_key,
        ExtraArgs={"ContentType": content_type}
    )
    if os.path.exists(local_path):
        os.remove(local_path)
    return f"{R2_PUBLIC_URL}/{r2_key}"

def normalize_to_vtt(raw_bytes):
    text = raw_bytes.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
    if not text.startswith("WEBVTT"):
        text = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", text)
        text = "WEBVTT\n\n" + text
    return text.encode("utf-8")

def fetch_metadata(provider, series_id):
    detail_url = f"{API_BASE}/{provider}/api/v1/detail/{series_id}"
    detail_res = requests.get(detail_url, headers=HEADERS, timeout=20).json()

    info = (
        detail_res.get("drama")
        or detail_res.get("data")
        or detail_res.get("series")
        or detail_res
    )

    title = info.get("title") or info.get("name") or series_id.replace("-", " ").title()
    description = (
        info.get("description")
        or info.get("synopsis")
        or info.get("intro")
        or info.get("summary")
        or ""
    )
    cover_url = info.get("cover") or info.get("thumbnail") or info.get("poster") or info.get("coverUrl") or ""
    genres = info.get("genres") or info.get("tags") or []
    language = info.get("language") or "en"
    total_eps = info.get("totalEpisodes") or 0

    print(f"Title: {title}")
    print(f"Cover URL: {cover_url}")
    print(f"Description: {description[:100]}...")

    return {
        "title": title,
        "description": description,
        "cover_url": cover_url,
        "genres": genres,
        "language": language,
        "total_eps": total_eps
    }

def import_series(provider, series_id):
    print(f"Fetching details for {series_id} from {provider}...")
    meta = fetch_metadata(provider, series_id)

    cover_r2_url = meta["cover_url"]
    if meta["cover_url"]:
        try:
            img_res = requests.get(meta["cover_url"], headers=BROWSER_HEADERS, timeout=15)
            img_res.raise_for_status()
            ctype = img_res.headers.get("Content-Type", "")
            if len(img_res.content) > 1000 and "text/html" not in ctype:
                with open("cover.jpg", "wb") as f:
                    f.write(img_res.content)
                cover_r2_url = upload_to_r2("cover.jpg", f"dramas/{series_id}/cover.jpg", "image/jpeg")
                print(f"Cover uploaded successfully: {cover_r2_url}")
            else:
                print("Cover blocked or invalid, keeping original URL.")
        except Exception as e:
            print(f"Cover upload failed, keeping original URL: {e}")

    ep_res = requests.get(f"{API_BASE}/{provider}/api/v1/episodes/{series_id}?limit=500", headers=HEADERS, timeout=20).json()
    episodes_list = ep_res.get("episodes") or ep_res.get("data") or []

    episode_numbers = []
    if isinstance(episodes_list, list) and len(episodes_list) > 0:
        for idx, item in enumerate(episodes_list, start=1):
            if isinstance(item, dict):
                num = item.get("episode") or item.get("ep") or item.get("number") or item.get("index") or idx
                ep_title = item.get("title") or f"Episode {num}"
                episode_numbers.append((int(num), ep_title))
            elif isinstance(item, (int, str)) and str(item).isdigit():
                episode_numbers.append((int(item), f"Episode {item}"))
    else:
        total = int(meta["total_eps"] or ep_res.get("totalEpisodes") or 100)
        episode_numbers = [(i, f"Episode {i}") for i in range(1, total + 1)]

    saved_episodes = []
    consecutive_locked = 0

    for ep_num, ep_title in episode_numbers:
        print(f"Processing episode {ep_num}...")
        try:
            play_res = requests.get(f"{API_BASE}/{provider}/api/v1/play/{series_id}/{ep_num}", headers=HEADERS, timeout=20).json()
        except Exception as req_err:
            print(f"Connection error on episode {ep_num}: {req_err}")
            continue

        play_data = play_res.get("data") if isinstance(play_res.get("data"), dict) else play_res
        stream_url = play_data.get("streamUrl") or play_res.get("streamUrl")

        if not play_res.get("status") or not stream_url:
            print(f"Skipping episode {ep_num} (locked/unavailable: {play_res.get('code')})")
            consecutive_locked += 1
            if consecutive_locked >= 5:
                print("Reached VIP locked episodes. Stopping scan and saving downloaded episodes...")
                break
            continue

        consecutive_locked = 0
        local_mp4 = f"ep_{ep_num}.mp4"

        try:
            subprocess.run(
                [
                    "yt-dlp",
                    "-o", local_mp4,
                    "--merge-output-format", "mp4",
                    "--write-subs", "--sub-langs", "ar,en,es,fr", "--convert-subs", "vtt",
                    stream_url
                ],
                check=True
            )
            video_r2_url = upload_to_r2(local_mp4, f"dramas/{series_id}/ep_{ep_num}.mp4", "video/mp4")
        except Exception as e:
            print(f"Video download failed on episode {ep_num}: {e}")
            continue

        saved_subs = []
        added_langs = set()
        raw_subtitles = play_data.get("subtitles") or play_res.get("subtitles") or []

        for sub in raw_subtitles:
            raw_lang = (sub.get("language") or sub.get("lang") or "").lower().split("-")[0]
            sub_url = sub.get("url")
            if not sub_url or raw_lang not in ALLOWED_SUB_LANGS or raw_lang in added_langs:
                continue
            try:
                vtt_bytes = requests.get(sub_url, headers=BROWSER_HEADERS, timeout=15).content
                clean_vtt = normalize_to_vtt(vtt_bytes)
                local_vtt = f"ep_{ep_num}_{raw_lang}.vtt"
                with open(local_vtt, "wb") as f:
                    f.write(clean_vtt)
                sub_r2_url = upload_to_r2(local_vtt, f"dramas/{series_id}/{local_vtt}", "text/vtt; charset=utf-8")
                saved_subs.append({
                    "language": raw_lang,
                    "label": ALLOWED_SUB_LANGS[raw_lang],
                    "url": sub_r2_url
                })
                added_langs.add(raw_lang)
                print(f"  -> Uploaded [{ALLOWED_SUB_LANGS[raw_lang]}] subtitle for ep {ep_num}")
            except Exception as sub_err:
                print(f"  -> Skipped {raw_lang} subtitle for ep {ep_num}: {sub_err}")

        for downloaded_vtt in glob.glob(f"ep_{ep_num}.*.vtt"):
            parts = downloaded_vtt.split(".")
            if len(parts) >= 3:
                raw_lang = parts[-2].lower().split("-")[0]
                if raw_lang in ALLOWED_SUB_LANGS and raw_lang not in added_langs:
                    clean_name = f"ep_{ep_num}_{raw_lang}.vtt"
                    os.rename(downloaded_vtt, clean_name)
                    sub_r2_url = upload_to_r2(clean_name, f"dramas/{series_id}/{clean_name}", "text/vtt; charset=utf-8")
                    saved_subs.append({
                        "language": raw_lang,
                        "label": ALLOWED_SUB_LANGS[raw_lang],
                        "url": sub_r2_url
                    })
                    added_langs.add(raw_lang)
                    print(f"  -> Uploaded embedded [{ALLOWED_SUB_LANGS[raw_lang]}] subtitle for ep {ep_num}")
            if os.path.exists(downloaded_vtt):
                os.remove(downloaded_vtt)

        saved_episodes.append({
            "episode": ep_num,
            "title": ep_title,
            "videoUrl": video_r2_url,
            "subtitles": saved_subs
        })
        time.sleep(1)

    manifest = {
        "id": series_id,
        "provider": provider,
        "title": meta["title"],
        "description": meta["description"],
        "cover": cover_r2_url,
        "language": meta["language"],
        "genres": meta["genres"],
        "totalEpisodes": len(saved_episodes),
        "episodes": saved_episodes
    }
    with open("info.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    info_url = upload_to_r2("info.json", f"dramas/{series_id}/info.json", "application/json; charset=utf-8")

    catalog_key = "dramas/catalog.json"
    catalog = []
    try:
        existing = s3.get_object(Bucket=R2_BUCKET, Key=catalog_key)
        catalog = json.loads(existing["Body"].read().decode("utf-8"))
    except Exception:
        catalog = []

    catalog = [item for item in catalog if item.get("id") != series_id]
    catalog.insert(0, {
        "id": series_id,
        "provider": provider,
        "title": meta["title"],
        "description": meta["description"],
        "cover": cover_r2_url,
        "genres": meta["genres"],
        "totalEpisodes": len(saved_episodes),
        "infoUrl": info_url
    })

    with open("catalog.json", "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=2)

    catalog_url = upload_to_r2("catalog.json", catalog_key, "application/json; charset=utf-8")

    print(f"Done! Uploaded {len(saved_episodes)} episodes.")
    print(f"Info URL: {info_url}")
    print(f"Catalog URL: {catalog_url}")


if __name__ == "__main__":
    import_series(os.environ["PROVIDER"].strip(), os.environ["SERIES_ID"].strip())
