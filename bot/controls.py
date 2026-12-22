"""
bot/controls.py — أزرار إيقاف/إيقاف مؤقت الفيديو + رفع/إدارة الأصول من تليجرام.
مكتوب لـ python-telegram-bot v20+.

متغير بيئة اختياري:
  ADMIN_IDS=123456,789012   (مين يقدر يرفع أصول ويوقف؛ لو فاضي الكل يقدر)
  ASSETS_DIR=assets
"""
import asyncio
import json
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters,
)

from engine.assets_manager import (
    IMG_EXT, AUDIO_EXT, KINDS, delete_asset, import_audio, import_image,
    import_zip, parse_caption, safe_name, scan_assets,
)
from pipeline.story_pipeline import run_cartoon_episode_pipeline

ASSETS_DIR = os.getenv("ASSETS_DIR", "assets")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()}
STOP_BTN = InlineKeyboardButton("⏹ إيقاف الفيديو", callback_data="stop_job")
RECOVER_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("▶️ استكمال الحلقة", callback_data="do_continue")],
    [InlineKeyboardButton("📤 ابعت الفيديو المجمع", callback_data="do_sendlast")],
])
SENDLAST_KB = InlineKeyboardMarkup([[InlineKeyboardButton("📤 ابعت الفيديو المجمع", callback_data="do_sendlast")]])
PAUSE_KB = InlineKeyboardMarkup([[InlineKeyboardButton("⏸ إيقاف مؤقت", callback_data="pause_job"), STOP_BTN]])
RESUME_KB = InlineKeyboardMarkup([[InlineKeyboardButton("▶️ استئناف", callback_data="resume_job"), STOP_BTN]])

# ---- حالة الحلقة الجارية: بتتحفظ عشان /continue يكمّل بعد أي restart أو drop للسيرفر ----
from engine.tg_stream import reply_media
from engine.compress import compress_video

JOB_STATE = Path("temp") / "job_state.json"


YOUTUBE_UPLOAD_STATE = (
    Path(__file__).resolve().parents[1]
    / "youtube_data"
    / "upload_state.json"
)


def read_youtube_upload_state() -> dict:
    if not YOUTUBE_UPLOAD_STATE.exists():
        return {"episodes": {}}

    data = json.loads(YOUTUBE_UPLOAD_STATE.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("episodes"), dict):
        raise RuntimeError("YouTube upload state file has an invalid format.")
    return data


def write_youtube_upload_state(data: dict) -> None:
    YOUTUBE_UPLOAD_STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = YOUTUBE_UPLOAD_STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, YOUTUBE_UPLOAD_STATE)


YOUTUBE_TOKEN = Path(__file__).resolve().parents[1] / "youtube_token.json"


async def safe_answer(q, *args, **kwargs) -> None:
    """q.answer من غير ما يوقف الـ handler لو الضغطة قديمة (Query is too old بعد restart)."""
    try:
        await q.answer(*args, **kwargs)
    except Exception:  # noqa: BLE001
        pass


async def youtube_retry_cmd(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """إعادة محاولة حلقة محفوظة بحالة prepared فقط."""
    message = update.effective_message
    if not is_admin(update):
        await message.reply_text("⛔ الأمر متاح للمسؤول فقط.")
        return

    if not update.effective_chat:
        return

    try:
        ledger = read_youtube_upload_state()
        episodes = ledger["episodes"]
        chat_id = update.effective_chat.id

        if context.args:
            if len(context.args) != 1:
                await message.reply_text("استخدم: /youtube_retry أو /youtube_retry EPISODE_ID")
                return
            episode_id = context.args[0].strip()
            entry = episodes.get(episode_id)
            if not entry or entry.get("chat_id") != chat_id:
                await message.reply_text("لم أجد هذه الحلقة ضمن سجلات محادثتك.")
                return
        else:
            candidates = [
                (key, value)
                for key, value in episodes.items()
                if value.get("chat_id") == chat_id
                and value.get("status") == "prepared"
            ]
            if len(candidates) == 0:
                await message.reply_text("لا توجد حلقة بحالة prepared جاهزة لإعادة المحاولة.")
                return
            if len(candidates) > 1:
                ids = "\n".join(key for key, _ in candidates)
                await message.reply_text(
                    "وجدت أكثر من حلقة جاهزة. حدّد واحدة بالأمر:\n"
                    "/youtube_retry EPISODE_ID\n\n" + ids
                )
                return
            episode_id, entry = candidates[0]

        status = entry.get("status")
        if status == "uploaded":
            await message.reply_text(
                "ℹ️ الحلقة مرفوعة بالفعل، لن أكررها.\n" + entry.get("url", "")
            )
            return
        if status == "pending":
            await message.reply_text(
                "⚠️ حالة الرفع pending وغير مؤكدة. راجع YouTube Studio أولًا؛ "
                "لن أعيد الرفع لتجنب التكرار."
            )
            return
        if status != "prepared":
            await message.reply_text("الحالة الحالية لا تسمح بإعادة المحاولة.")
            return

        video_path = Path(entry.get("video_path", ""))
        thumb_value = entry.get("thumbnail_path")
        thumb_path = Path(thumb_value) if thumb_value else None

        if not video_path.is_file():
            await message.reply_text("ملف الفيديو المحفوظ غير موجود؛ لم أبدأ الرفع.")
            return
        if thumb_path and not thumb_path.is_file():
            thumb_path = None

        if not YOUTUBE_TOKEN.is_file():
            await message.reply_text("⚠️ ملف youtube_token.json مش موجود. ارفعه وبعدين ابعت /youtube_retry")
            return

        # نسجل pending قبل الاتصال؛ لا نعيد المحاولة تلقائيًا بعد انقطاع غير مؤكد.
        entry["status"] = "pending"
        entry["started_at"] = time.time()
        write_youtube_upload_state(ledger)

        def _retry_upload():
            from youtube_uploader import upload_video
            return upload_video(
                video_path=str(video_path),
                title=entry.get("title") or entry.get("topic") or "Fruits Stories",
                description=entry.get(
                    "description", "A new episode from Fruits Stories."
                ),
                thumbnail_path=str(thumb_path) if thumb_path else None,
                privacy_status="private",
            )

        result = await asyncio.get_running_loop().run_in_executor(
            None, _retry_upload
        )

        entry.update({
            "status": "uploaded",
            "video_id": result["video_id"],
            "url": result["url"],
            "privacy_status": "private",
            "uploaded_at": time.time(),
        })
        write_youtube_upload_state(ledger)
        video_path.unlink(missing_ok=True)  # اترفع خلاص: وفّر المساحة

        reply = f"✅ اترفعت واتجدولت: {result['publish_local']} بتوقيت مصر\n{result['url']}"
        if result.get("thumbnail_error"):
            reply += "\n⚠️ الفيديو اترفع لكن الصورة المصغّرة لم تُرفع: " + result["thumbnail_error"]
        await message.reply_text(reply)

    except Exception as exc:
        if type(exc).__name__ == "UploadNotStarted":
            entry["status"] = "prepared"
            write_youtube_upload_state(ledger)
            await message.reply_text(f"⚠️ الرفع مبدأش: {str(exc)[:180]}\nصلّح المشكلة وابعت /youtube_retry")
            return
        await message.reply_text(
            "⚠️ لم أتمكن من تأكيد نتيجة الرفع. الحالة تظل pending لمنع التكرار. "
            "راجع YouTube Studio قبل أي إجراء آخر.\n"
            + str(exc)[:180]
        )


def save_job_state(chat_id: int, topic: str, kwargs: dict, auto_resumes: int | None = None) -> None:
    """يحافظ على هوية الحلقة عند الاستكمال ويولّد هوية جديدة للحلقة الجديدة."""
    prev = {}
    try:
        prev = json.loads(JOB_STATE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        pass
    except Exception:
        prev = {}

    continuing = bool(kwargs.get("resume")) and prev.get("topic") == topic
    episode_id = (
        prev.get("episode_id")
        if continuing and prev.get("episode_id")
        else uuid.uuid4().hex
    )

    if auto_resumes is None:
        auto_resumes = int(prev.get("auto_resumes", 0)) if continuing else 0

    safe = {
        k: v for k, v in kwargs.items()
        if isinstance(v, (str, int, float, bool)) and k != "resume"
    }
    data = {
        "chat_id": chat_id,
        "topic": topic,
        "kwargs": safe,
        "auto_resumes": auto_resumes,
        "episode_id": episode_id,
    }

    if prev.get("phase") and continuing:
        data["phase"] = prev["phase"]

    JOB_STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = JOB_STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, JOB_STATE)


def load_job_state() -> dict | None:
    try:
        st = json.loads(JOB_STATE.read_text(encoding="utf-8"))
        return st if st.get("topic") and (Path("temp") / "current_episode").exists() else None
    except Exception:  # noqa: BLE001
        return None


def clear_job_state() -> None:
    JOB_STATE.unlink(missing_ok=True)


def mark_job_phase(phase: str) -> None:
    """بيسجّل مرحلة الحلقة في ملف الحالة (uploading = الحلقة خلصت وبتتبعت، sent = اتبعتت) عشان restart وقت الإرسال ما يعيدش الإنتاج في لفة."""
    try:
        st = json.loads(JOB_STATE.read_text(encoding="utf-8"))
        st["phase"] = phase
        tmp = JOB_STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, JOB_STATE)
    except Exception:  # noqa: BLE001
        pass


class _ShimMessage:
    def __init__(self, bot, chat_id):
        self._bot, self._chat_id = bot, chat_id

    async def reply_text(self, text, **kw):
        return await self._bot.send_message(self._chat_id, text, **kw)

    async def reply_video(self, video, **kw):
        return await self._bot.send_video(self._chat_id, video, **kw)

    async def reply_document(self, document, **kw):
        return await self._bot.send_document(self._chat_id, document, **kw)

    async def reply_photo(self, photo, **kw):
        return await self._bot.send_photo(self._chat_id, photo, **kw)


class ChatShim:
    """بديل خفيف لـ Update: بنبدأ الإنتاج من غير رسالة من المستخدم (استكمال تلقائي بعد restart)."""

    def __init__(self, bot, chat_id: int):
        from types import SimpleNamespace
        self.effective_chat = SimpleNamespace(id=chat_id)
        self.effective_user = None
        self.effective_message = _ShimMessage(bot, chat_id)


AUTO_RESUME_MAX = int(os.getenv("AUTO_RESUME_MAX", "20"))  # أقصى عدد محاولات استكمال تلقائي جوه نفس التشغيل


HELP_ASSETS = (
    "📁 رفع أصول: ابعت الملف *كـ File/Document* (عشان الشفافية متضيعش) مع كابشن:\n"
    "`bg forest` ← خلفية\n"
    "`char hero shock` ← تعبير شخصية (بدون تعبير = neutral)\n"
    "`sfx boom` ← مؤثر صوتي\n"
    "أو ابعت ملف ZIP فيه فولدرات backgrounds/ و characters/<اسم>/ و sfx/\n\n"
    "/assets — عرض الأصول\n"
    "/delasset bg forest | char hero | char hero shock | sfx boom"
)


def is_admin(update: Update) -> bool:
    return not ADMIN_IDS or (update.effective_user and update.effective_user.id in ADMIN_IDS)


# ============================================================ إدارة الفيديو الجاري
class JobManager:
    """
    فيديو واحد في المرة. الـ pipeline بيشتغل كـ background task (مش جوه الـ handler)
    عشان زر الإيقاف والأوامر التانية تفضل شغالة أثناء الإنتاج.
    """

    def __init__(self):
        self.task: asyncio.Task | None = None
        self.cancel_event = threading.Event()
        self.pause_event = threading.Event()
        self.topic = ""
        self.started = 0.0
        self.starting = False
        self.youtube_retry_busy = False

    @property
    def busy(self) -> bool:
        return self.starting or (self.task is not None and not self.task.done())

    @property
    def paused(self) -> bool:
        return self.busy and self.pause_event.is_set()

    def _kb(self) -> InlineKeyboardMarkup:
        return RESUME_KB if self.paused else PAUSE_KB

    async def start(self, update: Update, topic: str, vault=None, **pipeline_kwargs):
        if self.busy or self.youtube_retry_busy:
            await update.effective_message.reply_text(
                "⏳ فيه عملية فيديو أو إعادة رفع شغالة حاليًا. انتظر لحد ما تخلص."
            )
            return

        self.starting = True
        try:
            self.topic, self.started = topic, time.monotonic()
            if update.effective_chat:
                save_job_state(update.effective_chat.id, topic, pipeline_kwargs)
            self.cancel_event = threading.Event()
            self.pause_event = threading.Event()
            status = await update.effective_message.reply_text(
                f"🚀 بدأت إنتاج: {topic}", reply_markup=self._kb()
            )
            self.task = asyncio.create_task(
                self._runner(update, status, topic, vault, pipeline_kwargs),
                name="video_job",
            )
        finally:
            self.starting = False

    async def _runner(self, update, status, topic, vault, kwargs):
        last = {"text": ""}

        async def on_progress(msg: str):
            if msg == last["text"]:
                return
            last["text"] = msg
            try:
                await status.edit_text(msg, reply_markup=self._kb())
            except Exception:  # noqa: BLE001
                pass

        try:
            attempt = 0
            while True:
                run_kwargs = {**kwargs, "resume": True} if attempt else dict(kwargs)
                try:
                    result = await run_cartoon_episode_pipeline(
                        topic=topic, vault=vault, on_progress=on_progress,
                        cancel_event=self.cancel_event, pause_event=self.pause_event, assets_dir=ASSETS_DIR, **run_kwargs,
                    )
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    attempt += 1
                    # أخطاء إعداد مش هتتحل بالإعادة (مفتاح غلط) → ما نلفّش
                    if attempt > AUTO_RESUME_MAX or self.cancel_event.is_set() or "GEMINI_API_KEY" in str(e):
                        raise
                    delay = min(30 * attempt, 300)
                    last["text"] = ""
                    try:
                        await status.edit_text(
                            f"⚠️ حصل عطل: {str(e)[:160]}\n♻️ هكمّل تلقائياً من آخر نقطة بعد {delay}ث "
                            f"(محاولة {attempt}/{AUTO_RESUME_MAX}) — المشاهد اللي خلصت مش هتتعاد.",
                            reply_markup=self._kb())
                    except Exception:  # noqa: BLE001
                        pass
                    await asyncio.sleep(delay)
            await status.edit_text(f"✅ خلص: {result['title']} ({result['total_scenes']} مشهد)")
            mark_job_phase("uploading")

            # احفظ نسخة مستقلة ليوتيوب قبل تنظيف ملفات تيليجرام
            youtube_archive_video = None
            youtube_archive_thumb = None
            try:
                import shutil
                archive_dir = Path(__file__).resolve().parents[1] / "youtube_data" / "archive"
                archive_dir.mkdir(parents=True, exist_ok=True)

                # اقرأ هوية الحلقة قبل إنشاء أسماء ملفات الأرشيف.
                job_data = json.loads(JOB_STATE.read_text(encoding="utf-8"))
                episode_id = job_data.get("episode_id")
                if not episode_id:
                    raise RuntimeError("Missing episode ID; archive was not registered.")

                source_video = Path(result["final_video_path"])
                if not source_video.is_file():
                    raise FileNotFoundError("Final video is missing.")

                youtube_archive_video = archive_dir / f"episode_{episode_id}.mp4"
                youtube_archive_video.unlink(missing_ok=True)
                try:
                    os.link(source_video, youtube_archive_video)  # من غير ما ياخد مساحة إضافية
                except OSError:
                    shutil.copy2(source_video, youtube_archive_video)

                source_thumb = Path(result.get("thumbnail_path") or "")
                if source_thumb.is_file():
                    youtube_archive_thumb = archive_dir / f"thumbnail_{episode_id}{source_thumb.suffix}"
                    shutil.copy2(source_thumb, youtube_archive_thumb)

                # سجّل النسخة فور حفظها، حتى لا تضيع بعد Restart.
                ledger = read_youtube_upload_state()
                episodes = ledger["episodes"]
                previous = episodes.get(episode_id, {})

                if previous.get("status") not in ("uploaded", "pending"):
                    episodes[episode_id] = {
                        "status": "prepared",
                        "chat_id": update.effective_chat.id,
                        "topic": job_data.get("topic", ""),
                        "title": result["title"],
                        "description": "A new episode from Fruits Stories.",
                        "video_path": str(youtube_archive_video),
                        "thumbnail_path": (
                            str(youtube_archive_thumb)
                            if youtube_archive_thumb else None
                        ),
                        "created_at": time.time(),
                    }
                    write_youtube_upload_state(ledger)

            except Exception as e:
                youtube_archive_video = None
                await update.effective_message.reply_text(
                    f"⚠️ تعذّر تجهيز نسخة YouTube: {str(e)[:180]}\n"
                    "إرسال Telegram سيستمر بشكل طبيعي."
                )

  # لو السيرفر وقع من هنا لحد الإرسال: ما نعيدش الحلقة تلقائياً (لفة لا نهائية)
            parts = [Path(p) for p in result.get("final_parts") or [result["final_video_path"]]]
            small = Path(result["small_path"]) if result.get("small_path") else None
            recs = result.get("vault_records") or []
            rec_id = (recs[0] or {}).get("file_id") if recs else None
            sent = 0
            for n, part in enumerate(parts, start=1):
                if not part.exists():
                    continue
                cap = result["title"] + (f" — جزء {n}/{len(parts)} (الجودة الأصلية)" if len(parts) > 1 else "")
                try:
                    fid = rec_id if result.get("vault_matches_final") else None  # من المخزن: من غير رفع/رامات
                    await reply_media(update.effective_message, file_id=fid, path=part,
                                      kind="video" if len(parts) == 1 else "document", caption=cap)
                    sent += 1
                except Exception as e:  # noqa: BLE001
                    await update.effective_message.reply_text(f"⚠️ تعذّر إرسال الجزء {n}: {str(e)[:150]}")
            if len(parts) > 1 and not (small and small.exists()):
                # النسخة المضغوطة ما اتعملتش في الـ pipeline: جرّب تعملها هنا، ولو فشلت قول السبب صراحة
                final_p = Path(result["final_video_path"])
                if final_p.exists():
                    small = final_p.with_name(final_p.stem + "_small.mp4")
                    try:
                        await update.effective_message.reply_text("🗜️ بعمل النسخة الكاملة المضغوطة...")
                        await asyncio.get_running_loop().run_in_executor(
                            None, lambda: compress_video(str(final_p), dest=str(small)))
                    except Exception as e:  # noqa: BLE001
                        small.unlink(missing_ok=True)
                        small = None
                        await update.effective_message.reply_text(f"⚠️ فشل عمل النسخة المضغوطة: {str(e)[:300]}")
                else:
                    await update.effective_message.reply_text("⚠️ الفيديو الأصلي مش موجود على السيرفر، مقدرتش أعمل نسخة مضغوطة.")
            if small and small.exists():  # نسخة كاملة مضغوطة بجانب الأجزاء
                try:
                    fid = rec_id if result.get("vault_matches_small") else None
                    await reply_media(update.effective_message, file_id=fid, path=small, kind="video",
                                      caption=f"{result['title']} — 🗜️ نسخة كاملة مضغوطة في فيديو واحد")
                except Exception as e:  # noqa: BLE001
                    await update.effective_message.reply_text(f"⚠️ تعذّر إرسال النسخة المضغوطة: {str(e)[:150]}")
            thumb = result.get("thumbnail_path")
            if thumb and Path(thumb).exists():
                titles = result.get("titles") or []
                cap = "🖼️ صورة مصغّرة مقترحة (1280x720)"
                if titles:
                    cap += "\n🏷️ عناوين مقترحة (≤60 حرف):\n" + "\n".join(f"{i}) {t}" for i, t in enumerate(titles, 1))
                try:
                    await reply_media(update.effective_message, file_id=None, path=thumb, kind="photo", caption=cap[:1000])
                except Exception as e:  # noqa: BLE001
                    await update.effective_message.reply_text(f"⚠️ تعذّر إرسال الصورة المصغّرة: {str(e)[:120]}")

            # ارفع النسخة المستقلة بعد إرسال Telegram مع حماية من تكرار الحلقة
            if youtube_archive_video:
                try:
                    try:
                        job_state = json.loads(JOB_STATE.read_text(encoding="utf-8"))
                    except Exception:
                        job_state = {}
                    episode_id = job_state.get("episode_id")
                    if not episode_id:
                        raise RuntimeError(
                            "Missing episode ID; refusing an unsafe YouTube upload."
                        )

                    ledger = read_youtube_upload_state()
                    episodes = ledger["episodes"]
                    previous = episodes.get(episode_id, {})
                    previous_status = previous.get("status")

                    if previous_status == "uploaded":
                        message = (
                            "ℹ️ الحلقة دي مسجلة بالفعل على YouTube. "
                            "لم أرفع نسخة جديدة.\n"
                            + previous.get("url", "")
                        )
                        await update.effective_message.reply_text(message)

                    elif previous_status == "pending":
                        await update.effective_message.reply_text(
                            "⚠️ فيه محاولة رفع سابقة نتيجتها غير مؤكدة.\n"
                            "منعت إعادة الرفع لتجنب تكرار الفيديو. "
                            "راجع YouTube Studio أولًا، ولا تبدأ محاولة جديدة "
                            "قبل التأكد من حالة الحلقة."
                        )

                    elif not YOUTUBE_TOKEN.is_file():
                        await update.effective_message.reply_text(
                            "⚠️ ملف youtube_token.json مش موجود، فمبدأتش الرفع.\n"
                            "ارفعه وبعدين ابعت /youtube_retry"
                        )

                    else:
                        # نسجل المحاولة قبل الاتصال بـ YouTube.
                        # لو البرنامج توقف أثناء الرفع، تظل الحالة pending.
                        episodes[episode_id] = {
                            **previous,
                            "status": "pending",
                            "video_path": str(youtube_archive_video),
                            "title": result["title"],
                            "description": "A new episode from Fruits Stories.",
                            "thumbnail_path": (
                                str(youtube_archive_thumb)
                                if youtube_archive_thumb else None
                            ),
                            "started_at": time.time(),
                        }
                        write_youtube_upload_state(ledger)

                        def _upload_to_youtube():
                            from youtube_uploader import upload_video
                            return upload_video(
                                video_path=str(youtube_archive_video),
                                title=result["title"],
                                description="A new episode from Fruits Stories.",
                                thumbnail_path=(
                                    str(youtube_archive_thumb)
                                    if youtube_archive_thumb else None
                                ),
                                privacy_status="private",
                            )

                        upload_result = await asyncio.get_running_loop().run_in_executor(
                            None, _upload_to_youtube
                        )

                        episodes[episode_id] = {
                            **episodes.get(episode_id, {}),
                            "status": "uploaded",
                            "video_id": upload_result["video_id"],
                            "url": upload_result["url"],
                            "privacy_status": "private",
                            "uploaded_at": time.time(),
                        }
                        write_youtube_upload_state(ledger)
                        youtube_archive_video.unlink(missing_ok=True)  # اترفع خلاص: وفّر المساحة

                        message = (
                            f"✅ اترفعت واتجدولت: {upload_result['publish_local']} بتوقيت مصر\n"
                            + upload_result["url"]
                        )
                        if upload_result.get("thumbnail_error"):
                            message += (
                                "\n⚠️ الفيديو اترفع، لكن الصورة المصغّرة لم تُرفع: "
                                + upload_result["thumbnail_error"]
                            )
                        await update.effective_message.reply_text(message)

                except Exception as e:
                    if type(e).__name__ == "UploadNotStarted":
                        episodes[episode_id]["status"] = "prepared"
                        write_youtube_upload_state(ledger)
                        await update.effective_message.reply_text(
                            f"⚠️ الرفع مبدأش: {str(e)[:180]}\nصلّح المشكلة وابعت /youtube_retry"
                        )
                    else:
                        await update.effective_message.reply_text(
                        f"⚠️ لم أتمكن من تأكيد اكتمال رفع YouTube: {str(e)[:200]}\n"
                        "لم أكرر محاولة الرفع تلقائيًا. راجع YouTube Studio "
                        "قبل أي محاولة أخرى. نسخة الفيديو محفوظة في "
                        "youtube_data/archive."
                    )

            if len(parts) > 1 and sent:
                await update.effective_message.reply_text(
                    "🧩 الأجزاء بالجودة الأصلية (حد تليجرام 50MB)، والنسخة المضغوطة فيديو واحد كامل. لدمج الأجزاء بدون فقد جودة:\n"
                    "ffmpeg -f concat -safe 0 -i list.txt -c copy full.mp4\n"
                    "(list.txt فيه سطر `file 'اسم_الجزء.mp4'` لكل جزء بالترتيب)")
            # امسح النسخة المحلية بس لو اتبعتت أو اتحفظت في المخزن
            if sent == len(parts):
                clear_job_state()  # خلصت وانبعتت: مفيش حاجة تتكمّل
                for part in parts:
                    part.unlink(missing_ok=True)
                if small:
                    small.unlink(missing_ok=True)
                Path(result["final_video_path"]).unlink(missing_ok=True)
        except asyncio.CancelledError:
            try:
                await status.edit_text("⏹ تم إيقاف الفيديو وتنظيف الملفات المؤقتة.")
            except Exception:  # noqa: BLE001
                pass
        except Exception as e:  # noqa: BLE001
            try:
                await status.edit_text(f"❌ فشل الإنتاج: {str(e)[:300]}", reply_markup=RECOVER_KB if load_job_state() else None)
            except Exception:  # noqa: BLE001
                pass

    def stop(self) -> bool:
        if not self.busy:
            return False
        clear_job_state()  # إيقاف متعمَّد: ما نسألش عن استكمال بعدين
        self.cancel_event.set()
        self.pause_event.clear()
        self.task.cancel()
        return True

    def pause(self) -> bool:
        if not self.busy or self.pause_event.is_set():
            return False
        self.pause_event.set()
        return True

    def resume(self) -> bool:
        if not self.busy or not self.pause_event.is_set():
            return False
        self.pause_event.clear()
        return True

    async def on_pause_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        q = update.callback_query
        if not is_admin(update):
            await safe_answer(q, "مش مسموحلك توقف الفيديو", show_alert=True)
            return
        resuming = q.data == "resume_job"
        ok = self.resume() if resuming else self.pause()
        await safe_answer(q, ("▶️ تم الاستئناف" if resuming else "⏸ هيقف عند أقرب نقطة") if ok else "مفيش فيديو شغال")
        try:  # بدّل الزر فوراً بين إيقاف مؤقت / استئناف
            await q.edit_message_reply_markup(reply_markup=self._kb())
        except Exception:  # noqa: BLE001
            pass

    async def on_pause_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not is_admin(update):
            return
        ok = self.pause()
        await update.effective_message.reply_text(
            "⏸ هيقف مؤقتاً عند أقرب نقطة. /resume للاستئناف." if ok
            else ("الفيديو واقف مؤقتاً بالفعل." if self.paused else "مفيش فيديو شغال دلوقتي."))

    async def on_resume_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not is_admin(update):
            return
        await update.effective_message.reply_text("▶️ تم الاستئناف." if self.resume() else "مفيش فيديو واقف مؤقتاً.")

    async def on_stop_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        q = update.callback_query
        if not is_admin(update):
            await safe_answer(q, "مش مسموحلك توقف الفيديو", show_alert=True)
            return
        await safe_answer(q, "جاري الإيقاف..." if self.stop() else "مفيش فيديو شغال")

    async def on_stop_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not is_admin(update):
            return
        await update.effective_message.reply_text("⏹ جاري الإيقاف..." if self.stop() else "مفيش فيديو شغال دلوقتي.")


# ============================================================ الأصول
async def on_asset_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or not is_admin(update):
        return

    doc, photo, audio = msg.document, (msg.photo[-1] if msg.photo else None), msg.audio
    fname = (doc.file_name if doc else audio.file_name if audio and audio.file_name else "") or ""
    ext = Path(fname).suffix.lower()
    is_zip = bool(doc and ext == ".zip")
    parsed = parse_caption(msg.caption or "")
    if not is_zip and not parsed:
        return  # مش رفع أصول، سيبه لباقي الـ handlers

    tg_file = await (doc or photo or audio).get_file()
    with tempfile.TemporaryDirectory() as tmp:
        src = str(Path(tmp) / ("upload" + (ext or ".jpg")))
        await tg_file.download_to_drive(src)
        try:
            if is_zip:
                counts = await asyncio.to_thread(import_zip, ASSETS_DIR, src)
                await msg.reply_text(
                    f"✅ تم الاستيراد: {counts['backgrounds']} خلفية، {counts['characters']} صورة شخصية، "
                    f"{counts['sfx']} مؤثر. (تخطّيت {counts['skipped']})"
                )
                return
            kind, name, emotion = parsed
            if kind == "sfx":
                dest = await asyncio.to_thread(import_audio, ASSETS_DIR, src, name)
            else:
                dest = await asyncio.to_thread(import_image, ASSETS_DIR, src, kind, name, emotion)
            note = "\n⚠️ اتبعتت كصورة عادية: تليجرام شال الشفافية. ابعتها كـ File." if (photo and kind == "characters") else ""
            await msg.reply_text(f"✅ اتحفظ: {dest.relative_to(ASSETS_DIR)}{note}")
        except Exception as e:  # noqa: BLE001
            await msg.reply_text(f"❌ فشل الاستيراد: {str(e)[:200]}")


async def cmd_assets(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    a = scan_assets(ASSETS_DIR)
    chars = "\n".join(f"  • {n}: {', '.join(e) or '—'}" for n, e in a["characters"].items()) or "  —"
    await update.effective_message.reply_text(
        f"🖼 خلفيات ({len(a['backgrounds'])}): {', '.join(a['backgrounds']) or '—'}\n\n"
        f"🧍 شخصيات ({len(a['characters'])}):\n{chars}\n\n"
        f"🔊 مؤثرات ({len(a['sfx'])}): {', '.join(a['sfx']) or '—'}\n\n" + HELP_ASSETS,
        parse_mode="Markdown",
    )


async def cmd_delasset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    args = context.args or []
    if len(args) < 2 or args[0].lower() not in KINDS:
        await update.effective_message.reply_text("الاستخدام: /delasset bg forest  |  char hero  |  char hero shock  |  sfx boom")
        return
    kind, name = KINDS[args[0].lower()], safe_name(args[1])
    emotion = safe_name(args[2]) if len(args) > 2 else ""
    ok = bool(name) and delete_asset(ASSETS_DIR, kind, name, emotion or "")
    await update.effective_message.reply_text("🗑 اتحذف." if ok else "مش لاقي الأصل ده.")


# ============================================================ تسجيل في البوت
def register(app, jobs: JobManager):
    app.add_handler(CallbackQueryHandler(jobs.on_stop_button, pattern="^stop_job$"))
    app.add_handler(CallbackQueryHandler(jobs.on_pause_button, pattern="^(pause_job|resume_job)$"))
    app.add_handler(CommandHandler("stop", jobs.on_stop_command))
    app.add_handler(CommandHandler("pause", jobs.on_pause_command))
    app.add_handler(CommandHandler("resume", jobs.on_resume_command))
    app.add_handler(CommandHandler("assets", cmd_assets))
    app.add_handler(CommandHandler("delasset", cmd_delasset))
    app.add_handler(
        MessageHandler(filters.Document.ALL | filters.PHOTO | filters.AUDIO, on_asset_upload),
        group=1,
    )
