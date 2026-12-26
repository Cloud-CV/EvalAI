#!/bin/sh
set -eu
umask 077
if [ ! -s /var/lib/nextweb/key ]; then
  python -c 'import secrets; print(secrets.token_urlsafe(64))' > /var/lib/nextweb/key
fi
export SECRET_KEY="$(cat /var/lib/nextweb/key)"
umask 022
python manage.py migrate --noinput
python manage.py collectstatic --noinput --verbosity 0
python manage.py shell < webapp/local/seed.py
if command -v gunicorn >/dev/null; then
  exec gunicorn evalai.wsgi:application --bind 0.0.0.0:8000 --workers 1 --threads 6 --keep-alive 15 --timeout 180 --no-control-socket
fi
exec python manage.py runserver 0.0.0.0:8000 --noreload
