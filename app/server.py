"""HTTP 路由：把 NFSv3 过程语义暴露为 JSON API，并提供演练网页。"""

from __future__ import annotations

from flask import Flask, jsonify, render_template, request

from .nfs_sim import NfsError, SimHttpError


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def register_routes(app: Flask) -> None:
    sim: NfsSim = app.config["NFS_SIM"]

    # ------------------------------------------------------------------ page
    @app.get("/")
    def index():
        return render_template("index.html", config_json=sim.public_config())

    # ------------------------------------------------------------------ meta
    @app.get("/api/health")
    def health():
        return jsonify(
            {
                "ok": True,
                "service": "nfs-readdirplus-drill",
                "export_dir": str(sim.export_dir),
                "dir_version": sim.dir_version,
            }
        )

    @app.get("/api/config")
    def api_config():
        return jsonify({"ok": True, **sim.public_config()})

    @app.get("/api/state")
    def api_state():
        return jsonify(sim.state_snapshot())

    # ------------------------------------------------------- NFS procedures
    @app.post("/api/nfs/readdirplus")
    @app.get("/api/nfs/readdirplus")
    def api_readdirplus():
        if request.method == "GET":
            payload = {
                "cookie": request.args.get("cookie", 0),
                "cookieverf": request.args.get("cookieverf", ""),
                "page_size": request.args.get("page_size"),
                "policy": request.args.get("policy"),
                "dir_fh": request.args.get("dir_fh"),
            }
        else:
            payload = _body()
        try:
            result = sim.readdirplus(
                cookie=payload.get("cookie", 0) if payload.get("cookie", 0) != "" else 0,
                cookieverf=payload.get("cookieverf") or "",
                page_size=payload.get("page_size") or None,
                policy=payload.get("policy") or None,
                dir_fh=payload.get("dir_fh") or None,
                dircount=payload.get("dircount"),
                maxcount=payload.get("maxcount"),
            )
            return jsonify({"ok": True, **result})
        except NfsError as exc:
            # NFS 过程错误：RPC 层成功，NFS 回复状态码非 0（如 BAD_COOKIE=10003）
            return (
                jsonify(
                    {
                        "ok": False,
                        "procedure": "READDIRPLUS",
                        "status": exc.nfs_status,
                        "status_name": exc.status_name,
                        "error": str(exc),
                        "next_action": "从 cookie=0 重新发起 READDIRPLUS（重扫）",
                    }
                ),
                200,
            )
        except SimHttpError as exc:
            return jsonify({"ok": False, "error": str(exc), "nfs_status": exc.nfs_status}), exc.http_status

    @app.post("/api/nfs/lookup")
    @app.get("/api/nfs/lookup")
    def api_lookup():
        if request.method == "GET":
            name = request.args.get("name", "")
        else:
            name = _body().get("name", "")
        try:
            return jsonify({"ok": True, **sim.lookup(name)})
        except NfsError as exc:
            return jsonify(
                {
                    "ok": False,
                    "procedure": "LOOKUP",
                    "status": exc.nfs_status,
                    "status_name": exc.status_name,
                    "error": str(exc),
                }
            ), 200
        except SimHttpError as exc:
            return jsonify({"ok": False, "error": str(exc), "nfs_status": exc.nfs_status}), exc.http_status

    @app.post("/api/nfs/read")
    @app.get("/api/nfs/read")
    def api_read():
        if request.method == "GET":
            fh = request.args.get("fh", "")
            offset = request.args.get("offset", 0)
            count = request.args.get("count")
        else:
            b = _body()
            fh = b.get("fh", "")
            offset = b.get("offset", 0)
            count = b.get("count")
        try:
            return jsonify({"ok": True, **sim.read_by_fh(fh, offset=offset or 0, count=count)})
        except NfsError as exc:
            return jsonify(
                {
                    "ok": False,
                    "procedure": "READ",
                    "status": exc.nfs_status,
                    "status_name": exc.status_name,
                    "error": str(exc),
                }
            ), 200
        except SimHttpError as exc:
            return jsonify({"ok": False, "error": str(exc), "nfs_status": exc.nfs_status}), exc.http_status

    # ------------------------------------------------------------- mutations
    @app.post("/api/ops/rename")
    def api_rename():
        b = _body()
        try:
            result = sim.rename(
                b.get("src", ""),
                b.get("dst", ""),
                overwrite=bool(b.get("overwrite", False)),
            )
            return jsonify(result)
        except SimHttpError as exc:
            body = {"ok": False, "error": str(exc), "nfs_status": exc.nfs_status}
            if exc.extra:
                body.update(exc.extra)
            return jsonify(body), exc.http_status

    # ------------------------------------------------- drill fault injection
    @app.get("/api/debug/faults")
    def api_faults_get():
        if not sim.faults.enabled:
            return jsonify({"ok": False, "error": "故障注入未启用（NFS_ENABLE_FAULTS=0）"}), 404
        return jsonify({"ok": True, "faults": sim.faults.status()})

    @app.post("/api/debug/faults")
    def api_faults_post():
        if not sim.faults.enabled:
            return jsonify({"ok": False, "error": "故障注入未启用（NFS_ENABLE_FAULTS=0）"}), 404
        try:
            status = sim.faults.configure(_body())
        except SimHttpError as exc:
            return jsonify({"ok": False, "error": str(exc), "nfs_status": exc.nfs_status}), exc.http_status
        return jsonify({"ok": True, "faults": status})

    @app.post("/api/ops/create")
    def api_create():
        b = _body()
        try:
            result = sim.create_file(b.get("name", ""), b.get("content", ""))
            return jsonify(result)
        except SimHttpError as exc:
            return jsonify({"ok": False, "error": str(exc), "nfs_status": exc.nfs_status}), exc.http_status

    @app.post("/api/ops/write")
    def api_write():
        b = _body()
        try:
            result = sim.write_file(b.get("name", ""), b.get("content", ""))
            return jsonify(result)
        except SimHttpError as exc:
            return jsonify({"ok": False, "error": str(exc), "nfs_status": exc.nfs_status}), exc.http_status

    @app.post("/api/reset")
    def api_reset():
        return jsonify(sim.reset())

    @app.get("/api/events")
    def api_events():
        snap = sim.state_snapshot()
        return jsonify({"ok": True, "events": snap["events"], "dir_version": snap["dir_version"]})

    # ------------------------------------------------------------- error JSON
    @app.errorhandler(404)
    def not_found(_err):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": f"API 路径不存在: {request.path}"}), 404
        return ("<h1>404</h1><p>页面不存在，<a href='/'>返回演练台</a></p>", 404)

    @app.errorhandler(500)
    def server_error(err):  # pragma: no cover
        return jsonify({"ok": False, "error": f"服务器内部错误: {err}"}), 500
