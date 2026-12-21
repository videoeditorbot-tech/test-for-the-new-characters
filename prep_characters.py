#!/usr/bin/env python3
"""
تجهيز صور الشخصيات والأزياء والخلفيات المولّدة (Gemini / Canva / Dreamina ...) لتبقى جاهزة للبوت.
بيشتغل على جهازك (مش على السيرفر)، وبيعمل لكل شخصية:
  1. إزالة الخلفية (خلفية سادة أخضر/أبيض/أي لون، أو rembg لو متثبّت)
  2. قص الفراغ حوالين الشخصية
  3. توحيد المقياس: كل تعبيرات الشخصية بنفس المقياس ونفس خط الأرض (مهم عشان ما تكبرش/تصغرش بين المشاهد)
  4. حفظ PNG شفاف بمقاس موحّد (افتراضي 500x860) مضغوط لتوفير مساحة السيرفر

شكل مجلد الإدخال (RAW):
    raw/hero/neutral.png  raw/hero/shock.png ...        (مجلد لكل شخصية)
    أو ملفات مسطّحة:  raw/hero_neutral.png  raw/car_taxi_shock.jpg
    زي (للبشر فقط):   raw/hero--prison_neutral.jpg  (→ characters/hero/outfits/prison/neutral.png)
    خلفية 16:9:        raw/bg_forest_day.jpg  (→ backgrounds/bg_forest_day.png بمقاس 1600x900)
التعبيرات: neutral talk happy sad angry shock thinking  (+ walk_1 walk_2 run_1 run_2 اختياري)

التشغيل:
    pip install pillow            (و rembg اختياري لو الخلفية معقدة)
    python tools/prep_characters.py raw -o out_characters
    ثم انسخ out_characters/* جوه assets/characters/ على السيرفر (أو ابعتهم ZIP للبوت: characters/<name>/...)
    (من التابلت: ارفع الصور في raw/ على GitHub والـ Action بيشغّله لوحده — شوف .github/workflows/prep-characters.yml)

خيارات مفيدة:
    --size 500x860     مقاس الإخراج (النسبة الأصلية 350x600 تقريباً)
    --tol 40           حساسية إزالة الخلفية (ارفعها لو فضلت هالة، وقلّلها لو أكلت من الشخصية)
    --holes            يشيل الخلفية المحبوسة بين الدراع والجسم كمان (خطر لو الشخصية لابسة نفس اللون)
    --rembg            استخدم rembg بدل اللون السادة
    --colors 256       ضغط الألوان (0 = بدون ضغط، حجم أكبر)
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

EMOTIONS = ["neutral", "talk", "happy", "sad", "angry", "shock", "thinking"]
EXTRA = ["walk_1", "walk_2", "run_1", "run_2"]
KNOWN = set(EMOTIONS + EXTRA)
EXTS = {".png", ".jpg", ".jpeg", ".webp"}


# ------------------------------------------------------------------ تقسيم أسماء الملفات
OUTFITS = {"prison", "rich", "office", "worker", "doctor", "chef", "poor", "sport"}


def _clean(n: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", n.lower()).strip("_")


def discover(raw: Path) -> tuple[dict[tuple[str, str], dict[str, Path]], list[Path]]:
    """يرجّع (الشخصيات، الخلفيات). مفتاح الشخصية = (الاسم، الزي) والزي "" = الأصلي.
    صيغ الأسماء:
      hero_neutral.jpg            hero--prison_neutral.jpg (زي)          bg_forest_day.jpg (خلفية)
      hero/neutral.png            hero/outfits/prison/neutral.png         backgrounds/bg_forest_day.png
    """
    chars: dict[tuple[str, str], dict[str, Path]] = {}
    bgs: list[Path] = []

    def add(name: str, outfit: str, pose: str, p: Path) -> None:
        name, outfit = _clean(name), _clean(outfit)
        if name and pose in KNOWN:
            if outfit and outfit not in OUTFITS:
                print(f"   ! زي غير معروف '{outfit}' للشخصية {name} (المعروفة: {', '.join(sorted(OUTFITS))}) — هيتحفظ برضه")
            chars.setdefault((name, outfit), {})[pose] = p

    for p in sorted(raw.rglob("*")):
        if p.suffix.lower() not in EXTS or not p.is_file():
            continue
        stem = p.stem.lower()
        parts = [x.lower() for x in p.relative_to(raw).parts[:-1]]
        if "backgrounds" in parts or (stem.startswith("bg_") and not any(stem.endswith("_" + k) for k in KNOWN)):
            bgs.append(p)
            continue
        if "outfits" in parts and stem in KNOWN:               # <char>/outfits/<outfit>/<pose>
            i = parts.index("outfits")
            if i >= 1 and i + 1 < len(parts):
                add(parts[i - 1], parts[i + 1], stem, p)
            continue
        if parts and stem in KNOWN:                            # <char>/<pose>
            add(parts[-1], "", stem, p)
            continue
        for pose in sorted(KNOWN, key=len, reverse=True):      # <char>[--outfit]_<pose>
            if stem.endswith("_" + pose):
                prefix = stem[: -(len(pose) + 1)]
                char, _, outfit = prefix.partition("--")
                add(char, outfit, pose, p)
                break
        else:
            print(f"   ! اتجاهل الملف (اسمه مش على الصيغة): {p.relative_to(raw)}")
    return chars, bgs


def process_background(src: Path, out_dir: Path, colors: int, size: tuple[int, int] = (1600, 900)) -> int:
    """خلفية 16:9 بمقاس 1600x900 (قص من النص لو النسبة مختلفة) PNG بدون ألفا، مضغوط."""
    img = Image.open(src).convert("RGB")
    tw, th = size
    ratio, tr = img.width / img.height, tw / th
    if ratio > tr:
        nw = round(img.height * tr); x = (img.width - nw) // 2
        img = img.crop((x, 0, x + nw, img.height))
    elif ratio < tr:
        nh = round(img.width / tr); y = (img.height - nh) // 2
        img = img.crop((0, y, img.width, y + nh))
    if abs(ratio / tr - 1) > 0.04:
        print(f"   ! {src.name}: الصورة مش 16:9 فاتقص منها جزء — ولّدها 16:9 المرة الجاية")
    img = img.resize(size, Image.Resampling.LANCZOS)
    name = _clean(src.stem)
    if not name.startswith("bg_"):
        name = "bg_" + name
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"{name}.png"
    if colors and colors <= 256:
        img.quantize(colors=colors, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.FLOYDSTEINBERG).save(dest, optimize=True)
    else:
        img.save(dest, optimize=True)
    return dest.stat().st_size


# ------------------------------------------------------------------ إزالة الخلفية
def _border_color(rgb: Image.Image) -> tuple[int, int, int]:
    w, h = rgb.size
    pts = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1), (w // 2, 0), (w // 2, h - 1), (0, h // 2), (w - 1, h // 2)]
    px = [rgb.getpixel(p) for p in pts]
    return tuple(sorted(c[i] for c in px)[len(px) // 2] for i in range(3))  # type: ignore[return-value]


def _has_real_alpha(img: Image.Image) -> bool:
    if img.mode != "RGBA":
        return False
    a = img.getchannel("A")
    lo, _ = a.getextrema()
    if lo > 200:
        return False
    # شفاف فعلاً في الأركان؟
    w, h = img.size
    return all(a.getpixel(p) < 40 for p in [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)])


def remove_bg(img: Image.Image, tol: int, holes: bool, use_rembg: bool) -> Image.Image:
    if _has_real_alpha(img):
        return img.convert("RGBA")
    rgb = img.convert("RGB")

    if use_rembg:
        try:
            from rembg import remove  # type: ignore
            return remove(rgb).convert("RGBA")
        except Exception as e:  # noqa: BLE001
            print(f"   ! rembg فشل ({e}) — هكمّل بالطريقة العادية")

    bg = _border_color(rgb)
    marker = next(m for m in [(255, 0, 255), (0, 255, 255), (255, 255, 0), (0, 0, 0)]
                  if sum(abs(m[i] - bg[i]) for i in range(3)) > 150)
    flooded = rgb.copy()
    w, h = rgb.size
    step = max(8, min(w, h) // 40)
    seeds = [(x, 0) for x in range(0, w, step)] + [(x, h - 1) for x in range(0, w, step)] \
        + [(0, y) for y in range(0, h, step)] + [(w - 1, y) for y in range(0, h, step)]
    for s in seeds:
        c = flooded.getpixel(s)
        if c == marker:
            continue
        if sum(abs(c[i] - bg[i]) for i in range(3)) <= tol * 3:
            ImageDraw.floodfill(flooded, s, marker, thresh=tol)
    bg_mask = ImageChops.difference(flooded, rgb).convert("L").point(lambda v: 255 if v > 0 else 0)

    if holes:  # أي بكسل قريب جداً من لون الخلفية حتى لو محبوس
        near = ImageChops.difference(rgb, Image.new("RGB", rgb.size, bg)).convert("L").point(
            lambda v, t=tol: 255 if v < t // 2 else 0)
        bg_mask = ImageChops.lighter(bg_mask, near)

    alpha = ImageChops.invert(bg_mask)
    alpha = alpha.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.GaussianBlur(0.8))  # شيل الهالة + حواف ناعمة
    alpha = alpha.point(lambda v: 0 if v < 24 else (255 if v > 232 else v))

    out = rgb.convert("RGBA")
    out.putalpha(alpha)

    # شيل تسرّب الأخضر على الحواف (green-screen despill)
    if bg[1] > bg[0] + 40 and bg[1] > bg[2] + 40:
        r, g, b = out.split()[:3]
        cap = ImageChops.lighter(r, b)
        g2 = ImageChops.darker(g, cap.point(lambda v: min(255, v + 12)))
        edge = ImageChops.subtract(alpha.filter(ImageFilter.MaxFilter(5)), alpha.filter(ImageFilter.MinFilter(5)))
        edge = edge.point(lambda v: 255 if v > 0 else 0).filter(ImageFilter.MaxFilter(3))
        g = Image.composite(g2, g, edge)
        out = Image.merge("RGBA", (r, g, b, alpha))
    return out


def alpha_bbox(img: Image.Image):
    return img.getchannel("A").point(lambda v: 255 if v > 10 else 0).getbbox()


# ------------------------------------------------------------------ تجهيز شخصية
def process_character(name: str, poses: dict[str, Path], out_dir: Path, size: tuple[int, int],
                      tol: int, holes: bool, use_rembg: bool, colors: int) -> int:
    W, H = size
    margin_x, margin_top, margin_bottom = int(W * 0.04), int(H * 0.03), int(H * 0.012)
    cut: dict[str, Image.Image] = {}
    for pose, p in poses.items():
        img = remove_bg(Image.open(p), tol, holes, use_rembg)
        bb = alpha_bbox(img)
        if not bb:
            print(f"   ! {name}/{pose}: ما لقيتش شخصية بعد إزالة الخلفية — اتخطّت")
            continue
        cut[pose] = img.crop(bb)
    if not cut:
        return 0
    if "neutral" not in cut:
        print(f"   ! {name}: مفيش neutral — البوت بيعتمد عليها كبديل. ضيفها.")

    # مقياس موحّد لكل التعبيرات بحيث الكل يدخل في الكانفس
    def fit(im: Image.Image) -> float:
        return min((W - 2 * margin_x) / im.width, (H - margin_top - margin_bottom) / im.height)

    scales = {k: fit(v) for k, v in cut.items()}
    ref = "neutral" if "neutral" in cut else next(iter(cut))
    s = min(scales.values())
    if s < scales[ref] * 0.85:
        worst = min(scales, key=scales.get)  # type: ignore[arg-type]
        print(f"   ! {name}: تعبير '{worst}' عريض/طويل جداً فصغّر الشخصية كلها {100 - int(s / scales[ref] * 100)}% — "
              f"الأفضل تعيد توليده بدراع أقرب للجسم")

    out_dir.mkdir(parents=True, exist_ok=True)
    total = 0
    for pose, im in cut.items():
        w, h = max(1, round(im.width * s)), max(1, round(im.height * s))
        small = im.resize((w, h), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        canvas.alpha_composite(small, ((W - w) // 2, H - margin_bottom - h))
        dest = out_dir / f"{pose}.png"
        if colors and colors <= 256:
            q = canvas.quantize(colors=colors, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
            q.save(dest, optimize=True)
        else:
            canvas.save(dest, optimize=True)
        total += dest.stat().st_size
    return total


def main() -> int:
    ap = argparse.ArgumentParser(description="تجهيز الشخصيات والأزياء والخلفيات للبوت")
    ap.add_argument("raw", type=Path, help="مجلد الصور الخام")
    ap.add_argument("-o", "--out", type=Path, default=Path("out_characters"), help="مجلد الشخصيات (assets/characters)")
    ap.add_argument("--bg-out", type=Path, default=None, help="مجلد الخلفيات (assets/backgrounds). لو مش محدد: <out>/../backgrounds")
    ap.add_argument("--size", default="500x860")
    ap.add_argument("--tol", type=int, default=40)
    ap.add_argument("--holes", action="store_true")
    ap.add_argument("--rembg", action="store_true")
    ap.add_argument("--colors", type=int, default=256, help="ضغط ألوان الشخصيات. 0 = بدون ضغط")
    ap.add_argument("--bg-colors", type=int, default=256, help="ضغط ألوان الخلفيات. 0 = بدون ضغط")
    a = ap.parse_args()

    m = re.fullmatch(r"(\d+)x(\d+)", a.size)
    if not m:
        print("--size لازم يكون زي 500x860")
        return 2
    size = (int(m[1]), int(m[2]))
    bg_out = a.bg_out or (a.out.parent / "backgrounds")

    chars, bgs = discover(a.raw)
    if not chars and not bgs:
        print("مفيش صور بأسماء صح. راجع شكل المجلد في أول الملف.")
        return 1

    grand = 0
    for (name, outfit), poses in sorted(chars.items()):
        label = f"{name} [زي: {outfit}]" if outfit else name
        miss = [e for e in EMOTIONS if e not in poses]
        print(f"- {label}: {len(poses)} صورة" + (f"  (ناقص: {', '.join(miss)} → هيتبدّل بالأصلي/neutral)" if miss else ""))
        dest = a.out / name / "outfits" / outfit if outfit else a.out / name
        grand += process_character(name, poses, dest, size, a.tol, a.holes, a.rembg, a.colors)
    for b in bgs:
        try:
            grand += process_background(b, bg_out, a.bg_colors)
        except Exception as e:  # noqa: BLE001
            print(f"   ! خلفية {b.name} فشلت: {e}")
    print(f"\nتم: {len({c for c, _ in chars})} شخصية ({len(chars)} مجموعة صور بالأزياء) + {len(bgs)} خلفية  |  الحجم الكلي {grand / 1e6:.1f} MB")
    print("المساحة المتاحة على السيرفر 512MB (مستخدم ~179MB). خلّي الإضافة أقل من ~150MB.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
