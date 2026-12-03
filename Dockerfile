FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY templates ./templates

ENV DB_PATH=/app/data/archive.db \
    RETENTION_DAYS=30 \
    PORT=8000

EXPOSE 8000
VOLUME ["/app/data"]

CMD ["python", "app.py"]
