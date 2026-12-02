"""Tests for app/jobs.py: line preparation, Job and JobManager lifecycle.

The board is replaced by a fake connection object (duck typing: it only
needs `connected`, `stream_line`, `next_response`, `set_job_busy`,
`send_realtime`). No real COM port is ever opened.
"""

import time
import unittest

from app.grbl import GrblError, JobBusy, NotConnected
from app.jobs import Job, JobManager, _prepare_lines


class FakeGrblConnection:
    """Stand-in for GrblConnection: records everything, answers ok/error."""

    def __init__(self, connected=True, respond=True, fail_at=None):
        self.connected = connected
        self.respond = respond          # False: board stays silent
        self.fail_at = fail_at          # 1-based index of the line that errors
        self.job_busy = False
        self.busy_log = []
        self.streamed = []
        self.realtime = []
        self._responses = []

    def set_job_busy(self, busy):
        self.job_busy = busy
        self.busy_log.append(busy)

    def stream_line(self, line):
        self.streamed.append(line)
        if not self.respond:
            return
        if self.fail_at is not None and len(self.streamed) == self.fail_at:
            self._responses.append("error:20")
        else:
            self._responses.append("ok")

    def next_response(self, timeout=0.5):
        if self._responses:
            return self._responses.pop(0)
        time.sleep(0.01)  # keep the polling loop gentle on the CPU
        return None

    def send_realtime(self, char):
        self.realtime.append(char)


def wait_terminal(job, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if job.state in ("completed", "error", "cancelled"):
            return job.state
        time.sleep(0.01)
    return job.state


def wait_manager_terminal(manager, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        snap = manager.current()
        if snap and snap["state"] in ("completed", "error", "cancelled"):
            return snap
        time.sleep(0.01)
    return manager.current()


def wait_idle(fake, timeout=5.0):
    """Wait for the job's finally block to lower the busy flag.

    The state flips to a terminal value slightly before `finally` runs,
    so tests must wait for the flag too instead of racing it.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fake.busy_log and fake.busy_log[-1] is False:
            return
        time.sleep(0.01)


GCODE = "G1 X0 Y0\nG1 X10 Y0\nG1 X10 Y10\nG1 X0 Y10\n"


class PrepareLinesTest(unittest.TestCase):
    def test_drops_empty_and_comment_lines(self):
        text = "G1 X1\n\n  \n; comment\n;another\n\t\nG1 Y2\n"
        self.assertEqual(_prepare_lines(text), ["G1 X1", "G1 Y2"])

    def test_keeps_gcode_with_inline_comment(self):
        # Only whole-line comments are dropped; inline text stays as-is.
        self.assertEqual(_prepare_lines("G1 X1 ; cut"), ["G1 X1 ; cut"])

    def test_all_filtered_returns_empty(self):
        self.assertEqual(_prepare_lines("\n; a\n; b\n\n"), [])


class JobTest(unittest.TestCase):
    def test_empty_gcode_raises(self):
        with self.assertRaises(GrblError):
            Job(FakeGrblConnection(), "")
        with self.assertRaises(GrblError):
            Job(FakeGrblConnection(), "; only comments\n\n")

    def test_happy_path_completes(self):
        fake = FakeGrblConnection()
        job = Job(fake, GCODE, filename="part.nc")
        self.assertEqual(job.state, "running")
        self.assertEqual(job.total, 4)
        self.assertEqual(job.current, 0)

        job.start()
        self.assertEqual(wait_terminal(job), "completed")
        self.assertEqual(job.current, 4)
        self.assertIsNone(job.error)
        self.assertEqual(fake.streamed, _prepare_lines(GCODE))
        # busy flag raised at start, lowered in finally
        wait_idle(fake)
        self.assertEqual(fake.busy_log, [True, False])
        self.assertFalse(fake.realtime)  # no resets on success

        snap = job.snapshot()
        self.assertEqual(snap["state"], "completed")
        self.assertEqual(snap["progress"], 100.0)
        self.assertEqual(snap["current"], 4)
        self.assertEqual(snap["total"], 4)
        self.assertEqual(snap["filename"], "part.nc")
        self.assertIsNone(snap["error"])
        self.assertGreaterEqual(snap["elapsed_s"], 0.0)

    def test_board_error_stops_job_and_resets(self):
        fake = FakeGrblConnection(fail_at=2)
        job = Job(fake, GCODE)
        job.start()
        self.assertEqual(wait_terminal(job), "error")
        self.assertIsNotNone(job.error)
        self.assertIn("error:20", job.error)
        self.assertIn("\x18", fake.realtime)  # soft reset so the board stops
        wait_idle(fake)
        self.assertEqual(fake.busy_log, [True, False])
        self.assertEqual(job.snapshot()["state"], "error")
        self.assertIsNotNone(job.snapshot()["error"])

    def test_cancel(self):
        fake = FakeGrblConnection(respond=False)
        job = Job(fake, GCODE * 5)  # enough lines to fill the RX buffer
        job.start()
        time.sleep(0.1)  # let the streamer fill the buffer and start waiting
        job.cancel()
        self.assertEqual(wait_terminal(job), "cancelled")
        self.assertIn("\x18", fake.realtime)
        wait_idle(fake)
        self.assertEqual(fake.busy_log[-1], False)

    def test_pause_and_resume(self):
        fake = FakeGrblConnection(respond=False)
        job = Job(fake, GCODE * 5)
        job.start()
        time.sleep(0.1)

        job.pause()
        self.assertEqual(job.state, "paused")
        self.assertIn("!", fake.realtime)  # feed hold

        job.resume()
        self.assertEqual(job.state, "running")
        self.assertIn("~", fake.realtime)  # cycle start

        job.cancel()
        self.assertEqual(wait_terminal(job), "cancelled")

    def test_controls_after_completion_are_noop(self):
        fake = FakeGrblConnection()
        job = Job(fake, GCODE)
        job.start()
        self.assertEqual(wait_terminal(job), "completed")

        job.pause()
        job.resume()
        job.cancel()
        self.assertEqual(job.state, "completed")
        self.assertEqual(fake.realtime, [])  # no hold/reset sent


class JobManagerTest(unittest.TestCase):
    def test_current_none_initially(self):
        mgr = JobManager(FakeGrblConnection())
        self.assertIsNone(mgr.current())

    def test_not_connected_raises(self):
        mgr = JobManager(FakeGrblConnection(connected=False))
        with self.assertRaises(NotConnected):
            mgr.start(GCODE)

    def test_happy_path_via_manager(self):
        fake = FakeGrblConnection()
        mgr = JobManager(fake)
        snap = mgr.start(GCODE, filename="a.nc")
        self.assertEqual(snap["total"], 4)
        self.assertEqual(snap["filename"], "a.nc")
        self.assertIn(snap["state"], ("running", "completed"))

        final = wait_manager_terminal(mgr)
        self.assertEqual(final["state"], "completed")
        self.assertEqual(final["progress"], 100.0)
        self.assertEqual(fake.streamed, _prepare_lines(GCODE))
        wait_idle(fake)
        self.assertEqual(fake.busy_log, [True, False])

    def test_manager_reports_running_while_active(self):
        # Silent board: the job stays active, so the snapshot is deterministic.
        fake = FakeGrblConnection(respond=False)
        mgr = JobManager(fake)
        snap = mgr.start(GCODE * 5)
        self.assertEqual(snap["state"], "running")
        mgr.cancel()
        self.assertEqual(wait_manager_terminal(mgr)["state"], "cancelled")

    def test_second_job_while_running_raises_job_busy(self):
        fake = FakeGrblConnection(respond=False)
        mgr = JobManager(fake)
        mgr.start(GCODE * 5)
        with self.assertRaises(JobBusy):
            mgr.start(GCODE)
        mgr.cancel()
        self.assertEqual(wait_manager_terminal(mgr)["state"], "cancelled")
        # after the first job is done a new one may start
        mgr2 = JobManager(FakeGrblConnection())
        mgr2.start(GCODE)
        self.assertEqual(wait_manager_terminal(mgr2)["state"], "completed")

    def test_board_error_via_manager(self):
        fake = FakeGrblConnection(fail_at=1)
        mgr = JobManager(fake)
        mgr.start(GCODE)
        final = wait_manager_terminal(mgr)
        self.assertEqual(final["state"], "error")
        self.assertIn("error:20", final["error"])
        self.assertIn("\x18", fake.realtime)
        # an errored job does not block the next one
        mgr.start(GCODE)
        self.assertEqual(wait_manager_terminal(mgr)["state"], "completed")

    def test_pause_resume_cancel_via_manager(self):
        fake = FakeGrblConnection(respond=False)
        mgr = JobManager(fake)
        mgr.start(GCODE * 5)

        snap = mgr.pause()
        self.assertEqual(snap["state"], "paused")
        self.assertIn("!", fake.realtime)

        snap = mgr.resume()
        self.assertEqual(snap["state"], "running")
        self.assertIn("~", fake.realtime)

        mgr.cancel()
        self.assertIn("\x18", fake.realtime)
        final = wait_manager_terminal(mgr)
        self.assertEqual(final["state"], "cancelled")

    def test_controls_without_active_job_raise(self):
        mgr = JobManager(FakeGrblConnection())
        with self.assertRaises(GrblError):
            mgr.pause()
        with self.assertRaises(GrblError):
            mgr.resume()
        with self.assertRaises(GrblError):
            mgr.cancel()


if __name__ == "__main__":
    unittest.main()
