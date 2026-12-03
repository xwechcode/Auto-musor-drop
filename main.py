import asyncio
import json
import logging
import os
import re
import tempfile
from pathlib import Path

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # чтобы токен не светился в логах
log = logging.getLogger("videobot")

BOT_TOKEN = os.environ["BOT_TOKEN"]  # токен берём из переменной окружения, не из кода
INSERT_PATH = Path(os.environ.get("INSERT_PATH", Path(__file__).parent / "insert.mp4"))
MAX_DOWNLOAD = 20 * 1024 * 1024  # лимит Bot API на скачивание файлов
MAX_UPLOAD = 50 * 1024 * 1024    # лимит Bot API на отправку файлов

ZOOM_OUT = float(os.environ.get("ZOOM_OUT", "0.88"))  # 1.0 = без отдаления, 0.88 = видео чуть меньше кадра
MAX_LINK_DURATION = int(os.environ.get("MAX_LINK_DURATION", "900"))  # макс. длина ролика по ссылке, сек
OVERLAY_SCALE = float(os.environ.get("OVERLAY_SCALE", "0.9"))  # какую часть кадра занимает баннер (0.9 = 90%)
URL_RE = re.compile(r"https?://\S+")

# Одновременно обрабатываем одно видео, чтобы не завалить сервер
_sem = asyncio.Semaphore(1)


async def run(*cmd: str) -> tuple[int, str, str]:
    p = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await p.communicate()
    return p.returncode, out.decode(errors="ignore"), err.decode(errors="ignore")


async def probe(path: Path) -> dict:
    code, out, err = await run(
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_streams", "-show_format", str(path),
    )
    if code != 0:
        raise RuntimeError(f"ffprobe failed: {err}")
    data = json.loads(out)
    v = next(s for s in data["streams"] if s["codec_type"] == "video")
    has_audio = any(s["codec_type"] == "audio" for s in data["streams"])

    w, h = int(v["width"]), int(v["height"])
    rotation = 0
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd:
            rotation = int(sd["rotation"])
    rotation = rotation or int(v.get("tags", {}).get("rotate", 0) or 0)
    if abs(rotation) % 180 == 90:  # ffmpeg сам повернёт кадр, поэтому меняем местами
        w, h = h, w

    num, den = (v.get("avg_frame_rate") or "30/1").split("/")
    fps = float(num) / float(den) if float(den) else 30.0
    if fps <= 0 or fps > 120:
        fps = 30.0

    duration = float(data["format"].get("duration") or v.get("duration"))
    return {"w": w - w % 2, "h": h - h % 2, "fps": round(fps, 3),
            "duration": duration, "audio": has_audio}


def main_chain(W: int, H: int, FPS: float, zoom: float) -> list[str]:
    """Фильтры, которые приводят основное видео к единому формату. Выход: [mv]."""
    vnorm = f"fps={FPS},format=yuv420p,setsar=1"
    fit = (f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
           f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:black")
    if zoom < 1.0:
        # «Отдаление»: видео уменьшается и стоит по центру на размытом фоне из самого себя
        fw, fh = int(W * zoom) // 2 * 2, int(H * zoom) // 2 * 2
        return [
            f"[0:v]{vnorm},split=2[bgsrc][fgsrc]",
            f"[bgsrc]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=20:5[bg]",
            f"[fgsrc]scale={fw}:{fh}:force_original_aspect_ratio=decrease[fg]",
            "[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p[mv]",
        ]
    return [f"[0:v]{fit},{vnorm}[mv]"]


async def insert_in_middle(src: Path, dst: Path, zoom: float = 1.0) -> None:
    """В середине основное видео замирает, поверх по центру играет баннер (insert.mp4), потом видео идёт дальше."""
    a = await probe(src)
    b = await probe(INSERT_PATH)
    mid = a["duration"] / 2
    D = b["duration"]
    W, H, FPS = a["w"], a["h"], a["fps"]
    chain = main_chain(W, H, FPS, zoom)

    # 1) Кадр основного видео ровно из середины — он будет «стоп-кадром» под баннером
    freeze = dst.with_name("freeze.png")
    code, _, err = await run(
        "ffmpeg", "-y", "-ss", f"{mid}", "-i", str(src),
        "-filter_complex", ";".join(chain), "-map", "[mv]", "-frames:v", "1", str(freeze),
    )
    if code != 0 or not freeze.exists():
        raise RuntimeError(f"ffmpeg freeze-frame failed:\n{err[-1500:]}")

    # 2) Итоговая сборка: до середины -> стоп-кадр + баннер поверх -> остаток видео
    ow = int(W * OVERLAY_SCALE) // 2 * 2
    oh = int(H * OVERLAY_SCALE) // 2 * 2
    anorm = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    vnorm = f"fps={FPS},format=yuv420p,setsar=1"

    f = list(chain) + [
        "[mv]split=2[mva][mvb]",
        f"[mva]trim=0:{mid},setpts=PTS-STARTPTS[v0]",
        f"[mvb]trim=start={mid},setpts=PTS-STARTPTS[v2]",
        f"[2:v]{vnorm}[fz]",
        f"[1:v]scale={ow}:{oh}:force_original_aspect_ratio=decrease,"
        f"scale=trunc(iw/2)*2:trunc(ih/2)*2,{vnorm},setpts=PTS-STARTPTS[ov]",
        "[fz][ov]overlay=(W-w)/2:(H-h)/2:shortest=1,format=yuv420p,setsar=1[v1]",
    ]
    if a["audio"]:
        f += [
            f"[0:a]atrim=0:{mid},asetpts=PTS-STARTPTS,{anorm}[a0]",
            f"[0:a]atrim=start={mid},asetpts=PTS-STARTPTS,{anorm}[a2]",
        ]
    else:
        f += [
            f"anullsrc=r=48000:cl=stereo,atrim=0:{mid},asetpts=PTS-STARTPTS[a0]",
            f"anullsrc=r=48000:cl=stereo,atrim=0:{max(a['duration'] - mid, 0.01)},asetpts=PTS-STARTPTS[a2]",
        ]
    # Во время баннера звучит звук баннера (основной звук на паузе вместе с видео)
    if b["audio"]:
        f.append(f"[1:a]atrim=0:{D},asetpts=PTS-STARTPTS,{anorm}[a1]")
    else:
        f.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{D},asetpts=PTS-STARTPTS[a1]")
    f.append("[v0][a0][v1][a1][v2][a2]concat=n=3:v=1:a=1[v][a]")

    code, _, err = await run(
        "ffmpeg", "-y", "-i", str(src), "-i", str(INSERT_PATH),
        "-loop", "1", "-framerate", str(FPS), "-t", f"{D}", "-i", str(freeze),
        "-filter_complex", ";".join(f),
        "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-c:a", "aac", "-strict", "-2", "-b:a", "128k",
        "-movflags", "+faststart", str(dst),
    )
    if code != 0:
        raise RuntimeError(f"ffmpeg failed:\n{err[-1500:]}")


def _download_sync(url: str, out_dir: Path) -> Path:
    import yt_dlp
    from yt_dlp.utils import match_filter_func

    opts = {
        "outtmpl": str(out_dir / "dl.%(ext)s"),
        "format": "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*[height<=1080]+ba/b",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "max_filesize": 700 * 1024 * 1024,
        "match_filter": match_filter_func(f"duration <= {MAX_LINK_DURATION}"),
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    files = sorted(out_dir.glob("dl.*"))
    if not files:
        raise RuntimeError("Видео не скачалось (возможно, слишком длинное или недоступно)")
    return files[0]


async def download_video(url: str, out_dir: Path) -> Path:
    return await asyncio.get_running_loop().run_in_executor(None, _download_sync, url, out_dir)


async def shrink_to_fit(path: Path, tmp: Path) -> Path:
    """Если результат больше 50 МБ, пережимаем его под лимит Telegram."""
    if path.stat().st_size <= MAX_UPLOAD - 2 * 1024 * 1024:
        return path
    dur = (await probe(path))["duration"]
    kbps = max(int((45 * 1024 * 8) / dur) - 128, 200)
    out = tmp / "small.mp4"
    code, _, err = await run(
        "ffmpeg", "-y", "-i", str(path), "-c:v", "libx264", "-preset", "veryfast",
        "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.3)}k", "-bufsize", f"{kbps * 2}k",
        "-c:a", "aac", "-strict", "-2", "-b:a", "128k", "-movflags", "+faststart", str(out),
    )
    if code != 0:
        raise RuntimeError(f"ffmpeg shrink failed:\n{err[-1500:]}")
    return out


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Привет! Пришли мне видео файлом или ссылку на YouTube / TikTok (и др.) — "
        "в середине видео замрёт, поверх него по центру сыграет баннер, и видео пойдёт дальше."
    )


async def finish(msg, status, src: Path, td: Path, zoom: float):
    dst = td / "out.mp4"
    await insert_in_middle(src, dst, zoom)
    dst = await shrink_to_fit(dst, td)
    if dst.stat().st_size > MAX_UPLOAD:
        await status.edit_text("Готовое видео получилось больше 50 МБ — Telegram не даст его отправить.")
        return
    await msg.reply_video(video=dst.open("rb"), supports_streaming=True,
                          read_timeout=300, write_timeout=300)
    await status.delete()


async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    media = msg.video or msg.video_note or msg.document
    if media is None:
        return
    if msg.document and not (msg.document.mime_type or "").startswith("video/"):
        await msg.reply_text("Пришли видеофайл.")
        return
    if media.file_size and media.file_size > MAX_DOWNLOAD:
        await msg.reply_text("Файл больше 20 МБ — Telegram не даёт боту скачать такой. "
                             "Пришли видео поменьше или ссылку на него.")
        return

    status = await msg.reply_text("Принял, обрабатываю…")
    async with _sem:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            try:
                src = td / "in.mp4"
                tg_file = await media.get_file()
                await tg_file.download_to_drive(src)
                await finish(msg, status, src, td, zoom=1.0)
            except Exception:
                log.exception("processing failed")
                await status.edit_text("Не получилось обработать это видео 😔")


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    m = URL_RE.search(msg.text or "")
    if not m:
        await msg.reply_text("Пришли ссылку на видео или сам видеофайл.")
        return
    url = m.group(0)

    status = await msg.reply_text("Скачиваю видео по ссылке…")
    async with _sem:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            try:
                src = await download_video(url, td)
                await status.edit_text("Скачал, монтирую…")
                await finish(msg, status, src, td, zoom=ZOOM_OUT)
            except Exception:
                log.exception("link processing failed")
                await status.edit_text(
                    f"Не получилось скачать или обработать видео 😔\n"
                    f"Проверь, что ссылка рабочая и ролик не длиннее {MAX_LINK_DURATION // 60} мин."
                )


def main():
    if not INSERT_PATH.exists():
        raise SystemExit(f"Не найден файл для вставки: {INSERT_PATH}")
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.VIDEO | filters.VIDEO_NOTE | filters.Document.VIDEO, handle_video))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_link))
    app.run_polling()


if __name__ == "__main__":
    main()
