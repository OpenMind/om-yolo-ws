# Dockerfile for YOLO WS Worker
FROM python:3.10-slim

WORKDIR /app

# System deps if needed for Pillow (minimal)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy client + worker
COPY yolo_ws_client.py yolo_ws_client.py
COPY yolo_ws_worker.py yolo_ws_worker.py

ENV PYTHONUNBUFFERED=1 \
    YOLO_WS_PATH=/api/core/pi

ENTRYPOINT ["python", "yolo_ws_worker.py"]
