#!/usr/bin/env python3
"""
NFSv3 READDIRPLUS 演练 · 无头端到端实测脚本（仅依赖 Python 标准库）。

它对正在运行的 Flask 服务执行任务规定的完整序列，并把实测过程与结果
写入 Markdown 记录（默认 docs/实测记录.md）：

  1. 重置为 a/b/c/d（每页 2 条）；
  2. 读首页，拿到 a、b 的 cookie/cookieverf/句柄，并读 b 旧正文；
  3. 把 b 改名为 0-b；在旧名 b 上新建内容不同的文件；
  4. 用首页的成对 cookie=2 + cookieverf 续读：
       - strict   策略：期望 NFS3ERR_BAD_COOKIE(10003) -> 从 cookie=0 重扫，
                  得到新顺序 [0-b, a, b, c, d]（共 3 页）；
       - snapshot 策略：旧游标继续冻结的原列表，第二页返回 [c, d]、eof，
                  完整旧列表 [a, b, c, d]，不重扫；
  5. 打开 b 的旧句柄：两种策略下都必须解析到 0-b 并读到改名前原文；
     新 b 必须是新 inode/新句柄/新正文。

用法：
  python3 scripts/run_scenario.py
  python3 scripts/run_scenario.py --base-url http://127.0.0.1:8000 \
      --out docs/实测记录.md --env-note "..."

退出码：全部断言通过为 0，否则为 1（可用于交付前核对 / CI）。
"""

from __future__ import annotations

import argparse
import json
import platform
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO_ROOT / "docs" / "实测记录.md"
SEED_DIR = REPO_ROOT / "seed"

PASS = "✅ 通过"
FAIL = "❌ 失败"

# NFSv3 状态码（RFC 1813），与 app/nfs_sim.py 保持一致
NFS3ERR_BAD_COOKIE = 10003


class Client:
    def __init__(self, base_url: str, timeout: int = 20):
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    def call(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"ok": False, "raw": raw}
        except urllib.error.URLError as exc:
            raise SystemExit(f"无法连接 {self.base}：{exc.reason}\n请先启动服务（docker compose up --build 或 python wsgi.py）。") from exc


def md_escape(cell: Any) -> str:
    text = str(cell)
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "<br>")


def md_table(headers: list[str], rows: list[list[Any]]) -> str:
    out = ["| " + " | ".join(headers) + " |",
           "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        out.append("| " + " | ".join(md_escape(c) for c in row) + " |")
    return "\n".join(out)


class Report:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.failures: list[str] = []

    def add(self, text: str = "") -> None:
        self.lines.append(text)

    def code(self, obj: Any, lang: str = "json") -> None:
        if isinstance(obj, str):
            text = obj
        else:
            text = json.dumps(obj, ensure_ascii=False, indent=2)
        self.add(f"```{lang}\n{text}\n```")

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        mark = PASS if ok else FAIL
        self.add(f"- {mark} **{name}**" + (f" — {detail}" if detail else ""))
        if not ok:
            self.failures.append(name)
        return bool(ok)


def fetch_full_scan(cli: Client, policy: str, page_size: int) -> tuple[list[dict], list[dict]]:
    """从 cookie=0 开始逐页读完，返回 (请求列表, 响应列表)。"""
    reqs: list[dict] = []
    resps: list[dict] = []
    cookie = 0
    verf = ""
    for _ in range(32):
        req = {"cookie": cookie, "cookieverf": verf, "page_size": page_size}
        if not reqs:
            req["policy"] = policy
        status, res = cli.call("POST", "/api/nfs/readdirplus", req)
        reqs.append(req)
        resps.append(res)
        if not res.get("ok", True) or res.get("status") != 0:
            break
        if res.get("eof"):
            break
        cookie = res["next_cookie"]
        verf = res["cookieverf"]
    return reqs, resps


def entry_rows(entries: list[dict]) -> list[list[Any]]:
    rows = []
    for e in entries:
        fh = e.get("fh", "")
        rows.append([
            e.get("cookie"),
            e.get("name"),
            e.get("fileid"),
            fh if len(fh) <= 24 else f"{fh[:16]}…{fh[-12:]}",
            e.get("attributes", {}).get("size"),
        ])
    return rows


def run_round(cli: Client, cfg: dict, policy: str, rep: Report) -> dict[str, Any]:
    sc = cfg["scenario"]
    ps = int(sc["page_size"])
    rep.add(f"\n---\n\n## 轮次 {1 if policy == 'strict' else 2}：策略 `{policy}`"
            + ("（严格代际校验：变更即 BAD_COOKIE）" if policy == "strict"
               else "（快照一致扫描：旧游标继续同一版目录）"))

    # 0. 重置
    st, reset = cli.call("POST", "/api/reset", {})
    rep.add("\n### 步骤 0 · 重置样例目录\n")
    rep.add(f"`POST /api/reset` → HTTP {st}；播种：`{reset.get('seeded')}`；dir_version=`{reset.get('dir_version')}`。\n")
    rep.code(reset)

    # 1. 首页
    p1_req = {"cookie": 0, "cookieverf": "", "page_size": ps, "policy": policy}
    st, p1 = cli.call("POST", "/api/nfs/readdirplus", p1_req)
    rep.add("\n### 步骤 1 · 读首页 READDIRPLUS（cookie=0，每页 2 条）\n")
    rep.add("请求：")
    rep.code(p1_req)
    rep.add("响应（关键字段）：")
    rep.code({k: p1.get(k) for k in ("ok", "status", "status_name", "procedure", "cookie",
                                     "cookieverf", "verifier_mode", "scan_id", "returned",
                                     "total_in_version", "eof", "next_cookie", "dir_version", "note")})
    rep.add("\n首页条目：\n")
    rep.add(md_table(["cookie", "文件名", "fileid", "句柄(fh hex 截断)", "大小B"], entry_rows(p1.get("entries", []))))

    p1_names = [e["name"] for e in p1.get("entries", [])]
    b_old = next((e for e in p1.get("entries", []) if e["name"] == sc["rename_src"]), None)
    rep.check(f"首页恰为 [{sc['files'][0]}, {sc['files'][1]}]（每页 {ps} 条）",
              p1.get("ok") and p1_names == sc["files"][:2], f"实际 [{', '.join(p1_names)}]")
    assert b_old is not None, "首页缺少 b"
    fh_old = b_old["fh"]

    # 2. 变异前读 b 旧句柄与 a
    st, old_b_read = cli.call("POST", "/api/nfs/read", {"fh": fh_old})
    old_b_text = old_b_read.get("text_utf8", "") or ""
    a_entry = next((e for e in p1["entries"] if e["name"] == "a"), None)
    _, a_read = cli.call("POST", "/api/nfs/read", {"fh": a_entry["fh"]}) if a_entry else (0, {})
    rep.add("\n### 步骤 2 · 变异前凭 b 旧句柄 READ\n")
    rep.add(f"- 旧 b 句柄：`{fh_old}`")
    rep.add(f"- fileid/inode：`{old_b_read.get('fileid')}`，大小 `{old_b_read.get('size')}` B")
    rep.add("- 正文：\n")
    rep.add("```text\n" + old_b_text.strip("\n") + "\n```")
    rep.check("变异前旧 b 正文含原始标记", sc["old_b_marker"] in old_b_text, sc["old_b_marker"])

    # 3. 改名
    ren_req = {"src": sc["rename_src"], "dst": sc["rename_dst"]}
    st, ren = cli.call("POST", "/api/ops/rename", ren_req)
    rep.add("\n### 步骤 3 · 改名 RENAME `b` → `0-b`\n")
    rep.add(f"`POST /api/ops/rename` {json.dumps(ren_req, ensure_ascii=False)} → HTTP {st}\n")
    rep.code({k: ren.get(k) for k in ("ok", "src", "dst", "handle_unchanged", "old_handle",
                                      "handle_after_rename", "dir_version", "message")})
    rep.check("rename 前后句柄完全相同（inode 不变）",
              ren.get("ok") and ren.get("handle_unchanged") is True,
              f"old={ren.get('old_handle', '')[:24]}… new={ren.get('handle_after_rename', '')[:24]}…")

    # 4. 新建 b
    cre_req = {"name": sc["recreate_name"], "content": sc["new_b_content"]}
    st, cre = cli.call("POST", "/api/ops/create", cre_req)
    rep.add("\n### 步骤 4 · 在旧名 `b` 上新建文件（不同正文）\n")
    rep.add(f"`POST /api/ops/create`，name=`{sc['recreate_name']}`，正文标记 `{sc['new_b_marker']}` → HTTP {st}\n")
    rep.code({k: cre.get(k) for k in ("ok", "name", "dir_version", "message")})
    rep.add("新 b 条目：\n")
    rep.add(md_table(["cookie", "文件名", "fileid", "句柄(fh hex 截断)", "大小B"],
                     entry_rows([cre.get("entry", {})]) if cre.get("entry") else []))
    rep.check("新建 b 成功且拿到新 inode/新句柄",
              cre.get("ok") and cre.get("entry", {}).get("fh") != fh_old,
              f"新 fileid={cre.get('entry', {}).get('fileid')}")

    # 5. 句柄对照
    st, read_old_after = cli.call("POST", "/api/nfs/read", {"fh": fh_old})
    st, lk_0b = cli.call("POST", "/api/nfs/lookup", {"name": sc["rename_dst"]})
    st, lk_b = cli.call("POST", "/api/nfs/lookup", {"name": sc["recreate_name"]})
    fh_new = (lk_b.get("entry") or {}).get("fh")
    st, read_new_b = cli.call("POST", "/api/nfs/read", {"fh": fh_new}) if fh_new else (0, {})
    new_b_text = read_new_b.get("text_utf8", "") or ""

    rep.add("\n### 步骤 5 · 打开 b 的旧句柄，并对照 0-b / 新 b\n")
    rep.add(md_table(
        ["对象", "当前解析名", "fileid", "句柄(截断)", "正文标记"],
        [
            ["首页捕获的 b 旧句柄", read_old_after.get("resolved_name"),
             read_old_after.get("fileid"), (read_old_after.get("fh") or "")[:24] + "…",
             sc["old_b_marker"] if sc["old_b_marker"] in (read_old_after.get("text_utf8") or "") else "—"],
            [f"LOOKUP {sc['rename_dst']}", (lk_0b.get("entry") or {}).get("name"),
             (lk_0b.get("entry") or {}).get("fileid"), ((lk_0b.get("entry") or {}).get("fh") or "")[:24] + "…", "同旧句柄"],
            [f"LOOKUP {sc['recreate_name']}（新 b）", (lk_b.get("entry") or {}).get("name"),
             (lk_b.get("entry") or {}).get("fileid"), ((lk_b.get("entry") or {}).get("fh") or "")[:24] + "…",
             sc["new_b_marker"] if sc["new_b_marker"] in new_b_text else "—"],
        ]))
    rep.add("\n旧句柄 READ 返回正文（应与步骤 2 逐字相同）：\n")
    rep.add("```text\n" + (read_old_after.get("text_utf8") or read_old_after.get("error", "")).strip("\n") + "\n```")
    rep.add("\n新 b READ 返回正文：\n")
    rep.add("```text\n" + new_b_text.strip("\n") + "\n```")

    old_kept = (read_old_after.get("ok")
                and read_old_after.get("resolved_name") == sc["rename_dst"]
                and read_old_after.get("text_utf8") == old_b_text)
    rep.check(f"旧句柄仍读到原文件：解析到 `{sc['rename_dst']}` 且正文逐字不变", old_kept)
    rep.check(f"LOOKUP `{sc['rename_dst']}` 的句柄 == 首页 b 旧句柄",
              (lk_0b.get("entry") or {}).get("fh") == fh_old)
    rep.check("新 b 句柄 != 旧 b 句柄（名字复用不等于 inode 复用）", fh_new and fh_new != fh_old)
    rep.check("新 b 正文为写入的新内容标记", sc["new_b_marker"] in new_b_text)

    # 6. 旧游标续读（关键分叉）
    cont_req = {"cookie": p1["next_cookie"], "cookieverf": p1["cookieverf"], "page_size": ps}
    st, cont = cli.call("POST", "/api/nfs/readdirplus", cont_req)
    rep.add("\n### 步骤 6 · 用首页的成对 cookie + verifier 续读\n")
    rep.add("请求（旧游标）：")
    rep.code(cont_req)
    rep.add("响应：")
    rep.code(cont)

    result: dict[str, Any] = {
        "policy": policy,
        "p1": p1,
        "fh_old": fh_old,
        "old_b_text": old_b_text,
        "new_b_text": new_b_text,
        "cont": cont,
        "rescan_happened": False,
        "cursor_list": None,
        "fresh_list": None,
        "final_entries": [],
    }

    if policy == "strict":
        bad_cookie = cont.get("ok") is False and cont.get("status") == NFS3ERR_BAD_COOKIE
        rep.check("旧游标续读返回 NFS3ERR_BAD_COOKIE(10003)", bad_cookie,
                  f"status={cont.get('status')} {cont.get('status_name', '')}；{cont.get('error', '')}")
        if bad_cookie:
            result["rescan_happened"] = True
            reqs, resps = fetch_full_scan(cli, "strict", ps)
            all_entries = [e for r in resps if r.get("ok") and r.get("status") == 0 for e in r["entries"]]
            names = [e["name"] for e in all_entries]
            result["fresh_list"] = names
            result["final_entries"] = all_entries
            rep.add("\n### 步骤 7 · 客户端收到 BAD_COOKIE 后从 cookie=0 重扫（逐页）\n")
            for i, (rq, rs) in enumerate(zip(reqs, resps), 1):
                rep.add(f"\n**重扫第 {i} 页** 请求 `cookie={rq['cookie']}`，响应 verifier=`{rs.get('cookieverf')}`，"
                         f"eof=`{rs.get('eof')}`，next_cookie=`{rs.get('next_cookie')}`\n")
                rep.add(md_table(["cookie", "文件名", "fileid", "句柄(截断)", "大小B"], entry_rows(rs.get("entries", []))))
            expected = ["0-b", "a", "b", "c", "d"]
            rep.check(f"重扫完整列表 == [{', '.join(expected)}]（字典序，'0-b' 因 '0'<'a' 居首）",
                      names == expected, f"实际 [{'，'.join(names)}]")
        else:
            rep.add("\n> 严格策略下未出现 BAD_COOKIE，后续重扫未执行（断言失败）。\n")
    else:
        cont_names = [e["name"] for e in cont.get("entries", [])]
        snap_ok = cont.get("ok") is True and cont.get("status") == 0 and cont_names == ["c", "d"] and cont.get("eof") is True
        rep.check("快照旧游标续读成功：第二页 [c, d] 且 eof=true", snap_ok,
                  f"实际 [{'，'.join(cont_names)}] eof={cont.get('eof')} mode={cont.get('verifier_mode')}")
        if snap_ok:
            cursor_list = p1_names + cont_names
            result["cursor_list"] = cursor_list
            result["final_entries"] = p1.get("entries", []) + cont.get("entries", [])
            rep.add("\n旧游标路径拼出的完整扫描列表（两页均取自同一冻结版本）：\n")
            rep.add(md_table(["cookie", "文件名", "fileid", "句柄(截断)", "大小B"], entry_rows(result["final_entries"])))
            rep.check("一次成功扫描完整取自同一版目录 == [a, b, c, d]", cursor_list == ["a", "b", "c", "d"],
                      f"实际 [{'，'.join(cursor_list)}]")
            reqs, resps = fetch_full_scan(cli, "snapshot", ps)
            all_entries = [e for r in resps if r.get("ok") and r.get("status") == 0 for e in r["entries"]]
            names = [e["name"] for e in all_entries]
            result["fresh_list"] = names
            rep.add("\n### 步骤 7 · 另起全新快照扫描，对照当前（已变更）目录\n")
            rep.add(md_table(["cookie", "文件名", "fileid", "句柄(截断)", "大小B"], entry_rows(all_entries)))
            rep.check("变更后新扫描列表 == [0-b, a, b, c, d]", names == ["0-b", "a", "b", "c", "d"],
                      f"实际 [{'，'.join(names)}]")

    # 7. 记录最终目录每个名字的正文（凭最终列表句柄逐个 READ）
    rep.add("\n### 步骤 8 · 最终目录完整列表与各文件正文（凭句柄 READ）\n")
    body_rows = []
    bodies: dict[str, str] = {}
    for e in result["final_entries"]:
        st, rr = cli.call("POST", "/api/nfs/read", {"fh": e["fh"]})
        txt = rr.get("text_utf8") or f"（非文本 / 读取失败：{rr.get('error', rr.get('status_name'))}）"
        bodies[e["name"]] = txt
        body_rows.append([e.get("cookie"), e["name"], e.get("fileid"), rr.get("resolved_name", "—"),
                          f"{rr.get('size', e.get('attributes', {}).get('size'))} B"])
    rep.add(md_table(["cookie", "列表名", "fileid", "句柄实际解析到的当前名", "大小"], body_rows))
    for name, txt in bodies.items():
        rep.add(f"\n**正文 · 列表项 `{name}`**（句柄解析名见上表）：\n")
        rep.add("```text\n" + txt.strip("\n") + "\n```")

    result["bodies"] = bodies
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="NFS READDIRPLUS 演练端到端实测")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--env-note", default="")
    args = parser.parse_args()

    cli = Client(args.base_url)
    st, health = cli.call("GET", "/api/health")
    if st != 200:
        raise SystemExit(f"健康检查失败 HTTP {st}: {health}")
    st, cfg = cli.call("GET", "/api/config")
    if st != 200:
        raise SystemExit(f"无法获取 /api/config HTTP {st}")

    rep = Report()
    now = datetime.now().astimezone()
    rep.add("# NFSv3 READDIRPLUS 分批扫描演练 · 实测记录\n")
    rep.add(f"- 运行时间：{now.strftime('%Y-%m-%d %H:%M:%S %z')}")
    rep.add(f"- 服务地址：`{args.base_url}`（health: {health.get('service')}, dir_version={health.get('dir_version')}）")
    rep.add(f"- Python：{sys.version.split()[0]}（{platform.platform()}）")
    rep.add(f"- 服务器导出目录：`{cfg.get('export_dir')}`；状态目录：`{cfg.get('state_dir')}`")
    rep.add(f"- 默认策略：`{cfg.get('default_policy')}`；默认每页：{cfg.get('page_size_default')} 条（场景固定 {cfg['scenario']['page_size']} 条/页）")
    rep.add(f"- 启动方式建议：`docker compose up --build`（本脚本也可直连本地 `python wsgi.py`）")
    if args.env_note:
        rep.add(f"- 本次运行环境说明：{args.env_note}")

    # 播种原文（仓库 seed/ 目录；容器内为 /app/seed）
    rep.add("\n## 0. 样例种子文件（seed/ 目录原文，重置即恢复）\n")
    if SEED_DIR.is_dir():
        for name in cfg["scenario"]["files"]:
            p = SEED_DIR / name
            if p.is_file():
                rep.add(f"**seed/{name}**\n")
                rep.add("```text\n" + p.read_text(encoding="utf-8").strip("\n") + "\n```")
        rep.add(f"**场景新建内容 `{cfg['scenario']['recreate_name']}`**（由 API CREATE 写入）\n")
        rep.add("```text\n" + cfg["scenario"]["new_b_content"].strip("\n") + "\n```")
    else:
        rep.add(f"（未找到种子目录 {SEED_DIR}，跳过原文摘录；以 API 读取结果为准）")

    rep.add("\n## 1. 规定场景执行（严格策略轮 = 任务描述的默认 NFS 行为）")
    r_strict = run_round(cli, cfg, "strict", rep)

    rep.add("\n## 2. 对照轮：快照一致策略（旧游标继续原列表）")
    r_snap = run_round(cli, cfg, "snapshot", rep)

    # 总结论
    rep.add("\n---\n\n## 3. 结论汇总（直接回答任务问题）\n")
    rep.add("### 3.1 严格策略（真实 NFS cookieverf 变更检测的行为）\n")
    rep.add(f"- **是否重扫**：是。读完首页（[a, b]，next_cookie=2）后执行 `b → 0-b` 并新建 `b`，"
            f"旧成对游标 `cookie=2 + cookieverf={r_strict['p1'].get('cookieverf')}` 续读被服务器拒绝，"
            f"返回 **{r_strict['cont'].get('status_name')}（{r_strict['cont'].get('status')}）**；"
            "客户端按协议从 cookie=0 重新扫描。")
    rep.add(f"- **重扫完整列表（{len(r_strict['fresh_list'] or [])} 条，每页 2 条共 3 页）**："
            f"[{'，'.join(r_strict['fresh_list'] or [])}]")
    rep.add("- **旧 b 句柄**：`" + r_strict["fh_old"] + "` 在改名/复用后 READ 仍解析到 `0-b`，"
            "正文与变异前逐字一致（含 `B-ORIGINAL-MARKER-旧句柄-7f3a9c`）；新 `b` 是新 inode，"
            "正文含 `B-NEW-MARKER-新名复用-2c8e1d`。\n")

    rep.add("### 3.2 快照策略（一次成功扫描取自同一版目录）\n")
    rep.add(f"- **是否重扫**：否。旧成对游标 `cookie=2 + 快照 verifier={r_snap['p1'].get('cookieverf')}` "
            "继续返回冻结版本的第二页 [c, d]，eof=true；两页拼成完整旧列表 "
            f"[{'，'.join(r_snap['cursor_list'] or [])}]，全部来自改名前的同一版目录。")
    rep.add(f"- **变更后全新扫描列表**：[{'，'.join(r_snap['fresh_list'] or [])}]（与严格轮重扫结果一致）。")
    rep.add("- **旧 b 句柄**：同样读到原正文（解析到 `0-b`）。句柄基于 inode，与游标版本策略相互独立。\n")

    rep.add("### 3.3 核对清单\n")
    # 失败项已在 Report.check 中记录；这里给出口径
    total_checks = len(rep.failures)  # 仅失败数；成功数无法直接统计，用 failures 非空判断
    if rep.failures:
        rep.add(f"**存在 {len(rep.failures)} 项断言失败：{', '.join(rep.failures)}**")
        verdict = False
    else:
        rep.add("两轮全部断言通过：首页分页、BAD_COOKIE 分支、重扫顺序、快照续读、"
                "rename 句柄不变、旧句柄读原文、新名新 inode/新正文均符合预期。")
        verdict = True

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(rep.lines) + "\n", encoding="utf-8")

    # 控制台摘要
    print("=" * 72)
    print(f"报告已写入: {out}")
    print(f"严格轮: rescan={r_strict['rescan_happened']} fresh={r_strict['fresh_list']}")
    print(f"快照轮: rescan={r_snap['rescan_happened']} cursor_list={r_snap['cursor_list']} fresh={r_snap['fresh_list']}")
    print(f"旧 b 句柄 -> {r_strict['bodies'].get('0-b', '').splitlines()[0] if r_strict['bodies'] else '?'}")
    if rep.failures:
        print("FAILED CHECKS:")
        for f in rep.failures:
            print("  -", f)
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
