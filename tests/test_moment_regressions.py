import unittest
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wechatauto.moment import Moment, MomentDB


class _Control:
    def __init__(self, name=""):
        self.Name = name


class _Item:
    def __init__(self, publisher="", text="", name=""):
        self.publisher = publisher
        self.text = text
        self.control = _Control(name)


class _Cursor:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _Connection:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, *_args):
        return _Cursor(self.rows)

    def close(self):
        pass


class MomentTargetRegressionTests(unittest.TestCase):
    def test_target_idx_requires_both_supplied_filters(self):
        posts = [
            {"nickname": "Ming", "text": "unrelated"},
            {"nickname": "Hong", "text": "trip"},
            {"nickname": "Ming", "text": "trip"},
        ]
        self.assertEqual(Moment._target_idx(None, posts, "Ming", "trip"), 2)
        self.assertIsNone(Moment._target_idx(None, posts, "Ming", "missing"))
        self.assertEqual(Moment._target_idx(None, posts, "Ming", None), 0)
        self.assertEqual(Moment._target_idx(None, posts, None, "trip"), 1)

    def test_visible_item_requires_both_supplied_filters(self):
        matches = Moment._matches
        self.assertTrue(matches(None, _Item("Ming", "trip"), "Ming", "trip"))
        self.assertFalse(matches(None, _Item("Ming", "unrelated"), "Ming", "trip"))
        self.assertFalse(matches(None, _Item("Hong", "trip"), "Ming", "trip"))
        self.assertTrue(matches(None, _Item("", "", "Ming trip"), "Ming", "trip"))


class MomentDatabaseTidRegressionTests(unittest.TestCase):
    def setUp(self):
        self.db = object.__new__(MomentDB)
        row = {
            "tid": 987654321,
            "user_name": "wxid_author",
            "content": "<id>123</id><username>wxid_author</username>",
        }
        self.connection = _Connection([row])
        self.open_patch = patch.object(MomentDB, "_open_sns", return_value=self.connection)
        self.nick_patch = patch.object(MomentDB, "_nick", return_value="Author")
        self.open_patch.start()
        self.nick_patch.start()

    def tearDown(self):
        self.nick_patch.stop()
        self.open_patch.stop()

    def test_get_moments_preserves_database_tid(self):
        result = self.db.get_moments(limit=1)
        self.assertEqual(result[0]["tid"], 987654321)

    def test_get_moment_preserves_database_tid(self):
        result = self.db.get_moment(987654321)
        self.assertEqual(result["tid"], 987654321)

    def test_parse_feed_keeps_legacy_call_and_uses_xml_id(self):
        result = self.db.parse_feed(
            "<id>123</id><username>wxid_author</username>", "wxid_author"
        )
        self.assertEqual(result["tid"], "123")
        result = self.db.parse_feed(
            "<id>123</id><username>wxid_author</username>", "wxid_author", tid=987
        )
        self.assertEqual(result["tid"], 987)


if __name__ == "__main__":
    unittest.main()
