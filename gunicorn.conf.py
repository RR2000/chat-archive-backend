# One worker with threads. Port 8080: the public API (swag in front). Port 8081: the ingest of the device container
# (never published: only the overlay network of the stack reaches it).
bind = ["0.0.0.0:8080", "0.0.0.0:8081"]
workers = 1
threads = 8
worker_class = "gthread"
# history sync batches can be large
timeout = 120
graceful_timeout = 20
# no access log: the audit line of the app replaces it (the URLs can hold search words)
accesslog = None
errorlog = "-"
loglevel = "info"
worker_tmp_dir = "/dev/shm"  # noqa: S108 - in memory, the file system is read-only
