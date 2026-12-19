# ResultHub result pipeline — the Pipeline API (`python -m resultpipe serve`) for the admin
# dashboard, with scheduled portal polling. See deploy/DOCKER.md; run via ../docker-compose.yml.
FROM python:3.14-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app/pipeline

# runtime deps only (tests / in-memory mongo stay out of the image)
COPY requirements.txt .
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
 && grep -vE '^(pytest|pymongo_inmemory|httpx2)' requirements.txt > /tmp/req.txt \
 && pip install -r /tmp/req.txt \
 && python -m playwright install --with-deps chromium-headless-shell \
 && rm -rf /var/lib/apt/lists/* /tmp/req.txt

COPY resultpipe ./resultpipe
COPY tools ./tools

RUN useradd --create-home --uid 1000 pipeline \
 && mkdir -p data/inbox/dtu data/logs data/raw \
 && chown -R pipeline:pipeline /app/pipeline/data
USER pipeline

# 0.0.0.0 inside the container only; compose publishes it on the host's 127.0.0.1.
ENV PIPELINE_BIND_ANY=1
EXPOSE 8787
VOLUME ["/app/pipeline/data"]

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/api/health', timeout=4)" || exit 1

CMD ["python", "-m", "resultpipe", "serve", "--host", "0.0.0.0", "--port", "8787"]
