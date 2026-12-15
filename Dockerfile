FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# ffmpeg for recording; Xvfb for the headed browser Turnstile needs
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       ffmpeg curl ca-certificates xvfb xauth \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt \
    && patchright install --with-deps chromium

COPY recorder/ ./recorder/
COPY config.example.yaml ./config.yaml

EXPOSE 8787
VOLUME ["/recordings"]

# default: proxy + auto-scheduler
CMD ["python", "-m", "recorder.cli", "daemon"]
