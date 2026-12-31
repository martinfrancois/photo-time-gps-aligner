"""Synthetic tests for standalone GPX stop estimates and optional Timeline."""

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

import photo_time_gps as a
from matching import match
from test_timeline import signal
from timeline import Timeline


class GapTests(unittest.TestCase):
    start = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)

    def tracks(
        self, seconds=300, separation_m=10, creator="Geo Tracker", policy="auto"
    ):
        t = self.start.timestamp()
        return a.TrackSegments(
            [[(t, 0, 0, None), (t + seconds, 0, separation_m / 111194.9266, None)]],
            creator,
            policy,
        )

    def match(self, tracks, seconds, timeline=None, radius=50):
        return match(
            tracks,
            timeline,
            self.start + dt.timedelta(seconds=seconds),
            60,
            600,
            radius,
            3600,
            a.position,
            a.unmatched_reason,
        )

    def test_multiple_files_keep_boundaries_and_recorder_policies(self):
        with tempfile.TemporaryDirectory() as directory:

            def track(name, creator, start, end):
                path = Path(directory) / name
                points = "".join(
                    f'<trkpt lat="0" lon="0"><time>{(self.start + dt.timedelta(seconds=t)).isoformat()}</time></trkpt>'
                    for t in [start, end]
                )
                path.write_text(
                    f'<gpx creator="{creator}"><trk><trkseg>{points}</trkseg></trk></gpx>'
                )
                return path

            first = track("first.gpx", "Geo Tracker", 0, 300)
            second = track("second.gpx", "Generic recorder", 310, 610)
            tracks = a.load_tracks([first, second])
            result, _ = self.match(tracks, 150)
            self.assertEqual(result["method"], "stationary_estimate")
            self.assertEqual(result["gpx_path"], str(first.resolve()))
            self.assertIsNone(self.match(tracks, 305)[0])
            self.assertIsNone(self.match(tracks, 450)[0])
            self.assertEqual(
                self.match(tracks, 610)[0]["gpx_path"], str(second.resolve())
            )
            overlapping = track("recorded.gpx", "Generic recorder", 140, 160)
            result, _ = self.match(a.load_tracks([first, overlapping]), 150)
            self.assertEqual(result["source"], "GPX")
            self.assertEqual(result["gpx_path"], str(overlapping.resolve()))

    def test_five_observed_stop_gap_patterns_without_timeline(self):
        # Durations/displacements observed around five annotated stops; synthetic coordinates.
        for seconds, separation in [
            (133, 6.2),
            (194, 38.5),
            (76, 6.7),
            (443, 50.3),
            (143, 2.8),
            (315, 1.9),
            (104, 10.2),
            (483, 3.4),
        ]:
            with self.subTest(seconds=seconds):
                result, why = self.match(self.tracks(seconds, separation), seconds / 2)
                self.assertIsNone(why)
                self.assertEqual(result["method"], "stationary_estimate")
                self.assertTrue(result["approximate"])
                self.assertIsNone(result["altitude"])

    def test_radius_is_measured_from_center_and_position_is_constant(self):
        tracks = self.tracks(300, 80)
        early, _ = self.match(tracks, 1)
        late, _ = self.match(tracks, 299)
        self.assertEqual((early["lat"], early["lon"]), (late["lat"], late["lon"]))
        self.assertAlmostEqual(early["observed_radius_meters"], 40, places=4)
        self.assertIsNone(self.match(self.tracks(300, 101), 150)[0])

    def test_time_segment_and_recorder_guards(self):
        for tracks, seconds, radius in [
            (self.tracks(3601), 100, 50),
            (self.tracks(), -1, 50),
            (self.tracks(), 301, 50),
            (self.tracks(), 100, 0),
            (self.tracks(creator="Unknown"), 100, 50),
            (self.tracks(policy="strict"), 100, 50),
        ]:
            self.assertIsNone(self.match(tracks, seconds, radius=radius)[0])
        split = self.tracks()
        split[:] = [[split[0][0]], [split[0][1]]]
        self.assertIsNone(self.match(split, 100)[0])
        self.assertIsNotNone(
            self.match(self.tracks(creator="Unknown", policy="stationary"), 100)[0]
        )

    def test_observed_excursion_is_not_bridged(self):
        tracks = self.tracks(600)
        tracks[0].insert(1, (self.start.timestamp() + 300, 0, 0.01, None))
        self.assertIsNone(self.match(tracks, 150)[0])
        self.assertIsNone(self.match(tracks, 450)[0])

    def test_no_track_has_no_stop_estimate_warning(self):
        for tracks in (a.load_tracks([]), []):
            self.assertEqual(
                self.match(tracks, 0), (None, "No location track supplied.")
            )

    def test_unmatched_reasons_include_only_the_supplied_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.json"
            path.write_text(
                json.dumps({"rawSignals": [signal("2030-01-01T00:10:00Z")]})
            )
            timeline = Timeline(path)
            result, timeline_only = self.match(a.load_tracks([]), 150, timeline)
            self.assertIsNone(result)
            self.assertIn(
                "Before first Timeline position by 450.00 seconds", timeline_only
            )
            self.assertNotIn("GPX", timeline_only)

            tracks = self.tracks(policy="strict")
            result, gpx_only = self.match(tracks, 150)
            self.assertIsNone(result)
            self.assertIn("300.00 seconds exceeds 60-second limit", gpx_only)
            self.assertIn("GPX stop estimate", gpx_only)
            self.assertNotIn("Timeline", gpx_only)

            result, both = self.match(tracks, 150, timeline)
            self.assertIsNone(result)
            self.assertIn("GPX gap of 300.00 seconds exceeds 60-second limit", both)
            self.assertIn(timeline_only, both)
            self.assertEqual(both.count("GPX stop estimate"), 1)

    def test_timeline_is_independent_alternative(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.json"
            path.write_text(
                json.dumps(
                    {
                        "rawSignals": [
                            signal("2030-01-01T00:00:00Z"),
                            signal("2030-01-01T00:05:00Z", point="10°, 20.001°"),
                        ]
                    }
                )
            )
            result, _ = self.match([], 120, Timeline(path))
            self.assertEqual(result["source"], "Google Timeline rawSignals.position")
            self.assertTrue(result["approximate"])
        result, _ = self.match(self.tracks(30), 10)
        self.assertEqual(result["source"], "GPX")
        self.assertEqual(result["method"], "interpolated")

    def test_both_sources_priority_and_optional_contradictions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic.json"
            path.write_text(
                json.dumps(
                    {
                        "rawSignals": [
                            signal("2030-01-01T00:00:00Z"),
                            signal("2030-01-01T00:05:00Z"),
                        ]
                    }
                )
            )
            timeline = Timeline(path)
            # Available GPX wins even if Timeline disagrees.
            result, _ = self.match(self.tracks(30), 10, timeline)
            self.assertEqual(result["source"], "GPX")
            # A Timeline match takes priority over an inferred GPX stop.
            result, _ = self.match(self.tracks(), 120, timeline)
            self.assertEqual(result["source"], "Google Timeline rawSignals.position")
            # Sparse contradictory observations veto a GPX stop, without inventing a position.
            path.write_text(
                json.dumps(
                    {
                        "rawSignals": [
                            signal("2030-01-01T00:01:00Z"),
                            signal("2030-01-01T00:39:00Z"),
                        ]
                    }
                )
            )
            result, reason = self.match(self.tracks(2400), 1200, Timeline(path))
            self.assertIsNone(result)
            self.assertIn("contradict", reason)
            self.assertIn("GPX gap of 2400.00 seconds exceeds 60-second limit", reason)
            self.assertIn(
                "Timeline gap of 2280.00 seconds exceeds 600-second limit", reason
            )
            self.assertNotIn("estimate disabled", reason)
            # No observations during the gap do not create a dependency on Timeline.
            path.write_text(
                json.dumps({"rawSignals": [signal("2030-01-02T00:00:00Z")]})
            )
            result, _ = self.match(self.tracks(2400), 1200, Timeline(path))
            self.assertEqual(result["method"], "stationary_estimate")
