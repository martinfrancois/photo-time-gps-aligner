import argparse
import datetime as dt
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import photo_time_gps as fix

ROOT = Path(__file__).resolve().parent


class ClockTests(unittest.TestCase):
    def test_padded_and_invalid_subseconds(self):
        meta = {"ExifIFD:DateTimeOriginal": "2030:01:01 00:00:00"}
        key = "ExifIFD:SubSecTimeOriginal"
        for raw, expected in [
            ("50 ", 500000),
            (" 003 ", 3000),
            ("  ", 0),
            ("", 0),
            (None, 0),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(fix.captured({**meta, key: raw}).microsecond, expected)
        with self.assertRaisesRegex(ValueError, "SubSecTimeOriginal"):
            fix.captured({**meta, key: "123456bad"})

    def test_clock_offset_rolls_date(self):
        source = fix.captured({"ExifIFD:DateTimeOriginal": "2030:07:10 05:53:01"})
        actual = fix.parse_iso_datetime("2030-07-09T22:54:33.27-05:00")
        offset = actual.replace(tzinfo=None) - source
        self.assertEqual(offset.total_seconds(), -25107.73)
        self.assertEqual(source + offset, actual.replace(tzinfo=None))

    def test_missing_fraction_and_leading_zero_fraction(self):
        self.assertEqual(
            fix.captured(
                {
                    "ExifIFD:DateTimeOriginal": "2030:01:01 00:00:00",
                    "ExifIFD:SubSecTimeOriginal": "0012",
                }
            ).microsecond,
            1200,
        )

    def test_gps_no_extrapolation_or_gap_crossing(self):
        track = [[(0, 0, 0, 10), (20, 0, 2, 30)]]

        def when(x):
            return dt.datetime.fromtimestamp(x, fix.UTC)

        self.assertIsNone(fix.position(track, when(-1), 60))
        self.assertIsNone(fix.position(track, when(21), 60))
        self.assertIsNone(fix.position(track, when(10), 5))
        p = fix.position(track, when(10), 60)
        self.assertAlmostEqual(p["lon"], 1)
        self.assertEqual(p["altitude"], 20)
        self.assertEqual(fix.position(track, when(0), 1)["method"], "exact")

    def test_segments_not_joined(self):
        self.assertIsNone(
            fix.position(
                [[(0, 0, 0, None)], [(20, 0, 0, None)]],
                dt.datetime.fromtimestamp(10, fix.UTC),
                60,
            )
        )

    def test_antimeridian(self):
        p = fix.position(
            [[(0, 0, 179, None), (20, 0, -179, None)]],
            dt.datetime.fromtimestamp(10, fix.UTC),
            60,
        )
        self.assertAlmostEqual(abs(p["lon"]), 180)

    def test_unmatched_reasons_and_timestamped_report(self):
        def when(x):
            return dt.datetime.fromtimestamp(x, fix.UTC)

        track = [[(10, 0, 0, None), (100, 0, 0, None)]]
        self.assertIn("No location", fix.unmatched_reason([], when(20), 60))
        self.assertIn("Before", fix.unmatched_reason(track, when(0), 60))
        self.assertIn("After", fix.unmatched_reason(track, when(110), 60))
        self.assertIn("90.00 seconds", fix.unmatched_reason(track, when(20), 60))
        self.assertIn(
            "separate", fix.unmatched_reason([track[0][:1], track[0][1:]], when(20), 60)
        )
        with tempfile.TemporaryDirectory() as directory:
            record = {
                "target": "DSC0001.ARW",
                "original": "DSC0123.ARW",
                "corrected": when(0).isoformat(),
                "gps": None,
                "gps_reason": "Before first GPS point.",
            }
            path = Path(
                fix.unmatched_report(Path(directory), {"records": [record]}, "verified")
            )
            self.assertRegex(
                path.name, r"gps-unmatched-\d{8}T\d{6}\.\d{6}Z-verified.txt"
            )
            self.assertIn("DSC0001.ARW", path.read_text())
            self.assertIn("Before first GPS point.", path.read_text())

    def test_plan_rejects_unsafe_options_before_metadata(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(fix, "exif") as exif:
            root = Path(tmp)
            defaults = {
                "folder": root,
                "backup": root / "backup",
                "resume": False,
                "timezone": "UTC",
                "reference": None,
                "actual": None,
                "gpx": None,
            }
            clock = {"reference": Path("a.ARW"), "actual": "2030-01-01T00:00:00Z"}
            cases = [
                (dict(**clock, calibration=root / "cal.json"), "--calibration"),
                ({"reference": Path("a.ARW")}, "--reference and --actual"),
                (clock | {"actual": "2030-01-01T00:00:00"}, "explicit UTC offset"),
                (clock | {"actual": "2030-01-01T00:00:00+03:00"}, "disagrees"),
            ]
            for flag in ("gps_only", "only_missing_gps"):
                for extra in (clock, {"rename": True}):
                    cases.append(
                        (
                            {flag: True, "gpx": [root / "a.gpx"], **extra},
                            flag.replace("_", "-"),
                        )
                    )
            for options, message in cases:
                with (
                    self.subTest(options=options),
                    self.assertRaisesRegex(ValueError, message),
                ):
                    fix.plan(argparse.Namespace(**(defaults | options)))
            (root / ".photo-clock-fix.json").touch()
            for options in (clock, {"rename": True}):
                with self.assertRaisesRegex(ValueError, "Already processed"):
                    fix.plan(argparse.Namespace(**(defaults | options)))
            exif.assert_not_called()

    def test_direct_correction_rejects_timezone_transitions(self):
        for actual, hours in [
            ("2026-03-08T01:30:00-06:00", 1),  # Nonexistent 02:30
            ("2026-11-01T00:30:00-05:00", 1),  # Ambiguous 01:30
            ("2026-03-08T01:30:00-06:00", 2),  # Different offset at 03:30
        ]:
            with (
                self.subTest(actual=actual, hours=hours),
                tempfile.TemporaryDirectory() as tmp,
            ):
                folder = Path(tmp).resolve()
                metas = []
                for name, hour in [("a.ARW", 0), ("b.ARW", hours)]:
                    path = folder / name
                    path.write_bytes(b"headerraw")
                    metas.append(
                        {
                            "SourceFile": str(path),
                            "ExifIFD:DateTimeOriginal": f"2026:01:01 {hour:02}:00:00",
                            "SubIFD:StripOffsets": 6,
                            "SubIFD:StripByteCounts": 3,
                        }
                    )
                args = argparse.Namespace(
                    folder=folder,
                    backup=folder / "backup",
                    reference=Path("a.ARW"),
                    actual=actual,
                    timezone="America/Chicago",
                    gpx=None,
                    extensions="ARW",
                    prefix="DSC",
                    digits=4,
                    max_gap=60,
                    resume=False,
                )
                with (
                    patch.object(fix, "exif", return_value=metas),
                    self.assertRaisesRegex(ValueError, "timezone offset transition"),
                ):
                    fix.plan(args)
                self.assertFalse(args.backup.exists())

    def test_plan_rejects_unsafe_photo_inventory(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            photos = [folder / "a.arw", folder / "b.arw"]
            for path in photos:
                path.touch()
            args = argparse.Namespace(
                folder=folder,
                backup=folder / "backup",
                resume=False,
                timezone="UTC",
                reference=photos[0],
                actual="2030-01-01T00:00:00Z",
                gpx=None,
                extensions="arw",
                rename=True,
                prefix="IMG",
                digits=2,
            )
            metas = [
                {
                    "SourceFile": str(p),
                    "ExifIFD:DateTimeOriginal": "2030:01:01 00:00:00",
                    "IFD0:Model": "Example",
                    "Sony:InternalSerialNumber": str(i),
                }
                for i, p in enumerate(photos)
            ]
            with patch.object(fix, "exif", return_value=metas) as exif:
                with self.assertRaisesRegex(ValueError, "Mixed cameras"):
                    fix.plan(args)
                metas[1]["Sony:InternalSerialNumber"] = "0"
                with (
                    patch.object(fix, "strip", return_value=(0, 0)),
                    self.assertRaisesRegex(ValueError, "Unsupported RAW layout"),
                ):
                    fix.plan(args)

                def inventory(*args, **kwargs):
                    (folder / "IMG01.ARW").touch()
                    return metas

                exif.side_effect = inventory
                with self.assertRaisesRegex(ValueError, "Destination collision"):
                    fix.plan(args)

    def test_only_missing_gps_distinguishes_empty_and_fully_tagged_folders(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(fix, "exif") as exif,
        ):
            folder = Path(directory).resolve() / "photos"
            folder.mkdir()
            args = argparse.Namespace(
                folder=folder,
                backup=folder.parent / "backup",
                gpx=[folder / "track.gpx"],
                only_missing_gps=True,
                reference=None,
                actual=None,
                timezone=None,
                extensions="nef",
                resume=False,
            )
            for only_missing_gps in (False, True):
                args.only_missing_gps = only_missing_gps
                with self.assertRaisesRegex(ValueError, "No matching photos found"):
                    fix.plan(args)
            exif.assert_not_called()
            photo = folder / "image.NEF"
            photo.touch()
            exif.return_value = [
                {"SourceFile": str(photo), "GPS:GPSLatitude": 0, "GPS:GPSLongitude": 0}
            ]
            with self.assertRaisesRegex(
                ValueError, "All matching photos already have GPS tags"
            ):
                fix.plan(args)
            exif.assert_called_once_with([photo], gps_inventory=True)

    def test_plan_accepts_reference_paths_to_selected_photos(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            folder = root / "output" / "photos"
            folder.mkdir(parents=True)
            photo = folder / "DSC00010.ARW"
            original = b"header" + b"raw" * 100
            photo.write_bytes(original)
            outside = root / photo.name
            outside.write_bytes(b"not a selected photo")
            meta = {
                "SourceFile": str(photo),
                "ExifIFD:DateTimeOriginal": "2030:07:09 20:00:00",
                "System:FileSize": photo.stat().st_size,
                "System:FileModifyDate": dt.datetime.fromtimestamp(
                    photo.stat().st_mtime, fix.UTC
                ).strftime("%Y:%m:%d %H:%M:%S%z"),
                "SubIFD:StripOffsets": 6,
                "SubIFD:StripByteCounts": 300,
            }
            args = argparse.Namespace(
                folder=Path("output/photos"),
                backup=root / "backup",
                actual="2030-07-09T19:58:30-05:00",
                timezone="America/Chicago",
                gpx=None,
                extensions="ARW",
                prefix="DSC",
                digits=4,
                max_gap=60,
                resume=False,
                rename=False,
            )
            cwd = Path.cwd()
            try:
                os.chdir(root)
                for index, reference in enumerate(
                    (
                        Path(photo.name),
                        Path("output/photos") / photo.name,
                        photo,
                        Path("../photos") / photo.name,
                    )
                ):
                    with self.subTest(reference=reference):
                        args.reference = reference
                        args.backup = root / f"backup-{index}"
                        with (
                            patch.object(fix, "exif", return_value=[meta]),
                            patch.object(
                                fix.subprocess, "check_output", return_value="test"
                            ),
                        ):
                            fix.plan(args)
                        manifest = fix.load(args.backup)
                        self.assertEqual(manifest["reference"], photo.name)
                        self.assertEqual(manifest["offset_seconds"], -90.0)
                        self.assertEqual(
                            {
                                key: manifest[key]
                                for key in (
                                    "timeline_max_gap",
                                    "stationary_radius",
                                    "stationary_max_gap",
                                    "max_accuracy",
                                    "gpx_gap_policy",
                                )
                            },
                            {
                                "timeline_max_gap": 600,
                                "stationary_radius": 50,
                                "stationary_max_gap": 3600,
                                "max_accuracy": 50,
                                "gpx_gap_policy": "auto",
                            },
                        )
                        self.assertEqual(photo.read_bytes(), original)
                args.backup = root / "invalid-backup"
                (root / "src").mkdir()
                for reference in (outside, Path("src/..") / photo.name):
                    with self.subTest(reference=reference):
                        args.reference = reference
                        with (
                            patch.object(fix, "exif") as exif,
                            self.assertRaisesRegex(
                                ValueError,
                                "Reference must be one of the selected photos",
                            ),
                        ):
                            fix.plan(args)
                        exif.assert_not_called()
                        self.assertFalse(args.backup.exists())
            finally:
                os.chdir(cwd)

    def test_plan_resume_and_shutter_order_through_rollover(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory).resolve() / "photos"
            folder.mkdir()
            backup = Path(directory) / "backup"
            metas = []
            for name, count in [("DSC09999.ARW", 12), ("DSC00001.ARW", 13)]:
                path = folder / name
                path.write_bytes(b"header" + b"raw" * 100)
                metas.append(
                    {
                        "SourceFile": str(path),
                        "ExifIFD:DateTimeOriginal": "2030:07:10 01:00:00",
                        "System:FileSize": path.stat().st_size,
                        "System:FileModifyDate": dt.datetime.fromtimestamp(
                            path.stat().st_mtime, fix.UTC
                        ).strftime("%Y:%m:%d %H:%M:%S%z"),
                        "SubIFD:StripOffsets": 6,
                        "SubIFD:StripByteCounts": 300,
                        "Sony:ShutterCount": count,
                    }
                )
            args = argparse.Namespace(
                folder=folder,
                backup=backup,
                reference=Path("DSC09999.ARW"),
                actual="2030-07-09T18:00:00-05:00",
                timezone="America/Chicago",
                gpx=None,
                extensions="ARW",
                prefix="DSC",
                digits=4,
                max_gap=60,
                resume=False,
                rename=True,
            )
            real_backup = fix.backup_one
            calls = []

            def interrupted(path, meta, dest):
                calls.append(path)
                if len(calls) == 2:
                    raise OSError("simulated interruption")
                return real_backup(path, meta, dest)

            with (
                patch.object(fix, "exif", return_value=metas),
                patch.object(fix.subprocess, "check_output", return_value="test"),
                patch.object(fix, "backup_one", side_effect=interrupted),
                self.assertRaisesRegex(OSError, "interruption"),
            ):
                fix.plan(args)
            args.resume = True
            with (
                patch.object(
                    fix,
                    "exif",
                    side_effect=AssertionError("resume should reuse saved metadata"),
                ),
                patch.object(fix.subprocess, "check_output", return_value="test"),
            ):
                fix.plan(args)
            manifest = fix.load(backup)
            self.assertEqual(
                [r["original"] for r in manifest["records"]],
                ["DSC09999.ARW", "DSC00001.ARW"],
            )
            for i, r in enumerate(manifest["records"]):
                fix.reconstructed(backup, i, r, folder / r["original"], r["metadata"])
            self.assertEqual(len(list(backup.glob("gps-unmatched-*.txt"))), 1)

    def test_backup_reconstruction_and_corruption_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "bytes").mkdir()
            original = folder / "original"
            original.write_bytes(b"HEADER" + b"raw" * 100 + b"TAIL")
            meta = {"SubIFD:StripOffsets": 6, "SubIFD:StripByteCounts": 300}
            backup = fix.backup_one(original, meta, folder / "bytes/0.gz")
            edited = folder / "edited"
            edited.write_bytes(b"NEW HEADER" + b"raw" * 100 + b"CHANGED TAIL")
            new_meta = {"SubIFD:StripOffsets": 10, "SubIFD:StripByteCounts": 300}
            output = folder / "restored"
            with output.open("wb") as f:
                fix.reconstructed(folder, 0, {"backup": backup}, edited, new_meta, f)
            self.assertEqual(output.read_bytes(), original.read_bytes())
            edited.write_bytes(b"NEW HEADER" + b"bad" * 100 + b"CHANGED TAIL")
            with self.assertRaisesRegex(ValueError, "integrity"):
                fix.reconstructed(folder, 0, {"backup": backup}, edited, new_meta)

    def test_apply_ignores_error_substring_in_a_warning_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "Error-test"
            folder.mkdir()
            original = folder / "DSC0001.ARW"
            original.write_bytes(b"HEADER" + b"raw" * 20)
            backup = root / "backup"
            (backup / "bytes").mkdir(parents=True)
            fix.save(
                backup / "manifest.json",
                {
                    "ready": True,
                    "folder": str(folder),
                    "run_id": "run",
                    "filesystem_dates_prepared": True,
                    "records": [
                        {
                            "original": "DSC0001.ARW",
                            "stage": ".stage-DSC0001.ARW",
                            "target": "DSC0001.ARW",
                            "correct_time": True,
                            "corrected": "2030-07-10T01:00:00-05:00",
                            "gps": None,
                            "gps_reason": "No track.",
                            "metadata": {},
                            "backup": {
                                "sha256": hashlib.sha256(
                                    original.read_bytes()
                                ).hexdigest(),
                                "mode": original.stat().st_mode,
                            },
                        }
                    ],
                },
            )
            warning = (
                f"Warning: [minor] Oversized SubIFD StripByteCounts - {original}\n"
            )

            def run_with(stderr):
                def fake_run(cmd, **kwargs):
                    (folder / ".stage-DSC0001.ARW").write_bytes(b"HEADER" + b"raw" * 20)
                    return fix.subprocess.CompletedProcess(
                        cmd, 0, "1 image files updated\n", stderr
                    )

                return fake_run

            args = argparse.Namespace(backup=backup, workers=1)
            with (
                patch.object(fix.subprocess, "run", side_effect=run_with(warning)),
                patch.object(fix, "exif", return_value=[{}]),
                patch.object(fix, "check_metadata"),
                patch.object(fix, "reconstructed"),
            ):
                fix.apply(args)

            (backup / "state.json").unlink()
            original.write_bytes(b"HEADER" + b"raw" * 20)
            for failure in (
                f"Error: File not found - {original}\n",
                (
                    'Warning: Error 256 running "setfile" to set FileCreateDate'
                    f" - {original}\n"
                ),
            ):
                with (
                    self.subTest(failure=failure),
                    patch.object(fix.subprocess, "run", side_effect=run_with(failure)),
                    patch.object(fix, "exif", return_value=[{}]),
                    patch.object(fix, "check_metadata"),
                    patch.object(fix, "reconstructed"),
                ):
                    with self.assertRaisesRegex(ValueError, "ExifTool failed"):
                        fix.apply(args)
                    self.assertTrue(original.exists())
                    # The mock writes output even when ExifTool fails. Keep that
                    # unrecorded stage outside the folder for the next independent case.
                    (folder / ".stage-DSC0001.ARW").rename(
                        root / f"failed-stage-{failure.split(':', 1)[0].split()[0]}"
                    )


class RenameCollisionTests(unittest.TestCase):
    def plan_photo(self, root, name, prepare_target=None):
        folder = root / "photos"
        folder.mkdir()
        photo = folder / name
        photo.write_bytes(b"HEADER" + b"raw" * 100)
        args = argparse.Namespace(
            folder=folder,
            backup=root / "backup",
            reference=None,
            actual=None,
            timezone="UTC",
            gpx=None,
            extensions="ARW",
            prefix="DSC",
            digits=4,
            max_gap=60,
            resume=False,
            rename=True,
        )

        def metadata(files, **kwargs):
            self.assertEqual(files, [photo])
            if prepare_target:
                prepare_target(photo, folder / "DSC0001.ARW")
            return [
                {
                    "SourceFile": str(photo),
                    "ExifIFD:DateTimeOriginal": "2030:07:10 01:00:00",
                    "SubIFD:StripOffsets": 6,
                    "SubIFD:StripByteCounts": 300,
                }
            ]

        with (
            patch.object(fix, "exif", side_effect=metadata),
            patch.object(fix.subprocess, "check_output", return_value="test"),
        ):
            fix.plan(args)
        self.assertEqual(photo.read_bytes(), b"HEADER" + b"raw" * 100)
        return fix.load(args.backup)

    def test_rename_accepts_an_existing_selected_file_by_identity(self):
        def alias(photo, target):
            # A hard link exercises the same-file case on case-sensitive hosts.
            if not target.exists():
                os.link(photo, target)
            self.assertTrue(os.path.samefile(photo, target))
            self.assertNotEqual(photo, target)

        for name in ("DSC0001.arw", "dsc0001.arw"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                manifest = self.plan_photo(Path(directory).resolve(), name, alias)
                self.assertEqual(manifest["records"][0]["original"], name)
                self.assertEqual(manifest["records"][0]["target"], "DSC0001.ARW")

    def test_rename_rejects_unselected_destinations(self):
        for kind in ("file", "directory", "symlink", "dangling_symlink"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()

                def destination(photo, target, kind=kind, root=root):
                    if kind == "file":
                        target.write_bytes(b"unselected file")
                    elif kind == "directory":
                        target.mkdir()
                    else:
                        target.symlink_to(
                            photo if kind == "symlink" else root / "missing"
                        )

                with self.assertRaisesRegex(ValueError, "Destination collision"):
                    self.plan_photo(root, "camera.arw", destination)
                self.assertFalse((root / "backup").exists())
                self.assertEqual(
                    (root / "photos" / "camera.arw").read_bytes(),
                    b"HEADER" + b"raw" * 100,
                )
                if kind == "file":
                    self.assertEqual(
                        (root / "photos" / "DSC0001.ARW").read_bytes(),
                        b"unselected file",
                    )

    def test_rename_to_an_unoccupied_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = self.plan_photo(Path(directory).resolve(), "camera.arw")
            self.assertEqual(manifest["records"][0]["target"], "DSC0001.ARW")


class TrackLoadTests(unittest.TestCase):
    def write_track(self, directory, body):
        path = Path(directory) / "track.gpx"
        path.write_text(f"<gpx><trk><trkseg>{body}</trkseg></trk></gpx>")
        return path

    def test_out_of_range_coordinates_are_rejected(self):
        points = [
            ('lat="91" lon="0"', "Invalid GPX coordinates"),
            ('lat="-90.1" lon="0"', "Invalid GPX coordinates"),
            ('lat="0" lon="181"', "Invalid GPX coordinates"),
            ('lat="0" lon="-180.1"', "Invalid GPX coordinates"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            for attributes, message in points:
                with self.subTest(attributes=attributes):
                    path = self.write_track(
                        directory,
                        f"<trkpt {attributes}><time>2030-01-01T00:00:00Z</time></trkpt>",
                    )
                    with self.assertRaisesRegex(ValueError, message):
                        fix.load_track(path)

    def test_optional_elevation(self):
        point = '<trkpt lat="10" lon="20">{}<time>2030-01-01T00:00:00Z</time></trkpt>'
        with tempfile.TemporaryDirectory() as directory:
            for tag, expected in (
                ("", None),
                ("<ele/>", None),
                ("<ele>   </ele>", None),
                ("<ele>0</ele>", 0.0),
                ("<ele> -2.5 </ele>", -2.5),
            ):
                with self.subTest(tag=tag):
                    path = self.write_track(directory, point.format(tag))
                    self.assertEqual(fix.load_track(path)[0][0][3], expected)

    def test_non_finite_elevation_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            for value in ("NaN", "inf", "-inf", "1e999"):
                with self.subTest(value=value):
                    path = self.write_track(
                        directory,
                        f'<trkpt lat="10" lon="20"><ele>{value}</ele>'
                        "<time>2030-01-01T00:00:00Z</time></trkpt>",
                    )
                    with self.assertRaisesRegex(
                        ValueError, "GPX elevation must be finite"
                    ):
                        fix.load_track(path)

    def test_duplicate_trackpoints_with_optional_elevation(self):
        point = '<trkpt lat="0" lon="0"><time>2030-01-01T00:00:00Z</time></trkpt>'
        elevated = point.replace("<time>", "<ele>3</ele><time>")
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_track(directory, point + point)
            self.assertEqual(len(fix.load_track(path)[0]), 1)
            for pair in (point + elevated, elevated + point):
                path = self.write_track(directory, pair)
                with self.assertRaisesRegex(ValueError, "Conflicting GPX points"):
                    fix.load_track(path)

    def test_conflicting_points_at_the_same_time_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_track(
                directory,
                '<trkpt lat="0" lon="0"><time>2030-01-01T00:00:00Z</time></trkpt>'
                '<trkpt lat="1" lon="0"><time>2030-01-01T00:00:00Z</time></trkpt>',
            )
            with self.assertRaisesRegex(
                ValueError, "Conflicting GPX points at the same time"
            ):
                fix.load_track(path)

    def test_empty_gpx_track_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "empty.gpx"
            path.write_text("<gpx></gpx>")
            with self.assertRaisesRegex(
                ValueError, "GPX contains no timestamped track points"
            ):
                fix.load_track(path)
            path.write_text("<gpx><trk><trkseg></trkseg></trk></gpx>")
            with self.assertRaisesRegex(
                ValueError, "GPX contains no timestamped track points"
            ):
                fix.load_track(path)


class CompatibilityEntryPointTests(unittest.TestCase):
    def test_photo_clock_fix_help_delegates_to_photo_time_gps(self):
        # A fixed width keeps argparse from wrapping the two usage lines differently.
        env = {**os.environ, "COLUMNS": "80"}
        compatibility = subprocess.run(
            [sys.executable, str(ROOT / "photo_clock_fix.py"), "--help"],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        current = subprocess.run(
            [sys.executable, str(ROOT / "photo_time_gps.py"), "--help"],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        self.assertEqual(compatibility.returncode, 0)
        self.assertEqual(current.returncode, 0)
        self.assertTrue(compatibility.stdout.startswith("usage: photo_clock_fix.py "))
        self.assertEqual(
            compatibility.stdout.splitlines()[1:],
            current.stdout.splitlines()[1:],
        )
        self.assertIn("{plan,apply,verify,restore}", compatibility.stdout)


class PlanValidationTests(unittest.TestCase):
    def make_args(self, folder, gpx_path, **overrides):
        values = {
            "folder": folder,
            "backup": folder.parent / "backup",
            "gpx": [gpx_path],
            "timeline": None,
            "calibration": None,
            "reference": None,
            "actual": None,
            "timezone": "UTC",
            "extensions": "ARW",
            "prefix": "DSC",
            "digits": 4,
            "rename": False,
            "gps_only": False,
            "only_missing_gps": False,
            "resume": False,
            "max_gap": 60,
        }
        values.update(overrides)
        return argparse.Namespace(**values)

    def make_photo_and_gpx(self, folder):
        photo = folder / "DSC0001.ARW"
        photo.write_bytes(b"header" + b"raw" * 100)
        gpx = folder / "track.gpx"
        gpx.write_text(
            "<gpx><trk><trkseg>"
            '<trkpt lat="0" lon="0"><time>2030-07-10T01:00:00Z</time></trkpt>'
            "</trkseg></trk></gpx>"
        )
        meta = {
            "SourceFile": str(photo),
            "ExifIFD:DateTimeOriginal": "2030:07:10 01:00:00",
            "ExifIFD:OffsetTimeOriginal": "+00:00",
            "System:FileSize": photo.stat().st_size,
            "System:FileModifyDate": dt.datetime.fromtimestamp(
                photo.stat().st_mtime, fix.UTC
            ).strftime("%Y:%m:%d %H:%M:%S%z"),
            "SubIFD:StripOffsets": 6,
            "SubIFD:StripByteCounts": 300,
            "Sony:ShutterCount": 1,
        }
        return photo, gpx, meta

    def test_invalid_prefix_rejected_upfront_only_when_renaming(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(fix, "exif") as exif,
            patch.object(fix, "load_tracks") as load_tracks,
        ):
            folder = Path(directory).resolve() / "photos"
            folder.mkdir()
            _, gpx, _ = self.make_photo_and_gpx(folder)
            for bad_prefix in ("bad/prefix", "", "a b", "DSC\n"):
                with self.subTest(prefix=bad_prefix):
                    args = self.make_args(folder, gpx, rename=True, prefix=bad_prefix)
                    with self.assertRaisesRegex(
                        ValueError,
                        "Prefix must contain only letters, digits, underscores or hyphens",
                    ):
                        fix.plan(args)
            exif.assert_not_called()
            load_tracks.assert_not_called()

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory).resolve() / "photos"
            folder.mkdir()
            photo, gpx, meta = self.make_photo_and_gpx(folder)
            args = self.make_args(folder, gpx, rename=False, prefix="bad/prefix")
            with (
                patch.object(fix, "exif", return_value=[meta]) as exif,
                patch.object(fix.subprocess, "check_output", return_value="test"),
            ):
                fix.plan(args)
            exif.assert_called_once_with([photo], all_tags=True)
            manifest = fix.load(args.backup)
            self.assertEqual(
                [r["target"] for r in manifest["records"]], ["DSC0001.ARW"]
            )

    def test_empty_extensions_rejected_upfront_and_trailing_commas_ignored(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(fix, "exif") as exif,
            patch.object(fix, "load_tracks") as load_tracks,
        ):
            folder = Path(directory).resolve() / "photos"
            folder.mkdir()
            _, gpx, _ = self.make_photo_and_gpx(folder)
            for bad_extensions in ("", "   ", ",", " , , ", ".", "..., ."):
                with self.subTest(extensions=bad_extensions):
                    args = self.make_args(folder, gpx, extensions=bad_extensions)
                    with self.assertRaisesRegex(
                        ValueError,
                        "--extensions must include at least one file extension",
                    ):
                        fix.plan(args)
            exif.assert_not_called()
            load_tracks.assert_not_called()

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory).resolve() / "photos"
            folder.mkdir()
            photo, gpx, meta = self.make_photo_and_gpx(folder)
            (folder / "notes.txt").write_text("ignore")
            args = self.make_args(folder, gpx, extensions=" , ARW , . , ")
            with (
                patch.object(fix, "exif", return_value=[meta]) as exif,
                patch.object(fix.subprocess, "check_output", return_value="test"),
            ):
                fix.plan(args)
            exif.assert_called_once_with([photo], all_tags=True)
            manifest = fix.load(args.backup)
            self.assertEqual(
                [r["original"] for r in manifest["records"]], ["DSC0001.ARW"]
            )


if __name__ == "__main__":
    unittest.main()
