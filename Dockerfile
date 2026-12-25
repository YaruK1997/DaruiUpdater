FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd --system darui \
    && useradd --system --gid darui --create-home --home-dir /home/darui darui

WORKDIR /app

COPY pyproject.toml ./
COPY src/ ./src/
COPY config/ ./config/
COPY templates/ ./templates/

RUN pip install --no-cache-dir . \
    && mkdir -p /app/.runtime /app/media_inbox \
    && chown -R darui:darui /app

USER darui

EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2); raise SystemExit(0 if r.status == 200 else 1)"

CMD ["darui", "health-serve", "--host", "0.0.0.0", "--port", "8080"]
