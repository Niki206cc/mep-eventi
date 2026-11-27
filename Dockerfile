FROM python:3.12-slim

# MALLOC_*: meno "arene" di memoria per thread e restituzione più rapida della RAM
# libera al sistema; riduce molto la memoria trattenuta da Python con immagini e PDF
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Europe/Rome \
    DATA_DIR=/data \
    MALLOC_ARENA_MAX=2 \
    MALLOC_TRIM_THRESHOLD_=65536

RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY config ./config

EXPOSE 8080
VOLUME ["/data"]
CMD ["python", "-m", "app.main"]
