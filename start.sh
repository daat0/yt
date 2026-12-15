#!/bin/sh
set -e

# 1. 公式ビルド済み bgutil PO Token サーバーを起動 (ポート 4416)
(cd /opt/bgutil && exec node build/main.js) &

# 起動確認 (最大5秒待機)
for i in 1 2 3 4 5; do
  if curl -sf http://127.0.0.1:4416/ping >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

# 2. YT_COOKIES があれば書き込み
if [ -n "$YT_COOKIES" ]; then
  if echo "$YT_COOKIES" | grep -q "youtube.com"; then
    printf "%s\n" "$YT_COOKIES" > /tmp/cookies.txt
  else
    echo "$YT_COOKIES" | base64 -d > /tmp/cookies.txt 2>/dev/null || true
  fi
fi

# 3. FastAPI 起動
exec uvicorn main:app --host 0.0.0.0 --port "${PORT:-8000}"
