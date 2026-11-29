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

(
    MAIN_MENU,
    COLLECTING_VIDEOS,
    EDIT_DASHBOARD,
    WAITING_AUDIO,
    CHOOSING_AUDIO_MIX,
    WAITING_WATERMARK,
    TRIM_WAIT_VIDEO,
    TRIM_WAIT_TIMES,
    EXTRACT_AUDIO_WAIT,
) = range(9)

FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def has_audio_stream(video_path: str) -> bool:
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "a",
        "-show_entries", "stream=codec_type", "-of", "csv=p=0", video_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    return bool(res.stdout.strip())


def get_duration(file_path: str) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", file_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    try:
        return float(res.stdout.strip())
    except ValueError:
        return 0.0


def parse_time_to_seconds(t_str: str) -> float | None:
    t_str = t_str.strip()
    try:
        if ":" in t_str:
            parts = [float(p) for p in t_str.split(":")]
            if len(parts) == 2:
                return parts[0] * 60 + parts[1]
            if len(parts) == 3:
                return parts[0] * 3600 + parts[1] * 60 + parts[2]
            return None
        return float(t_str)
    except ValueError:
        return None


def render_pro_video_sync(job_dir: str, video_paths: list[str], cfg: dict) -> str:
    fps = "60" if cfg["quality"] == "ultra" else "30"
    crf = "17" if cfg["quality"] == "ultra" else "22"
    preset = "medium" if cfg["quality"] == "ultra" else "fast"
    fit_mode = cfg["fit"]

    norm_paths = []
    for idx, v_path in enumerate(video_paths):
        out_norm = os.path.join(job_dir, f"norm_{idx}.mp4")
        has_aud = has_audio_stream(v_path)

        if fit_mode == "zoom":
            vf = (
                f"scale=1080:1920:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop=1080:1920,setsar=1,fps={fps}"
            )
            if cfg["quality"] == "ultra":
                vf += ",unsharp=5:5:0.8:5:5:0.0"

            cmd = ["ffmpeg", "-y", "-i", v_path]
            if not has_aud:
                cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
            cmd += [
                "-vf", vf,
                "-c:v", "libx264", "-preset", preset, "-crf", crf, "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
            ]
            if not has_aud:
                cmd.append("-shortest")
            cmd.append(out_norm)

        elif fit_mode == "blur":
            sharpen_str = ",unsharp=5:5:0.75:5:5:0.0" if cfg["quality"] == "ultra" else ""
            fc = (
                f"[0:v]scale=1080:1920:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop=1080:1920,boxblur=25:5[bg];"
                f"[0:v]scale=1080:1920:force_original_aspect_ratio=decrease:flags=lanczos{sharpen_str}[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,fps={fps}[vout]"
            )
            cmd = ["ffmpeg", "-y", "-i", v_path]
            if not has_aud:
                cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
            cmd += [
                "-filter_complex", fc,
                "-map", "[vout]",
                "-map", "0:a:0" if has_aud else "1:a:0",
                "-c:v", "libx264", "-preset", preset, "-crf", crf, "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
            ]
            if not has_aud:
                cmd.append("-shortest")
            cmd.append(out_norm)

        else:  # pad
            vf = (
                f"scale=1080:1920:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps}"
            )
            cmd = ["ffmpeg", "-y", "-i", v_path]
            if not has_aud:
                cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
            cmd += [
                "-vf", vf,
                "-c:v", "libx264", "-preset", preset, "-crf", crf, "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
            ]
            if not has_aud:
                cmd.append("-shortest")
            cmd.append(out_norm)

        subprocess.run(cmd, check=True, capture_output=True)
        norm_paths.append(out_norm)

    if len(norm_paths) > 1:
        list_file = os.path.join(job_dir, "list.txt")
        with open(list_file, "w", encoding="utf-8") as f:
            for p in norm_paths:
                f.write(f"file '{p}'\n")
        base_video = os.path.join(job_dir, "merged.mp4")
        subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_file, "-c", "copy", base_video],
            check=True, capture_output=True,
        )
    else:
        base_video = norm_paths[0]

    # بناء الفلاتر النهائية (السرعة، الألوان، التدرج، العلامة المائية)
    v_filters = []
    a_filters = []

    speed = cfg["speed"]
    if speed != 1.0:
        pts_factor = 1.0 / speed
        v_filters.append(f"setpts={pts_factor:.4f}*PTS")
        a_filters.append(f"atempo={speed}")

    color = cfg["color"]
    if color == "vivid":
        v_filters.append("eq=saturation=1.22:contrast=1.06:brightness=0.02")
    elif color == "cinematic":
        v_filters.append("eq=saturation=0.92:contrast=1.12,colorbalance=rs=0.04:bs=-0.04")

    if cfg["fade"]:
        raw_dur = get_duration(base_video)
        effective_dur = raw_dur / speed if raw_dur > 0 else 0
        if effective_dur > 1.5:
            out_start = max(0.2, effective_dur - 0.6)
            v_filters.append(f"fade=t=in:st=0:d=0.6,fade=t=out:st={out_start:.2f}:d=0.6")
            a_filters.append(f"afade=t=in:st=0:d=0.6,afade=t=out:st={out_start:.2f}:d=0.6")

    wm_text = cfg.get("watermark", "").strip()
    if wm_text and os.path.exists(FONT_PATH):
        wm_file = os.path.join(job_dir, "wm.txt")
        with open(wm_file, "w", encoding="utf-8") as wf:
            wf.write(wm_text)
        v_filters.append(
            f"drawtext=fontfile={FONT_PATH}:textfile={wm_file}:"
            f"fontcolor=white@0.75:fontsize=36:borderw=2:bordercolor=black@0.6:"
            f"x=(w-text_w)/2:y=h-220"
        )

    audio_path = cfg.get("audio_path")
    audio_mode = cfg.get("audio_mode", "original")

    if not v_filters and not a_filters and not audio_path:
        return base_video

    final_path = os.path.join(job_dir, "final_pro.mp4")
    cmd = ["ffmpeg", "-y", "-i", base_video]

    if audio_path and audio_mode in ("replace", "blend"):
        cmd += ["-stream_loop", "-1", "-i", audio_path]
        fc_parts = []

        if v_filters:
            fc_parts.append(f"[0:v]{','.join(v_filters)}[vout]")
            v_map = "[vout]"
        else:
            v_map = "0:v:0"

        if audio_mode == "blend":
            orig_a = f"[0:a]{','.join(a_filters)}[a0];" if a_filters else "[0:a]volume=1.0[a0];"
            fc_parts.append(
                f"{orig_a}[1:a]volume=0.30[a1];"
                f"[a0][a1]amix=inputs=2:duration=first:dropout_transition=2[aout]"
            )
            a_map = "[aout]"
        else:
            a_map = "1:a:0"

        if fc_parts:
            cmd += ["-filter_complex", "".join(fc_parts)]
        cmd += ["-map", v_map, "-map", a_map]
    else:
        if v_filters:
            cmd += ["-vf", ",".join(v_filters)]
        if a_filters:
            cmd += ["-af", ",".join(a_filters)]

    cmd += [
        "-c:v", "libx264", "-preset", preset, "-crf", crf,
        "-maxrate", "12M", "-bufsize", "24M", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-shortest", final_path,
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return final_path


def trim_video_sync(job_dir: str, in_path: str, start_sec: float, end_sec: float) -> str:
    out_path = os.path.join(job_dir, "trimmed.mp4")
    duration = end_sec - start_sec
    cmd = [
        "ffmpeg", "-y", "-ss", str(start_sec), "-i", in_path,
        "-t", str(duration),
        "-c:v", "libx264", "-preset", "fast", "-crf", "17", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", out_path,
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return out_path


def extract_mp3_sync(job_dir: str, in_path: str) -> str:
    out_path = os.path.join(job_dir, "extracted_audio.mp3")
    cmd = ["ffmpeg", "-y", "-i", in_path, "-vn", "-c:a", "libmp3lame", "-b:a", "192k", out_path]
    subprocess.run(cmd, check=True, capture_output=True)
    return out_path


def cleanup_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    job_dir = context.user_data.get("job_dir")
    if job_dir and os.path.exists(job_dir):
        shutil.rmtree(job_dir, ignore_errors=True)
    context.user_data.clear()


def default_config() -> dict:
    return {
        "fit": "zoom",          # zoom | blur | pad
        "quality": "ultra",     # ultra (1080p 60fps + sharpen) | standard (1080p 30fps)
        "speed": 1.0,           # 1.0 | 0.75 | 1.25 | 1.5
        "color": "vivid",       # vivid | cinematic | none
        "fade": False,          # True | False
        "audio_mode": "original",  # original | replace | blend
        "audio_path": None,
        "watermark": "",
        "send_as": "video",     # video | document
    }


def build_dashboard_markup(cfg: dict) -> InlineKeyboardMarkup:
    fit_labels = {
        "zoom": "📱 ملء الشاشة (بدون حواف سوداء)",
        "blur": "🌫️ خلفية ضبابية (بدون قص اللعبة)",
        "pad": "⬛ إطار عادي",
    }
    qual_labels = {
        "ultra": "💎 فائقة 1080p 60fps + حدة",
        "standard": "⚡ عالية 1080p 30fps",
    }
    speed_labels = {
        1.0: "⚡ السرعة: عادي (1.0x)",
        0.75: "🐢 السرعة: سلوموشن (0.75x)",
        1.25: "🚀 السرعة: سريع (1.25x)",
        1.5: "🔥 السرعة: سريع جداً (1.5x)",
    }
    color_labels = {
        "vivid": "🎨 الفلتر: ألوان زاهية (Vivid)",
        "cinematic": "🎬 الفلتر: سينمائي",
        "none": "🎨 الفلتر: طبيعي",
    }
    audio_labels = {
        "original": "🔊 الصوت: الأصلي",
        "replace": "🔇 الصوت: مستبدل بملف خارجي",
        "blend": "🎚️ الصوت: الأصلي + موسيقى خلفية",
    }
    wm_label = f"✍️ الحقوق: {cfg['watermark']}" if cfg["watermark"] else "✍️ إضافة اسم حسابك (Watermark)"
    fade_label = "🎬 التدرج (Fade): مفعّل ✅" if cfg["fade"] else "🎬 التدرج (Fade): متوقف"
    send_label = "📤 الإرسال: ملف بدون ضغط (أعلى دقة)" if cfg["send_as"] == "document" else "📤 الإرسال: فيديو مباشر"

    keyboard = [
        [InlineKeyboardButton(fit_labels[cfg["fit"]], callback_data="tog_fit")],
        [InlineKeyboardButton(qual_labels[cfg["quality"]], callback_data="tog_quality")],
        [
            InlineKeyboardButton(speed_labels[cfg["speed"]], callback_data="tog_speed"),
            InlineKeyboardButton(color_labels[cfg["color"]], callback_data="tog_color"),
        ],
        [
            InlineKeyboardButton(fade_label, callback_data="tog_fade"),
            InlineKeyboardButton(send_label, callback_data="tog_send"),
        ],
        [InlineKeyboardButton(audio_labels[cfg["audio_mode"]], callback_data="cfg_audio")],
        [InlineKeyboardButton(wm_label, callback_data="cfg_watermark")],
        [InlineKeyboardButton("🚀 ابدأ المونتاج الآن", callback_data="start_render")],
        [InlineKeyboardButton("❌ إلغاء", callback_data="cancel_job")],
    ]
    return InlineKeyboardMarkup(keyboard)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    cleanup_job(context)
    keyboard = [
        [InlineKeyboardButton("🎬 مونتاج فيديو متكامل (دمج + تيك توك 9:16)", callback_data="tool_edit")],
        [InlineKeyboardButton("✂️ قص لقطة محددة من فيديو", callback_data="tool_trim")],
        [InlineKeyboardButton("🎵 استخراج الصوت MP3 من فيديو", callback_data="tool_mp3")],
    ]
    text = (
        "أهلاً بك في استوديو المونتاج الاحترافي على السيرفر 🎬\n\n"
        "💡 **نصيحة لأعلى دقة:** أرسل فيديوهاتك كـ **ملف (File)** وليس كفيديو مضغوط حتى توصل للسيرفر بدقتها الأصلية الكاملة.\n\n"
        "اختر الأداة المطلوبة:"
    )
    if update.message:
        await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown")
    return MAIN_MENU


async def main_menu_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    context.user_data["job_dir"] = tempfile.mkdtemp(prefix="pro_edit_")

    if query.data == "tool_edit":
        context.user_data["videos"] = []
        context.user_data["cfg"] = default_config()
        kb = [[InlineKeyboardButton("❌ إلغاء", callback_data="cancel_job")]]
        await query.edit_message_text(
            "أرسل الآن مقطع الفيديو (أو عدة مقاطع بالترتيب لدمجها معاً).\n"
            "الحد الأقصى لحجم المقطع الواحد: 20 ميجابايت.",
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return COLLECTING_VIDEOS

    if query.data == "tool_trim":
        kb = [[InlineKeyboardButton("❌ إلغاء", callback_data="cancel_job")]]
        await query.edit_message_text(
            "✂️ أرسل الفيديو اللي تريد تقص منه لقطة:",
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return TRIM_WAIT_VIDEO

    if query.data == "tool_mp3":
        kb = [[InlineKeyboardButton("❌ إلغاء", callback_data="cancel_job")]]
        await query.edit_message_text(
            "🎵 أرسل الفيديو لاستخراج الصوت منه بصيغة MP3 عالية الجودة:",
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return EXTRACT_AUDIO_WAIT

    return MAIN_MENU


async def video_collected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    media = update.message.video or update.message.document
    if not media:
        return COLLECTING_VIDEOS

    if media.file_size and media.file_size > 20 * 1024 * 1024:
        await update.message.reply_text("⚠️ حجم الملف أكبر من 20 ميجابايت، أرسل ملفاً أصغر.")
        return COLLECTING_VIDEOS

    videos = context.user_data["videos"]
    job_dir = context.user_data["job_dir"]
    local_path = os.path.join(job_dir, f"clip_{len(videos)}.mp4")

    tg_file = await media.get_file()
    await tg_file.download_to_drive(local_path)
    videos.append(local_path)

    kb = [
        [InlineKeyboardButton("⚙️ التالي: لوحة إعدادات المونتاج", callback_data="open_dashboard")],
        [InlineKeyboardButton("❌ إلغاء", callback_data="cancel_job")],
    ]
    await update.message.reply_text(
        f"تم استلام المقطع رقم ({len(videos)}) ✅\n"
        "أرسل مقطعاً إضافياً للدمج أو اضغط لفتح لوحة المونتاج:",
        reply_markup=InlineKeyboardMarkup(kb),
    )
    return COLLECTING_VIDEOS


async def open_dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    cfg = context.user_data["cfg"]
    count = len(context.user_data["videos"])
    await query.edit_message_text(
        f"🎛️ **لوحة التحكم بالمونتاج** (عدد المقاطع: {count})\n"
        "اضغط على أي خيار لتغييره، ثم اضغط **ابدأ المونتاج الآن**:",
        reply_markup=build_dashboard_markup(cfg),
        parse_mode="Markdown",
    )
    return EDIT_DASHBOARD


async def dashboard_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    cfg = context.user_data["cfg"]
    action = query.data

    if action == "tog_fit":
        order = ["zoom", "blur", "pad"]
        cfg["fit"] = order[(order.index(cfg["fit"]) + 1) % len(order)]
    elif action == "tog_quality":
        cfg["quality"] = "standard" if cfg["quality"] == "ultra" else "ultra"
    elif action == "tog_speed":
        order = [1.0, 0.75, 1.25, 1.5]
        cfg["speed"] = order[(order.index(cfg["speed"]) + 1) % len(order)]
    elif action == "tog_color":
        order = ["vivid", "cinematic", "none"]
        cfg["color"] = order[(order.index(cfg["color"]) + 1) % len(order)]
    elif action == "tog_fade":
        cfg["fade"] = not cfg["fade"]
    elif action == "tog_send":
        cfg["send_as"] = "document" if cfg["send_as"] == "video" else "video"
    elif action == "cfg_watermark":
        await query.edit_message_text(
            "✍️ أرسل الآن اسم حسابك أو النص اللي تريد طباعته على الفيديو (أو أرسل `حذف` لإزالته):",
            parse_mode="Markdown",
        )
        return WAITING_WATERMARK
    elif action == "cfg_audio":
        kb = [
            [InlineKeyboardButton("🔊 إبقاء صوت الفيديو الأصلي", callback_data="aud_orig")],
            [InlineKeyboardButton("🎵 رفع ملف صوتي / أغنية", callback_data="aud_upload")],
            [InlineKeyboardButton("🔙 رجوع للوحة التحكم", callback_data="open_dashboard")],
        ]
        await query.edit_message_text("اختر إعداد الصوت:", reply_markup=InlineKeyboardMarkup(kb))
        return WAITING_AUDIO
    elif action == "start_render":
        await query.edit_message_text("⏳ جاري الرندر والمعالجة بأعلى دقة على السيرفر، انتظر لحظات...")
        try:
            out_file = await asyncio.to_thread(
                render_pro_video_sync,
                context.user_data["job_dir"],
                context.user_data["videos"],
                cfg,
            )
            caption = "تم المونتاج بنجاح 🎉 (1080x1920)\nأرسل /start لعمل فيديو جديد."
            with open(out_file, "rb") as f:
                if cfg["send_as"] == "document":
                    await query.message.reply_document(document=f, filename="TikTok_Pro_1080p.mp4", caption=caption)
                else:
                    await query.message.reply_video(video=f, caption=caption, supports_streaming=True)
        except Exception as e:
            await query.message.reply_text(f"❌ خطأ أثناء المعالجة:\n{str(e)[:300]}")
        finally:
            cleanup_job(context)
        return ConversationHandler.END

    count = len(context.user_data["videos"])
    await query.edit_message_text(
        f"🎛️ **لوحة التحكم بالمونتاج** (عدد المقاطع: {count})\n"
        "اضغط على أي خيار لتغييره، ثم اضغط **ابدأ المونتاج الآن**:",
        reply_markup=build_dashboard_markup(cfg),
        parse_mode="Markdown",
    )
    return EDIT_DASHBOARD


async def watermark_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    txt = update.message.text.strip()
    cfg = context.user_data["cfg"]
    cfg["watermark"] = "" if txt == "حذف" else txt[:40]
    count = len(context.user_data["videos"])
    await update.message.reply_text(
        f"🎛️ **لوحة التحكم بالمونتاج** (عدد المقاطع: {count})",
        reply_markup=build_dashboard_markup(cfg),
        parse_mode="Markdown",
    )
    return EDIT_DASHBOARD


async def audio_menu_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    cfg = context.user_data["cfg"]
    if query.data == "aud_orig":
        cfg["audio_mode"] = "original"
        cfg["audio_path"] = None
        return await open_dashboard(update, context)
    await query.edit_message_text("🎵 أرسل الآن الملف الصوتي (MP3 أو تسجيل صوتي):")
    return WAITING_AUDIO


async def audio_file_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    aud = update.message.audio or update.message.voice or update.message.document
    if not aud:
        return WAITING_AUDIO
    job_dir = context.user_data["job_dir"]
    aud_path = os.path.join(job_dir, "custom_audio.mp3")
    tg_file = await aud.get_file()
    await tg_file.download_to_drive(aud_path)
    context.user_data["cfg"]["audio_path"] = aud_path

    kb = [
        [InlineKeyboardButton("🔇 استبدال صوت الفيديو بالكامل", callback_data="mix_replace")],
        [InlineKeyboardButton("🎚️ دمج كموسيقى خلفية مع صوت اللعبة", callback_data="mix_blend")],
    ]
    await update.message.reply_text("كيف تدمج الصوت؟", reply_markup=InlineKeyboardMarkup(kb))
    return CHOOSING_AUDIO_MIX


async def audio_mix_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    context.user_data["cfg"]["audio_mode"] = "blend" if query.data == "mix_blend" else "replace"
    return await open_dashboard(update, context)


async def trim_video_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    media = update.message.video or update.message.document
    if not media:
        return TRIM_WAIT_VIDEO
    in_path = os.path.join(context.user_data["job_dir"], "trim_in.mp4")
    tg_file = await media.get_file()
    await tg_file.download_to_drive(in_path)
    context.user_data["trim_in"] = in_path
    dur = get_duration(in_path)
    await update.message.reply_text(
        f"مدة الفيديو: {dur:.1f} ثانية.\n"
        "أرسل وقت البداية والنهاية بهذا الشكل:\n`0:03 - 0:15` أو `3 - 15`",
        parse_mode="Markdown",
    )
    return TRIM_WAIT_TIMES


async def trim_times_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    parts = update.message.text.replace("إلى", "-").split("-")
    if len(parts) != 2:
        await update.message.reply_text("⚠️ الصيغة غير صحيحة، أرسل مثلاً: `0:05 - 0:18`", parse_mode="Markdown")
        return TRIM_WAIT_TIMES

    s = parse_time_to_seconds(parts[0])
    e = parse_time_to_seconds(parts[1])
    if s is None or e is None or e <= s:
        await update.message.reply_text("⚠️ تأكد أن وقت النهاية أكبر من البداية، أرسل مثلاً: `5 - 18`", parse_mode="Markdown")
        return TRIM_WAIT_TIMES

    msg = await update.message.reply_text("⏳ جاري قص اللقطة بأعلى دقة...")
    try:
        out_file = await asyncio.to_thread(trim_video_sync, context.user_data["job_dir"], context.user_data["trim_in"], s, e)
        with open(out_file, "rb") as f:
            await msg.reply_video(video=f, caption="تم قص اللقطة بنجاح ✂️\nأرسل /start للعودة للقائمة.", supports_streaming=True)
    except Exception as ex:
        await msg.reply_text(f"❌ حدث خطأ: {str(ex)[:200]}")
    finally:
        cleanup_job(context)
    return ConversationHandler.END


async def extract_audio_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    media = update.message.video or update.message.document
    if not media:
        return EXTRACT_AUDIO_WAIT
    in_path = os.path.join(context.user_data["job_dir"], "mp3_in.mp4")
    tg_file = await media.get_file()
    await tg_file.download_to_drive(in_path)
    msg = await update.message.reply_text("⏳ جاري استخراج الصوت MP3...")
    try:
        out_mp3 = await asyncio.to_thread(extract_mp3_sync, context.user_data["job_dir"], in_path)
        with open(out_mp3, "rb") as f:
            await msg.reply_audio(audio=f, title="Extracted_Audio", caption="تم استخراج الصوت 🎵\nأرسل /start للعودة.")
    except Exception as ex:
        await msg.reply_text(f"❌ حدث خطأ: {str(ex)[:200]}")
    finally:
        cleanup_job(context)
    return ConversationHandler.END


async def cancel_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    cleanup_job(context)
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text("تم الإلغاء. أرسل /start للبدء من جديد.")
    else:
        await update.message.reply_text("تم الإلغاء. أرسل /start للبدء من جديد.")
    return ConversationHandler.END


def main() -> None:
    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise RuntimeError("BOT_TOKEN environment variable is missing!")

    app = ApplicationBuilder().token(token).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            MAIN_MENU: [CallbackQueryHandler(main_menu_chosen, pattern="^tool_")],
            COLLECTING_VIDEOS: [
                MessageHandler(filters.VIDEO | filters.Document.VIDEO, video_collected),
                CallbackQueryHandler(open_dashboard, pattern="^open_dashboard$"),
            ],
            EDIT_DASHBOARD: [
                CallbackQueryHandler(
                    dashboard_toggle,
                    pattern="^(tog_|cfg_|start_render)",
                ),
            ],
            WAITING_WATERMARK: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, watermark_received),
            ],
            WAITING_AUDIO: [
                CallbackQueryHandler(audio_menu_choice, pattern="^aud_"),
                CallbackQueryHandler(open_dashboard, pattern="^open_dashboard$"),
                MessageHandler(filters.AUDIO | filters.VOICE | filters.Document.AUDIO, audio_file_received),
            ],
            CHOOSING_AUDIO_MIX: [
                CallbackQueryHandler(audio_mix_selected, pattern="^mix_"),
            ],
            TRIM_WAIT_VIDEO: [
                MessageHandler(filters.VIDEO | filters.Document.VIDEO, trim_video_received),
            ],
            TRIM_WAIT_TIMES: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, trim_times_received),
            ],
            EXTRACT_AUDIO_WAIT: [
                MessageHandler(filters.VIDEO | filters.Document.VIDEO, extract_audio_received),
            ],
        },
        fallbacks=[
            CallbackQueryHandler(cancel_all, pattern="^cancel_job$"),
            CommandHandler("cancel", cancel_all),
        ],
    )

    app.add_handler(conv)
    app.run_polling()


if __name__ == "__main__":
    main()
