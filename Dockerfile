FROM python:3.12-slim

WORKDIR /app

# System deps for psycopg2 wheels + audio handling
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Audio directory — Railway volume mounts here so files survive redeploys
RUN mkdir -p static/audio

EXPOSE 8000

# Honor Railway's $PORT env var
CMD sh -c "uvicorn api.main:app --host 0.0.0.0 --port ${PORT:-8000}"
