#!/bin/bash
# EC2 user data for the Transcoding Titans worker.
# Paste this file into the launch template's User data field.
# This runs once on first boot as root. It uses the EC2 instance profile for AWS auth.
set -Eeuo pipefail

exec > >(tee -a /var/log/transcoding-titans-worker-user-data.log | logger -t transcoding-titans-worker -s 2>/dev/console) 2>&1

AWS_REGION="us-east-1"
AWS_ACCOUNT_ID="850870347029"
S3_BUCKET="transcoding-titans-media-850870347029-us-east-1-an"
SQS_QUEUE_URL="https://sqs.us-east-1.amazonaws.com/850870347029/transcoding-titans-jobs"
SQS_RESULTS_URL="https://sqs.us-east-1.amazonaws.com/850870347029/transcoding-titans-results"
IMAGE_URI="${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com/transcoding-titans-worker:aadb982"
CONTAINER_NAME="transcoding-titans-worker"

# Fail early if the template pairs this ARM image with the wrong CPU architecture.
if [[ "$(uname -m)" != "aarch64" ]]; then
    echo "Expected an ARM64 instance (aarch64), got $(uname -m)." >&2
    exit 1
fi

# AL2023 provides Docker and AWS CLI v2 packages through DNF.
dnf install -y docker awscli-2
systemctl enable --now docker

# Authenticate using temporary credentials from the EC2 instance role; no keys are stored here.
aws ecr get-login-password --region "$AWS_REGION" \
    | docker login --username AWS --password-stdin "${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com"

docker pull "$IMAGE_URI"
# The image is local now, so drop the ECR login token instead of leaving it in /root/.docker/config.json.
docker logout "${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com"

# Replace a prior container if this script is deliberately rerun.
docker rm --force "$CONTAINER_NAME" >/dev/null 2>&1 || true

# The image includes the worker and Whisper model. The writable /tmp mount is used for
# downloaded input and encoded output; all other container files remain read-only.
docker run --detach \
    --name "$CONTAINER_NAME" \
    --restart unless-stopped \
    --read-only \
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=4g \
    --cap-drop ALL \
    --security-opt no-new-privileges \
    --pids-limit 256 \
    --log-driver json-file \
    --log-opt max-size=10m \
    --log-opt max-file=3 \
    --env "AWS_REGION=$AWS_REGION" \
    --env "S3_BUCKET=$S3_BUCKET" \
    --env "SQS_QUEUE_URL=$SQS_QUEUE_URL" \
    --env "SQS_RESULTS_URL=$SQS_RESULTS_URL" \
    "$IMAGE_URI"

docker ps --filter "name=^/${CONTAINER_NAME}$"
