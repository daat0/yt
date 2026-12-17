FROM brainicism/bgutil-ytdlp-pot-provider:latest AS bgutil

FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl git ca-certificates gnupg ffmpeg \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=bgutil /app /opt/bgutil

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno
COPY main.py start.sh ./
RUN chmod +x start.sh

EXPOSE 8000
CMD ["./start.sh"]
