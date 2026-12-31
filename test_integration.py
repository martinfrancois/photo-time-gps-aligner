"""End-to-end GPS-only checks using synthetic TIFF RAW bytes, never personal media."""

import json
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import photo_time_gps as app


def synthetic_raw(path, stamp):
    data = bytearray(608)
    data[:8] = struct.pack("<2sHI", b"II", 42, 8)

    def ifd(offset, entries):
        struct.pack_into("<H", data, offset, len(entries))
        for i, (tag, kind, count, value) in enumerate(sorted(entries)):
            struct.pack_into(
                "<HHII", data, offset + 2 + i * 12, tag, kind, count, value
            )
        struct.pack_into("<I", data, offset + 2 + len(entries) * 12, 0)

    ifd(8, [(330, 4, 1, 200)])
    ifd(
        200,
        [
            (254, 4, 1, 0),
            (256, 4, 1, 2),
            (257, 4, 1, 2),
            (258, 3, 1, 16),
            (259, 3, 1, 1),
            (262, 3, 1, 1),
            (273, 4, 1, 600),
            (278, 4, 1, 2),
            (279, 4, 1, 8),
        ],
    )
    data[600:] = bytes(range(8))
    path.write_bytes(data)
    subprocess.run(
        [
            "exiftool",
            "-overwrite_original",
            f"-DateTimeOriginal={stamp}",
            "-OffsetTimeOriginal=-05:00",
            str(path),
        ],
        capture_output=True,
        check=True,
    )


@unittest.skipUnless(shutil.which("exiftool"), "ExifTool required for integration test")
class IntegrationTests(unittest.TestCase):
    def test_case_only_rename_preserves_and_restores_synthetic_raw(self):
        for name in ("DSC0001.arw", "dsc0001.arw"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                photos = root / "photos"
                photos.mkdir()
                original = photos / name
                synthetic_raw(original, "2030:07:09 20:00:00")
                original_bytes = original.read_bytes()
                backup = root / "recovery"

                def cli(*args):
                    result = subprocess.run(
                        [sys.executable, app.__file__, *map(str, args)],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(
                        result.returncode, 0, result.stdout + result.stderr
                    )

                cli("plan", photos, "--rename", "--backup", backup)
                self.assertEqual(original.read_bytes(), original_bytes)
                self.assertEqual(app.load(backup)["records"][0]["original"], name)
                cli("apply", "--backup", backup)
                self.assertEqual((photos / "DSC0001.ARW").read_bytes(), original_bytes)
                self.assertEqual(
                    [
                        path.name
                        for path in photos.iterdir()
                        if path.suffix.lower() == ".arw"
                    ],
                    ["DSC0001.ARW"],
                )
                cli("verify", "--backup", backup)
                self.assertEqual(
                    json.loads((backup / "verification.json").read_text())["failures"],
                    [],
                )
                cli("restore", "--backup", backup, "--output", root / "restored")
                self.assertEqual(
                    (root / "restored" / name).read_bytes(), original_bytes
                )

    def test_fractional_actual_survives_plan_apply_verify_and_restore(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            photos = root / "photos"
            photos.mkdir()
            original = photos / "reference.ARW"
            synthetic_raw(original, "2030:07:09 21:00:00")
            original_bytes = original.read_bytes()
            backup = root / "recovery"

            def cli(*args):
                result = subprocess.run(
                    [sys.executable, app.__file__, *map(str, args)],
                    capture_output=True,
                    check=False,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            cli(
                "plan",
                photos,
                "--reference",
                "reference.ARW",
                "--actual",
                "2030-07-09T20:59:58.27-05:00",
                "--timezone",
                "America/Chicago",
                "--backup",
                backup,
            )
            manifest = app.load(backup)
            self.assertEqual(manifest["actual"], "2030-07-09T20:59:58.27-05:00")
            self.assertEqual(
                manifest["records"][0]["corrected"], "2030-07-09T20:59:58.270000-05:00"
            )
            cli("apply", "--backup", backup)
            cli("verify", "--backup", backup)
            self.assertEqual(
                json.loads((backup / "verification.json").read_text())["failures"], []
            )
            cli("restore", "--backup", backup, "--output", root / "restored")
            self.assertEqual(
                (root / "restored" / original.name).read_bytes(), original_bytes
            )

    def test_gps_match_with_altitude_clears_stale_accuracy_in_exif_and_xmp(self):
        self._gps_match_with_altitude_and_xmp("Other synthetic toolkit 1.0")

    def test_gps_match_preserves_absent_toolkit_with_other_xmp(self):
        self._gps_match_with_altitude_and_xmp("")

    def _gps_match_with_altitude_and_xmp(self, toolkit):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            photos = root / "photos"
            photos.mkdir()
            photo = photos / "photo.ARW"
            synthetic_raw(photo, "2030:07:09 20:00:00")
            subprocess.run(
                [
                    "exiftool",
                    "-overwrite_original",
                    "-GPS:GPSHPositioningError=50",
                    "-XMP-exif:GPSHPositioningError=50",
                    "-GPS:GPSDOP=42",
                    "-GPS:GPSStatus#=A",
                    "-GPS:GPSMeasureMode=3",
                    "-GPS:GPSSatellites=08",
                    "-GPS:GPSDifferential#=1",
                    "-XMP-exif:GPSDOP=42",
                    "-XMP-exif:GPSStatus#=A",
                    "-XMP-exif:GPSMeasureMode=3",
                    "-XMP-exif:GPSSatellites=08",
                    "-XMP-exif:GPSDifferential#=1",
                    "-GPS:GPSDestLatitude=19",
                    "-GPS:GPSDestLatitudeRef=N",
                    "-GPS:GPSSpeed=12",
                    "-GPS:GPSSpeedRef=K",
                    "-XMP-exif:GPSLatitude=-1.5",
                    "-XMP-exif:GPSLongitude=-2.5",
                    "-XMP-exif:GPSAltitude=50",
                    "-XMP-exif:GPSAltitudeRef#=1",
                    "-XMP-exif:GPSDateTime=2029:01:01 12:00:00Z",
                    "-XMP-exif:GPSMapDatum=Old",
                    "-XMP-exif:GPSProcessingMethod=MANUAL",
                    "-XMP-dc:Description=keep this synthetic description",
                    f"-XMP-x:XMPToolkit={toolkit}",
                    "-XMP-iptcExt:LocationCreatedGPSLatitude=45.5",
                    "-XMP-iptcExt:LocationCreatedGPSLongitude=65",
                    "-XMP-iptcExt:LocationCreatedGPSAltitude=5",
                    "-XMP-iptcExt:LocationCreatedGPSAltitudeRef#=1",
                    "-XMP-iptcExt:LocationCreatedCity=Bern",
                    "-XMP-iptcExt:LocationShownGPSLatitude=47",
                    "-XMP-exif:GPSDestLatitude=12.5",
                    "-XMP-exif:GPSDestLongitude=22.5",
                    str(photo),
                ],
                capture_output=True,
                check=True,
            )
            original = photo.read_bytes()
            orig_tags = app.exif([photo], all_tags=True)[0]
            self.assertTrue(app.XMP_CAPTURE_FIX_KEYS <= orig_tags.keys())
            self.assertEqual(orig_tags.get("XMP-x:XMPToolkit"), toolkit or None)
            gpx = root / "track.gpx"
            gpx.write_text(
                '<gpx><trk><trkseg><trkpt lat="10" lon="20"><ele>424</ele><time>2030-07-10T00:59:59Z</time></trkpt><trkpt lat="10" lon="20"><ele>424</ele><time>2030-07-10T01:00:01Z</time></trkpt></trkseg></trk></gpx>'
            )
            backup = root / "recovery"
            for args in [
                ("plan", photos, "--gps-only", "--gpx", gpx, "--backup", backup),
                ("apply", "--backup", backup),
                ("verify", "--backup", backup),
            ]:
                result = subprocess.run(
                    [sys.executable, app.__file__, *map(str, args)],
                    capture_output=True,
                    check=False,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            tags = app.exif([photo], all_tags=True)[0]
            self.assertEqual(tags["GPS:GPSAltitude"], 424)
            self.assertEqual(tags["GPS:GPSMapDatum"], "WGS-84")
            self.assertEqual(tags.get("XMP-x:XMPToolkit"), toolkit or None)
            self.assertEqual([k for k in tags if "GPSHPositioningError" in k], [])
            self.assertFalse(app.XMP_CAPTURE_FIX_KEYS & tags.keys())
            self.assertEqual(tags["XMP-iptcExt:LocationCreatedCity"], "Bern")
            self.assertEqual(tags["XMP-iptcExt:LocationShownGPSLatitude"], 47)
            self.assertEqual(
                tags["XMP-dc:Description"], "keep this synthetic description"
            )
            self.assertEqual(tags["XMP-exif:GPSDestLatitude"], 12.5)
            self.assertEqual(tags["XMP-exif:GPSDestLongitude"], 22.5)
            for tag in app.GPS_FIX_QUALITY_TAGS:
                self.assertNotIn("GPS:" + tag, tags)
                self.assertNotIn("XMP-exif:" + tag, tags)
            self.assertEqual(tags["GPS:GPSDestLatitude"], 19)
            self.assertEqual(tags["GPS:GPSSpeed"], 12)
            # Verify notices a later change to a GPS tag it never writes.
            subprocess.run(
                [
                    "exiftool",
                    "-overwrite_original",
                    "-P",
                    "-GPS:GPSDestLatitude=1",
                    str(photo),
                ],
                capture_output=True,
                check=True,
            )
            result = subprocess.run(
                [sys.executable, app.__file__, "verify", "--backup", str(backup)],
                capture_output=True,
                check=False,
                text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            failures = json.loads((backup / "verification.json").read_text())[
                "failures"
            ]
            self.assertIn("GPS:GPSDestLatitude", failures[0]["error"])
            result = subprocess.run(
                [
                    sys.executable,
                    app.__file__,
                    "restore",
                    "--backup",
                    str(backup),
                    "--output",
                    str(root / "restored"),
                ],
                capture_output=True,
                check=False,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((root / "restored" / photo.name).read_bytes(), original)

    def test_only_missing_gps_keeps_a_position_stored_only_in_xmp(self):
        for prefix in ("XMP-exif:", "XMP-iptcExt:LocationCreated"):
            with (
                self.subTest(prefix=prefix),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory).resolve()
                photos = root / "photos"
                photos.mkdir()
                tagged, untagged = photos / "tagged.ARW", photos / "untagged.ARW"
                for photo in (tagged, untagged):
                    synthetic_raw(photo, "2030:07:09 20:00:00")
                subprocess.run(
                    [
                        "exiftool",
                        "-overwrite_original",
                        f"-{prefix}GPSLatitude=45",
                        f"-{prefix}GPSLongitude=-75",
                        str(tagged),
                    ],
                    capture_output=True,
                    check=True,
                )
                original = tagged.read_bytes()
                gpx = root / "track.gpx"
                gpx.write_text(
                    '<gpx><trk><trkseg><trkpt lat="10" lon="20"><time>2030-07-10T00:59:59Z</time></trkpt><trkpt lat="10" lon="20"><time>2030-07-10T01:00:01Z</time></trkpt></trkseg></trk></gpx>'
                )

                def cli(*args):
                    return subprocess.run(
                        [sys.executable, app.__file__, *map(str, args)],
                        capture_output=True,
                        check=False,
                        text=True,
                    )

                plan = ("plan", photos, "--gps-only", "--gpx", gpx, "--backup")
                # A plan saved before XMP positions counted selects the tagged photo too.
                self.assertEqual(cli(*plan, root / "old").returncode, 0)
                manifest = app.load(root / "old")
                manifest["only_missing_gps"] = True
                app.save(root / "old" / "manifest.json", manifest)
                result = cli("apply", "--backup", root / "old")
                self.assertIn("Create a new plan", result.stderr)
                self.assertEqual(tagged.read_bytes(), original)

                for args in [
                    (*plan, root / "new", "--only-missing-gps"),
                    ("apply", "--backup", root / "new"),
                    ("verify", "--backup", root / "new"),
                ]:
                    result = cli(*args)
                    self.assertEqual(
                        result.returncode, 0, result.stdout + result.stderr
                    )
                self.assertEqual(tagged.read_bytes(), original)
                tags = app.exif([untagged], all_tags=True)[0]
                self.assertEqual(tags["GPS:GPSLatitude"], 10)

    def test_gps_match_without_altitude_clears_last_xmp_fix_and_restores(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            photos = root / "photos"
            photos.mkdir()
            photo = photos / "photo.ARW"
            synthetic_raw(photo, "2030:07:09 20:00:00")
            subprocess.run(
                [
                    "exiftool",
                    "-overwrite_original",
                    "-XMP-exif:GPSLatitude=1.5",
                    "-XMP-exif:GPSLongitude=2.5",
                    "-XMP-exif:GPSAltitude=50",
                    "-XMP-exif:GPSAltitudeRef#=1",
                    "-XMP-exif:GPSHPositioningError=5",
                    str(photo),
                ],
                capture_output=True,
                check=True,
            )
            original = photo.read_bytes()
            prior_tags = app.exif([photo], all_tags=True)[0]
            self.assertIn("XMP-x:XMPToolkit", prior_tags)
            raw_offset, raw_length = app.strip(prior_tags, len(original))
            original_pixels = original[raw_offset : raw_offset + raw_length]
            gpx = root / "track.gpx"
            gpx.write_text(
                '<gpx><trk><trkseg><trkpt lat="-10" lon="-20"><time>2030-07-10T00:59:59Z</time></trkpt><trkpt lat="-10" lon="-20"><time>2030-07-10T01:00:01Z</time></trkpt></trkseg></trk></gpx>'
            )
            backup = root / "recovery"
            for args in [
                ("plan", photos, "--gps-only", "--gpx", gpx, "--backup", backup),
                ("apply", "--backup", backup),
                ("verify", "--backup", backup),
                ("restore", "--backup", backup, "--output", root / "restored"),
            ]:
                result = subprocess.run(
                    [sys.executable, app.__file__, *map(str, args)],
                    capture_output=True,
                    check=False,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            tags = app.exif([photo], all_tags=True)[0]
            self.assertEqual(tags["GPS:GPSLatitude"], 10)
            self.assertEqual(tags["GPS:GPSLatitudeRef"], "S")
            self.assertEqual(tags["GPS:GPSLongitude"], 20)
            self.assertEqual(tags["GPS:GPSLongitudeRef"], "W")
            self.assertEqual(tags["GPS:GPSMapDatum"], "WGS-84")
            self.assertFalse(app.XMP_CAPTURE_FIX_KEYS & tags.keys())
            self.assertNotIn("GPS:GPSAltitude", tags)
            self.assertNotIn("GPS:GPSAltitudeRef", tags)
            current = photo.read_bytes()
            offset, length = app.strip(tags, len(current))
            self.assertEqual(current[offset : offset + length], original_pixels)
            self.assertEqual((root / "restored" / photo.name).read_bytes(), original)

    def test_gps_only_preserves_dates_names_and_unmatched_bytes_and_can_repeat(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            photos = root / "photos"
            photos.mkdir()
            synthetic_raw(photos / "keep-this-name.ARW", "2030:07:09 20:00:00")
            synthetic_raw(photos / "unmatched.ARW", "2030:07:09 21:00:00")
            originals = {p.name: p.read_bytes() for p in photos.iterdir()}
            times = {p.name: p.stat().st_mtime_ns for p in photos.iterdir()}
            gpx = root / "track.gpx"
            gpx.write_text(
                '<gpx><trk><trkseg><trkpt lat="10" lon="20"><time>2030-07-10T00:59:59Z</time></trkpt><trkpt lat="10" lon="20"><time>2030-07-10T01:00:01Z</time></trkpt></trkseg></trk></gpx>'
            )

            def cli(*args):
                result = subprocess.run(
                    [sys.executable, str(Path(app.__file__)), *map(str, args)],
                    capture_output=True,
                    check=False,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            for name in ["first-backup", "second-backup"]:
                backup = root / name
                cli(
                    "plan",
                    photos,
                    "--gps-only",
                    "--gpx",
                    gpx,
                    "--gpx",
                    gpx,
                    "--backup",
                    backup,
                )
                self.assertEqual(len(app.load(backup)["gpx_sources"]), 2)
                manifest = app.load(backup)
                self.assertFalse(manifest["correct_time"])
                self.assertFalse(manifest["rename"])
                self.assertIsNone(manifest["reference"])
                cli("apply", "--backup", backup)
                cli("verify", "--backup", backup)
                result = json.loads((backup / "verification.json").read_text())
                self.assertEqual(result["checked"], 2)
                self.assertEqual(result["gps_matched"], 1)
                self.assertEqual(result["failures"], [])
                self.assertEqual({p.name for p in photos.glob("*.ARW")}, set(originals))
                for p in photos.glob("*.ARW"):
                    self.assertAlmostEqual(
                        p.stat().st_mtime_ns / 1e9, times[p.name] / 1e9, places=4
                    )
                self.assertEqual(
                    (photos / "unmatched.ARW").read_bytes(), originals["unmatched.ARW"]
                )
                self.assertTrue(Path(result["unmatched_report"]).exists())
            # Fill only the remaining photo; keep the already tagged file byte-identical.
            tagged = photos / "keep-this-name.ARW"
            tagged_bytes = tagged.read_bytes()
            gpx.write_text(
                '<gpx creator="Recorded in Geo Tracker for Android"><trk><trkseg><trkpt lat="10" lon="20"><time>2030-07-10T01:57:00Z</time></trkpt><trkpt lat="10" lon="20"><time>2030-07-10T02:03:00Z</time></trkpt></trkseg></trk></gpx>'
            )
            cli(
                "plan",
                photos,
                "--gps-only",
                "--only-missing-gps",
                "--gpx",
                gpx,
                "--backup",
                root / "fill-backup",
            )
            self.assertEqual(len(app.load(root / "fill-backup")["records"]), 1)
            self.assertEqual(
                app.load(root / "fill-backup")["records"][0]["gps"]["method"],
                "stationary_estimate",
            )
            cli("apply", "--backup", root / "fill-backup")
            cli("verify", "--backup", root / "fill-backup")
            self.assertEqual(tagged.read_bytes(), tagged_bytes)
            cli(
                "restore",
                "--backup",
                root / "first-backup",
                "--output",
                root / "restored",
            )
            for name, data in originals.items():
                self.assertEqual((root / "restored" / name).read_bytes(), data)
