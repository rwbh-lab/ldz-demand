#!/bin/sh
# Run the scheduled job with the newest released image, on a host with Docker (a NAS task, cron, ...).
#
#   LDZ_HOME=/path/to/ldz-demand sh deploy/docker/run_release.sh [job]      (job: daily, the default)
#
# 1. Asks Azure Pipelines for the newest release (python -m ldz_demand.release, run in the image already
#    here) and downloads it only if it is new. Needs $LDZ_HOME/azure.env: AZDO_ORG_URL, AZDO_PROJECT,
#    AZDO_PIPELINE_ID and AZDO_TOKEN (a token with Build: Read only). Only outgoing HTTPS.
# 2. Loads a new release into Docker (docker load); it is tagged ldz-demand:latest and ldz-demand:v<version>.
# 3. Runs the job, as the docker run form in docs/user_guide.md §5.4.
#
# If 1 or 2 fails (no network, Azure down, expired token), it logs a WARNING and runs the image already
# here: a failed release never costs a run. The job's own exit code is the script's.
#
# Settings (environment; defaults in brackets):
#   LDZ_HOME    folder with the archive and the settings files (required)
#   RAW_DIR     the raw archive [$LDZ_HOME/raw]
#   IMAGES_DIR  where release tarballs and release.json are kept [$LDZ_HOME/images]
#   AZURE_ENV   release settings file [$LDZ_HOME/azure.env]; without it, step 1 is skipped
#   ENV_FILES   settings files passed to the job, relative to LDZ_HOME, missing ones skipped
#               ["db.env cds.env publish.env"]
#   LDZ_IMAGE   the image to run [ldz-demand:latest]
set -u

JOB=${1:-daily}
: "${LDZ_HOME:?set LDZ_HOME to the folder with the archive and the settings files}"
RAW_DIR=${RAW_DIR:-$LDZ_HOME/raw}
IMAGES_DIR=${IMAGES_DIR:-$LDZ_HOME/images}
AZURE_ENV=${AZURE_ENV:-$LDZ_HOME/azure.env}
ENV_FILES=${ENV_FILES:-db.env cds.env publish.env}
IMAGE=${LDZ_IMAGE:-ldz-demand:latest}
TITLE_LABEL=org.opencontainers.image.title=ldz-demand

log() { echo "$(date -u '+%Y-%m-%d %H:%M:%S') run_release: $*"; }

# 1-2. the newest release, if there is one we haven't got
if [ -f "$AZURE_ENV" ]; then
    mkdir -p "$IMAGES_DIR"
    result=$(docker run --rm --env-file "$AZURE_ENV" -v "$IMAGES_DIR:/out" "$IMAGE" \
        ldz_demand.release fetch --out /out)
    status=$?
    last=$(printf '%s\n' "$result" | tail -n 1)
    case "$status:$last" in
        "0:LOAD "*)
            file=${last#LOAD }
            if docker load -i "$IMAGES_DIR/$file"; then
                log "loaded $file"
                docker image prune -f --filter "label=$TITLE_LABEL" > /dev/null  # the release it replaced
            else
                log "WARNING: docker load of $file failed; running the image already here"
            fi ;;
        "0:CURRENT")
            log "already on the newest release" ;;
        *)
            log "WARNING: could not fetch the newest release (exit $status); running the image already here" ;;
    esac
else
    log "no $AZURE_ENV, so no release check; running the image already here"
fi

# 3. the job
version=$(docker image inspect -f \
    '{{index .Config.Labels "org.opencontainers.image.version"}} {{index .Config.Labels "org.opencontainers.image.revision"}}' \
    "$IMAGE" 2>/dev/null)
log "running $IMAGE (${version:-version unknown}): $JOB"

set --
for f in $ENV_FILES; do
    [ -f "$LDZ_HOME/$f" ] && set -- "$@" --env-file "$LDZ_HOME/$f"
done
exec docker run --rm -v "$RAW_DIR:/data/raw" "$@" "$IMAGE" ldz_demand.jobs "$JOB"
