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
import errno
import json
import os
import shutil
import signal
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

# ---------------------------------------------------------------------------
# RENAME 覆盖事务与故障注入（可靠性演练）
# ---------------------------------------------------------------------------
# 覆盖式 rename（b -> c，且 c 已存在）在真实文件系统上是一次原子替换：
# os.rename 成功的瞬间，旧目标 c 的目录项即被源 b 的 inode 取代。若随后的
# 目录代际 meta.json 写盘失败/进程退出，朴素实现会留下“名字已换、旧 c 已丢、
# 代际未提交”的撕裂状态。这里用 write-ahead 事务把 rename 包成可回滚、可恢复
# 的序列：
#
#   prepared      建事务目录 + tx.json（记录 src/dst 的 dev/ino 与目标代际）
#   backup        对旧目标做硬链接备份 dst-old（同 inode，回滚后句柄不变）
#   swapped       os.rename(src, dst) 完成（覆盖已落盘），tx.json 记录该相位
#   committed     meta.json 新代际 durable 落盘、内存代际推进、清理事务目录
#
# 任意提交前失败 -> 在线回滚（c/b 各自回到原名、原 inode、原正文）；
# 进程在任意相位退出 -> 下次启动 _recover_rename_tx() 按磁盘实况收敛到
# “改名前状态”或“完整覆盖结果”二者之一，绝不保留中间态。
TX_DIRNAME = "rename_tx"
TX_FILE = "tx.json"
TX_BACKUP_NAME = "dst-old"

CRASH_POINT_BACKUP = "after_backup"   # 旧目标已硬链备份、源尚未改名时退出
CRASH_POINT_SWAP = "after_swap"       # 覆盖 rename 已落盘、代际提交前退出
CRASH_POINT_COMMIT = "after_commit"   # 代际已落盘、事务清理前退出
VALID_CRASH_POINTS = (CRASH_POINT_BACKUP, CRASH_POINT_SWAP, CRASH_POINT_COMMIT)


class FaultInjector:
    """演练专用故障开关（内存态，进程重启自动解除武装）。

    仅用于本地演练台的“代际写盘失败 / 中途退出”自测与网页演示；可通过环境
    变量 ``NFS_ENABLE_FAULTS=0`` 完全关闭调试接口。
    """

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = bool(enabled)
        self._lock = threading.Lock()
        self.meta_write_fail_once = False
        self.crash_point: str | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "meta_write_fail_once": self.meta_write_fail_once,
                "crash_point": self.crash_point,
                "valid_crash_points": list(VALID_CRASH_POINTS),
            }

    def configure(self, body: dict[str, Any]) -> dict[str, Any]:
        if not self.enabled:
            raise SimHttpError(404, "故障注入未启用（NFS_ENABLE_FAULTS=0）", NFS3ERR_NOTSUPP)
        with self._lock:
            if body.get("clear"):
                self.meta_write_fail_once = False
                self.crash_point = None
            if "meta_write_fail_once" in body:
                self.meta_write_fail_once = bool(body.get("meta_write_fail_once"))
            if "crash" in body:
                point = body.get("crash")
                if point in (None, "", "none"):
                    self.crash_point = None
                else:
                    if point not in VALID_CRASH_POINTS:
                        raise SimHttpError(
                            400,
                            f"未知崩溃点 {point!r}，可选 {list(VALID_CRASH_POINTS)}",
                            NFS3ERR_INVAL,
                        )
                    self.crash_point = str(point)
        return self.status()

    def consume_meta_write_fault(self) -> bool:
        """一次性消费“meta 写盘失败”开关；返回本次是否应注入写盘故障。"""
        with self._lock:
            armed = self.meta_write_fail_once
            self.meta_write_fail_once = False
            return armed

    def maybe_crash(self, point: str) -> None:
        """到达指定事务相位且崩溃开关已武装时，立即 SIGKILL 自身。

        不发送任何 HTTP 回包，模拟服务中途退出；事务已落盘的相位由重启恢复处理。
        """
        if not self.enabled:
            return
        with self._lock:
            armed = self.crash_point == point
            if armed:
                self.crash_point = None
        if armed:
            # SIGKILL 不可捕获；os._exit 仅为极端情况下的兜底。
            try:
                os.kill(os.getpid(), signal.SIGKILL)
            finally:
                os._exit(137)


class NfsError(Exception):
    """NFS 过程级错误：RPC 本身成功，NFS 回复携带非 0 status（如 BAD_COOKIE）。"""

    def __init__(self, nfs_status: int, message: str):
        super().__init__(message)
        self.nfs_status = nfs_status
        self.status_name = NFS_STATUS_NAME.get(nfs_status, f"NFS3ERR_{nfs_status}")


class SimHttpError(Exception):
    """Web/操作级错误：映射为合适的 HTTP 状态码，同时携带 NFS 状态码。"""

    def __init__(
        self,
        http_status: int,
        message: str,
        nfs_status: int = NFS3ERR_INVAL,
        extra: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.http_status = http_status
        self.nfs_status = nfs_status
        self.extra = extra or {}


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
        self.tx_root = self.state_dir / TX_DIRNAME
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.export_dir.mkdir(parents=True, exist_ok=True)

        faults_enabled = os.environ.get("NFS_ENABLE_FAULTS", "1").strip().lower() not in (
            "0", "false", "no", "off",
        )
        self.faults = FaultInjector(enabled=faults_enabled)

        self.dir_version = 0
        self._load_meta()

        self.snapshots: dict[int, Snapshot] = {}
        self.snap_seq = 0
        self.events: deque[dict[str, Any]] = deque(maxlen=120)

        # 启动恢复：先收敛上次进程中途退出遗留的 RENAME 事务，保证数据卷上
        # 只会是“改名前状态”或“完整覆盖结果”，不存在中间撕裂态。
        self._recover_rename_tx()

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
            "fault_injection_enabled": self.faults.enabled,
        })

    # ------------------------------------------------------------------ state
    def _load_meta(self) -> None:
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
            self.dir_version = int(data.get("dir_version", 0))
        except (FileNotFoundError, json.JSONDecodeError, ValueError):
            self.dir_version = 0

    def _write_meta_file(self, version: int) -> None:
        """把目录代际原子落盘（tmp + fsync + rename + 目录 fsync）。

        故障注入开关武装时，这里抛出模拟的 EIO，且不会改动既有 meta.json，
        从而可确定性复现“目录代际写盘失败”。
        """
        if self.faults.consume_meta_write_fault():
            raise OSError(
                errno.EIO,
                "注入故障：目录代际 meta.json 写盘失败（fault=meta_write_fail_once）",
            )
        tmp = self.meta_path.with_suffix(".json.tmp")
        payload = json.dumps({"dir_version": int(version)}, ensure_ascii=False, indent=2)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.meta_path)
        # fsync 状态目录，保证 rename 后的 meta.json 目录项也落盘。
        try:
            dfd = os.open(self.state_dir, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass

    def _persist_meta(self) -> None:
        self._write_meta_file(self.dir_version)

    def _commit_version(
        self, new_version: int, reason: str, extra: dict[str, Any] | None = None
    ) -> int:
        """先 durable 写 meta.json，成功后才推进内存代际并追加事件。

        这样写盘失败时 ``self.dir_version`` 保持旧值，旧 strict 游标 verifier
        仍然匹配——配合 rename 事务回滚即可保证“改名失败后旧游标照常续读”。
        """
        self._write_meta_file(new_version)
        self.dir_version = int(new_version)
        detail = {"reason": reason, "dir_version": self.dir_version}
        if extra:
            detail.update(extra)
        self._append_event(
            "version", f"目录代际 +1 -> {self.dir_version}（{reason}）", detail
        )
        return self.dir_version

    def _bump_version(self, reason: str, extra: dict[str, Any] | None = None) -> int:
        return self._commit_version(self.dir_version + 1, reason, extra)

    # ------------------------------------------------- rename tx / recovery
    def _write_tx(self, tx_dir: Path, record: dict[str, Any]) -> None:
        """原子写事务记录（tmp + replace），崩溃后要么读到旧相位要么读到新相位。"""
        tx_dir.mkdir(parents=True, exist_ok=True)
        tmp = tx_dir / f"{TX_FILE}.tmp"
        tmp.write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, tx_dir / TX_FILE)

    @staticmethod
    def _inode_of(path: Path) -> int | None:
        try:
            return os.stat(path).st_ino
        except OSError:
            return None

    def _restore_dst_after_failure(
        self, rec: dict[str, Any], tx_dir: Path
    ) -> list[str]:
        """尽力把一次失败/中断的覆盖 rename 还原到改名前状态。

        - 源 b 的 inode 在交换后位于 dst(c)：先把它 rename 回 src(b)；
        - 旧目标 c 的 inode 由事务目录里的硬链接备份 dst-old 保留：把备份
          rename/replace 回 dst(c)，inode/句柄与改名前完全一致。
        返回执行过的恢复动作描述列表。
        """
        actions: list[str] = []
        src = self._path_for(rec["src"])
        dst = self._path_for(rec["dst"])
        backup = tx_dir / TX_BACKUP_NAME
        src_ino = rec.get("src_ino")
        dst_ino = rec.get("dst_ino")

        # 1) 若源 inode 此刻停在目标名上，先把它移回源名（撤销交换的 src->dst 半程）。
        if self._inode_of(dst) == src_ino and self._inode_of(src) != src_ino:
            os.rename(dst, src)
            actions.append(f"已把源 inode {src_ino} 从 {rec['dst']} 移回 {rec['src']}")

        # 2) 把旧目标 inode 的备份还原到目标名。
        dst_now = self._inode_of(dst)
        backup_ino = self._inode_of(backup)
        if dst_ino is not None and dst_now != dst_ino:
            if backup_ino == dst_ino:
                os.replace(backup, dst)
                actions.append(
                    f"已用硬链接备份把旧目标 {rec['dst']} 的 inode {dst_ino} 还原（句柄不变）"
                )
            elif backup.exists():
                # 跨文件系统降级为拷贝备份：内容可还原，但 inode/句柄会变。
                shutil.copyfile(backup, dst)
                actions.append(
                    f"备份为拷贝模式，已还原 {rec['dst']} 正文（注意：inode/句柄为新值）"
                )
            else:
                raise OSError(
                    errno.EIO,
                    f"事务回滚失败：{rec['dst']} 的旧 inode {dst_ino} 备份不存在，"
                    "且目标名当前不是该 inode",
                )
        elif dst_now == dst_ino and backup.exists():
            # 目标本来就还是旧 inode（崩溃在备份阶段、交换之前），仅需丢弃备份链接。
            actions.append(f"{rec['dst']} 仍为原 inode {dst_ino}，无需还原")
        return actions

    def _recover_rename_tx(self) -> list[dict[str, Any]]:
        """启动时恢复所有未完成的 RENAME 事务，使数据卷收敛到两种合法状态之一。"""
        recovered: list[dict[str, Any]] = []
        if not self.tx_root.is_dir():
            return recovered
        for tx_dir in sorted(self.tx_root.iterdir()):
            if not tx_dir.is_dir():
                continue
            rec_path = tx_dir / TX_FILE
            try:
                rec = json.loads(rec_path.read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError, OSError) as exc:
                self._append_event(
                    "recovery",
                    f"发现无法解析的 rename 事务目录 {tx_dir.name}：{exc}；保守清理",
                    {"tx_dir": str(tx_dir)},
                )
                shutil.rmtree(tx_dir, ignore_errors=True)
                continue
            try:
                action = self._recover_one_tx(tx_dir, rec)
                recovered.append({"op_id": rec.get("op_id"), "action": action})
                self._append_event(
                    "recovery",
                    f"启动恢复 RENAME 事务 {rec.get('op_id', tx_dir.name)}：{action}",
                    {"rec": rec, "action": action},
                )
            except Exception as exc:  # noqa: BLE001 - 恢复失败也要记录，避免阻断启动
                self._append_event(
                    "recovery",
                    f"RENAME 事务 {rec.get('op_id', tx_dir.name)} 恢复异常：{exc}",
                    {"rec": rec, "error": str(exc)},
                )
            finally:
                shutil.rmtree(tx_dir, ignore_errors=True)
        return recovered

    def _recover_one_tx(self, tx_dir: Path, rec: dict[str, Any]) -> str:
        src = self._path_for(rec["src"])
        dst = self._path_for(rec["dst"])
        src_ino = rec.get("src_ino")
        dst_ino = rec.get("dst_ino")
        dst_now = self._inode_of(dst)
        src_now = self._inode_of(src)
        swapped = dst_now is not None and src_ino is not None and dst_now == src_ino

        if swapped:
            # 磁盘上覆盖结果已经成立（源 inode 已在目标名下）-> 向前完成提交：
            # 把目标代际 durable 补上，然后清理备份（旧目标 inode 随之不可解析 -> STALE）。
            new_version = int(rec.get("new_version", self.dir_version + 1))
            if self.dir_version < new_version:
                self._write_meta_file(new_version)
                self.dir_version = new_version
            return (
                f"roll-forward：{rec['src']}->{rec['dst']} 的覆盖已在磁盘生效"
                f"（{rec['dst']} inode={dst_now} 即源 inode），代际补齐为 {self.dir_version}；"
                "完整覆盖结果成立，旧目标句柄将返回 NFS3ERR_STALE"
            )

        # 交换未生效或回滚半途中断 -> 向后回滚到改名前状态。
        actions = self._restore_dst_after_failure(rec, tx_dir)
        if src_now != src_ino and self._inode_of(src) != src_ino:
            raise OSError(
                errno.EIO,
                f"恢复后源 {rec['src']} inode={self._inode_of(src)} 与事务记录 {src_ino} 不符",
            )
        return "rollback：" + "；".join(actions) + "；两份文件恢复原名/原句柄/原正文"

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
                raise SimHttpError(
                    404, f"改名源 {src!r} 不存在（NFS3ERR_NOENT）", NFS3ERR_NOENT
                )

            dst_exists = dst_path.exists() or dst_path.is_symlink()
            if dst_exists and not overwrite:
                dst_st = os.stat(dst_path)
                raise SimHttpError(
                    409,
                    f"目标名 {dst!r} 已存在（NFS3ERR_EXIST=17）；"
                    "覆盖改名是显式操作，请在网页勾选「允许覆盖目标」或传 overwrite=true。"
                    "未显式授权时不会改动目标文件。",
                    NFS3ERR_EXIST,
                    extra={
                        "overwrite_required": True,
                        "src": src,
                        "dst": dst,
                        "dst_handle": encode_fh(dst_st.st_dev, dst_st.st_ino),
                        "dst_fileid": dst_st.st_ino,
                        "nfs_status": NFS3ERR_EXIST,
                    },
                )

            src_st = os.stat(src_path)
            src_dev, src_ino = src_st.st_dev, src_st.st_ino
            src_fh = encode_fh(src_dev, src_ino)
            dst_old_fh = None
            dst_old_ino = None
            backup_mode = None
            if dst_exists:
                dst_st = os.stat(dst_path)
                dst_dev, dst_old_ino = dst_st.st_dev, dst_st.st_ino
                dst_old_fh = encode_fh(dst_dev, dst_old_ino)

            op_id = uuid.uuid4().hex
            tx_dir = self.tx_root / op_id
            tx_dir.mkdir(parents=True, exist_ok=True)
            record: dict[str, Any] = {
                "op_id": op_id,
                "kind": "rename-overwrite" if dst_exists else "rename",
                "src": src,
                "dst": dst,
                "src_dev": src_dev,
                "src_ino": src_ino,
                "dst_dev": (os.stat(dst_path).st_dev if dst_exists else None),
                "dst_ino": dst_old_ino,
                "overwrite": bool(dst_exists),
                "backup_mode": None,
                "base_version": self.dir_version,
                "new_version": self.dir_version + 1,
                "phase": "prepared",
                "created_at": now_iso(),
            }
            self._write_tx(tx_dir, record)

            try:
                # 相位 1：覆盖场景先硬链接备份旧目标 inode（回滚后句柄/正文原样保留）。
                if dst_exists:
                    backup_path = tx_dir / TX_BACKUP_NAME
                    try:
                        os.link(dst_path, backup_path)
                        backup_mode = "link"
                    except OSError as exc:
                        if exc.errno in (errno.EXDEV, errno.EPERM, errno.ENOSYS, errno.EACCES):
                            # 状态目录与导出目录不在同一文件系统等降级情形：
                            # 退化为拷贝备份（可还原正文，但回滚后目标是新 inode/新句柄）。
                            shutil.copy2(dst_path, backup_path)
                            backup_mode = "copy"
                        else:
                            raise
                    record["backup_mode"] = backup_mode
                    record["phase"] = "backup"
                    self._write_tx(tx_dir, record)
                    self.faults.maybe_crash(CRASH_POINT_BACKUP)

                # 相位 2：真正的目录项交换（Linux rename 对已存在文件是原子替换）。
                os.rename(src_path, dst_path)
                record["phase"] = "swapped"
                self._write_tx(tx_dir, record)
                self.faults.maybe_crash(CRASH_POINT_SWAP)

                # 相位 3：目录代际 durable 提交。写盘失败会抛 OSError，
                # 此时内存代际尚未推进，下面的 except 会在线回滚整个改名。
                self._commit_version(
                    record["new_version"],
                    "rename",
                    {
                        "src": src,
                        "dst": dst,
                        "fh": src_fh,
                        "fileid": src_ino,
                        "overwrite": bool(dst_exists),
                        "op_id": op_id,
                        "replaced_dst_fileid": dst_old_ino,
                        "replaced_dst_handle": dst_old_fh,
                    },
                )
                self.faults.maybe_crash(CRASH_POINT_COMMIT)

                record["phase"] = "committed"
                self._write_tx(tx_dir, record)
            except BaseException as exc:
                # 任何提交前失败（含注入的 meta 写盘失败）：在线回滚到改名前。
                rollback_actions: list[str] = []
                try:
                    rollback_actions = self._restore_dst_after_failure(record, tx_dir)
                except Exception as rb_exc:  # noqa: BLE001
                    self._append_event(
                        "recovery",
                        f"rename {src}->{dst} 失败后在线回滚又出错：{rb_exc}；"
                        "遗留事务将在下次启动时由恢复流程处理",
                        {"op_id": op_id, "error": str(rb_exc)},
                    )
                finally:
                    shutil.rmtree(tx_dir, ignore_errors=True)
                self._append_event(
                    "rename-failed",
                    f"RENAME {src} -> {dst} 失败并已回滚（op={op_id}）：{exc}；"
                    + ("；".join(rollback_actions) or "交换未发生"),
                    {
                        "op_id": op_id,
                        "src": src,
                        "dst": dst,
                        "error": str(exc),
                        "rolled_back": True,
                        "rollback_actions": rollback_actions,
                        "dir_version": self.dir_version,
                    },
                )
                raise SimHttpError(
                    500,
                    f"RENAME {src} -> {dst} 失败：{exc}。事务已回滚，"
                    f"{src} 与 {dst} 各自保留原名、原句柄（inode）与正文，"
                    "旧 strict 游标仍可续读；请检查状态卷写盘后重试。",
                    NFS3ERR_IO,
                    extra={
                        "rolled_back": True,
                        "op_id": op_id,
                        "src": src,
                        "dst": dst,
                        "fault": type(exc).__name__,
                        "rollback_actions": rollback_actions,
                        "dir_version": self.dir_version,
                    },
                ) from exc

            # 相位 4：提交完成，清理事务目录（硬链接备份随之删除，旧目标 inode
            # 在导出目录中彻底不可解析 -> 其句柄 READ 返回 NFS3ERR_STALE）。
            shutil.rmtree(tx_dir, ignore_errors=True)
            dst_st = os.stat(dst_path)
            dst_fh = encode_fh(dst_st.st_dev, dst_st.st_ino)
            result: dict[str, Any] = {
                "ok": True,
                "op": "RENAME",
                "op_id": op_id,
                "src": src,
                "dst": dst,
                "overwrite": bool(dst_exists),
                "backup_mode": backup_mode,
                "old_handle": src_fh,
                "handle_after_rename": dst_fh,
                "handle_unchanged": dst_fh == src_fh,
                "dst_entry": self._entry_dict(dst, None, dst_st),
                "dir_version": self.dir_version,
                "rolled_back": False,
                "message": (
                    f"已{'覆盖' if dst_exists else ''}改名 {src} -> {dst}；"
                    f"源 inode/句柄不变（{src_fh[:24]}…），目录代际 -> {self.dir_version}"
                ),
            }
            if dst_exists:
                result["replaced_target"] = {
                    "name": dst,
                    "old_handle": dst_old_fh,
                    "old_fileid": dst_old_ino,
                    "handle_read_after": "NFS3ERR_STALE",
                    "note": (
                        f"目标 {dst!r} 原 inode {dst_old_ino} 已被源 inode {src_ino} 原子替换；"
                        "事务备份清理后，原目标句柄在导出目录中找不到 (dev,ino)，"
                        "READ 返回 NFS3ERR_STALE(70)"
                    ),
                }
                self._append_event(
                    "rename",
                    f"覆盖改名成功 {src} -> {dst}（op={op_id}）："
                    f"源句柄在 {dst} 名下读到源正文；原目标 inode {dst_old_ino} 句柄 -> STALE；"
                    f"目录代际 -> {self.dir_version}",
                    {
                        "op_id": op_id,
                        "src": src,
                        "dst": dst,
                        "src_fh": src_fh,
                        "src_fileid": src_ino,
                        "replaced_dst_handle": dst_old_fh,
                        "replaced_dst_fileid": dst_old_ino,
                        "dir_version": self.dir_version,
                    },
                )
            return result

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
