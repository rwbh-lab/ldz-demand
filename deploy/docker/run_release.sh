#!/bin/sh
# Run the scheduled job with the newest released image, on a host with Docker (a NAS task, cron, ...).
#
#   LDZ_HOME=/path/to/ldz-demand sh deploy/docker/run_release.sh [job]      (job: daily, the default)
#
# 1. Pulls the newest release from the GitHub Container Registry (docker pull; only outgoing HTTPS, no
#    login: the package is public). Docker downloads only the layers that changed.
# 2. Runs the job, as the docker run form in docs/user_guide.md §5.4, and logs which version it is.
#
# If the pull fails (no network, registry down), it logs a WARNING and runs the image already here: a
# failed release never costs a run. The job's own exit code is the script's.
#
# Settings (environment; defaults in brackets):
#   LDZ_HOME    folder with the archive and the settings files (required)
#   RAW_DIR     the raw archive [$LDZ_HOME/raw]
#   ENV_FILES   settings files passed to the job, relative to LDZ_HOME, missing ones skipped
#               ["db.env cds.env publish.env"]
#   LDZ_IMAGE   the image to run [ghcr.io/rwbh-lab/ldz-demand:latest]; a version tag (…:0.2.0) pins a
#               release, which is also how to roll back
#   LDZ_PULL    0 to skip the pull and run the image already here [1]
set -u

JOB=${1:-daily}
: "${LDZ_HOME:?set LDZ_HOME to the folder with the archive and the settings files}"
RAW_DIR=${RAW_DIR:-$LDZ_HOME/raw}
ENV_FILES=${ENV_FILES:-db.env cds.env publish.env}
IMAGE=${LDZ_IMAGE:-ghcr.io/rwbh-lab/ldz-demand:latest}
PULL=${LDZ_PULL:-1}
TITLE_LABEL=org.opencontainers.image.title=ldz-demand

log() { echo "$(date -u '+%Y-%m-%d %H:%M:%S') run_release: $*"; }

# 1. the newest release
if [ "$PULL" = 1 ]; then
    if docker pull -q "$IMAGE" > /dev/null; then
        docker image prune -f --filter "label=$TITLE_LABEL" > /dev/null  # the release it replaced, now untagged
    else
        log "WARNING: could not pull $IMAGE; running the image already here"
    fi
fi

# 2. the job
version=$(docker image inspect -f \
    '{{index .Config.Labels "org.opencontainers.image.version"}} {{index .Config.Labels "org.opencontainers.image.revision"}}' \
    "$IMAGE" 2>/dev/null)
log "running $IMAGE (${version:-version unknown}): $JOB"

set --
for f in $ENV_FILES; do
    [ -f "$LDZ_HOME/$f" ] && set -- "$@" --env-file "$LDZ_HOME/$f"
done
exec docker run --rm -v "$RAW_DIR:/data/raw" "$@" "$IMAGE" ldz_demand.jobs "$JOB"
