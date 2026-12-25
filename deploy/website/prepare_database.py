"""Prepare a site's database and static files for a release.

Runs once per release, in its backend image and before its servers start:

    python deploy/website/prepare_database.py --web-login <username in db-web>

Signs in as the owner of the tables, from the same RDS_... settings as Django.
Safe to run again. Needs permission to write static/ in the media bucket.
"""

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

import psycopg2
from psycopg2 import sql

CODE = Path(__file__).resolve().parents[2]


def manage(*arguments):
    subprocess.run(
        [sys.executable, "manage.py", *arguments], cwd=CODE, check=True
    )


def let_website_use_tables(cursor, name):
    """The website reads and writes rows. It cannot change tables, or the
    record of which migrations ran."""
    login = sql.Identifier(name)
    for statement in (
        "GRANT SELECT, INSERT, UPDATE, DELETE"
        " ON ALL TABLES IN SCHEMA public TO {}",
        "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}",
        "REVOKE INSERT, UPDATE, DELETE ON django_migrations FROM {}",
        "REVOKE ALL ON SEQUENCE django_migrations_id_seq FROM {}",
    ):
        cursor.execute(sql.SQL(statement).format(login))
    # Taking it back does nothing for a login that owns the tables.
    cursor.execute(
        "SELECT has_table_privilege(%s, 'django_migrations', 'UPDATE')",
        [name],
    )
    if cursor.fetchone()[0]:
        raise SystemExit("%s must not own the tables." % name)


def let_workers_use_tables(cursor):
    r"""Run deploy/scoring/database.sql, which is written for psql: \gexec runs
    each value that the query before it returns."""
    text = (CODE / "deploy/scoring/database.sql").read_text()
    text = re.sub(r"--.*", "", text)
    for statement, end in re.findall(r"(.+?)(;|\\gexec)", text, re.DOTALL):
        if statement.strip() in ("BEGIN", "COMMIT"):
            continue
        cursor.execute(statement)
        if end != ";":
            for (command,) in cursor.fetchall():
                cursor.execute(command)


def forget_workers(cursor):
    """Start as a site that never had workers. Without this the website looks for
    workers that no longer exist, and starts new ones from the images that the
    last release was checked with, or not at all."""
    cursor.execute(
        "UPDATE challenge SET workers = NULL, task_def_arn = ''"
        " WHERE workers IS NOT NULL OR coalesce(task_def_arn, '') <> ''"
    )
    for table in (
        "challenges_verifiedworker",
        "challenges_workerdeployment",
        "challenges_pendingworkerrollout",
        "challenges_pendingworkerstart",
        "challenges_workerrecovery",
    ):
        cursor.execute("DELETE FROM " + table)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--web-login", required=True)
    parser.add_argument(
        "--forget-workers",
        action="store_true",
        help="for a copy whose scoring workers were deleted",
    )
    options = parser.parse_args()

    manage("migrate", "--noinput")
    manage("collectstatic", "--noinput", "--verbosity", "0")
    connection = psycopg2.connect(
        host=os.environ["RDS_HOSTNAME"],
        port=os.environ["RDS_PORT"],
        dbname=os.environ["RDS_DB_NAME"],
        user=os.environ["RDS_USERNAME"],
        password=os.environ["RDS_PASSWORD"],
        sslmode="verify-full",
        sslrootcert=os.environ["RDS_SSL_ROOT_CERT"],
        connect_timeout=10,
        options="-c lock_timeout=15s",
    )
    # All of it or nothing: a login is never left with half of its access.
    with connection, connection.cursor() as cursor:
        let_website_use_tables(cursor, options.web_login)
        let_workers_use_tables(cursor)
        if options.forget_workers:
            forget_workers(cursor)
    connection.close()
    print("The database is ready.")


if __name__ == "__main__":
    main()
