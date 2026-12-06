import argparse
import contextlib
import io
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import chione_core as c


class CoreTests(unittest.TestCase):
    def test_digits(self):
        self.assertEqual(c.temp_to_digits(45.04), (4, 5, 0))
        self.assertEqual(c.temp_to_digits(99.96), (9, 9, 9))
        self.assertEqual(c.temp_to_digits(-5), (0, 0, 0))
        self.assertEqual(c.temp_to_digits(12.3), (1, 2, 3))

    def test_packet(self):
        pkt = c.make_update_packet(1, 2, 3)
        self.assertEqual(len(pkt), 64)
        self.assertEqual(pkt[:7], bytes([0x3A, 0xB5, 0x01, 0x20, 1, 2, 3]))
        self.assertEqual(c.blank_packet()[4:7], bytes([c.BLANK] * 3))

    def test_test_pattern(self):
        sent, slept = [], []
        with contextlib.redirect_stdout(io.StringIO()) as out:
            c.run_test_pattern(sent.append, slept.append)
        self.assertEqual(sent, [c.make_update_packet(8, 8, 8),
                                c.make_update_packet(1, 2, 3),
                                c.blank_packet()])
        self.assertEqual(slept, [2, 2])
        self.assertIn("Showing 88.8", out.getvalue())

    def test_check_interval(self):
        p = argparse.ArgumentParser()
        for bad in (0.0, 61.0, float("nan"), float("inf")):
            with contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                c.check_interval(p, bad)
        c.check_interval(p, 0.5)

    def test_warn_once(self):
        warned = set()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            c.warn_once(warned, "x")
            c.warn_once(warned, "x")
        self.assertEqual(out.getvalue(), "x\n")

    def test_stale_and_idle(self):
        st = c.DisplayState(0.5, 0.0)
        self.assertTrue(st.idle(st.is_stale(1.0)))
        self.assertTrue(st.is_stale(c.STALE_AFTER_SECONDS + 0.1))
        st.reading(50.0, 1.0)
        self.assertFalse(st.is_stale(2.0))
        self.assertEqual(st.digits(False), (c.BLANK, 5, 0, 0))
        self.assertEqual(st.digits(True), (c.BLANK,) * 4)
        st.reading(None, 3.0)
        self.assertEqual(st.last_good, 1.0)

    def test_stale_threshold_scales_with_interval(self):
        st = c.DisplayState(60.0, 0.0)
        self.assertFalse(st.is_stale(100.0))
        self.assertTrue(st.is_stale(121.0))

    def test_log_due(self):
        st = c.DisplayState(0.5, 0.0)
        d = (4, 5, 0)
        self.assertTrue(st.log_due(d, False, 0.0, False))
        self.assertFalse(st.log_due(d, False, 1.0, False))
        self.assertFalse(st.log_due((4, 6, 0), False, 30.0, False))
        self.assertTrue(st.log_due((4, 6, 0), False, c.LOG_EVERY_SECONDS, False))
        # Stale transition logs at once.
        self.assertTrue(st.log_due((c.BLANK,) * 3, True, 61.0, False))
        # Debug logs every change.
        self.assertTrue(st.log_due((1, 1, 2), False, 63.0, True))

    def test_resolve_due(self):
        st = c.DisplayState(0.5, 0.0)
        self.assertTrue(st.resolve_due(10.0))
        self.assertFalse(st.resolve_due(11.0))
        self.assertTrue(st.resolve_due(10.0 + c.RECONNECT_DELAY_SECONDS))

    def test_format_response(self):
        self.assertEqual(c.format_response(b"\x01\x02", None),
                         ["  resp: 01 02"])
        self.assertEqual(c.format_response(b"\x01\x03", b"\x01\x02")[1],
                         "  changed offsets vs prev: [1]")


class Stop(Exception):
    pass


class FakeIO:
    """io de plataforma falso: relogio manual, pacotes anotados com o tempo."""
    io_errors = (OSError,)

    def __init__(self, clock, limit, fail_after=None):
        self.clock, self.limit, self.fail_after = clock, limit, fail_after
        self.sent = []
        self.temp = 50.0
        self.rpm = None
        self.found = {}
        self.resolved = []

    def read(self, sensor, fan):
        rpm = 1200 if fan and fan["path"] == "/new" else self.rpm
        return self.temp, rpm

    def resolve(self, kind, source, opts):
        self.resolved.append((kind, self.clock[0]))
        return self.found.get(kind) if self.clock[0] >= 1020 else None

    def write(self, packet):
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise OSError(5, "io")
        self.sent.append((self.clock[0], packet))

    def reply(self):
        return None

    def init_reply(self):
        return None

    def sleep(self, seconds):
        self.clock[0] += seconds
        if self.clock[0] >= self.limit:
            raise Stop

    def stopped(self):
        return False

    def label(self, source):
        return source["path"]

    def stale_text(self, kind, source):
        return f"Cannot read {source['path']}; display blanked."


class SettingsScript:
    """SettingsWatcher falso: um resultado por poll (excecao ou dict)."""

    def __init__(self, steps):
        self.current = {}
        self.steps = list(steps)

    def poll(self):
        step = self.steps.pop(0) if self.steps else None
        if isinstance(step, Exception):
            raise step
        return step


class TestDisplayLoop(unittest.TestCase):
    def setUp(self):
        self.clock = [1000.0]
        p = mock.patch.object(c.time, "monotonic", lambda: self.clock[0])
        p.start()
        self.addCleanup(p.stop)

    def loop(self, limit, mode="cpu", fan=None, settings=None, warned=None,
             io=None, **kw):
        self.io = io or FakeIO(self.clock, limit, **kw)
        self.sensor = {"path": "/t", "name": "t"}
        base = {"mode": mode, "cycle": 5.0, "fahrenheit": False,
                "alarm": None}
        return c.DisplayLoop(self.io, self.sensor, fan, 0.5, False,
                             set() if warned is None else warned, base,
                             "kept", settings)

    def run_loop(self, loop):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                result = loop.run()
            except Stop:
                result = "stop"
        return result, out.getvalue(), err.getvalue()

    def packets(self):
        return [pkt for _, pkt in self.io.sent]

    def test_init_then_values(self):
        loop = self.loop(1001.0)
        self.run_loop(loop)
        value = c.make_packet(c.temp_display_digits(50.0))
        self.assertEqual(self.packets(), [c.init_packet(), value, value])

    def test_stale_blanks_and_resolves_at_most_every_3s(self):
        loop = self.loop(1020.0)
        loop.io.temp = None
        self.run_loop(loop)
        self.assertEqual(set(self.packets()),
                         {c.init_packet(), c.blank_packet()})
        first_blank = min(t for t, p in self.io.sent if p == c.blank_packet())
        self.assertGreater(first_blank, 1000 + c.STALE_AFTER_SECONDS)
        times = [t for _, t in self.io.resolved]
        self.assertGreater(len(times), 3)
        for a, b in zip(times, times[1:]):
            self.assertGreaterEqual(b - a, c.RECONNECT_DELAY_SECONDS)

    def test_auto_dead_fan_stays_on_cpu_then_alternates_again(self):
        fan = {"path": "/old", "name": "old"}
        loop = self.loop(1040.0, mode="auto", fan=fan)
        self.io.found["fan"] = ("/new", "new")
        _, out, _ = self.run_loop(loop)
        cpu = c.make_packet(c.temp_display_digits(50.0))
        fan_pkt = c.make_fan_packet(c.rpm_to_digits(1200))
        before = [p for t, p in self.io.sent[1:] if t < 1020]
        self.assertTrue(before and all(p == cpu for p in before))
        self.assertIn(fan_pkt, self.packets())
        self.assertIn("Sensor changed, now reading: /new", out)
        self.assertEqual(loop.mode, "auto")

    def test_received_fan_dict_is_mutated_in_place(self):
        fan = {"path": None, "name": None}
        loop = self.loop(1030.0, mode="fan", fan=fan)
        self.io.found["fan"] = ("/new", "new")
        self.run_loop(loop)
        self.assertEqual(fan, {"path": "/new", "name": "new"})

    def test_write_error_returns_lost_and_warns_once(self):
        warned = set()
        for _ in range(2):
            loop = self.loop(1010.0, warned=warned, fail_after=1)
            result, out, _ = self.run_loop(loop)
            self.assertEqual(result, "lost")
        # Second run with the same set printed nothing; a fresh set prints once.
        self.assertEqual(out, "")
        loop = self.loop(1010.0, fail_after=1)
        self.assertEqual(self.run_loop(loop)[1],
                         "Device I/O failed ([Errno 5] io); will reconnect.\n")

    def test_unreadable_settings_warn_once_across_writes(self):
        bad = ValueError("bad")
        settings = SettingsScript([bad, bad, bad, {"mode": "cpu"}, bad, bad])
        loop = self.loop(1004.0, settings=settings)
        _, out, err = self.run_loop(loop)
        # Valid again in between clears the warning: reported twice, not 6x.
        self.assertEqual(err.count("Ignoring settings file: bad"), 2)
        self.assertIn("Settings changed: mode=cpu cycle=5.0", out)
        self.assertEqual(len(self.packets()), 9)


if __name__ == "__main__":
    unittest.main()
