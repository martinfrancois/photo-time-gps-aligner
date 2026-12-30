"""Stop markers are approximate references, not assumed stop-start times."""

import tempfile
import unittest
from pathlib import Path

from audit_stops import audit


class StopAuditTests(unittest.TestCase):
    def test_stop_audit_fractional_seconds(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "track.gpx"
            path.write_text(
                "<gpx><trk><trkseg>"
                '<trkpt lat="0" lon="0"><time>2030-01-01T00:00:00Z</time></trkpt>'
                '<trkpt lat="0" lon="0"><time>2030-01-01T00:05:00Z</time></trkpt>'
                "</trkseg></trk>"
                '<wpt lat="0" lon="0"><time>2030-01-01T00:02:00.5Z</time><name>Stop for ~2 min</name></wpt>'
                '<wpt lat="0" lon="0"><time>2030-01-01T00:02:00.27-05:00</time><name>Stop for ~2 min</name></wpt>'
                "</gpx>"
            )
            report = audit(path)
            self.assertEqual(
                [stop["marker_time"] for stop in report["stops"]],
                [
                    "2030-01-01T00:02:00.500000+00:00",
                    "2030-01-01T00:02:00.270000-05:00",
                ],
            )

    def test_marker_at_end_and_inside_consecutive_gaps(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.gpx"
            path.write_text(
                """<gpx creator="Geo Tracker"><wpt lat="0" lon="0"><time>2030-01-01T00:02:00Z</time><name>Stop for ~2 min</name></wpt><wpt lat="0" lon="0"><time>2030-01-01T00:10:00Z</time><name>Stop for ~7 min</name></wpt><trk><trkseg><trkpt lat="0" lon="0"><time>2030-01-01T00:00:00Z</time></trkpt><trkpt lat="0" lon="0"><time>2030-01-01T00:02:00Z</time></trkpt><trkpt lat="0" lon="0.00005"><time>2030-01-01T00:02:01Z</time></trkpt><trkpt lat="0" lon="0"><time>2030-01-01T00:07:00Z</time></trkpt><trkpt lat="0" lon="0"><time>2030-01-01T00:10:00Z</time></trkpt><trkpt lat="0" lon="0"><time>2030-01-01T00:14:00Z</time></trkpt></trkseg></trk></gpx>"""
            )
            report = audit(path)
            self.assertEqual(report["stop_count"], 2)
            self.assertEqual(
                [g["seconds"] for g in report["stops"][0]["adjacent_gaps"]], [120]
            )
            self.assertEqual(
                [g["seconds"] for g in report["stops"][1]["adjacent_gaps"]], [180, 240]
            )
            self.assertEqual(report["stops"][1]["combined_adjacent_gap_seconds"], 420)
            self.assertTrue(
                all(
                    g["gpx_only_midpoint_matched"]
                    for s in report["stops"]
                    for g in s["adjacent_gaps"]
                )
            )
            self.assertEqual(len(report["long_gaps_without_stop_marker"]), 1)

    def write_gpx(self, directory, waypoints=""):
        path = Path(directory) / "synthetic.gpx"
        path.write_text(
            "<gpx>"
            f"{waypoints}"
            '<trk><trkseg><trkpt lat="0" lon="0"><time>2030-01-01T00:00:00Z</time></trkpt>'
            '<trkpt lat="0" lon="0"><time>2030-01-01T00:02:00Z</time></trkpt></trkseg></trk>'
            "</gpx>"
        )
        return path

    def test_stop_waypoint_without_time_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_gpx(
                directory,
                '<wpt lat="0" lon="0"><name>Stop for ~2 min</name></wpt>',
            )
            with self.assertRaisesRegex(ValueError, "Stop waypoint has no timestamp"):
                audit(path)

    def test_stop_waypoint_without_utc_offset_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_gpx(
                directory,
                '<wpt lat="0" lon="0"><time>2030-01-01T00:01:00</time><name>Stop for ~2 min</name></wpt>',
            )
            with self.assertRaisesRegex(ValueError, "UTC offset"):
                audit(path)

    def test_gpx_without_stop_markers_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_gpx(directory)
            with self.assertRaisesRegex(ValueError, "Stop for ~N min"):
                audit(path)
