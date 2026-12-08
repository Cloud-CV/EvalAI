#!/bin/sh
# Polls for the submission's result file and uploads it, or marks the
# submission failed once SUBMISSION_TIME_LIMIT passes. Exits 0 only once EvalAI
# has confirmed one of the two, and 1 when the upload or the failure report did
# not go through, so the worker never takes a clean exit for a confirmed
# outcome that did not happen.
echo "Monitoring submission..."
time_elapsed=0
while [ $time_elapsed -le $SUBMISSION_TIME_LIMIT ]
do
    echo "Checking for submission file after $time_elapsed secs.."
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
    if [ $time_elapsed -lt $SUBMISSION_TIME_LIMIT -a $(( $time_elapsed + $SUBMISSION_TIME_DELTA )) -gt $SUBMISSION_TIME_LIMIT ]
    then
        time_interval=$(( $SUBMISSION_TIME_LIMIT - $time_elapsed ))
    else
        time_interval=$SUBMISSION_TIME_DELTA
    fi
    time_elapsed=$(( $time_elapsed + $time_interval ))
    if [ $time_elapsed -le $SUBMISSION_TIME_LIMIT ]
    then
        sleep $time_interval
    fi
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
curl_request="curl --fail-with-body --max-time $upload_timeout --retry $upload_retries --retry-delay $upload_retry_delay --retry-connrefused --location --request PUT '$url' -H 'Content-Type: application/json' --header 'Authorization: Bearer $AUTH_TOKEN' -d '$submission_data'"
if ! eval $curl_request
then
    echo "\nReporting the failed submission to EvalAI failed."
    exit 1
fi
echo "\nFile submission failed."
echo "Monitoring submission completed."
