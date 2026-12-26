import os, re, json, time, subprocess, requests, boto3
from botocore.client import Config

BASE = "https://apishort.com"
HEADERS = {
    "X-API-Key": os.environ["APISHORT_API_KEY"].strip(),
    "Accept": "application/json, text/plain, */*",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}

R2_BUCKET = os.environ["R2_BUCKET_NAME"].strip()
R2_URL = os.environ["R2_PUBLIC_URL"].strip().rstrip("/")
LANGS = {"ar": "العربية", "en": "English", "es": "Español", "fr": "Français"}

s3 = boto3.client(
    "s3",
    endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID'].strip()}.r2.cloudflarestorage.com",
    aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"].strip(),
    aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"].strip(),
    config=Config(signature_version="s3v4"),
    region_name="auto"
)

def slugify(text, fallback):
    s = re.sub(r"[-\s]+", "-", re.sub(r"[^\w\s-]", "", text.lower()).strip())
    return s[:80].strip("-") if s else f"goodshort-{fallback}"

def upload(local, key, ctype):
    s3.upload_file(local, R2_BUCKET, key, ExtraArgs={"ContentType": ctype})
    if os.path.exists(local): os.remove(local)
    return f"{R2_URL}/{key}"

def clean_vtt(raw):
    txt = re.sub(r"<[^>]+>", "", raw.decode("utf-8", errors="replace").lstrip("\ufeff").strip())
    if not txt.startswith("WEBVTT"):
        txt = "WEBVTT\n\n" + re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", txt)
    return txt.encode("utf-8")

def fetch_json(url, params=None):
    last = ""
    for i in range(1, 5):
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=90)
            last = r.text.strip()
            if r.status_code == 200 and ("{" in last or "[" in last):
                indices = [idx for idx in (last.find("{"), last.find("[")) if idx != -1]
                return json.JSONDecoder().raw_decode(last[min(indices):])[0]
            print(f"Attempt {i}: Status {r.status_code}, waiting 6s...")
        except Exception as e:
            print(f"Retry {i}: {e}")
        time.sleep(6)
    raise Exception(f"Failed ({url}): {last[:250]}")

def extract_stream(ep):
    if not isinstance(ep, dict): return ""
    for k in ["videoUrl", "m3u8", "hlsUrl", "playUrl", "url", "video_url", "mp4"]:
        if isinstance(ep.get(k), str) and ep[k].startswith("http"):
            return ep[k]
    v_map = ep.get("video") or ep.get("videos") or ep.get("streams")
    if isinstance(v_map, dict):
        for q in ["720p", "1080p", "540p", "default", "url"]:
            if isinstance(v_map.get(q), str) and v_map[q].startswith("http"):
                return v_map[q]
    elif isinstance(v_map, list):
        for item in v_map:
            if isinstance(item, dict):
                u = item.get("url") or item.get("videoUrl")
                if u and str(u).startswith("http"):
                    return u
    return ""

def download_universal_mp4(stream_url, out_mp4):
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "default=noprint_wrappers=1:nokey=1", stream_url],
        capture_output=True, text=True
    )
    codec = probe.stdout.strip().lower()
    if codec == "h264":
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", stream_url, "-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", out_mp4], check=True)
    else:
        print(f"  (Converting {codec or 'HEVC'} -> H.264 for Chrome compatibility...)")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", stream_url, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", out_mp4], check=True)

def run(book_id, lang="en"):
    lang = lang.lower()
    if lang not in LANGS: raise Exception("Allowed langs: ar, en, es, fr")

    # 1. جلب الحلقات أولاً (يحتوي على بيانات المسلسل والحلقات معاً)
    print(f"Fetching GoodShort chapters={book_id} (lang={lang})...")
    ch_res = fetch_json(f"{BASE}/v1/goodshort/chapters/{book_id}", {"lang": lang})

    book = {}
    if isinstance(ch_res, dict):
        c_data = ch_res.get("data")
        if isinstance(c_data, dict):
            book = c_data.get("book") if isinstance(c_data.get("book"), dict) else c_data
            chapters = c_data.get("list") or c_data.get("chapters") or c_data.get("episodes") or []
        elif isinstance(c_data, list):
            chapters = c_data
        else:
            chapters = ch_res.get("list") or ch_res.get("chapters") or []
    elif isinstance(ch_res, list):
        chapters = ch_res
    else:
        chapters = []

    # 2. محاولة جلب التفاصيل الإضافية كبديل اختياري دون إيقاف السكربت عند 502
    if not book.get("bookName") and not book.get("title"):
        try:
            res = fetch_json(f"{BASE}/v1/goodshort/book/{book_id}", {"lang": lang})
            d_root = res.get("data") if isinstance(res.get("data"), dict) else res
            book = d_root.get("book") if isinstance(d_root.get("book"), dict) else d_root
        except Exception as e:
            print(f"Book detail optional fetch skipped: {e}")

    if not chapters:
        raise Exception(f"No chapters found: {json.dumps(ch_res, ensure_ascii=False)[:350]}")

    title = book.get("bookName") or book.get("title") or book.get("name") or f"GoodShort {book_id}"
    desc = book.get("introduction") or book.get("description") or book.get("desc") or book.get("intro") or f"Watch {title}."
    cover = book.get("cover") or book.get("bookCover") or book.get("thumbnail") or ""
    genres = book.get("labels") or book.get("tags") or book.get("genres") or []

    folder, sid = slugify(title, book_id), f"goodshort-{book_id}"
    print(f"Importing {title} -> dramas/{folder}/ ({len(chapters)} chapters)")

    if cover:
        try:
            ir = requests.get(cover, headers=HEADERS, timeout=30)
            if ir.status_code == 200 and len(ir.content) > 1000:
                open("cover.jpg", "wb").write(ir.content)
                cover = upload("cover.jpg", f"dramas/{folder}/cover.jpg", "image/jpeg")
        except Exception as e:
            print(f"Cover skip: {e}")

    saved, locked = [], 0
    for i, ch in enumerate(chapters, 1):
        num = int(ch.get("index") or ch.get("chapterIndex") or ch.get("episode") or i)
        ep_title = ch.get("chapterName") or ch.get("title") or ch.get("name") or f"Episode {num}"
        stream = extract_stream(ch)

        if not stream:
            print(f"Skipping ep {num} (locked / no stream URL)")
            locked += 1
            if locked >= 5:
                print("Reached locked VIP episodes. Stopping...")
                break
            continue

        locked = 0
        mp4 = f"ep_{num}.mp4"
        try:
            download_universal_mp4(stream, mp4)
            v_url = upload(mp4, f"dramas/{folder}/{mp4}", "video/mp4")
            print(f"  -> Uploaded video ep {num}/{len(chapters)}")
        except Exception as e:
            print(f"Ep {num} fail: {e}")
            continue

        subs, seen = [], set()
        raw_subs = ch.get("subtitles") or ch.get("subtitleList") or []
        for s in raw_subs:
            sl = (s.get("language") or s.get("lang") or "").lower().split("-")[0]
            su = s.get("url") or s.get("vtt") or s.get("subtitle")
            if su and sl in LANGS and sl not in seen:
                try:
                    vf = f"ep_{num}_{sl}.vtt"
                    open(vf, "wb").write(clean_vtt(requests.get(su, headers=HEADERS, timeout=30).content))
                    subs.append({"language": sl, "label": LANGS[sl], "url": upload(vf, f"dramas/{folder}/{vf}", "text/vtt; charset=utf-8")})
                    seen.add(sl)
                except Exception: pass

        saved.append({"episode": num, "title": ep_title, "videoUrl": v_url, "subtitles": subs})
        time.sleep(0.3)

    if not saved: raise Exception("0 episodes downloaded.")
    info_obj = {"id": sid, "folder": folder, "provider": "goodshort", "title": title, "description": desc, "cover": cover, "language": lang, "genres": genres, "totalEpisodes": len(saved), "episodes": saved}
    open("info.json", "w", encoding="utf-8").write(json.dumps(info_obj, ensure_ascii=False, indent=2))
    info_url = upload("info.json", f"dramas/{folder}/info.json", "application/json; charset=utf-8")

    try: cat = json.loads(s3.get_object(Bucket=R2_BUCKET, Key="dramas/catalog.json")["Body"].read().decode("utf-8"))
    except Exception: cat = []
    cat = [x for x in cat if x.get("id") != sid]
    cat.insert(0, {"id": sid, "folder": folder, "provider": "goodshort", "title": title, "description": desc, "cover": cover, "genres": genres, "totalEpisodes": len(saved), "infoUrl": info_url})
    open("catalog.json", "w", encoding="utf-8").write(json.dumps(cat, ensure_ascii=False, indent=2))
    print("Done! Catalog:", upload("catalog.json", "dramas/catalog.json", "application/json; charset=utf-8"))

run(os.environ["BOOK_ID"].strip(), os.environ.get("LANG", "en").strip())
