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
    return s[:80].strip("-") if s else f"reelshort-{fallback}"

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
    for i in range(1, 4):
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=90)
            last = r.text.strip()
            if r.status_code == 200 and ("{" in last or "[" in last):
                indices = [idx for idx in (last.find("{"), last.find("[")) if idx != -1]
                return json.JSONDecoder().raw_decode(last[min(indices):])[0]
        except Exception as e:
            print(f"Retry {i}: {e}")
        time.sleep(3)
    raise Exception(f"Failed ({url}): {last[:250]}")

def extract_stream(ep):
    if not isinstance(ep, dict): return ""
    streams = ep.get("streams") or ep.get("video_list") or ep.get("videos") or []
    if isinstance(streams, list) and streams:
        best = next((s for s in streams if isinstance(s, dict) and s.get("quality") == "720p" and s.get("url")), None)
        if not best:
            best = next((s for s in streams if isinstance(s, dict) and s.get("url")), None)
        if best and best.get("url"):
            return best["url"]
    for k in ["video_url", "streamUrl", "m3u8", "hls_url", "play_url", "url"]:
        if isinstance(ep.get(k), str) and ep[k].startswith("http"):
            return ep[k]
    return ""

def download_universal_mp4(stream_url, out_mp4):
    """يفحص ترميز الفيديو؛ إذا كان H.264 ينسخه فوراً، وإذا كان HEVC يحوّله إلى H.264 ليعمل على Chrome"""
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

    print(f"Fetching ReelShort detail={book_id} (lang={lang})...")
    res = fetch_json(f"{BASE}/v1/reelshort/detail/{book_id}", {"lang": lang})
    data = res.get("data") if isinstance(res.get("data"), dict) else res

    title = data.get("title") or data.get("book_title") or data.get("name") or f"ReelShort {book_id}"
    desc = data.get("desc") or data.get("special_desc") or data.get("description") or f"Watch {title}."
    cover = data.get("pic") or data.get("book_pic") or data.get("cover") or ""
    genres = data.get("theme") or data.get("tag") or data.get("tags") or []

    print(f"Fetching ReelShort allepisodes={book_id} (1 request)...")
    ep_res = fetch_json(f"{BASE}/v1/reelshort/allepisodes/{book_id}", {"lang": lang})
    if isinstance(ep_res, list):
        episodes = ep_res
    elif isinstance(ep_res, dict):
        e_data = ep_res.get("data") if isinstance(ep_res.get("data"), dict) else ep_res
        episodes = e_data.get("episodes") or e_data.get("list") or (ep_res.get("data") if isinstance(ep_res.get("data"), list) else [])
    else:
        episodes = []

    if not episodes:
        raise Exception(f"No episodes found: {json.dumps(ep_res, ensure_ascii=False)[:350]}")

    folder, sid = slugify(title, book_id), f"reelshort-{book_id}"
    print(f"Importing {title} -> dramas/{folder}/ ({len(episodes)} episodes)")

    if cover:
        try:
            ir = requests.get(cover, headers=HEADERS, timeout=30)
            if ir.status_code == 200 and len(ir.content) > 1000:
                open("cover.jpg", "wb").write(ir.content)
                cover = upload("cover.jpg", f"dramas/{folder}/cover.jpg", "image/jpeg")
        except Exception as e:
            print(f"Cover skip: {e}")

    saved, locked = [], 0
    for i, ep in enumerate(episodes, 1):
        num = int(ep.get("episode") or ep.get("serial_number") or i)
        ep_title = ep.get("name") or ep.get("title") or f"Episode {num}"
        stream = extract_stream(ep)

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
            print(f"  -> Uploaded video ep {num}/{len(episodes)}")
        except Exception as e:
            print(f"Ep {num} fail: {e}")
            continue

        subs, seen = [], set()
        raw_subs = ep.get("subtitle_list") or ep.get("subtitles") or []
        for s in raw_subs:
            sl = (s.get("language") or s.get("lang") or s.get("sub_lang") or "").lower().split("-")[0]
            su = s.get("url") or s.get("vtt") or s.get("subtitle") or s.get("sub_url")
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
    info_obj = {"id": sid, "folder": folder, "provider": "reelshort", "title": title, "description": desc, "cover": cover, "language": lang, "genres": genres, "totalEpisodes": len(saved), "episodes": saved}
    open("info.json", "w", encoding="utf-8").write(json.dumps(info_obj, ensure_ascii=False, indent=2))
    info_url = upload("info.json", f"dramas/{folder}/info.json", "application/json; charset=utf-8")

    try: cat = json.loads(s3.get_object(Bucket=R2_BUCKET, Key="dramas/catalog.json")["Body"].read().decode("utf-8"))
    except Exception: cat = []
    cat = [x for x in cat if x.get("id") != sid]
    cat.insert(0, {"id": sid, "folder": folder, "provider": "reelshort", "title": title, "description": desc, "cover": cover, "genres": genres, "totalEpisodes": len(saved), "infoUrl": info_url})
    open("catalog.json", "w", encoding="utf-8").write(json.dumps(cat, ensure_ascii=False, indent=2))
    print("Done! Catalog:", upload("catalog.json", "dramas/catalog.json", "application/json; charset=utf-8"))

run(os.environ["BOOK_ID"].strip(), os.environ.get("LANG", "en").strip())
