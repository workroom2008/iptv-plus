FROM python:3.12-slim

WORKDIR /app
COPY app.py ./
COPY static ./static

RUN useradd -m app && mkdir -p /data && chown -R app:app /app /data
USER app

ARG APP_VERSION=1.0.0
ENV APP_VERSION=$APP_VERSION PORT=8080 DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=4)"

CMD ["python3", "app.py"]
