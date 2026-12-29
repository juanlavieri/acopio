"""The SPA catch-all only serves files that live inside frontend/dist.

Run from the repo root:  python -m unittest backend/test_spa_static.py
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="acopio_spa_")
os.environ["DATABASE_URL"] = ""
os.environ.pop("OPENAI_API_KEY", None)

sys.path.insert(0, os.path.join(os.path.dirname(__file__)))

from app import main  # noqa: E402


class DistFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.dist = base / "frontend" / "dist"
        (self.dist / "nested").mkdir(parents=True)
        (self.dist / "manifest.webmanifest").write_text("{}")
        (self.dist / "nested" / "icon.png").write_bytes(b"png")
        self.outside = base / "frontend" / "outside.txt"
        self.outside.write_text("outside")
        self.db = base / "data" / "acopio.db"
        self.db.parent.mkdir()
        self.db.write_bytes(b"SQLite format 3\x00")
        patcher = mock.patch.object(main, "_DIST", self.dist)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_serves_files_inside_dist(self):
        self.assertEqual(main._dist_file("manifest.webmanifest"), self.dist / "manifest.webmanifest")
        self.assertEqual(main._dist_file("nested/icon.png"), self.dist / "nested" / "icon.png")
        self.assertEqual(main._dist_file("nested/../manifest.webmanifest"), self.dist / "manifest.webmanifest")

    def test_missing_or_empty_paths_fall_back(self):
        self.assertIsNone(main._dist_file(""))
        self.assertIsNone(main._dist_file("some/spa/route"))
        self.assertIsNone(main._dist_file("nested"))

    def test_parent_segments_cannot_leave_dist(self):
        for path in (
            "../outside.txt",
            "nested/../../outside.txt",
            os.path.relpath(self.db, self.dist),
            "nested/" + os.path.relpath(self.db, self.dist / "nested"),
            "../" * 20 + "proc/self/environ",
        ):
            with self.subTest(path=path):
                self.assertIsNone(main._dist_file(path))

    def test_absolute_paths_cannot_leave_dist(self):
        for path in (str(self.outside), str(self.db), "/proc/self/environ"):
            with self.subTest(path=path):
                self.assertIsNone(main._dist_file(path))

    def test_symlinks_out_of_dist_are_not_followed(self):
        (self.dist / "link.txt").symlink_to(self.outside)
        (self.dist / "data").symlink_to(self.db.parent, target_is_directory=True)
        self.assertIsNone(main._dist_file("link.txt"))
        self.assertIsNone(main._dist_file("data/acopio.db"))

    def test_null_byte_is_rejected(self):
        self.assertIsNone(main._dist_file("manifest.webmanifest\x00"))


if __name__ == "__main__":
    unittest.main()
