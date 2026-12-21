FROM python:3.13-slim
RUN pip install --no-cache-dir aiohttp==3.14.5
WORKDIR /app
COPY bridge.py ./
COPY web ./web
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EXPOSE 4007 8099
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8099/healthz', timeout=4).status == 200 else 1)"
CMD ["python", "bridge.py"]
