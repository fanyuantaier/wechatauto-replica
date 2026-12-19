# -*- coding: utf-8 -*-
"""WCDB WAL 快路径（只读、可回退）。

微信 4.x 的 WCDB 在 checkpoint 之前，新消息已经写进 ``-wal`` 并提交，
主库文件还没更新。只读主库要等 checkpoint（实测约 10 秒）才能看到。
本模块按 WCDB/SQLite 的 wal-index（``-shm``）语义，直接读取并校验
**已提交**的 WAL 帧，把其中的加密页交给调用方解密后 patch 到已解密缓存。

格式依据（Tencent/wcdb，BSD-3-Clause，见仓库根 NOTICE，``src/common/repair/parse/``）：
- ``-shm``：48 字节 Header（偏移 0 与 48 各一份）+ CheckpointInfo
  （偏移 96）。version@0、maxFrame@16、salt@32（两个 u32 按大端组装）、
  backfill@96。
- ``-wal`` 头 32 字节：magic 0x377f0682、page_size@8、salt@16:24、
  checksum@24:32。头校验和覆盖 [0:24]；``native = (magic & 1) ==
  host_is_big_endian``。
- 帧头 24 字节：pgno@0、truncate/commit@4、salt@8:16、checksum@16:24。
  帧 salt 必须等于 **shm 的 salt**（WCDB 会保留旧世代帧，文件尾部 salt
  经常与 shm 不一致）。累计校验和 = 上一帧 checksum 依次滚过帧头 [0:8]
  + **加密页原始字节**（本机字节序）。
- 只应用最后一个 ``truncate != 0`` 的 commit 帧之前的页；未提交尾部
  丢弃；同一页取最新已提交帧。

安全边界：
- 只读源 ``-shm`` / ``-wal``；本模块从不写微信源文件。
- 任何头/盐/校验和/长度异常都返回 ``None``，由调用方回退旧逻辑；
  绝不返回猜测数据。
- 增量扫描缓存只保存**已校验**的状态；salt/backfill 变化即重置；
  缓存命中同时要求 WAL 文件 ``mtime_ns/size`` 未变，WAL 改写必重扫。
- shm 内容指纹用原始 136 字节的 SHA-256（Windows 上 mmap 更新不会改
  ``-shm`` 的 mtime/size，不能用 stat 当签名）。

行为约定：
- shm 合法且扫描成功时（包括“没有新提交帧”的空结果）以快路径为准，
  不再调用旧 ``_merge_wal`` 的“找不到 commit 帧时全合并 salt 匹配帧”
  兼容分支；只有 shm 缺失/损坏、帧校验失败或快路径 patch 失败才回退
  旧路径。
"""
from __future__ import annotations

import hashlib
import os
import struct
import sys
import threading
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Tuple

from wechatauto.logger import wxlog

SHM_VERSION = 3007000
SHM_HEADER_SZ = 48
SHM_CKPT_OFFSET = 96
SHM_MIN_SIZE = 136
SHM_FP_SIZE = 100  # 两份 Header(0..96) + backfill(96..100)；其后 aReadMark/aLock 易变，不进指纹
WAL_MAGIC_BASE = 0x377F0682
WAL_VERSION = 3007000
WAL_HEADER_SZ = 32
FRAME_HEADER_SZ = 24
DEFAULT_PAGE_SZ = 4096
MAX_PAGES = (1 << 31) - 1  # SQLite PAGER_MAX_PGNO 上限，防坏 truncate 造巨额文件
_MASK32 = 0xFFFFFFFF

SQLITE_HDR = b"SQLite format 3\x00"


@dataclass(frozen=True)
class ShmState:
    """已校验的 wal-index（shm）关键状态。"""

    version: int
    page_size: int
    max_frame: int
    salt: Tuple[int, int]
    backfill: int
    page_count: int
    change: int
    is_init: int
    big_end_checksum: int


@dataclass(frozen=True)
class ScanResult:
    """一次快路径扫描的结果（pages 为解密后的 SQLite 页）。

    ``committed_advanced`` 表示**本次调用新扫描的帧里**至少出现了一个
    commit 帧。增量扫描只遇到未提交尾部时为 False：pages 是上一轮已提交
    页的副本，调用方无需重复 patch。
    """

    pages: Dict[int, bytes]
    truncate: int
    salt: Tuple[int, int]
    max_frame: int
    backfill: int
    page_size: int
    committed_advanced: bool = False
    page_count: int = 0
    shm_fp: str = ""


@dataclass
class _ScanState:
    """增量扫描缓存：已校验到 max_frame 的链状态。"""

    salt: Tuple[int, int]
    backfill: int
    max_frame: int
    checksum: Tuple[int, int]
    committed: Dict[int, bytes]
    pending: Dict[int, bytes]
    truncate: int
    wal_mtime_ns: int
    wal_size: int


_CACHE: Dict[Tuple[str, str, str], _ScanState] = {}
_CACHE_LOCKS: Dict[Tuple[str, str, str], threading.Lock] = {}
_CACHE_GUARD = threading.Lock()
_CACHE_MAX_ENTRIES = 64  # 进程内最多缓存 64 个库的 WAL 扫描状态（多账号长跑防膨胀）


def clear_cache() -> None:
    """清空增量扫描缓存（测试/排障用；生产不需要调用）。"""
    with _CACHE_GUARD:
        _CACHE.clear()


def _cache_key(db_path: str, wal_path: str, key: bytes) -> Tuple[str, str, str]:
    # key 也进缓存键：同一路径换密钥后，绝不能复用旧 key 解出的页。
    return (os.path.normcase(os.path.abspath(db_path)),
            os.path.normcase(os.path.abspath(wal_path)),
            hashlib.sha256(key).hexdigest()[:32])


def _key_lock(key: Tuple[str, str, str]) -> threading.Lock:
    with _CACHE_GUARD:
        lock = _CACHE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CACHE_LOCKS[key] = lock
        return lock


def _parse_shm(raw: bytes) -> Optional[ShmState]:
    """解析 136 字节 wal-index 头（字段/两份 Header 一致性校验）。"""
    if len(raw) < SHM_MIN_SIZE:
        return None
    try:
        version, _unused, change = struct.unpack_from("<III", raw, 0)
        is_init = raw[12]
        big_end = raw[13]
        page_raw = struct.unpack_from("<H", raw, 14)[0]
        max_frame, page_count = struct.unpack_from("<II", raw, 16)
        salt = struct.unpack_from(">II", raw, 32)
        backfill = struct.unpack_from("<I", raw, SHM_CKPT_OFFSET)[0]
        # 第二份 Header（偏移 48）的关键字段必须一致。
        version2 = struct.unpack_from("<I", raw, SHM_HEADER_SZ)[0]
        max_frame2 = struct.unpack_from("<I", raw, SHM_HEADER_SZ + 16)[0]
        salt2 = struct.unpack_from(">II", raw, SHM_HEADER_SZ + 32)
    except (struct.error, IndexError):
        return None

    if version != SHM_VERSION or version2 != SHM_VERSION:
        return None
    if is_init != 1:
        return None
    if max_frame2 != max_frame or salt2 != salt:
        return None
    if max_frame > MAX_PAGES or backfill > MAX_PAGES or page_count > MAX_PAGES:
        return None

    page_size = 65536 if page_raw == 1 else page_raw
    if page_size < 512 or page_size > 65536 or (page_size & (page_size - 1)):
        return None

    return ShmState(
        version=version,
        page_size=page_size,
        max_frame=max_frame,
        salt=(salt[0], salt[1]),
        backfill=backfill,
        page_count=page_count,
        change=change,
        is_init=is_init,
        big_end_checksum=big_end,
    )


def _read_shm_stable(shm_path: str):
    """读 shm 状态及内容指纹；连续两次读取不一致则返回 None。

    不用 ``-shm`` 的 mtime/size 作为签名：Windows 上 SQLite 经内存映射
    更新 shm，内容变了 mtime/size 也可能完全不变。这里用前 100 字节
    （两份 Header + backfill；其后是易变的 aReadMark/aLock）的 SHA-256
    指纹；两次读取加两份 Header 一致性用于识别撕裂读。
    """
    try:
        with open(shm_path, "rb") as f:
            raw1 = f.read(SHM_MIN_SIZE)
            f.seek(0)
            raw2 = f.read(SHM_MIN_SIZE)
    except OSError:
        return None
    if len(raw1) < SHM_MIN_SIZE or raw1[:SHM_FP_SIZE] != raw2[:SHM_FP_SIZE]:
        return None
    shm = _parse_shm(raw1)
    if shm is None:
        return None
    return shm, hashlib.sha256(raw1[:SHM_FP_SIZE]).hexdigest()


def read_shm_snapshot(shm_path: str):
    """带内容指纹的一致性 shm 快照：返回 ``(ShmState, sha256_hex)`` 或 None。"""
    return _read_shm_stable(shm_path)


def shm_fingerprint(shm_path: str) -> str:
    """只算 shm 头内容指纹（不校验）；不存在/读不到返回 ``"-"``。

    用于 stamp 的缓存失效判定：Windows 的 mmap 更新不会改 mtime/size。
    """
    try:
        with open(shm_path, "rb") as f:
            raw = f.read(SHM_MIN_SIZE)
    except OSError:
        return "-"
    # 只取 Header+backfill 前缀：aReadMark/aLock 等读锁区易变，正常打开/关闭
    # 连接就会改动，纳入指纹会造成无意义重建或扫描中途误判变化。
    return hashlib.sha256(raw[:SHM_FP_SIZE]).hexdigest()


def read_shm(shm_path: str) -> Optional[ShmState]:
    """读取并校验 ``-shm`` 的 136 字节 wal-index 头。

    只读 136 字节；任何字段越界/版本不符/两份头关键字段不一致都返回
    ``None``。两份头一致性检查用于识别「正在被 SQLite 更新」的撕裂读：
    此时保守回退旧逻辑，下一轮再试。
    """
    try:
        with open(shm_path, "rb") as f:
            raw = f.read(SHM_MIN_SIZE)
    except OSError:
        return None
    return _parse_shm(raw)


def _is_native_checksum(magic: int) -> bool:
    """WAL magic 的 bit0 == SQLITE_BIGENDIAN 时使用本机字节序。"""
    host_big_endian = 1 if sys.byteorder == "big" else 0
    return (magic & 1) == host_big_endian


def checksum_bytes(data, seed: Tuple[int, int] = (0, 0),
                   native: bool = True) -> Tuple[int, int]:
    """SQLite WAL 累计校验和（s1/s2 滚过 8 字节块）。

    ``native=True`` 时按本机 u32 读取；否则按相反字节序读取。长度不足
    8 字节的尾部按 8 字节补零（WAL 头 24B / 帧头 8B / 页 4096B 均为 8
    的倍数，此分支只作防御）。
    """
    s1, s2 = seed
    n = len(data)
    if n == 0:
        return s1, s2
    full = n & ~7
    if native:
        try:
            words = memoryview(data)[:full].cast("I")
        except (TypeError, ValueError):
            words = None
    else:
        words = None

    if words is not None:
        # 本机 u32 视图：每轮消费两个 u32（8 字节）。
        for i in range(0, len(words) - 1, 2):
            s1 = (s1 + words[i] + s2) & _MASK32
            s2 = (s2 + words[i + 1] + s1) & _MASK32
    else:
        if native:
            fmt = "<II" if sys.byteorder == "little" else ">II"
        else:
            fmt = ">II" if sys.byteorder == "little" else "<II"
        for off in range(0, full, 8):
            a, b = struct.unpack_from(fmt, data, off)
            s1 = (s1 + a + s2) & _MASK32
            s2 = (s2 + b + s1) & _MASK32

    rem = n - full
    if rem:
        tail = bytes(data[full:]) + b"\x00" * (8 - rem)
        if native:
            fmt = "<II" if sys.byteorder == "little" else ">II"
        else:
            fmt = ">II" if sys.byteorder == "little" else "<II"
        a, b = struct.unpack(fmt, tail)
        s1 = (s1 + a + s2) & _MASK32
        s2 = (s2 + b + s1) & _MASK32
    return s1, s2


def _default_decrypt_page(key: bytes, raw: bytes, pgno: int) -> bytes:
    """默认调用 ``db._decrypt_page``（延迟导入避免循环依赖）。"""
    from .db import _decrypt_page
    return _decrypt_page(key, raw, pgno)


def apply_pages_to_file(path: str, pages: Dict[int, bytes], truncate: int,
                        page_size: int = DEFAULT_PAGE_SZ,
                        plaintext_header: bool = False,
                        max_pages: Optional[int] = None) -> int:
    """把解密页 patch 进普通 SQLite 文件，并按 commit 的 truncate 调整大小。

    同时把 page1 头部的「数据库页数」(@28) 改成最终页数，避免文件大小与
    SQLite 头不一致。返回最终页数。调用方负责在临时副本上执行并在校验
    通过后原子替换。

    ``plaintext_header=True`` 对应 48 字节 key 的 SQLCipher 明文头模式：
    页 1 前 16 字节是明文头（不一定等于标准 SQLite magic），用
    [16:18] == 4096 页大小且 [18:20] 为 rollback(\\x01\\x01) 或
    WAL(\\x02\\x02) 格式版本兜底校验。

    ``max_pages`` 是调用方给出的合法页数上界（含当前缓存页数、
    ``shm.page_count``、本次待写页号）：WCDB 的 commit.truncate 若残留
    旧世代的大值，这里直接拒绝，避免把缓存扩展成异常大文件。
    """
    if page_size != DEFAULT_PAGE_SZ:
        raise ValueError("wal_fastpath 只支持 4096 字节页")
    if truncate < 0 or truncate > MAX_PAGES:
        raise ValueError("非法 truncate: %r" % (truncate,))
    if max_pages is not None and (max_pages < 0 or max_pages > MAX_PAGES):
        raise ValueError("非法 max_pages: %r" % (max_pages,))
    for pgno, page in pages.items():
        if pgno < 1 or pgno > MAX_PAGES:
            raise ValueError("非法页号: %r" % (pgno,))
        if len(page) != page_size:
            raise ValueError("页 %d 长度异常: %d" % (pgno, len(page)))

    with open(path, "r+b") as f:
        size = os.fstat(f.fileno()).st_size
        current_pages = (size + page_size - 1) // page_size

        if truncate > 0:
            final_pages = truncate
        else:
            final_pages = max(current_pages, max(pages) if pages else 0)
        if final_pages <= 0:
            raise ValueError("最终页数为 0")

        # 安全护栏：WCDB 环形 WAL 的 commit.truncate 在部分版本里可能是旧
        # 世代的小值（实测 message_0.db 被截到 128 页，31MB 主库缓存直接
        # 判损坏）。缓存补丁只允许增长，绝不在当前缓存基础上缩小；真正的
        # shrink 由下一次全量解密/checkpoint 完成。截错只会让本次 patch 被
        # 完整性校验丢弃，不会写坏微信源库。
        final_pages = max(final_pages, current_pages,
                          max(pages) if pages else 0)
        if max_pages is not None and final_pages > max_pages:
            raise ValueError("truncate 超出允许上界: %d > %d"
                             % (final_pages, max_pages))

        for pgno, page in pages.items():
            f.seek((pgno - 1) * page_size)
            f.write(page)

        if 1 in pages:
            page1 = bytearray(pages[1])
        else:
            f.seek(0)
            page1 = bytearray(f.read(page_size))
        if len(page1) != page_size:
            raise ValueError("page1 不是有效 SQLite 页")
        if not page1.startswith(SQLITE_HDR):
            # 明文头模式：SQLite 头 [16:18]=页大小(4096=0x1000)，
            # [18:20]=读写格式版本（rollback=\x01\x01，WAL=\x02\x02）
            if not (plaintext_header
                    and page1[16:18] == b"\x10\x00"
                    and page1[18:20] in (b"\x01\x01", b"\x02\x02")):
                raise ValueError("page1 不是有效 SQLite 页")
        struct.pack_into(">I", page1, 28, final_pages)
        f.seek(0)
        f.write(page1)
        f.truncate(final_pages * page_size)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    return final_pages


def _seed_from_backfill(f, shm: ShmState, page_size: int,
                        file_frames: int) -> Optional[Tuple[int, int]]:
    """backfill>0 时，用第 backfill 帧的 checksum 作为扫描种子。

    WCDB 的 Wal::doInitialize 正是这样做的：checkpoint 之前的帧不再
    逐帧校验，只要求该帧 salt 属于当前世代。
    """
    if shm.backfill > file_frames:
        return None
    frame_size = FRAME_HEADER_SZ + page_size
    f.seek(WAL_HEADER_SZ + (shm.backfill - 1) * frame_size)
    frame = f.read(FRAME_HEADER_SZ)
    if len(frame) < FRAME_HEADER_SZ:
        return None
    if struct.unpack_from(">II", frame, 8) != shm.salt:
        return None
    return struct.unpack_from(">II", frame, 16)


def scan_committed_ex(db_path: str, wal_path: str, shm_path: str,
                      page_size: int, key: bytes,
                      decrypt_page: Optional[Callable[[bytes, bytes, int], bytes]] = None,
                      use_cache: bool = True) -> Optional[ScanResult]:
    """扫描已提交 WAL 帧并返回解密页 + 最后 commit 的 truncate。

    与 :func:`scan_committed` 相同，但额外返回 salt/maxFrame/backfill，
    供调用方写 stamp（保证 stamp 记录的就是本次真正应用的帧边界）。
    任何校验失败/IO 异常返回 ``None``；``pages`` 为空且 ``truncate`` 为 0
    表示当前没有需要应用的新帧。

    ``decrypt_page(key, raw_page, pgno)`` 默认调用 ``db._decrypt_page``，
    测试或其它调用方可注入自己的实现。
    """
    if key is None:
        return None
    decrypt = decrypt_page or _default_decrypt_page
    cachekey: Optional[Tuple[str, str, str]] = None
    lock: Optional[threading.Lock] = None
    try:
        shm_info = _read_shm_stable(shm_path)
        if shm_info is None:
            return None
        shm, shm_fp = shm_info
        if page_size is None:
            page_size = shm.page_size
        if page_size != shm.page_size:
            return None
        # db._decrypt_page 只实现 SQLCipher 4 / 4096 页；其他页大小明确不支持。
        if page_size != DEFAULT_PAGE_SZ:
            return None

        if use_cache:
            cachekey = _cache_key(db_path, wal_path, key)
            lock = _key_lock(cachekey)
            lock.acquire()

        # maxFrame<=backfill：所有帧都已 checkpoint，或 WCDB 已把逻辑 WAL
        # 重置为空。没有可应用的帧；同时丢弃旧缓存状态（checkpoint 已使
        # 之前的帧边界失效）。
        if shm.max_frame <= shm.backfill:
            if cachekey is not None:
                _CACHE.pop(cachekey, None)
            return ScanResult({}, 0, shm.salt, shm.max_frame,
                              shm.backfill, page_size, False,
                              page_count=shm.page_count, shm_fp=shm_fp)

        try:
            wal_st = os.stat(wal_path)
        except OSError:
            return None
        wal_mtime_ns, wal_size = wal_st.st_mtime_ns, wal_st.st_size
        state = _CACHE.get(cachekey) if cachekey is not None else None
        if (state is not None and state.salt == shm.salt
                and state.backfill == shm.backfill
                and state.max_frame == shm.max_frame
                and state.wal_mtime_ns == wal_mtime_ns
                and state.wal_size == wal_size):
            # 同一 (salt, maxFrame, backfill, WAL 文件签名)：不重扫；
            # 本次没有新帧。shm 签名取本次稳定读到的值，供调用方写 stamp。
            return ScanResult(dict(state.committed), state.truncate,
                              shm.salt, shm.max_frame, shm.backfill,
                              page_size, False,
                              page_count=shm.page_count, shm_fp=shm_fp)

        frame_size = FRAME_HEADER_SZ + page_size
        with open(wal_path, "rb") as f:
            header = f.read(WAL_HEADER_SZ)
            if len(header) < WAL_HEADER_SZ:
                return None
            magic, _wal_version, wal_page_size, _ckpt_seq = struct.unpack_from(
                ">IIII", header, 0)
            if (magic & 0xFFFFFFFE) != WAL_MAGIC_BASE:
                return None
            if _wal_version != WAL_VERSION:
                return None
            if wal_page_size != page_size:
                return None
            header_salt = struct.unpack_from(">II", header, 16)
            if header_salt != shm.salt:
                return None
            native = _is_native_checksum(magic)
            header_checksum = checksum_bytes(header[:24], (0, 0), native)
            if header_checksum != struct.unpack_from(">II", header, 24):
                return None

            fst = os.fstat(f.fileno())
            file_size = fst.st_size
            wal_mtime_ns, wal_size = fst.st_mtime_ns, fst.st_size
            if file_size < WAL_HEADER_SZ:
                return None
            file_frames = (file_size - WAL_HEADER_SZ) // frame_size
            # shm 声称的帧必须真实存在；少了说明 WAL 被截断/正在重置 → 失败。
            if shm.max_frame > file_frames:
                return None

            # 只有同一 salt/backfill 且 maxFrame 向前增长时才增量扫描。
            # 若 maxFrame 没变但 WAL 文件签名变了（例如 shm 落后于 WAL
            # 提交，或未提交尾帧原地变成 commit），必须从 backfill 重新扫，
            # 不能复用旧的 committed/pending。
            if (state is not None and state.salt == shm.salt
                    and state.backfill == shm.backfill
                    and shm.max_frame > state.max_frame):
                start = state.max_frame + 1
                seed = state.checksum
                committed = dict(state.committed)
                pending = dict(state.pending)
                truncate = state.truncate
            else:
                start = shm.backfill + 1
                committed = {}
                pending = {}
                truncate = 0
                if shm.backfill > 0:
                    seed = _seed_from_backfill(f, shm, page_size, file_frames)
                    if seed is None:
                        return None
                else:
                    seed = header_checksum

            advanced = False
            if start <= shm.max_frame:
                f.seek(WAL_HEADER_SZ + (start - 1) * frame_size)
                for frameno in range(start, shm.max_frame + 1):
                    frame = f.read(FRAME_HEADER_SZ)
                    if len(frame) < FRAME_HEADER_SZ:
                        return None
                    page = f.read(page_size)
                    if len(page) < page_size:
                        return None

                    pgno, trunc = struct.unpack_from(">II", frame, 0)
                    if struct.unpack_from(">II", frame, 8) != shm.salt:
                        return None
                    stored = struct.unpack_from(">II", frame, 16)

                    calc = checksum_bytes(frame[:8], seed, native)
                    calc = checksum_bytes(page, calc, native)
                    if calc != stored:
                        wxlog.debug("WAL 帧 %d 校验和不符（%s）", frameno, wal_path)
                        return None
                    seed = calc

                    if pgno < 1 or pgno > MAX_PAGES:
                        return None

                    if trunc:
                        if trunc > MAX_PAGES:
                            return None
                        # commit 帧：先并入本事务所有页，再统一提交。
                        pending[pgno] = page
                        new_pages: Dict[int, bytes] = {}
                        for p, raw in pending.items():
                            if p > trunc:
                                continue  # 被本次 truncate 丢弃的页
                            plain = decrypt(key, raw, p)
                            if len(plain) != page_size:
                                return None
                            new_pages[p] = plain
                        # 更早事务里高于新 truncate 的页必须丢弃，防止
                        # 「先 shrink 再 grow」时把已删除的旧页复活。
                        committed = {p: v for p, v in committed.items()
                                     if p <= trunc}
                        committed.update(new_pages)
                        pending = {}
                        truncate = trunc
                        advanced = True
                    else:
                        pending[pgno] = page

        if cachekey is not None:
            if len(_CACHE) >= _CACHE_MAX_ENTRIES and cachekey not in _CACHE:
                try:
                    _CACHE.pop(next(iter(_CACHE)))
                except (KeyError, StopIteration):
                    pass
            _CACHE[cachekey] = _ScanState(
                salt=shm.salt,
                backfill=shm.backfill,
                max_frame=shm.max_frame,
                checksum=seed,
                committed=dict(committed),
                pending=dict(pending),
                truncate=truncate,
                wal_mtime_ns=wal_mtime_ns,
                wal_size=wal_size,
            )
        return ScanResult(dict(committed), truncate, shm.salt,
                          shm.max_frame, shm.backfill, page_size, advanced,
                          page_count=shm.page_count, shm_fp=shm_fp)
    except Exception as exc:  # noqa: BLE001 — 快路径任何异常都必须可回退
        wxlog.debug("WAL 快路径扫描失败（%s）：%s", wal_path, exc)
        return None
    finally:
        if lock is not None:
            lock.release()


def scan_committed(db_path: str, wal_path: str, shm_path: str,
                   page_size: int,
                   key: bytes,
                   decrypt_page: Optional[Callable[[bytes, bytes, int], bytes]] = None,
                   use_cache: bool = True) -> Optional[Tuple[Dict[int, bytes], int]]:
    """读取已提交 WAL 帧并返回 ``(pages, truncate)``；失败返回 ``None``。

    ``pages`` 的键是页号，值是**解密后的** 4096 字节 SQLite 页；
    ``truncate`` 是最后一个 commit 帧记录的数据库页数（0 表示本次没有
    commit/无需截断）。
    """
    result = scan_committed_ex(db_path, wal_path, shm_path, page_size,
                               key, decrypt_page=decrypt_page,
                               use_cache=use_cache)
    if result is None:
        return None
    return result.pages, result.truncate
