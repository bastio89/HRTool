#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then
  cat <<'EOF'
Usage: ./start-zweit.sh [--help|-h]

Starts the independent second HRTool Docker Compose project without Caddy.
On the first run, .env.zweit is created from .env.zweit.example and must
be edited before starting. Docker Compose environment variables exported in
the shell take precedence over values in .env.zweit.
EOF
  exit 0
fi

if [ "$#" -ne 0 ]; then
  echo "Fehler: Unbekanntes Argument: $1" >&2
  exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "Fehler: Docker ist nicht installiert oder nicht im PATH." >&2
  exit 1
fi
if ! docker info >/dev/null 2>&1; then
  echo "Fehler: Docker-Daemon ist nicht erreichbar. Starte Docker Desktop." >&2
  exit 1
fi
if ! docker compose version >/dev/null 2>&1; then
  echo "Fehler: Docker Compose v2 ist nicht verfügbar." >&2
  exit 1
fi

if [ ! -f .env.zweit ]; then
  cp .env.zweit.example .env.zweit
  echo "Eine .env.zweit wurde angelegt. Bitte die Platzhalter ersetzen und das Skript erneut starten." >&2
  exit 1
fi

if grep -Eq 'bitte-durch|your_.*_password|change-me' .env.zweit; then
  echo "Fehler: Bitte zuerst die Platzhalter in .env.zweit durch sichere Werte ersetzen." >&2
  exit 1
fi

if [ -z "${FRONTEND_APP_VERSION:-}" ]; then
  git_branch="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
  git_count="$(git rev-list --count HEAD 2>/dev/null || true)"
  if [ -n "$git_branch" ] && [ -n "$git_count" ]; then
    FRONTEND_APP_VERSION="${git_branch//[^a-zA-Z0-9._-]/-}-${git_count}"
    export FRONTEND_APP_VERSION
  fi
fi

if [ -z "${FRONTEND_APP_REVISION:-}" ]; then
  FRONTEND_APP_REVISION="$(git rev-parse --short HEAD 2>/dev/null || true)"
  export FRONTEND_APP_REVISION
fi

compose=(docker compose -p hrtool-zweit --env-file .env.zweit
  -f docker-compose.yml -f docker-compose.zweit.yml)

"${compose[@]}" config --quiet
"${compose[@]}" up -d --build postgres backend pgadmin frontend neo4j graphrag

published_url() {
  local published
  published="$("${compose[@]}" port "$1" "$2")"
  printf '%s\n' "$published" | sed -n '1{s/^.*:/http:\/\/localhost:/;p;}'
}

echo
echo "Zweite HRTool-Instanz:"
echo "  Frontend:    $(published_url frontend 80)/"
echo "  Backend API: $(published_url backend 3001)/api"
echo "  Swagger:     $(published_url backend 3001)/api/docs"
echo "  GraphRAG:    $(published_url graphrag 8000)/"
echo
"${compose[@]}" ps
