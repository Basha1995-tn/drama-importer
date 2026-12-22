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
    return s[:80].strip("-") if s else f"dramawave-{fallback}"

def upload(local, key, ctype):
    s3.upload_file(local, R2_BUCKET, key, ExtraArgs={"ContentType": ctype})
    if os.path.exists(local): os.remove(local)
    return f"{R2_URL}/{key}"

def clean_vtt(raw):
    txt = re.sub(r"<[^>]+>", "", raw.decode("utf-8", errors="replace").lstrip("\ufeff").strip())
    if not txt.startswith("WEBVTT"):
        txt = "WEBVTT\n\n" + re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", txt)
    return txt.encode("utf-8")

def fetch_drama(drama_id, lang):
    for url, params in [(f"{BASE}/v1/dramawave/api/drama/{drama_id}", None), (f"{BASE}/v1/dramawave/api/drama/{drama_id}", {"lang": lang})]:
        for i in range(1, 4):
            try:
                r = requests.get(url, params=params, headers=HEADERS, timeout=120)
                last = r.text.strip()
                if r.status_code == 200 and "{" in last:
                    parsed = json.JSONDecoder().raw_decode(last[last.find("{"):])[0]
                    d = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
                    if d.get("items") or d.get("episode_list"):
                        return parsed
            except Exception as e:
                print(f"Retry {i}: {e}")
            time.sleep(5)
    raise Exception(f"Failed to fetch drama {drama_id}")

def run(drama_id, lang="ar"):
    lang = lang.lower()
    if lang not in LANGS: raise Exception("Allowed langs: ar, en, es, fr")

    res = fetch_drama(drama_id, lang)
    data = res.get("data") if isinstance(res.get("data"), dict) else res
    info = data.get("info") if isinstance(data.get("info"), dict) else data

    eps = info.get("items") or data.get("items") or info.get("episode_list") or data.get("episode_list") or []
    if not eps: raise Exception("No items found")

    title = info.get("title") or info.get("name") or eps[0].get("name") or f"DramaWave {drama_id}"
    desc = info.get("desc") or info.get("description") or info.get("intro") or f"Watch {title}."
    cover = info.get("cover") or info.get("thumbnail") or ""
    genres = info.get("series_tag") or info.get("tags") or info.get("genres") or []

    folder, sid = slugify(title, drama_id), f"dramawave-{drama_id}"
    print(f"Importing {title} -> dramas/{folder}/ ({len(eps)} eps)")

    if cover:
        try:
            ir = requests.get(cover, headers=HEADERS, timeout=30)
            if ir.status_code == 200 and len(ir.content) > 1000:
                open("cover.jpg", "wb").write(ir.content)
                cover = upload("cover.jpg", f"dramas/{folder}/cover.jpg", "image/jpeg")
        except Exception as e:
            print(f"Cover skip: {e}")

    saved, locked = [], 0
    for i, ep in enumerate(eps, 1):
        num = int(ep.get("serial_number") or ep.get("index") or ep.get("episode") or i)
        ep_title = f"Episode {num}"
        stream = ep.get("720p_mp4") or ep.get("1080p_mp4") or ep.get("m3u8_path") or ep.get("540p_mp4")
        if not stream:
            locked += 1
            if locked >= 5: break
            continue
        locked = 0
        mp4 = f"ep_{num}.mp4"
        try:
            # استخدام ffmpeg مباشرة لضمان إخراج ملف mp4 سليم 100%
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", stream, "-c", "copy", "-bsf:a", "aac_adtstoasc", mp4],
                check=True
            )
            v_url = upload(mp4, f"dramas/{folder}/{mp4}", "video/mp4")
            print(f"  -> Uploaded video ep {num}")
        except Exception as e:
            print(f"Ep {num} fail: {e}")
            continue

        subs, seen = [], set()
        for s in (ep.get("subtitle_list") or ep.get("subtitles") or []):
            sl = (s.get("language") or s.get("lang") or "").lower().split("-")[0]
            # يفضل رابط vtt الجاهز إن وجد، وإلا يحمل srt ويحوله
            su = s.get("vtt") or s.get("subtitle") or s.get("url")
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
    info_obj = {"id": sid, "folder": folder, "provider": "dramawave", "title": title, "description": desc, "cover": cover, "language": lang, "genres": genres, "totalEpisodes": len(saved), "episodes": saved}
    open("info.json", "w", encoding="utf-8").write(json.dumps(info_obj, ensure_ascii=False, indent=2))
    info_url = upload("info.json", f"dramas/{folder}/info.json", "application/json; charset=utf-8")

    try: cat = json.loads(s3.get_object(Bucket=R2_BUCKET, Key="dramas/catalog.json")["Body"].read().decode("utf-8"))
    except Exception: cat = []
    cat = [x for x in cat if x.get("id") != sid]
    cat.insert(0, {"id": sid, "folder": folder, "provider": "dramawave", "title": title, "description": desc, "cover": cover, "genres": genres, "totalEpisodes": len(saved), "infoUrl": info_url})
    open("catalog.json", "w", encoding="utf-8").write(json.dumps(cat, ensure_ascii=False, indent=2))
    print("Done! Catalog:", upload("catalog.json", "dramas/catalog.json", "application/json; charset=utf-8"))

run(os.environ["DRAMA_ID"].strip(), os.environ.get("LANG", "ar").strip())
