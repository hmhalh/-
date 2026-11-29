import asyncio
import os
import shutil
import subprocess
import tempfile
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

CHOOSING_MODE, COLLECTING_VIDEOS, WAITING_AUDIO, CHOOSING_AUDIO_MIX = range(4)


def has_audio_stream(video_path: str) -> bool:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "a",
        "-show_entries",
        "stream=codec_type",
        "-of",
        "csv=p=0",
        video_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    return bool(res.stdout.strip())


def render_videos_sync(
    job_dir: str,
    video_paths: list[str],
    audio_path: str | None = None,
    mix_mode: str = "replace",
) -> str:
    norm_paths = []
    vf_filter = (
        "scale=1080:1920:force_original_aspect_ratio=decrease,"
        "pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30"
    )

    for idx, v_path in enumerate(video_paths):
        out_norm = os.path.join(job_dir, f"norm_{idx}.mp4")
        if has_audio_stream(v_path):
            cmd = [
                "ffmpeg", "-y", "-i", v_path,
                "-vf", vf_filter,
                "-c:v", "libx264", "-preset", "fast", "-crf", "23", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                out_norm,
            ]
        else:
            cmd = [
                "ffmpeg", "-y", "-i", v_path,
                "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-vf", vf_filter,
                "-c:v", "libx264", "-preset", "fast", "-crf", "23", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                "-shortest", out_norm,
            ]
        subprocess.run(cmd, check=True, capture_output=True)
        norm_paths.append(out_norm)

    list_file = os.path.join(job_dir, "list.txt")
    with open(list_file, "w", encoding="utf-8") as f:
        for p in norm_paths:
            f.write(f"file '{p}'\n")

    merged_path = os.path.join(job_dir, "merged.mp4")
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_file, "-c", "copy", merged_path],
        check=True,
        capture_output=True,
    )

    if not audio_path:
        return merged_path

    final_path = os.path.join(job_dir, "final.mp4")
    if mix_mode == "mix":
        cmd = [
            "ffmpeg", "-y", "-i", merged_path,
            "-stream_loop", "-1", "-i", audio_path,
            "-filter_complex",
            "[0:a]volume=1.0[a0];[1:a]volume=0.3[a1];[a0][a1]amix=inputs=2:duration=first:dropout_transition=2[aout]",
            "-map", "0:v:0", "-map", "[aout]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-shortest", final_path,
        ]
    else:
        cmd = [
            "ffmpeg", "-y", "-i", merged_path,
            "-stream_loop", "-1", "-i", audio_path,
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-shortest", final_path,
        ]

    subprocess.run(cmd, check=True, capture_output=True)
    return final_path


def cleanup_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    job_dir = context.user_data.get("job_dir")
    if job_dir and os.path.exists(job_dir):
        shutil.rmtree(job_dir, ignore_errors=True)
    context.user_data.clear()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    cleanup_job(context)
    keyboard = [
        [InlineKeyboardButton("🎬 دمج مقاطع فيديو فقط", callback_data="merge_only")],
        [InlineKeyboardButton("🎵 دمج مقاطع + إضافة صوت", callback_data="merge_audio")],
    ]
    await update.message.reply_text(
        "أهلاً بك في بوت المونتاج التلقائي (9:16).\nاختر نوع العملية:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return CHOOSING_MODE


async def mode_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    context.user_data["mode"] = query.data
    context.user_data["job_dir"] = tempfile.mkdtemp(prefix="ffmpeg_bot_")
    context.user_data["videos"] = []

    keyboard = [[InlineKeyboardButton("❌ إلغاء", callback_data="cancel_job")]]
    await query.edit_message_text(
        "أرسل مقاطع الفيديو الآن بالترتيب (مقطع ورا مقطع).\n"
        "ملاحظة: الحد الأقصى لحجم المقطع الواحد 20 ميجابايت.",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return COLLECTING_VIDEOS


async def video_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    media = update.message.video or update.message.document
    if not media:
        return COLLECTING_VIDEOS

    if media.file_size and media.file_size > 20 * 1024 * 1024:
        await update.message.reply_text("⚠️ حجم هذا المقطع أكبر من 20 ميجابايت، أرسل مقطعاً أصغر.")
        return COLLECTING_VIDEOS

    videos = context.user_data["videos"]
    job_dir = context.user_data["job_dir"]
    idx = len(videos)
    local_path = os.path.join(job_dir, f"in_{idx}.mp4")

    tg_file = await media.get_file()
    await tg_file.download_to_drive(local_path)
    videos.append(local_path)

    next_btn_text = "🎵 التالي: إرسال الصوت" if context.user_data["mode"] == "merge_audio" else "✅ ابدأ الدمج الآن"
    keyboard = [
        [InlineKeyboardButton(next_btn_text, callback_data="done_videos")],
        [InlineKeyboardButton("❌ إلغاء", callback_data="cancel_job")],
    ]
    await update.message.reply_text(
        f"تم استلام المقطع رقم ({len(videos)}) ✅\n"
        "أرسل المقطع التالي أو اضغط الزر بالأسفل:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return COLLECTING_VIDEOS


async def videos_finished(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    videos = context.user_data.get("videos", [])
    if len(videos) < 2 and context.user_data["mode"] == "merge_only":
        await query.answer("أرسل مقطعين على الأقل للدمج!", show_alert=True)
        return COLLECTING_VIDEOS

    if len(videos) < 1:
        await query.answer("أرسل مقطع فيديو واحد على الأقل!", show_alert=True)
        return COLLECTING_VIDEOS

    if context.user_data["mode"] == "merge_audio":
        keyboard = [[InlineKeyboardButton("❌ إلغاء", callback_data="cancel_job")]]
        await query.edit_message_text(
            f"تم حفظ {len(videos)} مقاطع.\nأرسل الآن الملف الصوتي (MP3 أو تسجيل صوتي):",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return WAITING_AUDIO

    await query.edit_message_text("⏳ جاري معالجة ودمج المقاطع على السيرفر، انتظر لحظات...")
    await process_and_send(query.message, context, audio_path=None)
    return ConversationHandler.END


async def audio_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    audio_obj = update.message.audio or update.message.voice or update.message.document
    if not audio_obj:
        return WAITING_AUDIO

    job_dir = context.user_data["job_dir"]
    audio_path = os.path.join(job_dir, "bg_audio.mp3")
    tg_file = await audio_obj.get_file()
    await tg_file.download_to_drive(audio_path)
    context.user_data["audio_path"] = audio_path

    keyboard = [
        [InlineKeyboardButton("🔇 استبدال صوت الفيديو الأصلي", callback_data="mix_replace")],
        [InlineKeyboardButton("🎚️ دمج كموسيقى خلفية مع الصوت الأصلي", callback_data="mix_blend")],
        [InlineKeyboardButton("❌ إلغاء", callback_data="cancel_job")],
    ]
    await update.message.reply_text(
        "كيف تريد دمج الصوت مع الفيديو؟",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return CHOOSING_AUDIO_MIX


async def audio_mix_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    mix_mode = "mix" if query.data == "mix_blend" else "replace"
    await query.edit_message_text("⏳ جاري دمج المقاطع والصوت على السيرفر، انتظر لحظات...")
    await process_and_send(query.message, context, audio_path=context.user_data["audio_path"], mix_mode=mix_mode)
    return ConversationHandler.END


async def process_and_send(message, context: ContextTypes.DEFAULT_TYPE, audio_path: str | None, mix_mode: str = "replace") -> None:
    try:
        output_file = await asyncio.to_thread(
            render_videos_sync,
            context.user_data["job_dir"],
            context.user_data["videos"],
            audio_path,
            mix_mode,
        )
        with open(output_file, "rb") as f:
            await message.reply_video(
                video=f,
                caption="تم المونتاج بنجاح 🎉 (1080x1920)\nأرسل /start لعمل فيديو جديد.",
                supports_streaming=True,
            )
    except Exception as e:
        await message.reply_text(f"❌ حدث خطأ أثناء المعالجة:\n{str(e)[:300]}")
    finally:
        cleanup_job(context)


async def cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    cleanup_job(context)
    await query.edit_message_text("تم إلغاء العملية. أرسل /start للبدء من جديد.")
    return ConversationHandler.END


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    cleanup_job(context)
    await update.message.reply_text("تم إلغاء العملية. أرسل /start للبدء من جديد.")
    return ConversationHandler.END


def main() -> None:
    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise RuntimeError("BOT_TOKEN environment variable is missing!")

    app = ApplicationBuilder().token(token).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            CHOOSING_MODE: [CallbackQueryHandler(mode_chosen, pattern="^merge_")],
            COLLECTING_VIDEOS: [
                MessageHandler(filters.VIDEO | filters.Document.VIDEO, video_received),
                CallbackQueryHandler(videos_finished, pattern="^done_videos$"),
            ],
            WAITING_AUDIO: [
                MessageHandler(filters.AUDIO | filters.VOICE | filters.Document.AUDIO, audio_received),
            ],
            CHOOSING_AUDIO_MIX: [
                CallbackQueryHandler(audio_mix_chosen, pattern="^mix_"),
            ],
        },
        fallbacks=[
            CallbackQueryHandler(cancel_callback, pattern="^cancel_job$"),
            CommandHandler("cancel", cancel_cmd),
        ],
    )

    app.add_handler(conv)
    app.run_polling()


if __name__ == "__main__":
    main()
    