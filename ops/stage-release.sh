#!/bin/sh
# From repo root, with the scalable branch's staging stack already running:
# sh ops/stage-release.sh candidate-image:tag
# Only change the local staging tag. No database or production rollout.
set -eu
candidate=${1:?supply a separate, locally built candidate image tag}
stack="frontend/deploy/compose.yaml"
tag="asklytics-stage:latest"
test -f "$stack"
previous=$(docker image inspect "$tag" --format '{{.Id}}')
docker image inspect "$candidate" >/dev/null
origin="http://127.0.0.1:${STAGE_PORT:-8180}"
node ops/probe.mjs "$origin" 1
rollback() {
  echo "Restoring previous stage image" >&2
  docker image tag "$previous" "$tag"
  docker compose -f "$stack" up -d --force-recreate web1 web2 edge
}
trap 'rollback; exit 1' INT TERM
docker image tag "$candidate" "$tag"
if docker compose -f "$stack" up -d --force-recreate web1 web2 edge; then
  for delay in 2 4 8 16; do
    sleep "$delay"
    if node ops/probe.mjs "$origin" 4; then
      trap - INT TERM
      exit 0
    fi
  done
fi
trap - INT TERM
rollback
exit 1
