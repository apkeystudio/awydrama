"""
SwayDrama scraper
- Scrape judul, deskripsi, cover, tags, dan daftar episode (video URL + cover per episode)
- Download video MP4 per episode
- Episode yang terkunci (locked / butuh membership) dilewati.

Contoh:
  python run.py --list                         # tampilkan daftar drama di theater
  python run.py --search "wolf"                # cari drama
  python run.py --drama 2119704916179308545    # scrape + download 1 drama
  python run.py --drama 2119704916179308545 --episodes 1-5 --no-video
  python run.py --pages 1 --page-size 5        # scrape semua drama di halaman 1
"""
import argparse
import json
import os
import re
import sys
import time

import requests

BASE = "https://app.swaydrama.com/api/v1/app"
OUT_DIR = "output"

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Accept": "application/json",
    "Origin": "https://app.swaydrama.com",
    "Referer": "https://app.swaydrama.com/",
    "X-App-Locale": "en",
})


def api(path, params=None, retries=3):
    for i in range(retries):
        try:
            r = session.get(BASE + path, params=params, timeout=30)
            r.raise_for_status()
            js = r.json()
            if str(js.get("code")) != "0":
                raise RuntimeError(f"API error: {js.get('message')}")
            return js["data"]
        except Exception as e:
            if i == retries - 1:
                raise
            print(f"  ! retry {path}: {e}")
            time.sleep(2)


def safe_name(s, maxlen=100):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", s or "").strip()
    return s[:maxlen] or "untitled"


def download(url, path, chunk=1 << 20):
    if os.path.exists(path) and os.path.getsize(path) > 0:
        print(f"    = sudah ada: {os.path.basename(path)}")
        return True
    tmp = path + ".part"
    try:
        with session.get(url, stream=True, timeout=60) as r:
            r.raise_for_status()
            total = int(r.headers.get("Content-Length", 0))
            done = 0
            last = -1
            with open(tmp, "wb") as f:
                for b in r.iter_content(chunk):
                    f.write(b)
                    done += len(b)
                    if total and done * 100 // total != last:
                        last = done * 100 // total
                        sys.stdout.write(f"\r    -> {os.path.basename(path)} {done*100//total}%")
                        sys.stdout.flush()
        os.replace(tmp, path)
        print()
        return True
    except Exception as e:
        print(f"\n    ! gagal download {url}: {e}")
        if os.path.exists(tmp):
            os.remove(tmp)
        return False


def list_dramas(page=1, size=15, keyword=None):
    data = api("/theater/dramas", {"pageNo": page, "pageSize": size, "keyword": keyword})
    return [rec["drama"] for rec in data.get("records", [])]


def parse_range(spec, maxn):
    if not spec:
        return set(range(1, maxn + 1))
    nums = set()
    for part in spec.split(","):
        if "-" in part:
            a, b = part.split("-")
            nums.update(range(int(a), int(b) + 1))
        else:
            nums.add(int(part))
    return nums


def scrape_drama(drama_id, episodes_spec=None, download_video=True):
    d = api(f"/dramas/{drama_id}")
    # detail bisa dibungkus {"drama": {...}} atau langsung
    drama = d.get("drama", d) if isinstance(d, dict) else {}
    title = drama.get("name") or str(drama_id)
    print(f"\n=== {title} ({drama_id})")

    folder = os.path.join(OUT_DIR, safe_name(f"{title} [{drama_id}]"))
    os.makedirs(folder, exist_ok=True)

    if drama.get("coverUrl"):
        ext = os.path.splitext(drama["coverUrl"].split("?")[0])[1] or ".jpg"
        download(drama["coverUrl"], os.path.join(folder, "cover" + ext))

    eps = api(f"/dramas/{drama_id}/episodes")
    wanted = parse_range(episodes_spec, len(eps))

    result = {
        "id": drama_id,
        "title": title,
        "description": drama.get("description"),
        "cover": drama.get("coverUrl"),
        "tags": drama.get("tags"),
        "totalEpisodes": drama.get("totalEpisodes", len(eps)),
        "episodes": [],
    }

    for ep in eps:
        n = ep["episodeNumber"]
        if n not in wanted:
            continue
        info = {"episode": n, "id": ep["id"], "durationMs": ep.get("durationMs"),
                "locked": ep.get("locked"), "requiresMembership": ep.get("requiresMembership")}
        if ep.get("locked"):
            print(f"  Ep {n}: terkunci, dilewati")
            result["episodes"].append(info)
            continue
        try:
            pb = api(f"/dramas/{drama_id}/episodes/{n}/playback")
        except Exception as e:
            print(f"  Ep {n}: gagal ambil playback ({e})")
            result["episodes"].append(info)
            continue
        info.update({"videoUrl": pb.get("videoUrl"), "cover": pb.get("coverUrl"),
                     "videoUrlExpiresAt": pb.get("videoUrlExpiresAt")})
        print(f"  Ep {n}: OK")
        if download_video and pb.get("videoUrl"):
            ok = download(pb["videoUrl"], os.path.join(folder, f"EP{n:03d}.mp4"))
            info["file"] = f"EP{n:03d}.mp4" if ok else None
        result["episodes"].append(info)
        time.sleep(0.3)

    # gabungkan dengan info.json lama supaya episode yang sudah ada tidak hilang
    info_path = os.path.join(folder, "info.json")
    if os.path.exists(info_path):
        try:
            with open(info_path, encoding="utf-8") as f:
                old = json.load(f)
            merged = {e["episode"]: e for e in old.get("episodes", [])}
            merged.update({e["episode"]: e for e in result["episodes"]})
            result["episodes"] = [merged[k] for k in sorted(merged)]
        except Exception:
            pass
    with open(info_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"  Disimpan di: {folder}")
    return result


def main():
    global OUT_DIR
    p = argparse.ArgumentParser(description="SwayDrama scraper")
    p.add_argument("--drama", help="ID drama (pisahkan koma untuk beberapa)")
    p.add_argument("--list", action="store_true", help="tampilkan daftar drama saja")
    p.add_argument("--search", help="kata kunci pencarian")
    p.add_argument("--all", action="store_true", help="ambil SEMUA judul (semua halaman)")
    p.add_argument("--pages", type=int, default=1, help="jumlah halaman theater")
    p.add_argument("--page-size", type=int, default=15)
    p.add_argument("--episodes", help="contoh: 1-10 atau 1,3,5")
    p.add_argument("--no-video", action="store_true", help="jangan download mp4")
    p.add_argument("--out", default=OUT_DIR)
    a = p.parse_args()

    OUT_DIR = a.out
    os.makedirs(OUT_DIR, exist_ok=True)

    if a.drama:
        ids = [x.strip() for x in a.drama.split(",") if x.strip()]
    else:
        dramas = []
        if a.all:
            pg = 1
            while True:
                batch = list_dramas(pg, 50, a.search)
                if not batch:
                    break
                new = [d for d in batch if d["id"] not in {x["id"] for x in dramas}]
                if not new:
                    break
                dramas += new
                print(f"halaman {pg}: total {len(dramas)} judul")
                pg += 1
        else:
            for pg in range(1, a.pages + 1):
                dramas += list_dramas(pg, a.page_size, a.search)
        if a.list:
            for d in dramas:
                print(f"{d['id']} | {d['name']} | {d.get('totalEpisodes')} eps")
            return
        ids = [d["id"] for d in dramas]

    all_data = [scrape_drama(i, a.episodes, not a.no_video) for i in ids]
    with open(os.path.join(OUT_DIR, "all_dramas.json"), "w", encoding="utf-8") as f:
        json.dump(all_data, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
