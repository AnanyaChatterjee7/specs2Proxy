#!/usr/bin/env bash
# Starts the local Kong OSS gateways (dev, qa, stage) and waits until they answer.
# Needs Docker with the compose plugin. Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")"

# Self-signed localhost certificate for the HTTPS proxy ports (routes are https-only).
if [ ! -f tls/localhost.crt ]; then
  mkdir -p tls
  openssl req -x509 -newkey rsa:2048 -nodes -days 825 -subj "/CN=localhost" \
    -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" \
    -keyout tls/localhost.key -out tls/localhost.crt 2>/dev/null
  chmod 644 tls/localhost.key   # read by the kong user inside the container; local test key only
fi

docker compose up -d --wait kong-dev kong-qa kong-stage
for port in 8001 8101 8201; do
  for _ in $(seq 1 60); do
    curl -fsS "http://127.0.0.1:${port}/status" >/dev/null 2>&1 && break
    sleep 2
  done
  printf 'Kong admin on %s: ' "$port"; curl -fsS "http://127.0.0.1:${port}/" | python3 -c \
    'import sys,json; d=json.load(sys.stdin); print(d["version"], "plugins:", "spec2proxy-claims" in d["plugins"]["available_on_server"])'
done
