import unittest

from failover import align_clock, instant, phase_counts, survivor_run


class MeasurementTests(unittest.TestCase):
    def test_guest_nanoseconds_are_normalized_for_python_310(self):
        self.assertEqual(instant("2026-11-19T19:00:02,123456789+00:00").microsecond, 123456)

    def test_clock_alignment_intersects_dates_from_only_the_selected_zone(self):
        rows = [
            dict(zone="zone-a", responseDate="Thu, 19 Nov 2026 19:00:02 GMT",
                 startedAtUtc="2026-11-19T19:00:00.700+00:00",
                 completedAtUtc="2026-11-19T19:00:00.900+00:00"),
            dict(zone="zone-a", responseDate="Thu, 19 Nov 2026 19:00:02 GMT",
                 startedAtUtc="2026-11-19T19:00:01.500+00:00",
                 completedAtUtc="2026-11-19T19:00:01.700+00:00"),
            dict(zone="zone-b", responseDate="Thu, 19 Nov 2026 19:00:10 GMT",
                 startedAtUtc="2026-11-19T19:00:01.500+00:00",
                 completedAtUtc="2026-11-19T19:00:01.700+00:00"),
        ]
        calibration = align_clock(rows, "zone-a")
        self.assertEqual(calibration["samples"], 2)
        self.assertAlmostEqual(calibration["offsetSec"], 1.3)
        self.assertAlmostEqual(calibration["uncertaintySec"], 0.202)

    def test_survivor_streak_resets_on_failure_or_missing_sequence(self):
        rows = [dict(sequence=sequence, status=200, error=None, zone="zone-b", bytesReceived=5)
                for sequence in (1, 2, 3, 4, 6, 7)]
        rows[2].update(status=None, error="TimeoutError", zone=None, bytesReceived=0)
        self.assertEqual([row["sequence"] for row in survivor_run(rows, "zone-b", 5)], [6, 7])
        self.assertEqual(phase_counts(rows, ("zone-a", "zone-b"), 5),
                         dict(attempts=6, successful=5, failed=1, byZone={"zone-a": 0, "zone-b": 5}))


if __name__ == "__main__":
    unittest.main()
