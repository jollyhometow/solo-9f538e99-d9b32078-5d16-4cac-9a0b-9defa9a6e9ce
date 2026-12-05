#!/usr/bin/env python3
"""
覆盖式 RENAME（b -> c）可靠性专项 · 无头端到端实测（仅 Python 标准库）。

针对本次修复的三个交付自测场景，对正在运行的服务执行真实 HTTP 序列：

  T1 显式覆盖闸门：b -> c 不带 overwrite → HTTP 409 / NFS3ERR_EXIST(17)，
     b/c 的名字、句柄、正文与旧 strict 游标均不受影响；
  T2 代际写盘失败：武装 /api/debug/faults 的 meta_write_fail_once，
     再执行 b -> c(overwrite=true) → 接口返回 500 且 rolled_back=true；
     随后核对两份文件各自保留原名/原句柄/原正文，旧 strict 游标续读 [c,d] 正常；
  T3 中途退出（after_swap）：武装崩溃点，rename 调用收不到回包（连接中断），
     服务（worker/容器）重启后启动恢复把事务收敛为「完整覆盖」：
     c 名下是 b 的 inode/正文，原 c 句柄 NFS3ERR_STALE，旧游标 BAD_COOKIE；
  T4 中途退出（after_backup）：重启恢复收敛为「改名前状态」，句柄/正文/游标全原；
  T5 无故障成功覆盖：409 闸门之后，显式 overwrite 成功，完整核对
     源句柄读源正文 / 原目标句柄 STALE / 旧游标 BAD_COOKIE / 列表 [a,c,d]，
     并写出成功快照 JSON，供 --check-persisted 在「整服务/容器重启」后复核。

另有两个重启后复核模式（客户端已收到的结果在重启后仍须成立）：
  --failure-cycle        执行 T2 的失败序列并写出失败快照（进程不重启）；
  --check-persisted P    重启后核对 T5 成功快照（成功结果持久成立）；
  --check-failure-persisted P
                         重启后核对 --failure-cycle 的失败快照（失败结果持久成立）。

用法（Docker Compose）：
  docker compose up --build -d
  docker compose exec web python scripts/test_overwrite_rename.py \
      --base-url http://127.0.0.1:8000 \
      --out /data/覆盖改名修复实测.md --snapshot-out /data/overwrite-success.json
  # 然后整容器重启，再复核成功结果：
  docker compose restart web
  docker compose exec web python scripts/test_overwrite_rename.py \
      --check-persisted /data/overwrite-success.json

退出码 0 表示全部断言通过。
"""

from __future__ import annotations

import argparse
import json
import platform
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

NFS3ERR_EXIST = 17
NFS3ERR_IO = 5
NFS3ERR_STALE = 70
NFS3ERR_BAD_COOKIE = 10003

PASS = "✅ 通过"
FAIL = "❌ 失败"


class Client:
    def __init__(self, base_url: str, timeout: int = 30):
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    def request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> tuple[int | None, dict[str, Any], str | None]:
        """返回 (http_status, json_body, conn_error)。连接中断时 status=None。"""
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, (json.loads(raw) if raw else {}), None
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw), None
            except json.JSONDecodeError:
                return exc.code, {"ok": False, "raw": raw}, None
        except (urllib.error.URLError, ConnectionError, OSError) as exc:
            return None, {}, f"{type(exc).__name__}: {exc}"

    def call(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        status, body, err = self.request(method, path, payload)
        if err is not None or status is None:
            raise SystemExit(f"无法连接 {self.base}{path}：{err}\n请先启动服务（docker compose up --build）。")
        return status, body


class Report:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.failures: list[str] = []
        self.passes = 0

    def add(self, text: str = "") -> None:
        self.lines.append(text)

    def code(self, obj: Any, lang: str = "json") -> None:
        if isinstance(obj, str):
            text = obj
        else:
            text = json.dumps(obj, ensure_ascii=False, indent=2)
        self.add(f"```{lang}\n{text}\n```")

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        if ok:
            self.passes += 1
            self.add(f"- {PASS} **{name}**" + (f" — {detail}" if detail else ""))
        else:
            self.failures.append(name)
            self.add(f"- {FAIL} **{name}**" + (f" — {detail}" if detail else ""))
        print(f"[{PASS if ok else FAIL}] {name}" + (f" — {detail}" if detail else ""))
        return bool(ok)


def wait_health(cli: Client, timeout: float = 75.0) -> bool:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        status, body, err = cli.request("GET", "/api/health")
        if status == 200 and body.get("ok"):
            return True
        last = err or f"HTTP {status}"
        time.sleep(0.8)
    print(f"等待服务健康检查超时：{last}")
    return False


def first_page_strict(cli: Client, ps: int = 2) -> tuple[dict, dict, str, int]:
    """重置后的标准首页；返回 (p1响应, b条目, fh_b, gen)。"""
    _, reset = cli.call("POST", "/api/reset", {})
    p1_req = {"cookie": 0, "cookieverf": "", "page_size": ps, "policy": "strict"}
    st, p1 = cli.call("POST", "/api/nfs/readdirplus", p1_req)
    assert p1.get("ok"), f"首页失败: {p1}"
    b = next(e for e in p1["entries"] if e["name"] == "b")
    return p1, b, b["fh"], int(p1["dir_version"])


def page_two_with_cursor(cli: Client, p1: dict, ps: int = 2) -> dict:
    req = {"cookie": p1["next_cookie"], "cookieverf": p1["cookieverf"], "page_size": ps}
    _, res = cli.call("POST", "/api/nfs/readdirplus", req)
    return res


def read_text(cli: Client, fh: str) -> tuple[dict, str]:
    _, res = cli.call("POST", "/api/nfs/read", {"fh": fh})
    return res, (res.get("text_utf8") or "")


def lookup_fh(cli: Client, name: str) -> str | None:
    _, res = cli.call("POST", "/api/nfs/lookup", {"name": name})
    return (res.get("entry") or {}).get("fh") if res.get("ok") else None


def arm_fault(cli: Client, payload: dict) -> dict:
    st, body = cli.call("POST", "/api/debug/faults", payload)
    assert st == 200 and body.get("ok"), f"故障武装失败 HTTP {st}: {body}"
    return body["faults"]


# ---------------------------------------------------------------------------
# 各场景
# ---------------------------------------------------------------------------
def run_gate_and_meta_failure(cli: Client, rep: Report) -> dict[str, Any]:
    rep.add("\n---\n\n## T1+T2 · 409 显式覆盖闸门 与 代际写盘失败回滚\n")
    p1, b_entry, fh_b, gen0 = first_page_strict(cli)
    p2 = page_two_with_cursor(cli, p1)
    c_entry = next(e for e in p2["entries"] if e["name"] == "c")
    fh_c = c_entry["fh"]
    _, text_b = read_text(cli, fh_b)
    _, text_c = read_text(cli, fh_c)
    verifier = p1["cookieverf"]
    rep.add(f"重置后 gen={gen0}，首页 verifier=`{verifier}`；fh_b=`{fh_b}`；fh_c=`{fh_c}`")
    rep.add(f"b 正文标记存在：`{'B-ORIGINAL-MARKER-旧句柄-7f3a9c' in text_b}`；c 首行：`{text_c.splitlines()[0]}`")

    # T1：不带 overwrite
    st, gate, _gate_err = cli.request("POST", "/api/ops/rename", {"src": "b", "dst": "c"})
    rep.add("\n### T1 · 不带 overwrite 执行 b→c\n")
    rep.code(gate)
    rep.check("T1 HTTP 409", st == 409, f"实际 HTTP {st}")
    rep.check("T1 NFS3ERR_EXIST(17) + overwrite_required",
              gate.get("nfs_status") == NFS3ERR_EXIST and gate.get("overwrite_required") is True,
              f"nfs_status={gate.get('nfs_status')}")
    rep.check("T1 拒绝后 b 句柄不变", lookup_fh(cli, "b") == fh_b)
    rep.check("T1 拒绝后 c 句柄不变", lookup_fh(cli, "c") == fh_c)
    _, rb = read_text(cli, fh_b)
    _, rc = read_text(cli, fh_c)
    rep.check("T1 拒绝后 b/c 正文逐字不变", rb == text_b and rc == text_c)

    # T2：武装 meta 写盘失败
    faults = arm_fault(cli, {"meta_write_fail_once": True})
    rep.add(f"\n### T2 · 武装 meta_write_fail_once={faults['meta_write_fail_once']} 后覆盖改名\n")
    st, ren, err = cli.request("POST", "/api/ops/rename",
                               {"src": "b", "dst": "c", "overwrite": True})
    rep.add(f"`POST /api/ops/rename` → HTTP {st}（conn_error={err}）")
    rep.code(ren)
    rep.check("T2 接口报错 HTTP 500", st == 500, f"实际 HTTP {st}")
    rep.check("T2 响应标明 rolled_back=true", ren.get("rolled_back") is True,
              f"body.rolled_back={ren.get('rolled_back')}")
    rep.check("T2 错误携带 NFS3ERR_IO(5)", ren.get("nfs_status") == NFS3ERR_IO,
              f"nfs_status={ren.get('nfs_status')}")

    # 回滚后不变量
    fh_b_now = lookup_fh(cli, "b")
    fh_c_now = lookup_fh(cli, "c")
    rep.check("T2 回滚后 b 仍在原名且句柄/inode 不变", fh_b_now == fh_b,
              f"before={fh_b[:20]}… after={str(fh_b_now)[:20]}…")
    rep.check("T2 回滚后 c 仍在原名且句柄/inode 不变", fh_c_now == fh_c,
              f"before={fh_c[:20]}… after={str(fh_c_now)[:20]}…")
    _, rb2 = read_text(cli, fh_b)
    _, rc2 = read_text(cli, fh_c)
    rep.check("T2 回滚后 b 正文逐字不变（B-ORIGINAL）", rb2 == text_b and "B-ORIGINAL-MARKER" in rb2)
    rep.check("T2 回滚后 c 正文逐字不变（C-CONTENT）", rc2 == text_c and "C-CONTENT-v1" in rc2)

    state_st, state = cli.call("GET", "/api/state")
    rep.check("T2 回滚后目录代际仍为旧值（未推进）", state.get("dir_version") == gen0,
              f"state.dir_version={state.get('dir_version')} expected={gen0}")

    cont_req = {"cookie": p1["next_cookie"], "cookieverf": verifier, "page_size": 2}
    _, cont = cli.call("POST", "/api/nfs/readdirplus", cont_req)
    names = [e["name"] for e in cont.get("entries", [])]
    rep.add("\nT2 后用旧 strict 成对游标续读：")
    rep.code(cont)
    rep.check("T2 旧 strict 游标照常续读第二页 [c,d] 且 eof",
              cont.get("ok") is True and cont.get("status") == 0 and names == ["c", "d"] and cont.get("eof") is True,
              f"实际 [{', '.join(names)}] eof={cont.get('eof')} status={cont.get('status')}")

    return {"fh_b": fh_b, "fh_c": fh_c, "text_b": text_b, "text_c": text_c,
            "verifier": verifier, "gen": gen0}


def run_crash_cycle(cli: Client, rep: Report, point: str, expect: str) -> dict[str, Any]:
    title = "T3" if point == "after_swap" else "T4"
    rep.add(f"\n---\n\n## {title} · 服务中途退出（崩溃点 {point}）→ 原数据卷重启收敛（期望：{expect}）\n")
    p1, b_entry, fh_b, gen0 = first_page_strict(cli)
    p2 = page_two_with_cursor(cli, p1)
    fh_c = next(e["fh"] for e in p2["entries"] if e["name"] == "c")
    _, text_b = read_text(cli, fh_b)
    _, text_c = read_text(cli, fh_c)
    verifier = p1["cookieverf"]
    arm_fault(cli, {"crash": point})
    rep.add(f"已武装崩溃点 `{point}`；gen={gen0} verifier=`{verifier}`；发起 b→c(overwrite=true)，预期连接中断、无回包。")

    t0 = time.time()
    st, ren, err = cli.request("POST", "/api/ops/rename", {"src": "b", "dst": "c", "overwrite": True})
    elapsed = time.time() - t0
    rep.add(f"rename 请求结果：http_status={st}，conn_error={err}，等待 {elapsed:.2f}s 返回")
    rep.check(f"{title} 客户端未收到回包（连接中断）", st is None and err is not None,
              f"status={st} err={err}")

    ok = wait_health(cli)
    rep.check(f"{title} 服务重启/worker 重生后健康检查恢复", ok, f"wait_health={ok}")
    if not ok:
        return {"recovered": False}

    _, state = cli.call("GET", "/api/state")
    live = [e["name"] for e in state.get("entries", [])]
    rep.add(f"重启后 /api/state：dir_version={state.get('dir_version')}，目录项=[{', '.join(live)}]")
    rep.code({k: state.get(k) for k in ("dir_version", "current_cookieverf", "entries")})

    fh_b_now = lookup_fh(cli, "b")
    fh_c_now = lookup_fh(cli, "c")
    _, read_c_old = cli.call("POST", "/api/nfs/read", {"fh": fh_c})
    cont_req = {"cookie": p1["next_cookie"], "cookieverf": verifier, "page_size": 2}
    _, cont = cli.call("POST", "/api/nfs/readdirplus", cont_req)

    if expect == "complete":
        c_fh = fh_c_now
        _, read_source = cli.call("POST", "/api/nfs/read", {"fh": fh_b})
        rep.check(f"{title} 收敛为完整覆盖：b 名消失", fh_b_now is None, f"lookup(b) fh={fh_b_now}")
        rep.check(f"{title} 收敛为完整覆盖：c 句柄 == 旧 b 源句柄", c_fh == fh_b,
                  f"lookup(c)={str(c_fh)[:24]}… fh_b={fh_b[:24]}…")
        rep.check(f"{title} 收敛为完整覆盖：c 名下读到 b 源正文",
                  read_source.get("resolved_name") == "c" and read_source.get("text_utf8") == text_b,
                  f"resolved={read_source.get('resolved_name')}")
        rep.check(f"{title} 原 c 句柄返回 NFS3ERR_STALE(70)",
                  read_c_old.get("ok") is False and read_c_old.get("status") == NFS3ERR_STALE,
                  f"status={read_c_old.get('status')} {read_c_old.get('status_name')}")
        rep.check(f"{title} 旧 strict 游标返回 NFS3ERR_BAD_COOKIE(10003)",
                  cont.get("ok") is False and cont.get("status") == NFS3ERR_BAD_COOKIE,
                  f"status={cont.get('status')}")
        rep.check(f"{title} 代际已推进并持久化（gen={gen0 + 1}）",
                  state.get("dir_version") == gen0 + 1, f"state gen={state.get('dir_version')}")
    else:  # pre
        _, read_b_now = cli.call("POST", "/api/nfs/read", {"fh": fh_b})
        _, read_c_now = cli.call("POST", "/api/nfs/read", {"fh": fh_c})
        names = [e["name"] for e in cont.get("entries", [])]
        rep.check(f"{title} 收敛为改名前：b 句柄不变", fh_b_now == fh_b, f"lookup(b)={str(fh_b_now)[:24]}…")
        rep.check(f"{title} 收敛为改名前：c 句柄不变", fh_c_now == fh_c, f"lookup(c)={str(fh_c_now)[:24]}…")
        rep.check(f"{title} 收敛为改名前：b/c 正文逐字不变",
                  read_b_now.get("text_utf8") == text_b and read_c_now.get("text_utf8") == text_c)
        rep.check(f"{title} 旧 strict 游标仍续读 [c,d]",
                  cont.get("ok") is True and names == ["c", "d"], f"实际 [{', '.join(names)}]")
        rep.check(f"{title} 代际保持 {gen0}", state.get("dir_version") == gen0,
                  f"state gen={state.get('dir_version')}")

    # 不变量：结果必须恰好属于两种合法终态之一——
    #   complete: b 名消失，c 的句柄 == 旧 b 源句柄；
    #   pre:      b/c 各自句柄与事务前完全一致。
    if expect == "complete":
        legal_terminal = fh_b_now is None and fh_c_now == fh_b
    else:
        legal_terminal = fh_b_now == fh_b and fh_c_now == fh_c
    rep.check(f"{title} 收敛结果恰为合法终态之一（无中间撕裂态）", legal_terminal,
              f"lookup(b)={str(fh_b_now)[:20]}… lookup(c)={str(fh_c_now)[:20]}…")
    return {"recovered": True, "live": live, "mode": expect}


def run_success_cycle(cli: Client, rep: Report) -> dict[str, Any]:
    rep.add("\n---\n\n## T5 · 无故障显式覆盖成功与全部 NFS 语义\n")
    p1, b_entry, fh_b, gen0 = first_page_strict(cli)
    p2 = page_two_with_cursor(cli, p1)
    fh_c = next(e["fh"] for e in p2["entries"] if e["name"] == "c")
    _, text_b = read_text(cli, fh_b)
    _, text_c = read_text(cli, fh_c)
    verifier = p1["cookieverf"]
    rep.add(f"干净重置后 gen={gen0} verifier=`{verifier}`；fh_b=`{fh_b}`；fh_c=`{fh_c}`")

    st, ren = cli.call("POST", "/api/ops/rename", {"src": "b", "dst": "c", "overwrite": True})
    rep.add(f"\n`POST /api/ops/rename`(overwrite=true) → HTTP {st}\n")
    rep.code({k: ren.get(k) for k in ("ok", "op_id", "src", "dst", "overwrite", "backup_mode",
                                       "handle_unchanged", "old_handle", "handle_after_rename",
                                       "replaced_target", "dir_version", "message")})
    rep.check("T5 成功 HTTP 200 且 ok", st == 200 and ren.get("ok") is True, f"HTTP {st}")
    rep.check("T5 overwrite=true 被记录、backup_mode=link",
              ren.get("overwrite") is True and ren.get("backup_mode") == "link",
              f"overwrite={ren.get('overwrite')} backup={ren.get('backup_mode')}")
    rep.check("T5 源句柄改名前后完全相同（inode 不变）", ren.get("handle_unchanged") is True,
              f"old={ren.get('old_handle', '')[:24]}… after={ren.get('handle_after_rename', '')[:24]}…")
    rep.check("T5 响应记录原目标句柄并预告 STALE",
              (ren.get("replaced_target") or {}).get("old_handle") == fh_c
              and ren["replaced_target"].get("handle_read_after") == "NFS3ERR_STALE")

    lc_fh = lookup_fh(cli, "c")
    rep.check("T5 LOOKUP c 的句柄 == 旧 b 源句柄", lc_fh == fh_b, f"{str(lc_fh)[:24]}… == {fh_b[:24]}…")
    _, read_source = cli.call("POST", "/api/nfs/read", {"fh": fh_b})
    rep.check("T5 源句柄在 c 名下读到 b 源正文（逐字）",
              read_source.get("ok") and read_source.get("resolved_name") == "c"
              and read_source.get("text_utf8") == text_b
              and "B-ORIGINAL-MARKER" in (read_source.get("text_utf8") or ""),
              f"resolved={read_source.get('resolved_name')} size={read_source.get('size')}")
    _, read_old_c = cli.call("POST", "/api/nfs/read", {"fh": fh_c})
    rep.check("T5 原目标 c 句柄 READ → NFS3ERR_STALE(70)",
              read_old_c.get("ok") is False and read_old_c.get("status") == NFS3ERR_STALE,
              f"{read_old_c.get('status_name')}({read_old_c.get('status')})")
    cont_req = {"cookie": p1["next_cookie"], "cookieverf": verifier, "page_size": 2}
    _, cont = cli.call("POST", "/api/nfs/readdirplus", cont_req)
    rep.check("T5 旧 strict 游标 → NFS3ERR_BAD_COOKIE(10003)",
              cont.get("ok") is False and cont.get("status") == NFS3ERR_BAD_COOKIE,
              f"{cont.get('status_name')}({cont.get('status')})")
    _, state = cli.call("GET", "/api/state")
    names = [e["name"] for e in state.get("entries", [])]
    rep.check("T5 实时目录 == [a, c, d]", names == ["a", "c", "d"], f"实际 [{', '.join(names)}]")
    rep.check("T5 代际 == gen0+1 且已落盘", state.get("dir_version") == gen0 + 1,
              f"state gen={state.get('dir_version')}")

    return {
        "kind": "overwrite-success",
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "base_verifier": verifier,
        "base_gen": gen0,
        "expected_dir_version": gen0 + 1,
        "fh_b_source": fh_b,
        "fh_c_old_target": fh_c,
        "text_b": text_b,
        "text_c": text_c,
        "live_names_after": names,
    }


def run_failure_cycle(cli: Client, rep: Report) -> dict[str, Any]:
    """--failure-cycle：制造 T2 失败并落快照，供重启后复核失败结果持久成立。"""
    snap = run_gate_and_meta_failure(cli, rep)
    snap["kind"] = "overwrite-rolled-back"
    snap["created_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    return snap


def check_persisted(cli: Client, snapshot_path: Path, failure: bool) -> int:
    snap = json.loads(snapshot_path.read_text(encoding="utf-8"))
    rep = Report()
    print(f"== 重启后持久化复核（{snap.get('kind')}）快照: {snapshot_path} ==")
    if not wait_health(cli):
        return 1
    _, state = cli.call("GET", "/api/state")
    if failure:
        ok_b = lookup_fh(cli, "b") == snap["fh_b"]
        ok_c = lookup_fh(cli, "c") == snap["fh_c"]
        _, rb = read_text(cli, snap["fh_b"])
        _, rc = read_text(cli, snap["fh_c"])
        rep.check("重启后失败结果成立：b 原句柄/正文", ok_b and rb == snap["text_b"], f"fh_b_match={ok_b}")
        rep.check("重启后失败结果成立：c 原句柄/正文", ok_c and rc == snap["text_c"], f"fh_c_match={ok_c}")
        cont_req = {"cookie": 2, "cookieverf": snap["verifier"], "page_size": 2}
        _, cont = cli.call("POST", "/api/nfs/readdirplus", cont_req)
        names = [e["name"] for e in cont.get("entries", [])]
        rep.check("重启后旧 strict 游标仍续读 [c,d]",
                  cont.get("status") == 0 and names == ["c", "d"], f"[{', '.join(names)}]")
        rep.check("重启后代际仍为失败前 gen", state.get("dir_version") == snap["gen"],
                  f"state gen={state.get('dir_version')} expected={snap['gen']}")
    else:
        c_fh = lookup_fh(cli, "c")
        b_name = lookup_fh(cli, "b")
        _, read_source = cli.call("POST", "/api/nfs/read", {"fh": snap["fh_b_source"]})
        _, read_old_c = cli.call("POST", "/api/nfs/read", {"fh": snap["fh_c_old_target"]})
        cont_req = {"cookie": 2, "cookieverf": snap["base_verifier"], "page_size": 2}
        _, cont = cli.call("POST", "/api/nfs/readdirplus", cont_req)
        rep.check("重启后成功结果成立：b 名不存在", b_name is None, f"lookup(b)={b_name}")
        rep.check("重启后成功结果成立：c 句柄 == 源 b 句柄", c_fh == snap["fh_b_source"],
                  f"{str(c_fh)[:24]}…")
        rep.check("重启后成功结果成立：源句柄在 c 下读到 b 正文",
                  read_source.get("resolved_name") == "c" and read_source.get("text_utf8") == snap["text_b"],
                  f"resolved={read_source.get('resolved_name')}")
        rep.check("重启后成功结果成立：原 c 句柄仍 STALE(70)",
                  read_old_c.get("status") == NFS3ERR_STALE, f"status={read_old_c.get('status')}")
        rep.check("重启后旧 strict 游标仍 BAD_COOKIE(10003)",
                  cont.get("status") == NFS3ERR_BAD_COOKIE, f"status={cont.get('status')}")
        rep.check("重启后代际保持覆盖后版本", state.get("dir_version") == snap["expected_dir_version"],
                  f"state gen={state.get('dir_version')} expected={snap['expected_dir_version']}")
    print_summary(rep)
    return 1 if rep.failures else 0


def print_summary(rep: Report) -> None:
    print("=" * 72)
    print(f"断言通过 {rep.passes} 项，失败 {len(rep.failures)} 项")
    if rep.failures:
        print("FAILED:")
        for f in rep.failures:
            print("  -", f)


def write_report_header(rep: Report, cli: Client, args: argparse.Namespace, mode: str) -> None:
    st, health = cli.call("GET", "/api/health")
    _, cfg = cli.call("GET", "/api/config")
    now = datetime.now().astimezone()
    rep.add("# 覆盖式 RENAME（b→c）修复 · 可靠性专项实测记录\n")
    rep.add(f"- 运行时间：{now.strftime('%Y-%m-%d %H:%M:%S %z')}")
    rep.add(f"- 服务地址：`{args.base_url}`（health HTTP {st}，dir_version={health.get('dir_version')}）")
    rep.add(f"- Python：{sys.version.split()[0]}（{platform.platform()}）；模式：`{mode}`")
    rep.add(f"- 导出目录：`{cfg.get('export_dir')}`；状态目录：`{cfg.get('state_dir')}`")
    try:
        _, faults = cli.call("GET", "/api/debug/faults")
        rep.add(f"- 故障控制器初始状态：`{json.dumps(faults.get('faults', {}), ensure_ascii=False)}`")
    except SystemExit:
        rep.add("- 故障控制器不可用（可能 NFS_ENABLE_FAULTS=0）")


def main() -> int:
    parser = argparse.ArgumentParser(description="覆盖改名事务可靠性专项实测")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--out", default=str(Path(__file__).resolve().parents[1] / "docs" / "覆盖改名修复实测.md"))
    parser.add_argument("--snapshot-out", default="")
    parser.add_argument("--failure-cycle", action="store_true", help="只跑 T2 失败序列并写失败快照")
    parser.add_argument("--check-persisted", default="", help="重启后核对成功快照 JSON")
    parser.add_argument("--check-failure-persisted", default="", help="重启后核对失败快照 JSON")
    args = parser.parse_args()

    cli = Client(args.base_url)
    if not wait_health(cli, timeout=20):
        raise SystemExit(f"服务不健康：{args.base_url}")

    if args.check_persisted:
        return check_persisted(cli, Path(args.check_persisted), failure=False)
    if args.check_failure_persisted:
        return check_persisted(cli, Path(args.check_failure_persisted), failure=True)

    rep = Report()
    write_report_header(rep, cli, args, "all" if not args.failure_cycle else "failure-cycle")

    if args.failure_cycle:
        snap = run_failure_cycle(cli, rep)
        snap_path = Path(args.snapshot_out or Path(args.out).with_suffix(".failure-snapshot.json"))
        snap_path.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
        rep.add(f"\n失败快照已写入：`{snap_path}`（重启后用 --check-failure-persisted 复核）")
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("\n".join(rep.lines) + "\n", encoding="utf-8")
        print_summary(rep)
        print(f"报告已写入: {out}")
        return 1 if rep.failures else 0

    # 完整套件：T1+T2 -> T3 崩溃 after_swap -> T4 崩溃 after_backup -> T5 成功
    run_gate_and_meta_failure(cli, rep)
    run_crash_cycle(cli, rep, "after_swap", "complete")
    run_crash_cycle(cli, rep, "after_backup", "pre")
    snap = run_success_cycle(cli, rep)

    snap_path = Path(args.snapshot_out or Path(args.out).with_suffix(".success-snapshot.json"))
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    snap_path.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")

    rep.add("\n---\n\n## 结论\n")
    rep.add(f"- 断言通过 **{rep.passes}** 项，失败 **{len(rep.failures)}** 项。")
    if rep.failures:
        rep.add(f"- 失败项：{', '.join(rep.failures)}")
    else:
        rep.add("- 409 显式闸门、代际写盘失败自动回滚（原名/句柄/正文/旧游标）、"
                "两种崩溃相位的重启收敛（完整覆盖 / 改名前）、成功覆盖的 STALE/BAD_COOKIE 语义全部通过。")
    rep.add(f"- 成功快照：`{snap_path}`；整服务/容器重启后可用 "
            f"`--check-persisted {snap_path}` 复核客户端已收到的成功结果仍然成立。")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(rep.lines) + "\n", encoding="utf-8")
    print_summary(rep)
    print(f"报告已写入: {out}")
    print(f"成功快照: {snap_path}")
    return 1 if rep.failures else 0


if __name__ == "__main__":
    sys.exit(main())
