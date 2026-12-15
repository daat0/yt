#!/bin/sh
set -e

# 1. PO Token サーバーをバックグラウンドで起動 (ポート 4416)
(cd /opt/bgutil/server && PORT=4416 npm start) &

# 2. 環境変数 YT_COOKIES (Base64 または Netscape形式生テキスト) があればファイル化
if [ -n "$YT_COOKIES" ]; then
  if echo "$YT_COOKIES" | grep -q "youtube.com"; then
    printf "%s\n" "$YT_COOKIES" > /tmp/cookies.txt
  else
    echo "$YT_COOKIES" | base64 -d > /tmp/cookies.txt 2>/dev/null || true
  fi
fi

# 3. FastAPI サーバーを起動
exec uvicorn main:app --host 0.0.0.0 --port "${PORT:-8000}"
