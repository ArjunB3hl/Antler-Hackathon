# Gatehouse API image. Migrations run before the server starts; see the CMD.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv/gatehouse

# Fixed uid. The compose file grants this user group access to the database secret.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin gatehouse

# Dependencies are installed before the application code, so code edits reuse this layer.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

USER 10001

EXPOSE 8080

CMD ["sh", "-ec", "python -m app.migrate && exec uvicorn app.main:app --host 0.0.0.0 --port 8080 --workers 4 --no-server-header --timeout-graceful-shutdown 5"]
