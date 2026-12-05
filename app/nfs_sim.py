"""
NFSv3 READDIRPLUS 本地演练核心引擎（仅使用 Python 标准库）。

本模块不是真正的 NFS 线协议服务（不监听 2049 端口、不实现 RPC/XDR），
而是把 RFC 1813 中 READDIRPLUS / LOOKUP / READ 的关键语义做成可通过
Flask HTTP API 驱动的本地演练模型，便于备份程序分批扫描共享目录的场景复现。

语义映射
--------
1. 导出目录 export_dir 是磁盘上的真实目录；a/b/c/d 是其中的真实文件。
   - NFS fileid  -> os.stat().st_ino（inode 号）
   - NFS file handle nfs_fh3 -> 不透明字节串 ``NFS3SIM1`` + dev(8B) + ino(8B)，
     以十六进制经 JSON 传输；句柄解析时按 (st_dev, st_ino) 在目录中找回当前路径，
     因此 rename 不改 inode、旧句柄始终读到原文件；名字被新文件复用则指向新 inode。
2. READDIRPLUS 的 cookie 按“文件名字典序的 1-based 位置”分配：
   排序后第 i 个条目（i 从 0 起）的 cookie = i + 1；首页请求 cookie=0，
   每页 P 条；上一页返回的 next_cookie 即最后一条条目的 cookie（等于已消费条数），
   下一页用 ``entries[cookie:]`` 续读。
3. cookieverf 是 8 字节不透明校验值（十六进制 16 字符），用最高 2 位打标签：
   - tag=00：严格代际令牌，载荷是目录代际号 dir_version。目录项发生
     rename/create/delete/reset 时代际号 +1；续读时与当前代际不符即返回
     NFS3ERR_BAD_COOKIE(10003)，客户端必须 cookie=0 重扫。
   - tag=10：快照令牌，载荷是快照序号。首次 cookie=0 且 policy=snapshot 时
     把整版排序目录（名字/cookie/句柄/属性）冻结进快照；同一扫描的所有分页
     都取自这一版目录，目录后续变化不影响旧游标，保证“一次成功的扫描只取自
     同一版目录”。快照仅保存在进程内存（单 worker 部署），重启即失效 -> BAD_COOKIE。
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import struct
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# NFSv3 状态码（RFC 1813 / RFC 3010）
# ---------------------------------------------------------------------------
NFS3_OK = 0
NFS3ERR_PERM = 1
NFS3ERR_NOENT = 2
NFS3ERR_IO = 5
NFS3ERR_ACCES = 13
NFS3ERR_EXIST = 17
NFS3ERR_NOTDIR = 20
NFS3ERR_ISDIR = 21
NFS3ERR_INVAL = 22
NFS3ERR_NAMETOOLONG = 63
NFS3ERR_NOTEMPTY = 66
NFS3ERR_STALE = 70
NFS3ERR_BADHANDLE = 10001
NFS3ERR_BAD_COOKIE = 10003
NFS3ERR_NOTSUPP = 10008

NFS_STATUS_NAME: dict[int, str] = {
    NFS3_OK: "NFS3_OK",
    NFS3ERR_PERM: "NFS3ERR_PERM",
    NFS3ERR_NOENT: "NFS3ERR_NOENT",
    NFS3ERR_IO: "NFS3ERR_IO",
    NFS3ERR_ACCES: "NFS3ERR_ACCES",
    NFS3ERR_EXIST: "NFS3ERR_EXIST",
    NFS3ERR_NOTDIR: "NFS3ERR_NOTDIR",
    NFS3ERR_ISDIR: "NFS3ERR_ISDIR",
    NFS3ERR_INVAL: "NFS3ERR_INVAL",
    NFS3ERR_NAMETOOLONG: "NFS3ERR_NAMETOOLONG",
    NFS3ERR_NOTEMPTY: "NFS3ERR_NOTEMPTY",
    NFS3ERR_STALE: "NFS3ERR_STALE",
    NFS3ERR_BADHANDLE: "NFS3ERR_BADHANDLE",
    NFS3ERR_BAD_COOKIE: "NFS3ERR_BAD_COOKIE",
    NFS3ERR_NOTSUPP: "NFS3ERR_NOTSUPP",
}

# ---------------------------------------------------------------------------
# 演练场景的标准参数（网页预填与 scripts/run_scenario.py 共用同一事实来源）
# ---------------------------------------------------------------------------
SCENARIO: dict[str, Any] = {
    "files": ["a", "b", "c", "d"],
    "page_size": 2,
    "rename_src": "b",
    "rename_dst": "0-b",
    "recreate_name": "b",
    "new_b_content": (
        "B-NEW-MARKER-新名复用-2c8e1d\n"
        "这是 b 被改名为 0-b 之后，在旧名字 b 上“新建”的文件正文。\n"
        "它是全新 inode、全新句柄，与首页捕获的 b 旧句柄没有关系；\n"
        "旧句柄 READ 到的仍是改名前的 B-ORIGINAL-MARKER 正文。\n"
    ),
    "old_b_marker": "B-ORIGINAL-MARKER-旧句柄-7f3a9c",
    "new_b_marker": "B-NEW-MARKER-新名复用-2c8e1d",
}

FH_MAGIC = b"NFS3SIM1"  # 8 bytes
FH_STRUCT = struct.Struct(">8sQQ")  # magic + dev + ino = 24 bytes
UINT64_MASK = (1 << 64) - 1
VERIFIER_BITS = 62
VERIFIER_PAYLOAD_MASK = (1 << VERIFIER_BITS) - 1
TAG_GENERATION = 0b00 << VERIFIER_BITS
TAG_SNAPSHOT = 0b10 << VERIFIER_BITS

POLICY_STRICT = "strict"
POLICY_SNAPSHOT = "snapshot"
VALID_POLICIES = (POLICY_STRICT, POLICY_SNAPSHOT)

DEFAULT_PAGE_SIZE = 2
MAX_PAGE_SIZE = 8
MAX_READ_BYTES = 4 * 1024 * 1024


class NfsError(Exception):
    """NFS 过程级错误：RPC 本身成功，NFS 回复携带非 0 status（如 BAD_COOKIE）。"""

    def __init__(self, nfs_status: int, message: str):
        super().__init__(message)
        self.nfs_status = nfs_status
        self.status_name = NFS_STATUS_NAME.get(nfs_status, f"NFS3ERR_{nfs_status}")


class SimHttpError(Exception):
    """Web/操作级错误：映射为合适的 HTTP 状态码，同时携带 NFS 状态码。"""

    def __init__(self, http_status: int, message: str, nfs_status: int = NFS3ERR_INVAL):
        super().__init__(message)
        self.http_status = http_status
        self.nfs_status = nfs_status


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def encode_fh(dev: int, ino: int) -> str:
    """把 (dev, ino) 编码为不透明 NFS 句柄的十六进制表示。"""
    return FH_STRUCT.pack(FH_MAGIC, dev & UINT64_MASK, ino & UINT64_MASK).hex()


def decode_fh(fh_hex: str) -> tuple[int, int]:
    """解码句柄；非法时抛 NFS3ERR_BADHANDLE。"""
    if not isinstance(fh_hex, str) or not fh_hex:
        raise NfsError(NFS3ERR_BADHANDLE, "缺少文件句柄 fh")
    try:
        raw = bytes.fromhex(fh_hex.strip())
    except ValueError as exc:
        raise NfsError(NFS3ERR_BADHANDLE, f"句柄不是合法十六进制: {exc}") from exc
    if len(raw) != FH_STRUCT.size:
        raise NfsError(NFS3ERR_BADHANDLE, f"句柄长度应为 {FH_STRUCT.size} 字节，实际 {len(raw)}")
    magic, dev, ino = FH_STRUCT.unpack(raw)
    if magic != FH_MAGIC:
        raise NfsError(NFS3ERR_BADHANDLE, "句柄魔数不匹配，不是本演练导出的句柄")
    return dev, ino


def generation_verifier(version: int) -> str:
    return f"{TAG_GENERATION | (version & VERIFIER_PAYLOAD_MASK):016x}"


def snapshot_verifier(seq: int) -> str:
    return f"{TAG_SNAPSHOT | (seq & VERIFIER_PAYLOAD_MASK):016x}"


def parse_verifier(cookieverf: str | None) -> tuple[str, int]:
    """返回 ('zero', 0) / ('gen', version) / ('snap', seq)。"""
    if cookieverf is None:
        return "zero", 0
    s = str(cookieverf).strip().lower()
    if s in ("", "0", "0x0", "0000000000000000"):
        return "zero", 0
    if s.startswith("0x"):
        s = s[2:]
    if len(s) != 16:
        raise NfsError(NFS3ERR_BAD_COOKIE, "cookieverf 必须是 8 字节（16 位十六进制）")
    try:
        value = int(s, 16)
    except ValueError as exc:
        raise NfsError(NFS3ERR_BAD_COOKIE, "cookieverf 不是合法十六进制") from exc
    tag = value >> VERIFIER_BITS
    payload = value & VERIFIER_PAYLOAD_MASK
    if tag == 0b00:
        return "gen", payload
    if tag == 0b10:
        return "snap", payload
    raise NfsError(NFS3ERR_BAD_COOKIE, f"无法识别的 cookieverf 标签 tag={tag:02b}")


def _nfs_time(st: os.stat_result) -> dict[str, int]:
    return {
        "seconds": int(st.st_mtime),
        "nanoseconds": st.st_mtime_ns % 1_000_000_000,
    }


def _attr_dict(st: os.stat_result) -> dict[str, Any]:
    import stat as stat_mod

    if stat_mod.S_ISDIR(st.st_mode):
        ftype = "NF3DIR"
        type_code = 2
    elif stat_mod.S_ISLNK(st.st_mode):
        ftype = "NF3LNK"
        type_code = 5
    else:
        ftype = "NF3REG"
        type_code = 1
    return {
        "type": ftype,
        "type_code": type_code,
        "mode": st.st_mode & 0o7777,
        "mode_octal": f"{st.st_mode & 0o7777:04o}",
        "nlink": st.st_nlink,
        "uid": st.st_uid,
        "gid": st.st_gid,
        "size": st.st_size,
        "fileid": st.st_ino,
        "atime": _nfs_time(st),
        "mtime": _nfs_time(st),
        "ctime": {
            "seconds": int(st.st_ctime),
            "nanoseconds": st.st_ctime_ns % 1_000_000_000,
        },
    }


@dataclass
class Snapshot:
    seq: int
    verifier: str
    created_at: str
    dir_version_at_create: int
    entries: list[dict[str, Any]] = field(default_factory=list)
    scan_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


class NfsSim:
    """演练引擎：持有真实导出目录、目录代际、游标快照与事件日志。"""

    def __init__(
        self,
        export_dir: str | Path,
        state_dir: str | Path,
        seed_dir: str | Path,
        default_policy: str = POLICY_STRICT,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> None:
        self.export_dir = Path(export_dir)
        self.state_dir = Path(state_dir)
        self.seed_dir = Path(seed_dir)
        self.default_policy = default_policy if default_policy in VALID_POLICIES else POLICY_STRICT
        self.page_size = int(page_size)
        self.lock = threading.RLock()

        self.meta_path = self.state_dir / "meta.json"
        self.events_path = self.state_dir / "events.jsonl"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.export_dir.mkdir(parents=True, exist_ok=True)

        self.dir_version = 0
        self._load_meta()

        self.snapshots: dict[int, Snapshot] = {}
        self.snap_seq = 0
        self.events: deque[dict[str, Any]] = deque(maxlen=120)

        # 首次启动：导出目录为空则播种 a/b/c/d；并让代际号离开 0。
        if not any(self.export_dir.iterdir()):
            self._seed_from_disk()
            self._bump_version(reason="seed-initial")
        elif self.dir_version == 0:
            self._bump_version(reason="state-init")

        self._append_event("system", "引擎初始化", {
            "export_dir": str(self.export_dir),
            "state_dir": str(self.state_dir),
            "seed_dir": str(self.seed_dir),
            "dir_version": self.dir_version,
        })

    # ------------------------------------------------------------------ state
    def _load_meta(self) -> None:
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
            self.dir_version = int(data.get("dir_version", 0))
        except (FileNotFoundError, json.JSONDecodeError, ValueError):
            self.dir_version = 0

    def _persist_meta(self) -> None:
        tmp = self.meta_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"dir_version": self.dir_version}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, self.meta_path)

    def _bump_version(self, reason: str, extra: dict[str, Any] | None = None) -> int:
        self.dir_version += 1
        self._persist_meta()
        detail = {"reason": reason, "dir_version": self.dir_version}
        if extra:
            detail.update(extra)
        self._append_event("version", f"目录代际 +1 -> {self.dir_version}（{reason}）", detail)
        return self.dir_version

    def _append_event(self, kind: str, message: str, detail: dict[str, Any] | None = None) -> None:
        evt = {"ts": now_iso(), "kind": kind, "message": message, "detail": detail or {}}
        self.events.append(evt)
        try:
            with self.events_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(evt, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def public_config(self) -> dict[str, Any]:
        return {
            "service": "nfs-readdirplus-drill",
            "nfs_protocol": "NFSv3 (RFC 1813) READDIRPLUS/LOOKUP/READ 语义演练",
            "export_dir": str(self.export_dir),
            "state_dir": str(self.state_dir),
            "seed_dir": str(self.seed_dir),
            "default_policy": self.default_policy,
            "page_size_default": self.page_size,
            "page_size_max": MAX_PAGE_SIZE,
            "scenario": SCENARIO,
            "nfs_status": {str(k): v for k, v in NFS_STATUS_NAME.items()},
            "verifier_format": "8 字节 opaque，hex 传输；tag=00 代际令牌，tag=10 快照令牌",
        }

    def state_snapshot(self) -> dict[str, Any]:
        with self.lock:
            root_st = self._root_stat()
            return {
                "ok": True,
                "export_dir": str(self.export_dir),
                "dir_version": self.dir_version,
                "current_cookieverf": generation_verifier(self.dir_version),
                "root_fh": encode_fh(root_st.st_dev, root_st.st_ino),
                "root_fileid": root_st.st_ino,
                "entries": self._live_entries(),
                "snapshots": [
                    {
                        "seq": s.seq,
                        "verifier": s.verifier,
                        "scan_id": s.scan_id,
                        "created_at": s.created_at,
                        "dir_version_at_create": s.dir_version_at_create,
                        "names": [e["name"] for e in s.entries],
                        "count": len(s.entries),
                    }
                    for s in sorted(self.snapshots.values(), key=lambda x: x.seq, reverse=True)
                ],
                "events": list(self.events)[-40:],
            }

    # ------------------------------------------------------------- filesystem
    def _root_stat(self) -> os.stat_result:
        return os.stat(self.export_dir)

    def _root_fh(self) -> str:
        st = self._root_stat()
        return encode_fh(st.st_dev, st.st_ino)

    @staticmethod
    def _validate_name(name: Any) -> str:
        if not isinstance(name, str):
            raise SimHttpError(400, "文件名必须是字符串", NFS3ERR_INVAL)
        name = name.strip()
        if not name:
            raise SimHttpError(400, "文件名不能为空", NFS3ERR_INVAL)
        if name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
            raise SimHttpError(400, f"非法文件名: {name!r}（不允许路径分隔符或 . / ..）", NFS3ERR_INVAL)
        if len(name.encode("utf-8")) > 255:
            raise SimHttpError(400, f"文件名过长: {name!r}", NFS3ERR_NAMETOOLONG)
        return name

    def _path_for(self, name: str) -> Path:
        return self.export_dir / name

    def _entry_dict(self, name: str, cookie: int | None, st: os.stat_result) -> dict[str, Any]:
        return {
            "name": name,
            "fileid": st.st_ino,
            "cookie": cookie,
            "fh": encode_fh(st.st_dev, st.st_ino),
            "fh_bytes": FH_STRUCT.pack(FH_MAGIC, st.st_dev & UINT64_MASK, st.st_ino & UINT64_MASK).hex(),
            "attributes": _attr_dict(st),
        }

    def _live_entries(self) -> list[dict[str, Any]]:
        """按文件名字典序返回全部目录项，cookie 为 1-based 排序位置。"""
        names = sorted(os.listdir(self.export_dir))
        entries: list[dict[str, Any]] = []
        for i, name in enumerate(names):
            try:
                st = os.stat(self._path_for(name))
            except FileNotFoundError:
                continue
            entries.append(self._entry_dict(name, i + 1, st))
        return entries

    def _find_name_by_inode(self, dev: int, ino: int) -> str | None:
        for name in sorted(os.listdir(self.export_dir)):
            try:
                st = os.stat(self._path_for(name))
            except FileNotFoundError:
                continue
            if st.st_dev == dev and st.st_ino == ino:
                return name
        return None

    def _seed_from_disk(self) -> list[str]:
        """把 seed_dir 下的普通文件复制进导出目录（仅在目录为空时调用）。"""
        seeded: list[str] = []
        if not self.seed_dir.is_dir():
            self._append_event("seed", f"种子目录不存在，跳过播种: {self.seed_dir}")
            return seeded
        for src in sorted(self.seed_dir.iterdir()):
            if src.is_file() and not src.name.startswith("."):
                dst = self.export_dir / src.name
                shutil.copyfile(src, dst)
                seeded.append(src.name)
        self._append_event("seed", f"已播种样例文件: {', '.join(seeded) or '(空)'}", {"files": seeded})
        return seeded

    # ------------------------------------------------------------- NFS procs
    def readdirplus(
        self,
        cookie: int = 0,
        cookieverf: str | None = None,
        page_size: int | None = None,
        policy: str | None = None,
        dir_fh: str | None = None,
        dircount: int | None = None,
        maxcount: int | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            # --- 目录句柄校验（本演练只导出根目录） ---
            root_st = self._root_stat()
            root_dev_ino = (root_st.st_dev, root_st.st_ino)
            if dir_fh:
                dev, ino = decode_fh(dir_fh)
                if (dev, ino) != root_dev_ino:
                    raise NfsError(NFS3ERR_BADHANDLE, "dir 句柄不是本导出的根目录句柄")
            root_fh = encode_fh(*root_dev_ino)

            try:
                cookie_int = int(cookie)
            except (TypeError, ValueError) as exc:
                raise NfsError(NFS3ERR_INVAL, f"cookie 必须是整数: {cookie!r}") from exc
            if cookie_int < 0:
                raise NfsError(NFS3ERR_INVAL, "cookie 不能为负数")

            ps = int(page_size or self.page_size)
            if ps < 1:
                ps = 1
            if ps > MAX_PAGE_SIZE:
                ps = MAX_PAGE_SIZE

            kind, token_value = parse_verifier(cookieverf)

            # 首次扫描：cookie=0 且无 verifier
            if cookie_int == 0 and kind == "zero":
                pol = (policy or self.default_policy or POLICY_STRICT).strip().lower()
                if pol not in VALID_POLICIES:
                    raise NfsError(NFS3ERR_INVAL, f"未知 policy={policy!r}，可选 {VALID_POLICIES}")
                if pol == POLICY_SNAPSHOT:
                    return self._start_snapshot_scan(root_fh, ps, dircount, maxcount)
                return self._start_generation_scan(root_fh, ps, dircount, maxcount)

            # 续读：verifier 自带模式标签
            if kind == "zero":
                # cookie 非 0 却没有 verifier —— 成对游标缺失
                raise NfsError(NFS3ERR_BAD_COOKIE, "续读必须同时携带上一页返回的 cookieverf")

            if kind == "snap":
                snap = self.snapshots.get(token_value)
                if snap is None:
                    raise NfsError(
                        NFS3ERR_BAD_COOKIE,
                        f"快照 verifier seq={token_value} 不存在（进程重启或快照已回收），请从 cookie=0 重扫",
                    )
                return self._page_from_frozen(snap, cookie_int, ps, root_fh, dircount, maxcount)

            # kind == 'gen'
            if token_value != self.dir_version:
                raise NfsError(
                    NFS3ERR_BAD_COOKIE,
                    f"cookieverf 代际={token_value} 与当前目录代际={self.dir_version} 不一致："
                    "目录在分页之间发生了变更，旧游标失效，客户端应从 cookie=0 重新扫描",
                )
            entries = self._live_entries()
            return self._build_page(
                entries=entries,
                cookie=cookie_int,
                page_size=ps,
                verifier=generation_verifier(self.dir_version),
                verifier_mode="generation",
                root_fh=root_fh,
                scan_id=f"gen-{self.dir_version}",
                dir_version=self.dir_version,
                dircount=dircount,
                maxcount=maxcount,
                note="严格代际模式：verifier 绑定当前目录版本，变更即 BAD_COOKIE",
            )

    def _start_generation_scan(self, root_fh: str, ps: int, dircount, maxcount) -> dict[str, Any]:
        entries = self._live_entries()
        result = self._build_page(
            entries=entries,
            cookie=0,
            page_size=ps,
            verifier=generation_verifier(self.dir_version),
            verifier_mode="generation",
            root_fh=root_fh,
            scan_id=f"gen-{self.dir_version}-{uuid.uuid4().hex[:6]}",
            dir_version=self.dir_version,
            dircount=dircount,
            maxcount=maxcount,
            note="严格代际模式首页：cookieverf=当前目录代际；目录一旦变更，续读返回 NFS3ERR_BAD_COOKIE",
        )
        self._append_event(
            "scan",
            f"开始严格代际扫描 gen={self.dir_version} page_size={ps}，首页 {len(result['entries'])} 条",
            {"policy": "strict", "dir_version": self.dir_version, "page": result},
        )
        return result

    def _start_snapshot_scan(self, root_fh: str, ps: int, dircount, maxcount) -> dict[str, Any]:
        entries = self._live_entries()
        self.snap_seq += 1
        seq = self.snap_seq
        snap = Snapshot(
            seq=seq,
            verifier=snapshot_verifier(seq),
            created_at=now_iso(),
            dir_version_at_create=self.dir_version,
            entries=entries,
        )
        self.snapshots[seq] = snap
        # 简单回收：最多保留 32 个快照
        if len(self.snapshots) > 32:
            oldest = min(self.snapshots.values(), key=lambda s: s.seq)
            self.snapshots.pop(oldest.seq, None)
        result = self._build_page(
            entries=snap.entries,
            cookie=0,
            page_size=ps,
            verifier=snap.verifier,
            verifier_mode="snapshot",
            root_fh=root_fh,
            scan_id=snap.scan_id,
            dir_version=self.dir_version,
            snapshot_seq=seq,
            dircount=dircount,
            maxcount=maxcount,
            note="快照一致模式首页：整版目录已冻结；后续分页始终取自同一版，目录变更不影响旧游标",
        )
        self._append_event(
            "scan",
            f"开始快照扫描 snap#{seq}（冻结 {len(entries)} 条，gen={self.dir_version}）page_size={ps}",
            {"policy": "snapshot", "snapshot_seq": seq, "names": [e["name"] for e in entries]},
        )
        return result

    def _page_from_frozen(
        self, snap: Snapshot, cookie: int, ps: int, root_fh: str, dircount, maxcount
    ) -> dict[str, Any]:
        return self._build_page(
            entries=snap.entries,
            cookie=cookie,
            page_size=ps,
            verifier=snap.verifier,
            verifier_mode="snapshot",
            root_fh=root_fh,
            scan_id=snap.scan_id,
            dir_version=snap.dir_version_at_create,
            snapshot_seq=snap.seq,
            dircount=dircount,
            maxcount=maxcount,
            note=f"快照 #{snap.seq} 续读：列表取自冻结的同一版目录（创建时 gen={snap.dir_version_at_create}）",
        )

    def _build_page(
        self,
        entries: list[dict[str, Any]],
        cookie: int,
        page_size: int,
        verifier: str,
        verifier_mode: str,
        root_fh: str,
        scan_id: str,
        dir_version: int,
        dircount: int | None = None,
        maxcount: int | None = None,
        snapshot_seq: int | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        total = len(entries)
        if cookie > total:
            raise NfsError(
                NFS3ERR_BAD_COOKIE,
                f"cookie={cookie} 超出该版本目录末尾（共 {total} 条，合法边界 0..{total}）",
            )
        page = entries[cookie : cookie + page_size]
        consumed = cookie + len(page)
        eof = consumed >= total
        next_cookie = None if eof else consumed
        return {
            "status": NFS3_OK,
            "status_name": NFS_STATUS_NAME[NFS3_OK],
            "procedure": "READDIRPLUS",
            "rpc": {
                "program": "NFS_PROGRAM",
                "version": 3,
                "procedure_number": 18,  # NFSPROC3_READDIRPLUS
                "procedure": "READDIRPLUS",
            },
            "dir_fh": root_fh,
            "cookie": cookie,
            "cookieverf": verifier,
            "cookieverf_uint": int(verifier, 16),
            "verifier_mode": verifier_mode,
            "snapshot_seq": snapshot_seq,
            "scan_id": scan_id,
            "page_size": page_size,
            "dircount_hint": dircount,
            "maxcount_hint": maxcount,
            "entries": page,
            "returned": len(page),
            "total_in_version": total,
            "consumed": consumed,
            "eof": eof,
            "next_cookie": next_cookie,
            "dir_version": dir_version,
            "note": note,
            "nfs_error_help": {
                str(NFS3ERR_BAD_COOKIE): "cookie 与 cookieverf 不配对或目录版本已变；客户端应 cookie=0 重新 READDIRPLUS",
            },
        }

    def lookup(self, name: str) -> dict[str, Any]:
        with self.lock:
            name = self._validate_name(name)
            path = self._path_for(name)
            if not path.exists() and not path.is_symlink():
                raise NfsError(NFS3ERR_NOENT, f"LOOKUP: 目录中不存在名字 {name!r}")
            st = os.stat(path)
            entry = self._entry_dict(name, None, st)
            return {
                "status": NFS3_OK,
                "status_name": NFS_STATUS_NAME[NFS3_OK],
                "procedure": "LOOKUP",
                "dir_fh": self._root_fh(),
                "name": name,
                "entry": entry,
            }

    def read_by_fh(
        self, fh_hex: str, offset: int = 0, count: int | None = None
    ) -> dict[str, Any]:
        with self.lock:
            dev, ino = decode_fh(fh_hex)
            current_name = self._find_name_by_inode(dev, ino)
            if current_name is None:
                raise NfsError(
                    NFS3ERR_STALE,
                    f"句柄 (dev={dev}, ino={ino}) 对应的 inode 已不在导出目录中（可能已被删除）-> NFS3ERR_STALE",
                )
            path = self._path_for(current_name)
            st = os.stat(path)
            if count is None:
                count = MAX_READ_BYTES
            count = max(0, min(int(count), MAX_READ_BYTES))
            offset = max(0, int(offset))
            with open(path, "rb") as fh:
                fh.seek(offset)
                data = fh.read(count)
            full_size = st.st_size
            eof = offset + len(data) >= full_size
            try:
                text = data.decode("utf-8")
                text_utf8 = text
            except UnicodeDecodeError:
                text_utf8 = None
            return {
                "status": NFS3_OK,
                "status_name": NFS_STATUS_NAME[NFS3_OK],
                "procedure": "READ",
                "fh": fh_hex,
                "resolved_name": current_name,
                "handle_preserved": True,
                "fileid": st.st_ino,
                "offset": offset,
                "bytes_read": len(data),
                "count_requested": count,
                "size": full_size,
                "eof": eof,
                "data_b64": base64.b64encode(data).decode("ascii"),
                "text_utf8": text_utf8,
                "attributes": _attr_dict(st),
                "note": (
                    f"句柄解析到当前目录名 {current_name!r}（inode {st.st_ino} 未变）；"
                    "rename 只改目录项，故旧句柄读到的是原 inode 正文"
                ),
            }

    # ------------------------------------------------------------- mutations
    def rename(self, src: str, dst: str, overwrite: bool = False) -> dict[str, Any]:
        with self.lock:
            src = self._validate_name(src)
            dst = self._validate_name(dst)
            src_path = self._path_for(src)
            dst_path = self._path_for(dst)
            if not src_path.exists() and not src_path.is_symlink():
                raise SimHttpError(404, f"改名源 {src!r} 不存在", NFS3ERR_NOENT)
            if dst_path.exists() or dst_path.is_symlink():
                if not overwrite:
                    raise SimHttpError(
                        409, f"目标名 {dst!r} 已存在（NFS3ERR_EXIST）；如需覆盖请显式 overwrite=true",
                        NFS3ERR_EXIST,
                    )
            src_st = os.stat(src_path)
            src_fh = encode_fh(src_st.st_dev, src_st.st_ino)
            os.rename(src_path, dst_path)
            self._bump_version("rename", {"src": src, "dst": dst, "fh": src_fh, "fileid": src_st.st_ino})
            dst_st = os.stat(dst_path)
            return {
                "ok": True,
                "op": "RENAME",
                "src": src,
                "dst": dst,
                "old_handle": src_fh,
                "handle_after_rename": encode_fh(dst_st.st_dev, dst_st.st_ino),
                "handle_unchanged": encode_fh(dst_st.st_dev, dst_st.st_ino) == src_fh,
                "dst_entry": self._entry_dict(dst, None, dst_st),
                "dir_version": self.dir_version,
                "message": f"已改名 {src} -> {dst}；inode/句柄不变，目录代际 -> {self.dir_version}",
            }

    def create_file(self, name: str, content: str, encoding: str = "utf-8") -> dict[str, Any]:
        with self.lock:
            name = self._validate_name(name)
            path = self._path_for(name)
            if path.exists() or path.is_symlink():
                raise SimHttpError(
                    409, f"名字 {name!r} 已存在；新建要求 O_EXCL 语义（请改用写入接口覆盖，或先改名）",
                    NFS3ERR_EXIST,
                )
            if isinstance(content, str):
                data = content.encode(encoding or "utf-8")
            else:
                data = bytes(content)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
            except Exception:
                try:
                    path.unlink()
                except OSError:
                    pass
                raise
            st = os.stat(path)
            self._bump_version("create", {"name": name, "size": st.st_size, "fh": encode_fh(st.st_dev, st.st_ino)})
            return {
                "ok": True,
                "op": "CREATE",
                "name": name,
                "entry": self._entry_dict(name, None, st),
                "dir_version": self.dir_version,
                "message": f"已新建 {name}（{st.st_size} 字节，新 inode {st.st_ino}）；目录代际 -> {self.dir_version}",
            }

    def write_file(self, name: str, content: str) -> dict[str, Any]:
        with self.lock:
            name = self._validate_name(name)
            path = self._path_for(name)
            if not path.exists():
                raise SimHttpError(404, f"写入目标 {name!r} 不存在（新建请用 create）", NFS3ERR_NOENT)
            data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            with open(path, "wb") as fh:
                fh.write(data)
            st = os.stat(path)
            self._append_event("write", f"覆盖写入 {name}（{st.st_size} 字节，inode {st.st_ino} 不变）",
                               {"name": name, "size": st.st_size, "fileid": st.st_ino})
            return {
                "ok": True,
                "op": "WRITE",
                "name": name,
                "entry": self._entry_dict(name, None, st),
                "dir_version": self.dir_version,
                "message": f"已覆盖写入 {name}（{st.st_size} 字节）；文件内容变、目录项不变，目录代际不变",
            }

    def reset(self) -> dict[str, Any]:
        with self.lock:
            removed: list[str] = []
            for child in list(self.export_dir.iterdir()):
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
                removed.append(child.name)
            seeded = self._seed_from_disk()
            self.snapshots.clear()
            self.snap_seq = 0
            # 代际号单调递增，绝不回退：防止重置后旧 verifier 令牌意外“重新匹配”。
            self._bump_version("reset", {"removed": removed, "seeded": seeded})
            entries = self._live_entries()
            self._append_event("reset", f"样例目录已重置为 {seeded}，游标快照已清空", {"files": seeded})
            return {
                "ok": True,
                "reset": True,
                "removed": removed,
                "seeded": seeded,
                "dir_version": self.dir_version,
                "entries": entries,
                "message": f"已重置样例目录：{', '.join(seeded)}；所有游标快照已清空，目录代际 -> {self.dir_version}",
            }
