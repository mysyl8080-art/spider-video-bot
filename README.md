# Spider Video bot (@SPIDERVIDEO22BOT)

Telegram bot: send a link (or forward a message containing one) and get the media back.

- Link with both streams -> bot asks: video (MP4) or audio (MP3).
- Audio-only link -> MP3 straight away.
- Anything over Telegram's 50 MB bot upload limit -> the bot says so and offers the audio version instead.
- Downloads with yt-dlp (1000+ sites); yt-dlp is upgraded automatically every 6 hours and on every deploy.

## Run locally

    pip install -r requirements.txt
    BOT_TOKEN=<token from BotFather> python3 bot.py

ffmpeg must be on PATH.

## YouTube

YouTube refuses plain yt-dlp requests from datacenter IPs ("Sign in to confirm you're not a bot").
The image runs the bgutil PO-token provider (Node, port 4416) next to the bot; with it, yt-dlp
gets valid proof-of-origin tokens and YouTube works without cookies.

## Modes

With `WEBHOOK_URL` set the bot registers a Telegram webhook and serves `POST /webhook` on `$PORT`
(this is how it runs on a free web host that sleeps when idle: Telegram's own request wakes it).
Without it, the bot long-polls Telegram as before.

## Environment

| variable | default | meaning |
| --- | --- | --- |
| `BOT_TOKEN` | none | BotFather token. Without it the process idles instead of crashing. |
| `WEBHOOK_URL` | none | public base URL; enables webhook mode |
| `WEBHOOK_SECRET` | none | secret token checked on every webhook call |
| `WORK_DIR` | `/tmp/dlbot` | scratch space for downloads |
| `WORKERS` | `3` | parallel downloads |
| `YTDLP_AUTOUPDATE` | `1` | `0` disables the 6-hourly yt-dlp upgrade |
| `YTDLP_COOKIES_FILE` | none | cookies file for sites that need a login |
| `YTDLP_PROXY` | none | proxy URL for sites that block server IPs |
| `UPLOAD_LIMIT_MB` | `50` | Telegram's upload limit |

## Tests

    python3 -m unittest discover -s tests -p 'test_*.py' -v

The end-to-end tests run the real bot against a fake Telegram API and download real
files over HTTP, so they cover probing, the video/audio choice, the MP4/MP3 pipeline,
and the over-the-limit path without a token.
