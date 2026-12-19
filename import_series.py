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
HEADERS = {"X-API-Key": os.environ["DRAMA_API_KEY"].strip()}
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36"
}

R2_ACCOUNT_ID = os.environ["R2_ACCOUNT_ID"].strip()
R2_ACCESS_KEY = os.environ["R2_ACCESS_KEY_ID"].strip()
R2_SECRET_KEY = os.environ["R2_SECRET_ACCESS_KEY"].strip()
R2_BUCKET = os.environ["R2_BUCKET_NAME"].strip()
R2_PUBLIC_URL = os.environ["R2_PUBLIC_URL"].strip().rstrip("/")

ALLOWED_SUB_LANGS = {"ar": "العربية", "en": "English", "es": "Español", "fr": "Français"}

s3 = boto3.client(
    "s3",
    endpoint_url=f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
    aws_access_key_id=R2_ACCESS_KEY,
    aws_secret_access_key=R2_SECRET_KEY,
    config=Config(signature_version="s3v4"),
    region_name="auto",
)

def make_folder_name(title, fallback_id):
    """تحويل عنوان المسلسل إلى اسم مجلد نظيف وآمن للروابط في R2"""
    clean = re.sub(r"[^\w\s-]", "", title.lower()).strip()
    clean = re.sub(r"[-\s]+", "-", clean)
    return clean if clean else fallback_id

def upload_to_r2(local_path, r2_key, content_type):
    s3.upload_file(local_path, R2_BUCKET, r2_key, ExtraArgs={"ContentType": content_type})
    if os.path.exists(local_path):
        os.remove(local_path)
    return f"{R2_PUBLIC_URL}/{r2_key}"

def normalize_to_vtt(raw_bytes):
    text = raw_bytes.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
    # إزالة جميع وسوم التنسيق والألوان مثل <c.f81c> و </c.f81c> و <i> و <font>
    text = re.sub(r"<[^>]+>", "", text)
    if not text.startswith("WEBVTT"):
        text = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", text)
        text = "WEBVTT\n\n" + text
    return text.encode("utf-8")

def fetch_metadata(provider, series_id):
    detail_res = requests.get(f"{API_BASE}/{provider}/api/v1/detail/{series_id}", headers=HEADERS, timeout=20).json()
    info = detail_res.get("drama") or detail_res.get("data") or detail_res.get("series") or detail_res
    return {
        "title": info.get("title") or info.get("name") or series_id.replace("-", " ").title(),
        "description": info.get("description") or info.get("synopsis") or info.get("intro") or "",
        "cover_url": info.get("cover") or info.get("thumbnail") or info.get("poster") or "",
        "genres": info.get("genres") or info.get("tags") or [],
        "language": info.get("language") or "en",
        "total_eps": info.get("totalEpisodes") or 0,
    }

def download_and_upload_cover(cover_url, folder_name):
    if not cover_url:
        return ""
    candidates = [cover_url]
    if "~tplv-" not in cover_url:
        candidates.append(cover_url + "~tplv-vod-rs:651:868.webp")
    for candidate in candidates:
        try:
            res = requests.get(candidate, headers=BROWSER_HEADERS, timeout=15)
            ctype = res.headers.get("Content-Type", "")
            if res.status_code == 200 and len(res.content) > 1000 and "text/html" not in ctype:
                ext = "webp" if ".webp" in candidate else "jpg"
                mime = "image/webp" if ext == "webp" else "image/jpeg"
                local_file = f"cover.{ext}"
                with open(local_file, "wb") as f:
                    f.write(res.content)
                uploaded = upload_to_r2(local_file, f"dramas/{folder_name}/{local_file}", mime)
                print(f"Cover uploaded: {uploaded}")
                return uploaded
        except Exception as e:
            print(f"Cover attempt failed ({candidate}): {e}")
    return candidates[-1]

def import_series(provider, series_id):
    print(f"Importing {series_id} from {provider}...")
    meta = fetch_metadata(provider, series_id)
    folder_name = make_folder_name(meta["title"], series_id)
    print(f"Title: {meta['title']} -> Folder: dramas/{folder_name}/")

    cover_r2_url = download_and_upload_cover(meta["cover_url"], folder_name)

    ep_res = requests.get(f"{API_BASE}/{provider}/api/v1/episodes/{series_id}?limit=500", headers=HEADERS, timeout=20).json()
    episodes_list = ep_res.get("episodes") or ep_res.get("data") or []
    episode_numbers = []
    if isinstance(episodes_list, list) and len(episodes_list) > 0:
        for idx, item in enumerate(episodes_list, start=1):
            if isinstance(item, dict):
                num = item.get("episode") or item.get("ep") or item.get("number") or idx
                episode_numbers.append((int(num), item.get("title") or f"Episode {num}"))
            elif str(item).isdigit():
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
            print(f"Connection error on ep {ep_num}: {req_err}")
            continue

        play_data = play_res.get("data") if isinstance(play_res.get("data"), dict) else play_res
        stream_url = play_data.get("streamUrl") or play_res.get("streamUrl")
        if not play_res.get("status") or not stream_url:
            print(f"Skipping ep {ep_num} (code: {play_res.get('code')})")
            consecutive_locked += 1
            if consecutive_locked >= 5:
                print("Reached locked VIP episodes. Stopping...")
                break
            continue

        consecutive_locked = 0
        local_mp4 = f"ep_{ep_num}.mp4"
        try:
            subprocess.run(
                ["yt-dlp", "-o", local_mp4, "--merge-output-format", "mp4", "--write-subs", "--sub-langs", "ar,en,es,fr", "--convert-subs", "vtt", stream_url],
                check=True
            )
            video_r2_url = upload_to_r2(local_mp4, f"dramas/{folder_name}/ep_{ep_num}.mp4", "video/mp4")
        except Exception as e:
            print(f"Failed ep {ep_num}: {e}")
            continue

        saved_subs = []
        added_langs = set()
        for sub in (play_data.get("subtitles") or play_res.get("subtitles") or []):
            raw_lang = (sub.get("language") or sub.get("lang") or "").lower().split("-")[0]
            sub_url = sub.get("url")
            if not sub_url or raw_lang not in ALLOWED_SUB_LANGS or raw_lang in added_langs:
                continue
            try:
                vtt_bytes = requests.get(sub_url, headers=BROWSER_HEADERS, timeout=15).content
                local_vtt = f"ep_{ep_num}_{raw_lang}.vtt"
                with open(local_vtt, "wb") as f:
                    f.write(normalize_to_vtt(vtt_bytes))
                sub_r2_url = upload_to_r2(local_vtt, f"dramas/{folder_name}/{local_vtt}", "text/vtt; charset=utf-8")
                saved_subs.append({"language": raw_lang, "label": ALLOWED_SUB_LANGS[raw_lang], "url": sub_r2_url})
                added_langs.add(raw_lang)
            except Exception as sub_err:
                print(f"Sub error ({raw_lang}): {sub_err}")

        for downloaded_vtt in glob.glob(f"ep_{ep_num}.*.vtt"):
            parts = downloaded_vtt.split(".")
            if len(parts) >= 3:
                raw_lang = parts[-2].lower().split("-")[0]
                if raw_lang in ALLOWED_SUB_LANGS and raw_lang not in added_langs:
                    clean_name = f"ep_{ep_num}_{raw_lang}.vtt"
                    os.rename(downloaded_vtt, clean_name)
                    sub_r2_url = upload_to_r2(clean_name, f"dramas/{folder_name}/{clean_name}", "text/vtt; charset=utf-8")
                    saved_subs.append({"language": raw_lang, "label": ALLOWED_SUB_LANGS[raw_lang], "url": sub_r2_url})
                    added_langs.add(raw_lang)
            if os.path.exists(downloaded_vtt):
                os.remove(downloaded_vtt)

        saved_episodes.append({"episode": ep_num, "title": ep_title, "videoUrl": video_r2_url, "subtitles": saved_subs})
        time.sleep(1)

    manifest = {
        "id": series_id,
        "folder": folder_name,
        "provider": provider,
        "title": meta["title"],
        "description": meta["description"],
        "cover": cover_r2_url,
        "language": meta["language"],
        "genres": meta["genres"],
        "totalEpisodes": len(saved_episodes),
        "episodes": saved_episodes,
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
        "provider": provider,
        "title": meta["title"],
        "description": meta["description"],
        "cover": cover_r2_url,
        "genres": meta["genres"],
        "totalEpisodes": len(saved_episodes),
        "infoUrl": info_url,
    })
    with open("catalog.json", "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=2)
    catalog_url = upload_to_r2("catalog.json", catalog_key, "application/json; charset=utf-8")
    print(f"Success! {len(saved_episodes)} episodes uploaded to dramas/{folder_name}/")
    print(f"Info: {info_url} | Catalog: {catalog_url}")

import_series(os.environ["PROVIDER"].strip(), os.environ["SERIES_ID"].strip())
