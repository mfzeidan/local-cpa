FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    LOCAL_CPA_HOME=/data

WORKDIR /app

COPY pyproject.toml LICENSE NOTICE README.md ./
COPY src ./src

RUN useradd --create-home --shell /usr/sbin/nologin localcpa \
    && mkdir -p /data \
    && chmod 700 /data \
    && chown -R localcpa:localcpa /app /data

USER localcpa

ENTRYPOINT ["python", "-m", "local_cpa", "mcp"]
CMD ["--profile", "full"]
