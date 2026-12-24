FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    GARMIN_SYNC_SECRETS=/config GARMIN_SYNC_DATA=/data GARMIN_SYNC_HOST=0.0.0.0
RUN useradd --uid 1000 --create-home app && install -d -o app -g app -m 700 /config /data
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY garmin_sync ./garmin_sync
RUN pip install .
USER app
VOLUME ["/config", "/data"]
EXPOSE 8798
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import urllib.request,os; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('GARMIN_SYNC_PORT','8798'), timeout=4)"
# init is idempotent: it creates the approval password in /config on first start only
CMD ["sh", "-c", "garmin-sync init && exec garmin-sync serve"]
