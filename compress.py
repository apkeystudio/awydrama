#!/usr/bin/env python3
"""
compress.py - kompres SEMUA video MP4 besar (> 100 MB) di folder output/
menjadi <= 80 MB dalam sekali jalan (butuh ffmpeg + ffprobe di PATH).

Contoh:
    python compress.py                   # proses semua MP4 > 100 MB di output/
    python compress.py --dry-run         # lihat file mana saja yang akan dikompres
    python compress.py --include-posted  # ikut kompres episode yang sudah diupload
    python compress.py --min-mb 100 --target-mb 80

Cara kerja:
- Scan rekursif folder output/ (default) mencari file .mp4 berukuran > 100 MiB.
- Tiap file di-encode ulang 2-pass (H.264 + AAC) dengan bitrate yang dihitung
  dari durasi video, sehingga hasil akhirnya <= target (default 80 MiB).
- Hasil menggantikan file asli di tempat (nama file sama), jadi upload.py
  langsung memakai hasilnya. File asli baru diganti setelah hasil terverifikasi.
- Episode yang di upload_state.json sudah "posted": true dilewati (kecuali
  --include-posted), karena upload.py tidak akan menguploadnya lagi.
- Aman dijalankan ulang: file yang sudah <= 100 MB otomatis dilewati.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

MB = 1024 * 1024
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DIR = os.path.join(HERE, "output")
EP_RE = re.compile(r"EP(\d{3,})\.mp4$", re.IGNORECASE)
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
    """Ambil durasi, resolusi, fps, dan apakah ada audio."""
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
    # Video HP sering disimpan landscape + metadata rotasi; tukar agar sesuai tampilan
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
    """Hitung bitrate video, resolusi, dan filter scale agar hasil <= target."""
    dur = info["duration"]
    w, h, fps = info["width"], info["height"], info["fps"]
    # Sisakan ~3% untuk overhead container MP4
    budget_bps = target_bytes * 8 * 0.97
    audio_bps = AUDIO_KBPS * 1000 if info["has_audio"] else 0
    video_bps = budget_bps - audio_bps * dur
    v_kbps = max(100.0, video_bps / dur / 1000.0)

    # Turunkan resolusi hanya jika bitrate per piksel terlalu kecil (kualitas jelek)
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
    """Jalankan ffmpeg sambil menampilkan progres persentase."""
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
        errors="replace", bufsize=1,
    )
    errs = []
    last_pct = -1
    skip_prefix = ("frame=", "fps=", "stream_", "bitrate=", "total_size=",
                   "out_time=", "dup_frames=", "drop_frames=", "speed=",
                   "progress=")
    try:
        for raw in proc.stdout:
            line = raw.strip()
            if line.startswith("out_time_us="):
                try:
                    us = int(line.split("=", 1)[1])
                except ValueError:
                    continue
                pct = min(100, max(0, int(us * 100 // (duration * 1_000_000))))
                if pct == 100 or pct - last_pct >= 2:
                    if pct != last_pct:
                        last_pct = pct
                        sys.stdout.write(f"\r    {label}: {pct:3d}%")
                        sys.stdout.flush()
            elif line and not line.startswith(skip_prefix):
                errs.append(line)
    finally:
        proc.wait()
    if last_pct >= 0:
        sys.stdout.write("\n")
        sys.stdout.flush()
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

    # Pass 1: analisis saja (tanpa audio)
    cmd1 = base + vopts + ["-pass", "1", "-an", "-f", "null", "-"]
    run_ffmpeg(cmd1, info["duration"], "pass 1/2")

    # Pass 2: encode final + audio + faststart
    cmd2 = base + vopts + ["-pass", "2"]
    if info["has_audio"]:
        cmd2 += ["-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k"]
    else:
        cmd2 += ["-an"]
    cmd2 += ["-movflags", "+faststart", dst]
    run_ffmpeg(cmd2, info["duration"], "pass 2/2")


def is_posted(path):
    m = EP_RE.fullmatch(os.path.basename(path))
    if not m:
        return False
    state_path = os.path.join(os.path.dirname(path), "upload_state.json")
    try:
        with open(state_path, encoding="utf-8") as f:
            st = json.load(f)
        ep = st.get("episodes", {}).get(str(int(m.group(1))), {})
        return bool(ep.get("posted"))
    except Exception:
        return False


def compress_one(path, target_bytes, dry=False):
    """Kompres satu file. Return (ukuran_awal, ukuran_akhir), atau None kalau dry-run."""
    size = os.path.getsize(path)
    info = probe(path)
    v_kbps, vf, (nw, nh) = plan(info, target_bytes)
    print(f"    ukuran : {fmt_mb(size)} -> target <= {fmt_mb(target_bytes)}")
    print(f"    video  : {info['duration']:.1f}s, {info['width']}x{info['height']}, "
          f"{info['fps']:.2f} fps, audio={'ya' if info['has_audio'] else 'tidak'}")
    print(f"    rencana: H.264 2-pass ~{int(v_kbps)} kbps, output {nw}x{nh}")
    if dry:
        return None

    tmp_out = path + ".compressing.mp4"
    passlog_dir = tempfile.mkdtemp(prefix="compress_")
    passlog = os.path.join(passlog_dir, "ffpass")
    start = time.time()
    try:
        attempt_target = target_bytes
        for attempt in range(1, 4):
            kbps, vf, dims = plan(info, attempt_target)
            if attempt > 1:
                print(f"    percobaan {attempt}: target {fmt_mb(attempt_target)}, "
                      f"~{int(kbps)} kbps, {dims[0]}x{dims[1]}")
            encode_two_pass(path, tmp_out, info, kbps, vf, passlog)
            out_size = os.path.getsize(tmp_out)
            if out_size <= target_bytes:
                break
            # Masih kebesaran -> turunkan bitrate proporsional lalu ulangi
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

        # Verifikasi hasil bisa dibaca & durasinya tidak terpotong
        out_info = probe(tmp_out)
        diff = abs(out_info["duration"] - info["duration"])
        if diff > max(2.0, info["duration"] * 0.02):
            raise RuntimeError(
                f"durasi hasil tidak cocok ({out_info['duration']:.1f}s vs "
                f"{info['duration']:.1f}s)")

        os.replace(tmp_out, path)
        elapsed = time.time() - start
        saved = (1 - out_size / size) * 100
        print(f"    hasil  : {fmt_mb(out_size)} (-{saved:.1f}%) dalam {elapsed:.0f}s -> OK")
        return size, out_size
    finally:
        shutil.rmtree(passlog_dir, ignore_errors=True)
        for leftover in (tmp_out,):
            if os.path.exists(leftover):
                try:
                    os.remove(leftover)
                except OSError:
                    pass


def collect_files(inputs, min_bytes):
    """Kumpulkan file .mp4 > min_bytes dari folder/file yang diberikan."""
    found = []
    for item in inputs:
        if os.path.isfile(item):
            if item.lower().endswith(".mp4") and os.path.getsize(item) > min_bytes:
                found.append(item)
            continue
        for dirpath, dirnames, filenames in os.walk(item):
            dirnames.sort()
            for name in sorted(filenames):
                low = name.lower()
                if not low.endswith(".mp4") or low.endswith(".compressing.mp4"):
                    continue
                p = os.path.join(dirpath, name)
                try:
                    if os.path.getsize(p) > min_bytes:
                        found.append(p)
                except OSError:
                    pass
    return sorted(set(found))


def main():
    p = argparse.ArgumentParser(
        description="Kompres semua video MP4 > 100 MB di output/ menjadi <= 80 MB sekali jalan.")
    p.add_argument("paths", nargs="*",
                   help="folder atau file yang diproses (default: folder output/)")
    p.add_argument("--min-mb", type=float, default=100.0,
                   help="hanya file di atas ukuran ini yang dikompres (default: 100)")
    p.add_argument("--target-mb", type=float, default=80.0,
                   help="ukuran maksimal hasil kompres (default: 80)")
    p.add_argument("--include-posted", action="store_true",
                   help="ikut kompres episode yang sudah ditandai posted di upload_state.json")
    p.add_argument("--dry-run", action="store_true",
                   help="tampilkan rencana tanpa mengompres")
    a = p.parse_args()

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("ffmpeg / ffprobe tidak ditemukan di PATH. Install ffmpeg dulu.")
        return 2

    inputs = a.paths or [DEFAULT_DIR]
    for it in inputs:
        if not os.path.exists(it):
            print(f"Path tidak ada: {it}")
            return 2

    min_bytes = int(a.min_mb * MB)
    target_bytes = int(a.target_mb * MB)
    files = collect_files(inputs, min_bytes)
    if not files:
        print(f"Tidak ada file MP4 > {a.min_mb:g} MB yang perlu dikompres.")
        return 0

    print(f"Ditemukan {len(files)} file MP4 > {a.min_mb:g} MB "
          f"-> target <= {a.target_mb:g} MB"
          f"{' (DRY RUN)' if a.dry_run else ''}")

    ok = skipped = failed = 0
    total_before = total_after = 0
    failed_list = []
    for i, path in enumerate(files, 1):
        rel = os.path.relpath(path, HERE)
        print(f"\n[{i}/{len(files)}] {rel} ({fmt_mb(os.path.getsize(path))})")
        if not a.include_posted and is_posted(path):
            print("    SKIP: episode sudah posted di upload_state.json")
            skipped += 1
            continue
        try:
            res = compress_one(path, target_bytes, dry=a.dry_run)
            if res:
                ok += 1
                total_before += res[0]
                total_after += res[1]
            else:
                ok += 1  # dihitung sebagai "akan diproses" saat dry-run
        except Exception as e:
            failed += 1
            failed_list.append((path, str(e)))
            print(f"    GAGAL: {e}")

    print("\n=== SELESAI ===")
    if a.dry_run:
        print(f"{ok} file akan dikompres, {skipped} dilewati, {failed} error.")
    else:
        print(f"Berhasil: {ok} file, dilewati (sudah posted): {skipped}, gagal: {failed}")
        if ok and total_before:
            print(f"Total ukuran: {fmt_mb(total_before)} -> {fmt_mb(total_after)} "
                  f"(-{(1 - total_after / total_before) * 100:.1f}%)")
    for path, err in failed_list:
        print(f"  GAGAL {path}: {err}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
