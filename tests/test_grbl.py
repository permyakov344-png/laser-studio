"""Tests for app/grbl.py: status parsing, port listing, error hierarchy.

No real serial port is opened here.
"""

import unittest

from app.grbl import (
    BAUD_CANDIDATES,
    RX_BUFFER,
    GrblError,
    JobBusy,
    NotConnected,
    list_serial_ports,
    parse_status,
)


class ParseStatusTest(unittest.TestCase):
    def test_full_status_with_wco(self):
        line = "<Idle|MPos:1.000,2.000,0.000|WCO:0.500,0.500,0.000|FS:1000,500>"
        st = parse_status(line)
        self.assertIsNotNone(st)
        self.assertEqual(st["state"], "Idle")
        self.assertEqual(st["mpos"], (1.0, 2.0, 0.0))
        self.assertEqual(st["wco"], (0.5, 0.5, 0.0))
        self.assertEqual(st["wpos"], (0.5, 1.5, 0.0))
        self.assertEqual(st["feed"], 1000.0)
        self.assertEqual(st["speed"], 500.0)

    def test_missing_wco_means_zero_offset(self):
        st = parse_status("<Run|MPos:3.000,4.000,5.000|FS:900>")
        self.assertIsNotNone(st)
        self.assertEqual(st["state"], "Run")
        self.assertEqual(st["wco"], (0.0, 0.0, 0.0))
        self.assertEqual(st["wpos"], (3.0, 4.0, 5.0))
        self.assertEqual(st["feed"], 900.0)
        self.assertEqual(st["speed"], 0.0)

    def test_not_a_status_returns_none(self):
        for line in ("ok", "error:20", "Grbl 1.1h ['$' for help]", "", "  "):
            with self.subTest(line=line):
                self.assertIsNone(parse_status(line))

    def test_status_without_mpos_returns_none(self):
        self.assertIsNone(parse_status("<Idle|WCO:0.0,0.0,0.0|FS:0>"))

    def test_status_with_bad_mpos_returns_none(self):
        self.assertIsNone(parse_status("<Idle|MPos:abc,def,ghi>"))


class ListSerialPortsTest(unittest.TestCase):
    def test_does_not_raise(self):
        result = list_serial_ports()
        self.assertIsInstance(result, list)
        for item in result:
            self.assertIn("device", item)
            self.assertIn("description", item)
            self.assertIn("chip", item)


class ExceptionsTest(unittest.TestCase):
    def test_hierarchy(self):
        self.assertTrue(issubclass(GrblError, RuntimeError))
        self.assertTrue(issubclass(NotConnected, GrblError))
        self.assertTrue(issubclass(JobBusy, GrblError))

    def test_catchable_as_grbl_error(self):
        with self.assertRaises(GrblError):
            raise NotConnected("nope")
        with self.assertRaises(GrblError):
            raise JobBusy("busy")


class ConstantsTest(unittest.TestCase):
    def test_rx_buffer_fits_grbl_receiver(self):
        # GRBL RX buffer is 128 bytes; our margin must fit inside it.
        self.assertGreater(RX_BUFFER, 0)
        self.assertLessEqual(RX_BUFFER, 128)

    def test_baud_candidates(self):
        self.assertIn(115200, BAUD_CANDIDATES)
        self.assertIn(57600, BAUD_CANDIDATES)


if __name__ == "__main__":
    unittest.main()
