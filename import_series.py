import os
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

def import_series(provider, series_id):
    print(f"جاري جلب تفاصيل المسلسل: {series_id} من {provider}...")
    detail = requests.get(f"{API_BASE}/{provider}/api/v1/detail/{series_id}", headers=HEADERS).json()
    if not detail.get("status"):
        raise Exception(f"فشل جلب التفاصيل: {detail}")

    # 1. تحميل ورفع صورة الغلاف
    cover_r2_url = ""
    cover_url = detail.get("cover") or detail.get("thumbnail")
    if cover_url:
        img_data = requests.get(cover_url).content
        with open("cover.jpg", "wb") as f:
            f.write(img_data)
        cover_r2_url = upload_to_r2("cover.jpg", f"dramas/{series_id}/cover.jpg", "image/jpeg")

    # 2. جلب قائمة الحلقات بمرونة
    ep_res = requests.get(f"{API_BASE}/{provider}/api/v1/episodes/{series_id}?limit=500", headers=HEADERS).json()
    episodes_list = ep_res.get("episodes") or ep_res.get("data") or []
    
    # استخراج أرقام الحلقات مهما كان شكل البيانات
    episode_numbers = []
    if isinstance(episodes_list, list) and len(episodes_list) > 0:
        for idx, item in enumerate(episodes_list, start=1):
            if isinstance(item, dict):
                num = item.get("episode") or item.get("ep") or item.get("number") or item.get("index") or idx
                title = item.get("title") or f"Episode {num}"
                episode_numbers.append((int(num), title))
            elif isinstance(item, (int, str)) and str(item).isdigit():
                episode_numbers.append((int(item), f"Episode {item}"))
    else:
        # بديل تلقائي: الاعتماد على إجمالي الحلقات من صفحة التفاصيل
        total = int(detail.get("totalEpisodes") or ep_res.get("totalEpisodes") or 0)
        episode_numbers = [(i, f"Episode {i}") for i in range(1, total + 1)]

    print(f"تم العثور على {len(episode_numbers)} حلقة. جاري بدء المعالجة...")
    saved_episodes = []

    for ep_num, ep_title in episode_numbers:
        print(f"معالجة الحلقة {ep_num}...")
        play = requests.get(f"{API_BASE}/{provider}/api/v1/play/{series_id}/{ep_num}", headers=HEADERS).json()

        if not play.get("status") or not play.get("streamUrl"):
            print(f"تخطي الحلقة {ep_num} (مقفلة أو غير متاحة: {play.get('code')})")
            continue

        stream_url = play["streamUrl"]
        local_mp4 = f"ep_{ep_num}.mp4"

        try:
            subprocess.run(
                ["yt-dlp", "-o", local_mp4, "--merge-output-format", "mp4", stream_url],
                check=True
            )
            video_r2_url = upload_to_r2(local_mp4, f"dramas/{series_id}/ep_{ep_num}.mp4", "video/mp4")
        except Exception as e:
            print(f"فشل تحميل فيديو الحلقة {ep_num}: {e}")
            continue

        # تحميل ورفع ملفات الترجمة (.vtt)
        saved_subs = []
        for sub in play.get("subtitles", []):
            try:
                lang = sub["language"]
                vtt_content = requests.get(sub["url"]).content
                local_vtt = f"ep_{ep_num}_{lang}.vtt"
                with open(local_vtt, "wb") as f:
                    f.write(vtt_content)
                sub_r2_url = upload_to_r2(local_vtt, f"dramas/{series_id}/{local_vtt}", "text/vtt")
                saved_subs.append({"language": lang, "label": sub.get("label", lang), "url": sub_r2_url})
            except Exception as sub_err:
                print(f"تخطي ترجمة {sub.get('language')} للحلقة {ep_num}: {sub_err}")

        saved_episodes.append({
            "episode": ep_num,
            "title": ep_title,
            "videoUrl": video_r2_url,
            "subtitles": saved_subs
        })
        time.sleep(1.5)

    # 3. حفظ ورفع ملف البيانات النهائي info.json إلى R2
    manifest = {
        "id": series_id,
        "provider": provider,
        "title": detail.get("title"),
        "description": detail.get("description"),
        "cover": cover_r2_url,
        "genres": detail.get("genres", []),
        "totalEpisodes": len(saved_episodes),
        "episodes": saved_episodes
    }
    with open("info.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    info_url = upload_to_r2("info.json", f"dramas/{series_id}/info.json", "application/json")
    print(f"تم الانتهاء بنجاح! تم رفع {len(saved_episodes)} حلقة. رابط الملف:\n{info_url}")

if __name__ == "__main__":
    import_series(os.environ["PROVIDER"], os.environ["SERIES_ID"])
