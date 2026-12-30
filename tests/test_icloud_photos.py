"""Tests met nagemaakte iCloud-objecten; er wordt niet ingelogd.

    python3 -m unittest discover -s tests -t .
"""

import contextlib
import io
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from sync_drive import icloud_photos as ip


class Asset:
    def __init__(self, ident, name, files, date=datetime(2024, 3, 5, tzinfo=timezone.utc)):
        self.id, self.filename, self.asset_date = ident, name, date
        stem = os.path.splitext(name)[0]
        names = {"original": name, "original_video": stem + ".MOV",
                 "alternative": stem + ".DNG", "thumb": name}
        self.resources = {
            key: SimpleNamespace(url=f"{ident}/{key}", size=len(data), filename=names[key], data=data)
            for key, data in files.items()}


class Album(list):
    expected = None

    def __len__(self):
        return self.expected if self.expected is not None else list.__len__(self)


class Backup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.dest = self.tmp / "nas"
        self.dest.mkdir()
        self.data = {}
        self.fetched = []

    def fetch(self, url):
        self.fetched.append(url)
        data = self.data[url]
        if isinstance(data, Exception):
            raise data
        yield data

    def run_(self, *assets, expected=None, **kw):
        for asset in assets:
            for resource in asset.resources.values():
                self.data.setdefault(resource.url, resource.data)
        album = Album(assets)
        album.expected = expected
        backup = ip.PhotoBackup(str(self.dest), str(self.tmp / "db"), self.fetch, **kw)
        self.addCleanup(backup.db.close)
        libraries = {"root": SimpleNamespace(all=album), "shared": SimpleNamespace()}
        return backup, ip.run(libraries, backup, out=lambda *_: None)

    def files(self):
        return {str(p.relative_to(self.dest)): p.read_bytes()
                for p in self.dest.rglob("*") if p.is_file()}

    def test_live_photo_raw_and_resume(self):
        asset = Asset("a", "IMG_1.HEIC", {"original": b"foto", "original_video": b"film",
                                          "alternative": b"raw", "thumb": b"klein"})
        backup, ok = self.run_(asset)
        self.assertTrue(ok)
        self.assertEqual(self.files(), {"2024/03/IMG_1.HEIC": b"foto", "2024/03/IMG_1.MOV": b"film",
                                        "2024/03/IMG_1.DNG": b"raw"})
        self.fetched.clear()
        backup, ok = self.run_(asset)
        self.assertEqual((ok, backup.new, backup.present, self.fetched), (True, 0, 3, []))

    def test_same_name_is_never_overwritten_and_pair_stays_together(self):
        one = Asset("a", "IMG_1.HEIC", {"original": b"een", "original_video": b"film een"})
        two = Asset("b", "IMG_1.HEIC", {"original": b"twee", "original_video": b"film twee"})
        _, ok = self.run_(one, two)
        files = self.files()
        self.assertTrue(ok)
        self.assertEqual(files["2024/03/IMG_1.HEIC"], b"een")
        stems = {os.path.splitext(n)[0] for n, d in files.items() if b"twee" in d}
        self.assertEqual(len(files), 4)
        self.assertEqual(len(stems), 1)

    def test_existing_identical_file_is_not_duplicated(self):
        (self.dest / "2024/03").mkdir(parents=True)
        (self.dest / "2024/03/IMG_1.JPG").write_bytes(b"zelfde")
        backup, ok = self.run_(Asset("a", "IMG_1.JPG", {"original": b"zelfde"}))
        self.assertEqual((ok, backup.new, backup.present, len(self.files())), (True, 0, 1, 1))

    def test_failures_are_listed_and_leave_nothing_behind(self):
        short = Asset("a", "a.jpg", {"original": b"volledig"})
        self.data["a/original"] = b"half"
        broken = Asset("b", "b.jpg", {"original": b"x"})
        self.data["b/original"] = ConnectionError("weg")
        good = Asset("c", "c.jpg", {"original": b"goed"})
        backup, ok = self.run_(short, broken, good)
        self.assertFalse(ok)
        self.assertEqual(len(backup.failures), 2)
        self.assertEqual(self.files(), {"2024/03/c.jpg": b"goed"})

    def test_damaged_copy_is_kept_and_a_new_one_added(self):
        asset = Asset("a", "a.jpg", {"original": b"goed"})
        self.run_(asset)
        (self.dest / "2024/03/a.jpg").write_bytes(b"stuk")
        _, ok = self.run_(asset, verify_existing=True)
        self.assertTrue(ok)
        self.assertEqual(sorted(self.files().values()), [b"goed", b"stuk"])

    def test_short_list_is_not_complete(self):
        _, ok = self.run_(Asset("a", "a.jpg", {"original": b"x"}), expected=2)
        self.assertFalse(ok)

    def test_names_stay_inside_the_folder(self):
        _, ok = self.run_(Asset("a", "../../weg:?.jpg", {"original": b"x"},
                                datetime(1970, 1, 1, tzinfo=timezone.utc)))
        self.assertTrue(ok)
        self.assertEqual(list(self.files()), ["onbekend/_.._weg__.jpg"])

    def test_missing_destination_is_refused(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            ip.main([str(self.tmp / "niet-aangekoppeld"), "--apple-id", "x@example.com"])


if __name__ == "__main__":
    unittest.main()
