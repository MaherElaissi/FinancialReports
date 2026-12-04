# For the later move to GCP (Cloud Run Job + Cloud Scheduler). Not needed for local runs.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && playwright install --with-deps chromium
COPY . .
ENV PYTHONPATH=/app/src
ENTRYPOINT ["python", "-m", "e2v.pipeline", "run"]
