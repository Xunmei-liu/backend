#!/bin/sh
set -eu

: "${DATABASE_URL:?Set DATABASE_URL}"
: "${SUPABASE_URL:?Set SUPABASE_URL}"
: "${CORS_ORIGINS:?Set CORS_ORIGINS}"
: "${GOOGLE_CREDENTIALS:?Set GOOGLE_CREDENTIALS}"

case "${AI_PROVIDER:-}" in
  openrouter) : "${ACCESSFLOW_OPENROUTER_API_KEY:?Set ACCESSFLOW_OPENROUTER_API_KEY}" ;;
  gemini) : "${GEMINI_API_KEY:?Set GEMINI_API_KEY}" ;;
  "")
    if [ -z "${ACCESSFLOW_OPENROUTER_API_KEY:-}" ]; then
      : "${GEMINI_API_KEY:?Set credentials for an AI provider}"
    fi
    ;;
  *) echo "Unsupported AI_PROVIDER." >&2; exit 1 ;;
esac

if [ "${AUTH_MODE:-}" = "dev" ]; then
  echo "Development auth cannot be used on Render." >&2
  exit 1
fi

case "$DATABASE_URL" in
  postgres://*|postgresql://*) ;;
  *) echo "Use PostgreSQL; Render Free does not preserve SQLite files." >&2; exit 1 ;;
esac

export SUPABASE_JWT_ISSUER="${SUPABASE_URL%/}/auth/v1"
python -m flask --app backend.app_factory:create_app db upgrade
exec gunicorn backend.wsgi:app --bind "0.0.0.0:${PORT:-10000}" --workers 1 --threads 4 --timeout 600
