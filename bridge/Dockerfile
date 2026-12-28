FROM python:3.11-slim

WORKDIR /app
RUN pip install --no-cache-dir "aiohttp>=3.9,<4" "paramiko>=3.4,<5"

COPY bridge.py .

EXPOSE 7199
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:7199/bridge/health', timeout=4)"

CMD ["python", "-u", "bridge.py"]
