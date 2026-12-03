FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app.py ocr.py export_xlsx.py ./
COPY static ./static
RUN python -m py_compile app.py ocr.py export_xlsx.py \
 && useradd --uid 1000 --create-home app \
 && mkdir -p /app/data && chown app:app /app/data

USER app
EXPOSE 8000
VOLUME ["/app/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)"
CMD ["python", "app.py"]
