import os
import re
import glob
import json
import time
import subprocess
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import boto3
from botocore.client import Config

# --- إعدادات APIShort (DramaWave) ---
APISHORT_BASE = "https://apishort.com"
APISHORT_KEY = os.environ["APISHORT_API_KEY"].strip()
HEADERS = {"X-API-Key": APISHORT_KEY}
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36"
}

# جلسة اتصال ذكية تعيد المحاولة تلقائياً 3 مرات عند بطء السيرفر
session = requests.Session()
retries = Retry(total=3, backoff_factor=3, status_forcelist=[429, 500, 502, 503, 504])
session.mount("https://", HTTPAdapter(max_retries=retries))

# --- إعدادات Cloudflare R2 ---
R2_ACCOUNT_ID = os.environ["R2_ACCOUNT_ID"].strip()
R2_ACCESS_KEY = os.environ["R2_ACCESS_KEY_ID"].strip()
R2_SECRET_KEY = os.environ["R2_SECRET_ACCESS_KEY"].strip()
R2_BUCKET = os.environ["R2_BUCKET_NAME"].strip()
R2_PUBLIC_URL = os.environ["R2_PUBLIC_URL"].strip().rstrip("/")

ALLOWED_LANGS = {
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

def make_folder_name(title, fallback_id):
    clean = re.sub(r"[^\w\s-]", "", title.lower()).strip()
    clean = re.sub(r"[-\s]+", "-", clean)
    return clean if clean else f"dramawave-{fallback_id}"

def upload_to_r2(local_path, r2_key, content_type):
    s3.upload_file(local_path, R2_BUCKET, r2_key, ExtraArgs={"ContentType": content_type})
    if os.path.exists(local_path):
        os.remove(local_path)
    return f"{R2_PUBLIC_URL}/{r2_key}"

def normalize_to_vtt(raw_bytes):
    text = raw_bytes.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
    text = re.sub(r"<[^>]+>", "", text)
    if not text.startswith("WEBVTT"):
        text = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", text)
        text = "WEBVTT\n\n" + text
    return text.encode("utf-8")

def import_dramawave(drama_id, lang="ar"):
    req_lang = str(lang).strip().lower()
    if req_lang not in ALLOWED_LANGS:
        raise Exception(f"اللغة {req_lang} غير مسموحة. استخدم فقط: ar, en, es, fr.")

    print(f"Fetching DramaWave drama={drama_id} with lang={req_lang} (Timeout: 90s + Auto-Retry)...")
    response = session.get(
        f"{APISHORT_BASE}/v1/dramawave/drama/{drama_id}",
        params={"lang": req_lang},
        headers=HEADERS,
        timeout=90
    )
    res = response.json()

    data = res.get("data") if isinstance(res.get("data"), dict) else res
    info = data.get("info") if isinstance(data.get("info"), dict) else data

    title = info.get("title") or info.get("name") or f"DramaWave {drama_id}"
    description = info.get("desc") or info.get("description") or info.get("intro") or f"Watch {title}."
    cover_url = info.get("cover") or info.get("thumbnail") or ""
    genres = info.get("tags") or info.get("genres") or []

    episodes_raw = (
        info.get("episode_list")
        or data.get("episode_list")
        or info.get("episodes")
        or data.get("episodes")
        or []
    )

    if len(episodes_raw) == 0:
        raise Exception(f"لم يتم العثور على حلقات للمسلسل {drama_id}. رد السيرفر: {json.dumps(res, ensure_ascii=False)[:400]}")

    folder_name = make_folder_name(title, drama_id)
    series_id = f"dramawave-{drama_id}"

    print(f"Title: {title} -> Folder: dramas/{folder_name}/ | Episodes: {len(episodes_raw)}")

    cover_r2_url = cover_url
    if cover_url:
        try:
            img_res = session.get(cover_url, headers=BROWSER_HEADERS, timeout=30)
            if img_res.status_code == 200 and len(img_res.content) > 1000:
                with open("cover.jpg", "wb") as f:
                    f.write(img_res.content)
                cover_r2_url = upload_to_r2("cover.jpg", f"dramas/{folder_name}/cover.jpg", "image/jpeg")
        except Exception as e:
            print(f"Cover upload failed: {e}")

    saved_episodes = []
    consecutive_locked = 0

    for idx, ep in enumerate(episodes_raw, start=1):
        ep_num = int(ep.get("index") or ep.get("episode") or idx)
        ep_title = ep.get("name") or ep.get("title") or f"Episode {ep_num}"
        stream_url = (
            ep.get("external_audio_h264_m3u8")
            or ep.get("m3u8_url")
            or ep.get("hls_url")
            or ep.get("video_url")
            or ep.get("play_url")
        )

        if not stream_url:
            print(f"Skipping episode {ep_num} (locked / no stream URL)")
            consecutive_locked += 1
            if consecutive_locked >= 5:
                print("Reached locked VIP episodes. Stopping scan...")
                break
            continue

        consecutive_locked = 0
        print(f"Downloading & uploading episode {ep_num}/{len(episodes_raw)}...")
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
            video_r2_url = upload_to_r2(local_mp4, f"dramas/{folder_name}/ep_{ep_num}.mp4", "video/mp4")
        except Exception as e:
            print(f"Failed video ep {ep_num}: {e}")
            continue

        saved_subs = []
        added_langs = set()
        raw_subs = ep.get("subtitle_list") or ep.get("subtitles") or []

        for sub in raw_subs:
            raw_lang = (sub.get("language") or sub.get("lang") or "").lower().split("-")[0]
            s_url = sub.get("subtitle") or sub.get("url") or sub.get("vtt")
            if not s_url or raw_lang not in ALLOWED_LANGS or raw_lang in added_langs:
                continue
            try:
                sub_bytes = session.get(s_url, headers=BROWSER_HEADERS, timeout=30).content
                local_vtt = f"ep_{ep_num}_{raw_lang}.vtt"
                with open(local_vtt, "wb") as f:
                    f.write(normalize_to_vtt(sub_bytes))
                sub_r2_url = upload_to_r2(local_vtt, f"dramas/{folder_name}/{local_vtt}", "text/vtt; charset=utf-8")
                saved_subs.append({
                    "language": raw_lang,
                    "label": ALLOWED_LANGS[raw_lang],
                    "url": sub_r2_url
                })
                added_langs.add(raw_lang)
            except Exception as sub_err:
                print(f"Subtitle error ({raw_lang}) ep {ep_num}: {sub_err}")

        for downloaded_vtt in glob.glob(f"ep_{ep_num}.*.vtt"):
            parts = downloaded_vtt.split(".")
            if len(parts) >= 3:
                raw_lang = parts[-2].lower().split("-")[0]
                if raw_lang in ALLOWED_LANGS and raw_lang not in added_langs:
                    clean_name = f"ep_{ep_num}_{raw_lang}.vtt"
                    os.rename(downloaded_vtt, clean_name)
                    sub_r2_url = upload_to_r2(clean_name, f"dramas/{folder_name}/{clean_name}", "text/vtt; charset=utf-8")
                    saved_subs.append({
                        "language": raw_lang,
                        "label": ALLOWED_LANGS[raw_lang],
                        "url": sub_r2_url
                    })
                    added_langs.add(raw_lang)
            if os.path.exists(downloaded_vtt):
                os.remove(downloaded_vtt)

        saved_episodes.append({
            "episode": ep_num,
            "title": ep_title,
            "videoUrl": video_r2_url,
            "subtitles": saved_subs
        })
        time.sleep(0.5)

    if len(saved_episodes) == 0:
        raise Exception("لم يتم تحميل أي حلقة بنجاح، تم إلغاء تحديث الكتالوج.")

    manifest = {
        "id": series_id,
        "folder": folder_name,
        "provider": "dramawave",
        "title": title,
        "description": description,
        "cover": cover_r2_url,
        "language": req_lang,
        "genres": genres,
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
        "provider": "dramawave",
        "title": title,
        "description": description,
        "cover": cover_r2_url,
        "genres": genres,
        "totalEpisodes": len(saved_episodes),
        "infoUrl": info_url
    })
    with open("catalog.json", "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=2)
    catalog_url = upload_to_r2("catalog.json", catalog_key, "application/json; charset=utf-8")

    print(f"Done! {len(saved_episodes)} episodes uploaded to dramas/{folder_name}/")
    print(f"Info URL: {info_url}")
    print(f"Catalog URL: {catalog_url}")

import_dramawave(os.environ["DRAMA_ID"].strip(), os.environ.get("LANG", "ar").strip())
