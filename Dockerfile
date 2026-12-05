# Gatehouse API image. The default command serves the API; the compose file runs the same image
# once as `migrate` (python -m app.migrate) before the API starts.
# app.serve starts uvicorn (4 workers) with the logging configuration from app.logging_setup.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv/gatehouse

# Fixed uid. /run/gatehouse-app is the mount point of the runtime-secret volume: a new named volume
# copies this directory's owner and mode, so the migrator (uid 10001) can write the runtime password
# file there and the API (same uid) can read it; nobody else can.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin gatehouse \
    && install -d -o 10001 -g 10001 -m 0700 /run/gatehouse-app

# Dependencies are installed before the application code, so code edits reuse this layer.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

USER 10001

EXPOSE 8080

CMD ["python", "-m", "app.serve"]
