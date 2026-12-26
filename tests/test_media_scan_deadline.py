"""image_key_scan_timeout 必须透传到 cfgDword 内存扫描（不连接真实微信）。"""
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wechatauto import db as dbmod
from wechatauto.media import MediaDownloader


class _FakeDB:
    account = "acct"
    wxid = "wxid_test_123"
    workdir = "."

    def _find_weixin_pids(self):
        return [12345]


class MediaScanDeadlineTests(unittest.TestCase):
    def test_deadline_propagated_to_wxid_and_xor_scans(self):
        calls = []

        def fake_wxid(pid, wxid, validate, deadline=None):
            calls.append(("wxid", deadline))
            return None

        def fake_xor(pid, xor_key, validate, deadline=None):
            calls.append(("xor", deadline))
            return None

        md = MediaDownloader(_FakeDB(), image_key_scan_timeout=5.0)
        md._image_key_scan_deadline = time.monotonic() + 5.0
        with patch.object(dbmod, "scan_cfg_dword_by_wxid", fake_wxid), \
                patch.object(dbmod, "scan_cfg_dword_by_xor", fake_xor), \
                patch.object(md, "_probe_ct", return_value=b"probe"), \
                patch.object(md, "_get_xor_key", return_value=0x30), \
                patch.object(md, "_collect_templates", return_value=[]), \
                patch("wechatauto.media._kvcomm_codes", return_value=[]):
            self.assertIsNone(md._scan_cfg_dword(b"probe"))
        self.assertEqual([name for name, _ in calls], ["wxid", "xor"])
        self.assertTrue(all(dl is not None and dl > time.monotonic()
                            for _, dl in calls))

    def test_expired_deadline_skips_memory_scans(self):
        with patch.object(dbmod, "scan_cfg_dword_by_wxid",
                          side_effect=AssertionError("不该再扫内存")), \
                patch.object(dbmod, "scan_cfg_dword_by_xor",
                             side_effect=AssertionError("不该再扫内存")):
            md = MediaDownloader(_FakeDB(), image_key_scan_timeout=0.0)
            md._image_key_scan_deadline = time.monotonic() - 1.0
            with patch.object(md, "_probe_ct", return_value=b"probe"), \
                    patch("wechatauto.media._kvcomm_codes", return_value=[]):
                self.assertIsNone(md._scan_cfg_dword(b"probe"))

    def test_db_scan_exits_immediately_on_expired_deadline(self):
        with patch("wechatauto.db._k32.OpenProcess",
                   side_effect=AssertionError("超时后不该打开进程")):
            self.assertIsNone(dbmod.scan_cfg_dword_by_wxid(
                12345, "wxid", lambda n: True, deadline=time.monotonic() - 1.0))
            self.assertIsNone(dbmod.scan_cfg_dword_by_xor(
                12345, 0x30, lambda n: True, deadline=time.monotonic() - 1.0))


if __name__ == "__main__":
    unittest.main()
