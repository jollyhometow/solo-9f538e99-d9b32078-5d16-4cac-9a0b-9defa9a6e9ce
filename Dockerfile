FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    NFS_EXPORT_DIR=/data/export \
    NFS_STATE_DIR=/data/state \
    NFS_SEED_DIR=/app/seed \
    NFS_HOST=0.0.0.0 \
    NFS_PORT=8000

WORKDIR /app

# 先装依赖，利用层缓存
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# 拷贝应用与四个样例文件
COPY app /app/app
COPY wsgi.py /app/wsgi.py
COPY seed /app/seed
COPY scripts /app/scripts
COPY docker/entrypoint.sh /usr/local/bin/nfs-drill-entrypoint.sh
RUN chmod +x /usr/local/bin/nfs-drill-entrypoint.sh \
    && mkdir -p /data/export /data/state

VOLUME ["/data"]
EXPOSE 8000

# 健康检查用标准库，不依赖额外工具
HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3).status==200 else 1)"

ENTRYPOINT ["/usr/local/bin/nfs-drill-entrypoint.sh"]
# 单 worker + 多线程：快照游标在进程内存中；多 worker 会导致快照互不共享。
CMD ["gunicorn", "-w", "1", "--threads", "4", "--worker-class", "gthread", \
     "-b", "0.0.0.0:8000", "--timeout", "60", "--access-logfile", "-", \
     "--error-logfile", "-", "wsgi:app"]
