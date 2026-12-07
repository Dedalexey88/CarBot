FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app
COPY requirements.txt ./

# The Playwright driver needs libatomic.so.1 even before it can install Chromium.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends libatomic1 tzdata \
    && python -m pip install --no-cache-dir -r requirements.txt \
    && python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --user-group --uid 10001 carbot \
    && chown carbot:carbot /app
COPY --chown=carbot:carbot main.py vzp_stats.py vzp_recruitment.py cars_data.json ./
COPY --chown=carbot:carbot foto/ ./foto/
COPY --chown=carbot:carbot graffiti/ ./graffiti/
COPY --chown=carbot:carbot vzp_maps/ ./vzp_maps/

USER carbot
CMD ["python", "main.py"]
