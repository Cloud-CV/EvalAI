#!/bin/sh
# Uploads the submission's result file to EvalAI once the submission container
# has written one. Exits 0 when there is nothing to upload yet, or when EvalAI
# accepted the file (completed.txt then tells monitor_submission.sh to stop).
# Exits 1 when the upload failed, so a failed upload is never reported as a
# finished one.
#
# A file whose size changes over SUBMISSION_FILE_SETTLE_SECONDS is still being
# written, so it is left for the next poll. Each attempt may take
# SUBMISSION_UPLOAD_TIMEOUT seconds, and curl retries transient failures
# SUBMISSION_UPLOAD_RETRIES times, SUBMISSION_UPLOAD_RETRY_DELAY seconds apart.
# The worker sets these from the same constants it uses to decide how long to
# wait for the upload; the defaults match them.
settle_seconds="${SUBMISSION_FILE_SETTLE_SECONDS:-5}"
upload_timeout="${SUBMISSION_UPLOAD_TIMEOUT:-120}"
upload_retries="${SUBMISSION_UPLOAD_RETRIES:-2}"
upload_retry_delay="${SUBMISSION_UPLOAD_RETRY_DELAY:-5}"
submission_url="$EVALAI_API_SERVER/api/jobs/challenge/$CHALLENGE_PK/update_submission/"
if [ -f "$SUBMISSION_PATH/submission.csv" ]
then
    file_path="submission.csv"
elif [ -f "$SUBMISSION_PATH/submission.json" ]
then
    file_path="submission.json"
else
    echo "Submission not complete"
    exit 0
fi
size_before=$(wc -c < "$SUBMISSION_PATH/$file_path")
sleep "$settle_seconds"
if [ "$(wc -c < "$SUBMISSION_PATH/$file_path")" != "$size_before" ]
then
    echo "Submission file is still being written"
    exit 0
fi
echo "Submitting file to EvalAI..."
# Keep API responses and diagnostics out of the pod's logs.
if curl --fail-with-body --max-time "$upload_timeout" --retry "$upload_retries" \
    --retry-delay "$upload_retry_delay" --retry-connrefused --location \
    --request PATCH "$submission_url" --header "Authorization: Bearer $AUTH_TOKEN" \
    -F "submission=$SUBMISSION_PK" -F "submission_input_file=@$SUBMISSION_PATH/$file_path" \
    >/dev/null 2>&1
then
    echo "\nFile submitted successfully"
    echo $(date) > "$SUBMISSION_PATH/completed.txt"
else
    echo "\nFile submission failed."
    exit 1
fi
