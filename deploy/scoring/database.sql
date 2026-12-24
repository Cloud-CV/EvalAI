-- The database login of the scoring workers. Run it as the owner of EvalAI's
-- tables, after the migrations, and again after a release that changes what
-- workers read or write:
--   psql --set=ON_ERROR_STOP=1 --file=database.sql
-- Then set the password with \password evalai_worker, which keeps it out of
-- the server's log.
--
-- The login cannot read accounts, password hashes or sign-in tokens.
BEGIN;

SELECT 'CREATE ROLE evalai_worker LOGIN'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'evalai_worker') \gexec

-- Start from nothing, so that a grant removed from this file is taken back.
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM evalai_worker;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM evalai_worker;
GRANT USAGE ON SCHEMA public TO evalai_worker;

GRANT SELECT ON
    challenge,
    challenge_phase,
    challenge_phase_split,
    dataset_split,
    leaderboard,
    leaderboard_data,
    participant_team,
    submission,
    jobs_evaluationlease
TO evalai_worker;

GRANT UPDATE (evaluation_module_error, modified_at)
    ON challenge TO evalai_worker;
GRANT UPDATE ON submission TO evalai_worker;
GRANT INSERT, UPDATE ON leaderboard_data TO evalai_worker;
GRANT USAGE ON SEQUENCE leaderboard_data_id_seq TO evalai_worker;
GRANT INSERT, UPDATE, DELETE ON jobs_evaluationlease TO evalai_worker;

COMMIT;
