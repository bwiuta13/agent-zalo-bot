FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ARG APP_UID=10001
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir . \
    && useradd --uid "$APP_UID" --create-home app \
    && mkdir -p /app/data && chown app /app/data
USER app
ENV HOST=0.0.0.0 PORT=8790 DB_PATH=/app/data/zalo_agent.db
EXPOSE 8790
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8790/health')"
CMD ["python", "-m", "zalo_agent"]
