import copy
import datetime as dt
import unittest

import photo_time_gps as app


class GPSOnlyTests(unittest.TestCase):
    def test_existing_offset_takes_precedence_over_fallback(self):
        meta = {
            "ExifIFD:DateTimeOriginal": "2030:07:09 20:00:00",
            "ExifIFD:OffsetTimeOriginal": "+02:00",
            "ExifIFD:SubSecTimeOriginal": "125",
        }
        self.assertEqual(
            app.capture_instant(meta, "America/Chicago")
            .astimezone(app.UTC)
            .isoformat(),
            "2030-07-09T18:00:00.125000+00:00",
        )

    def test_missing_offset_requires_timezone(self):
        meta = {"ExifIFD:DateTimeOriginal": "2030:07:09 20:00:00"}
        with self.assertRaisesRegex(ValueError, "--timezone"):
            app.capture_instant(meta)
        self.assertEqual(
            app.capture_instant(meta, "America/Chicago").utcoffset(),
            dt.timedelta(hours=-5),
        )

    def test_ambiguous_and_nonexistent_local_times_rejected(self):
        for stamp in ["2026:11:01 01:30:00", "2026:03:08 02:30:00"]:
            with self.assertRaisesRegex(ValueError, "ambiguous or nonexistent"):
                app.capture_instant(
                    {"ExifIFD:DateTimeOriginal": stamp}, "America/Chicago"
                )

    def test_gps_only_writes_no_capture_date_tags(self):
        record = {
            "correct_time": False,
            "corrected": "2030-07-09T20:00:00-05:00",
            "metadata": {},
            "gps": {"lat": 40, "lon": -80, "altitude": None},
        }
        edits = app.write_args(record)
        self.assertTrue(edits)
        self.assertTrue(all(arg.startswith("-GPS") for arg in edits))
        record["gps"] = None
        self.assertEqual(app.write_args(record), [])

    def test_gps_only_verifier_rejects_added_or_changed_timestamps(self):
        meta = {
            "ExifIFD:DateTimeOriginal": "2030:07:09 20:00:00",
            "IFD0:ModifyDate": "2030:07:10 12:00:00",
        }
        record = {
            "correct_time": False,
            "corrected": "2030-07-09T20:00:00-05:00",
            "metadata": meta,
            "gps": None,
        }
        app.check_metadata(record, meta)
        for tag, value in [
            ("ExifIFD:DateTimeOriginal", "2030:07:09 19:00:00"),
            ("ExifIFD:SubSecTimeOriginal", "000000"),
            ("ExifIFD:OffsetTimeOriginal", "-05:00"),
        ]:
            changed = copy.copy(meta)
            changed[tag] = value
            with self.assertRaisesRegex(ValueError, "Unrelated metadata changed"):
                app.check_metadata(record, changed)

    def test_legacy_plan_still_writes_time_tags(self):
        record = {"corrected": "2030-07-09T20:00:00-05:00", "metadata": {}, "gps": None}
        self.assertIn(
            "-ExifIFD:DateTimeOriginal=2030:07:09 20:00:00", app.write_args(record)
        )

    def test_write_args_always_clears_horizontal_error_when_gps_present(self):
        for altitude in (None, 0.0, 100.0, -12.5):
            with self.subTest(altitude=altitude):
                record = {
                    "correct_time": False,
                    "corrected": "2030-07-09T20:00:00-05:00",
                    "metadata": {},
                    "gps": {"lat": 10.0, "lon": 20.0, "altitude": altitude},
                }
                edits = app.write_args(record)
                self.assertIn("-GPS:GPSHPositioningError=", edits)
                self.assertTrue(all(arg.startswith("-GPS") for arg in edits))
                if altitude is None:
                    self.assertIn("-GPS:GPSAltitude=", edits)
                    self.assertIn("-GPS:GPSAltitudeRef=", edits)
                else:
                    self.assertNotIn("-GPS:GPSAltitude=", edits)
                    self.assertNotIn("-GPS:GPSAltitudeRef=", edits)

    def test_fix_quality_tags_cleared_and_destination_change_reported(self):
        quality = {
            "GPSDOP": 42,
            "GPSStatus": "A",
            "GPSMeasureMode": "3",
            "GPSSatellites": "08",
            "GPSDifferential": 1,
        }
        old = {
            **{"GPS:" + tag: value for tag, value in quality.items()},
            **{"XMP-exif:" + tag: value for tag, value in quality.items()},
            "GPS:GPSDestLatitude": 19,
            "GPS:GPSDestLatitudeRef": "N",
            "GPS:GPSSpeed": 12,
        }
        record = {
            "correct_time": False,
            "corrected": "2030-07-09T20:00:00-05:00",
            "metadata": old,
            "gps": {"lat": 10.0, "lon": 20.0, "altitude": None},
        }
        edits = app.write_args(record)
        for tag in quality:
            self.assertIn(f"-GPS:{tag}=", edits)
            self.assertIn(f"-XMP-exif:{tag}=", edits)
        self.assertNotIn("-GPS:GPSDestLatitude=", edits)
        self.assertNotIn("-GPS:GPSSpeed=", edits)
        clean = {
            "GPS:GPSProcessingMethod": "GPS",
            "GPS:GPSMapDatum": "WGS-84",
            "GPS:GPSLatitude": 10.0,
            "GPS:GPSLatitudeRef": "N",
            "GPS:GPSLongitude": 20.0,
            "GPS:GPSLongitudeRef": "E",
            "GPS:GPSDateStamp": "2030:07:10",
            "GPS:GPSTimeStamp": "01:00:00",
            "GPS:GPSVersionID": "2.3.0.0",
            "GPS:GPSDestLatitude": 19,
            "GPS:GPSDestLatitudeRef": "N",
            "GPS:GPSSpeed": 12,
        }
        app.check_metadata(record, clean)
        # A leftover quality tag is refused, in EXIF and in XMP.
        for key in ("GPS:GPSDOP", "XMP-exif:GPSStatus"):
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(ValueError, "Unexpected GPS fix quality tag"),
            ):
                app.check_metadata(record, {**clean, key: old[key]})
        # Tags the tool never writes are no longer exempt from the check.
        for key, value in (
            ("GPS:GPSDestLatitude", 1),
            ("GPS:GPSSpeed", 99),
        ):
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(ValueError, "Unrelated metadata changed"),
            ):
                app.check_metadata(record, {**clean, key: value})

    def test_xmp_capture_fix_must_be_removed_but_other_xmp_stays(self):
        old = {
            "XMP-exif:GPSLatitude": 10.0,
            "XMP-exif:GPSLongitude": 20.0,
            "XMP-exif:GPSAltitude": 5.0,
            "XMP-exif:GPSHPositioningError": 2.0,
            "XMP-exif:GPSDestLatitude": 9.0,
            "XMP-dc:Description": "keep",
            "XMP-x:XMPToolkit": "Other synthetic toolkit 1.0",
        }
        record = {
            "correct_time": False,
            "corrected": "2030-07-09T20:00:00-05:00",
            "metadata": old,
            "gps": {"lat": 10.0, "lon": 20.0, "altitude": None},
        }
        edits = app.write_args(record)
        for tag in (
            "GPSLatitude",
            "GPSLongitude",
            "GPSAltitude",
            "GPSHPositioningError",
        ):
            self.assertIn(f"-XMP-exif:{tag}=", edits)
        self.assertNotIn("-XMP-exif:GPSDestLatitude=", edits)
        self.assertNotIn("-XMP-dc:Description=", edits)
        self.assertIn("-XMP-x:XMPToolkit=Other synthetic toolkit 1.0", edits)
        no_toolkit = {
            **record,
            "metadata": {k: v for k, v in old.items() if k != "XMP-x:XMPToolkit"},
        }
        self.assertIn("-XMP-x:XMPToolkit=", app.write_args(no_toolkit))
        clean = {
            "GPS:GPSProcessingMethod": "GPS",
            "GPS:GPSMapDatum": "WGS-84",
            "GPS:GPSLatitude": 10.0,
            "GPS:GPSLatitudeRef": "N",
            "GPS:GPSLongitude": 20.0,
            "GPS:GPSLongitudeRef": "E",
            "GPS:GPSDateStamp": "2030:07:10",
            "GPS:GPSTimeStamp": "01:00:00",
            "XMP-exif:GPSDestLatitude": 9.0,
            "XMP-dc:Description": "keep",
            "XMP-x:XMPToolkit": "Other synthetic toolkit 1.0",
        }
        app.check_metadata(record, clean)
        with self.assertRaisesRegex(ValueError, "GPS map datum mismatch"):
            app.check_metadata(record, {**clean, "GPS:GPSMapDatum": "Old"})
        # Even a matching stale position or old altitude must not survive.
        for tag in ("GPSLatitude", "GPSLongitude", "GPSAltitude"):
            key = "XMP-exif:" + tag
            with (
                self.subTest(tag=tag),
                self.assertRaisesRegex(ValueError, "Unexpected capture fix in XMP"),
            ):
                app.check_metadata(record, {**clean, key: old[key]})
        with self.assertRaisesRegex(ValueError, "Unrelated metadata changed"):
            app.check_metadata(record, {**clean, "XMP-dc:Description": "altered"})
        no_match = {**record, "gps": None}
        self.assertEqual(app.write_args(no_match), [])
        app.check_metadata(no_match, old)

    def test_position_needs_both_coordinates_with_a_value(self):
        for prefix in ("GPS:", "XMP-exif:", "XMP-iptcExt:LocationCreated"):
            lat, lon = prefix + "GPSLatitude", prefix + "GPSLongitude"
            with self.subTest(prefix=prefix):
                self.assertTrue(app.has_position({lat: 0, lon: 0}))
                self.assertFalse(app.has_position({lat: "", lon: ""}))
                self.assertFalse(app.has_position({lat: 10}))

    def test_check_metadata_rejects_horizontal_error_with_or_without_altitude(self):
        base_meta = {
            "GPS:GPSProcessingMethod": "GPS",
            "GPS:GPSMapDatum": "WGS-84",
            "GPS:GPSLatitude": 10.0,
            "GPS:GPSLatitudeRef": "N",
            "GPS:GPSLongitude": 20.0,
            "GPS:GPSLongitudeRef": "E",
            "GPS:GPSDateStamp": "2030:07:10",
            "GPS:GPSTimeStamp": "01:00:00",
        }
        record_with_alt = {
            "correct_time": False,
            "corrected": "2030-07-09T20:00:00-05:00",
            "metadata": {},
            "gps": {"lat": 10.0, "lon": 20.0, "altitude": 100.0},
        }
        meta_with_alt = {
            **base_meta,
            "GPS:GPSAltitude": 100.0,
            "GPS:GPSAltitudeRef": 0,
        }
        app.check_metadata(record_with_alt, meta_with_alt)
        with self.assertRaisesRegex(ValueError, "Unexpected horizontal error tag"):
            app.check_metadata(
                record_with_alt,
                {**meta_with_alt, "GPS:GPSHPositioningError": 5.0},
            )

        record_no_alt = {
            **record_with_alt,
            "gps": {"lat": 10.0, "lon": 20.0, "altitude": None},
        }
        app.check_metadata(record_no_alt, base_meta)
        with self.assertRaisesRegex(ValueError, "Unexpected horizontal error tag"):
            app.check_metadata(
                record_no_alt,
                {**base_meta, "GPS:GPSHPositioningError": 5.0},
            )
        for tag, value in (("GPS:GPSAltitude", 100.0), ("GPS:GPSAltitudeRef", 0)):
            with self.assertRaisesRegex(ValueError, "Unexpected altitude tag"):
                app.check_metadata(record_no_alt, {**base_meta, tag: value})

        unmatched_meta = {"GPS:GPSHPositioningError": 5.0}
        unmatched_record = {
            "correct_time": False,
            "corrected": "2030-07-09T20:00:00-05:00",
            "metadata": unmatched_meta,
            "gps": None,
        }
        app.check_metadata(unmatched_record, unmatched_meta)


if __name__ == "__main__":
    unittest.main()
