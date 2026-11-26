FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg nodejs npm chromium && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV DATA_DIR=/data PYTHONPATH=/app
VOLUME /data
EXPOSE 8000
CMD ["python", "-m", "app.cli", "serve", "--host", "0.0.0.0"]
