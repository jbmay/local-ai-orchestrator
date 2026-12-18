FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LOCAL_AI_DASHBOARD_MODE=hub \
    LOCAL_AI_DASHBOARD_HOST=0.0.0.0 \
    LOCAL_AI_DASHBOARD_PORT=8420 \
    LOCAL_AI_HUB_DB=/data/hub.db \
    PYTHONPATH=/opt/local-ai-orchestrator/src

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin localai \
    && mkdir -p /opt/local-ai-orchestrator/src /opt/local-ai-orchestrator/bin /data \
    && chown -R localai:localai /opt/local-ai-orchestrator /data

COPY src/*.py /opt/local-ai-orchestrator/src/
COPY bin/local-ai-dashboard /opt/local-ai-orchestrator/bin/local-ai-dashboard
RUN chmod 0755 /opt/local-ai-orchestrator/bin/local-ai-dashboard \
    && ln -s /opt/local-ai-orchestrator/bin/local-ai-dashboard /usr/local/bin/local-ai-dashboard

USER localai
VOLUME ["/data"]
EXPOSE 8420

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8420/healthz', timeout=3).read()"]

ENTRYPOINT ["local-ai-dashboard"]
