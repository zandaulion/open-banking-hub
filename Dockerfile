# Bank Hub: one image for the app, the scheduled sync and the CLI.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    BANKHUB_DATA_DIR=/data BANKHUB_BIND=0.0.0.0 TZ=Europe/Bucharest

# poppler-utils: pdftotext, to read credit card statements.
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils && rm -rf /var/lib/apt/lists/* && \
    pip install --no-cache-dir uv && useradd --create-home --uid 10001 bankhub && \
    mkdir -p /data && chown bankhub:bankhub /data
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
# The locked versions (uv.lock), then the app itself without resolving anything again.
RUN uv export --frozen --no-dev --no-emit-project -o /tmp/requirements.txt && \
    uv pip install --system --no-cache -r /tmp/requirements.txt && \
    uv pip install --system --no-cache --no-deps . && rm -rf /root/.cache /tmp/requirements.txt

USER bankhub
VOLUME /data
EXPOSE 8041
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8041/')" || exit 1
CMD ["bankhub", "web"]
