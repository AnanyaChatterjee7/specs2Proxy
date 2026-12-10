#!/usr/bin/env bash
# Stops the local gateways. Pass -v to also delete their databases.
set -euo pipefail
cd "$(dirname "$0")"
docker compose down "$@"
