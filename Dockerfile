FROM python:3.13-slim-bookworm AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Europe/Istanbul

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 --shell /usr/sbin/nologin appuser \
    && pip install --upgrade pip "setuptools>=84.2.1,<86"


FROM base AS api

COPY requirements-api.txt .
RUN pip install -r requirements-api.txt

COPY src/ ./src/

RUN chown -R appuser:appuser /app

USER appuser

CMD ["uvicorn", "src.api:app", "--host", "0.0.0.0", "--port", "8000"]


FROM base AS bot

RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    tesseract-ocr-tur \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY src/ ./src/

RUN mkdir -p /app/downloads && chown -R appuser:appuser /app

USER appuser

CMD ["python", "-m", "src.main"]
