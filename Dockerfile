FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl git nodejs npm \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt bgutil-ytdlp-pot-provider

# PO-token provider: lets yt-dlp get past YouTube's "confirm you're not a bot"
RUN git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil \
 && cd /opt/bgutil/server && npm install --no-audit --no-fund \
 && npx tsc

COPY bot.py .
ENV PYTHONUNBUFFERED=1 \
    WORK_DIR=/tmp/dlbot \
    YTDLP_AUTOUPDATE=1

CMD ["sh", "-c", "ls /opt/bgutil/server/build 2>&1; node /opt/bgutil/server/build/main.js --port 4416 2>&1 | sed \"s/^/POT /\" & python bot.py"]
