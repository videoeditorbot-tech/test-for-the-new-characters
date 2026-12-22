"""ضغط الفيديو لحد أقصى (افتراضي 20MB = حد تحميل البوتات عبر getFile)."""
import os
import subprocess
from pathlib import Path

LIMIT_MB = float(os.getenv("COMPRESS_LIMIT_MB", "20"))
TARGET_MB = float(os.getenv("COMPRESS_TARGET_MB", "18.5"))   # هامش أمان تحت الحد
PRESET = os.getenv("COMPRESS_PRESET", "veryfast")
AUDIO_KBPS = 64
# أقل بت-ريت مقبول لكل ارتفاع، تحته بننزّل الدقة بدل ما الصورة تتبهدل
MIN_VBR_KBPS = {720: 600, 480: 300, 360: 150, 240: 80}


def _probe(path: str) -> tuple[float, int]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=height:format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True, check=True).stdout.split()
    height, duration = int(out[0]), float(out[1])
    return duration, height


def _pick_height(src_h: int, vb_kbps: float) -> int:
    """أعلى دقة (≤ الأصلية) يكفيها البت-ريت المتاح."""
    for h in (720, 480, 360, 240):
        if h <= src_h and vb_kbps >= MIN_VBR_KBPS[h]:
            return h
    return 240 if src_h > 240 else src_h


def compress_video(src: str, limit_mb: float = LIMIT_MB, target_mb: float = TARGET_MB, dest: str | None = None) -> str:
    """
    لو الفيديو أكبر من limit_mb بيتضغط (في نفس المسار) لحد ~target_mb.
    بيحسب البت-ريت من المدة، وبينزّل الدقة لو الفيديو طويل جداً، وبيعيد المحاولة لو لسه كبير.
    لو الضغط ما نفعش بيسيب الأصلي زي ما هو. بيرجّع المسار.
    """
    p = Path(src)
    out = Path(dest) if dest else p  # مع dest الأصلي ما يتلمسش
    limit = limit_mb * 1024 * 1024
    if not p.exists() or p.stat().st_size <= limit:
        if dest and p.exists():
            import shutil
            shutil.copy2(p, out)
        return str(out)

    duration, src_h = _probe(str(p))
    tmp = out.with_name(out.stem + ".cmp.mp4")
    total_kbps = target_mb * 8 * 1024 * 1024 / 1000 / max(duration, 1.0)
    vb = total_kbps - AUDIO_KBPS
    best: Path | None = None

    for _ in range(4):
        h = _pick_height(src_h, vb)
        vf = ["-vf", f"scale=-2:{h}"] if h < src_h else []
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(p), *vf,
               "-threads", "1", "-c:v", "libx264", "-preset", PRESET,
               "-x264-params", "rc-lookahead=10:ref=2:bframes=2:lookahead-threads=1", "-pix_fmt", "yuv420p",
               "-b:v", f"{int(vb)}k", "-maxrate", f"{int(vb * 1.3)}k", "-bufsize", f"{int(vb * 2)}k",
               "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-ac", "1",
               "-movflags", "+faststart", str(tmp)]
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"فشل ضغط الفيديو (ffmpeg code {r.returncode}{' = اتقتل من الرامات' if r.returncode in (-9, 137) else ''}): {(r.stderr or '')[-200:]}")
        size = tmp.stat().st_size
        best = tmp
        if size <= limit:
            break
        vb *= (target_mb * 1024 * 1024 / size) * 0.95  # لسه كبير: قلّل البت-ريت وعيد

    if best and best.exists() and best.stat().st_size < p.stat().st_size:
        os.replace(best, out)
    else:
        tmp.unlink(missing_ok=True)
        if dest:
            raise RuntimeError("الضغط ما صغّرش الفيديو")
    return str(out)
