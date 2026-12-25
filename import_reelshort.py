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

def extract_stream(v_data):
    if not isinstance(v_data, dict): return ""
    for k in ["video_url", "streamUrl", "m3u8", "hls_url", "play_url", "url"]:
        if isinstance(v_data.get(k), str) and v_data[k].startswith("http"):
            return v_data[k]
    for list_key in ["video_list", "videos", "qualities"]:
        v_list = v_data.get(list_key)
        if isinstance(v_list, list):
            for item in v_list:
                if isinstance(item, dict):
                    u = item.get("url") or item.get("video_url") or item.get("play_url")
                    if u and str(u).startswith("http"):
                        return u
    return ""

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

    print(f"Fetching ReelShort chapters={book_id}...")
    ch_res = fetch_json(f"{BASE}/v1/reelshort/chapters/{book_id}", {"lang": lang})
    if isinstance(ch_res, list):
        chapters = ch_res
    elif isinstance(ch_res, dict):
        c_data = ch_res.get("data")
        if isinstance(c_data, list):
            chapters = c_data
        elif isinstance(c_data, dict):
            chapters = c_data.get("chapters") or c_data.get("list") or c_data.get("online_base") or []
        else:
            chapters = ch_res.get("chapters") or ch_res.get("list") or []
    else:
        chapters = []

    if not chapters:
        raise Exception(f"No chapters found: {json.dumps(ch_res, ensure_ascii=False)[:350]}")

    folder, sid = slugify(title, book_id), f"reelshort-{book_id}"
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
        if isinstance(ch, dict):
            num = int(ch.get("serial_number") or ch.get("chapter_num") or ch.get("index") or i)
            chap_id = str(ch.get("chapter_id") or ch.get("id") or num)
            ep_title = ch.get("chapter_name") or ch.get("title") or f"Episode {num}"
            stream = extract_stream(ch)
            v_data = ch
        else:
            num, chap_id, ep_title, stream, v_data = i, str(ch), f"Episode {i}", "", {}

        if not stream:
            try:
                v_res = fetch_json(f"{BASE}/v1/reelshort/video/{book_id}/{chap_id}", {"lang": lang})
                v_data = v_res.get("data") if isinstance(v_res.get("data"), dict) else v_res
                stream = extract_stream(v_data)
            except Exception as ve:
                print(f"Ep {num} video fetch fail: {ve}")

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
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", stream, "-c", "copy", "-bsf:a", "aac_adtstoasc", mp4], check=True)
            v_url = upload(mp4, f"dramas/{folder}/{mp4}", "video/mp4")
            print(f"  -> Uploaded video ep {num}")
        except Exception as e:
            print(f"Ep {num} ffmpeg fail: {e}")
            continue

        subs, seen = [], set()
        raw_subs = v_data.get("subtitle_list") or v_data.get("subtitles") or (ch.get("subtitle_list") if isinstance(ch, dict) else []) or []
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
        time.sleep(0.5)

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
