#!/usr/bin/env bash
# End-to-end proof on real Kong OSS gateways (no Docker Desktop needed: any Linux host with
# Docker, a CI runner or a cloud workspace).
#
#   1. starts Kong 3.9 OSS for dev, qa and stage (up.sh), the mock Entra issuer and the
#      upstream stand-in
#   2. runs a Spec2Proxy batch in kong-live mode: real `deck gateway sync` per API and
#      environment (after the JWKS sync), real smoke tests (401 / 403 / spec-valid 200)
#   3. checks stage by hand with curl: no token 401, wrong role 403, valid token 200,
#      plus wrong audience, wrong issuer, expired, tampered and HS256-forged tokens (all 401)
#   4. rotates the issuer's signing key: tokens with the new key fail until `jwks-sync`
#      runs, then pass; tokens from the retired key fail
#
# Usage: infra/kong-local/e2e.sh   (from anywhere; needs python with spec2proxy installed,
#        pip install -e ".[dev]"). KEEP=1 leaves Kong and the mocks running afterwards.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
WORK="${SPEC2PROXY_E2E_WORK:-$ROOT/.work/kong-e2e}"
CONFIG=config/spec2proxy.kong-oss-local.yaml
CA=infra/kong-local/tls/localhost.crt
TENANT=00000000-0000-0000-0000-000000000000
STAGE=https://localhost:8643
ORDER=$STAGE/orders/v1/orders/3fa85f64-5717-4562-b3fc-2c963f66afa6
S2P="spec2proxy --config $CONFIG --work-dir $WORK"
export SPEC2PROXY_LOCAL_PRUPASS_TEST_CLIENT='{"client_id": "spec2proxy-test-client", "client_secret": "mock-secret-change-me"}'
export SPEC2PROXY_LOCAL_PRUPASS_NOROLE_CLIENT='{"client_id": "spec2proxy-norole-client", "client_secret": "mock-norole-secret"}'

rm -rf "$WORK"; mkdir -p "$WORK"
PIDS=()
cleanup() {
  for p in "${PIDS[@]:-}"; do [ -n "$p" ] && kill "$p" 2>/dev/null || true; done
  [ "${KEEP:-0}" = 1 ] || infra/kong-local/down.sh -v >/dev/null 2>&1 || true
}
trap cleanup EXIT
FAILED=0
check() {  # check NAME EXPECTED ACTUAL
  if [ "$2" = "$3" ]; then printf '  PASS  %-48s %s\n' "$1" "$3"
  else printf '  FAIL  %-48s got %s, want %s\n' "$1" "$3" "$2"; FAILED=1; fi
}
code() { curl -s -o /dev/null -w '%{http_code}' --cacert "$CA" "$@"; }
token() {
  curl -fsS -X POST "http://127.0.0.1:8765/$TENANT/oauth2/v2.0/token" -d grant_type=client_credentials \
    -d "client_id=$1" -d "client_secret=$2" --data-urlencode "scope=api://prupass-apis/.default" |
    python3 -c 'import sys,json; print(json.load(sys.stdin)["access_token"])'
}
start_entra() {
  $S2P mock-entra --key-file "$WORK/mock-entra-key.pem" >"$WORK/mock-entra.log" 2>&1 &
  ENTRA_PID=$!; PIDS+=("$ENTRA_PID")
  for _ in $(seq 1 50); do curl -fs http://127.0.0.1:8765/health >/dev/null 2>&1 && return; sleep 0.2; done
  echo "mock Entra issuer did not start"; cat "$WORK/mock-entra.log"; exit 1
}
eventually() {  # eventually EXPECTED curl-args... : waits up to 15s for Kong to apply a sync
  local got
  for _ in $(seq 1 30); do got=$(code "${@:2}"); [ "$got" = "$1" ] && break; sleep 0.5; done
  echo "$got"
}

echo "== 1. Kong OSS gateways, mock Entra issuer, upstream stand-in"
infra/kong-local/up.sh
start_entra
$S2P mock-upstream samples/specs >"$WORK/mock-upstream.log" 2>&1 & PIDS+=("$!")
sleep 1

echo "== 2. Spec2Proxy batch, kong-live mode (real deck sync + smoke tests on dev, qa, stage)"
$S2P --mode kong-live batch run samples/specs --baseline-dir samples/baselines >"$WORK/batch.json"
python3 - "$WORK/batch.json" <<'PY'
import json, sys
b = json.load(open(sys.argv[1]))
for a in b["apis"]:
    print(f"  {a['api_id']:<10} {a['status']:<20} {a.get('failed_step') or ''} {(a.get('error') or '')[:150]}")
PY
for api in orders customers; do
  check "batch: $api passed dev, qa, stage deploy + smoke" ready_for_approval \
    "$(python3 -c "import json,sys; print({a['api_id']: a['status'] for a in json.load(open(sys.argv[1]))['apis']}['$api'])" "$WORK/batch.json")"
done

echo "== 3. Stage gateway, by hand"
GOOD=$(token spec2proxy-test-client mock-secret-change-me)
NOROLE=$(token spec2proxy-norole-client mock-norole-secret)
READONLY=$(token spec2proxy-readonly-client mock-readonly-secret)
check "GET order, no token" 401 "$(code "$ORDER")"
check "GET order, token without orders.read" 403 "$(code -H "Authorization: Bearer $NOROLE" "$ORDER")"
check "GET order, valid token" 200 "$(code -H "Authorization: Bearer $GOOD" "$ORDER")"
check "POST cancel, read-only token (needs orders.write)" 403 "$(code -X POST -H "Authorization: Bearer $READONLY" "$ORDER/cancellation")"
check "POST cancel, valid token" 202 "$(code -X POST -H "Authorization: Bearer $GOOD" "$ORDER/cancellation")"
check "GET order, tampered signature" 401 "$(code -H "Authorization: Bearer ${GOOD%?????}AAAAA" "$ORDER")"
check "GET order, token in query string ignored" 401 "$(code "$ORDER?jwt=$GOOD")"
python3 -I - "$WORK/mock-entra-key.pem" >"$WORK/bad-tokens" <<'PY'
import base64, hashlib, hmac, json, sys
from spec2proxy.auth.mock_entra import MockEntraIssuer, MockEntraSettings
s = MockEntraSettings(tenant_id="00000000-0000-0000-0000-000000000000", api_app_id_uri="api://prupass-apis",
                      api_client_id="11111111-1111-1111-1111-111111111111")
i = MockEntraIssuer(s, key_file=sys.argv[1])
print(i.mint("c", ["orders.read"], extra_claims={"aud": "some-other-api"}))
print(i.mint("c", ["orders.read"], extra_claims={"iss": "https://login.microsoftonline.com/other-tenant/v2.0"}))
print(i.mint("c", ["orders.read"], extra_claims={"exp": 1700000000}))
b = lambda d: base64.urlsafe_b64encode(d).decode().rstrip("=")
h = b(json.dumps({"alg": "HS256", "typ": "JWT", "kid": i.kid}).encode())
p = b(json.dumps({"iss": i.issuer, "aud": i.audience, "roles": ["orders.read"], "exp": 9999999999}).encode())
print(f"{h}.{p}." + b(hmac.new(f"rs256-{i.kid}".encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()))
PY
for name in "wrong audience" "wrong issuer (other tenant)" "expired" "HS256 forgery with the kid"; do
  read -r t; check "GET order, $name" 401 "$(code -H "Authorization: Bearer $t" "$ORDER")"
done <"$WORK/bad-tokens"

echo "== 4. Signing key rotation"
kill "$ENTRA_PID"; wait "$ENTRA_PID" 2>/dev/null || true
mv "$WORK/mock-entra-key.pem" "$WORK/mock-entra-key.old.pem"
start_entra   # new key, new kid
NEW=$(token spec2proxy-test-client mock-secret-change-me)
check "new-key token before jwks-sync" 401 "$(code -H "Authorization: Bearer $NEW" "$ORDER")"
$S2P jwks-sync --env stage
check "new-key token after jwks-sync" 200 "$(eventually 200 -H "Authorization: Bearer $NEW" "$ORDER")"
check "old-key token after jwks-sync (key retired)" 401 "$(eventually 401 -H "Authorization: Bearer $GOOD" "$ORDER")"

echo
if [ "$FAILED" = 0 ]; then echo "ALL CHECKS PASSED"; else echo "SOME CHECKS FAILED"; exit 1; fi
