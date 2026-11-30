import asyncio
import json
import os
import re
import shutil
import time
from pathlib import Path

import requests
from telethon import Button, TelegramClient, events
from telethon.tl.types import DocumentAttributeVideo

# ---------- الإعدادات (من متغيرات Railway) ----------
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
GROQ_API_KEY = os.environ["GROQ_API_KEY"]
GROQ_MODEL = os.getenv("GROQ_MODEL", "whisper-large-v3")
MAX_SECONDS = int(os.getenv("MAX_SECONDS", "180"))  # أقصى مدة فيديو
FONT = os.getenv("FONT_NAME", "Amiri")
WORK = Path(os.getenv("WORK_DIR", "/tmp/captions"))
WORK.mkdir(parents=True, exist_ok=True)

client = TelegramClient("bot_session", API_ID, API_HASH)
render_lock = asyncio.Semaphore(1)  # رندر واحد بنفس الوقت حتى ما يخلص الرام
sessions = {}  # user_id -> بيانات آخر فيديو

STYLE_BUTTONS = [
    [Button.inline("⚪ كلاسيك", b"st:classic"), Button.inline("🟡 كاريوكي", b"st:karaoke")],
    [Button.inline("⬛ بصندوق", b"st:box")],
]

STYLES = {
    "classic": dict(primary="&H00FFFFFF", secondary="&H00FFFFFF", outline="&H00000000",
                    back="&H64000000", border=1, karaoke=False),
    "karaoke": dict(primary="&H0000E5FF", secondary="&H00FFFFFF", outline="&H00000000",
                    back="&H64000000", border=1, karaoke=True),
    "box": dict(primary="&H00FFFFFF", secondary="&H00FFFFFF", outline="&H80000000",
                back="&H00000000", border=3, karaoke=False),
}


# ---------- أدوات مساعدة ----------
async def run(*cmd, cwd=None):
    p = await asyncio.create_subprocess_exec(
        *cmd, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await p.communicate()
    if p.returncode != 0:
        raise RuntimeError(err.decode(errors="ignore")[-600:])
    return out.decode(errors="ignore")


async def probe(path):
    out = await run("ffprobe", "-v", "error", "-print_format", "json",
                    "-show_streams", "-show_format", str(path))
    info = json.loads(out)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    w, h = int(v["width"]), int(v["height"])
    rot = int(v.get("tags", {}).get("rotate", 0) or 0)
    for sd in v.get("side_data_list", []):
        if "rotation" in sd:
            rot = int(sd["rotation"])
    if abs(rot) % 180 == 90:  # فيديوات الموبايل المقلوبة
        w, h = h, w
    dur = float(info["format"].get("duration") or v.get("duration") or 0)
    has_audio = any(s["codec_type"] == "audio" for s in info["streams"])
    return w, h, dur, has_audio


def groq_transcribe(audio_path):
    with open(audio_path, "rb") as f:
        r = requests.post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            files={"file": ("audio.mp3", f, "audio/mpeg")},
            data={
                "model": GROQ_MODEL,
                "language": "ar",
                "response_format": "verbose_json",
                "timestamp_granularities[]": ["word", "segment"],
                "temperature": "0",
            },
            timeout=180,
        )
    if r.status_code != 200:
        raise RuntimeError(f"Groq {r.status_code}: {r.text[:200]}")
    return r.json()


def build_lines(resp, max_words):
    """يحول كلمات Whisper لأسطر (كل سطر قائمة كلمات بوقتها)."""
    words = [
        {"w": x["word"].strip(), "s": float(x["start"]), "e": float(x["end"])}
        for x in resp.get("words", [])
        if x.get("word", "").strip()
    ]
    if not words:  # احتياط: لو ما رجعت كلمات نوزع وقت الجملة على كلماتها
        for seg in resp.get("segments", []):
            toks = seg["text"].split()
            if not toks:
                continue
            s, e = float(seg["start"]), float(seg["end"])
            step = (e - s) / len(toks)
            for i, t in enumerate(toks):
                words.append({"w": t, "s": s + i * step, "e": s + (i + 1) * step})
    lines, cur = [], []
    for wd in words:
        if cur and (len(cur) >= max_words or wd["s"] - cur[-1]["e"] > 0.7):
            lines.append(cur)
            cur = []
        cur.append(wd)
    if cur:
        lines.append(cur)
    return lines


def retime(line, text):
    """يبدل نص سطر ويوزع وقته على الكلمات الجديدة حسب طولها."""
    toks = text.split()
    if not toks:
        return line
    s, e = line[0]["s"], line[-1]["e"]
    total = sum(len(t) for t in toks)
    out, t = [], s
    for tok in toks:
        d = (e - s) * len(tok) / total
        out.append({"w": tok, "s": t, "e": t + d})
        t += d
    return out


def preview(lines):
    return "\n".join(f"{i}. {' '.join(w['w'] for w in l)}" for i, l in enumerate(lines, 1))


NUM = re.compile(r"^\s*(\d+)\s*[\.\-:)،]\s*(.*)$")


def parse_edit(text, n):
    rows = [r.strip() for r in text.splitlines() if r.strip()]
    if not rows:
        return None
    m = [NUM.match(r) for r in rows]
    if all(m):  # أسطر مرقمة: تعدل بس الأرقام اللي ترسلها
        return {int(x.group(1)): x.group(2).strip() for x in m if 1 <= int(x.group(1)) <= n}
    if len(rows) == n:  # نفس عدد الأسطر بالضبط
        return {i + 1: r for i, r in enumerate(rows)}
    return None


# ---------- ملف الترجمة ASS ----------
def ts(x):
    cs = int(round(max(x, 0) * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def clean(w):
    return re.sub(r"[{}\\]", "", w)


def make_ass(lines, w, h, style):
    st = STYLES[style]
    size = round(min(w, h) * 0.07)
    outline = round(size * (0.22 if st["border"] == 3 else 0.07))
    margin_v = round(h * 0.12)
    margin_lr = round(w * 0.06)
    head = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {w}\nPlayResY: {h}\nWrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Main,{FONT},{size},{st['primary']},{st['secondary']},{st['outline']},"
        f"{st['back']},-1,0,0,0,100,100,0,0,{st['border']},{outline},0,2,"
        f"{margin_lr},{margin_lr},{margin_v},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    rows = []
    for i, line in enumerate(lines):
        s, e = line[0]["s"], line[-1]["e"]
        nxt = lines[i + 1][0]["s"] if i + 1 < len(lines) else e + 0.3
        end = min(e + 0.3, max(nxt, e))
        if st["karaoke"]:
            parts = []
            for j, wd in enumerate(line):
                wend = line[j + 1]["s"] if j + 1 < len(line) else e
                cs = max(1, round((wend - wd["s"]) * 100))
                parts.append("{\\k" + str(cs) + "}" + clean(wd["w"]))
            text = " ".join(parts)
        else:
            text = " ".join(clean(wd["w"]) for wd in line)
        rows.append(f"Dialogue: 0,{ts(s)},{ts(end)},Main,,0,0,0,,{{\\fad(80,80)}}{text}")
    return head + "\n".join(rows) + "\n"


async def render(s, style):
    d = s["dir"]
    (d / "sub.ass").write_text(make_ass(s["lines"], s["w"], s["h"], style), encoding="utf-8")
    await run(
        "ffmpeg", "-y", "-i", "input.mp4", "-vf", "ass=sub.ass",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "out.mp4",
        cwd=str(d),
    )
    return d / "out.mp4"


# ---------- أوامر البوت ----------
async def send_preview(chat_id, lines):
    text = preview(lines)
    chunks = [text[i:i + 3500] for i in range(0, len(text), 3500)] or [text]
    for c in chunks[:-1]:
        await client.send_message(chat_id, c)
    await client.send_message(
        chat_id,
        chunks[-1] + "\n\n— هذا النص اللي طلع. تريد تعدله لو نكمل؟",
        buttons=[[Button.inline("✅ تمام، كمل", b"go"), Button.inline("✏️ أعدل النص", b"edit")]],
    )


@client.on(events.NewMessage(pattern=r"^/start"))
async def on_start(ev):
    await ev.respond(
        "هلا 👋\nارسل لي فيديو فيه شخص يتكلم أو يلقي قصيدة، "
        f"وأنا أكتب الكلام عليه مضبوط مع الصوت.\n(لحد {MAX_SECONDS // 60} دقائق تقريباً)"
    )


def is_video(e):
    m = e.message
    return bool(m.video or m.video_note or (m.document and (m.document.mime_type or "").startswith("video/")))


@client.on(events.NewMessage(func=is_video))
async def on_video(ev):
    uid = ev.sender_id
    old = sessions.pop(uid, None)
    if old:
        shutil.rmtree(old["dir"], ignore_errors=True)
    d = WORK / f"{uid}_{int(time.time())}"
    d.mkdir(parents=True)
    status = await ev.respond("⬇️ جاري تحميل الفيديو...")
    try:
        await ev.message.download_media(file=str(d / "input.mp4"))
        w, h, dur, has_audio = await probe(d / "input.mp4")
        if not has_audio:
            raise ValueError("الفيديو ما بيه صوت.")
        if dur > MAX_SECONDS:
            raise ValueError(f"الفيديو طويل ({int(dur)} ثانية). الحد الأقصى {MAX_SECONDS} ثانية.")

        await status.edit("🎧 جاري استخراج الكلام...")
        await run("ffmpeg", "-y", "-i", "input.mp4", "-vn", "-ac", "1", "-ar", "16000",
                  "-c:a", "libmp3lame", "-b:a", "48k", "audio.mp3", cwd=str(d))
        resp = await asyncio.to_thread(groq_transcribe, d / "audio.mp3")
        lines = build_lines(resp, max_words=4 if h > w else 6)
        if not lines:
            raise ValueError("ما قدرت ألتقط كلام بالفيديو.")

        sessions[uid] = {"dir": d, "w": w, "h": h, "dur": dur, "lines": lines, "editing": False}
        await status.delete()
        await send_preview(ev.chat_id, lines)
    except Exception as e:
        shutil.rmtree(d, ignore_errors=True)
        await status.edit(f"❌ {str(e)[-300:]}")


@client.on(events.NewMessage(func=lambda e: bool(e.raw_text) and not e.raw_text.startswith("/") and not e.message.media))
async def on_text(ev):
    s = sessions.get(ev.sender_id)
    if not s or not s["editing"]:
        return
    updates = parse_edit(ev.raw_text, len(s["lines"]))
    if not updates:
        await ev.respond(
            f"ما فهمت التصحيح 🤔\nارسل {len(s['lines'])} أسطر بنفس الترتيب، "
            "أو ارسل بس الأسطر اللي تريد تغيرها مرقمة، مثل:\n3. النص الصح"
        )
        return
    for idx, txt in updates.items():
        if txt:
            s["lines"][idx - 1] = retime(s["lines"][idx - 1], txt)
    s["editing"] = False
    await send_preview(ev.chat_id, s["lines"])


@client.on(events.CallbackQuery)
async def on_button(ev):
    s = sessions.get(ev.sender_id)
    if not s:
        await ev.answer("انتهت الجلسة، ارسل الفيديو من جديد.", alert=True)
        return
    data = ev.data.decode()

    if data == "edit":
        s["editing"] = True
        await ev.answer()
        await ev.respond(
            f"ابعث النص المصحح: {len(s['lines'])} أسطر بنفس الترتيب،\n"
            "أو بس الأسطر اللي تريد تغيرها مرقمة مثل:\n2. النص الصح"
        )
    elif data == "go":
        s["editing"] = False
        await ev.answer()
        await ev.respond("اختار ستايل الكتابة:", buttons=STYLE_BUTTONS)
    elif data.startswith("st:"):
        await ev.answer("جاري الدمج...")
        msg = await ev.respond("🎬 جاري دمج الكتابة على الفيديو... (ممكن ياخذ دقيقة)")
        try:
            async with render_lock:
                out = await render(s, data[3:])
            await client.send_file(
                ev.chat_id, str(out),
                caption="تفضل ✅ تقدر تجرب ستايل ثاني من الأزرار",
                attributes=[DocumentAttributeVideo(duration=int(s["dur"]), w=s["w"], h=s["h"],
                                                   supports_streaming=True)],
                supports_streaming=True,
                buttons=STYLE_BUTTONS,
            )
            await msg.delete()
        except Exception as e:
            await msg.edit(f"❌ صار خطأ بالدمج: {str(e)[-300:]}")


client.start(bot_token=BOT_TOKEN)
print("bot is running")
client.run_until_disconnected()
