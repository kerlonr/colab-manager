FROM python:3.12-slim

WORKDIR /app

RUN apt-get update -qq \
    && apt-get install -y --no-install-recommends openssh-client curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt google-colab-cli keyrings.alt

COPY manager/ ./manager/
COPY presets.yaml ./presets.yaml

ENV PYTHONUNBUFFERED=1

EXPOSE 8090

CMD ["uvicorn", "manager.main:app", "--host", "0.0.0.0", "--port", "8090"]
