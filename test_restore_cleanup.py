import argparse
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import photo_time_gps as fix


class RestoreCleanupTests(unittest.TestCase):
    def make_fixture(
        self, root, *, stage="stage.arw", original="DSC0001.ARW", target=None
    ):
        folder = root / "photos"
        folder.mkdir()
        backup = root / "backup"
        backup.mkdir()
        output = root / "restored"
        raw = b"RAWDATA" * 4
        target_name = original if target is None else target
        manifest = {
            "ready": True,
            "folder": str(folder),
            "records": [
                {
                    "stage": stage,
                    "original": original,
                    "target": target_name,
                    "backup": {
                        "sha256": hashlib.sha256(b"FULL" + raw).hexdigest(),
                        "length": len(raw),
                        "raw_sha256": hashlib.sha256(raw).hexdigest(),
                        "atime_ns": 1_700_000_000_000_000_000,
                        "mtime_ns": 1_700_000_000_000_000_000,
                        "mode": 0o644,
                    },
                }
            ],
        }
        (backup / "manifest.json").write_text(json.dumps(manifest))
        args = argparse.Namespace(backup=backup, output=output)
        return folder, output, raw, args

    def test_restore_deduplicates_identical_original_and_target(self):
        with tempfile.TemporaryDirectory() as directory:
            folder, _output, raw, args = self.make_fixture(Path(directory))
            photo = folder / "DSC0001.ARW"
            photo.write_bytes(b"HEAD" + b"X" * len(raw))
            meta = {"SubIFD:StripOffsets": 4, "SubIFD:StripByteCounts": len(raw)}
            seen = []

            def fake_exif(paths):
                seen.extend(paths)
                return [meta]

            with (
                patch.object(fix, "exif", side_effect=fake_exif),
                patch.object(fix, "hash_region", wraps=fix.hash_region) as hash_spy,
                self.assertRaisesRegex(ValueError, "Photo missing: DSC0001.ARW"),
            ):
                fix.restore(args)

            self.assertEqual(seen, [photo])
            self.assertEqual(hash_spy.call_count, 1)

    def test_restore_deduplicates_symlink_preserving_candidate_order(self):
        with tempfile.TemporaryDirectory() as directory:
            folder, _output, raw, args = self.make_fixture(
                Path(directory),
                stage=".stage.ARW",
                original="DSC0001.ARW",
                target="RENAMED.ARW",
            )
            stage = folder / ".stage.ARW"
            original = folder / "DSC0001.ARW"
            target = folder / "RENAMED.ARW"
            stage.write_bytes(b"HEAD" + b"X" * len(raw))
            target.write_bytes(b"HEAD" + b"Y" * len(raw))
            try:
                original.symlink_to(stage)
            except OSError as exc:
                self.skipTest(f"symlinks unavailable: {exc}")
            meta = {"SubIFD:StripOffsets": 4, "SubIFD:StripByteCounts": len(raw)}
            seen = []

            def fake_exif(paths):
                seen.extend(paths)
                return [meta]

            with (
                patch.object(fix, "exif", side_effect=fake_exif),
                self.assertRaisesRegex(ValueError, "Photo missing: DSC0001.ARW"),
            ):
                fix.restore(args)

            self.assertEqual(seen, [stage, target])

    def test_restore_checks_hard_links_to_one_file_once(self):
        with tempfile.TemporaryDirectory() as directory:
            folder, _output, raw, args = self.make_fixture(
                Path(directory), target="RENAMED.ARW"
            )
            original = folder / "DSC0001.ARW"
            original.write_bytes(b"HEAD" + b"X" * len(raw))
            (folder / "RENAMED.ARW").hardlink_to(original)
            meta = {"SubIFD:StripOffsets": 4, "SubIFD:StripByteCounts": len(raw)}

            with (
                patch.object(fix, "exif", return_value=[meta]) as exif,
                patch.object(fix, "hash_region", wraps=fix.hash_region) as hash_spy,
                self.assertRaisesRegex(ValueError, "Photo missing: DSC0001.ARW"),
            ):
                fix.restore(args)

            exif.assert_called_once_with([original])
            self.assertEqual(hash_spy.call_count, 1)

    def test_restore_cleans_up_restoring_temp_on_reconstructed_error(self):
        with tempfile.TemporaryDirectory() as directory:
            folder, output, raw, args = self.make_fixture(Path(directory))
            photo = folder / "DSC0001.ARW"
            photo.write_bytes(b"HEAD" + raw)
            meta = {"SubIFD:StripOffsets": 4, "SubIFD:StripByteCounts": len(raw)}

            def failing_reconstructed(_backup, _index, _record, _source, _meta, out):
                out.write(b"partial")
                raise ValueError("RAW length changed")

            with (
                patch.object(fix, "exif", return_value=[meta]),
                patch.object(fix, "reconstructed", side_effect=failing_reconstructed),
                self.assertRaisesRegex(ValueError, "RAW length changed"),
            ):
                fix.restore(args)

            self.assertFalse((output / "DSC0001.ARW.restoring").exists())
            self.assertFalse((output / "DSC0001.ARW").exists())
            self.assertEqual(list(output.iterdir()), [])

    def test_restore_cleans_up_restoring_temp_on_finalize_error(self):
        with tempfile.TemporaryDirectory() as directory:
            folder, output, raw, args = self.make_fixture(Path(directory))
            photo = folder / "DSC0001.ARW"
            photo.write_bytes(b"HEAD" + raw)
            meta = {"SubIFD:StripOffsets": 4, "SubIFD:StripByteCounts": len(raw)}

            def fake_reconstructed(_backup, _index, _record, _source, _meta, out):
                out.write(b"FULL" + raw)

            with (
                patch.object(fix, "exif", return_value=[meta]),
                patch.object(fix, "reconstructed", side_effect=fake_reconstructed),
                patch.object(os, "utime", side_effect=OSError("utime failed")),
                self.assertRaisesRegex(OSError, "utime failed"),
            ):
                fix.restore(args)

            self.assertFalse((output / "DSC0001.ARW.restoring").exists())
            self.assertFalse((output / "DSC0001.ARW").exists())
            self.assertEqual(list(output.iterdir()), [])

    def test_restore_does_not_unlink_preexisting_restoring_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            folder, output, raw, args = self.make_fixture(Path(directory))
            photo = folder / "DSC0001.ARW"
            photo.write_bytes(b"HEAD" + raw)
            output.mkdir()
            blocker = output / "DSC0001.ARW.restoring"
            blocker.mkdir()
            meta = {"SubIFD:StripOffsets": 4, "SubIFD:StripByteCounts": len(raw)}

            with (
                patch.object(fix, "exif", return_value=[meta]),
                self.assertRaises(IsADirectoryError),
            ):
                fix.restore(args)

            self.assertTrue(blocker.is_dir())
            self.assertFalse((output / "DSC0001.ARW").exists())

    def test_restore_success_leaves_no_restoring_file(self):
        with tempfile.TemporaryDirectory() as directory:
            folder, output, raw, args = self.make_fixture(Path(directory))
            photo = folder / "DSC0001.ARW"
            photo.write_bytes(b"HEAD" + raw)
            meta = {"SubIFD:StripOffsets": 4, "SubIFD:StripByteCounts": len(raw)}

            def fake_reconstructed(_backup, _index, _record, _source, _meta, out):
                out.write(b"FULL" + raw)

            with (
                patch.object(fix, "exif", return_value=[meta]),
                patch.object(fix, "reconstructed", side_effect=fake_reconstructed),
            ):
                fix.restore(args)

            restored = output / "DSC0001.ARW"
            self.assertEqual(restored.read_bytes(), b"FULL" + raw)
            self.assertFalse((output / "DSC0001.ARW.restoring").exists())


if __name__ == "__main__":
    unittest.main()
