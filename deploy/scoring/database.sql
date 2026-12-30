-- The database login of the scoring workers. Run it as the owner of EvalAI's
-- tables, after the migrations of every release and before its workers start.
-- A column added to challenge stays unreadable to workers until it is run again:
--   psql --set=ON_ERROR_STOP=1 --file=database.sql
-- Then set the password with \password evalai_worker, which keeps it out of
-- the server's log.
--
-- The login cannot read accounts, password hashes, sign-in tokens or the AWS
-- keys and Slack links that hosts store with their challenges.
BEGIN;

SELECT 'CREATE ROLE evalai_worker LOGIN'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'evalai_worker') \gexec

-- Start from nothing, so that a grant removed from this file is taken back.
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM evalai_worker;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM evalai_worker;
GRANT USAGE ON SCHEMA public TO evalai_worker;

GRANT SELECT ON
    challenge_phase,
    challenge_phase_split,
    dataset_split,
    leaderboard,
    leaderboard_data,
    participant_team,
    submission,
    jobs_evaluationlease
TO evalai_worker;

-- Keep these names the same as HOST_SECRETS in submission_worker.py.
SELECT format('GRANT SELECT (%s) ON challenge TO evalai_worker',
              string_agg(quote_ident(attname), ', '))
FROM pg_attribute
WHERE attrelid = 'challenge'::regclass
    AND attnum > 0
    AND NOT attisdropped
    AND attname NOT IN (
        'aws_access_key_id', 'aws_secret_access_key', 'slack_webhook_url'
    ) \gexec

GRANT UPDATE (evaluation_module_error, modified_at)
    ON challenge TO evalai_worker;
GRANT UPDATE (
    status, started_at, completed_at, output, stdout_file, stderr_file,
    submission_result_file, submission_metadata_file, submission_metadata,
    modified_at
) ON submission TO evalai_worker;
GRANT INSERT, UPDATE ON leaderboard_data TO evalai_worker;
GRANT USAGE ON SEQUENCE leaderboard_data_id_seq TO evalai_worker;
GRANT INSERT, UPDATE, DELETE ON jobs_evaluationlease TO evalai_worker;
GRANT SELECT, DELETE ON submission_endpoint_credential TO evalai_worker;

COMMIT;
