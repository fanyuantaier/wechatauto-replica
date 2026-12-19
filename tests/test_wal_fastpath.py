# -*- coding: utf-8 -*-
"""WCDB WAL 快路径离线单测（不触微信、不开窗口）。

运行：python -m unittest tests.test_wal_fastpath -v

覆盖：
- shm 头校验（版本/两份头一致/页大小/越界）；
- 合成 WAL：已提交页、truncate、未提交尾部丢弃、backfill、增量扫描；
- 坏校验和/坏 salt/帧越界必须返回 None；
- apply_pages_to_file 的页回写、只增不缩与 truncate 上界护栏；
- _check_merged 放行 WCDB 环形 WAL 的 never used 空洞；
- WeChatDB._open_unlocked 集成：首次快路径 patch、仅 WAL 追加时增量
  patch（不重解主库）、坏 shm 回退旧路径、shm 落后/追平与尾帧原地
  commit 不丢提交、快路径失败回退旧 _merge_wal、WAL 换代重建。
"""
import os
import sqlite3
import struct
import sys
import tempfile
import time
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from wechatauto import wal_fastpath as wf  # noqa: E402
from wechatauto import db as db_mod  # noqa: E402
from wechatauto.db import WeChatDB  # noqa: E402

PAGE = 4096
SALT = (0x12345678, 0x9ABCDEF0)
KEY = bytes([0xA5]) + bytes(range(1, 32))


def _read(path):
    with open(path, "rb") as f:
        return f.read()


def _fake_page(seed):
    """确定性的 4096 字节“加密页”（只用于 checksum/映射断言）。"""
    return bytes(((seed * 37 + i * 11) & 0xFF) for i in range(PAGE))


def _fake_decrypt(key, raw, pgno):
    """测试用可逆“解密”：逐字节异或 key[0]。"""
    mask = key[0]
    return bytes(b ^ mask for b in raw)


def _fake_encrypt(raw, key=KEY):
    return bytes(b ^ key[0] for b in raw)


def _mk_wal(salt, frames, page_size=PAGE):
    """frames: [(pgno, truncate, raw_page_bytes), ...] -> 合法 WAL 文件字节。"""
    header = bytearray(32)
    struct.pack_into(">I", header, 0, 0x377F0682)  # x86 小端：native checksum
    struct.pack_into(">I", header, 4, 3007000)
    struct.pack_into(">I", header, 8, page_size)
    struct.pack_into(">I", header, 12, 1)          # checkpoint sequence
    struct.pack_into(">II", header, 16, *salt)
    ck = wf.checksum_bytes(bytes(header[:24]), (0, 0), True)
    struct.pack_into(">II", header, 24, *ck)

    out = bytearray(header)
    for pgno, trunc, page in frames:
        frame = bytearray(24)
        struct.pack_into(">II", frame, 0, pgno, trunc)
        struct.pack_into(">II", frame, 8, *salt)
        ck = wf.checksum_bytes(bytes(frame[:8]), ck, True)
        ck = wf.checksum_bytes(page, ck, True)
        struct.pack_into(">II", frame, 16, *ck)
        out += frame + page
    return bytes(out)


def _mk_shm(salt, max_frame, backfill=0, page_size=PAGE, page_count=1):
    """构造 136 字节 wal-index 头（两份 Header + CheckpointInfo）。"""
    buf = bytearray(136)
    struct.pack_into("<III", buf, 0, 3007000, 0, 1)  # version/unused/change
    buf[12] = 1   # isInit
    buf[13] = 0   # bigEndCksum
    struct.pack_into("<H", buf, 14, page_size)
    struct.pack_into("<II", buf, 16, max_frame, page_count)
    struct.pack_into(">II", buf, 32, *salt)         # salt 按 WAL 头字节序
    struct.pack_into("<I", buf, 96, backfill)
    buf[48:96] = buf[0:48]                          # 第二份 Header
    return bytes(buf)


class _WalCaseMixin:
    def make_wal_case(self, tmpdir, frames, *, salt=SALT, max_frame=None,
                      backfill=0, page_count=1, name="x.db"):
        db = os.path.join(tmpdir, name)
        wal = db + "-wal"
        shm = db + "-shm"
        with open(db, "wb") as f:
            f.write(b"")
        with open(wal, "wb") as f:
            f.write(_mk_wal(salt, frames))
        with open(shm, "wb") as f:
            f.write(_mk_shm(
                salt, len(frames) if max_frame is None else max_frame,
                backfill, PAGE, page_count))
        return db, wal, shm

    def tearDown(self):
        wf.clear_cache()


class TestShmAndChecksum(_WalCaseMixin, unittest.TestCase):
    def test_valid_shm(self):
        with tempfile.TemporaryDirectory() as d:
            shm_path = os.path.join(d, "a.db-shm")
            with open(shm_path, "wb") as f:
                f.write(_mk_shm(SALT, 7, 3, PAGE, 42))
            shm = wf.read_shm(shm_path)
            self.assertIsNotNone(shm)
            self.assertEqual(shm.version, 3007000)
            self.assertEqual(shm.max_frame, 7)
            self.assertEqual(shm.backfill, 3)
            self.assertEqual(shm.salt, SALT)
            self.assertEqual(shm.page_size, PAGE)
            self.assertEqual(shm.page_count, 42)

    def test_bad_shm_returns_none(self):
        base = bytearray(_mk_shm(SALT, 7, 3))
        cases = []
        bad = bytearray(base); bad[0] ^= 0xFF; cases.append(bad)  # version
        bad = bytearray(base); bad[48 + 16] ^= 0x01; cases.append(bad)  # 第二份头
        bad = bytearray(base); struct.pack_into("<H", bad, 14, 0); cases.append(bad)
        # maxFrame 超过 SQLite PAGER_MAX_PGNO（两份头一起写，确保命中越界校验）
        bad = bytearray(base)
        struct.pack_into("<I", bad, 16, 0xFFFFFFFF)
        struct.pack_into("<I", bad, 48 + 16, 0xFFFFFFFF)
        cases.append(bad)
        bad = bytearray(base); bad[12] = 0; cases.append(bad)  # isInit
        for raw in cases:
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "a.db-shm")
                with open(p, "wb") as f:
                    f.write(raw)
                self.assertIsNone(wf.read_shm(p))
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(wf.read_shm(os.path.join(d, "missing")))
            self.assertIsNone(wf.read_shm(os.path.join(d, "short")))

    def test_shm_fingerprint_covers_header_not_readmark_tail(self):
        with tempfile.TemporaryDirectory() as d:
            shm = os.path.join(d, "a.db-shm")
            raw = bytearray(_mk_shm(SALT, 7, 3, PAGE, 42))
            with open(shm, "wb") as f:
                f.write(raw)
            fp1 = wf.shm_fingerprint(shm)
            self.assertEqual(len(fp1), 64)
            # 读锁/aReadMark 区（offset 100..136）变化不影响指纹/稳定快照
            raw[120:128] = b"\xde\xad\xbe\xef\x01\x02\x03\x04"
            with open(shm, "wb") as f:
                f.write(raw)
            self.assertEqual(wf.shm_fingerprint(shm), fp1)
            self.assertIsNotNone(wf.read_shm_snapshot(shm))
            # Header 关键字段变化必须改指纹
            raw2 = bytearray(_mk_shm(SALT, 8, 3, PAGE, 42))
            with open(shm, "wb") as f:
                f.write(raw2)
            self.assertNotEqual(wf.shm_fingerprint(shm), fp1)

    def test_checksum_fixed_vector(self):
        # 独立按 SQLite 算法（小端 u32 读 8B 块）算出的固定向量，不经过
        # wf.checksum_bytes，防止生成器与校验器一起写错仍自洽通过。
        data = bytes.fromhex(
            "377f0682002de2180000100000000001123456789abcdef0")
        self.assertEqual(wf.checksum_bytes(data, (0, 0), True),
                         (1312634661, 4160998244))
        self.assertNotEqual(wf.checksum_bytes(data, (0, 0), False),
                            (1312634661, 4160998244))

    def test_checksum_known_and_tail(self):
        # WAL 头（24B）的校验和 -> 与手工读取值一致（确定性，不依赖实现内部）
        data = bytes(range(64))
        native = wf.checksum_bytes(data, (1, 2), True)
        other = wf.checksum_bytes(data, (1, 2), False)
        self.assertNotEqual(native, other)
        # 尾部不足 8 字节必须补零处理，不能丢
        self.assertNotEqual(wf.checksum_bytes(data[:13], (1, 2), True),
                            wf.checksum_bytes(data[:8], (1, 2), True))
        # 64 位视图与逐 4 字存储有符号? 必须无符号 32 位
        self.assertEqual(wf.checksum_bytes(b"\xff" * 8, (0, 0), True),
                         (0xFFFFFFFF, 0xFFFFFFFE))


class TestScan(_WalCaseMixin, unittest.TestCase):
    def scan(self, db, wal, shm):
        return wf.scan_committed_ex(
            db, wal, shm, PAGE, KEY, decrypt_page=_fake_decrypt)

    def test_committed_frames_truncate_and_uncommitted_tail(self):
        with tempfile.TemporaryDirectory() as d:
            raw_a, raw_b, raw_c = (_fake_page(1), _fake_page(2), _fake_page(3))
            frames = [
                (2, 0, raw_a),      # 未提交
                (2, 0, raw_b),      # 同页更新，仍未提交
                (3, 500, raw_c),    # commit：提交前面 3 帧，truncate=500
                (4, 0, raw_a),      # 未提交尾部：必须丢弃
            ]
            db, wal, shm = self.make_wal_case(d, frames, page_count=500)
            res = self.scan(db, wal, shm)
            self.assertIsNotNone(res)
            self.assertEqual(res.truncate, 500)
            self.assertEqual(set(res.pages), {2, 3})
            self.assertEqual(res.pages[2], _fake_decrypt(KEY, raw_b, 2))
            self.assertEqual(res.pages[3], _fake_decrypt(KEY, raw_c, 3))
            self.assertNotIn(4, res.pages)
            self.assertTrue(res.committed_advanced)

    def test_incremental_scan_does_not_reread_old_frames(self):
        with tempfile.TemporaryDirectory() as d:
            raw_a, raw_b, raw_c = (_fake_page(11), _fake_page(12), _fake_page(13))
            frames = [(2, 0, raw_a), (2, 0, raw_b), (3, 500, raw_c)]
            db, wal, shm = self.make_wal_case(d, frames, page_count=500)
            self.assertIsNotNone(self.scan(db, wal, shm))

            # 追加第 4 帧 commit，同时破坏第 1 帧的页数据：增量扫描不应
            # 重读旧帧，否则会因校验和不符失败。
            more = _mk_wal(SALT, frames + [(5, 501, raw_a)])
            buf = bytearray(more)
            buf[32 + 24] ^= 0xFF
            with open(wal, "wb") as f:
                f.write(buf)
            with open(shm, "wb") as f:
                f.write(_mk_shm(SALT, 4, 0, PAGE, 501))
            res2 = self.scan(db, wal, shm)
            self.assertIsNotNone(res2)
            self.assertEqual(res2.truncate, 501)
            self.assertIn(5, res2.pages)
            self.assertEqual(res2.pages[2], _fake_decrypt(KEY, raw_b, 2))

    def test_backfill_seed_and_range(self):
        with tempfile.TemporaryDirectory() as d:
            raw_a, raw_b, raw_c = (_fake_page(21), _fake_page(22), _fake_page(23))
            frames = [
                (2, 0, raw_a),
                (3, 5, raw_b),   # 已 checkpoint（backfill=2）
                (2, 6, raw_c),   # 新事务：覆盖同一页
            ]
            db, wal, shm = self.make_wal_case(
                d, frames, backfill=2, page_count=6)
            res = self.scan(db, wal, shm)
            self.assertIsNotNone(res)
            self.assertEqual(res.truncate, 6)
            self.assertEqual(set(res.pages), {2})
            self.assertEqual(res.pages[2], _fake_decrypt(KEY, raw_c, 2))

    def test_old_generation_tail_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            old_salt = (SALT[0] - 3, SALT[1] - 7)
            current = [(2, 0, _fake_page(31)), (3, 11, _fake_page(32))]
            db, wal, shm = self.make_wal_case(d, current, page_count=11)
            old_wal = _mk_wal(old_salt, [
                (2, 0, _fake_page(41)),
                (3, 0, _fake_page(42)),
                (4, 0, _fake_page(43)),
            ])
            with open(wal, "ab") as f:
                f.write(old_wal[32:])
            res = self.scan(db, wal, shm)
            self.assertIsNotNone(res)
            self.assertEqual(res.truncate, 11)
            self.assertEqual(set(res.pages), {2, 3})

            # shm.maxFrame 指进旧世代尾部：salt 校验必须拒绝，不能“猜”
            with open(shm, "wb") as f:
                f.write(_mk_shm(SALT, 3, 0, PAGE, 11))
            self.assertIsNone(self.scan(db, wal, shm))

    def test_bad_checksum_salt_and_bounds_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            db, wal, shm = self.make_wal_case(d, [(2, 100, _fake_page(51))])
            raw = bytearray(_read(wal))
            raw[-1] ^= 0xFF
            with open(wal, "wb") as f:
                f.write(raw)
            self.assertIsNone(self.scan(db, wal, shm))

        with tempfile.TemporaryDirectory() as d:
            db, wal, shm = self.make_wal_case(d, [(2, 100, _fake_page(52))])
            raw = bytearray(_read(wal))
            raw[32 + 8] ^= 0xFF  # 帧 salt
            with open(wal, "wb") as f:
                f.write(raw)
            self.assertIsNone(self.scan(db, wal, shm))

        with tempfile.TemporaryDirectory() as d:
            db, wal, shm = self.make_wal_case(
                d, [(2, 100, _fake_page(53))], max_frame=2)
            self.assertIsNone(self.scan(db, wal, shm), "maxFrame 超过文件帧数")

        with tempfile.TemporaryDirectory() as d:
            db, wal, shm = self.make_wal_case(
                d, [(2, 100, _fake_page(54))], backfill=1, max_frame=1)
            res = self.scan(db, wal, shm)
            self.assertIsNotNone(res)
            self.assertEqual(res.pages, {})
            self.assertEqual(res.truncate, 0)

    def test_patch_apply_grow_only_guard(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "cache.db")
            page1 = bytearray(PAGE)
            page1[:16] = b"SQLite format 3\x00"
            struct.pack_into(">I", page1, 28, 5)
            with open(p, "wb") as f:
                f.write(bytes(page1) * 5)
            page2 = bytes([0x55]) * PAGE
            final = wf.apply_pages_to_file(
                p, {1: bytes(page1), 2: page2}, truncate=2, page_size=PAGE)
            # WCDB 旧世代 truncate 小值不能把缓存截短
            self.assertEqual(final, 5)
            self.assertEqual(os.path.getsize(p), 5 * PAGE)
            data = _read(p)
            self.assertEqual(data[28:32], struct.pack(">I", 5))
            self.assertEqual(data[PAGE:2 * PAGE], page2)
            with self.assertRaises(ValueError):
                wf.apply_pages_to_file(p, {2: b"x"}, 1, PAGE)
            with self.assertRaises(ValueError):
                wf.apply_pages_to_file(p, {}, -1, PAGE)

    def test_plaintext_header_page1_accepted_with_flag(self):
        with tempfile.TemporaryDirectory() as d:
            for fmt_ver in (b"\x01\x01", b"\x02\x02"):  # rollback / WAL
                p = os.path.join(d, "cache_%02x.db" % fmt_ver[0])
                page1 = bytearray(PAGE)
                page1[:16] = b"nonstandard-hdr!"[:16]
                page1[16:18] = b"\x10\x00"  # 4096 page size
                page1[18:20] = fmt_ver    # SQLite read/write format version
                page1[20] = 0             # reserved
                page1[21:24] = b"\x40\x20\x20"  # payload fractions
                struct.pack_into(">I", page1, 28, 1)
                with open(p, "wb") as f:
                    f.write(b"\x00" * PAGE)
                with self.assertRaises(ValueError):
                    wf.apply_pages_to_file(p, {1: bytes(page1)}, 1, PAGE)
                final = wf.apply_pages_to_file(
                    p, {1: bytes(page1)}, 1, PAGE, plaintext_header=True)
                self.assertEqual(final, 1)
                got = _read(p)
                self.assertEqual(got[16:18], b"\x10\x00")
                self.assertEqual(got[18:20], fmt_ver)
                self.assertEqual(got[21:24], b"\x40\x20\x20")
            bad = bytearray(page1)
            bad[18:20] = b"\x03\x03"
            with self.assertRaises(ValueError):
                wf.apply_pages_to_file(
                    p, {1: bytes(bad)}, 1, PAGE, plaintext_header=True)

    def test_apply_pages_rejects_non_sqlite_page1(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "cache.db")
            with open(p, "wb") as f:
                f.write(b"\x00" * PAGE)
            with self.assertRaises(ValueError):
                wf.apply_pages_to_file(p, {1: b"\x00" * PAGE}, 1, PAGE)

    def test_apply_pages_max_pages_guard(self):
        """旧世代残留的大 truncate 不得把缓存扩展成超大文件。"""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "cache.db")
            page1 = bytearray(PAGE)
            page1[:16] = b"SQLite format 3\x00"
            struct.pack_into(">I", page1, 28, 1)
            with open(p, "wb") as f:
                f.write(bytes(page1))
            with self.assertRaises(ValueError):
                wf.apply_pages_to_file(
                    p, {1: bytes(page1)}, 100000, PAGE, max_pages=10)
            self.assertEqual(os.path.getsize(p), PAGE)
            # 合法上限内正常应用
            self.assertEqual(wf.apply_pages_to_file(
                p, {1: bytes(page1)}, 5, PAGE, max_pages=10), 5)
            self.assertEqual(os.path.getsize(p), 5 * PAGE)


class TestCheckMerged(unittest.TestCase):
    def test_valid_db_passes(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.db")
            c = sqlite3.connect(p)
            c.execute("CREATE TABLE t(x INTEGER)")
            c.execute("INSERT INTO t VALUES (42)")
            c.commit()
            c.close()
            self.assertTrue(WeChatDB._check_merged(p))

    def test_never_used_holes_accepted(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "holes.db")
            c = sqlite3.connect(p)
            c.execute("CREATE TABLE t(x INTEGER)")
            c.execute("INSERT INTO t VALUES (42)")
            c.commit()
            c.close()
            data = bytearray(_read(p))
            pages = struct.unpack(">I", data[28:32])[0]
            struct.pack_into(">I", data, 28, pages + 20)
            data += b"\x00" * (20 * PAGE)
            with open(p, "wb") as f:
                f.write(data)
            self.assertTrue(WeChatDB._check_merged(p))

    def test_real_error_still_rejected(self):
        class _Rows:
            def fetchall(self):
                return [("*** in database main ***\nPage 29: never used\n"
                         "Page 5: btree corrupt",)]

        class _Conn:
            def execute(self, *a, **k):
                return _Rows()

            def close(self):
                pass

        with mock.patch.object(db_mod.sqlite3, "connect", lambda *a, **k: _Conn()):
            self.assertFalse(WeChatDB._check_merged("ignored.db"))

    def test_old_sqlite_never_used_wording_accepted(self):
        class _Rows:
            def fetchall(self):
                return [("*** in database main ***\nPage 29 is never used",)]

        class _Conn:
            def execute(self, *a, **k):
                return _Rows()

            def close(self):
                pass

        with mock.patch.object(db_mod.sqlite3, "connect", lambda *a, **k: _Conn()):
            self.assertTrue(WeChatDB._check_merged("ignored.db"))


class TestStampFormat(unittest.TestCase):
    def test_only_exact_13_field_v4_stamp_is_accepted(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.stamp")
            rejects = [
                "3,1.0,100,2.0,200,0",               # 旧 v3（6 段）
                ",".join(str(i) for i in range(12)),  # 中间 12 段
                ",".join(str(i) for i in range(14)),  # 中间 14 段（v4 同号）
                "4,1.0,100,2.0,200,0,1,1,2,3,4,5," + "ab" * 32 + ",extra",
            ]
            for text in rejects:
                with open(p, "w") as f:
                    f.write(text)
                self.assertIsNone(WeChatDB._read_stamp(p), "应拒绝: %r" % text[:32])
            valid = "4,1.0,100,2.0,200,3,1,11,22,7,8,9," + "ab" * 32
            with open(p, "w") as f:
                f.write(valid)
            got = WeChatDB._read_stamp(p)
            self.assertIsNotNone(got)
            self.assertEqual(got["ver"], 4)
            self.assertEqual(got["salt"], (11, 22))
            self.assertEqual(got["max_frame"], 7)
            self.assertEqual(got["shm_fp"], "ab" * 32)


class TestOpenUnlockedIntegration(_WalCaseMixin, unittest.TestCase):
    def _make_db(self, tmpdir, name="message_0.db"):
        """建一个真实 1 表 SQLite 库，页大小 4096，再用 XOR 逐字节“加密”。"""
        plain_path = os.path.join(tmpdir, "plain_" + name)
        c = sqlite3.connect(plain_path)
        c.execute("PRAGMA page_size=4096")
        c.execute("VACUUM")
        c.execute("CREATE TABLE t(x INTEGER)")
        c.execute("INSERT INTO t VALUES (1)")
        c.commit()
        c.close()
        raw = _read(plain_path)
        enc_path = os.path.join(tmpdir, name)
        with open(enc_path, "wb") as f:
            f.write(_fake_encrypt(raw))
        return enc_path

    def _new_db(self, workdir, src, rel):
        obj = WeChatDB.__new__(WeChatDB)
        obj.workdir = workdir
        obj._keys = {rel: KEY}
        obj.keys_file = os.path.join(workdir, "keys.json")
        obj._db_path = lambda _rel: src
        return obj

    def test_first_build_and_incremental_wal_patch(self):
        with tempfile.TemporaryDirectory() as d:
            rel = "message\\message_0.db"
            src = self._make_db(d)
            plain = bytes(b ^ KEY[0] for b in _read(src))
            pages = struct.unpack(">I", plain[28:32])[0]
            self.assertGreaterEqual(pages, 1)

            # 构造新 page1：只改 change counter，quick_check 仍通过
            new1 = bytearray(plain[:PAGE])
            struct.pack_into(">I", new1, 24, 7)
            wal = src + "-wal"
            shm = src + "-shm"
            time.sleep(0.01)  # 让 WAL mtime 晚于主库
            with open(wal, "wb") as f:
                f.write(_mk_wal(SALT, [
                    (1, pages, _fake_encrypt(bytes(new1), KEY)),
                ]))
            with open(shm, "wb") as f:
                f.write(_mk_shm(SALT, 1, 0, PAGE, pages))

            work = os.path.join(d, "work")
            os.makedirs(work)
            db = self._new_db(work, src, rel)
            with mock.patch.object(db_mod, "_decrypt_page", _fake_decrypt):
                conn = db._open_unlocked(rel)
                try:
                    self.assertEqual(
                        [tuple(r) for r in conn.execute("SELECT x FROM t").fetchall()],
                        [(1,)])
                finally:
                    conn.close()
                dst = os.path.join(work, rel.replace(os.sep, "__"))
                cached = _read(dst)
                self.assertEqual(struct.unpack(">I", cached[24:28])[0], 7)
                stamp = _read(dst + ".stamp").decode("utf-8").split(",")
                self.assertEqual(len(stamp), 13)
                self.assertEqual(stamp[6], "1", "fast 标记")
                self.assertEqual((int(stamp[7]), int(stamp[8])), SALT)
                self.assertEqual((int(stamp[9]), int(stamp[10]), int(stamp[11])),
                                 (1, 0, pages))
                self.assertEqual(stamp[12], wf.shm_fingerprint(shm))
                self.assertEqual(len(stamp[12]), 64)

                # 仅 WAL 追加第二个 commit 帧：走增量 patch，不重解主库
                new2 = bytearray(new1)
                struct.pack_into(">I", new2, 24, 8)
                frames = [
                    (1, pages, _fake_encrypt(bytes(new1), KEY)),
                    (1, pages, _fake_encrypt(bytes(new2), KEY)),
                ]
                time.sleep(0.01)
                with open(wal, "wb") as f:
                    f.write(_mk_wal(SALT, frames))
                with open(shm, "wb") as f:
                    f.write(_mk_shm(SALT, 2, 0, PAGE, pages))
                with mock.patch.object(
                        WeChatDB, "_decrypt_file",
                        side_effect=AssertionError("增量 patch 不应重解主库")):
                    conn = db._open_unlocked(rel)
                    try:
                        self.assertEqual(
                            [tuple(r) for r in conn.execute("SELECT x FROM t").fetchall()],
                            [(1,)])
                    finally:
                        conn.close()
                cached = _read(dst)
                self.assertEqual(struct.unpack(">I", cached[24:28])[0], 8)
                stamp = _read(dst + ".stamp").decode("utf-8").split(",")
                self.assertEqual(int(stamp[9]), 2)
                self.assertEqual(int(stamp[6]), 1)

    def test_bad_shm_falls_back_to_legacy_merge(self):
        with tempfile.TemporaryDirectory() as d:
            rel = "message\\message_0.db"
            src = self._make_db(d)
            plain = bytes(b ^ KEY[0] for b in _read(src))
            pages = struct.unpack(">I", plain[28:32])[0]
            new1 = bytearray(plain[:PAGE])
            struct.pack_into(">I", new1, 24, 9)
            wal = src + "-wal"
            shm = src + "-shm"
            time.sleep(0.01)
            with open(wal, "wb") as f:
                f.write(_mk_wal(SALT, [
                    (1, pages, _fake_encrypt(bytes(new1), KEY)),
                ]))
            bad_shm = bytearray(_mk_shm(SALT, 1, 0, PAGE, pages))
            bad_shm[0] ^= 0xFF
            with open(shm, "wb") as f:
                f.write(bad_shm)

            work = os.path.join(d, "work")
            os.makedirs(work)
            db = self._new_db(work, src, rel)
            with mock.patch.object(db_mod, "_decrypt_page", _fake_decrypt):
                conn = db._open_unlocked(rel)
                try:
                    self.assertEqual(
                        [tuple(r) for r in conn.execute("SELECT x FROM t").fetchall()],
                        [(1,)])
                finally:
                    conn.close()
            dst = os.path.join(work, rel.replace(os.sep, "__"))
            cached = _read(dst)
            self.assertEqual(struct.unpack(">I", cached[24:28])[0], 9)
            stamp = _read(dst + ".stamp").decode("utf-8").split(",")
            self.assertEqual(len(stamp), 13)
            self.assertEqual(stamp[6], "0", "旧路径不得标记 fast")

    # ---------- 回归：shm 落后 / 尾帧原地 commit / 回退 / 换代 ----------

    def _open_with_fake_decrypt(self, db, rel):
        with mock.patch.object(db_mod, "_decrypt_page", _fake_decrypt):
            return db._open_unlocked(rel)

    def _read_cache_counter(self, work, rel):
        dst = os.path.join(work, rel.replace(os.sep, "__"))
        return struct.unpack(">I", _read(dst)[24:28])[0]

    def _write_wal_and_shm(self, src, frames, *, salt=SALT, max_frame=None,
                           page_count=1, backfill=0):
        wal = src + "-wal"
        shm = src + "-shm"
        time.sleep(0.02)
        with open(wal, "wb") as f:
            f.write(_mk_wal(salt, frames))
        with open(shm, "wb") as f:
            f.write(_mk_shm(
                salt, len(frames) if max_frame is None else max_frame,
                backfill, PAGE, page_count))

    def _write_main_counter(self, src, pages, counter):
        plain = bytearray(self._plain(src))
        struct.pack_into(">I", plain, 24, counter)
        time.sleep(0.02)
        with open(src, "wb") as f:
            f.write(_fake_encrypt(bytes(plain), KEY))
        return bytes(plain)

    def _plain(self, src):
        return bytes(b ^ KEY[0] for b in _read(src))

    def test_shm_lag_then_catch_up_does_not_lose_commit(self):
        """WAL 已提交但 shm 暂时落后 → 追平后必须补扫到，不得永久漏消息。"""
        with tempfile.TemporaryDirectory() as d:
            rel = "message\\message_0.db"
            src = self._make_db(d)
            plain = self._plain(src)
            pages = struct.unpack(">I", plain[28:32])[0]
            p7 = _fake_encrypt(self._with_counter(plain, 7), KEY)
            p8 = _fake_encrypt(self._with_counter(plain, 8), KEY)
            self._write_wal_and_shm(src, [(1, pages, p7)])
            work = os.path.join(d, "work")
            os.makedirs(work)
            db = self._new_db(work, src, rel)
            conn = self._open_with_fake_decrypt(db, rel)
            conn.close()
            self.assertEqual(self._read_cache_counter(work, rel), 7)
            stamp1 = _read(os.path.join(work, rel.replace(os.sep, "__")) + ".stamp").decode().split(",")
            self.assertEqual(int(stamp1[9]), 1)

            # WAL 已经提交第 2 帧，但 shm 还停在 maxFrame=1（模拟提交与
            # wal-index 更新之间的窗口）。
            time.sleep(0.02)
            with open(src + "-wal", "wb") as f:
                f.write(_mk_wal(SALT, [
                    (1, pages, p7), (1, pages, p8)]))
            conn = self._open_with_fake_decrypt(db, rel)
            conn.close()
            self.assertEqual(self._read_cache_counter(work, rel), 7,
                             "shm 落后时本轮只能看到 maxFrame=1")

            # shm 追平到 maxFrame=2（WAL 本身不再变化）→ 必须重建扫描并补上第 2 帧。
            # 同时把 mtime 恢复成旧值、大小也不变：模拟 Windows mmap 更新
            # （内容变了但 stat 完全不变），只靠内容指纹才能发现。
            old_stat = os.stat(src + "-shm")
            time.sleep(0.02)
            with open(src + "-shm", "wb") as f:
                f.write(_mk_shm(SALT, 2, 0, PAGE, pages))
            os.utime(src + "-shm", ns=(old_stat.st_atime_ns,
                                        old_stat.st_mtime_ns))
            self.assertEqual(os.stat(src + "-shm").st_mtime_ns,
                             old_stat.st_mtime_ns, "测试需保持 shm mtime 不变")
            with mock.patch.object(
                    WeChatDB, "_decrypt_file",
                    side_effect=AssertionError("shm 追平应走增量/扫描而非重解主库")):
                conn = self._open_with_fake_decrypt(db, rel)
                conn.close()
            self.assertEqual(self._read_cache_counter(work, rel), 8)
            stamp2 = _read(os.path.join(work, rel.replace(os.sep, "__")) + ".stamp").decode().split(",")
            self.assertEqual(int(stamp2[9]), 2)
            self.assertEqual(stamp2[12], wf.shm_fingerprint(src + "-shm"))

    def _with_counter(self, plain, counter):
        page = bytearray(plain[:PAGE])
        struct.pack_into(">I", page, 24, counter)
        return bytes(page)

    def test_tail_commit_in_place_same_max_frame(self):
        """WAL 尾帧原地从非 commit 变成 commit（maxFrame 不变）必须被读到。"""
        with tempfile.TemporaryDirectory() as d:
            rel = "message\\message_0.db"
            src = self._make_db(d)
            pages = struct.unpack(">I", self._plain(src)[28:32])[0]
            p7 = _fake_encrypt(self._with_counter(self._plain(src), 7), KEY)
            self._write_wal_and_shm(src, [(1, 0, p7)], max_frame=1)
            work = os.path.join(d, "work")
            os.makedirs(work)
            db = self._new_db(work, src, rel)
            conn = self._open_with_fake_decrypt(db, rel)
            conn.close()
            self.assertNotEqual(self._read_cache_counter(work, rel), 7,
                                "未提交帧不应被应用")

            # 同一帧内容不变，只把 commit 标记置上（WAL 变化、shm.maxFrame 仍为 1）
            time.sleep(0.02)
            with open(src + "-wal", "wb") as f:
                f.write(_mk_wal(SALT, [(1, pages, p7)]))
            conn = self._open_with_fake_decrypt(db, rel)
            conn.close()
            self.assertEqual(self._read_cache_counter(work, rel), 7)

    def test_fastpath_apply_failure_falls_back_to_legacy_merge(self):
        """快路径 apply/校验失败必须继续走旧 _merge_wal，而不是丢 WAL。"""
        with tempfile.TemporaryDirectory() as d:
            rel = "message\\message_0.db"
            src = self._make_db(d)
            pages = struct.unpack(">I", self._plain(src)[28:32])[0]
            p7 = _fake_encrypt(self._with_counter(self._plain(src), 7), KEY)
            self._write_wal_and_shm(src, [(1, pages, p7)])
            work = os.path.join(d, "work")
            os.makedirs(work)
            db = self._new_db(work, src, rel)
            with mock.patch.object(
                    WeChatDB, "_fastpath_apply_pages",
                    side_effect=RuntimeError("boom")):
                conn = self._open_with_fake_decrypt(db, rel)
                conn.close()
            self.assertEqual(self._read_cache_counter(work, rel), 7)
            stamp = _read(os.path.join(work, rel.replace(os.sep, "__")) + ".stamp").decode().split(",")
            self.assertEqual(stamp[6], "0", "回退旧路径后不得标记 fast")
            self.assertGreaterEqual(int(stamp[5]), 1)

    def test_oversized_truncate_does_not_expand_cache(self):
        """残留的大 truncate 被拒绝后回退旧 _merge_wal，缓存不得膨胀。"""
        with tempfile.TemporaryDirectory() as d:
            rel = "message\\message_0.db"
            src = self._make_db(d)
            pages = struct.unpack(">I", self._plain(src)[28:32])[0]
            p7 = _fake_encrypt(self._with_counter(self._plain(src), 7), KEY)
            self._write_wal_and_shm(src, [(1, 999999, p7)],
                                    page_count=pages)
            work = os.path.join(d, "work")
            os.makedirs(work)
            db = self._new_db(work, src, rel)
            conn = self._open_with_fake_decrypt(db, rel)
            conn.close()
            self.assertEqual(self._read_cache_counter(work, rel), 7)
            dst = os.path.join(work, rel.replace(os.sep, "__"))
            self.assertEqual(os.path.getsize(dst), pages * PAGE)
            self.assertLessEqual(pages, 10)

    def test_wal_generation_reset_rebuilds(self):
        """salt 换代（checkpoint 重置 WAL）必须走全量重建并应用新世代帧。"""
        with tempfile.TemporaryDirectory() as d:
            rel = "message\\message_0.db"
            src = self._make_db(d)
            pages = struct.unpack(">I", self._plain(src)[28:32])[0]
            p7 = _fake_encrypt(self._with_counter(self._plain(src), 7), KEY)
            self._write_wal_and_shm(src, [(1, pages, p7)])
            work = os.path.join(d, "work")
            os.makedirs(work)
            db = self._new_db(work, src, rel)
            conn = self._open_with_fake_decrypt(db, rel)
            conn.close()
            self.assertEqual(self._read_cache_counter(work, rel), 7)

            # 新主库已 checkpoint 到 10，WAL 新世代 salt、帧写 11
            plain10 = self._write_main_counter(src, pages, 10)
            salt2 = (SALT[0] + 1, SALT[1] + 2)
            p11 = _fake_encrypt(self._with_counter(plain10, 11), KEY)
            self._write_wal_and_shm(src, [(1, pages, p11)], salt=salt2)
            conn = self._open_with_fake_decrypt(db, rel)
            conn.close()
            self.assertEqual(self._read_cache_counter(work, rel), 11)
            stamp = _read(os.path.join(work, rel.replace(os.sep, "__")) + ".stamp").decode().split(",")
            self.assertEqual((int(stamp[7]), int(stamp[8])), salt2)
            self.assertEqual(stamp[6], "1")

    def test_fast_build_then_missing_shm_falls_back(self):
        """fast 缓存之后 shm 消失：新 WAL 仍须走旧路径合并成功。"""
        with tempfile.TemporaryDirectory() as d:
            rel = "message\\message_0.db"
            src = self._make_db(d)
            pages = struct.unpack(">I", self._plain(src)[28:32])[0]
            p7 = _fake_encrypt(self._with_counter(self._plain(src), 7), KEY)
            p8 = _fake_encrypt(self._with_counter(self._plain(src), 8), KEY)
            self._write_wal_and_shm(src, [(1, pages, p7)])
            work = os.path.join(d, "work")
            os.makedirs(work)
            db = self._new_db(work, src, rel)
            conn = self._open_with_fake_decrypt(db, rel)
            conn.close()
            time.sleep(0.02)
            with open(src + "-wal", "wb") as f:
                f.write(_mk_wal(SALT, [(1, pages, p7), (1, pages, p8)]))
            os.remove(src + "-shm")
            conn = self._open_with_fake_decrypt(db, rel)
            conn.close()
            self.assertEqual(self._read_cache_counter(work, rel), 8)
            stamp = _read(os.path.join(work, rel.replace(os.sep, "__")) + ".stamp").decode().split(",")
            self.assertEqual(stamp[6], "0")

    def test_full_build_retries_if_checkpoint_rewrites_main_mid_decrypt(self):
        """全量解密读到旧主库后、合并前发生 checkpoint → 必须整轮重试。"""
        with tempfile.TemporaryDirectory() as d:
            rel = "message\\message_0.db"
            src = self._make_db(d)
            pages = struct.unpack(">I", self._plain(src)[28:32])[0]
            p7 = _fake_encrypt(self._with_counter(self._plain(src), 7), KEY)
            self._write_wal_and_shm(src, [(1, pages, p7)], max_frame=1,
                                    backfill=0)
            shm = src + "-shm"
            work = os.path.join(d, "work")
            os.makedirs(work)
            db = self._new_db(work, src, rel)
            orig_decrypt = WeChatDB._decrypt_file
            calls = {"decrypt": 0, "mutated": False}

            def wrapped(self_db, s, dst_path, key):
                calls["decrypt"] += 1
                orig_decrypt(self_db, s, dst_path, key)
                if not calls["mutated"]:
                    calls["mutated"] = True
                    # 模拟 checkpoint：帧 1 写进主库，shm.backfill 推进到 1
                    self._write_main_counter(src, pages, 7)
                    time.sleep(0.02)
                    with open(shm, "wb") as f:
                        f.write(_mk_shm(SALT, 1, 1, PAGE, pages))

            with mock.patch.object(WeChatDB, "_decrypt_file", wrapped):
                conn = self._open_with_fake_decrypt(db, rel)
                conn.close()
            self.assertEqual(calls["decrypt"], 2, "主库变化后必须重解一次")
            self.assertEqual(self._read_cache_counter(work, rel), 7,
                             "不能用旧主库快照 + 新 backfill 跳过已 checkpoint 帧")

    def test_invalidate_cache_clears_wal_scan_cache(self):
        with tempfile.TemporaryDirectory() as d:
            work = os.path.join(d, "work")
            os.makedirs(work)
            db = self._new_db(work, os.path.join(d, "x.db"), "rel")
            wf._CACHE[("sentinel", "wal", "key")] = object()
            try:
                db._invalidate_cache()
                self.assertNotIn(("sentinel", "wal", "key"), wf._CACHE)
            finally:
                wf.clear_cache()


if __name__ == "__main__":
    unittest.main()
