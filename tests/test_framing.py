"""Tests for app/framing.py: gcode bounds, frame gcode, area check."""

import unittest

from app.framing import (
    FrameError,
    build_frame_gcode,
    frame_area_check,
    gcode_bounds,
)


class GcodeBoundsTest(unittest.TestCase):
    def test_absolute_moves(self):
        # The start point of the first cut move is part of the path,
        # so bounds begin at the current position (origin here).
        b = gcode_bounds("G21\nG90\nG1 X10 Y20\nG1 X30 Y40\n")
        self.assertEqual(
            b, {"min_x": 0.0, "min_y": 0.0, "max_x": 30.0, "max_y": 40.0}
        )

    def test_g0_only_returns_none(self):
        # Rapid moves are not cutting: no material needed there.
        self.assertIsNone(gcode_bounds("G90\nG0 X100 Y-50\nG0 X0 Y0"))

    def test_g0_sets_start_point_of_cut(self):
        b = gcode_bounds("G0 X50 Y50\nG1 X60 Y70")
        self.assertEqual(
            b, {"min_x": 50.0, "min_y": 50.0, "max_x": 60.0, "max_y": 70.0}
        )

    def test_relative_g91(self):
        b = gcode_bounds("G91\nG1 X10\nG1 Y10\nG1 X-4")
        self.assertEqual(
            b, {"min_x": 0.0, "min_y": 0.0, "max_x": 10.0, "max_y": 10.0}
        )

    def test_inches_g20(self):
        b = gcode_bounds("G20\nG1 X1 Y1")
        self.assertAlmostEqual(b["max_x"], 25.4)
        self.assertAlmostEqual(b["max_y"], 25.4)
        self.assertEqual(b["min_x"], 0.0)
        self.assertEqual(b["min_y"], 0.0)

    def test_unit_switch_g20_then_g21(self):
        b = gcode_bounds("G20\nG1 X1 Y0\nG21\nG1 X2 Y0")
        self.assertAlmostEqual(b["max_x"], 25.4)
        self.assertAlmostEqual(b["min_x"], 0.0)

    def test_modal_motion_without_g_word(self):
        # Line "X0 Y10" has no G word but continues modal G1.
        b = gcode_bounds("G1 X10 Y0\nX0 Y10")
        self.assertEqual(
            b, {"min_x": 0.0, "min_y": 0.0, "max_x": 10.0, "max_y": 10.0}
        )

    def test_comments_ignored(self):
        text = (
            "; header\n"
            "G1 X5 Y5 (inline note)\n"
            "; tail comment\n"
            "G1 X10 Y0 ; trailing\n"
        )
        b = gcode_bounds(text)
        self.assertEqual(
            b, {"min_x": 0.0, "min_y": 0.0, "max_x": 10.0, "max_y": 5.0}
        )

    def test_empty_returns_none(self):
        for text in ("", "\n  \n", "G90 G21", "; only a comment", "(note only)"):
            with self.subTest(text=text):
                self.assertIsNone(gcode_bounds(text))

    def test_arc_endpoints_g2_g3(self):
        b = gcode_bounds("G2 X10 Y0 I5 J0\nG3 X0 Y10 I-5 J0")
        self.assertEqual(
            b, {"min_x": 0.0, "min_y": 0.0, "max_x": 10.0, "max_y": 10.0}
        )

    def test_mixed_g90_g91(self):
        b = gcode_bounds("G90\nG1 X10 Y10\nG91\nG1 X5\nG90\nG1 X0 Y0")
        self.assertEqual(
            b, {"min_x": 0.0, "min_y": 0.0, "max_x": 15.0, "max_y": 10.0}
        )


BOUNDS = {"min_x": 1.0, "min_y": 2.0, "max_x": 11.0, "max_y": 22.0}


class BuildFrameGcodeTest(unittest.TestCase):
    def test_structure(self):
        lines = build_frame_gcode(BOUNDS)
        self.assertEqual(lines[0], "G21")
        self.assertEqual(lines[1], "G90")
        self.assertEqual(lines[2], "M5")
        self.assertEqual(lines[-1], "M5")

    def test_no_power_no_m3(self):
        lines = build_frame_gcode(BOUNDS, power_s=0)
        self.assertFalse(any(line.startswith("M3") for line in lines))

    def test_power_adds_m3(self):
        lines = build_frame_gcode(BOUNDS, power_s=250)
        self.assertIn("M3 S250", lines)
        self.assertEqual(lines[-1], "M5")  # laser off at the end anyway

    def test_rectangle_path(self):
        lines = build_frame_gcode(BOUNDS, feed=3000.0)
        g1_lines = [line for line in lines if line.startswith("G1")]
        self.assertEqual(
            g1_lines,
            [
                "G1 F3000 X11.000 Y2.000",
                "G1 X11.000 Y22.000",
                "G1 X1.000 Y22.000",
                "G1 X1.000 Y2.000",
            ],
        )
        self.assertIn("G0 F3000 X1.000 Y2.000", lines)

    def test_feed_clamped_to_minimum(self):
        lines = build_frame_gcode(BOUNDS, feed=1.0)
        self.assertIn("G0 F100 X1.000 Y2.000", lines)

    def test_invalid_bounds_raise(self):
        with self.assertRaises(FrameError):
            build_frame_gcode({"min_x": 0.0, "min_y": 0.0})
        with self.assertRaises(FrameError):
            build_frame_gcode({"min_x": 5.0, "min_y": 0.0, "max_x": 5.0, "max_y": 10.0})
        with self.assertRaises(ValueError):  # FrameError is a ValueError
            build_frame_gcode({})


class FrameAreaCheckTest(unittest.TestCase):
    AREA = {"width": 300.0, "height": 300.0}

    def test_blocked_when_wider_than_zone(self):
        result = frame_area_check(
            {"min_x": 0.0, "min_y": 0.0, "max_x": 500.0, "max_y": 10.0},
            self.AREA,
        )
        self.assertTrue(result["blocked"])
        self.assertEqual(len(result["warnings"]), 1)

    def test_exactly_at_margin_not_blocked(self):
        # bw == width + margin: the ">" check must not trigger.
        result = frame_area_check(
            {"min_x": 0.0, "min_y": 0.0, "max_x": 301.0, "max_y": 10.0},
            self.AREA,
            margin_mm=1.0,
        )
        self.assertFalse(result["blocked"])
        self.assertEqual(result["warnings"], [])

    def test_warning_when_origin_below_zero(self):
        result = frame_area_check(
            {"min_x": -5.0, "min_y": 0.0, "max_x": 100.0, "max_y": 10.0},
            self.AREA,
        )
        self.assertFalse(result["blocked"])
        self.assertEqual(len(result["warnings"]), 1)

    def test_warning_when_edge_beyond_zone(self):
        # Fits by size (297 <= 301) but pokes past the right/top edge.
        result = frame_area_check(
            {"min_x": 5.0, "min_y": 5.0, "max_x": 302.0, "max_y": 10.0},
            self.AREA,
        )
        self.assertFalse(result["blocked"])
        self.assertEqual(len(result["warnings"]), 1)

        result = frame_area_check(
            {"min_x": 5.0, "min_y": 5.0, "max_x": 10.0, "max_y": 302.0},
            self.AREA,
        )
        self.assertFalse(result["blocked"])
        self.assertEqual(len(result["warnings"]), 1)

    def test_unknown_zone_warns(self):
        for area in (None, {}, {"width": 0, "height": 300}, {"width": 300, "height": 0}):
            with self.subTest(area=area):
                result = frame_area_check(
                    {"min_x": 0.0, "min_y": 0.0, "max_x": 10.0, "max_y": 10.0},
                    area,
                )
                self.assertFalse(result["blocked"])
                self.assertEqual(len(result["warnings"]), 1)

    def test_invalid_bounds_raise_frame_error(self):
        with self.assertRaises(FrameError):
            frame_area_check({}, self.AREA)
        with self.assertRaises(FrameError):
            frame_area_check(
                {"min_x": 0.0, "min_y": 0.0, "max_x": 0.0, "max_y": 10.0}, self.AREA
            )
        with self.assertRaises(FrameError):
            frame_area_check(
                {"min_x": "a", "min_y": 0.0, "max_x": 10.0, "max_y": 10.0}, self.AREA
            )
        with self.assertRaises(ValueError):  # FrameError is a ValueError
            frame_area_check({"min_x": 0.0}, None)


if __name__ == "__main__":
    unittest.main()
