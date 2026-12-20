import os
import re
import glob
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

# اللغات المسموحة فقط (تمت إزالة الإندونيسية نهائياً)
LANG_MAP = {
    "12": ("ar", "العربية"),
    "1": ("en", "English"),
    "5": ("es", "Español"),
    "11": ("fr", "Français"),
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
    return clean if clean else f"flickreels-{fallback_id}"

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

def extract_real_title(data, episodes_raw, playlet_id):
    for key in ["title", "name", "playlet_title", "playlet_name", "drama_title", "book_name"]:
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()

    if episodes_raw:
        first_ep = episodes_raw[0].get("chapter_title", "")
        cleaned = re.sub(r"[-_\s]*(EP\.?|Episode|الحلقة)\s*\d+$", "", first_ep, flags=re.IGNORECASE).strip()
        if cleaned and not re.match(r"^(EP\.?|Episode|الحلقة)\s*\d+$", cleaned, flags=re.IGNORECASE):
            return cleaned

    return f"FlickReels {playlet_id}"

def import_flickreels(playlet_id, lang_code="12"):
    requested_lang = str(lang_code).strip()
    if requested_lang not in LANG_MAP:
        raise Exception(f"اللغة رقم {requested_lang} غير مسموحة. استخدم فقط: 12 (عربي)، 1 (إنجليزي)، 5 (إسباني)، أو 11 (فرنسي).")

    sub_lang, sub_label = LANG_MAP[requested_lang]
    print(f"Fetching FlickReels batchload for id={playlet_id} | Language: {sub_label} ({requested_lang})...")

    res = requests.get(
        f"{APISHORT_BASE}/v1/flickreels/batchload/{playlet_id}",
        params={"lang": requested_lang, "language_id": requested_lang},
        headers=HEADERS,
        timeout=25
    ).json()

    data = res.get("data") if isinstance(res.get("data"), dict) else {}
    episodes_raw = data.get("list") or []

    if len(episodes_raw) == 0:
        raise Exception(
            f"لم يتم العثور على حلقات للمسلسل {playlet_id} بلغة {sub_label}. "
            f"تأكد من رقم playlet_id الصحيح. رد السيرفر: {json.dumps(res, ensure_ascii=False)[:400]}"
        )

    title = extract_real_title(data, episodes_raw, playlet_id)
    description = (
        data.get("introduce")
        or data.get("description")
        or data.get("intro")
        or f"شاهد مسلسل {title} مترجماً بالكامل."
    )
    cover_url = data.get("cover") or data.get("vertical_cover") or ""
    folder_name = make_folder_name(title, playlet_id)
    series_id = f"flickreels-{playlet_id}"

    print(f"Title: {title} -> Folder: dramas/{folder_name}/")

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
        ep_num = int(ep.get("chapter_num") or idx)
        ep_title = ep.get("chapter_title") or f"الحلقة {ep_num}"
        stream_url = ep.get("hls_url") or ep.get("m3u8") or ep.get("video_url")

        if not stream_url:
            print(f"Skipping episode {ep_num} (locked / no hls_url)")
            continue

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
        for downloaded_vtt in glob.glob(f"ep_{ep_num}.*.vtt"):
            parts = downloaded_vtt.split(".")
            if len(parts) >= 3:
                raw_lang = parts[-2].lower().split("-")[0]
                if raw_lang in ["ar", "en", "es", "fr"]:
                    clean_name = f"ep_{ep_num}_{raw_lang}.vtt"
                    os.rename(downloaded_vtt, clean_name)
                    sub_r2_url = upload_to_r2(clean_name, f"dramas/{folder_name}/{clean_name}", "text/vtt; charset=utf-8")
                    saved_subs.append({"language": raw_lang, "label": sub_label, "url": sub_r2_url})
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
        "provider": "flickreels",
        "title": title,
        "description": description,
        "cover": cover_r2_url,
        "language": sub_lang,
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
        "provider": "flickreels",
        "title": title,
        "description": description,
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

import_flickreels(os.environ["PLAYLET_ID"].strip(), os.environ.get("LANG_CODE", "12").strip())
