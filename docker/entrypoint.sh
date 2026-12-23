#!/usr/bin/env bash
set -e

skip_startup=false
case "${RUN_STARTUP_TASKS:-true}" in
  false|0|no|FALSE|NO)
    skip_startup=true
    ;;
esac

if [ "$1" = "celery" ] || [[ "$*" == *"celery "* ]]; then
  skip_startup=true
fi

if [ "$skip_startup" = false ]; then
  echo "Running database migrations..."
  python manage.py migrate --noinput

  echo "Collecting static files..."
  python manage.py collectstatic --noinput

  echo "Seeding initial system data..."
  python manage.py seed_db
fi

exec "$@"
