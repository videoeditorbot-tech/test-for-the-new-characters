"""إنتاج يومي تلقائي: شورت 8 ص، طويل 2 ظ، شورت 8 م (بتوقيت القاهرة). بينتج النهارده فيديوهات بكرة."""
import asyncio
import json
import os
import random
import shutil
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from pipeline.story_pipeline import run_cartoon_episode_pipeline
from youtube_uploader import UploadNotStarted, upload_video

ASSETS_DIR = os.getenv("ASSETS_DIR", "assets")
CAIRO = ZoneInfo("Africa/Cairo")
ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "youtube_data" / "daily_state.json"
WORK = ROOT / "temp" / "daily"
START_HOUR = int(os.getenv("DAILY_START_HOUR", "15"))  # ساعة بداية إنتاج فيديوهات بكرة
SLOTS = {"short_am": 8, "long": 14, "short_pm": 20}
GENRES = ["لغز", "مغامرة", "خيال علمي", "كوميديا", "تشويق", "قصة إنسانية", "غموض في المدرسة", "رحلة"]


def load_state() -> dict:
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE)


def to_vertical(src: str, dest: str) -> None:
    """يحوّل لـ 9:16 (720x1280) بخلفية مغبّشة من غير ما يقص الشخصيات."""
    vf = ("[0:v]split[a][b];[a]scale=720:1280:force_original_aspect_ratio=increase,"
          "crop=720:1280,boxblur=20:2[bg];[b]scale=720:-2[fg];[bg][fg]overlay=0:(H-h)/2,setsar=1")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-filter_complex", vf,
                    "-threads", "1", "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
                    "-pix_fmt", "yuv420p", "-c:a", "copy", dest], check=True)


def publish_time(day: str, hour: int) -> str:
    slot = datetime.fromisoformat(day).replace(hour=hour, tzinfo=CAIRO)
    soonest = datetime.now(CAIRO) + timedelta(minutes=15)
    while slot <= soonest:  # اتأخرنا: نفس الساعة في أقرب يوم
        slot += timedelta(days=1)
    return slot.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def make_one(day, name, state, jobs, say):
    item = state[day].setdefault(name, {"status": "new"})
    if item["status"] in ("done", "uploading", "cancelled"):
        return  # uploading = نتيجته غير مؤكدة، ما نكررش
    short = name != "long"
    work = WORK / f"{day}_{name}"

    if item["status"] != "ready":
        resume = item["status"] == "rendering"
        item.setdefault("topic", f"قصة {random.choice(GENRES)} جديدة ومبتكرة من اختيارك"
                                 + (" قصيرة جداً بتخلص في أقل من دقيقة" if short else ""))
        item["status"] = "rendering"
        save_state(state)
        extra = {"total_parts": 1, "scenes_per_part": 7, "resolution": (640, 480)} if short else {}
        jobs.cancel_event, jobs.pause_event = threading.Event(), threading.Event()
        jobs.topic = item["topic"]
        jobs.task = asyncio.create_task(run_cartoon_episode_pipeline(
            topic=item["topic"], work_dir=str(work), assets_dir=ASSETS_DIR, resume=resume,
            cancel_event=jobs.cancel_event, pause_event=jobs.pause_event, **extra))
        try:
            result = await jobs.task
        except asyncio.CancelledError:
            if not jobs.cancel_event.is_set():
                raise
            item["status"] = "cancelled"
            save_state(state)
            return
        video = result["final_video_path"]
        if short:
            vertical = str(work / "short.mp4")
            await asyncio.to_thread(to_vertical, video, vertical)
            video = vertical
        item.update(status="ready", video=video, title=result["title"],
                    thumb=None if short else (result.get("thumbnail_path") or None))
        save_state(state)

    item["status"] = "uploading"
    save_state(state)
    try:
        res = await asyncio.to_thread(
            upload_video, item["video"],
            (item["title"][:90] + " #Shorts") if short else item["title"],
            "", item["thumb"], publish_at=publish_time(day, SLOTS[name]))
    except UploadNotStarted:
        item["status"] = "ready"
        save_state(state)
        raise
    item.update(status="done", url=res["url"])
    save_state(state)
    shutil.rmtree(work, ignore_errors=True)
    await say(f"✅ {name}: متجدول {res['publish_local']}\n{res['url']}")


async def daily_loop(app, jobs, chat_id):
    async def say(text):
        try:
            await app.bot.send_message(chat_id, text)
        except Exception as e:  # noqa: BLE001
            print(f"[daily] {e}", flush=True)

    while True:
        now = datetime.now(CAIRO)
        try:
            state = load_state()
            if now.hour >= START_HOUR:
                state.setdefault((now + timedelta(days=1)).date().isoformat(), {})
            for old in WORK.glob("*"):  # وفّر المساحة: امسح شغل الأيام اللي فاتت
                if old.name[:10] < now.date().isoformat():
                    shutil.rmtree(old, ignore_errors=True)
            for day in sorted(state):
                if day < now.date().isoformat():
                    continue
                for name in SLOTS:
                    if jobs.busy or jobs.youtube_retry_busy:
                        break
                    jobs.starting = True  # يمنع إنتاج يدوي في نفس الوقت
                    try:
                        await make_one(day, name, state, jobs, say)
                    except Exception as e:  # noqa: BLE001
                        await say(f"⚠️ الإنتاج اليومي ({name}): {str(e)[:200]}")
                    finally:
                        jobs.starting = False
        except Exception as e:  # noqa: BLE001
            await say(f"⚠️ الإنتاج اليومي: {str(e)[:200]}")
        await asyncio.sleep(900)  # يراجع كل ربع ساعة
