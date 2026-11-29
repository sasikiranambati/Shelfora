# Stage 1: Install Node OCR runtime dependencies (tesseract.js + offline @tesseract.js-data/eng)
FROM node:22-bookworm-slim AS node-ocr
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts

# Stage 2: Production Python FastAPI backend + Node 22 binary for OCR worker
FROM python:3.12-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MALLOC_ARENA_MAX=2 \
    OMP_THREAD_LIMIT=1 \
    OPENBLAS_NUM_THREADS=1 \
    OPENCV_FOR_THREADS_NUM=1

# Minimal native libraries needed by OpenCV / pypdfium2 / HEIC decoding
RUN apt-get update \
    && apt-get install -y --no-install-recommends libglib2.0-0 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Copy Node 22 binary and tesseract.js + eng traineddata from Stage 1
COPY --from=node-ocr /usr/local/bin/node /usr/local/bin/node

WORKDIR /app
COPY package.json ./
COPY --from=node-ocr /app/node_modules /app/node_modules

# Install Python backend dependencies (includes psycopg[binary] and pi-heif)
COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --upgrade pip && pip install -r /app/backend/requirements.txt

# Copy backend source
COPY backend /app/backend

ENV PYTHONPATH=/app/backend \
    OCR_LANG_PATH=/app/node_modules/@tesseract.js-data/eng/4.0.0_best_int

WORKDIR /app/backend
EXPOSE 8000

# Apply idempotent Alembic schema migrations before replacing PID 1 with uvicorn for clean SIGTERM handling
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
