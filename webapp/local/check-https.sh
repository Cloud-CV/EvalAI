#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
export COMPOSE_PROJECT_NAME=evalai-next-transport
export COMPOSE_FILE=local/compose.yaml:local/site.yaml:local/https.yaml
umask 077
TLS_TEST_DIR="$(mktemp -d "${TMPDIR:-/tmp}/evalai-tls.XXXXXXXX")"
export TLS_TEST_DIR
cleanup_transport() {
   docker compose stop >/dev/null 2>&1 || true
   rm -f "$TLS_TEST_DIR/public.pem" "$TLS_TEST_DIR/private.pem"
   rmdir "$TLS_TEST_DIR"
}
trap cleanup_transport EXIT
trap 'exit 1' HUP INT TERM
openssl req -config local/test-cert.cnf -new -x509 -days 1 -nodes -newkey rsa:2048 \
    -keyout "$TLS_TEST_DIR/private.pem" -out "$TLS_TEST_DIR/public.pem"
chmod 644 "$TLS_TEST_DIR/public.pem"
docker compose up --detach --no-build --wait gateway
docker compose exec -T django sh -ec '
  export SECRET_KEY="$(cat /var/lib/nextweb/key)"
  python manage.py check --deploy --fail-level WARNING
  python webapp/local/verify_https.py
'
