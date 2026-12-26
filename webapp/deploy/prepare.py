"""Fit EvalAI's own release files in the image to the new website.

Runs once, while the image is built. It stops when one of those files has
changed, so that someone checks the change here too.
"""

from pathlib import Path

ROOT = Path("/code")
if not (ROOT / ".image-build").is_file():
    raise SystemExit("Run this during the isolated image build.")


def update(name, *changes):
    path = ROOT / name
    text = path.read_text()
    for source, replacement in changes:
        if text.count(source) != 1:
            raise SystemExit(f"{name} changed. Review {source!r}.")
        text = text.replace(source, replacement)
    path.write_text(text)


update(
    "deploy/website/prepare_database.py",
    (
        "import psycopg2\nfrom psycopg2 import sql\n",
        "import psycopg as psycopg2\nfrom psycopg import sql\n",
    ),
    (
        '    manage("migrate", "--noinput")\n',
        '    manage("settle_emails")\n    manage("migrate", "--noinput")\n',
    ),
    # Only a copy of staging's database forgets its workers.
    (
        "            forget_workers(cursor)\n",
        "            forget_workers(cursor)\n"
        "            from nextweb.reopen import reopen_challenges\n\n"
        "            reopen_challenges(cursor)\n",
    ),
)
# nginx receives every request, as before. It hands pages to the web server.
update(
    "deploy/website/compose.yml",
    ("    depends_on: [django]\n", "    depends_on: [django, web]\n"),
)
with (ROOT / "deploy/website/compose.yml").open("a") as compose:
    compose.write("""
  web:
    <<: *hardened
    image: "${FRONTEND_IMAGE:?}"
    command: ["node", "server/start.mjs", "--container"]
    user: "10001:10001"
    environment:
      WEB_ORIGIN: "https://${SITE_HOST:?}"
      WEB_BEHIND_PROXY: "true"
    depends_on: [django]
""")
update(
    "deploy/website/start-server.sh",
    ("compose up -d nodejs\n", "compose up -d web nodejs\n"),
    ("until website /index.html &&", "until website / &&"),
)
