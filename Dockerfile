ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install -r requirements.txt \
    && python -m pip check \
    && groupadd --gid 10001 muse \
    && useradd --uid 10001 --gid muse --home-dir /app muse
COPY app ./app
COPY static ./static
COPY migrations ./migrations
COPY scripts ./scripts
COPY alembic.ini ./
RUN mkdir -p /app/data && chown muse:muse /app/data
USER muse
EXPOSE 8090
HEALTHCHECK --interval=20s --timeout=15s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/readyz', timeout=12)"
CMD ["python", "-m", "app.main"]
