#!/usr/bin/env bash
# Deploy the Development SoundPush site from origin/dev on homeserver.
# Production has its own repo, image, quadlet and data directories and is
# never touched by this script.
set -euo pipefail
export PATH=/usr/local/bin:/usr/bin:/bin
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"

REPO="$HOME/soundpush-dev-deploy/soundpush"
IMAGE="localhost/soundpush-dev:dev"
LOG="$HOME/.cache/soundpush-dev-deploy.log"
LOCK="$HOME/.cache/soundpush-dev-deploy.lock"
HEALTH_URL="http://127.0.0.1:8889/health"
REF="${1:-origin/dev}"

log() { printf '%s %s\n' "$(date -Is)" "$*" | tee -a "$LOG"; }

exec 9>"$LOCK"
flock -n 9 || { log "deploy skipped: another Development deploy is running"; exit 0; }

[ -d "$REPO/.git" ] || { log "deploy failed: $REPO is not a git clone"; exit 1; }
cd "$REPO"
if [ -n "$(git status --porcelain)" ]; then
  log "deploy refused: $REPO has uncommitted changes"
  exit 1
fi

if ! git fetch --quiet origin '+refs/heads/*:refs/remotes/origin/*'; then
  log "deploy failed: git fetch"
  exit 1
fi
if ! commit=$(git rev-parse --verify "${REF}^{commit}" 2>/dev/null); then
  log "deploy failed: unknown ref $REF"
  exit 1
fi
previous=$(git rev-parse HEAD)
if [ "$previous" = "$commit" ] && podman image exists "$IMAGE"; then
  exit 0
fi

log "deploy start ref=$REF commit=$commit previous=$previous"
git checkout --quiet --detach "$commit"
if ! podman build -t "$IMAGE" "$REPO" >> "$LOG" 2>&1; then
  log "deploy failed: image build for $commit; restoring checkout $previous"
  git checkout --quiet --detach "$previous"
  exit 1
fi
digest=$(podman image inspect --format '{{.Digest}}' "$IMAGE" 2>/dev/null || true)
systemctl --user daemon-reload
systemctl --user restart soundpush-dev.service

if curl -fsS --max-time 5 "$HEALTH_URL" >/dev/null 2>&1; then
  log "deployed ref=$REF commit=$commit image=$IMAGE digest=${digest:-unknown} health=ok"
else
  log "deployed ref=$REF commit=$commit image=$IMAGE digest=${digest:-unknown} health=FAILED"
  exit 1
fi
