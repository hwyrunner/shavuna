# Shavuna — single-service image.
# Runtime matches CI / ruff.toml: Python 3.12.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first, so this layer is cached unless requirements change.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Application code (see .dockerignore / .gitignore for what stays out).
COPY main.py consent.py data_admin.py ./

EXPOSE 8000

# The service exposes GET /health (see main.py).
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')" || exit 1

# Same entry point as the manual quickstart: uvicorn main:app.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
