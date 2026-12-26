#!/bin/sh
# Upload one local prediction through the official file-submission commands.
set -eu
fail() { printf '%s\n' "$*" >&2; exit 1; }
[ "$#" -eq 3 ] || fail 'Use sh local/submit.sh CHALLENGE_ID PHASE_ID FILE'
for id in "$1" "$2"; do
    case "$id" in '' | 0* | *[!0-9]*) fail 'Choose a positive numeric challenge and phase.' ;; esac
    [ "${#id}" -le 10 ] || fail 'Choose a valid identifier.'
done
case $3 in /*) source_file=$3 ;; *) source_file=$PWD/$3 ;; esac
case "$source_file" in *:*) fail 'Choose a file with no colon in its path.' ;; esac
case "$source_file" in *.txt | *.json | *.csv) suffix=${source_file##*.} ;; *) fail 'Choose a JSON, CSV or text file.' ;; esac
[ -f "$source_file" ] && [ -s "$source_file" ] && [ -r "$source_file" ] && [ ! -L "$source_file" ] || fail 'Choose a readable, nonempty regular file.'
[ "$(wc -c < "$source_file")" -le 65536 ] || fail 'Local prediction files are limited to 64 KiB.'

cd "$(dirname "$0")/.."
export COMPOSE_FILE=local/compose.yaml:local/site.yaml:local/cli.yaml
project=${EVALAI_CLI_QA_PROJECT:-evalai-next}
case "$project" in
    evalai-next) export NEXTWEB_PORT=8011 NEXTWEB_SITE_PORT=5173 ;;
    evalai-next-qa | evalai-next-qa-*)
        printf '%s\n' "$project" | grep -Eq '^evalai-next-qa(-[a-f0-9]{16})?$' || fail 'Unknown QA project.'
        export NEXTWEB_PORT=8012 NEXTWEB_SITE_PORT=5182 ;;
    *) fail 'This command only works with the local EvalAI migration.' ;;
esac
export COMPOSE_PROJECT_NAME=$project
[ -n "$(docker compose ps -q --status running django)" ] || fail 'Start EvalAI first with sh local/site.sh up.'
if ! docker image inspect evalai-next-cli:local >/dev/null 2>&1; then
    docker compose build cli
fi
printf 'Using local EvalAI on port %s. This will submit one private entry.\n' "$NEXTWEB_SITE_PORT"
if [ "$project" = evalai-next ] && { [ ! -t 0 ] || [ ! -t 1 ]; }; then
    fail 'Sign in from an interactive terminal.'
fi
exec docker compose run --rm --no-deps -v "$source_file:/input/predictions.$suffix:ro" cli "$1" "$2" "$suffix"
