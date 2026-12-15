#!/bin/sh
set -e

# 1. PO Token サーバー (bgutil) を公式コマンドで起動 (デフォルトポート 4416)
(cd /opt/bgutil/server && exec node build/main.js) &

# 2. 起動待ち
sleep 2

# 3. YT_COOKIES があれば書き込み
if [ -n "$YT_COOKIES" ]; then
  if echo "$YT_COOKIES" | grep -q "youtube.com"; then
    printf "%s\n" "$YT_COOKIES" > /tmp/cookies.txt
  else
    echo "$YT_COOKIES" | base64 -d > /tmp/cookies.txt 2>/dev/null || true
  fi
fi

# 4. FastAPI 起動
exec uvicorn main:app --host 0.0.0.0 --port "${PORT:-8000}"
