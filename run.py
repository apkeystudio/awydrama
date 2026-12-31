"""
SwayDrama pipeline (all-in-one)
- Download metadata + cover + episode MP4 dari https://app.swaydrama.com
- Kompres otomatis MP4 besar (> 100 MB) menjadi <= 80 MB (butuh ffmpeg + ffprobe)
- Upload cover -> ImageKit, video -> Cloudinary, drama + episode -> KlipX
- Hapus file lokal yang sudah selesai diupload (kecuali --keep-files)
- Semua progres download/upload disimpan di output/state.json, jadi drama/episode
  yang sudah selesai tidak akan didownload atau diupload ulang (anti-duplikat).

Contoh:
  python run.py                                # full pipeline untuk SEMUA drama
  python run.py --list                         # tampilkan daftar semua judul saja
  python run.py --drama 2119704916179308545    # proses 1 drama tertentu
  python run.py --search "wolf"                # cari & proses drama sesuai kata kunci
  python run.py --pages 2 --page-size 15       # batasi hanya N halaman pertama
  python run.py --no-upload                    # download + kompres saja (file disimpan)
  python run.py --no-video                     # metadata + cover saja tanpa MP4
  python run.py --keep-files                   # jangan hapus file setelah upload
  python run.py --episodes 1-10                # batasi episode
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime

import requests

HERE = os.path.dirname(os.path.abspath(__file__))

BASE = "https://app.swaydrama.com/api/v1/app"
OUT_DIR = os.path.join(HERE, "output")
STATE_PATH = os.path.join(OUT_DIR, "state.json")
MB = 1024 * 1024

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

STATE = {"version": 1, "updatedAt": None, "dramas": {}}
CONFIG = None
_categories = None


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


# ===================== tampilan CLI =====================

def _enable_ansi():
    if os.name != "nt":
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
            return True
    except Exception:
        pass
    return False


class Dashboard:
    """Tampilan progres per drama + tabel drama yang sudah selesai."""
    STAGES = [
        ("download", "download"),
        ("compress", "compress"),
        ("upload", "upload"),
        ("klipx", "upload klipx"),
    ]

    def __init__(self, enabled=True):
        self.tty = bool(enabled and sys.stdout.isatty())
        if self.tty:
            _enable_ansi()
        self.drama = None
        self.total = 0
        self.stages = {}
        self.rows = []
        self.row_ids = set()
        self.message = None
        self.last_lines = 0

    # ---------- API state ----------
    def load_completed_from_state(self, dramas):
        for did, ds in (dramas or {}).items():
            total = int(ds.get("totalEpisodes") or 0)
            eps = ds.get("episodes") or {}
            posted = sum(1 for e in eps.values() if e.get("posted"))
            if total > 0 and (ds.get("completed") or posted >= total):
                self.add_completed_row(str(did), ds.get("title") or str(did), total, total)
        self.render()

    def start_drama(self, drama_id, title, total, initial=None):
        self.drama = {"id": str(drama_id), "title": title}
        self.total = max(0, int(total))
        self.stages = {}
        initial = initial or {}
        for key, _label in self.STAGES:
            done = int(initial.get(key, 0) or 0)
            self.stages[key] = {
                "done": max(0, min(done, self.total)),
                "current": 0,
            }
        self.message = None
        self.render()

    def stage_start(self, key, index):
        if not self.drama or key not in self.stages:
            return
        self.stages[key]["current"] = max(1, int(index))
        self.render()

    def stage_done(self, key):
        if not self.drama or key not in self.stages:
            return
        st = self.stages[key]
        if st["done"] < self.total:
            st["done"] += 1
        self.render()

    def log(self, msg):
        msg = " ".join(str(msg).split())
        if not msg:
            return
        if not self.tty:
            print(msg)
            return
        self.message = msg
        self.render()

    def add_completed_row(self, drama_id, title, total, done):
        self._add_row(drama_id, title, {
            key: (done, total, "Selesai") for key, _label in self.STAGES
        }, "Selesai")

    def finish_drama(self, drama_id, title, status="Selesai"):
        total = self.total
        if self.drama and self.drama["id"] == str(drama_id):
            if status == "Selesai":
                counts = {key: (total, total, "Selesai") for key, _label in self.STAGES}
            else:
                counts = {}
                for key, _label in self.STAGES:
                    done = self.stages.get(key, {}).get("done", 0)
                    counts[key] = (done, total,
                                   "Selesai" if total and done >= total else "Proses")
        else:
            counts = {key: (0, total, "Proses") for key, _label in self.STAGES}
        self._add_row(drama_id, title, counts, status)
        self.drama = None
        self.total = 0
        self.stages = {}
        self.message = None
        self.render()

    def abort_current(self, drama_id, title, error):
        if not self.tty:
            print(f"GAGAL {title}: {error}")
            return
        if self.drama and self.drama["id"] == str(drama_id):
            self.message = str(error)
            self.finish_drama(drama_id, title, status="Gagal")
        else:
            counts = {key: (0, 0, "-") for key, _label in self.STAGES}
            self._add_row(drama_id, title, counts, "Gagal")
            self.message = str(error)
            self.render()

    def _add_row(self, drama_id, title, counts, status):
        did = str(drama_id)
        row = {"id": did, "title": title, "counts": counts, "status": status}
        if did in self.row_ids:
            for i, old in enumerate(self.rows):
                if old["id"] == did:
                    self.rows[i] = row
                    break
        else:
            self.rows.append(row)
            self.row_ids.add(did)

    # ---------- render ----------
    def _table_lines(self):
        headers = ["No", "Judul", "Download", "Compress", "Upload", "KlipX", "Status"]
        body = []
        for i, row in enumerate(self.rows, 1):
            title = row["title"]
            if len(title) > 42:
                title = title[:39] + "..."
            vals = [str(i), title]
            for key, _label in self.STAGES:
                done, total, status = row["counts"].get(key, (0, 0, "-"))
                vals.append(f"{done}/{total} {status}")
            vals.append(row["status"])
            body.append(vals)
        widths = [len(h) for h in headers]
        for vals in body:
            for i, v in enumerate(vals):
                widths[i] = max(widths[i], len(v))
        border = "+" + "+".join("-" * (w + 2) for w in widths) + "+"

        def fmt(vals):
            return "|" + "|".join(f" {str(v).ljust(widths[i])} " for i, v in enumerate(vals)) + "|"

        lines = [border, fmt(headers), border]
        if body:
            lines.extend(fmt(v) for v in body)
        else:
            lines.append(fmt(["", "(belum ada drama selesai)"] + [""] * (len(headers) - 2)))
        lines.append(border)
        return lines

    def render(self):
        if not self.tty:
            return
        lines = []
        if self.drama:
            title = self.drama["title"]
            lines.append(f"Nama : {title}")
            for key, label in self.STAGES:
                st = self.stages.get(key, {"done": 0, "current": 0})
                done = st["done"]
                status = "Selesai" if self.total and done >= self.total else "Proses"
                if status == "Selesai":
                    shown = self.total
                else:
                    shown = max(done, st.get("current", 0))
                lines.append(f"{label:<12} [{title}] {shown}/{self.total} ({status})")
            if self.message:
                lines.append(f"Info         {self.message}")
        elif self.message:
            lines.append(f"Info         {self.message}")
        lines.append("")
        lines.extend(self._table_lines())

        out = []
        if self.last_lines:
            out.append(f"\x1b[{self.last_lines}A")
        height = max(len(lines), self.last_lines)
        for i in range(height):
            line = lines[i] if i < len(lines) else ""
            out.append("\x1b[2K" + line + "\r\n")
        sys.stdout.write("".join(out))
        sys.stdout.flush()
        self.last_lines = height

    def finalize(self):
        if self.tty:
            self.drama = None
            self.message = None
            self.stages = {}
            self.render()
        else:
            print("\n=== TABEL DRAMA SELESAI ===")
            for line in self._table_lines():
                print(line)


UI = None


def ui_log(msg):
    if UI is not None:
        UI.log(msg)
    else:
        print(msg)


# ===================== util umum =====================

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
            ui_log(f"retry API {path} ({i + 1}/{retries - 1}): {e}")
            time.sleep(wait)
        except Exception as e:
            if i == retries - 1:
                raise
            wait = 2 * (i + 1)
            ui_log(f"retry API {path} ({i + 1}/{retries - 1}): {e}")
            time.sleep(wait)


def safe_name(s, maxlen=100):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", s or "").strip().rstrip(".")
    return s[:maxlen].strip() or "untitled"


def slugify(s):
    s = re.sub(r"[^a-zA-Z0-9]+", "-", s or "").strip("-").lower()
    return s or "drama"


def load_json(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def save_state():
    STATE["updatedAt"] = now_iso()
    os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
    save_json_atomic(STATE_PATH, STATE)


def state_rel(path):
    try:
        return os.path.relpath(os.path.abspath(path), HERE)
    except ValueError:
        return os.path.abspath(path)


def state_abs(path):
    if not path:
        return path
    return path if os.path.isabs(path) else os.path.join(HERE, path)


def remove_file(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
            return True
    except OSError as e:
        ui_log(f"gagal hapus {path}: {e}")
    return False


# ===================== download =====================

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
        if done == 0:
            raise IOError("File kosong (0 bytes)")
        if total and done != total:
            raise IOError(f"Download terputus ({done}/{total} bytes)")
    os.replace(tmp, path)
    return True


def download(url_or_getter, path, retries=5):
    """
    url_or_getter bisa berupa string URL atau fungsi () -> URL
    (agar URL video yang expired otomatis di-refresh saat retry).
    """
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return True
    tmp = path + ".part"
    for i in range(retries):
        try:
            url = url_or_getter(i) if callable(url_or_getter) else url_or_getter
            if not url:
                raise RuntimeError("URL kosong")
            return download_once(url, path)
        except Exception as e:
            ui_log(f"gagal download {os.path.basename(path)} ({i + 1}/{retries}): {e}")
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            if i < retries - 1:
                time.sleep(3 * (i + 1))
    return False


# ===================== katalog SwayDrama =====================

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


# ===================== kompres video (ffmpeg) =====================

AUDIO_KBPS = 128
PRESET = "medium"


def fmt_mb(n):
    return f"{n / MB:.1f} MB"


def parse_fps(s):
    try:
        if "/" in s:
            a, b = s.split("/", 1)
            b = float(b)
            return float(a) / b if b else 30.0
        return float(s) or 30.0
    except (ValueError, ZeroDivisionError):
        return 30.0


def probe(path):
    cmd = ["ffprobe", "-v", "error", "-print_format", "json",
           "-show_format", "-show_streams", path]
    p = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError(f"ffprobe gagal: {p.stderr.strip()[:300]}")
    data = json.loads(p.stdout)
    streams = data.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v:
        raise RuntimeError("tidak ada stream video")
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    try:
        duration = float(data.get("format", {}).get("duration") or v.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    if duration <= 0:
        raise RuntimeError("durasi video tidak diketahui")
    width = int(v.get("width") or 0)
    height = int(v.get("height") or 0)
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd:
            try:
                if abs(int(float(sd["rotation"]))) % 180 == 90:
                    width, height = height, width
            except (TypeError, ValueError):
                pass
    tags = v.get("tags", {}) or {}
    try:
        if abs(int(float(tags.get("rotate", 0)))) % 180 == 90:
            width, height = height, width
    except (TypeError, ValueError):
        pass
    fps = parse_fps(v.get("avg_frame_rate") or v.get("r_frame_rate") or "30/1")
    return {"duration": duration, "width": width, "height": height,
            "fps": fps, "has_audio": has_audio}


def scaled_dims(w, h, cap):
    long_side = max(w, h)
    if long_side <= cap:
        return w, h
    s = cap / long_side
    nw = max(2, int(round(w * s / 2)) * 2)
    nh = max(2, int(round(h * s / 2)) * 2)
    return nw, nh


def plan(info, target_bytes):
    dur = info["duration"]
    w, h, fps = info["width"], info["height"], info["fps"]
    budget_bps = target_bytes * 8 * 0.97
    audio_bps = AUDIO_KBPS * 1000 if info["has_audio"] else 0
    video_bps = budget_bps - audio_bps * dur
    v_kbps = max(100.0, video_bps / dur / 1000.0)

    max_cap = min(max(w, h), 1920)
    cap = max_cap
    nw, nh = scaled_dims(w, h, cap)
    for candidate in [1920, 1280, 960, 720]:
        if candidate > max_cap:
            continue
        cw, ch = scaled_dims(w, h, candidate)
        bpp = (v_kbps * 1000.0) / max(1, cw * ch * fps)
        if bpp >= 0.045:
            break
        cap, nw, nh = candidate, cw, ch
    vf = None
    if (nw, nh) != (w, h):
        vf = (f"scale='if(gte(iw,ih),min(iw,{cap}),-2)':'if(gte(iw,ih),-2,min(ih,{cap}))'")
    return v_kbps, vf, (nw, nh)


def run_ffmpeg(cmd, duration, label):
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
        errors="replace", bufsize=1,
    )
    errs = []
    skip_prefix = ("frame=", "fps=", "stream_", "bitrate=", "total_size=",
                   "out_time=", "dup_frames=", "drop_frames=", "speed=",
                   "progress=")
    try:
        for raw in proc.stdout:
            line = raw.strip()
            if line and not line.startswith(skip_prefix):
                errs.append(line)
    finally:
        proc.wait()
    if proc.returncode != 0:
        detail = " | ".join(errs[-5:])[:500]
        raise RuntimeError(f"ffmpeg gagal (exit {proc.returncode}): {detail}")


def encode_two_pass(src, dst, info, v_kbps, vf, passlog):
    v = max(100, int(v_kbps))
    base = ["ffmpeg", "-y", "-hide_banner", "-nostats", "-loglevel", "error",
            "-progress", "pipe:1", "-i", src, "-map", "0:v:0"]
    vopts = ["-c:v", "libx264", "-preset", PRESET, "-b:v", f"{v}k",
             "-maxrate", f"{int(v * 1.5)}k", "-bufsize", f"{int(v * 2)}k",
             "-pix_fmt", "yuv420p", "-passlogfile", passlog]
    if vf:
        vopts += ["-vf", vf]

    cmd1 = base + vopts + ["-pass", "1", "-an", "-f", "null", "-"]
    run_ffmpeg(cmd1, info["duration"], "pass 1/2")

    cmd2 = base + vopts + ["-pass", "2"]
    if info["has_audio"]:
        cmd2 += ["-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k"]
    else:
        cmd2 += ["-an"]
    cmd2 += ["-movflags", "+faststart", dst]
    run_ffmpeg(cmd2, info["duration"], "pass 2/2")


def compress_one(path, target_bytes):
    """Kompres satu file di tempat. Return (ukuran_awal, ukuran_akhir)."""
    size = os.path.getsize(path)
    info = probe(path)
    tmp_out = path + ".compressing.mp4"
    passlog_dir = tempfile.mkdtemp(prefix="compress_")
    passlog = os.path.join(passlog_dir, "ffpass")
    start = time.time()
    out_size = size
    try:
        attempt_target = target_bytes
        for attempt in range(1, 4):
            kbps, vf, dims = plan(info, attempt_target)
            encode_two_pass(path, tmp_out, info, kbps, vf, passlog)
            out_size = os.path.getsize(tmp_out)
            if out_size <= target_bytes:
                break
            ratio = (target_bytes / out_size) * 0.97
            new_target = int(attempt_target * ratio)
            if new_target < 100 * 1024 or new_target == attempt_target:
                raise RuntimeError(
                    f"hasil tetap {fmt_mb(out_size)} (di atas target {fmt_mb(target_bytes)})")
            attempt_target = new_target
        else:
            raise RuntimeError(
                f"hasil tetap {fmt_mb(out_size)} setelah 3 percobaan "
                f"(target {fmt_mb(target_bytes)})")

        out_info = probe(tmp_out)
        diff = abs(out_info["duration"] - info["duration"])
        if diff > max(2.0, info["duration"] * 0.02):
            raise RuntimeError(
                f"durasi hasil tidak cocok ({out_info['duration']:.1f}s vs "
                f"{info['duration']:.1f}s)")

        os.replace(tmp_out, path)
        return size, out_size
    finally:
        shutil.rmtree(passlog_dir, ignore_errors=True)
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass


# ===================== upload: config & helper =====================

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
            ui_log(f"retry ({e})")
            time.sleep(wait)


def load_config():
    global CONFIG, _categories
    if CONFIG is not None:
        return CONFIG
    cloud_path = os.path.join(HERE, "conector_cloud.json")
    klipx_path = os.path.join(HERE, "conector_klipx.json")
    if not os.path.exists(cloud_path):
        raise RuntimeError(f"Config tidak ditemukan: {cloud_path}")
    if not os.path.exists(klipx_path):
        raise RuntimeError(f"Config tidak ditemukan: {klipx_path}")
    cloud = load_json(cloud_path)["storage_providers"]
    klipx = load_json(klipx_path)["klipx"]
    CONFIG = {"cloudinary": cloud["cloudinary"], "imagekit": cloud["imagekit"], "klipx": klipx}
    _categories = None
    return CONFIG


# ---------------- Cloudinary (video) ----------------
_video_limit = None


def cloudinary_video_limit():
    global _video_limit
    if _video_limit is None:
        cfg = load_config()
        cld = cfg["cloudinary"]
        _video_limit = 100 * MB
        try:
            r = requests.get(f"https://api.cloudinary.com/v1_1/{cld['cloud_name']}/usage",
                             auth=(cld["api_key"], cld["api_secret"]), timeout=30)
            if r.ok:
                _video_limit = int(r.json().get("media_limits", {}).get("video_max_size_bytes")
                                   or _video_limit)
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
    cld = load_config()["cloudinary"]
    url = f"https://api.cloudinary.com/v1_1/{cld['cloud_name']}/video/upload"
    size = os.path.getsize(path)
    limit = cloudinary_video_limit()
    if size > limit:
        raise NonRetryableError(
            f"{os.path.basename(path)} terlalu besar untuk Cloudinary "
            f"({size / MB:.1f} MB > batas {limit / MB:.1f} MB). "
            f"Perkecil/transcode dulu atau upgrade plan Cloudinary.")
    ts = str(int(time.time()))
    params = {"folder": folder, "overwrite": "true", "public_id": public_id, "timestamp": ts}
    to_sign = "&".join(f"{k}={params[k]}" for k in sorted(params))
    sig = hashlib.sha1((to_sign + cld["api_secret"]).encode()).hexdigest()
    data = {**params, "api_key": cld["api_key"], "signature": sig}

    chunk = 20 * MB
    if size <= chunk:
        with open(path, "rb") as f:
            r = requests.post(url, data=data, files={"file": f}, timeout=600)
    else:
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
    ik = load_config()["imagekit"]
    url = "https://upload.imagekit.io/api/v1/files/upload"
    data = {"fileName": file_name, "folder": folder, "useUniqueFileName": "false",
            "overwriteFile": "true"}
    auth = (ik["private_key"], "")
    if os.path.exists(path_or_url):
        with open(path_or_url, "rb") as f:
            r = requests.post(url, data=data, files={"file": (file_name, f)}, auth=auth, timeout=120)
    else:
        r = requests.post(url, data={**data, "file": path_or_url}, auth=auth, timeout=120)
    r.raise_for_status()
    return r.json()["url"]


# ---------------- KlipX API ----------------
_kx_session = None


def kx_session():
    global _kx_session
    if _kx_session is None:
        klipx = load_config()["klipx"]
        _kx_session = requests.Session()
        _kx_session.headers.update({"x-api-key": klipx["api_key"], "Content-Type": "application/json"})
    return _kx_session


def kx_req(method, path, **kw):
    klipx = load_config()["klipx"]
    base = klipx["url_endpoint"].rstrip("/")
    r = kx_session().request(method, base + path, timeout=60, **kw)
    try:
        js = r.json()
    except ValueError:
        js = {"raw": r.text}
    if r.status_code >= 400 or js.get("success") is False:
        raise RuntimeError(f"KlipX {method} {path} -> {r.status_code}: {js}")
    return js


def ensure_categories(tags):
    global _categories
    if _categories is None:
        _categories = {c["slug"] for c in kx_req("GET", "/drama/category").get("data", [])}
    slugs = []
    for t in tags or []:
        name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", t).strip()
        slug = slugify(name)
        if slug not in _categories:
            kx_req("POST", "/drama/category", json={"name": name, "slug": slug, "is_menu": 0})
            _categories.add(slug)
            ui_log(f"kategori baru: {name}")
        slugs.append(slug)
    return slugs


def find_uuid(js):
    d = js.get("data", js)
    if isinstance(d, list) and d:
        d = d[0]
    return (d or {}).get("uuid") or js.get("uuid")


# ===================== state / anti-duplikat =====================

def load_state():
    global STATE
    os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
    data = load_json(STATE_PATH)
    if not isinstance(data, dict) or "dramas" not in data:
        data = {"version": 1, "updatedAt": None, "dramas": {}}
    STATE = data


def get_drama_state(did, folder=None):
    ds = STATE["dramas"].setdefault(str(did), {"id": str(did), "episodes": {}})
    ds.setdefault("episodes", {})
    if folder and not ds.get("_legacy_migrated"):
        migrate_legacy_state(folder, ds)
    return ds


def migrate_legacy_state(folder, ds):
    """Ambil state lama (upload_state.json per folder) kalau ada, agar tidak upload ulang."""
    ds["_legacy_migrated"] = True
    legacy_path = os.path.join(folder, "upload_state.json")
    legacy = load_json(legacy_path)
    if not isinstance(legacy, dict):
        return
    if legacy.get("cover_url") and not ds.get("cover_url"):
        ds["cover_url"] = legacy["cover_url"]
    if legacy.get("drama_uuid") and not ds.get("drama_uuid"):
        ds["drama_uuid"] = legacy["drama_uuid"]
    for k, e in (legacy.get("episodes") or {}).items():
        if not isinstance(e, dict):
            continue
        ne = ds["episodes"].setdefault(str(k), {"episode": int(k)})
        for field in ("video_url", "posted"):
            if e.get(field) and not ne.get(field):
                ne[field] = e[field]
                if field == "video_url":
                    ne["uploaded_at"] = now_iso()
                if field == "posted":
                    ne["posted_at"] = now_iso()


def write_legacy_state_files(folder, ds, result):
    """Tulis info.json + upload_state.json (metadata saja) agar kompatibel & mudah dicek."""
    try:
        os.makedirs(folder, exist_ok=True)
        save_json_atomic(os.path.join(folder, "info.json"), result)
        save_json_atomic(os.path.join(folder, "upload_state.json"), {
            "cover_url": ds.get("cover_url"),
            "drama_uuid": ds.get("drama_uuid"),
            "episodes": ds.get("episodes", {}),
        })
    except OSError as e:
        ui_log(f"gagal tulis metadata lokal: {e}")


def update_all_dramas_index(drama_result):
    index_path = os.path.join(OUT_DIR, "all_dramas.json")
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


def build_result(info, ds):
    eps = []
    for k in sorted(ds.get("episodes", {}), key=lambda x: int(x)):
        e = ds["episodes"][k]
        eps.append({
            "episode": e.get("episode", int(k)),
            "id": e.get("episode_id"),
            "durationMs": e.get("durationMs"),
            "locked": e.get("locked", False),
            "requiresMembership": e.get("requiresMembership", False),
            "videoUrl": e.get("source_video_url"),
            "cover": e.get("source_cover"),
            "videoUrlExpiresAt": e.get("source_video_url_expires_at"),
            "file": e.get("file"),
            "cloudinary_url": e.get("video_url"),
            "posted": bool(e.get("posted")),
        })
    return {
        "id": str(info["id"]),
        "title": info["title"],
        "description": info["description"],
        "cover": info["cover"],
        "coverFile": info.get("coverFile"),
        "tags": info["tags"],
        "totalEpisodes": info["totalEpisodes"],
        "episodes": eps,
    }


# ===================== proses 1 drama =====================

def process_drama(drama_id, a, catalog_meta=None, index_label=""):
    d = api(f"/dramas/{drama_id}")
    detail_drama = d.get("drama", d) if isinstance(d, dict) else {}
    drama = merge_drama_meta(catalog_meta, detail_drama, drama_id)

    title = drama["name"] or str(drama_id)
    if not drama["name"] or not drama["description"] or not drama["coverUrl"]:
        ui_log(f"metadata belum lengkap untuk {title} ({drama_id})")

    folder = os.path.join(OUT_DIR, safe_name(f"{title} [{drama_id}]"))
    os.makedirs(folder, exist_ok=True)
    slug = slugify(title)
    asset_key = f"{slug}-{drama_id}"

    eps = sorted(api(f"/dramas/{drama_id}/episodes"), key=lambda x: x["episodeNumber"])
    total_eps = drama["totalEpisodes"] or len(eps)
    wanted = parse_range(a.episodes, max(total_eps, len(eps)))
    wanted_eps = [ep for ep in eps if ep["episodeNumber"] in wanted]
    total_ui = len(wanted_eps)

    ds = get_drama_state(drama_id, folder)
    ds.update({
        "id": str(drama_id),
        "title": title,
        "slug": slug,
        "description": drama["description"],
        "cover_source": drama["coverUrl"],
        "tags": drama["tags"],
        "totalEpisodes": total_eps,
    })

    result_info = {
        "id": str(drama_id),
        "title": title,
        "description": drama["description"],
        "cover": drama["coverUrl"],
        "coverFile": ds.get("cover_file"),
        "tags": drama["tags"],
        "totalEpisodes": total_eps,
        "episodes": [],
    }

    # Cek apakah semua episode yang diminta sudah posted (anti-download ulang)
    pending_eps = [ep for ep in wanted_eps
                   if not ds["episodes"].get(str(ep["episodeNumber"]), {}).get("posted")]
    need_drama_create = not a.no_upload and not ds.get("drama_uuid")
    need_cover_upload = not a.no_upload and not ds.get("cover_url")

    if not pending_eps and not need_drama_create and not need_cover_upload:
        # Sudah selesai: langsung masuk tabel, tanpa transisi/progres.
        result_info["coverFile"] = ds.get("cover_file")
        update_all_dramas_index(build_result(result_info, ds))
        if UI is not None:
            UI.add_completed_row(drama_id, title, total_ui, total_ui)
            UI.render()
        save_state()
        return result_info

    # Mulai blok progres untuk drama yang sedang diproses.
    if UI is not None:
        def _eps_done(field):
            count = 0
            for ep in wanted_eps:
                e = ds["episodes"].get(str(ep["episodeNumber"]), {})
                if e.get("posted") or e.get(field):
                    count += 1
            return count

        initial = {
            "download": _eps_done("downloaded"),
            "compress": _eps_done("compressed"),
            "upload": _eps_done("video_url"),
            "klipx": sum(1 for ep in wanted_eps
                         if ds["episodes"].get(str(ep["episodeNumber"]), {}).get("posted")),
        }
        if a.no_upload or a.no_video:
            initial["upload"] = total_ui
            initial["klipx"] = total_ui
        if a.no_video:
            initial["download"] = total_ui
            initial["compress"] = total_ui
        UI.start_drama(drama_id, title, total_ui, initial)

    # ---------- 1. Cover ----------
    cover_local = None
    for fname in os.listdir(folder):
        if fname.startswith("cover.") and os.path.getsize(os.path.join(folder, fname)) > 0:
            cover_local = os.path.join(folder, fname)
            break
    if not cover_local and ds.get("cover_file"):
        cand = state_abs(ds["cover_file"])
        if os.path.exists(cand) and os.path.getsize(cand) > 0:
            cover_local = cand

    if not ds.get("cover_url") or a.no_upload:
        if not cover_local and drama["coverUrl"]:
            ext = os.path.splitext(drama["coverUrl"].split("?")[0])[1] or ".webp"
            cover_path = os.path.join(folder, "cover" + ext)

            def fresh_cover_url(_attempt=0):
                latest = api(f"/dramas/{drama_id}")
                ld = latest.get("drama", latest) if isinstance(latest, dict) else {}
                return ld.get("coverUrl") or drama["coverUrl"]

            if download(fresh_cover_url, cover_path):
                cover_local = cover_path
                ds["cover_file"] = state_rel(cover_path)
                ds["cover_downloaded_at"] = now_iso()
                save_state()
        elif cover_local:
            ds.setdefault("cover_file", state_rel(cover_local))

    if not a.no_upload:
        if not ds.get("cover_url"):
            src = cover_local or drama["coverUrl"]
            if not src:
                ui_log("tidak ada cover")
            else:
                if cover_local:
                    ext = os.path.splitext(cover_local)[1] or ".jpg"
                    ds["cover_url"] = retry(lambda: imagekit_upload(
                        cover_local, f"{asset_key}{ext}", "/drama/covers"))
                else:
                    ds["cover_url"] = retry(lambda: imagekit_upload(
                        src, f"{asset_key}.jpg", "/drama/covers"))
                ds["cover_uploaded_at"] = now_iso()
                save_state()
        if not a.keep_files and cover_local and ds.get("cover_url"):
            remove_file(cover_local)
            ds["cover_deleted"] = True
            save_state()

    # ---------- 2. Buat drama di KlipX ----------
    if not a.no_upload and not ds.get("drama_uuid"):
        body = {
            "title": title,
            "seo_title": f"{title} - Short Drama",
            "desc": drama["description"] or "",
            "cover_url": ds.get("cover_url") or drama["coverUrl"],
            "category_slugs": ensure_categories(drama.get("tags")),
            "total_view": 0,
        }
        js = kx_req("POST", "/drama/", json=body)
        drama_uuid = find_uuid(js)
        if not drama_uuid:
            raise RuntimeError(f"UUID drama tidak ditemukan di respons: {js}")
        ds["drama_uuid"] = drama_uuid
        ds["drama_created_at"] = now_iso()
        save_state()

    # ---------- 3. Episode: download -> kompres -> upload -> hapus ----------
    ok_count = 0
    for idx, ep in enumerate(wanted_eps, 1):
        n = ep["episodeNumber"]
        key = str(n)
        est = ds["episodes"].setdefault(key, {"episode": n})
        est.update({
            "episode": n,
            "episode_id": ep.get("id"),
            "durationMs": ep.get("durationMs"),
            "locked": ep.get("locked", False),
            "requiresMembership": ep.get("requiresMembership", False),
        })

        mp4_name = f"EP{n:03d}.mp4"
        default_mp4 = os.path.join(folder, mp4_name)
        mp4_path = default_mp4
        if est.get("file"):
            cand = state_abs(est["file"])
            if os.path.exists(cand) and os.path.getsize(cand) > 0:
                mp4_path = cand

        if est.get("posted"):
            if not a.keep_files and os.path.exists(mp4_path):
                remove_file(mp4_path)
                est["deleted"] = True
                est["deleted_at"] = now_iso()
                save_state()
            ok_count += 1
            continue

        if a.no_video:
            save_state()
            ok_count += 1
            continue

        already_downloaded = os.path.exists(mp4_path) and os.path.getsize(mp4_path) > 0
        download_was_done = bool(est.get("downloaded"))

        if not already_downloaded:
            if UI is not None:
                UI.stage_start("download", idx)
            if ep.get("locked"):
                try:
                    api(f"/dramas/{drama_id}/episodes/{n}/unlock", method="POST")
                    est["locked"] = False
                except Exception:
                    pass

            last_pb = {}

            def fetch_playback_url():
                nonlocal last_pb
                last_pb = api(f"/dramas/{drama_id}/episodes/{n}/playback")
                est.update({
                    "source_video_url": last_pb.get("videoUrl"),
                    "source_cover": last_pb.get("coverUrl"),
                    "source_video_url_expires_at": last_pb.get("videoUrlExpiresAt"),
                })
                return last_pb.get("videoUrl")

            try:
                video_url = fetch_playback_url()
            except Exception as e:
                ui_log(f"gagal ambil playback EP{n:03d}: {e}")
                save_state()
                continue

            def url_for_attempt(attempt_idx=0):
                if attempt_idx == 0 and est.get("source_video_url"):
                    return est["source_video_url"]
                return fetch_playback_url()

            mp4_path = default_mp4
            ok = download(url_for_attempt, mp4_path)
            if not ok:
                save_state()
                continue
            est.update({
                "downloaded": True,
                "downloaded_at": now_iso(),
                "file": state_rel(mp4_path),
                "size": os.path.getsize(mp4_path),
            })
            save_state()
            if not download_was_done and UI is not None:
                UI.stage_done("download")
        else:
            if not est.get("downloaded"):
                est.update({
                    "downloaded": True,
                    "downloaded_at": now_iso(),
                    "file": state_rel(mp4_path),
                    "size": os.path.getsize(mp4_path),
                })
                save_state()
            if not download_was_done and UI is not None:
                UI.stage_done("download")

        # ---------- kompres otomatis ----------
        size_before = os.path.getsize(mp4_path)
        compress_was_done = bool(est.get("compressed"))
        if not compress_was_done:
            if a.no_compress or size_before <= a.min_bytes:
                if UI is not None:
                    UI.stage_done("compress")
            elif not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
                ui_log("ffmpeg/ffprobe tidak ada di PATH, kompres dilewati")
                if UI is not None:
                    UI.stage_done("compress")
            else:
                if UI is not None:
                    UI.stage_start("compress", idx)
                try:
                    s_before, s_after = compress_one(mp4_path, a.target_bytes)
                    est.update({
                        "compressed": True,
                        "compressed_at": now_iso(),
                        "size_before_compress": s_before,
                        "size": s_after,
                        "file": state_rel(mp4_path),
                    })
                    save_state()
                except Exception as e:
                    ui_log(f"kompres gagal EP{n:03d}: {e}")
                    est["compress_error"] = str(e)
                    save_state()
                finally:
                    if UI is not None:
                        UI.stage_done("compress")

        if a.no_upload:
            ok_count += 1
            continue

        # ---------- upload Cloudinary ----------
        upload_was_done = bool(est.get("video_url"))
        if not upload_was_done:
            if UI is not None:
                UI.stage_start("upload", idx)
            try:
                est["video_url"] = retry(lambda: cloudinary_upload_video(
                    mp4_path, f"ep-{n:03d}", f"drama/{asset_key}"))
                est["uploaded_at"] = now_iso()
                save_state()
            except Exception as e:
                ui_log(f"upload Cloudinary gagal EP{n:03d}: {e}")
                save_state()
                continue
            if UI is not None:
                UI.stage_done("upload")

        # ---------- post ke KlipX ----------
        if UI is not None:
            UI.stage_start("klipx", idx)
        try:
            if not ds.get("drama_uuid"):
                raise RuntimeError("drama_uuid belum ada")
            kx_req("POST", "/drama/episode", json={
                "uuid_short_drama": ds["drama_uuid"],
                "episode": n,
                "type": "mp4",
                "url": est["video_url"],
            })
        except Exception as e:
            ui_log(f"upload KlipX gagal EP{n:03d}: {e}")
            save_state()
            continue

        est["posted"] = True
        est["posted_at"] = now_iso()
        save_state()
        if UI is not None:
            UI.stage_done("klipx")
        ok_count += 1

        # ---------- hapus file lokal setelah selesai diupload ----------
        if not a.keep_files:
            if remove_file(mp4_path):
                est["deleted"] = True
                est["deleted_at"] = now_iso()
                save_state()

    posted_count = sum(
        1 for ep in wanted_eps
        if ds["episodes"].get(str(ep["episodeNumber"]), {}).get("posted")
    )
    if a.no_video:
        complete = True
    elif a.no_upload:
        complete = all(
            ds["episodes"].get(str(ep["episodeNumber"]), {}).get("downloaded")
            or ds["episodes"].get(str(ep["episodeNumber"]), {}).get("posted")
            for ep in wanted_eps
        )
    else:
        complete = bool(wanted_eps) and posted_count == total_ui

    if complete and len(wanted_eps) == len(eps) and not a.no_upload and not a.no_video:
        ds["completed"] = True

    result_info["coverFile"] = ds.get("cover_file")
    result = build_result(result_info, ds)
    write_legacy_state_files(folder, ds, result)
    update_all_dramas_index(result)
    save_state()
    if UI is not None:
        UI.finish_drama(drama_id, title, status="Selesai" if complete else "Gagal")
    return result


# ===================== main =====================

def main():
    global OUT_DIR, STATE_PATH, UI
    p = argparse.ArgumentParser(
        description="SwayDrama full pipeline: download, kompres, upload, dan hapus file otomatis.")
    p.add_argument("--drama", help="ID drama tertentu (pisahkan koma untuk beberapa)")
    p.add_argument("--list", action="store_true", help="tampilkan daftar drama saja tanpa download")
    p.add_argument("--search", help="filter kata kunci pencarian")
    p.add_argument("--all", action="store_true", default=True,
                   help="ambil SEMUA judul dari seluruh halaman (aktif secara default)")
    p.add_argument("--pages", type=int, default=None,
                   help="batasi jumlah halaman theater (jika tidak diisi, ambil SEMUA halaman)")
    p.add_argument("--page-size", type=int, default=50)
    p.add_argument("--episodes", help="batasi episode, contoh: 1-10 atau 1,3,5 (default: semua episode)")
    p.add_argument("--no-video", action="store_true", help="ambil metadata + cover saja tanpa MP4")
    p.add_argument("--no-upload", action="store_true",
                   help="download + kompres saja, jangan upload dan jangan hapus file")
    p.add_argument("--no-compress", action="store_true", help="matikan kompres otomatis")
    p.add_argument("--keep-files", action="store_true",
                   help="jangan hapus file lokal setelah berhasil diupload")
    p.add_argument("--min-mb", type=float, default=100.0,
                   help="kompres file MP4 yang lebih besar dari ukuran ini (default: 100 MB)")
    p.add_argument("--target-mb", type=float, default=80.0,
                   help="ukuran maksimal hasil kompres (default: 80 MB)")
    p.add_argument("--state", default=None,
                   help="path file state anti-duplikat (default: <out>/state.json)")
    p.add_argument("--out", default=OUT_DIR)
    a = p.parse_args()

    OUT_DIR = a.out if os.path.isabs(a.out) else os.path.join(HERE, a.out)
    STATE_PATH = a.state if a.state else os.path.join(OUT_DIR, "state.json")
    if not os.path.isabs(STATE_PATH):
        STATE_PATH = os.path.join(HERE, STATE_PATH)
    a.min_bytes = int(a.min_mb * MB)
    a.target_bytes = int(a.target_mb * MB)

    os.makedirs(OUT_DIR, exist_ok=True)
    load_state()
    print(f"[run.py] state anti-duplikat: {STATE_PATH}")
    if a.no_upload:
        print("[run.py] mode --no-upload: hanya download + kompres (file tidak dihapus)")
    else:
        load_config()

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
    UI = Dashboard(enabled=True)
    UI.load_completed_from_state(STATE.get("dramas", {}))

    failed_dramas = []
    for idx, did in enumerate(ids, 1):
        try:
            process_drama(
                did,
                a,
                catalog_meta=catalog_by_id.get(str(did)),
                index_label=f"{idx}/{len(ids)}",
            )
        except Exception as e:
            title = str(did)
            if UI is not None and UI.drama and UI.drama["id"] == str(did):
                title = UI.drama["title"]
            if UI is not None:
                UI.abort_current(did, title, str(e))
            else:
                print(f"Gagal memproses drama {did}: {e}")
            failed_dramas.append((did, str(e)))

    if UI is not None:
        UI.finalize()
    print(f"\n=== SELESAI: {len(ids) - len(failed_dramas)}/{len(ids)} judul berhasil diproses ===")
    if failed_dramas:
        print("Judul yang gagal (jalankan ulang script untuk melanjutkan):")
        for did, err in failed_dramas:
            print(f"  - {did}: {err}")


if __name__ == "__main__":
    main()
