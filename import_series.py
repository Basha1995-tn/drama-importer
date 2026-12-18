import os
import json
import time
import subprocess
import requests
import boto3
from botocore.client import Config

# --- إعدادات DramaAPI ---
API_BASE = "https://dramaapi.live"
API_KEY = os.environ["DRAMA_API_KEY"]
HEADERS = {"X-API-Key": API_KEY}

# --- إعدادات Cloudflare R2 ---
R2_ACCOUNT_ID = os.environ["R2_ACCOUNT_ID"]
R2_ACCESS_KEY = os.environ["R2_ACCESS_KEY_ID"]
R2_SECRET_KEY = os.environ["R2_SECRET_ACCESS_KEY"]
R2_BUCKET = os.environ["R2_BUCKET_NAME"]
R2_PUBLIC_URL = os.environ["R2_PUBLIC_URL"].rstrip("/")  # مثال: https://yoursite.com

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
    os.remove(local_path)  # حذف الملف المؤقت فوراً
    return f"{R2_PUBLIC_URL}/{r2_key}"

def import_series(provider, series_id):
    print(f"جاري جلب تفاصيل المسلسل: {series_id} من {provider}...")
    detail = requests.get(f"{API_BASE}/{provider}/api/v1/detail/{series_id}", headers=HEADERS).json()
    if not detail.get("status"):
        raise Exception(f"فشل جلب التفاصيل: {detail}")

    # 1. تحميل ورفع صورة الغلاف
    cover_r2_url = ""
    if detail.get("cover"):
        img_data = requests.get(detail["cover"]).content
        with open("cover.jpg", "wb") as f:
            f.write(img_data)
        cover_r2_url = upload_to_r2("cover.jpg", f"dramas/{series_id}/cover.jpg", "image/jpeg")

    # 2. جلب قائمة الحلقات
    ep_res = requests.get(f"{API_BASE}/{provider}/api/v1/episodes/{series_id}?limit=500", headers=HEADERS).json()
    episodes_list = ep_res.get("episodes", [])
    saved_episodes = []

    for item in episodes_list:
        ep_num = item["episode"]
        print(f"معالجة الحلقة {ep_num}...")
        play = requests.get(f"{API_BASE}/{provider}/api/v1/play/{series_id}/{ep_num}", headers=HEADERS).json()

        if not play.get("status"):
            print(f"تخطي الحلقة {ep_num} (مقفلة أو غير متاحة: {play.get('code')})")
            continue

        stream_url = play["streamUrl"]
        local_mp4 = f"ep_{ep_num}.mp4"

        # تحميل ودمج HLS أو MP4 إلى ملف MP4 نظيف عبر yt-dlp
        subprocess.run(
            ["yt-dlp", "-o", local_mp4, "--merge-output-format", "mp4", stream_url],
            check=True
        )
        video_r2_url = upload_to_r2(local_mp4, f"dramas/{series_id}/ep_{ep_num}.mp4", "video/mp4")

        # تحميل ورفع ملفات الترجمة (.vtt)
        saved_subs = []
        for sub in play.get("subtitles", []):
            lang = sub["language"]
            vtt_content = requests.get(sub["url"]).content
            local_vtt = f"ep_{ep_num}_{lang}.vtt"
            with open(local_vtt, "wb") as f:
                f.write(vtt_content)
            sub_r2_url = upload_to_r2(local_vtt, f"dramas/{series_id}/{local_vtt}", "text/vtt")
            saved_subs.append({"language": lang, "label": sub["label"], "url": sub_r2_url})

        saved_episodes.append({
            "episode": ep_num,
            "title": item.get("title", f"Episode {ep_num}"),
            "videoUrl": video_r2_url,
            "subtitles": saved_subs
        })
        time.sleep(1.5)  # مهلة بسيطة لتجنب ضغط الطلبات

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
    print(f"تم الانتهاء بنجاح! رابط ملف المسلسل في R2:\n{info_url}")

if __name__ == "__main__":
    import_series(os.environ["PROVIDER"], os.environ["SERIES_ID"])
