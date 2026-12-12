FROM mcr.microsoft.com/playwright/python:v1.54.0-noble

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8100 \
    KITEFIN_STORAGE_DIR=/data/kitefin

WORKDIR /app

COPY pyproject.toml README.md ./
COPY kitefin ./kitefin

RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir "playwright==1.54.0" ".[server,openai]" && \
    mkdir -p /data/kitefin

EXPOSE 8100

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\", \"8100\")}/health')"

CMD ["sh", "-c", "python -m kitefin serve --host 0.0.0.0 --port ${PORT:-8100}"]
