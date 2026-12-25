web: python manage.py collectstatic --noinput && python manage.py migrate --noinput && gunicorn core_project.wsgi:application --bind 0.0.0.0:${PORT:-8000} --workers 2 --timeout 120
