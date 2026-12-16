#!/bin/sh
# Polls for the submission's result file and uploads it, or marks the
# submission failed once SUBMISSION_TIME_LIMIT passes. Exits 0 only once EvalAI
# has confirmed one of the two, and 1 when the upload or the failure report did
# not go through, so the worker never takes a clean exit for a confirmed
# outcome that did not happen.
#
# Checks come every SUBMISSION_TIME_DELTA seconds, with a last one at the time
# limit. The limit is measured on the clock, not by adding up the waits, so the
# time a check itself takes, such as make_submission.sh waiting for a file that
# is still being written, counts towards it.
echo "Monitoring submission..."
started_at=$(date +%s)
while true
do
    echo "Checking for submission file after $(( $(date +%s) - started_at )) secs.."
    if ! sh /evalai_scripts/make_submission.sh
    then
        echo "Uploading the submission file failed, Exiting."
        exit 1
    fi
    if [ -f "$SUBMISSION_PATH/completed.txt" ]
    then
        echo "Submission Complete, Exiting."
        exit 0
    fi
    time_elapsed=$(( $(date +%s) - started_at ))
    if [ $time_elapsed -ge $SUBMISSION_TIME_LIMIT ]
    then
        break
    fi
    time_interval=$(( $SUBMISSION_TIME_LIMIT - $time_elapsed ))
    if [ $time_interval -gt $SUBMISSION_TIME_DELTA ]
    then
        time_interval=$SUBMISSION_TIME_DELTA
    fi
    sleep $time_interval
done
upload_timeout="${SUBMISSION_UPLOAD_TIMEOUT:-120}"
upload_retries="${SUBMISSION_UPLOAD_RETRIES:-2}"
upload_retry_delay="${SUBMISSION_UPLOAD_RETRY_DELAY:-5}"
url="$EVALAI_API_SERVER/api/jobs/challenge/$CHALLENGE_PK/update_submission/"
submission_data="{\
    \"challenge_phase\": $PHASE_PK,\
    \"submission\": $SUBMISSION_PK,\
    \"stdout\": \"\",\
    \"stderr\": \"Execution time limit exceeded\",\
    \"submission_status\": \"failed\",\
    \"result\": \"[]\",\
    \"metadata\": \"\"\
}"
# Only the HTTP outcome is needed. A response can contain submission data.
if ! curl --fail-with-body --max-time "$upload_timeout" --retry "$upload_retries" \
    --retry-delay "$upload_retry_delay" --retry-connrefused --location \
    --request PUT "$url" -H 'Content-Type: application/json' \
    --header "Authorization: Bearer $AUTH_TOKEN" -d "$submission_data" \
    >/dev/null 2>&1
then
    echo "\nReporting the failed submission to EvalAI failed."
    exit 1
fi
echo "\nFile submission failed."
echo "Monitoring submission completed."
