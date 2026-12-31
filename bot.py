#!/usr/bin/env python3
"""Telegram bot: send a link, get the video (MP4) or the audio (MP3)."""
from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LOG = logging.getLogger("dlbot")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

API_BASE = os.environ.get("TG_API_BASE", "https://api.telegram.org").rstrip("/")
TOKEN = os.environ.get("BOT_TOKEN", "").strip()
WORK_DIR = Path(os.environ.get("WORK_DIR", "/tmp/dlbot"))

UPLOAD_LIMIT = int(os.environ.get("UPLOAD_LIMIT_MB", "50")) * 1024 * 1024
MAX_UPLOAD = UPLOAD_LIMIT - 1024 * 1024          # leave room for form overhead
MAX_URLS = int(os.environ.get("MAX_URLS", "3"))
PROBE_TIMEOUT = 120
DOWNLOAD_TIMEOUT = 1800
AUDIO_EXTS = {"mp3", "m4a", "aac", "opus", "ogg", "oga", "wav", "flac", "wma"}
VIDEO_FORMAT = "bv*[ext=mp4][height<=1080]+ba[ext=m4a]/bv*[height<=1080]+ba/b[ext=mp4]/b"
URL_RE = re.compile(r"https?://[^\s<>\"'\]]+")

T = {
    "start": (
        "ابعتلي أي لينك وأنا هنزّلهولك.\n\n"
        "فيديو MP4 أو صوت MP3، ولو اللينك فيه الاتنين هسألك تحب أنهي.\n\n"
        "بيقبل اللينك في رسالة أو في رسالة معمول لها فوروارد."
    ),
    "no_url": "ابعتلي اللينك نفسه مع الرسالة، مفيش لينك في الكلام.",
    "probing": "🔎 بشوف اللينك…",
    "choose": "تحب أنزّل إيه؟",
    "btn_video": "🎬 فيديو MP4",
    "btn_audio": "🎵 صوت MP3",
    "dl_video": "⏳ بنزّل الفيديو…",
    "dl_audio": "⏳ بنزّل الصوت…",
    "up_video": "📤 برفع الفيديو…",
    "up_audio": "📤 برفع الصوت…",
    "dl_photos": "⏳ بنزّل {n} صور…",
    "btn_photos": "🖼 صور",
    "btn_slideshow": "🎬 فيديو",
    "choose_photos": "تحب أنزّلها إزاي؟",
    "build_video": "⏳ بجمّع الفيديو…",
    "no_music": "من غير صوت",
    "up_photos": "📤 برفع الصور…",
    "probe_fail": "❌ مقدرتش أفتح اللينك ده.",
    "too_big": "الفيديو حجمه {size}، وتليجرام بيسمح بحد أقصى {limit} للبوت.",
    "too_big_offer": "تحب أبعتهالك صوت MP3 بدل منه؟",
    "btn_send_audio": "🎵 ابعت الصوت",
    "audio_too_big": "الصوت حجمه {size} وده أكبر من حد تليجرام، هبعته على أجزاء.",
    "too_old": "الاختيار ده انتهى، ابعت اللينك تاني.",
    "download_fail": "❌ التحميل فشل.",
    "yt_busy": "❌ يوتيوب رفض الطلب من السيرفر دلوقتي. جرّب تاني بعد دقيقة.",
    "done": "✅",
    "busy": "⏳ عندك تحميل شغال، استنى لما يخلص.",
}


class DownloadError(Exception):
    pass


# ---------------------------------------------------------------- helpers
def extract_urls(text: str) -> list[str]:
    if not text:
        return []
    out = []
    for raw in URL_RE.findall(text):
        url = raw.rstrip(").,;:!؟،")
        if url not in out:
            out.append(url)
    return out[:MAX_URLS]


def human_size(n: float) -> str:
    for unit in ("بايت", "كيلو", "ميجا", "جيجا"):
        if n < 1024 or unit == "جيجا":
            return f"{n:.0f} {unit}" if unit == "بايت" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} جيجا"


def estimated_size(info: dict) -> int | None:
    """Best guess at the final video size, so we only pre-download small ones."""
    best = None
    for f in info.get("formats") or []:
        if f.get("vcodec") in (None, "none"):
            continue
        sz = f.get("filesize") or f.get("filesize_approx")
        if sz and (best is None or sz < best):
            best = sz
    if best is None and info.get("filesize"):
        best = info.get("filesize")
    return int(best) if best else None


PREWARM_LIMIT = 25 * 1024 * 1024


def pick_kind(info: dict) -> str:
    """Return 'both', 'video' or 'audio' for a yt-dlp info dict."""
    formats = info.get("formats") or []
    has_v = any(f.get("vcodec") not in (None, "none") for f in formats)
    has_a = any(f.get("acodec") not in (None, "none") for f in formats)
    if has_v and has_a:
        return "both"
    if has_v:
        return "video"
    if has_a:
        return "audio"
    ext = (info.get("ext") or "").lower()
    if ext in AUDIO_EXTS:
        return "audio"
    if info.get("vcodec") not in (None, "none"):
        return "video"
    return "both"


def audio_bitrates(size: int) -> list[int]:
    """Bitrates to retry with when an MP3 is over the upload limit."""
    return [96, 64] if size > MAX_UPLOAD else []


def parts_needed(size: int) -> int:
    if size <= MAX_UPLOAD:
        return 1
    return max(2, math.ceil(size / (MAX_UPLOAD * 0.95)))


def clean_error(stderr: str) -> str:
    lines = [l.strip() for l in (stderr or "").splitlines() if l.strip()]
    for line in reversed(lines):
        if line.startswith("ERROR:"):
            return line[6:].strip()[:400]
    return (lines[-1][:400] if lines else "سبب غير معروف")


# ---------------------------------------------------------------- telegram api
def _multipart(fields: dict, files: list) -> tuple[bytes, str]:
    boundary = "----dlbot" + uuid.uuid4().hex
    b = boundary.encode()
    out = bytearray()
    for k, v in fields.items():
        if v is None:
            continue
        out += b"--" + b + b"\r\n"
        out += f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode()
        out += str(v).encode() + b"\r\n"
    for name, filename, data, ctype in files:
        out += b"--" + b + b"\r\n"
        out += f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode()
        out += f"Content-Type: {ctype}\r\n\r\n".encode()
        out += data + b"\r\n"
    out += b"--" + b + b"--\r\n"
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def api(method: str, params: dict | None = None, files: list | None = None, timeout: int = 120) -> dict:
    url = f"{API_BASE}/bot{TOKEN}/{method}"
    last = None
    for attempt in range(3):
        try:
            if files:
                body, ctype = _multipart(params or {}, files)
                req = urllib.request.Request(url, data=body, headers={"Content-Type": ctype})
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.loads(r.read().decode())
            data = json.dumps(params or {}).encode()
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if e.code in (400, 403, 404):
                raise DownloadError(f"{method}: {body[:300]}") from None
            last = e
        except Exception as e:  # network hiccup: retry
            last = e
        time.sleep(1.5 * (attempt + 1))
    raise DownloadError(f"{method} failed: {last}")


def send_message(chat_id, text, reply_markup=None, reply_to=None) -> dict:
    params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if reply_markup:
        params["reply_markup"] = json.dumps(reply_markup)
    if reply_to:
        params["reply_to_message_id"] = reply_to
    return api("sendMessage", params)


def edit_message(chat_id, message_id, text, reply_markup=None) -> None:
    params = {"chat_id": chat_id, "message_id": message_id, "text": text,
              "disable_web_page_preview": True}
    if reply_markup:
        params["reply_markup"] = json.dumps(reply_markup)
    try:
        api("editMessageText", params)
    except DownloadError:
        pass


# ---------------------------------------------------------------- yt-dlp
def ytdlp() -> list[str]:
    exe = shutil.which("yt-dlp")
    return [exe] if exe else [sys.executable, "-m", "yt_dlp"]


def _ytdlp_common() -> list[str]:
    args = ["--no-warnings", "--no-progress", "--socket-timeout", "20", "--retries", "3"]
    cookies = os.environ.get("YTDLP_COOKIES_FILE")
    if cookies and Path(cookies).exists():
        args += ["--cookies", cookies]
    proxy = os.environ.get("YTDLP_PROXY")
    if proxy:
        args += ["--proxy", proxy]
    return args


YT_CLIENTS = ["default", "tv", "android_vr", "ios"]
YT_CLIENT_OK = None


def is_youtube(url: str) -> bool:
    return "youtube.com" in url or "youtu.be" in url


def _client_args(client) -> list[str]:
    if not client or client == "default":
        return []
    return ["--extractor-args", f"youtube:player_client={client}"]


def probe(url: str) -> dict:
    t0 = time.time()
    try:
        return _probe_inner(url)
    finally:
        LOG.info("timing: probe %.1fs for %s", time.time() - t0, url[:60])


def _probe_inner(url: str) -> dict:
    if is_youtube(url):
        last = None
        order = ([YT_CLIENT_OK] if YT_CLIENT_OK else []) + [c for c in YT_CLIENTS if c != YT_CLIENT_OK]
        for attempt in range(2):
            for client in order:
                try:
                    info = _probe_once(url, client)
                    globals()["YT_CLIENT_OK"] = client
                    return info
                except DownloadError as e:
                    last = e
                    LOG.info("youtube client %s refused: %s", client, str(e)[:110])
            if attempt == 0:
                LOG.info("youtube: all clients refused, refreshing the token provider and retrying once")
                restart_pot_provider()
                time.sleep(10)
        raise last or DownloadError("يوتيوب رفض الطلب")
    return _probe_once(url, None)


def restart_pot_provider() -> None:
    """Restart the PO-token provider so the next attempt uses a fresh session."""
    server = "/opt/bgutil/server/build/main.js"
    if not os.path.exists(server):
        return
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit() or int(entry) == os.getpid():
                continue
            try:
                with open(f"/proc/{entry}/cmdline", "rb") as fh:
                    cmd = fh.read().decode("utf-8", "replace")
            except Exception:
                continue
            parts = [x for x in cmd.split("\x00") if x]
            if len(parts) >= 2 and parts[0].endswith("node") and "main.js" in parts[1] and int(entry) > 1:
                try:
                    os.kill(int(entry), 15)
                    LOG.info("pot provider: killed pid %s", entry)
                except Exception:
                    pass
        time.sleep(2)
        subprocess.Popen(["node", server, "--port", "4416"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(6)
    except Exception as e:
        LOG.warning("pot provider restart failed: %s", str(e)[:150])


def _probe_once(url: str, client=None) -> dict:
    cmd = ytdlp() + ["-J", "--no-playlist"] + _ytdlp_common() + _client_args(client) + [url]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=PROBE_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise DownloadError("الموقع مبيردّش") from None
    if p.returncode != 0 or not p.stdout.strip():
        raise DownloadError(clean_error(p.stderr))
    try:
        info = json.loads(p.stdout)
    except json.JSONDecodeError:
        raise DownloadError("رد غير مفهوم من الموقع") from None
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise DownloadError("اللينك قائمة تشغيل فاضية")
        info = entries[0]
    return info


def download(url: str, kind: str, dest: Path, bitrate: int | None = None) -> Path:
    t0 = time.time()
    dest.mkdir(parents=True, exist_ok=True)
    cmd = ytdlp() + ["--no-playlist", "--newline", "-N", "8"] + _ytdlp_common()
    if is_youtube(url):
        cmd += _client_args(YT_CLIENT_OK)
    cmd += ["-o", str(dest / "media.%(ext)s")]
    if kind == "audio":
        cmd += ["-x", "--audio-format", "mp3"]
        cmd += ["--audio-quality", f"{bitrate}k" if bitrate else "0"]
    else:
        cmd += ["-f", VIDEO_FORMAT, "--merge-output-format", "mp4"]
    cmd.append(url)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=DOWNLOAD_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise DownloadError("التحميل أخد وقت أطول من المسموح") from None
    if p.returncode != 0:
        raise DownloadError(clean_error(p.stderr))
    files = [f for f in dest.iterdir() if f.is_file() and f.suffix not in (".part", ".ytdl")]
    if not files:
        raise DownloadError("مفيش ملف نزل")
    best = max(files, key=lambda f: f.stat().st_size)
    LOG.info("timing: download %.1fs (%d bytes, kind=%s)", time.time() - t0, best.stat().st_size, kind)
    return best


def media_duration(path: Path) -> int:
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=60)
        return int(float(p.stdout.strip() or 0))
    except Exception:
        return 0


def split_file(path: Path, dest: Path) -> list[Path]:
    parts = parts_needed(path.stat().st_size)
    dur = media_duration(path) or parts * 60
    seg = max(30, int(dur / parts) + 1)
    dest.mkdir(parents=True, exist_ok=True)
    pattern = str(dest / f"part_%03d{path.suffix}")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(path), "-c", "copy",
                    "-f", "segment", "-segment_time", str(seg), "-reset_timestamps", "1", pattern],
                   capture_output=True, timeout=1800, check=True)
    return sorted(dest.glob(f"part_*{path.suffix}"))


# ---------------------------------------------------------------- sending
def send_media(chat_id: int, path: Path, kind: str, caption: str, info: dict, reply_to=None) -> None:
    size = path.stat().st_size
    if size > UPLOAD_LIMIT:
        raise DownloadError(f"الملف حجمه {human_size(size)}، أكبر من حد تليجرام (٥٠ ميجا)")
    data = path.read_bytes()
    duration = info.get("duration") or media_duration(path) or None
    title = (info.get("title") or "الصوت")[:120]
    fields = {"chat_id": chat_id, "caption": caption[:1000]}
    if reply_to:
        fields["reply_to_message_id"] = reply_to
    if kind == "video":
        fields.update({"supports_streaming": "true"})
        if duration:
            fields["duration"] = int(duration)
        if info.get("width"):
            fields["width"] = int(info["width"])
        if info.get("height"):
            fields["height"] = int(info["height"])
        mime = "video/mp4"
        method, field = "sendVideo", "video"
    elif kind == "audio":
        fields.update({"title": title, "performer": (info.get("uploader") or "")[:120]})
        if duration:
            fields["duration"] = int(duration)
        mime = "audio/mpeg"
        method, field = "sendAudio", "audio"
    else:
        mime = "application/octet-stream"
        method, field = "sendDocument", "document"
    t0 = time.time()
    try:
        api(method, fields, [(field, path.name, data, mime)], timeout=600)
        LOG.info("sent %s %s (%d bytes) to %s in %.1fs", method, path.name, size, chat_id, time.time() - t0)
    except DownloadError as e:
        LOG.warning("%s failed (%s); falling back to document", method, e)
        api("sendDocument", {"chat_id": chat_id, "caption": caption[:1000]},
            [("document", path.name, data, "application/octet-stream")], timeout=600)


# ---------------------------------------------------------------- tiktok photo posts
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _image_size(path: Path) -> tuple[int, int]:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                          "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True, timeout=60).stdout.strip()
    try:
        w, h = out.split(",")[:2]
        return int(w), int(h)
    except Exception:
        return 1080, 1920


def build_slideshow(images: list[Path], music: Path | None, out: Path, seconds: float = 3.0) -> Path:
    """Turn the post's images into one video, in order, a few seconds each."""
    w, h = _image_size(images[0])
    scale = min(1.0, 1080.0 / max(w, h))
    W = max(2, int(w * scale) // 2 * 2)
    H = max(2, int(h * scale) // 2 * 2)
    lst = out.parent / "list.txt"
    with open(lst, "w") as f:
        for p in images:
            f.write(f"file '{p}'\nduration {seconds}\n")
        f.write(f"file '{images[-1]}'\n")
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
           "-vf", (f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
                   f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,format=yuv420p"),
           "-r", "30", "-c:v", "libx264", "-preset", "veryfast", "-crf", "25",
           "-movflags", "+faststart", str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if r.returncode != 0 or not out.exists():
        raise DownloadError(f"ffmpeg: {clean_error(r.stderr)}")
    if music and music.exists():
        tmp = out.with_name("with_audio.mp4")
        r2 = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(out), "-i", str(music),
                             "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac",
                             "-b:a", "128k", "-shortest", str(tmp)],
                            capture_output=True, text=True, timeout=900)
        if r2.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            tmp.replace(out)
        else:
            LOG.warning("slideshow audio mux failed: %s", clean_error(r2.stderr))
    return out


def is_tiktok(url: str) -> bool:
    return "tiktok.com" in url or "tiktokv" in url


def http_get(url: str, timeout: int = 60, limit: int | None = None) -> tuple[bytes, str]:
    req = urllib.request.Request(url, headers={
        "User-Agent": BROWSER_UA,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.tiktok.com/",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return (r.read(limit) if limit else r.read()), r.geturl()


def tiktok_resolve(url: str) -> tuple[str, str | None]:
    """Follow short links / redirects and pull the numeric post id out."""
    final = url
    try:
        _, final = http_get(url, timeout=30, limit=1)
    except Exception:
        pass
    m = re.search(r"/(?:photo|video)/(\d+)", final) or re.search(r"/(\d{15,})", final)
    return final, (m.group(1) if m else None)


def _tt_from_page(url: str) -> dict | None:
    """TikTok's own page embeds the post as JSON on some networks."""
    try:
        html, _ = http_get(url, timeout=40)
    except Exception:
        return None
    m = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">(.*?)</script>',
                  html.decode("utf-8", "replace"), re.S)
    if not m:
        return None
    try:
        scope = json.loads(m.group(1)).get("__DEFAULT_SCOPE__", {})
    except Exception:
        return None
    item = (scope.get("webapp.video-detail") or {}).get("itemInfo", {}).get("itemStruct") or {}
    post = item.get("imagePost") or {}
    images = []
    for img in post.get("images") or []:
        urls = (img.get("imageURL") or {}).get("urlList") or []
        if urls:
            images.append(urls[0])
    if not images:
        return None
    return {"title": item.get("desc") or "", "author": (item.get("author") or {}).get("uniqueId") or "",
            "images": images, "video": None, "music": None}


def _tt_from_tikwm(url: str) -> dict:
    """Public resolver used when TikTok's page hides the data."""
    api = "https://www.tikwm.com/api/?url=" + urllib.parse.quote(url, safe="")
    body, _ = http_get(api, timeout=60)
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        raise DownloadError("رد تيك توك غير مفهوم") from None
    if payload.get("code") not in (0, None):
        raise DownloadError(str(payload.get("msg") or "تيك توك رفض الطلب")[:200])
    d = payload.get("data") or {}
    images = []
    for img in d.get("images") or []:
        images.append(img if str(img).startswith("http") else "https://www.tikwm.com" + str(img))
    video = None
    if not images:
        play = d.get("play")
        if play:
            video = play if str(play).startswith("http") else "https://www.tikwm.com" + str(play)
    music = (d.get("music_info") or {}).get("play") or d.get("music")
    if music and not str(music).startswith("http"):
        music = "https://www.tikwm.com" + str(music)
    return {"title": d.get("title") or "", "author": (d.get("author") or {}).get("unique_id") or "",
            "images": images, "video": video, "music": music}


def tiktok_post(url: str) -> dict:
    final, iid = tiktok_resolve(url)
    meta = _tt_from_page(final)
    if not meta:
        meta = _tt_from_tikwm(final)
    if not meta.get("images") and not meta.get("video"):
        raise DownloadError("مش لاقي صور ولا فيديو في البوست ده")
    meta["url"] = final
    return meta


def download_images(urls: list[str], dest: Path) -> list[Path]:
    dest.mkdir(parents=True, exist_ok=True)
    out = []
    for i, u in enumerate(urls):
        try:
            data, _ = http_get(u, timeout=90)
        except Exception as e:
            LOG.warning("image %d failed: %s", i, e)
            continue
        if len(data) < 1024:
            continue
        path = dest / f"img_{i:02d}.jpg"
        path.write_bytes(data)
        out.append(path)
    return out


def send_album(chat_id: int, paths: list[Path], caption: str, reply_to=None) -> None:
    """Send 1 photo, or 2+ as albums of at most 10."""
    if len(paths) == 1:
        fields = {"chat_id": chat_id, "caption": caption[:1000]}
        if reply_to:
            fields["reply_to_message_id"] = reply_to
        api("sendPhoto", fields, [("photo", paths[0].name, paths[0].read_bytes(), "image/jpeg")], timeout=300)
        return
    for start in range(0, len(paths), 10):
        chunk = paths[start:start + 10]
        media, files = [], []
        for i, p in enumerate(chunk):
            key = f"p{i}"
            entry = {"type": "photo", "media": f"attach://{key}"}
            if start == 0 and i == 0:
                entry["caption"] = caption[:1000]
            media.append(entry)
            files.append((key, p.name, p.read_bytes(), "image/jpeg"))
        fields = {"chat_id": chat_id, "media": json.dumps(media)}
        if reply_to:
            fields["reply_to_message_id"] = reply_to
        api("sendMediaGroup", fields, files, timeout=600)


# ---------------------------------------------------------------- telegram posts
def tme_parts(url: str):
    m = re.search(r"t(?:elegram)?\.me/(?:s/)?([A-Za-z0-9_]{4,})/(\d+)", url)
    if not m:
        return None, None
    return m.group(1), int(m.group(2))


def is_telegram_post(url: str) -> bool:
    return tme_parts(url)[0] is not None


def tme_media(url: str) -> dict:
    """Public channel post -> direct media, read from Telegram's own web preview."""
    channel, post_id = tme_parts(url)
    if not channel:
        raise DownloadError("مش عارف أقرا اللينك ده")
    html, _ = http_get(f"https://t.me/s/{channel}?before={post_id + 1}", timeout=45)
    text = html.decode("utf-8", "replace")
    block = re.search(r'data-post="%s/%d"(.*?)(?=data-post="|\Z)' % (re.escape(channel), post_id), text, re.S)
    if not block:
        raise DownloadError("مش لاقي البوست ده. لازم تكون قناة عامة والبوسط متاح على الويب")
    body = block.group(1)
    title = ""
    tm = re.search(r'tgme_widget_message_text[^>]*>(.*?)</div>', body, re.S)
    if tm:
        title = re.sub(r"<[^>]+>", " ", tm.group(1))
        title = re.sub(r"\s+", " ", title).strip()[:200]
    videos = re.findall(r'<video[^>]+src="([^"]+)"', body)
    if videos:
        return {"video": videos[0], "images": [], "title": title, "url": url}
    photos = re.findall(r"background-image:url\('([^']+)'\)", body)
    if photos:
        return {"video": None, "images": photos, "title": title, "url": url}
    raise DownloadError("البوست ده مفيهوش فيديو ولا صور")


# ---------------------------------------------------------------- generic page fallback
def og_media(url: str) -> dict | None:
    """Last resort: pull the media URL out of a page's own meta tags."""
    try:
        html, final = http_get(url, timeout=45)
    except Exception as e:
        LOG.info("og fetch failed for %s: %s", url, e)
        return None
    text = html.decode("utf-8", "replace")
    def meta(*props):
        for prop in props:
            for pat in (rf'<meta[^>]+(?:property|name)="{prop}"[^>]+content="([^"]+)"',
                        rf'<meta[^>]+content="([^"]+)"[^>]+(?:property|name)="{prop}"'):
                m = re.search(pat, text, re.I)
                if m:
                    u = m.group(1).replace("&amp;", "&")
                    if u.startswith("http"):
                        return u
        return None
    video = meta("og:video:secure_url", "og:video:url", "og:video", "twitter:player:stream")
    if not video:
        m = re.search(r'"playAddr":"([^"]+)"|"video_url":"([^"]+)"|"contentUrl":"([^"]+)"', text)
        if m:
            video = next((g for g in m.groups() if g), None)
            if video:
                video = video.replace("\\u002F", "/").replace("\\/", "/")
    image = meta("og:image:secure_url", "og:image")
    if video:
        return {"video": video, "images": [], "title": meta("og:title") or "", "url": final}
    if image:
        return {"video": None, "images": [image], "title": meta("og:title") or "", "url": final}
    return None


def download_direct(url: str, dest: Path, ext: str) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    data, _ = http_get(url, timeout=600)
    if len(data) < 2048:
        raise DownloadError("الملف جاي فاضي من السيرفر")
    path = dest / f"direct.{ext}"
    path.write_bytes(data)
    return path


# ---------------------------------------------------------------- bot
class Bot:
    def __init__(self) -> None:
        self.offset = 0
        self.pending: dict[str, dict] = {}
        self.pool = ThreadPoolExecutor(max_workers=int(os.environ.get("WORKERS", "3")))
        self.lock = threading.Lock()

    # -- plumbing
    def handle_update(self, upd: dict) -> None:
        try:
            if "message" in upd:
                self.on_message(upd["message"])
            elif "callback_query" in upd:
                self.on_callback(upd["callback_query"])
        except Exception:
            LOG.exception("update failed: %s", upd.get("update_id"))

    def run(self) -> None:
        LOG.info("bot started (api=%s, build=platform-support-v3)", API_BASE)
        while True:
            try:
                res = api("getUpdates", {"offset": self.offset, "timeout": 30,
                                         "allowed_updates": ["message", "callback_query"]},
                          timeout=60)
            except Exception as e:
                LOG.warning("getUpdates: %s", e)
                time.sleep(5)
                continue
            for upd in res.get("result", []):
                self.offset = upd["update_id"] + 1
                self.handle_update(upd)

    # -- handlers
    def on_message(self, msg: dict) -> None:
        chat_id = msg["chat"]["id"]
        text = msg.get("text") or msg.get("caption") or ""
        if text.strip().lower() in ("/start", "/help", "start"):
            send_message(chat_id, T["start"], reply_to=msg.get("message_id"))
            return
        urls = extract_urls(text)
        if not urls:
            send_message(chat_id, T["no_url"], reply_to=msg.get("message_id"))
            return
        for url in urls:
            self.pool.submit(self.handle_url, chat_id, url, msg.get("message_id"))

    def handle_url(self, chat_id: int, url: str, reply_to=None) -> None:
        status = None
        try:
            status = send_message(chat_id, T["probing"], reply_to=reply_to).get("result", {}).get("message_id")
        except Exception:
            pass
        if is_telegram_post(url):
            self.pool.submit(self.do_telegram_post, chat_id, url, status, reply_to)
            return
        if is_tiktok(url):
            final, _ = tiktok_resolve(url)
            if "/photo/" in final:
                self.offer_tiktok_photo(chat_id, final, status, reply_to)
                return
        # ask straight away and probe in the background, so the buttons appear instantly
        t_choice = time.time()
        pid = uuid.uuid4().hex[:8]
        future = self.pool.submit(probe, url)
        with self.lock:
            self.pending[pid] = {"kind": "link", "url": url, "future": future, "ts": time.time()}
        keyboard = {"inline_keyboard": [[
            {"text": T["btn_video"], "callback_data": f"d:{pid}:v"},
            {"text": T["btn_audio"], "callback_data": f"d:{pid}:a"},
        ]]}
        if status:
            edit_message(chat_id, status, T["choose"], keyboard)
        else:
            send_message(chat_id, T["choose"], keyboard)
        LOG.info("timing: choice shown in %.2fs for %s", time.time() - t_choice, url[:60])
        self.pool.submit(self._fill_title, chat_id, status, future, pid, url)
        return
        try:
            info = probe(url)
        except DownloadError as e:
            if is_youtube(url):
                LOG.warning("youtube refused %s: %s", url, str(e)[:200])
                msg = T["yt_busy"]
                if status:
                    edit_message(chat_id, status, msg)
                else:
                    send_message(chat_id, msg)
                return
            if is_tiktok(url):
                LOG.info("yt-dlp refused %s (%s); trying the photo path", url, e)
                self.offer_tiktok_photo(chat_id, url, status, reply_to)
                return
            LOG.info("yt-dlp refused %s (%s); trying the page fallback", url, e)
            self.do_page_fallback(chat_id, url, status, reply_to, str(e))
            return
            msg = f"{T['probe_fail']}\n{e}"
            if status:
                edit_message(chat_id, status, msg)
            else:
                send_message(chat_id, msg)
            return
        kind = pick_kind(info)
        title = (info.get("title") or url)[:120]
        if kind == "both":
            pid = uuid.uuid4().hex[:8]
            with self.lock:
                self.pending[pid] = {"url": url, "info": info, "title": title, "ts": time.time()}
            keyboard = {"inline_keyboard": [[
                {"text": T["btn_video"], "callback_data": f"d:{pid}:v"},
                {"text": T["btn_audio"], "callback_data": f"d:{pid}:a"},
            ]]}
            text = f"🎬 {title}\n\n{T['choose']}"
            if status:
                edit_message(chat_id, status, text, keyboard)
            else:
                send_message(chat_id, text, keyboard)
            return
        if status:
            edit_message(chat_id, status, T["dl_video"] if kind == "video" else T["dl_audio"])
        self.pool.submit(self.do_download, chat_id, url, kind, info, status, reply_to)

    def on_callback(self, cq: dict) -> None:
        data = cq.get("data") or ""
        chat_id = cq["message"]["chat"]["id"]
        message_id = cq["message"]["message_id"]
        try:
            api("answerCallbackQuery", {"callback_query_id": cq["id"]})
        except Exception:
            pass
        parts = data.split(":")
        if len(parts) != 3 or parts[0] not in ("d", "p"):
            return
        _, pid, what = parts
        with self.lock:
            job = self.pending.pop(pid, None)
        if not job:
            edit_message(chat_id, message_id, T["too_old"])
            return
        if job.get("kind") == "link":
            kind = "video" if what == "v" else "audio"
            edit_message(chat_id, message_id, T["dl_video"] if kind == "video" else T["dl_audio"])
            def _run():
                try:
                    info = job["future"].result(timeout=240)
                except Exception as e:
                    LOG.warning("probe failed before download: %s", str(e)[:200])
                    msg = T["yt_busy"] if is_youtube(job["url"]) else f"{T['probe_fail']}\n{str(e)[:200]}"
                    edit_message(chat_id, message_id, msg)
                    return
                prepared = None
                if kind == "video" and job.get("prewarm"):
                    try:
                        prepared = job["prewarm"].result(timeout=600)
                        LOG.info("prewarm: reused %s (%d bytes)", prepared.name, prepared.stat().st_size)
                    except Exception as e:
                        LOG.warning("prewarm unusable: %s", str(e)[:150])
                        prepared = None
                if prepared is None and job.get("prewarm_dir"):
                    shutil.rmtree(job["prewarm_dir"], ignore_errors=True)
                self.do_download(chat_id, job["url"], kind, info, message_id, None, prepared)
            self.pool.submit(_run)
            return
        if job.get("kind") == "ttphoto":
            if what == "v":
                self.pool.submit(self.do_tiktok_video, chat_id, job["meta"], message_id, None)
            else:
                self.pool.submit(self.do_tiktok_images, chat_id, job["meta"], message_id, None)
            return
        kind = "video" if what == "v" else "audio"
        edit_message(chat_id, message_id, T["dl_video"] if kind == "video" else T["dl_audio"])
        self.pool.submit(self.do_download, chat_id, job["url"], kind, job["info"], message_id, None)

    def do_download(self, chat_id: int, url: str, kind: str, info: dict, status_id, reply_to, prepared: Path | None = None) -> None:
        if kind == "video" and pick_kind(info) == "audio":
            kind = "audio"
            prepared = None
        work = prepared.parent if prepared else WORK_DIR / uuid.uuid4().hex
        try:
            path = prepared if prepared else download(url, kind, work)
            size = path.stat().st_size
            title = (info.get("title") or "الملف")[:120]
            if kind == "video" and size > MAX_UPLOAD:
                if status_id:
                    edit_message(chat_id, status_id, f"🎬 {title}\n\n{T['too_big'].format(size=human_size(size), limit=human_size(UPLOAD_LIMIT))}\n\n{T['too_big_offer']}",
                                 {"inline_keyboard": [[{"text": T["btn_send_audio"], "callback_data": f"d:{self._remember(url, info)}:a"}]]})
                else:
                    send_message(chat_id, f"🎬 {title}\n\n{T['too_big'].format(size=human_size(size), limit=human_size(UPLOAD_LIMIT))}\n\n{T['too_big_offer']}",
                                 {"inline_keyboard": [[{"text": T["btn_send_audio"], "callback_data": f"d:{self._remember(url, info)}:a"}]]})
                return
            if kind == "audio" and size > MAX_UPLOAD:
                for br in audio_bitrates(size):
                    LOG.info("audio too big (%d), retrying at %dk", size, br)
                    for f in work.iterdir():
                        f.unlink()
                    path = download(url, "audio", work, bitrate=br)
                    size = path.stat().st_size
                    if size <= MAX_UPLOAD:
                        break
                if size > MAX_UPLOAD:
                    if status_id:
                        edit_message(chat_id, status_id, T["audio_too_big"].format(size=human_size(size)))
                    pieces = split_file(path, work / "parts")
                    for i, piece in enumerate(pieces, 1):
                        send_media(chat_id, piece, "audio", f"🎧 {title} ({i}/{len(pieces)})", info, reply_to)
                    if status_id:
                        edit_message(chat_id, status_id, T["done"])
                    return
            if status_id:
                edit_message(chat_id, status_id, T["up_video"] if kind == "video" else T["up_audio"])
            caption = f"{'🎬' if kind == 'video' else '🎵'} {title}"[:1000]
            send_media(chat_id, path, kind, caption, info, reply_to)
            if status_id:
                edit_message(chat_id, status_id, T["done"])
        except DownloadError as e:
            LOG.warning("download failed for %s: %s", url, e)
            msg = T["yt_busy"] if is_youtube(url) else f"{T['download_fail']}\n{e}"
            if status_id:
                edit_message(chat_id, status_id, msg)
            else:
                send_message(chat_id, msg)
        except Exception as e:
            LOG.exception("download crashed")
            msg = f"{T['download_fail']}\n{str(e)[:300]}"
            if status_id:
                edit_message(chat_id, status_id, msg)
            else:
                send_message(chat_id, msg)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def offer_tiktok_photo(self, chat_id: int, url: str, status_id, reply_to) -> None:
        try:
            meta = tiktok_post(url)
        except DownloadError as e:
            LOG.warning("tiktok photo failed for %s: %s", url, e)
            msg = f"{T['probe_fail']}\n{e}"
            if status_id:
                edit_message(chat_id, status_id, msg)
            else:
                send_message(chat_id, msg)
            return
        if not meta.get("images"):
            if meta.get("video"):
                if status_id:
                    edit_message(chat_id, status_id, T["dl_video"])
                self.pool.submit(self.do_download, chat_id, url, "video", {"title": meta.get("title") or ""}, status_id, reply_to)
            else:
                msg = f"{T['probe_fail']}\nمش لاقي صور ولا فيديو في البوست ده"
                if status_id:
                    edit_message(chat_id, status_id, msg)
                else:
                    send_message(chat_id, msg)
            return
        pid = uuid.uuid4().hex[:8]
        with self.lock:
            self.pending[pid] = {"kind": "ttphoto", "url": url, "meta": meta,
                                 "title": (meta.get("title") or "")[:120], "ts": time.time()}
        keyboard = {"inline_keyboard": [[
            {"text": T["btn_photos"], "callback_data": f"p:{pid}:i"},
            {"text": T["btn_slideshow"], "callback_data": f"p:{pid}:v"},
        ]]}
        head = f"🖼 {(meta.get('title') or '').strip()[:200]}".strip()
        text = f"{head}\n\n{T['choose_photos']}"
        if status_id:
            edit_message(chat_id, status_id, text, keyboard)
        else:
            send_message(chat_id, text, keyboard)

    def do_tiktok_images(self, chat_id: int, meta: dict, status_id, reply_to) -> None:
        work = WORK_DIR / uuid.uuid4().hex
        try:
            images = meta.get("images") or []
            if status_id:
                edit_message(chat_id, status_id, T["dl_photos"].format(n=len(images)))
            paths = download_images(images, work)
            if not paths:
                raise DownloadError("الصور مش راضية تنزل من تيك توك")
            head = f"🖼 {(meta.get('title') or '').strip()[:200]}".strip()
            if meta.get("author"):
                head += f"\n@{meta['author']}"
            if len(paths) > 1:
                head += f"\n{len(paths)} صور"
            if status_id:
                edit_message(chat_id, status_id, T["up_photos"])
            send_album(chat_id, paths, head, reply_to)
            LOG.info("tiktok images sent: %d from %s", len(paths), meta.get("url"))
            if status_id:
                edit_message(chat_id, status_id, T["done"])
        except Exception as e:
            LOG.exception("tiktok images failed")
            msg = f"{T['download_fail']}\n{str(e)[:300]}"
            if status_id:
                edit_message(chat_id, status_id, msg)
            else:
                send_message(chat_id, msg)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def do_tiktok_video(self, chat_id: int, meta: dict, status_id, reply_to) -> None:
        work = WORK_DIR / uuid.uuid4().hex
        try:
            images = meta.get("images") or []
            if status_id:
                edit_message(chat_id, status_id, T["build_video"])
            paths = download_images(images, work)
            if not paths:
                raise DownloadError("الصور مش راضية تنزل من تيك توك")
            music_path = None
            if meta.get("music"):
                try:
                    data, _ = http_get(meta["music"], timeout=90)
                    if len(data) > 5000:
                        music_path = work / "music.mp3"
                        music_path.write_bytes(data)
                except Exception as e:
                    LOG.warning("tiktok music failed: %s", e)
            video = build_slideshow(paths, music_path, work / "slideshow.mp4")
            size = video.stat().st_size
            if size > MAX_UPLOAD:
                raise DownloadError(f"الفيديو طلع {human_size(size)}، أكبر من حد تليجرام")
            title = (meta.get("title") or "").strip()[:200]
            caption = f"🎬 {title}" if title else "🎬"
            if not music_path:
                caption += f"\n({T['no_music']})"
            if status_id:
                edit_message(chat_id, status_id, T["up_video"])
            send_media(chat_id, video, "video", caption,
                       {"title": title, "duration": max(1, round(len(paths) * 3))}, reply_to)
            LOG.info("tiktok slideshow sent: %d images, %s bytes, music=%s",
                     len(paths), size, bool(music_path))
            if status_id:
                edit_message(chat_id, status_id, T["done"])
        except Exception as e:
            LOG.exception("tiktok video failed")
            msg = f"{T['download_fail']}\n{str(e)[:300]}"
            if status_id:
                edit_message(chat_id, status_id, msg)
            else:
                send_message(chat_id, msg)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def do_telegram_post(self, chat_id: int, url: str, status_id, reply_to) -> None:
        work = WORK_DIR / uuid.uuid4().hex
        try:
            media = tme_media(url)
            title = (media.get("title") or "").strip()
            if media.get("video"):
                if status_id:
                    edit_message(chat_id, status_id, T["dl_video"])
                path = download_direct(media["video"], work, "mp4")
                if status_id:
                    edit_message(chat_id, status_id, T["up_video"])
                send_media(chat_id, path, "video", f"🎬 {title}".strip(),
                           {"title": title, "duration": 0}, reply_to)
                LOG.info("telegram post sent: video %s bytes from %s", path.stat().st_size, url)
            else:
                if status_id:
                    edit_message(chat_id, status_id, T["dl_photos"].format(n=len(media["images"])))
                paths = []
                for i, u in enumerate(media["images"]):
                    try:
                        data, _ = http_get(u, timeout=90)
                        if len(data) > 1024:
                            pth = work / f"img_{i:02d}.jpg"
                            pth.write_bytes(data)
                            paths.append(pth)
                    except Exception as ex:
                        LOG.warning("telegram image failed: %s", ex)
                if not paths:
                    raise DownloadError("الصور مش راضية تنزل")
                if status_id:
                    edit_message(chat_id, status_id, T["up_photos"])
                send_album(chat_id, paths, f"🖼 {title}".strip(), reply_to)
                LOG.info("telegram post sent: %d images from %s", len(paths), url)
            if status_id:
                edit_message(chat_id, status_id, T["done"])
        except DownloadError as e:
            LOG.warning("telegram post failed for %s: %s", url, e)
            msg = f"{T['download_fail']}\n{e}"
            if status_id:
                edit_message(chat_id, status_id, msg)
            else:
                send_message(chat_id, msg)
        except Exception as e:
            LOG.exception("telegram post crashed")
            if status_id:
                edit_message(chat_id, status_id, f"{T['download_fail']}\n{str(e)[:300]}")
            else:
                send_message(chat_id, f"{T['download_fail']}\n{str(e)[:300]}")
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def do_page_fallback(self, chat_id: int, url: str, status_id, reply_to, why: str) -> None:
        work = WORK_DIR / uuid.uuid4().hex
        try:
            media = og_media(url)
            if not media:
                msg = f"{T['probe_fail']}\n{why}"
                if status_id:
                    edit_message(chat_id, status_id, msg)
                else:
                    send_message(chat_id, msg)
                return
            title = (media.get("title") or "").strip()[:200]
            if media.get("video"):
                if status_id:
                    edit_message(chat_id, status_id, T["dl_video"])
                path = download_direct(media["video"], work, "mp4")
                if status_id:
                    edit_message(chat_id, status_id, T["up_video"])
                send_media(chat_id, path, "video", f"🎬 {title}".strip(),
                           {"title": title, "duration": 0}, reply_to)
                LOG.info("page fallback sent: video %s bytes from %s", path.stat().st_size, url)
            else:
                if status_id:
                    edit_message(chat_id, status_id, T["dl_photos"].format(n=len(media["images"])))
                paths = download_images(media["images"], work)
                if not paths:
                    raise DownloadError("الصور مش راضية تنزل")
                if status_id:
                    edit_message(chat_id, status_id, T["up_photos"])
                send_album(chat_id, paths, f"🖼 {title}".strip(), reply_to)
                LOG.info("page fallback sent: %d images from %s", len(paths), url)
            if status_id:
                edit_message(chat_id, status_id, T["done"])
        except DownloadError as e:
            LOG.warning("page fallback failed for %s: %s", url, e)
            msg = f"{T['probe_fail']}\n{e}"
            if status_id:
                edit_message(chat_id, status_id, msg)
            else:
                send_message(chat_id, msg)
        except Exception as e:
            LOG.exception("page fallback crashed")
            if status_id:
                edit_message(chat_id, status_id, f"{T['download_fail']}\n{str(e)[:300]}")
            else:
                send_message(chat_id, f"{T['download_fail']}\n{str(e)[:300]}")
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _prewarm(self, pid, url, info) -> None:
        """Download the video in the background while he decides, for small ones only."""
        if pick_kind(info) == "audio":
            return
        size = estimated_size(info)
        if size and size > PREWARM_LIMIT:
            return
        if size is None and (info.get("duration") or 0) > 300:
            return
        with self.lock:
            job = self.pending.get(pid)
            if not job:
                return
            work = WORK_DIR / ("pre_" + pid)
            job["prewarm_dir"] = work
            job["prewarm"] = self.pool.submit(download, url, "video", work)
        LOG.info("prewarm: started for %s (est %s bytes)", url[:60], size)

    def _fill_title(self, chat_id: int, status_id, future, pid=None, url=None) -> None:
        if not status_id:
            return
        try:
            info = future.result(timeout=180)
        except Exception as e:
            LOG.warning("probe failed for the choice message: %s", str(e)[:200])
            edit_message(chat_id, status_id, f"{T['probe_fail']}\n{str(e)[:200]}")
            return
        if pid and url:
            try:
                self._prewarm(pid, url, info)
            except Exception as e:
                LOG.warning("prewarm setup failed: %s", str(e)[:120])
        title = (info.get("title") or "").strip()[:150]
        kind = pick_kind(info)
        label = {"audio": "🎵", "video": "🎬"}.get(kind, "🎬")
        text = f"{label} {title}\n\n{T['choose']}" if title else T["choose"]
        edit_message(chat_id, status_id, text)

    def _remember(self, url: str, info: dict) -> str:
        pid = uuid.uuid4().hex[:8]
        with self.lock:
            self.pending[pid] = {"url": url, "info": info,
                                 "title": (info.get("title") or url)[:120], "ts": time.time()}
        return pid


# ---------------------------------------------------------------- extras
def health_server(bot: "Bot | None" = None) -> None:
    port = os.environ.get("PORT")
    if not port:
        return
    secret = os.environ.get("WEBHOOK_SECRET", "")

    class H(BaseHTTPRequestHandler):
        def _plain(self, body: bytes, code: int = 200) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            self._plain(b"ok")

        def do_HEAD(self):  # noqa: N802
            # Uptime pingers use HEAD so a cold-start page cannot blow their
            # response-size limit; answer with headers only.
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "2")
            self.end_headers()

        def do_POST(self):  # noqa: N802
            if not self.path.startswith("/webhook"):
                self._plain(b"no", 404)
                return
            if secret and self.headers.get("X-Telegram-Bot-Api-Secret-Token") != secret:
                self._plain(b"no", 403)
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                upd = json.loads(self.rfile.read(n).decode() or "{}")
            except Exception:
                self._plain(b"bad", 400)
                return
            self._plain(b"ok")
            if bot is not None:
                bot.handle_update(upd)

        def log_message(self, *a):
            pass

    ThreadingHTTPServer(("0.0.0.0", int(port)), H).serve_forever()


def ytdlp_updater() -> None:
    if os.environ.get("YTDLP_AUTOUPDATE", "1") != "1":
        return
    while True:
        try:
            p = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--upgrade", "yt-dlp"],
                               capture_output=True, text=True, timeout=900)
            v = subprocess.run(ytdlp() + ["--version"], capture_output=True, text=True, timeout=120)
            LOG.info("yt-dlp update: rc=%s version=%s %s", p.returncode, v.stdout.strip(),
                     (p.stderr or "").strip()[-200:])
        except Exception as e:
            LOG.warning("yt-dlp update failed: %s", e)
        time.sleep(6 * 3600)


def run_selftest(url: str) -> None:
    """Probe and download a known URL at startup, so a deploy can be checked from the logs."""
    work = WORK_DIR / "selftest"
    try:
        info = probe(url)
        LOG.info("selftest: probe ok title=%r kind=%s", (info.get("title") or "")[:60], pick_kind(info))
        a = download(url, "audio", work)
        LOG.info("selftest: audio ok %s %s bytes", a.name, a.stat().st_size)
        v = download(url, "video", work)
        LOG.info("selftest: video ok %s %s bytes", v.name, v.stat().st_size)
        LOG.info("selftest: PASS")
    except Exception as e:
        LOG.error("selftest: FAIL %s", str(e)[:300])
    finally:
        shutil.rmtree(work, ignore_errors=True)


def pot_watchdog() -> None:
    """Keep the YouTube PO-token provider alive."""
    server = "/opt/bgutil/server/build/main.js"
    if not os.path.exists(server):
        return
    time.sleep(45)          # the provider needs a few seconds to boot
    misses = 0
    while True:
        try:
            http_get("http://127.0.0.1:4416/ping", timeout=5)
            misses = 0
        except Exception:
            misses += 1
            if misses >= 2:
                LOG.warning("pot provider not answering; restarting it")
                try:
                    subprocess.Popen(["node", server, "--port", "4416"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except Exception as e:
                    LOG.warning("pot provider restart failed: %s", str(e)[:150])
                misses = 0
        time.sleep(90)


def main() -> None:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    selftest_url = os.environ.get("SELFTEST_URL")
    if selftest_url:
        threading.Thread(target=run_selftest, args=(selftest_url,), daemon=True).start()
    probe_test = os.environ.get("PROBE_TEST")
    if probe_test:
        def _probe_test():
            time.sleep(20)
            for line in probe_test.split("|"):
                line = line.strip()
                if not line:
                    continue
                name, _, u = line.partition(" ")
                u = u.strip() or name
                try:
                    if is_telegram_post(u):
                        m = tme_media(u)
                        LOG.info("PLATFORM %s OK telegram-post video=%s images=%d", name, bool(m.get("video")), len(m.get("images") or []))
                        continue
                    if is_tiktok(u) and "/photo/" in u:
                        m = tiktok_post(u)
                        LOG.info("PLATFORM %s OK tiktok-photo images=%d music=%s", name, len(m.get("images") or []), bool(m.get("music")))
                        continue
                    info = probe(u)
                    LOG.info("PLATFORM %s OK kind=%s title=%r formats=%d", name, pick_kind(info),
                             (info.get("title") or "")[:60], len(info.get("formats") or []))
                except Exception as e:
                    LOG.warning("PLATFORM %s FAIL %s", name, str(e)[:220])
        threading.Thread(target=_probe_test, daemon=True).start()
    send_test = os.environ.get("SEND_TEST")
    if send_test:
        def _send_test():
            bits = send_test.split(" ", 2)
            if len(bits) == 3:
                chat_id, mode, url = bits
            else:
                chat_id, mode, url = bits[0], "auto", bits[1]
            chat_id = int(chat_id)
            url = url.strip()
            LOG.info("send-test: mode=%s url=%s chat=%s", mode, url, chat_id)
            b = Bot()
            if "|" in url and mode != "force":
                for one in url.split("|"):
                    LOG.info("send-test: --- %s", one.strip())
                    b.handle_url(chat_id, one.strip())
                    time.sleep(3)
                LOG.info("send-test: finished")
                return
            if mode == "images":
                meta = tiktok_post(url)
                b.do_tiktok_images(chat_id, meta, None, None)
            elif mode == "video":
                meta = tiktok_post(url)
                b.do_tiktok_video(chat_id, meta, None, None)
            elif mode == "force":
                ok, bad = [], []
                for one in url.split("|"):
                    one = one.strip()
                    if not one:
                        continue
                    LOG.info("force-test: --- %s", one)
                    try:
                        if is_telegram_post(one):
                            b.do_telegram_post(chat_id, one, None, None)
                            ok.append(one)
                            continue
                        info = probe(one)
                        kind = pick_kind(info)
                        path = download(one, "audio" if kind == "audio" else "video", WORK_DIR / uuid.uuid4().hex)
                        LOG.info("force-test downloaded %s bytes for %s", path.stat().st_size, one)
                        send_media(chat_id, path, "audio" if kind == "audio" else "video",
                                   f"✅ {(info.get('title') or '')[:80]}", info)
                        ok.append(one)
                        shutil.rmtree(path.parent, ignore_errors=True)
                    except Exception as e:
                        LOG.warning("force-test FAILED %s: %s", one, str(e)[:300])
                        send_message(chat_id, f"❌ {one}\n{str(e)[:200]}")
                        bad.append(one)
                    time.sleep(2)
                LOG.info("send-test summary: OK=%d %s | FAIL=%d %s", len(ok), ok, len(bad), bad)
                return
            else:
                b.handle_url(chat_id, url)
            LOG.info("send-test: finished")
        threading.Thread(target=_send_test, daemon=True).start()
    if not TOKEN:
        LOG.error("BOT_TOKEN is not set. Waiting; set it and restart the service.")
        threading.Thread(target=health_server, daemon=True).start()
        while True:
            time.sleep(60)
    bot = Bot()
    threading.Thread(target=health_server, args=(bot,), daemon=True).start()
    threading.Thread(target=ytdlp_updater, daemon=True).start()
    threading.Thread(target=pot_watchdog, daemon=True).start()
    webhook = os.environ.get("WEBHOOK_URL", "").rstrip("/")
    if webhook:
        params = {"url": f"{webhook}/webhook",
                  "allowed_updates": ["message", "callback_query"],
                  "drop_pending_updates": False}
        if os.environ.get("WEBHOOK_SECRET"):
            params["secret_token"] = os.environ["WEBHOOK_SECRET"]
        try:
            api("setWebhook", params)
            LOG.info("webhook set to %s/webhook", webhook)
        except Exception as e:
            LOG.error("setWebhook failed: %s", e)
        def _self_ping() -> None:
            # Free hosts spin down when no inbound HTTP arrives. A request to our
            # own public URL counts as inbound, so this keeps the bot awake.
            # Only during waking hours (09:00-01:00 Cairo) so the free instance
            # hours last; overnight the host may sleep and the first message
            # pays a short cold start.
            from datetime import datetime
            from zoneinfo import ZoneInfo

            tz = ZoneInfo("Africa/Cairo")
            time.sleep(120)
            while True:
                try:
                    hour = datetime.now(tz).hour
                    if 1 <= hour < 9:
                        time.sleep(600)
                        continue
                    with urllib.request.urlopen(webhook + "/", timeout=90) as r:
                        LOG.info("keepalive ping %s", getattr(r, "status", "ok"))
                except Exception as e:
                    LOG.warning("keepalive ping failed: %s", e)
                time.sleep(600)

        threading.Thread(target=_self_ping, daemon=True).start()
        while True:
            time.sleep(3600)
    bot.run()


if __name__ == "__main__":
    main()
