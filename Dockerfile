FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY roboflow ./roboflow
COPY layouts ./layouts
COPY migrations ./migrations
COPY scripts ./scripts
EXPOSE 8000
# Apply database migrations (once each), then serve the API.
CMD ["sh", "-c", "python scripts/migrate.py && uvicorn roboflow.api:app --host 0.0.0.0 --port 8000"]
HEALTHCHECK --interval=10s --timeout=3s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/ready', timeout=2)"
