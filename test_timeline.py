"""Synthetic location data only."""

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import photo_time_gps as app
from test_integration import synthetic_raw
from timeline import Timeline


def signal(stamp, accuracy=4, point="10°, 20°", source="GPS"):
    return {
        "position": {
            "timestamp": stamp,
            "LatLng": point,
            "accuracyMeters": accuracy,
            "source": source,
            "altitudeMeters": 999,
        }
    }


class TimelineTests(unittest.TestCase):
    def test_utf8_degree_signs_in_c_locale(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "signals.json"
            data = {"rawSignals": [signal("2030-01-01T00:00:00Z")]}
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            self.assertIn("10°, 20°".encode(), path.read_bytes())

            # Python chooses its default encoding at startup.
            script = (
                "import sys\n"
                "from pathlib import Path\n"
                "from timeline import Timeline\n"
                "print(Timeline(Path(sys.argv[1])).stats['accepted'])"
            )
            result = subprocess.run(
                [sys.executable, "-c", script, str(path)],
                cwd=Path(__file__).parent,
                env={
                    **os.environ,
                    "LC_ALL": "C",
                    "PYTHONCOERCECLOCALE": "0",
                    "PYTHONUTF8": "0",
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "1")

    def test_distinguishes_null_and_malformed_accuracy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "signals.json"
            signals = [
                signal(f"2030-01-01T00:00:0{i}Z", accuracy=value)
                for i, value in enumerate((4, None, True, False, "bad"))
            ]
            path.write_text(json.dumps({"rawSignals": signals}))
            stats = Timeline(path).stats
            self.assertEqual(stats["accepted"], 1)
            self.assertEqual(stats["malformed"], 3)
            self.assertEqual(stats["inaccurate_or_missing_accuracy"], 1)

    def test_missing_sources_do_not_break_interpolation(self):
        for source in (None, "", "  ", 42):
            with (
                self.subTest(source=source),
                tempfile.TemporaryDirectory() as directory,
            ):
                path = Path(directory) / "signals.json"
                signals = [
                    signal("2030-01-01T00:00:00Z"),
                    signal("2030-01-01T00:00:20Z", source=source),
                ]
                path.write_text(json.dumps({"rawSignals": signals}))
                result, reason = Timeline(path).match(
                    dt.datetime.fromisoformat("2030-01-01T00:00:10+00:00"),
                    60,
                    app.position,
                    app.unmatched_reason,
                )
                self.assertIsNone(reason)
                self.assertEqual(result["sources"], ["GPS", "UNKNOWN"])
                self.assertEqual(result["processing_method"], "MANUAL")

    def test_accuracy_duplicates_timezone_and_gap_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.json"
            path.write_text(
                json.dumps(
                    {
                        "rawSignals": [
                            signal("2030-07-09T12:00:00-04:00"),
                            signal(
                                "2030-07-09T16:00:20Z",
                                point="10°, 20.001°",
                                source="WIFI",
                            ),
                            signal("2030-07-09T16:00:30Z", accuracy=100),
                            signal("2030-07-09T16:00:40Z", point="11°, 20°"),
                            signal("2030-07-09T16:00:40Z", point="12°, 20°"),
                            signal("bad"),
                            signal("2030-07-09T16:10:00Z"),
                        ],
                        "semanticSegments": [{"visit": {"deliberately": "ignored"}}],
                    }
                )
            )
            track = Timeline(path)
            self.assertEqual(track.stats["accepted"], 3)
            self.assertEqual(track.stats["inaccurate_or_missing_accuracy"], 1)
            self.assertEqual(track.stats["conflicting_timestamps"], 1)
            self.assertEqual(track.stats["malformed"], 1)

            def match(stamp):
                return track.match(
                    dt.datetime.fromisoformat(stamp),
                    60,
                    app.position,
                    app.unmatched_reason,
                )

            result, reason = match("2030-07-09T16:00:10+00:00")
            self.assertIsNone(reason)
            self.assertAlmostEqual(result["lon"], 20.0005, places=6)
            self.assertEqual(result["sources"], ["GPS", "WIFI"])
            self.assertEqual(result["processing_method"], "MANUAL")
            self.assertIsNone(result["altitude"])
            for time, expected in [
                ("15:59:59", "Before first Timeline position by 1.00 seconds"),
                ("16:10:01", "After last Timeline position by 1.00 seconds"),
                ("16:01:00", "Timeline gap of 580.00 seconds exceeds 60-second limit"),
            ]:
                with self.subTest(time=time):
                    result, reason = match(f"2030-07-09T{time}+00:00")
                    self.assertIsNone(result)
                    self.assertIn(expected, reason)
                    self.assertIn("at most 50 m", reason)
                    self.assertNotIn("GPS", reason)

    def test_unsupported_export_and_no_acceptable_points_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.json"
            for data in [
                {"semanticSegments": []},
                {"rawSignals": []},
                {"rawSignals": [signal("2030-07-09T16:00:00")]},
            ]:
                path.write_text(json.dumps(data))
                with self.assertRaises(ValueError):
                    Timeline(path)

    @unittest.skipUnless(shutil.which("exiftool"), "ExifTool required")
    def test_reuse_calibration_in_different_zone_timeline_rename_restore(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            photos = root / "photos"
            photos.mkdir()
            original = photos / "old-name.ARW"
            synthetic_raw(original, "2030:07:09 21:00:00")
            subprocess.run(
                [
                    "exiftool",
                    "-overwrite_original",
                    "-OffsetTimeOriginal=+02:00",
                    str(original),
                ],
                check=True,
                capture_output=True,
            )
            original_bytes = original.read_bytes()
            metadata = app.exif([original], True)[0]
            calibration = root / "calibration.json"
            calibration.write_text(
                json.dumps(
                    {
                        "ready": True,
                        "reference": "reference.ARW",
                        "actual": "2030-07-09T14:01:32.27-05:00",
                        "records": [
                            {"original": "reference.ARW", "metadata": metadata}
                        ],
                    }
                )
            )
            timeline = root / "synthetic.json"
            timeline.write_text(
                json.dumps(
                    {
                        "rawSignals": [
                            signal("2030-07-09T19:01:30Z"),
                            signal("2030-07-09T19:01:35Z"),
                        ]
                    }
                )
            )
            backup = root / "backup"

            def cli(*args, success=True):
                result = subprocess.run(
                    [sys.executable, app.__file__, *map(str, args)],
                    capture_output=True,
                    check=False,
                    text=True,
                )
                self.assertEqual(
                    result.returncode == 0, success, result.stdout + result.stderr
                )

            cli(
                "plan",
                photos,
                "--calibration",
                calibration,
                "--timezone",
                "America/New_York",
                "--timeline",
                timeline,
                "--rename",
                "--backup",
                backup,
            )
            manifest = app.load(backup)
            self.assertEqual(manifest["utc_correction_seconds"], 92.27)
            self.assertEqual(
                manifest["records"][0]["corrected"], "2030-07-09T15:01:32.270000-04:00"
            )
            cli("apply", "--backup", backup)
            cli("verify", "--backup", backup)
            self.assertEqual(
                json.loads((backup / "verification.json").read_text())["failures"], []
            )
            cli("restore", "--backup", backup, "--output", root / "restored")
            self.assertEqual(
                (root / "restored" / "old-name.ARW").read_bytes(), original_bytes
            )
            cli(
                "plan",
                photos,
                "--gps-only",
                "--timeline",
                timeline,
                "--backup",
                root / "gps-only",
            )
            cli("apply", "--backup", root / "gps-only")
            cli("verify", "--backup", root / "gps-only")
            # Changed camera timezone must not silently reuse the calibration.
            other = root / "other"
            other.mkdir()
            synthetic_raw(other / "different.ARW", "2030:07:09 21:00:00")
            cli(
                "plan",
                other,
                "--calibration",
                calibration,
                "--timezone",
                "America/New_York",
                "--backup",
                root / "rejected",
                success=False,
            )
