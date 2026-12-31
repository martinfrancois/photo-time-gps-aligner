import datetime as dt
import unittest

import photo_time_gps as app


class WriteArgsTests(unittest.TestCase):
    def record(self, **overrides):
        return {
            "correct_time": True,
            "corrected": "2030-07-09T20:00:00.123000-05:00",
            "metadata": {},
            "gps": None,
            **overrides,
        }

    def test_correct_time_writes_clock_tags(self):
        self.assertEqual(
            app.write_args(self.record()),
            [
                "-ExifIFD:DateTimeOriginal=2030:07:09 20:00:00",
                "-ExifIFD:CreateDate=2030:07:09 20:00:00",
                "-IFD0:ModifyDate=2030:07:09 20:00:00",
                "-ExifIFD:SubSecTimeOriginal=123000",
                "-ExifIFD:SubSecTimeDigitized=123000",
                "-ExifIFD:SubSecTime=123000",
                "-ExifIFD:OffsetTimeOriginal=-05:00",
                "-ExifIFD:OffsetTimeDigitized=-05:00",
                "-ExifIFD:OffsetTime=-05:00",
            ],
        )

    def test_optional_camera_date_tags_follow_existing_metadata(self):
        metadata = {
            "IFD1:ModifyDate": "2029:01:01 00:00:00",
            "Sony:SonyDateTime": "2029:01:01 00:00:00",
        }
        edits = app.write_args(self.record(metadata=metadata))
        self.assertIn("-IFD1:ModifyDate=2030:07:09 20:00:00", edits)
        self.assertIn("-Sony:SonyDateTime=2030:07:09 20:00:00", edits)
        for tag in ("IFD1:ModifyDate", "Sony:SonyDateTime"):
            with self.subTest(tag=tag):
                without = {k: v for k, v in metadata.items() if k != tag}
                edits = app.write_args(self.record(metadata=without))
                self.assertFalse(any(arg.startswith(f"-{tag}=") for arg in edits))

    def test_negative_coordinates_and_altitude_use_southern_western_refs(self):
        record = self.record(
            gps={
                "lat": -33.8688,
                "lon": -70.6693,
                "altitude": -12.5,
                "processing_method": "GPS/GLONASS",
            }
        )
        edits = app.write_args(record)
        for expected in (
            "-GPS:GPSLatitude=33.868800000000",
            "-GPS:GPSLatitudeRef=S",
            "-GPS:GPSLongitude=70.669300000000",
            "-GPS:GPSLongitudeRef=W",
            "-GPS:GPSAltitude=12.500000",
            "-GPS:GPSAltitudeRef#=1",
            "-GPS:GPSDateStamp=2030:07:10",
            "-GPS:GPSTimeStamp=01:00:00.123000",
            "-GPS:GPSMapDatum=WGS-84",
            "-GPS:GPSProcessingMethod=GPS/GLONASS",
        ):
            self.assertIn(expected, edits)
        self.assertNotIn("-GPS:GPSLatitudeRef=N", edits)
        self.assertNotIn("-GPS:GPSLongitudeRef=E", edits)
        self.assertNotIn("-GPS:GPSAltitudeRef=1", edits)

    def test_positive_coordinates_and_zero_altitude_use_north_east_refs(self):
        record = self.record(gps={"lat": 0.0, "lon": 0.0, "altitude": 0.0})
        edits = app.write_args(record)
        for expected in (
            "-GPS:GPSLatitude=0.000000000000",
            "-GPS:GPSLatitudeRef=N",
            "-GPS:GPSLongitude=0.000000000000",
            "-GPS:GPSLongitudeRef=E",
            "-GPS:GPSAltitude=0.000000",
            "-GPS:GPSAltitudeRef#=0",
            "-GPS:GPSProcessingMethod=GPS",
        ):
            self.assertIn(expected, edits)
        self.assertNotIn("-GPS:GPSAltitudeRef=0", edits)

    def test_missing_altitude_clears_altitude_tags(self):
        record = self.record(gps={"lat": 10.0, "lon": 20.0, "altitude": None})
        edits = app.write_args(record)
        self.assertIn("-GPS:GPSAltitude=", edits)
        self.assertIn("-GPS:GPSAltitudeRef=", edits)
        self.assertFalse(any(arg.startswith("-GPS:GPSAltitudeRef#") for arg in edits))
        self.assertNotIn("-GPS:GPSAltitude=0.000000", edits)

    def test_birthtime_uses_corrected_clock_when_time_is_corrected(self):
        edits = app.write_args(self.record(set_birthtime=True))
        self.assertIn("-FileCreateDate=2030:07:09 20:00:00.123000-05:00", edits)
        self.assertFalse(
            any(
                arg.startswith("-FileCreateDate")
                for arg in app.write_args(self.record())
            )
        )

    def test_birthtime_restores_recorded_backup_time_when_time_is_unchanged(self):
        birth = dt.datetime(2030, 1, 2, 3, 4, 5, tzinfo=app.UTC)
        record = self.record(
            correct_time=False,
            set_birthtime=True,
            backup={"birthtime": birth.timestamp()},
            gps={"lat": 10.0, "lon": 20.0, "altitude": None},
        )
        edits = app.write_args(record)
        self.assertIn("-FileCreateDate=2030:01:02 03:04:05+00:00", edits)
        self.assertFalse(any(arg.startswith("-ExifIFD:") for arg in edits))

    def test_birthtime_is_skipped_when_time_is_unchanged_without_backup_time(self):
        for backup in ({}, {"birthtime": None}):
            with self.subTest(backup=backup):
                record = self.record(
                    correct_time=False,
                    set_birthtime=True,
                    backup=backup,
                    gps={"lat": 10.0, "lon": 20.0, "altitude": None},
                )
                self.assertFalse(
                    any(
                        arg.startswith("-FileCreateDate")
                        for arg in app.write_args(record)
                    )
                )


class CheckMetadataTests(unittest.TestCase):
    def setUp(self):
        self.record = {
            "correct_time": True,
            "corrected": "2030-07-09T20:00:00.123000-05:00",
            "metadata": {},
            "gps": {
                "lat": -33.8688,
                "lon": -70.6693,
                "altitude": -12.5,
                "processing_method": "GPS/GLONASS",
            },
        }
        self.meta = {
            "ExifIFD:DateTimeOriginal": "2030:07:09 20:00:00",
            "ExifIFD:CreateDate": "2030:07:09 20:00:00",
            "IFD0:ModifyDate": "2030:07:09 20:00:00",
            "ExifIFD:OffsetTimeOriginal": "-05:00",
            "ExifIFD:OffsetTimeDigitized": "-05:00",
            "ExifIFD:OffsetTime": "-05:00",
            "ExifIFD:SubSecTimeOriginal": "123000",
            "ExifIFD:SubSecTimeDigitized": "123000",
            "ExifIFD:SubSecTime": "123000",
            "GPS:GPSLatitude": 33.8688,
            "GPS:GPSLatitudeRef": "S",
            "GPS:GPSLongitude": 70.6693,
            "GPS:GPSLongitudeRef": "W",
            "GPS:GPSAltitude": 12.5,
            "GPS:GPSAltitudeRef": 1,
            "GPS:GPSDateStamp": "2030:07:10",
            "GPS:GPSTimeStamp": "01:00:00.123000",
            "GPS:GPSMapDatum": "WGS-84",
            "GPS:GPSProcessingMethod": "GPS/GLONASS",
        }

    def without(self, meta, *keys):
        return {key: value for key, value in meta.items() if key not in keys}

    def test_accepts_matching_clock_and_gps_metadata(self):
        app.check_metadata(self.record, self.meta)

    def test_rejects_each_timestamp_mismatch(self):
        for tag in (
            "ExifIFD:DateTimeOriginal",
            "ExifIFD:CreateDate",
            "IFD0:ModifyDate",
        ):
            for meta in (
                {**self.meta, tag: "2030:07:09 20:00:01"},
                self.without(self.meta, tag),
            ):
                with (
                    self.subTest(tag=tag, meta=meta.get(tag)),
                    self.assertRaisesRegex(ValueError, f"{tag} mismatch"),
                ):
                    app.check_metadata(self.record, meta)

    def test_rejects_optional_camera_date_mismatches(self):
        for tag in ("IFD1:ModifyDate", "Sony:SonyDateTime"):
            record = {**self.record, "metadata": {tag: "2029:01:01 00:00:00"}}
            meta = {**self.meta, tag: "2030:07:09 20:00:00"}
            app.check_metadata(record, meta)
            for changed in (
                {**meta, tag: "2030:07:09 20:00:01"},
                self.without(meta, tag),
            ):
                with (
                    self.subTest(tag=tag),
                    self.assertRaisesRegex(ValueError, f"{tag} mismatch"),
                ):
                    app.check_metadata(record, changed)

    def test_rejects_each_offset_mismatch(self):
        for tag in ("OffsetTimeOriginal", "OffsetTimeDigitized", "OffsetTime"):
            for meta in (
                {**self.meta, f"ExifIFD:{tag}": "+02:00"},
                self.without(self.meta, f"ExifIFD:{tag}"),
            ):
                with (
                    self.subTest(tag=tag, meta=meta.get(f"ExifIFD:{tag}")),
                    self.assertRaisesRegex(ValueError, f"{tag} mismatch"),
                ):
                    app.check_metadata(self.record, meta)

    def test_rejects_each_subsecond_mismatch(self):
        for tag in ("SubSecTimeOriginal", "SubSecTimeDigitized", "SubSecTime"):
            for value in ("123001", 123001, "123", None):
                with (
                    self.subTest(tag=tag, value=value),
                    self.assertRaisesRegex(ValueError, f"{tag} mismatch"),
                ):
                    app.check_metadata(
                        self.record, {**self.meta, f"ExifIFD:{tag}": value}
                    )
            with (
                self.subTest(tag=tag, value="missing"),
                self.assertRaisesRegex(ValueError, f"{tag} mismatch"),
            ):
                app.check_metadata(
                    self.record, self.without(self.meta, f"ExifIFD:{tag}")
                )

    def test_accepts_subseconds_as_text_or_integer_with_leading_zeros(self):
        record = {**self.record, "corrected": "2030-07-09T20:00:00.001230-05:00"}
        for value in ("001230", 1230):
            with self.subTest(value=value):
                meta = {
                    **self.meta,
                    "ExifIFD:SubSecTime": value,
                    "ExifIFD:SubSecTimeOriginal": value,
                    "ExifIFD:SubSecTimeDigitized": value,
                    "GPS:GPSTimeStamp": "01:00:00.001230",
                }
                app.check_metadata(record, meta)

    def test_rejects_each_gps_coordinate_mismatch(self):
        for key, value, message in (
            ("GPS:GPSLatitude", 33.8689, "GPSLatitude mismatch"),
            ("GPS:GPSLatitudeRef", "N", "GPSLatitude mismatch"),
            ("GPS:GPSLongitude", 70.6694, "GPSLongitude mismatch"),
            ("GPS:GPSLongitudeRef", "E", "GPSLongitude mismatch"),
        ):
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(ValueError, message),
            ):
                app.check_metadata(self.record, {**self.meta, key: value})

    def test_accepts_north_east_coordinates_with_positive_altitude(self):
        gps = {"lat": 33.8688, "lon": 70.6693, "altitude": 12.5}
        record = {**self.record, "gps": gps}
        meta = {
            **self.meta,
            "GPS:GPSLatitudeRef": "N",
            "GPS:GPSLongitudeRef": "E",
            "GPS:GPSAltitudeRef": 0,
            "GPS:GPSProcessingMethod": "GPS",
        }
        app.check_metadata(record, meta)
        for key, value, message in (
            ("GPS:GPSLatitudeRef", "S", "GPSLatitude mismatch"),
            ("GPS:GPSLongitudeRef", "W", "GPSLongitude mismatch"),
            ("GPS:GPSAltitudeRef", 1, "GPS altitude mismatch"),
        ):
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(ValueError, message),
            ):
                app.check_metadata(record, {**meta, key: value})

    def test_rejects_gps_altitude_mismatch(self):
        for changes in (
            {"GPS:GPSAltitude": 12.6},
            {"GPS:GPSAltitudeRef": 0},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaisesRegex(ValueError, "GPS altitude mismatch"),
            ):
                app.check_metadata(self.record, {**self.meta, **changes})

    def test_rejects_gps_date_and_time_mismatch(self):
        for key, value, message in (
            ("GPS:GPSDateStamp", "2030:07:09", "GPS date mismatch"),
            ("GPS:GPSTimeStamp", "01:00:01.123000", "GPS time mismatch"),
            ("GPS:GPSTimeStamp", "00:00:00", "GPS time mismatch"),
        ):
            with (
                self.subTest(key=key, value=value),
                self.assertRaisesRegex(ValueError, message),
            ):
                app.check_metadata(self.record, {**self.meta, key: value})

    def test_rejects_gps_processing_method_and_datum_mismatch(self):
        with self.assertRaisesRegex(ValueError, "GPS processing method mismatch"):
            app.check_metadata(
                self.record, {**self.meta, "GPS:GPSProcessingMethod": "GPS"}
            )
        with self.assertRaisesRegex(ValueError, "GPS processing method mismatch"):
            app.check_metadata(
                self.record, self.without(self.meta, "GPS:GPSProcessingMethod")
            )
        with self.assertRaisesRegex(ValueError, "GPS map datum mismatch"):
            app.check_metadata(self.record, {**self.meta, "GPS:GPSMapDatum": "NAD83"})

    def test_rejects_unrelated_metadata_mismatch(self):
        record = {
            **self.record,
            "metadata": {"IFD0:Model": "Example", "XMP-dc:Description": "keep"},
        }
        meta = {
            **self.meta,
            "IFD0:Model": "Example",
            "XMP-dc:Description": "keep",
        }
        app.check_metadata(record, meta)
        for key, value in (
            ("IFD0:Model", "Other"),
            ("IFD0:Model", None),
            ("XMP-dc:Description", "changed"),
        ):
            with (
                self.subTest(key=key, value=value),
                self.assertRaisesRegex(ValueError, "Unrelated metadata changed"),
            ):
                app.check_metadata(record, {**meta, key: value})
        with self.assertRaisesRegex(ValueError, "Unrelated metadata changed"):
            app.check_metadata(record, self.without(meta, "IFD0:Model"))
        with self.assertRaisesRegex(ValueError, "Unrelated metadata changed"):
            app.check_metadata(record, {**meta, "XMP-dc:Title": "added"})


if __name__ == "__main__":
    unittest.main()
