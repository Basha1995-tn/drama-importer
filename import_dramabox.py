import os, re, glob, json, time, subprocess, requests, boto3
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from botocore.client import Config

BASE = "https://apishort.com"
HEADERS = {
    "X-API-Key": os.environ["APISHORT_API_KEY"].strip(),
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0 Safari/537.36"
}
session = requests.Session()
session.mount("https://", HTTPAdapter(max_retries=Retry(total=3, backoff_factor=3, status_forcelist=[429, 500, 502, 503, 504])))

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
    return s[:80].strip("-") if s else f"dramabox-{fallback}"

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
            r = session.get(url, params=params, headers=HEADERS, timeout=90)
            last = r.text.strip()
            indices = [idx for idx in (last.find("{"), last.find("[")) if idx != -1]
            if indices and "Cannot GET" not in last:
                start = min(indices)
                return json.JSONDecoder().raw_decode(last[start:])[0]
        except Exception as e:
            print(f"Retry {i}: {e}")
        time.sleep(2)
    raise Exception(f"Invalid response ({url}): {last[:250]}")

def extract_stream(ep):
    for k in ["videoUrl720", "videoUrl1080", "videoUrl", "videoUrl540", "streamUrl", "m3u8Url", "mp4"]:
        if isinstance(ep.get(k), str) and ep[k].startswith("http"):
            return ep[k]
    for cdn in (ep.get("cdnList") or []):
        vlist = cdn.get("videoPathList") or []
        best = next((v for v in vlist if v.get("isDefault") == 1 and v.get("videoPath")), None) or (vlist[0] if vlist else None)
        if best and best.get("videoPath"):
            return best["videoPath"]
    return ""

def run(book_id, lang="ar"):
    lang = lang.lower()
    if lang not in LANGS: raise Exception("Allowed langs: ar, en, es, fr")

    det = fetch_json(f"{BASE}/v1/dramabox/api/dramabox/detail", {"bookId": book_id, "lang": lang})
    d_root = det.get("data") if isinstance(det.get("data"), dict) else det
    book = d_root.get("book") if isinstance(d_root.get("book"), dict) else d_root

    title = book.get("bookName") or book.get("title") or book.get("name") or f"DramaBox {book_id}"
    desc = book.get("introduction") or book.get("description") or book.get("intro") or f"Watch {title}."
    cover = book.get("coverWap") or book.get("cover") or book.get("thumbnail") or ""
    genres = book.get("tags") or book.get("tagNames") or book.get("genres") or []

    eps_res = fetch_json(f"{BASE}/v1/dramabox/api/dramabox/allepisode", {"bookId": book_id})
    if isinstance(eps_res, list):
        eps = eps_res
    else:
        e_root = eps_res.get("data") if isinstance(eps_res.get("data"), dict) else eps_res
        eps = e_root.get("chapterList") or e_root.get("episodes") or e_root.get("list") or (eps_res.get("data") if isinstance(eps_res.get("data"), list) else [])
    if not eps: raise Exception(f"No episodes found: {json.dumps(eps_res, ensure_ascii=False)[:350]}")

    folder, sid = slugify(title, book_id), f"dramabox-{book_id}"
    print(f"Importing {title} -> dramas/{folder}/ ({len(eps)} eps)")

    if cover:
        try:
            ir = session.get(cover, headers=HEADERS, timeout=30)
            if ir.status_code == 200 and len(ir.content) > 1000:
                open("cover.jpg", "wb").write(ir.content)
                cover = upload("cover.jpg", f"dramas/{folder}/cover.jpg", "image/jpeg")
        except Exception as e:
            print(f"Cover skip: {e}")

    saved, locked = [], 0
    for i, ep in enumerate(eps, 1):
        raw_idx = ep.get("chapterIndex")
        num = (int(raw_idx) + 1) if raw_idx is not None else int(ep.get("episode") or i)
        ep_title = ep.get("chapterName") or ep.get("title") or f"الحلقة {num}"
        stream = extract_stream(ep)
        if not stream:
            locked += 1
            if locked >= 5: break
            continue
        locked = 0
        mp4 = f"ep_{num}.mp4"
        try:
            subprocess.run(["yt-dlp", "-o", mp4, "--merge-output-format", "mp4", "--write-subs", "--sub-langs", "ar,en,es,fr", "--convert-subs", "vtt", stream], check=True)
            v_url = upload(mp4, f"dramas/{folder}/{mp4}", "video/mp4")
        except Exception as e:
            print(f"Ep {num} fail: {e}")
            continue

        subs, seen = [], set()
        for s in (ep.get("subtitles") or ep.get("subList") or []):
            sl = (s.get("language") or s.get("lang") or "").lower().split("-")[0]
            su = s.get("url") or s.get("subtitleUrl") or s.get("vtt")
            if su and sl in LANGS and sl not in seen:
                try:
                    vf = f"ep_{num}_{sl}.vtt"
                    open(vf, "wb").write(clean_vtt(session.get(su, headers=HEADERS, timeout=30).content))
                    subs.append({"language": sl, "label": LANGS[sl], "url": upload(vf, f"dramas/{folder}/{vf}", "text/vtt; charset=utf-8")})
                    seen.add(sl)
                except Exception: pass

        for dv in glob.glob(f"ep_{num}.*.vtt"):
            sl = dv.split(".")[-2].lower().split("-")[0]
            if sl in LANGS and sl not in seen:
                vf = f"ep_{num}_{sl}.vtt"
                os.rename(dv, vf)
                subs.append({"language": sl, "label": LANGS[sl], "url": upload(vf, f"dramas/{folder}/{vf}", "text/vtt; charset=utf-8")})
                seen.add(sl)
            if os.path.exists(dv): os.remove(dv)

        saved.append({"episode": num, "title": ep_title, "videoUrl": v_url, "subtitles": subs})
        time.sleep(0.5)

    if not saved: raise Exception("0 episodes downloaded.")
    info_obj = {"id": sid, "folder": folder, "provider": "dramabox", "title": title, "description": desc, "cover": cover, "language": lang, "genres": genres, "totalEpisodes": len(saved), "episodes": saved}
    open("info.json", "w", encoding="utf-8").write(json.dumps(info_obj, ensure_ascii=False, indent=2))
    info_url = upload("info.json", f"dramas/{folder}/info.json", "application/json; charset=utf-8")

    try: cat = json.loads(s3.get_object(Bucket=R2_BUCKET, Key="dramas/catalog.json")["Body"].read().decode("utf-8"))
    except Exception: cat = []
    cat = [x for x in cat if x.get("id") != sid]
    cat.insert(0, {"id": sid, "folder": folder, "provider": "dramabox", "title": title, "description": desc, "cover": cover, "genres": genres, "totalEpisodes": len(saved), "infoUrl": info_url})
    open("catalog.json", "w", encoding="utf-8").write(json.dumps(cat, ensure_ascii=False, indent=2))
    print("Done! Catalog:", upload("catalog.json", "dramas/catalog.json", "application/json; charset=utf-8"))

run(os.environ["BOOK_ID"].strip(), os.environ.get("LANG", "ar").strip())
