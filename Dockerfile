FROM python:3.11-slim

# Node.js (bgutil PO Tokenサーバー & yt-dlp JSランタイム兼用) と git を導入
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl git ca-certificates gnupg \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# PO Token 生成サーバー (bgutil) のセットアップ
RUN git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil \
    && cd /opt/bgutil/server \
    && npm install \
    && npx tsc

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py start.sh ./
RUN chmod +x start.sh

EXPOSE 8000
CMD ["./start.sh"]
