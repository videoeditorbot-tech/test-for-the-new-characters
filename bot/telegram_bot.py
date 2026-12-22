import os

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from telegram.ext import CallbackQueryHandler

from bot.controls import RECOVER_KB, ChatShim, save_job_state, SENDLAST_KB, JobManager, is_admin, load_job_state, mark_job_phase, register, youtube_retry_cmd
from storage.telegram_vault import TelegramVaultManager
from engine.tg_stream import reply_media

jobs = JobManager()


async def youtube_retry_guarded(update, context):
    if jobs.busy or jobs.youtube_retry_busy:
        await update.effective_message.reply_text(
            "⚠️ فيه عملية فيديو شغالة حاليًا. انتظر لحد ما تخلص قبل إعادة الرفع."
        )
        return

    jobs.youtube_retry_busy = True
    try:
        await youtube_retry_cmd(update, context)
    finally:
        jobs.youtube_retry_busy = False


async def safe_answer(q, *args, **kwargs) -> None:
    """q.answer من غير ما يوقف الـ handler لو الضغطة قديمة (Query is too old بعد restart)."""
    try:
        await q.answer(*args, **kwargs)
    except Exception:  # noqa: BLE001
        pass


def parse_vault_chat_ids() -> list[str]:
    raw = os.environ.get("VAULT_CHAT_IDS", "")
    return [x.strip() for x in raw.split(",") if x.strip()]


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "أهلاً بك! بوت إنتاج فيديوهات الكرتون جاهز.\n\n"
        "/video <فكرة القصة> — توليد حلقة كرتون طويلة\n"
        "/pause — إيقاف مؤقت، /resume — استئناف\n"
        "/stop — إيقاف الفيديو الجاري\n"
        "/sendlast — ابعت الفيديو المدموج الموجود على السيرفر (ويضغطه لو لازم)\n"
        "/continue — استكمال حلقة وقفت بسبب restart/وقوع السيرفر\n"
        "/status — حالة السيرفر\n"
        "/compress — ضغط أي فيديو أكبر من 20MB على السيرفر\n"
        "/assets — عرض/رفع/حذف الأصول (خلفيات، شخصيات، مؤثرات)",
        reply_markup=RECOVER_KB if load_job_state() else SENDLAST_KB,
    )


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if jobs.busy:
        import time
        mins = int((time.monotonic() - jobs.started) // 60)
        state = f"مشغول بإنتاج: {jobs.topic} (من {mins} دقيقة)"
    else:
        state = "متاح"
    await update.effective_message.reply_text(
        f"📊 الحالة الحالية:\n"
        f"• التنفيذ الآن: {state}\n"
        f"• عدد جروبات/قنوات التخزين المربوطة: {len(parse_vault_chat_ids())}"
    )


async def video_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        await update.effective_message.reply_text("⛔ مش مسموحلك تشغّل إنتاج الفيديو.")
        return

    topic = " ".join(context.args).strip()
    if not topic:
        await update.effective_message.reply_text("اكتب فكرة القصة بعد الأمر، مثال:\n/video شاب فتح طرد بالخطأ وغير حياته")
        return

    # فيه حلقة ناقصة من قبل restart؟ ما نمسحهاش بالغلط: أول /video بيحذّر، والتاني بيبدأ من الأول
    if not jobs.busy and load_job_state() and not context.user_data.get("confirm_new"):
        context.user_data["confirm_new"] = True
        st = load_job_state()
        await update.effective_message.reply_text(
            f"⚠️ فيه حلقة ناقصة: {st['topic'][:80]}\n"
            "• /continue ← تكمّلها من آخر نقطة (من غير ما تعيد المشاهد اللي خلصت)\n"
            "• أو ابعت /video تاني لو عايز تبدأ حلقة جديدة (الناقصة هتتمسح).",
            reply_markup=RECOVER_KB,
        )
        return
    context.user_data.pop("confirm_new", None)

    vault = await _make_vault(update)
    # الإنتاج بيشتغل كـ background task، فالـ handler بيرجع فوراً وزر/أمر الإيقاف يفضلوا شغالين
    await jobs.start(update, topic, vault=vault, **_job_kwargs())


def _job_kwargs() -> dict:
    return dict(
        total_parts=int(os.environ.get("TOTAL_PARTS", "4")),
        scenes_per_part=int(os.environ.get("SCENES_PER_PART", "22")),
        work_dir="temp",
        voice=os.environ.get("TTS_VOICE", "ar-EG-ShakirNeural"),
        archive_scenes_to_vault=os.environ.get("ARCHIVE_SCENES", "false").lower() == "true",
    )


async def _make_vault(update: Update):
    bot_token = os.environ.get("VAULT_BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    vault_ids = parse_vault_chat_ids()
    vault = TelegramVaultManager(bot_token=bot_token, vault_chat_ids=vault_ids) if (bot_token and vault_ids) else None
    if vault:
        restored = await vault.restore_index_if_needed()  # لو السيرفر اتمسح: رجّع الفهرس من النسخة المثبّتة
        if restored:
            await update.effective_message.reply_text(f"♻️ اتسترجع فهرس المخزن من النسخة الاحتياطية ({restored} ملف).")
    return vault


async def continue_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/continue — يكمّل حلقة وقفت (restart/drop) من آخر نقطة محفوظة: مشاهد جاهزة أو فيديو نهائي جاهز للضغط/الإرسال."""
    if not is_admin(update):
        await update.effective_message.reply_text("⛔ مش مسموحلك.")
        return
    if jobs.busy or jobs.youtube_retry_busy:
        await update.effective_message.reply_text("⏳ فيه فيديو شغال دلوقتي.")
        return
    st = load_job_state()
    if not st:
        await update.effective_message.reply_text("مفيش حلقة ناقصة أكمّلها.")
        return
    kwargs = {**_job_kwargs(), **st.get("kwargs", {})}  # نفس إعدادات الحلقة الأصلية (عدد الأجزاء/المشاهد)
    kwargs["resume"] = True
    vault = await _make_vault(update)
    await jobs.start(update, st["topic"], vault=vault, **kwargs)


async def sendlast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/sendlast — يدوّر على آخر فيديو مدموج على السيرفر (حتى لو الحلقة وقفت)، يضغطه/يقسّمه لو لازم ويبعته.
    لو مفيش مدموج بس فيه مشاهد جاهزة، بيدمجها الأول."""
    if not is_admin(update):
        await update.effective_message.reply_text("⛔ مش مسموحلك.")
        return
    if jobs.busy or jobs.youtube_retry_busy:
        await update.effective_message.reply_text("⏳ فيه فيديو شغال دلوقتي، استنى لما يخلص.")
        return
    import asyncio
    from pathlib import Path
    from engine.compress import compress_video, LIMIT_MB
    from engine.voice_and_concat import concat_scene_videos, split_for_telegram

    loop = asyncio.get_running_loop()
    ep = Path("temp") / "current_episode"
    msg = await update.effective_message.reply_text("🔎 بدوّر على الفيديو على السيرفر...")

    final = ep / "final_episode.mp4"
    parts = sorted(ep.glob("final_episode_part*.mp4"))
    scenes = sorted(ep.glob("scene_*.mp4"))
    try:
        if not final.exists() and not parts:
            if not scenes:  # آخر محاولة: أي mp4 كبير في temp مش مشهد
                others = [p for p in Path("temp").rglob("*.mp4") if not p.name.startswith("scene_") and ".part" not in p.name]
                if not others:
                    await msg.edit_text("❌ مفيش فيديو مدموج ولا مشاهد جاهزة على السيرفر.")
                    return
                final = max(others, key=lambda p: p.stat().st_mtime)
            else:
                await msg.edit_text(f"🧩 مفيش مدموج، لقيت {len(scenes)} مشهد جاهز — بدمجهم...")
                await loop.run_in_executor(None, lambda: concat_scene_videos(
                    [str(x) for x in scenes], str(final), work_dir=str(ep / "concat_tmp"), cleanup_scenes=False))

        if final.exists():
            size = final.stat().st_size
            if size > LIMIT_MB * 1024 * 1024:
                await msg.edit_text(f"🗜️ الفيديو {size / 1048576:.0f}MB — جاري ضغطه...")
                await loop.run_in_executor(None, compress_video, str(final))
            for old in ep.glob("final_episode_part*.mp4") if ep.exists() else []:
                old.unlink(missing_ok=True)
            to_send = await loop.run_in_executor(None, split_for_telegram, str(final))
        else:
            to_send = [str(x) for x in parts]

        title = f"🎬 {st['topic'][:60]}" if (st := load_job_state()) else "🎬 الفيديو المدموج"
        for n, path in enumerate(to_send, start=1):
            cap = title + (f" — جزء {n}/{len(to_send)}" if len(to_send) > 1 else "")
            await msg.edit_text(f"📤 جاري إرسال {n}/{len(to_send)} ({Path(path).stat().st_size / 1048576:.1f}MB)...")
            await reply_media(update.effective_message, file_id=None, path=path,
                              kind="video" if len(to_send) == 1 else "document", caption=cap)
        mark_job_phase("sent")
        await msg.edit_text(f"✅ اتبعت {len(to_send)} ملف. الملفات لسه على السيرفر لحد ما تبدأ حلقة جديدة.")
    except Exception as e:  # noqa: BLE001
        await msg.edit_text(f"❌ فشل: {str(e)[:250]}")


async def on_recover_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """الأزرار: ▶️ استكمال الحلقة / 📤 ابعت الفيديو المجمع (نفس /continue و /sendlast)."""
    q = update.callback_query
    if not is_admin(update):
        await safe_answer(q, "مش مسموحلك", show_alert=True)
        return
    await safe_answer(q, "تمام، جاري التنفيذ...")
    if q.data == "do_continue":
        await continue_cmd(update, context)
    else:
        await sendlast_cmd(update, context)


async def on_startup(app: Application) -> None:
    """
    بعد أي restart/وقوع للسيرفر: لو فيه حلقة ناقصة بنكمّلها تلقائياً من آخر نقطة (AUTO_RESUME=false لإلغاء ده).
    حماية من لفة لا نهائية: بعد AUTO_RESUME_RESTARTS (افتراضي 30) استكمالات ورا بعض من غير ما تخلص، بنقف ونسيب لك الزر.
    """
    st = load_job_state()
    if not st:
        return
    chat_id = st["chat_id"]
    if st.get("phase") == "sent":  # الفيديو اتبعت قبل كده: مفيش حاجة تتكمّل
        return
    if st.get("phase") == "uploading":  # الحلقة نفسها خلصت والسيرفر وقع وقت الإرسال (غالباً الرامات): ما نعيدش الإنتاج في لفة
        try:
            await app.bot.send_message(
                chat_id,
                f"♻️ السيرفر وقع وقت إرسال الفيديو (الحلقة نفسها خلصت): {st['topic'][:80]}\n"
                "اضغط 📤 ابعت الفيديو المجمع لو عايزه يتبعت تاني. لو الوقوع اتكرر زوّد الرامات من Adjust resources.",
                reply_markup=RECOVER_KB,
            )
        except Exception:  # noqa: BLE001
            pass
        return
    auto = os.environ.get("AUTO_RESUME", "true").strip().lower() not in ("0", "false", "off", "no")
    n = int(st.get("auto_resumes", 0)) + 1
    limit = int(os.environ.get("AUTO_RESUME_RESTARTS", "5"))
    try:
        if not auto or n > limit:
            why = "الاستكمال التلقائي متوقف" if not auto else f"وقفت الاستكمال التلقائي بعد {limit} محاولات"
            await app.bot.send_message(
                chat_id,
                f"♻️ السيرفر اتعمله restart وفيه حلقة ناقصة: {st['topic'][:80]}\n({why}) اضغط استكمال لو عايز تكمّلها.",
                reply_markup=RECOVER_KB,
            )
            return
        shim = ChatShim(app.bot, chat_id)
        await app.bot.send_message(
            chat_id, f"♻️ السيرفر اتعمله restart. هكمّل الحلقة تلقائياً من آخر نقطة (المرة {n}/{limit}):\n{st['topic'][:80]}")
        kwargs = {**_job_kwargs(), **st.get("kwargs", {}), "resume": True}
        vault = await _make_vault(shim)
        save_job_state(chat_id, st["topic"], kwargs, auto_resumes=n)  # قبل التشغيل (كان بعده فبيمسح phase)
        await jobs.start(shim, st["topic"], vault=vault, **kwargs)
    except Exception as e:  # noqa: BLE001
        try:
            await app.bot.send_message(chat_id, f"⚠️ تعذّر الاستكمال التلقائي: {str(e)[:150]}", reply_markup=RECOVER_KB)
        except Exception:  # noqa: BLE001
            pass


async def index_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """استرجاع يدوي: ابعت ملف vault_index.json للبوت (أدمن فقط) وهيتدمج في الفهرس."""
    doc = update.message.document
    if not doc or not (doc.file_name or "").startswith("vault_index") or not is_admin(update):
        return
    bot_token = os.environ.get("VAULT_BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    ids = parse_vault_chat_ids()
    if not (bot_token and ids):
        return
    vault = TelegramVaultManager(bot_token=bot_token, vault_chat_ids=ids)
    tmp = "temp/vault_index.uploaded.json"
    await (await context.bot.get_file(doc.file_id)).download_to_drive(custom_path=tmp)
    try:
        n = vault.merge_index_file(tmp)
        await update.effective_message.reply_text(f"✅ اتدمج الفهرس: {n} ملف جديد (الإجمالي {len(vault.index)}).")
    except Exception as e:  # noqa: BLE001
        await update.effective_message.reply_text(f"❌ ملف الفهرس مش سليم: {str(e)[:120]}")


async def compress_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/compress — يضغط أي فيديو متخزن على السيرفر (في temp) أكبر من 20MB."""
    if not is_admin(update):
        await update.effective_message.reply_text("⛔ مش مسموحلك.")
        return
    if jobs.busy or jobs.youtube_retry_busy:
        await update.effective_message.reply_text("⏳ فيه فيديو بيتنتج دلوقتي، استنى لما يخلص (الضغط أوتوماتيك في آخره).")
        return
    import asyncio
    from pathlib import Path
    from engine.compress import compress_video, LIMIT_MB

    big = [p for p in Path("temp").rglob("*.mp4") if p.stat().st_size > LIMIT_MB * 1024 * 1024]
    if not big:
        await update.effective_message.reply_text(f"✅ مفيش فيديو أكبر من {LIMIT_MB:.0f}MB على السيرفر.")
        return
    lines = []
    for p in big:
        before = p.stat().st_size / 1048576
        try:
            await asyncio.get_running_loop().run_in_executor(None, compress_video, str(p))
            lines.append(f"• {p.name}: {before:.0f}MB ← {p.stat().st_size / 1048576:.1f}MB")
        except Exception as e:  # noqa: BLE001
            lines.append(f"• {p.name}: فشل ({str(e)[:80]})")
    await update.effective_message.reply_text("🗜️ نتيجة الضغط:\n" + "\n".join(lines))


_daily_task = None


async def post_init(app):
    global _daily_task
    await on_startup(app)
    if os.getenv("DAILY_AUTO", "false").lower() == "true":
        import asyncio
        from pipeline.daily import daily_loop
        chat_id = int(os.environ["DAILY_CHAT_ID"])
        _daily_task = asyncio.create_task(daily_loop(app, jobs, chat_id))


def main() -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise ValueError("TELEGRAM_BOT_TOKEN غير مضبوط.")

    app = Application.builder().token(token).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("video", video_cmd))
    app.add_handler(CommandHandler("compress", compress_cmd))
    app.add_handler(CommandHandler("continue", continue_cmd))
    app.add_handler(CommandHandler("sendlast", sendlast_cmd))
    app.add_handler(CommandHandler("youtube_retry", youtube_retry_guarded))
    app.add_handler(CallbackQueryHandler(on_recover_button, pattern="^do_(continue|sendlast)$"))
    app.add_handler(MessageHandler(filters.Document.ALL, index_upload), group=2)  # group مختلف (2) عشان ما يبلعش رفع الأصول (group=1)
    register(app, jobs)  # /stop + زر الإيقاف + /assets + /delasset + رفع الأصول

    print("Bot is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
