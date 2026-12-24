#!/usr/bin/env bash
# Manual Production deploy for SoundPush on homeserver.
#
# Usage:
#   soundpush-deploy.sh <git-ref-or-tag>       # build and deploy a commit/tag
#   soundpush-deploy.sh <image@sha256:digest>  # pull and deploy an image digest
#
# From systemd, put the desired ref in ~/.config/soundpush-deploy.env as
# SOUNDPUSH_DEPLOY_REF=... and run:
#   systemctl --user start soundpush-deploy.service
#
# The script never follows origin/main on its own and never relies on the
# mutable :latest tag. It records the requested ref, resolved commit, image
# digest and /health result in the deploy log and state file.
set -euo pipefail
export PATH=/usr/local/bin:/usr/bin:/bin
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"

REPO="$HOME/soundpush-deploy"
QUADLET="$HOME/.config/containers/systemd/soundpush.container"
LOG="$HOME/.cache/soundpush-deploy.log"
STATE="$HOME/.cache/soundpush-deployed"
LOCK="$HOME/.cache/soundpush-deploy.lock"
HEALTH_URL="http://127.0.0.1:8888/health"
TARGET="${1:-${SOUNDPUSH_DEPLOY_REF:-}}"

log() { printf '%s %s\n' "$(date -Is)" "$*" | tee -a "$LOG"; }

exec 9>"$LOCK"
flock -n 9 || { log "deploy refused: another Production deploy is running"; exit 1; }

if [ -z "${TARGET//[[:space:]]/}" ]; then
  log "deploy refused: set SOUNDPUSH_DEPLOY_REF or pass a git ref/tag or image@sha256:digest"
  exit 2
fi

wait_health() {
  local attempt
  for attempt in $(seq 1 30); do
    if curl -fsS --max-time 3 "$HEALTH_URL" >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  return 1
}

update_quadlet_image() {
  local image="$1"
  sed -i -E "s|^Image=.*|Image=$image|" "$QUADLET"
}

systemd_apply() {
  local old_image="$1" old_commit="$2" git_mode="$3"
  update_quadlet_image "$old_image"
  if [ "$git_mode" = 1 ]; then
    git -C "$REPO" checkout --quiet --detach "$old_commit"
  fi
  systemctl --user daemon-reload
  systemctl --user restart soundpush.service
  if wait_health; then
    log "rollback complete; old image=$old_image old_commit=$old_commit health=ok"
  else
    log "rollback FAILED health check; manual intervention required"
  fi
}

old_image=$(sed -n 's/^Image=//p' "$QUADLET" | head -n1)
[ -n "$old_image" ] || { log "deploy refused: Image= not found in $QUADLET"; exit 1; }
old_commit=$(git -C "$REPO" rev-parse HEAD)

git_mode=1
if [[ "$TARGET" == *@sha256:* ]]; then
  git_mode=0
  image_ref="$TARGET"
  commit="image:$TARGET"
  log "deploy start mode=image ref=$TARGET"
  if ! podman pull "$image_ref" >> "$LOG" 2>&1; then
    log "deploy failed: podman pull $image_ref"
    exit 1
  fi
else
  if [ -n "$(git -C "$REPO" status --porcelain)" ]; then
    log "deploy refused: $REPO has uncommitted changes"
    exit 1
  fi
  log "deploy start mode=git ref=$TARGET old_commit=$old_commit old_image=$old_image"
  if ! git -C "$REPO" fetch --quiet --tags origin '+refs/heads/*:refs/remotes/origin/*'; then
    log "deploy failed: git fetch"
    exit 1
  fi
  if ! commit=$(git -C "$REPO" rev-parse --verify "${TARGET}^{commit}" 2>/dev/null); then
    log "deploy failed: unknown git ref $TARGET"
    exit 1
  fi
  image_ref="localhost/soundpush:prod-${commit:0:12}"
  if ! git -C "$REPO" checkout --quiet --detach "$commit"; then
    log "deploy failed: checkout $commit"
    exit 1
  fi
  if ! podman build -t "$image_ref" "$REPO" >> "$LOG" 2>&1; then
    log "deploy failed: image build for $commit; restoring checkout $old_commit"
    git -C "$REPO" checkout --quiet --detach "$old_commit"
    exit 1
  fi
fi

digest=$(podman image inspect --format '{{.Digest}}' "$image_ref" 2>/dev/null || true)
log "image ready ref=$TARGET commit=$commit image=$image_ref digest=${digest:-unknown}"
update_quadlet_image "$image_ref"
systemctl --user daemon-reload
systemctl --user restart soundpush.service

if wait_health; then
  deployed_at=$(date -Is)
  {
    printf 'deployed_ref=%s\n' "$TARGET"
    printf 'commit=%s\n' "$commit"
    printf 'image=%s\n' "$image_ref"
    printf 'digest=%s\n' "${digest:-unknown}"
    printf 'deployed_at=%s\n' "$deployed_at"
    printf 'health=ok\n'
  } > "$STATE"
  log "deployed ref=$TARGET commit=$commit image=$image_ref digest=${digest:-unknown} health=ok"
else
  log "health check failed after deploy; rolling back to image=$old_image commit=$old_commit"
  systemd_apply "$old_image" "$old_commit" "$git_mode"
  exit 1
fi
