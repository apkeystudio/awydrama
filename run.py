"""
SwayDrama scraper (lengkap)
- Default: mengambil SEMUA judul drama di https://app.swaydrama.com/ sampai halaman terakhir
- Mengambil judul, deskripsi lengkap, cover utama, tags, dan seluruh episode secara berurutan
- Mendownload cover + semua video MP4 per episode dengan retry otomatis & verifikasi ukuran file (Content-Length)
- Menyimpan info.json per drama dan all_dramas.json secara bertahap (aman di-Ctrl+C & dilanjutkan kapan saja)

Contoh:
  python run.py                                # download SEMUA judul + cover + semua episode MP4
  python run.py --list                         # tampilkan daftar semua judul saja
  python run.py --no-video                     # ambil semua judul, deskripsi, cover, & info episode tanpa MP4
  python run.py --drama 2119704916179308545    # download 1 drama tertentu sampai tamat
  python run.py --search "wolf"                # cari & download drama sesuai kata kunci
  python run.py --pages 2 --page-size 15       # batasi hanya N halaman pertama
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
    "X-App-Platform": "H5",
    "X-App-Locale": "en",
})


def api(path, params=None, method="GET", json_body=None, retries=4):
    for i in range(retries):
        try:
            r = session.request(method, BASE + path, params=params, json=json_body, timeout=30)
            r.raise_for_status()
            js = r.json()
            if str(js.get("code")) != "0":
                raise RuntimeError(f"API error ({js.get('code')}): {js.get('message')}")
            return js["data"]
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else 0
            if i == retries - 1 or (400 <= code < 500 and code != 429):
                raise
            wait = 2 * (i + 1)
            print(f"  ! retry API {path} ({i + 1}/{retries - 1}): {e}")
            time.sleep(wait)
        except Exception as e:
            if i == retries - 1:
                raise
            wait = 2 * (i + 1)
            print(f"  ! retry API {path} ({i + 1}/{retries - 1}): {e}")
            time.sleep(wait)


def safe_name(s, maxlen=100):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", s or "").strip().rstrip(".")
    return s[:maxlen].strip() or "untitled"


def save_json_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def download_once(url, path, chunk=1 << 20):
    tmp = path + ".part"
    with session.get(url, stream=True, timeout=(30, 120)) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        last = -1
        with open(tmp, "wb") as f:
            for b in r.iter_content(chunk):
                if not b:
                    continue
                f.write(b)
                done += len(b)
                if total:
                    pct = done * 100 // total
                    if pct != last:
                        last = pct
                        mb_done = done / (1024 * 1024)
                        mb_tot = total / (1024 * 1024)
                        sys.stdout.write(
                            f"\r    -> {os.path.basename(path)} {pct}% ({mb_done:.1f}/{mb_tot:.1f} MB)"
                        )
                        sys.stdout.flush()
        if done == 0:
            raise IOError("File kosong (0 bytes)")
        if total and done != total:
            raise IOError(f"Download terputus ({done}/{total} bytes)")
    os.replace(tmp, path)
    if total:
        print()
    return True


def download(url_or_getter, path, retries=5):
    """
    url_or_getter bisa berupa string URL atau fungsi () -> URL
    (agar URL video yang expired otomatis di-refresh saat retry).
    """
    if os.path.exists(path) and os.path.getsize(path) > 0:
        print(f"    = sudah ada: {os.path.basename(path)} ({os.path.getsize(path) / (1024 * 1024):.1f} MB)")
        return True
    tmp = path + ".part"
    for i in range(retries):
        try:
            url = url_or_getter(i) if callable(url_or_getter) else url_or_getter
            if not url:
                raise RuntimeError("URL kosong")
            return download_once(url, path)
        except Exception as e:
            print(f"\n    ! gagal download {os.path.basename(path)} (percobaan {i + 1}/{retries}): {e}")
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            if i < retries - 1:
                time.sleep(3 * (i + 1))
    return False


def list_dramas_page(page=1, size=50, keyword=None):
    data = api("/theater/dramas", {"pageNo": page, "pageSize": size, "keyword": keyword})
    records = [rec["drama"] for rec in data.get("records", []) if rec.get("drama")]
    return records, int(data.get("total") or 0)


def fetch_all_dramas(keyword=None, max_pages=None, page_size=50):
    dramas = []
    seen = set()
    pg = 1
    reported_total = 0
    while True:
        if max_pages is not None and pg > max_pages:
            break
        batch, total = list_dramas_page(pg, page_size, keyword)
        if total:
            reported_total = total
        if not batch:
            break
        new = []
        for d in batch:
            if d["id"] not in seen:
                seen.add(d["id"])
                new.append(d)
        if not new:
            break
        dramas.extend(new)
        print(f"[Katalog] Halaman {pg}: terkumpul {len(dramas)}/{reported_total or '?'} judul")
        if reported_total and len(dramas) >= reported_total and max_pages is None:
            break
        pg += 1
    return dramas


def parse_range(spec, maxn):
    if not spec:
        return set(range(1, maxn + 1))
    nums = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            nums.update(range(int(a), int(b) + 1))
        else:
            nums.add(int(part))
    return nums


def merge_drama_meta(catalog_meta, detail_meta, drama_id):
    c = catalog_meta or {}
    d = detail_meta or {}
    return {
        "id": str(d.get("id") or c.get("id") or drama_id),
        "name": (d.get("name") or c.get("name") or "").strip(),
        "description": (d.get("description") or c.get("description") or "").strip(),
        "coverUrl": (d.get("coverUrl") or c.get("coverUrl") or "").strip(),
        "tags": d.get("tags") if d.get("tags") else (c.get("tags") or []),
        "totalEpisodes": d.get("totalEpisodes") or c.get("totalEpisodes") or 0,
        "sourceTotalEpisodes": d.get("sourceTotalEpisodes") or c.get("sourceTotalEpisodes") or 0,
    }


def scrape_drama(drama_id, episodes_spec=None, download_video=True, catalog_meta=None, index_label=""):
    d = api(f"/dramas/{drama_id}")
    detail_drama = d.get("drama", d) if isinstance(d, dict) else {}
    drama = merge_drama_meta(catalog_meta, detail_drama, drama_id)

    title = drama["name"] or str(drama_id)
    prefix = f"[{index_label}] " if index_label else ""
    print(f"\n=== {prefix}{title} ({drama_id}) ===")
    if not drama["name"] or not drama["description"] or not drama["coverUrl"]:
        print(f"  ! Peringatan metadata belum lengkap: title={bool(drama['name'])}, "
              f"desc={bool(drama['description'])}, cover={bool(drama['coverUrl'])}")

    folder = os.path.join(OUT_DIR, safe_name(f"{title} [{drama_id}]"))
    os.makedirs(folder, exist_ok=True)
    info_path = os.path.join(folder, "info.json")

    old_episodes = {}
    if os.path.exists(info_path):
        try:
            with open(info_path, encoding="utf-8") as f:
                old = json.load(f)
            old_episodes = {e["episode"]: e for e in old.get("episodes", []) if "episode" in e}
        except Exception:
            old_episodes = {}

    # Download cover utama drama
    cover_file = None
    if drama["coverUrl"]:
        ext = os.path.splitext(drama["coverUrl"].split("?")[0])[1] or ".webp"
        cover_name = "cover" + ext
        cover_path = os.path.join(folder, cover_name)

        def fresh_cover_url(_attempt=0):
            latest = api(f"/dramas/{drama_id}")
            ld = latest.get("drama", latest) if isinstance(latest, dict) else {}
            return ld.get("coverUrl") or drama["coverUrl"]

        if download(fresh_cover_url, cover_path):
            cover_file = cover_name

    eps = sorted(api(f"/dramas/{drama_id}/episodes"), key=lambda x: x["episodeNumber"])
    total_eps = drama["totalEpisodes"] or len(eps)
    wanted = parse_range(episodes_spec, max(total_eps, len(eps)))

    result = {
        "id": str(drama_id),
        "title": title,
        "description": drama["description"],
        "cover": drama["coverUrl"],
        "coverFile": cover_file,
        "tags": drama["tags"],
        "totalEpisodes": total_eps,
        "episodes": [],
    }

    episodes_by_num = dict(old_episodes)

    def flush_info():
        result["episodes"] = [episodes_by_num[k] for k in sorted(episodes_by_num)]
        save_json_atomic(info_path, result)

    flush_info()

    ok_count = 0
    for ep in eps:
        n = ep["episodeNumber"]
        if n not in wanted:
            continue

        mp4_name = f"EP{n:03d}.mp4"
        mp4_path = os.path.join(folder, mp4_name)
        already_downloaded = os.path.exists(mp4_path) and os.path.getsize(mp4_path) > 0
        prev = episodes_by_num.get(n, {})

        info = {
            "episode": n,
            "id": ep["id"],
            "durationMs": ep.get("durationMs"),
            "locked": ep.get("locked", False),
            "requiresMembership": ep.get("requiresMembership", False),
            "videoUrl": prev.get("videoUrl"),
            "cover": prev.get("cover"),
            "videoUrlExpiresAt": prev.get("videoUrlExpiresAt"),
            "file": mp4_name if already_downloaded else None,
        }

        # Jika file MP4 sudah ada di disk dan metadata episode sudah tercatat, lewati panggilan playback
        if download_video and already_downloaded and info.get("cover"):
            print(f"  Ep {n:03d}/{total_eps:03d}: = sudah lengkap ({os.path.getsize(mp4_path) / (1024 * 1024):.1f} MB)")
            episodes_by_num[n] = info
            ok_count += 1
            continue

        if ep.get("locked"):
            try:
                api(f"/dramas/{drama_id}/episodes/{n}/unlock", method="POST")
                info["locked"] = False
            except Exception:
                pass

        last_pb = {}

        def fetch_playback_url():
            nonlocal last_pb
            last_pb = api(f"/dramas/{drama_id}/episodes/{n}/playback")
            info.update({
                "videoUrl": last_pb.get("videoUrl"),
                "cover": last_pb.get("coverUrl"),
                "videoUrlExpiresAt": last_pb.get("videoUrlExpiresAt"),
            })
            return last_pb.get("videoUrl")

        try:
            video_url = fetch_playback_url()
        except Exception as e:
            print(f"  Ep {n:03d}/{total_eps:03d}: ! gagal ambil playback ({e})")
            episodes_by_num[n] = info
            flush_info()
            continue

        def url_for_attempt(attempt_idx=0):
            if attempt_idx == 0 and info.get("videoUrl"):
                return info["videoUrl"]
            return fetch_playback_url()

        if download_video:
            if not already_downloaded:
                print(f"  Ep {n:03d}/{total_eps:03d}: download MP4...")
            ok = download(url_for_attempt, mp4_path)
            info["file"] = mp4_name if ok else None
            if ok:
                ok_count += 1
        else:
            print(f"  Ep {n:03d}/{total_eps:03d}: metadata OK")
            ok_count += 1

        episodes_by_num[n] = info
        flush_info()
        time.sleep(0.2)

    print(f"  Selesai {title}: {ok_count}/{len(wanted)} episode siap -> {folder}")
    return result


def update_all_dramas_index(out_dir, drama_result):
    index_path = os.path.join(out_dir, "all_dramas.json")
    existing = {}
    if os.path.exists(index_path):
        try:
            with open(index_path, encoding="utf-8") as f:
                for item in json.load(f):
                    if isinstance(item, dict) and item.get("id"):
                        existing[str(item["id"])] = item
        except Exception:
            existing = {}
    existing[str(drama_result["id"])] = drama_result
    save_json_atomic(index_path, list(existing.values()))


def main():
    global OUT_DIR
    p = argparse.ArgumentParser(description="SwayDrama scraper (default: download SEMUA judul & episode)")
    p.add_argument("--drama", help="ID drama tertentu (pisahkan koma untuk beberapa)")
    p.add_argument("--list", action="store_true", help="tampilkan daftar drama saja tanpa download")
    p.add_argument("--search", help="filter kata kunci pencarian")
    p.add_argument("--all", action="store_true", default=True,
                   help="ambil SEMUA judul dari seluruh halaman (aktif secara default)")
    p.add_argument("--pages", type=int, default=None,
                   help="batasi jumlah halaman theater (jika tidak diisi, ambil SEMUA halaman)")
    p.add_argument("--page-size", type=int, default=50)
    p.add_argument("--episodes", help="batasi episode, contoh: 1-10 atau 1,3,5 (default: semua episode)")
    p.add_argument("--no-video", action="store_true", help="ambil metadata + cover saja tanpa download MP4")
    p.add_argument("--out", default=OUT_DIR)
    a = p.parse_args()

    OUT_DIR = a.out
    os.makedirs(OUT_DIR, exist_ok=True)

    catalog_by_id = {}
    if a.drama:
        ids = [x.strip() for x in a.drama.split(",") if x.strip()]
    else:
        dramas = fetch_all_dramas(keyword=a.search, max_pages=a.pages, page_size=a.page_size)
        catalog_by_id = {str(d["id"]): d for d in dramas}
        if a.list:
            for idx, d in enumerate(dramas, 1):
                desc_len = len((d.get("description") or "").strip())
                cov_ok = "cover:OK" if d.get("coverUrl") else "cover:EMPTY"
                print(f"{idx:02d}. {d['id']} | {d['name']} | {d.get('totalEpisodes')} eps | "
                      f"desc:{desc_len} chars | {cov_ok}")
            print(f"\nTotal: {len(dramas)} judul drama.")
            return
        ids = [str(d["id"]) for d in dramas]

    print(f"\nMulai memproses {len(ids)} judul drama...")
    failed_dramas = []
    for idx, did in enumerate(ids, 1):
        try:
            res = scrape_drama(
                did,
                episodes_spec=a.episodes,
                download_video=not a.no_video,
                catalog_meta=catalog_by_id.get(str(did)),
                index_label=f"{idx}/{len(ids)}",
            )
            update_all_dramas_index(OUT_DIR, res)
        except Exception as e:
            print(f"\n  !! Gagal memproses drama {did}: {e}")
            failed_dramas.append((did, str(e)))

    print(f"\n=== SELESAI: {len(ids) - len(failed_dramas)}/{len(ids)} judul berhasil diproses ===")
    if failed_dramas:
        print("Judul yang gagal (jalankan ulang script untuk melanjutkan):")
        for did, err in failed_dramas:
            print(f"  - {did}: {err}")


if __name__ == "__main__":
    main()
