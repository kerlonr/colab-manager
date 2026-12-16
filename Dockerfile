FROM python:3.12-slim-bookworm

WORKDIR /app

RUN apt-get update -qq \
    && apt-get install -y --no-install-recommends openssh-client curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir google-colab-cli keyrings.alt

COPY pyproject.toml README.md presets.yaml ./
COPY app/ ./app/

RUN pip install --no-cache-dir .

ENV PYTHONUNBUFFERED=1

EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8090/healthz || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8090"]
