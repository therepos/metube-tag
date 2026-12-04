FROM python:3.13-slim

WORKDIR /app

# fpcalc (Chromaprint) computes audio fingerprints for AcoustID lookups.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libchromaprint-tools \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir aiohttp watchfiles mutagen zhconv

COPY app/ ./
COPY static/ /static/

EXPOSE 3010

CMD ["python", "server.py"]