"""
Upload hasil scrape (output/<judul>/info.json) ke:
  - Cover  -> ImageKit
  - Video  -> Cloudinary
  - Drama + episode -> website KlipX (API)

Contoh:
  python upload.py                       # proses semua folder di output/
  python upload.py --drama 2119704916179308545
  python upload.py --dry-run             # cek saja, tanpa upload

Progres disimpan di output/<judul>/upload_state.json, jadi aman dijalankan ulang
(drama/episode yang sudah terupload tidak diupload dua kali).
"""
import argparse
import hashlib
import json
import os
import re
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))


def load_json(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


CLOUD = load_json(os.path.join(HERE, "conector_cloud.json"))["storage_providers"]
KLIPX = load_json(os.path.join(HERE, "conector_klipx.json"))["klipx"]
CLD, IK = CLOUD["cloudinary"], CLOUD["imagekit"]


def slugify(s):
    s = re.sub(r"[^a-zA-Z0-9]+", "-", s or "").strip("-").lower()
    return s or "drama"


class NonRetryableError(RuntimeError):
    """Error yang tidak akan berhasil walau di-retry (mis. file terlalu besar / 4xx)."""
    pass


def retry(fn, tries=3, wait=3):
    for i in range(tries):
        try:
            return fn()
        except NonRetryableError:
            raise
        except Exception as e:
            if i == tries - 1:
                raise
            print(f"    ! retry ({e})")
            time.sleep(wait)


# ---------------- Cloudinary (video) ----------------
_video_limit = None


def cloudinary_video_limit():
    """Batas ukuran video dari plan Cloudinary saat ini (byte). Default 100 MB."""
    global _video_limit
    if _video_limit is None:
        _video_limit = 100 * 1024 * 1024
        try:
            r = requests.get(f"https://api.cloudinary.com/v1_1/{CLD['cloud_name']}/usage",
                             auth=(CLD["api_key"], CLD["api_secret"]), timeout=30)
            if r.ok:
                _video_limit = int(r.json().get("media_limits", {}).get("video_max_size_bytes") or _video_limit)
        except Exception:
            pass
    return _video_limit


def _cloudinary_check(r):
    if r.status_code >= 400:
        try:
            detail = r.json().get("error", {}).get("message") or r.text
        except Exception:
            detail = r.text
        msg = f"Cloudinary HTTP {r.status_code}: {detail[:300]}"
        if r.status_code != 429 and r.status_code < 500:
            raise NonRetryableError(msg)
        raise RuntimeError(msg)


def cloudinary_upload_video(path, public_id, folder):
    url = f"https://api.cloudinary.com/v1_1/{CLD['cloud_name']}/video/upload"
    size = os.path.getsize(path)
    limit = cloudinary_video_limit()
    if size > limit:
        raise NonRetryableError(
            f"{os.path.basename(path)} terlalu besar untuk Cloudinary "
            f"({size / 1048576:.1f} MB > batas {limit / 1048576:.1f} MB). "
            f"Perkecil/transcode dulu atau upgrade plan Cloudinary.")
    ts = str(int(time.time()))
    params = {"folder": folder, "overwrite": "true", "public_id": public_id, "timestamp": ts}
    to_sign = "&".join(f"{k}={params[k]}" for k in sorted(params))
    sig = hashlib.sha1((to_sign + CLD["api_secret"]).encode()).hexdigest()
    data = {**params, "api_key": CLD["api_key"], "signature": sig}

    chunk = 20 * 1024 * 1024
    if size <= chunk:
        with open(path, "rb") as f:
            r = requests.post(url, data=data, files={"file": f}, timeout=600)
    else:  # chunked upload untuk file besar (>20MB)
        uid = hashlib.md5(f"{public_id}{ts}".encode()).hexdigest()
        with open(path, "rb") as f:
            start = 0
            while start < size:
                buf = f.read(chunk)
                end = start + len(buf) - 1
                r = requests.post(url, data=data, files={"file": (os.path.basename(path), buf)},
                                  headers={"X-Unique-Upload-Id": uid,
                                           "Content-Range": f"bytes {start}-{end}/{size}"},
                                  timeout=600)
                _cloudinary_check(r)
                start = end + 1
    _cloudinary_check(r)
    return r.json()["secure_url"]


# ---------------- ImageKit (cover) ----------------
def imagekit_upload(path_or_url, file_name, folder):
    url = "https://upload.imagekit.io/api/v1/files/upload"
    data = {"fileName": file_name, "folder": folder, "useUniqueFileName": "false",
            "overwriteFile": "true"}
    auth = (IK["private_key"], "")
    if os.path.exists(path_or_url):
        with open(path_or_url, "rb") as f:
            r = requests.post(url, data=data, files={"file": (file_name, f)}, auth=auth, timeout=120)
    else:  # upload langsung dari URL
        r = requests.post(url, data={**data, "file": path_or_url}, auth=auth, timeout=120)
    r.raise_for_status()
    return r.json()["url"]


# ---------------- KlipX API ----------------
kx = requests.Session()
kx.headers.update({"x-api-key": KLIPX["api_key"], "Content-Type": "application/json"})
KX = KLIPX["url_endpoint"].rstrip("/")
_categories = None


def kx_req(method, path, **kw):
    r = kx.request(method, KX + path, timeout=60, **kw)
    try:
        js = r.json()
    except ValueError:
        js = {"raw": r.text}
    if r.status_code >= 400 or js.get("success") is False:
        raise RuntimeError(f"KlipX {method} {path} -> {r.status_code}: {js}")
    return js


def ensure_categories(tags):
    """Pastikan tiap tag ada sebagai kategori di KlipX, kembalikan list slug."""
    global _categories
    if _categories is None:
        _categories = {c["slug"] for c in kx_req("GET", "/drama/category").get("data", [])}
    slugs = []
    for t in tags or []:
        name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", t).strip()  # "SecretBaby" -> "Secret Baby"
        slug = slugify(name)
        if slug not in _categories:
            kx_req("POST", "/drama/category", json={"name": name, "slug": slug, "is_menu": 0})
            _categories.add(slug)
            print(f"  + kategori baru: {name}")
        slugs.append(slug)
    return slugs


def find_uuid(js):
    d = js.get("data", js)
    if isinstance(d, list) and d:
        d = d[0]
    return (d or {}).get("uuid") or js.get("uuid")


# ---------------- Proses satu drama ----------------
def process(folder, dry=False):
    info = load_json(os.path.join(folder, "info.json"))
    if not info:
        return
    state_path = os.path.join(folder, "upload_state.json")
    st = load_json(state_path, {"cover_url": None, "drama_uuid": None, "episodes": {}})
    slug = slugify(info["title"])
    print(f"\n=== {info['title']}")

    # 1. Cover -> ImageKit
    if not st["cover_url"]:
        local = next((os.path.join(folder, f) for f in os.listdir(folder) if f.startswith("cover.")), None)
        src = local or info.get("cover")
        if not src:
            print("  ! tidak ada cover")
        elif dry:
            print(f"  [dry] upload cover {src}")
        else:
            ext = os.path.splitext(src.split("?")[0])[1] or ".jpg"
            st["cover_url"] = retry(lambda: imagekit_upload(src, f"{slug}{ext}", "/drama/covers"))
            save_json(state_path, st)
            print(f"  cover -> {st['cover_url']}")

    # 2. Buat drama di KlipX
    if not st["drama_uuid"]:
        body = {
            "title": info["title"],
            "seo_title": f"{info['title']} - Short Drama",
            "desc": info.get("description") or "",
            "cover_url": st["cover_url"] or info.get("cover"),
            "category_slugs": [] if dry else ensure_categories(info.get("tags")),
            "total_view": 0,
        }
        if dry:
            print(f"  [dry] buat drama: {body['title']} tags={info.get('tags')}")
        else:
            js = kx_req("POST", "/drama/", json=body)
            st["drama_uuid"] = find_uuid(js)
            if not st["drama_uuid"]:
                raise RuntimeError(f"UUID drama tidak ditemukan di respons: {js}")
            save_json(state_path, st)
            print(f"  drama dibuat, uuid={st['drama_uuid']}")

    # 3. Episode: video -> Cloudinary -> KlipX
    #    Episode yang gagal / belum ada / terlalu besar di-SKIP, lanjut ke nomor berikutnya.
    files = {int(m.group(1)): os.path.join(folder, f)
             for f in os.listdir(folder)
             if (m := re.fullmatch(r"EP(\d{3,})\.mp4", f))}   # .part (belum selesai) diabaikan
    total = info.get("totalEpisodes") or (max(files) if files else 0)
    n = 0
    while True:
        n += 1
        if n > total:
            print(f"  Selesai memproses {total} episode")
            break
        key = str(n)
        e_st = st["episodes"].get(key, {})
        if e_st.get("posted"):
            continue
        path = files.get(n)
        if not path:
            print(f"  Ep {n}: SKIP -> EP{n:03d}.mp4 belum ada")
            continue
        if os.path.getsize(path) == 0:
            print(f"  Ep {n}: SKIP -> file kosong")
            continue
        if dry:
            print(f"  [dry] Ep {n}: upload {os.path.basename(path)}")
            continue
        if not e_st.get("video_url"):
            print(f"  Ep {n}: upload ke Cloudinary...")
            try:
                e_st["video_url"] = retry(lambda: cloudinary_upload_video(
                    path, f"ep-{n:03d}", f"drama/{slug}"))
            except NonRetryableError as e:
                print(f"  Ep {n}: SKIP (tidak bisa diupload) -> {e}")
                continue
            st["episodes"][key] = e_st
            save_json(state_path, st)
        try:
            kx_req("POST", "/drama/episode", json={
                "uuid_short_drama": st["drama_uuid"], "episode": n,
                "type": "mp4", "url": e_st["video_url"]})
        except Exception as e:
            print(f"  Ep {n}: SKIP (gagal post ke KlipX) -> {e}")
            continue
        e_st["posted"] = True
        st["episodes"][key] = e_st
        save_json(state_path, st)
        print(f"  Ep {n}: OK -> {e_st['video_url']}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", default="output")
    p.add_argument("--drama", help="ID drama (sesuai nama folder [id]), pisahkan koma")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()

    if not a.dry_run:
        bad = [k for k, v in {**CLD, **IK}.items() if isinstance(v, str) and "YOUR_" in v]
        if bad:
            print(f"Config conector_cloud.json belum diisi: {', '.join(bad)}")
            return
    if not os.path.isdir(a.out):
        print(f"Folder {a.out} tidak ada. Jalankan run.py dulu.")
        return
    ids = set(a.drama.split(",")) if a.drama else None
    for name in sorted(os.listdir(a.out)):
        folder = os.path.join(a.out, name)
        if not os.path.isdir(folder):
            continue
        if ids and not any(f"[{i.strip()}]" in name for i in ids):
            continue
        try:
            process(folder, a.dry_run)
        except Exception as e:
            print(f"  !! gagal: {e}")


if __name__ == "__main__":
    main()
