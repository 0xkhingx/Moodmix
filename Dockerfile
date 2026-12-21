# Production backend image (FastAPI in api.py). Hosts that build the root
# Dockerfile (Beep, PXXL) get the API. Old Streamlit app: Dockerfile.streamlit.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    MALLOC_ARENA_MAX=2

RUN apt-get update && apt-get install -y --no-install-recommends \
    libsndfile1 \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements-api.txt .
RUN pip install --upgrade pip setuptools wheel && pip install -r requirements-api.txt

COPY scripts/ ./scripts/
RUN python scripts/fetch_models.py

COPY api.py ./
COPY src/ ./src/
COPY config/ ./config/
COPY models/ ./models/
# Fail the build (not the boot) if a Git LFS pointer slipped in instead of a model.
RUN ! grep -rl "git-lfs.github.com/spec" models/

# PXXL injects $PORT and routes to it; default to 8000 for local runs.
EXPOSE 8000

CMD ["sh", "-c", "uvicorn api:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --proxy-headers --forwarded-allow-ips=* --timeout-keep-alive 5"]
