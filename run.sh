#!/usr/bin/env bash
set -euo pipefail

IMAGE_NAME="tg"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="$SCRIPT_DIR/.env"
BUILD=false
PURGE=false
FOREGROUND=false

for arg in "$@"; do
  case "$arg" in
    build) BUILD=true ;;
    purge) PURGE=true ;;
    foreground) FOREGROUND=true ;;
    *) echo "Usage: $0 [build] [purge] [foreground]" >&2; exit 2 ;;
  esac
done

if ! command -v docker >/dev/null 2>&1; then
  echo "Docker is required but was not found in PATH." >&2
  exit 1
fi

if [[ ! -f "$ENV_FILE" ]]; then
  echo "Missing $ENV_FILE. Create it from .env.example and fill in your settings." >&2
  exit 1
fi

if [[ "$BUILD" == true ]]; then
  BUILD_TAG="$(date -u +%Y%m%d%H%M%S)"
  docker build -t "$IMAGE_NAME:$BUILD_TAG" -t "$IMAGE_NAME:latest" "$SCRIPT_DIR"
fi

if [[ "$PURGE" == true ]]; then
  while IFS= read -r image_tag; do
    [[ -z "$image_tag" || "$image_tag" == "$IMAGE_NAME:latest" ]] && continue
    docker image rm "$image_tag"
  done < <(docker image ls "$IMAGE_NAME" --format '{{.Repository}}:{{.Tag}}' | sort -u)
fi

if ! docker image inspect "$IMAGE_NAME:latest" >/dev/null 2>&1; then
  echo "No $IMAGE_NAME:latest image exists. Run '$0 build' first." >&2
  exit 1
fi

CONTAINER_NAME="tg-$(date -u +%Y%m%d%H%M%S)"
SESSION_NAME="$(sed -n 's/^TELEGRAM_SESSION_NAME=//p' "$ENV_FILE" | tail -n 1)"
SESSION_NAME="${SESSION_NAME%\"}"
SESSION_NAME="${SESSION_NAME#\"}"
SESSION_NAME="${SESSION_NAME%\'}"
SESSION_NAME="${SESSION_NAME#\'}"
[[ -n "$SESSION_NAME" ]] || SESSION_NAME="job_opportunities_session"

RUN_ARGS=(--name "$CONTAINER_NAME" --env-file "$ENV_FILE" -e TELEGRAM_SESSION_DIR=/data -e FOLLOWER_DB_PATH=/state/follower_state.sqlite3 -v tg-state:/state)
LOCAL_SESSION="$SCRIPT_DIR/$SESSION_NAME.session"
if [[ "$SESSION_NAME" != */* && -f "$LOCAL_SESSION" ]]; then
  RUN_ARGS+=(-v "$LOCAL_SESSION:/data/$SESSION_NAME.session")
  echo "Using existing Telegram session: $LOCAL_SESSION"
else
  RUN_ARGS+=(-v tg-session:/data)
  echo "No project-local Telegram session file found; using Docker volume tg-session."
fi

if [[ "$FOREGROUND" == true ]]; then
  docker run -it "${RUN_ARGS[@]}" "$IMAGE_NAME:latest"
else
  CONTAINER_ID="$(docker run -d "${RUN_ARGS[@]}" "$IMAGE_NAME:latest")"
  echo "Started container $CONTAINER_NAME ($CONTAINER_ID)."
  echo "Follow logs: docker logs -f $CONTAINER_NAME"
fi
