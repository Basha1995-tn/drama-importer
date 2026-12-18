import os
import re
import glob
import json
import time
import subprocess
import requests
import boto3
from botocore.client import Config

# --- إعدادات DramaAPI ---
API_BASE = "https://dramaapi.live"
API_KEY = os.environ["DRAMA_API_KEY"].strip()
HEADERS = {"X-API-Key": API_KEY}

# --- إعدادات Cloudflare R2 ---
R2_ACCOUNT_ID = os.environ["R2_ACCOUNT_ID"].strip()
R2_ACCESS_KEY = os.environ["R2_ACCESS_KEY_ID"].strip()
R2_SECRET_KEY = os.environ["R2_SECRET_ACCESS_KEY"].strip()
R2_BUCKET = os.environ["R2_BUCKET_NAME"].strip()
R2_PUBLIC_URL = os.environ["R2_PUBLIC_URL"].strip().rstrip("/")

# اللغات المسموحة للترجمة وأسماؤها النظيفة في المشغل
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
    """ضمان أن ملف الترجمة بصيغة WebVTT سليمة وبترميز UTF-8"""
    text = raw_bytes.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
    if not text.startswith("WEBVTT"):
        # تحويل التوقيت من صيغة SRT (00:00:01,500) إلى VTT (00:00:01.500)
        text = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", text)
        text = "WEBVTT\n\n" + text
    return text.encode("utf-8")

def fetch_metadata(provider, series_id):
    detail_res = requests.get(f"{API_BASE}/{provider}/api/v1/detail/{series_id}", headers=HEADERS, timeout=20).json()
    info = detail_res.get("data") if isinstance(detail_res.get("data"), dict) else detail_res

    title = info.get("title") or info.get("name") or ""
    description = info.get("description") or info.get("synopsis") or info.get("intro") or ""
    cover_url = info.get("cover") or info.get("thumbnail") or info.get("poster") or ""
    genres = info.get("genres") or info.get("tags") or []
    language = info.get("language") or "en"
    total_eps = info.get("totalEpisodes") or 0

    if not title or not cover_url:
        clean_keyword = series_id.split("-")[-1] if "-" in series_id else series_id
        try:
            search_res = requests.get(
                f"{API_BASE}/{provider}/api/v1/search?keyword={clean_keyword}&limit=20",
                headers=HEADERS,
                timeout=15
            ).json()
            for item in search_res.get("results", []):
                if item.get("id") == series_id:
                    title = title or item.get("title", "")
                    cover_url = cover_url or item.get("thumbnail", "")
                    genres = genres or item.get("genres", [])
                    total_eps = total_eps or item.get("totalEpisodes", 0)
                    break
        except Exception as e:
            print(f"ملاحظة أثناء البحث البديل: {e}")

    if not title:
        title = series_id.replace("-", " ").title()

    return {
        "title": title,
        "description": description,
        "cover_url": cover_url,
        "genres": genres,
        "language": language,
        "total_eps": total_eps
    }

def import_series(provider, series_id):
    print(f"جاري جلب تفاصيل المسلسل: {series_id} من {provider}...")
    meta = fetch_metadata(provider, series_id)
    print(f"العنوان المستخرج: {meta['title']}")

    # 1. تحميل ورفع صورة الغلاف
    cover_r2_url = ""
    if meta["cover_url"]:
        try:
            img_data = requests.get(meta["cover_url"], timeout=15).content
            with open("cover.jpg", "wb") as f:
                f.write(img_data)
            cover_r2_url = upload_to_r2("cover.jpg", f"dramas/{series_id}/cover.jpg", "image/jpeg")
        except Exception as e:
            print(f"تعذر رفع الغلاف: {e}")

    # 2. جلب قائمة الحلقات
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
        print(f"معالجة الحلقة {ep_num}...")
        try:
            play = requests.get(f"{API_BASE}/{provider}/api/v1/play/{series_id}/{ep_num}", headers=HEADERS, timeout=20).json()
        except Exception as req_err:
            print(f"خطأ اتصال في الحلقة {ep_num}: {req_err}")
            continue

        if not play.get("status") or not play.get("streamUrl"):
            print(f"تخطي الحلقة {ep_num} (مقفلة أو غير متاحة: {play.get('code')})")
            consecutive_locked += 1
            if consecutive_locked >= 5:
                print("تم الوصول إلى الحلقات المدفوعة (VIP). إيقاف الفحص وحفظ الحلقات المحملة...")
                break
            continue

        consecutive_locked = 0
        stream_url = play["streamUrl"]
        local_mp4 = f"ep_{ep_num}.mp4"

        try:
            # تحميل الفيديو + محاولة سحب أي ترجمات مدمجة إن وجدت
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
            print(f"فشل تحميل فيديو الحلقة {ep_num}: {e}")
            continue

        # 3. معالجة ورفع ملفات الترجمة (من API أولاً، ثم من ملفات yt-dlp المدمجة)
        saved_subs = []
        added_langs = set()

        for sub in play.get("subtitles", []):
            raw_lang = (sub.get("language") or "").lower().split("-")[0]
            if raw_lang not in ALLOWED_SUB_LANGS or raw_lang in added_langs:
                continue
            try:
                vtt_bytes = requests.get(sub["url"], timeout=15).content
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
                print(f"  ↳ تم رفع ترجمة [{ALLOWED_SUB_LANGS[raw_lang]}] للحلقة {ep_num}")
            except Exception as sub_err:
                print(f"  ↳ تخطي ترجمة {raw_lang} للحلقة {ep_num}: {sub_err}")

        # فحص أي ترجمات سحبها yt-dlp من البث نفسه إذا لم تكن موجودة في الـ API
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
                    print(f"  ↳ تم رفع ترجمة مدمجة [{ALLOWED_SUB_LANGS[raw_lang]}] للحلقة {ep_num}")
            if os.path.exists(downloaded_vtt):
                os.remove(downloaded_vtt)

        saved_episodes.append({
            "episode": ep_num,
            "title": ep_title,
            "videoUrl": video_r2_url,
            "subtitles": saved_subs
        })
        time.sleep(1)

    # 4. حفظ ورفع ملف البيانات النهائي info.json إلى R2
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
    print(f"✅ تم الانتهاء بنجاح! تم رفع {len(saved_episodes)} حلقة مع الترجمات. رابط الملف:\n{info_url}")

if __name__ == "__main__":
    import_series(os.environ["PROVIDER"].strip(), os.environ["SERIES_ID"].strip())
