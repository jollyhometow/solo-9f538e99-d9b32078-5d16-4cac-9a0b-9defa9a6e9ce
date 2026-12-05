"""本地直接运行入口：python wsgi.py（容器内用 gunicorn wsgi:app）。"""

import os

from app import create_app

app = create_app()


if __name__ == "__main__":
    host = os.environ.get("NFS_HOST", "127.0.0.1")
    port = int(os.environ.get("NFS_PORT", "8000"))
    # 单进程 + 多线程：游标快照保存在进程内存中，切勿用 reloader/多 worker。
    app.run(host=host, port=port, threaded=True, use_reloader=False)
