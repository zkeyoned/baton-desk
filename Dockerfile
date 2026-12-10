FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    MAILBOX_HOST=0.0.0.0 \
    MAILBOX_PORT=8805 \
    MAILBOX_DB=/data/mailbox.sqlite3

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py schema.sql dashboard.html flow.html seed_demo.py ./

VOLUME ["/data"]
EXPOSE 8805

HEALTHCHECK --interval=30s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8805/healthz')"

CMD ["python", "server.py"]
