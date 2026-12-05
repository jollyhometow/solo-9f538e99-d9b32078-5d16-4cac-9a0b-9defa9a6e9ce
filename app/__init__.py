"""Flask 应用工厂：NFSv3 READDIRPLUS 本地演练台。"""

from __future__ import annotations

import os
from pathlib import Path

from flask import Flask

from .nfs_sim import NfsSim

REPO_ROOT = Path(__file__).resolve().parent.parent


def create_app() -> Flask:
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).resolve().parent / "templates"),
        static_folder=str(Path(__file__).resolve().parent / "static"),
    )
    app.config["JSON_AS_ASCII"] = False

    export_dir = os.environ.get("NFS_EXPORT_DIR", str(REPO_ROOT / ".runtime" / "export"))
    state_dir = os.environ.get("NFS_STATE_DIR", str(REPO_ROOT / ".runtime" / "state"))
    seed_dir = os.environ.get("NFS_SEED_DIR", str(REPO_ROOT / "seed"))

    app.config["NFS_SIM"] = NfsSim(
        export_dir=export_dir,
        state_dir=state_dir,
        seed_dir=seed_dir,
        default_policy=os.environ.get("NFS_SCAN_POLICY", "strict"),
        page_size=int(os.environ.get("NFS_PAGE_SIZE", "2")),
    )

    from . import server  # noqa: E402  (延迟导入，避免循环)

    server.register_routes(app)
    return app
