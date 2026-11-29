import asyncio
import os
import shutil
import subprocess
import tempfile
import arabic_reshaper
from bidi.algorithm import get_display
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
    WAITING_TEXT,
    TRIM_WAIT_VIDEO,
    TRIM_WAIT_TIMES,
    REVERSE_WAIT_VIDEO,
    EXTRACT_AUDIO_WAIT,
) = range(10)


def get_font_path() -> str:
    candidates = [
        "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return ""


def format_arabic_text(text: str) -> str:
    reshaped = arabic_reshaper.reshape(text)
    return get_display(reshaped)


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

    # 1. تحويل الأبعاد إلى طولي 9:16 مع خيار الزوم المركز على الشخصية
    norm_paths = []
    for idx, v_path in enumerate(video_paths):
        out_norm = os.path.join(job_dir, f"norm_{idx}.mp4")
        has_aud = has_audio_stream(v_path)
        sharpen_str = ",unsharp=5:5:0.8:5:5:0.0" if cfg["quality"] == "ultra" else ""

        if fit_mode == "char_zoom":
            # تكبير 1.45x لمنتصف الشاشة لإظهار الشخصية فقط بشكل طولي
            vf = (
                f"scale=1080:1920:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop=1080:1920,"
                f"scale=1566:2784:flags=lanczos,crop=1080:1920,"
                f"setsar=1,fps={fps}{sharpen_str}"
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

        elif fit_mode == "zoom":
            vf = (
                f"scale=1080:1920:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop=1080:1920,setsar=1,fps={fps}{sharpen_str}"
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

        else:  # blur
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

        subprocess.run(cmd, check=True, capture_output=True)
        norm_paths.append(out_norm)

    # 2. دمج المقاطع مع الانتقالات
    if len(norm_paths) == 1:
        base_video = norm_paths[0]
    else:
        trans = cfg.get("trans", "none")
        durations = [get_duration(p) for p in norm_paths]
        min_dur = min(durations) if durations else 0

        if trans == "none" or min_dur < 1.2:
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
            t_dur = min(0.5, min_dur * 0.35)
            base_video = os.path.join(job_dir, "merged_xfade.mp4")
            cmd = ["ffmpeg", "-y"]
            for p in norm_paths:
                cmd += ["-i", p]

            fc_v = []
            fc_a = []
            curr_dur = durations[0]
            prev_v = "0:v"
            prev_a = "0:a"

            for i in range(1, len(norm_paths)):
                offset = max(0.1, curr_dur - t_dur)
                out_v = f"v{i}"
                out_a = f"a{i}"
                fc_v.append(
                    f"[{prev_v}][{i}:v]xfade=transition={trans}:duration={t_dur:.3f}:offset={offset:.3f}[{out_v}]"
                )
                fc_a.append(
                    f"[{prev_a}][{i}:a]acrossfade=d={t_dur:.3f}:c1=tri:c2=tri[{out_a}]"
                )
                curr_dur = offset + durations[i]
                prev_v = out_v
                prev_a = out_a

            fc_full = ";".join(fc_v + fc_a)
            cmd += [
                "-filter_complex", fc_full,
                "-map", f"[{prev_v}]", "-map", f"[{prev_a}]",
                "-c:v", "libx264", "-preset", preset, "-crf", crf, "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", base_video,
            ]
            subprocess.run(cmd, check=True, capture_output=True)

    # 3. تطبيق الحركات والمؤثرات والنص المتحرك
    v_filters = []
    a_filters = []

    motion = cfg.get("motion", "none")
    if motion == "shake":
        v_filters.append(
            "scale=1160:2062,crop=1080:1920:x='40+28*sin(t*28)*cos(t*17)':y='71+28*cos(t*25)*sin(t*19)'"
        )
    elif motion == "pulse":
        v_filters.append(
            "scale=1188:2112,crop=w='1188-108*abs(sin(t*3.5))':h='2112-192*abs(sin(t*3.5))',scale=1080:1920"
        )
    elif motion == "zoom_in":
        v_filters.append(
            "scale=1242:2208,crop=w='max(1080,1242-t*14)':h='max(1920,2208-t*24.88)',scale=1080:1920"
        )

    color = cfg.get("color", "vivid")
    if color == "vivid":
        v_filters.append("eq=saturation=1.24:contrast=1.06:brightness=0.02")
    elif color == "cinematic":
        v_filters.append("eq=saturation=0.92:contrast=1.14,colorbalance=rs=0.05:gs=0.01:bs=-0.05")
    elif color == "cyber":
        v_filters.append("eq=saturation=1.18:contrast=1.12,colorbalance=rs=-0.05:gs=0.02:bs=0.08")
    elif color == "hdr":
        v_filters.append("eq=contrast=1.18:saturation=1.25,unsharp=5:5:0.9:5:5:0.0")
    elif color == "bw":
        v_filters.append("hue=s=0,eq=contrast=1.28")

    vfx = cfg.get("vfx", "none")
    if vfx == "glow":
        v_filters.append(
            "format=yuv420p,split[b][g];[g]gblur=sigma=15[gb];[b][gb]blend=all_mode=screen:all_opacity=0.32"
        )
    elif vfx == "flash_in":
        v_filters.append("fade=t=in:st=0:d=0.4:color=white")
    elif vfx == "glitch":
        v_filters.append("rgbashift=rh=-6:bh=6:edge=smear")
    elif vfx == "vignette":
        v_filters.append("vignette=PI/4")

    speed_mode = cfg.get("speed", "1.0")
    if speed_mode == "0.75":
        v_filters.append("setpts=1.3333*PTS")
        a_filters.append("atempo=0.75")
    elif speed_mode == "1.25":
        v_filters.append("setpts=0.8000*PTS")
        a_filters.append("atempo=1.25")
    elif speed_mode == "1.5":
        v_filters.append("setpts=0.6667*PTS")
        a_filters.append("atempo=1.5")
    elif speed_mode == "slowed_reverb":
        v_filters.append("setpts=1.1765*PTS")
        a_filters.append("asetrate=44100*0.85,aresample=44100,aecho=0.8:0.88:50:0.4")

    afx = cfg.get("afx", "none")
    if speed_mode != "slowed_reverb":
        if afx == "bass":
            a_filters.append("bass=g=9:f=110:w=0.6,acompressor=threshold=-12dB:ratio=3")
        elif afx == "reverb":
            a_filters.append("aecho=0.8:0.88:45:0.35")

    # حركات النص الجاهزة (CapCut Animated Text)
    raw_text = cfg.get("text_content", "").strip()
    text_style = cfg.get("text_style", "pop_hook")
    font_path = get_font_path()

    if raw_text and font_path:
        shaped_text = format_arabic_text(raw_text)
        txt_file = os.path.join(job_dir, "overlay_text.txt")
        with open(txt_file, "w", encoding="utf-8") as tf:
            tf.write(shaped_text)

        if text_style == "pop_hook":
            v_filters.append(
                f"drawtext=fontfile={font_path}:textfile={txt_file}:"
                f"fontcolor=white:fontsize=62:borderw=4:bordercolor=black:"
                f"shadowcolor=black@0.8:shadowx=3:shadowy=3:"
                f"x=(w-text_w)/2:y='if(lt(t,0.35), 220+(t/0.35)*100, 320)':"
                f"alpha='if(lt(t,0.2), t/0.2, if(gt(t,3.0), max(0,(3.5-t)/0.5), 1))':"
                f"enable='between(t,0,3.5)'"
            )
        elif text_style == "tiktok_box":
            v_filters.append(
                f"drawtext=fontfile={font_path}:textfile={txt_file}:"
                f"fontcolor=white:fontsize=50:box=1:boxcolor=black@0.72:boxborderw=22:"
                f"x=(w-text_w)/2:y=310:enable='between(t,0,4.5)'"
            )
        elif text_style == "neon_pulse":
            v_filters.append(
                f"drawtext=fontfile={font_path}:textfile={txt_file}:"
                f"fontcolor=yellow:fontsize=56:borderw=4:bordercolor=black:"
                f"x=(w-text_w)/2:y='320+12*sin(t*5)':alpha='0.75+0.25*sin(t*6)'"
            )
        else:  # bottom_wm
            v_filters.append(
                f"drawtext=fontfile={font_path}:textfile={txt_file}:"
                f"fontcolor=white@0.85:fontsize=40:borderw=3:bordercolor=black@0.7:"
                f"x=(w-text_w)/2:y=h-240"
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
            ext_a = f"[1:a]{','.join(a_filters)},volume=0.32[a1];" if a_filters else "[1:a]volume=0.32[a1];"
            fc_parts.append(
                f"{orig_a}{ext_a}[a0][a1]amix=inputs=2:duration=first:dropout_transition=2[aout]"
            )
            a_map = "[aout]"
        else:
            if a_filters:
                fc_parts.append(f"[1:a]{','.join(a_filters)}[aout]")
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


def reverse_video_sync(job_dir: str, in_path: str) -> str:
    out_path = os.path.join(job_dir, "reversed.mp4")
    has_aud = has_audio_stream(in_path)
    cmd = ["ffmpeg", "-y", "-i", in_path, "-vf", "reverse"]
    if has_aud:
        cmd += ["-af", "areverse"]
    cmd += [
        "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p",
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
        "fit": "char_zoom",         # char_zoom | zoom | blur
        "quality": "ultra",         # ultra | standard
        "motion": "none",           # none | shake | pulse | zoom_in
        "vfx": "none",              # none | glow | flash_in | glitch | vignette
        "trans": "fade",            # none | fade | fadewhite | slideleft | circleopen
        "speed": "1.0",             # 1.0 | 0.75 | slowed_reverb | 1.25 | 1.5
        "color": "vivid",           # vivid | cinematic | cyber | hdr | bw | none
        "afx": "none",              # none | bass | reverb
        "audio_mode": "original",   # original | replace | blend
        "audio_path": None,
        "text_content": "",
        "text_style": "pop_hook",   # pop_hook | tiktok_box | neon_pulse | bottom_wm
        "send_as": "video",         # video | document
    }


def build_dashboard_markup(cfg: dict) -> InlineKeyboardMarkup:
    fit_labels = {
        "char_zoom": "🎯 زوم على الشخصية (1.45x)",
        "zoom": "📱 ملء الشاشة (1.0x)",
        "blur": "🌫️ خلفية ضبابية",
    }
    qual_labels = {
        "ultra": "💎 1080p 60fps + حدة",
        "standard": "⚡ 1080p 30fps",
    }
    motion_labels = {
        "none": "🎥 الكاميرا: ثابتة",
        "shake": "💥 الكاميرا: اهتزاز (Shake)",
        "pulse": "💓 الكاميرا: نبض إيقاعي",
        "zoom_in": "🔍 الكاميرا: تقريب سينمائي",
    }
    vfx_labels = {
        "none": "✨ مؤثر VFX: بدون",
        "glow": "🌟 مؤثر VFX: توهج (Glow)",
        "flash_in": "⚡ مؤثر VFX: فلاش أبيض",
        "glitch": "🌈 مؤثر VFX: Glitch لوني",
        "vignette": "🎞️ مؤثر VFX: أطراف سينمائية",
    }
    trans_labels = {
        "none": "🔀 الانتقال: قطع مباشر",
        "fade": "💫 الانتقال: ذوبان (Fade)",
        "fadewhite": "⚡ الانتقال: وميض أبيض",
        "slideleft": "➡️ الانتقال: سحب جانبي",
        "circleopen": "🌀 الانتقال: فتح دائري",
    }
    speed_labels = {
        "1.0": "⚡ السرعة: عادي",
        "0.75": "🐢 سلوموشن (0.75x)",
        "slowed_reverb": "🌊 Slowed + Reverb",
        "1.25": "🚀 سريع (1.25x)",
        "1.5": "🔥 سريع جداً (1.5x)",
    }
    color_labels = {
        "vivid": "🎨 الفلتر: زاهي (Vivid)",
        "cinematic": "🎬 الفلتر: سينمائي دافئ",
        "cyber": "❄️ الفلتر: بارد (Cyber)",
        "hdr": "💎 الفلتر: HDR حاد",
        "bw": "🖤 الفلتر: أبيض وأسود",
        "none": "🎨 الفلتر: طبيعي",
    }
    text_style_labels = {
        "pop_hook": "💬 حركة النص: هوك مفاجئ",
        "tiktok_box": "🎞️ حركة النص: شريط تيك توك",
        "neon_pulse": "🔥 حركة النص: نبض متوهج",
        "bottom_wm": "✍️ حركة النص: حقوق سفلية",
    }
    afx_labels = {
        "none": "🎧 الصوت: عادي",
        "bass": "🔊 الصوت: Bass Boost",
        "reverb": "🏛️ الصوت: صدى Reverb",
    }
    audio_labels = {
        "original": "🎵 الموسيقى: صوت الفيديو",
        "replace": "🔇 الموسيقى: مستبدلة",
        "blend": "🎚️ الموسيقى: مدموجة",
    }
    txt_btn = f"📝 النص: {cfg['text_content'][:14]}" if cfg["text_content"] else "📝 إضافة نص / عنوان"
    send_label = "📤 الإرسال: ملف بدون ضغط" if cfg["send_as"] == "document" else "📤 الإرسال: فيديو مباشر"

    keyboard = [
        # قوالب CapCut الجاهزة بضغطة زر
        [
            InlineKeyboardButton("🔥 قالب جلد ببجي", callback_data="tpl_pubg"),
            InlineKeyboardButton("🌊 قالب فخم Slowed", callback_data="tpl_aesthetic"),
            InlineKeyboardButton("⚡ قالب Glitch سريع", callback_data="tpl_velocity"),
        ],
        [
            InlineKeyboardButton(fit_labels[cfg["fit"]], callback_data="tog_fit"),
            InlineKeyboardButton(qual_labels[cfg["quality"]], callback_data="tog_quality"),
        ],
        [
            InlineKeyboardButton(motion_labels[cfg["motion"]], callback_data="tog_motion"),
            InlineKeyboardButton(vfx_labels[cfg["vfx"]], callback_data="tog_vfx"),
        ],
        [
            InlineKeyboardButton(trans_labels[cfg["trans"]], callback_data="tog_trans"),
            InlineKeyboardButton(speed_labels[cfg["speed"]], callback_data="tog_speed"),
        ],
        [
            InlineKeyboardButton(color_labels[cfg["color"]], callback_data="tog_color"),
            InlineKeyboardButton(afx_labels[cfg["afx"]], callback_data="tog_afx"),
        ],
        [
            InlineKeyboardButton(txt_btn, callback_data="cfg_text"),
            InlineKeyboardButton(text_style_labels[cfg["text_style"]], callback_data="tog_tstyle"),
        ],
        [
            InlineKeyboardButton(audio_labels[cfg["audio_mode"]], callback_data="cfg_audio"),
            InlineKeyboardButton(send_label, callback_data="tog_send"),
        ],
        [InlineKeyboardButton("🚀 ابدأ المونتاج الآن", callback_data="start_render")],
        [InlineKeyboardButton("❌ إلغاء", callback_data="cancel_job")],
    ]
    return InlineKeyboardMarkup(keyboard)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    cleanup_job(context)
    keyboard = [
        [InlineKeyboardButton("🎬 استوديو المونتاج (قوالب + حركات نص)", callback_data="tool_edit")],
        [
            InlineKeyboardButton("✂️ قص لقطة", callback_data="tool_trim"),
            InlineKeyboardButton("🔁 عكس الفيديو", callback_data="tool_reverse"),
        ],
        [InlineKeyboardButton("🎵 استخراج الصوت MP3", callback_data="tool_mp3")],
    ]
    text = (
        "أهلاً بك في استوديو المونتاج الاحترافي 🎬\n\n"
        "💡 **نصيحة:** أرسل مقاطعك كـ **ملف (File)** حتى توصل بدقتها الأصلية الكاملة.\n"
        "اختر الأداة المطلوبة:"
    )
    if update.message:
        await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown")
    return MAIN_MENU


async def main_menu_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    context.user_data["job_dir"] = tempfile.mkdtemp(prefix="pro_studio_")

    if query.data == "tool_edit":
        context.user_data["videos"] = []
        context.user_data["cfg"] = default_config()
        kb = [[InlineKeyboardButton("❌ إلغاء", callback_data="cancel_job")]]
        await query.edit_message_text(
            "أرسل الآن مقطع الفيديو (أو عدة مقاطع بالترتيب لدمجها).\n"
            "الحد الأقصى لحجم المقطع الواحد في تليجرام: 20 ميجابايت.",
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return COLLECTING_VIDEOS

    if query.data == "tool_trim":
        kb = [[InlineKeyboardButton("❌ إلغاء", callback_data="cancel_job")]]
        await query.edit_message_text("✂️ أرسل الفيديو اللي تريد تقص منه لقطة:", reply_markup=InlineKeyboardMarkup(kb))
        return TRIM_WAIT_VIDEO

    if query.data == "tool_reverse":
        kb = [[InlineKeyboardButton("❌ إلغاء", callback_data="cancel_job")]]
        await query.edit_message_text("🔁 أرسل الفيديو لعكسه:", reply_markup=InlineKeyboardMarkup(kb))
        return REVERSE_WAIT_VIDEO

    if query.data == "tool_mp3":
        kb = [[InlineKeyboardButton("❌ إلغاء", callback_data="cancel_job")]]
        await query.edit_message_text("🎵 أرسل الفيديو لاستخراج الصوت MP3:", reply_markup=InlineKeyboardMarkup(kb))
        return EXTRACT_AUDIO_WAIT

    return MAIN_MENU


async def video_collected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    media = update.message.video or update.message.document
    if not media:
        return COLLECTING_VIDEOS

    if media.file_size and media.file_size > 20 * 1024 * 1024:
        await update.message.reply_text("⚠️ تليجرام يمنع البوتات من تحميل ملف أكبر من 20 ميجابايت. أرسل مقطعاً أصغر أو قصّه أولاً.")
        return COLLECTING_VIDEOS

    videos = context.user_data["videos"]
    job_dir = context.user_data["job_dir"]
    local_path = os.path.join(job_dir, f"clip_{len(videos)}.mp4")

    tg_file = await media.get_file()
    await tg_file.download_to_drive(local_path)
    videos.append(local_path)

    kb = [
        [InlineKeyboardButton("🎛️ التالي: لوحة المونتاج والقوالب", callback_data="open_dashboard")],
        [InlineKeyboardButton("❌ إلغاء", callback_data="cancel_job")],
    ]
    await update.message.reply_text(
        f"تم استلام المقطع رقم ({len(videos)}) ✅\n"
        "أرسل مقطعاً إضافياً أو افتح لوحة المونتاج:",
        reply_markup=InlineKeyboardMarkup(kb),
    )
    return COLLECTING_VIDEOS


async def open_dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    cfg = context.user_data["cfg"]
    count = len(context.user_data["videos"])
    await query.edit_message_text(
        f"🎛️ **لوحة المونتاج الاحترافية** (المقاطع: {count})\n"
        "اختر أحد **القوالب الجاهزة** بالأعلى بضغطة زر، أو خصص الإعدادات يدوياً:",
        reply_markup=build_dashboard_markup(cfg),
        parse_mode="Markdown",
    )
    return EDIT_DASHBOARD


async def dashboard_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    cfg = context.user_data["cfg"]
    action = query.data

    # القوالب الجاهزة بضغطة زر
    if action == "tpl_pubg":
        cfg.update({"fit": "char_zoom", "motion": "shake", "vfx": "flash_in", "color": "hdr", "afx": "bass", "speed": "1.0"})
    elif action == "tpl_aesthetic":
        cfg.update({"fit": "char_zoom", "motion": "zoom_in", "vfx": "glow", "color": "cinematic", "afx": "none", "speed": "slowed_reverb"})
    elif action == "tpl_velocity":
        cfg.update({"fit": "char_zoom", "motion": "pulse", "vfx": "glitch", "color": "cyber", "afx": "bass", "speed": "1.0"})

    cycles = {
        "tog_fit": ("fit", ["char_zoom", "zoom", "blur"]),
        "tog_quality": ("quality", ["ultra", "standard"]),
        "tog_motion": ("motion", ["none", "shake", "pulse", "zoom_in"]),
        "tog_vfx": ("vfx", ["none", "glow", "flash_in", "glitch", "vignette"]),
        "tog_trans": ("trans", ["none", "fade", "fadewhite", "slideleft", "circleopen"]),
        "tog_speed": ("speed", ["1.0", "0.75", "slowed_reverb", "1.25", "1.5"]),
        "tog_color": ("color", ["vivid", "cinematic", "cyber", "hdr", "bw", "none"]),
        "tog_tstyle": ("text_style", ["pop_hook", "tiktok_box", "neon_pulse", "bottom_wm"]),
        "tog_afx": ("afx", ["none", "bass", "reverb"]),
        "tog_send": ("send_as", ["video", "document"]),
    }

    if action in cycles:
        key, order = cycles[action]
        cfg[key] = order[(order.index(cfg[key]) + 1) % len(order)]
    elif action == "cfg_text":
        await query.edit_message_text(
            "📝 أرسل الآن النص أو العنوان (عربي أو إنجليزي) اللي تريد إضافته بحركة على الفيديو\n"
            "(أو أرسل `حذف` لإزالة النص):",
            parse_mode="Markdown",
        )
        return WAITING_TEXT
    elif action == "cfg_audio":
        kb = [
            [InlineKeyboardButton("🔊 إبقاء صوت الفيديو الأصلي", callback_data="aud_orig")],
            [InlineKeyboardButton("🎵 رفع ملف صوتي / أغنية", callback_data="aud_upload")],
            [InlineKeyboardButton("🔙 رجوع للوحة التحكم", callback_data="open_dashboard")],
        ]
        await query.edit_message_text("اختر إعداد الصوت:", reply_markup=InlineKeyboardMarkup(kb))
        return WAITING_AUDIO
    elif action == "start_render":
        await query.edit_message_text("⏳ جاري الرندر وتطبيق القالب والمؤثرات على السيرفر، انتظر لحظات...")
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
                    await query.message.reply_document(document=f, filename="Pro_Edit_1080p.mp4", caption=caption)
                else:
                    await query.message.reply_video(video=f, caption=caption, supports_streaming=True)
        except Exception as e:
            await query.message.reply_text(f"❌ خطأ أثناء المعالجة:\n{str(e)[:350]}")
        finally:
            cleanup_job(context)
        return ConversationHandler.END

    count = len(context.user_data["videos"])
    await query.edit_message_text(
        f"🎛️ **لوحة المونتاج الاحترافية** (المقاطع: {count})\n"
        "اختر أحد **القوالب الجاهزة** بالأعلى بضغطة زر، أو خصص الإعدادات يدوياً:",
        reply_markup=build_dashboard_markup(cfg),
        parse_mode="Markdown",
    )
    return EDIT_DASHBOARD


async def text_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    txt = update.message.text.strip()
    cfg = context.user_data["cfg"]
    cfg["text_content"] = "" if txt == "حذف" else txt[:45]
    count = len(context.user_data["videos"])
    await update.message.reply_text(
        f"🎛️ **لوحة المونتاج الاحترافية** (المقاطع: {count})",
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
        [InlineKeyboardButton("🎚️ دمج كموسيقى خلفية مع صوت الفيديو", callback_data="mix_blend")],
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
        await msg.reply_text(f"❌ حدث خطأ: {str(ex)[:250]}")
    finally:
        cleanup_job(context)
    return ConversationHandler.END


async def reverse_video_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    media = update.message.video or update.message.document
    if not media:
        return REVERSE_WAIT_VIDEO
    in_path = os.path.join(context.user_data["job_dir"], "rev_in.mp4")
    tg_file = await media.get_file()
    await tg_file.download_to_drive(in_path)
    msg = await update.message.reply_text("⏳ جاري عكس الفيديو والصوت...")
    try:
        out_file = await asyncio.to_thread(reverse_video_sync, context.user_data["job_dir"], in_path)
        with open(out_file, "rb") as f:
            await msg.reply_video(video=f, caption="تم عكس الفيديو بنجاح 🔁\nأرسل /start للعودة.", supports_streaming=True)
    except Exception as ex:
        await msg.reply_text(f"❌ حدث خطأ: {str(ex)[:250]}")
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
        await msg.reply_text(f"❌ حدث خطأ: {str(ex)[:250]}")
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
                CallbackQueryHandler(dashboard_toggle, pattern="^(tpl_|tog_|cfg_|start_render)"),
            ],
            WAITING_TEXT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, text_received),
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
            REVERSE_WAIT_VIDEO: [
                MessageHandler(filters.VIDEO | filters.Document.VIDEO, reverse_video_received),
            ],
            EXTRACT_AUDIO_WAIT: [
                MessageHandler(filters.VIDEO | filters.Document.VIDEO, extract_audio_received),
            ],
        },
        fallbacks=[
            CallbackQueryHandler(cancel_all, pattern="^cancel_job$"),
            CommandHandler("cancel", cancel_all),
            CommandHandler("start", start),
        ],
    )

    app.add_handler(conv)
    app.run_polling()


if __name__ == "__main__":
    main()
