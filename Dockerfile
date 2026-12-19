# chat-archive backend: one Python process (gunicorn). Port 8080: public read-only API (swag in front). Port 8081:
# ingest for the device container (never published). The importer runs in the same image:
#   python -m chat_archive.importer /import/default
FROM python:3.13.18-slim-trixie
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-compile -r requirements.txt && useradd --system --uid 10001 --no-create-home app
COPY chat_archive ./chat_archive
COPY gunicorn.conf.py .
USER 10001
EXPOSE 8080 8081
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=4).status==200 else 1)"
CMD ["gunicorn", "-c", "gunicorn.conf.py", "chat_archive.wsgi:app"]
