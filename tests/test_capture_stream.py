"""The stream path without a phone: a fake `screenstream_client.run.Run`.

`capture` is now three commands in three processes, so the test drives it the
same way: `start` writes the helper's `run.json`, `event`/`tap` adopt it, and
`stop` finalises and maps. What is replaced is the helper itself; the capture
sidecar, the event anchoring and the rescue decision are the real code. The MP4
is a stub because `container_pts` is the only thing that reads it here.
"""

import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adb_harness import capture, sources  # noqa: E402

BASE = 51_000_000_000


def run_main(module, argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = module.main(argv)
        except SystemExit as stopped:
            code = stopped.code if isinstance(stopped.code, int) else 1
    return code, out.getvalue(), err.getvalue()


class FakeRunError(RuntimeError):
    pass


class FakeRun:
    """Just enough of `screenstream_client.run.Run` for the capture's seam."""

    sha = "a" * 64

    def __init__(self, *, out, serial=None, apk=None, version="0.6.2",
                 sha256=None, record=True, ui_record=False, adb=None,
                 timeout=None, **kwargs):
        self.out = Path(out)
        self.serial = serial
        self.apk = apk
        self.version = version
        self.sha256 = sha256 or self.sha
        self.record = record
        self.ui_record = ui_record
        self.adb = adb
        self.timeout = timeout
        self._run = {}
        self._started = False
        self._recording_from_ns = None
        self._marks = []
        self._gestures = []
        self._snapshots = []
        self._errors = []

    @property
    def run(self):
        return self._run

    @property
    def recording_from_ns(self):
        return self._recording_from_ns

    def _write(self):
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "run.json").write_text(json.dumps(self._run, indent=2))

    def start(self):
        self._run = {
            "source": "screenstream",
            "version": self.version,
            "apk": str(self.apk or ""),
            "apk_sha256": self.sha256,
            "package": "io.github.mbanucu.screenstream.app",
            "serial": self.serial,
            "started": "2026-11-30T00:00:00Z",
            "stopped": None,
            "state": "running",
            "record": True,
            "ui_record": self.ui_record,
            "recording_from_ns": BASE,
            "recording_from_ns_initial": BASE,
            "duration_ms": None,
            "marks": [],
            "gestures": [],
            "snapshots": [],
            "artifacts": {"mp4": None, "timeline": None, "ui": {},
                          "snapshots": []},
            "restore": {"appop": None, "accessibility": None,
                        "uninstalled": False, "restored": False,
                        "restored_at": None},
            "errors": [],
        }
        self._recording_from_ns = BASE
        self._write()
        return self

    def mark(self, name, note=""):
        if not self._run.get("ui_record"):
            raise FakeRunError("mark needs ui_record=True")
        base = int(self._run["recording_from_ns"])
        number = len(self._run["marks"]) + 1
        device_ns = base + number * 1_000_000_000
        self._run.setdefault("marks", []).append({
            "name": name, "device_ns": device_ns,
            "offset_ns": device_ns - base, "offset_ms": number * 1000.0,
            "revision": 1, "n": number, "at": "now", "note": note,
            "frame": None,
        })
        self._write()
        return types.SimpleNamespace(name=name, device_ns=device_ns,
                                     offset_ns=device_ns - base, revision=1,
                                     n=number, at="now", note=note)

    def _gesture(self, method, instruction):
        device_ns = BASE + (len(self._run.get("gestures", [])) + 1) * 1_000_000
        self._run.setdefault("gestures", []).append({
            "method": method, "instruction": instruction, "result": 0,
            "state": "ok", "device_ns": device_ns, "revision": 1,
            "steps": 1, "step": 0, "why": "", "at": "now",
        })
        self._write()
        return types.SimpleNamespace(
            method=method, instruction=instruction, result=0, state="ok",
            device_ns=device_ns, revision=1, steps=1, step=0, why="")

    def tap(self, x, y):
        return self._gesture("ui_tap", "tap %d %d" % (x, y))

    def tap_id(self, resource_id):
        return self._gesture("ui_sequence", "tap-id " + resource_id)

    def tap_text(self, text):
        return self._gesture("ui_sequence", "tap-text " + text)

    def swipe(self, x1, y1, x2, y2, ms=200):
        return self._gesture("ui_swipe", "swipe %d %d %d %d %d"
                             % (x1, y1, x2, y2, ms))

    def sequence(self, *instructions):
        return self._gesture("ui_sequence", "; ".join(instructions))

    def snapshot(self, format="json"):
        number = len(self._run.setdefault("snapshots", [])) + 1
        path = self.out / ("snapshot-%02d.%s"
                           % (number, "json" if format == "json" else format))
        path.write_text("{}")
        self._run["snapshots"].append({"path": path.name, "format": format})
        self._write()
        return path

    def stop(self, *, raise_errors=True):
        self._run["state"] = "stopped"
        self._run["stopped"] = "2026-11-30T00:00:10Z"
        (self.out / "screen.mp4").write_bytes(b"mp4\n")
        (self.out / "screen.frames.csv").write_text(
            "# screenstream frame timeline\n"
            "# recording_from_ns=%d\n"
            "# timescale=90000\n"
            "number,pts_ms,device_ns\n"
            "0,0,%d\n"
            "1,1000,%d\n"
            "2,2000,%d\n"
            % (BASE, BASE, BASE + 1_000_000_000, BASE + 2_000_000_000))
        for name, body in (("index.csv", "n,device_ns\n1,1\n"),
                           ("events.ndjson", '{"n":1}\n'),
                           ("actions.jsonl", '{"kind":"tap"}\n'),
                           ("latest.json", "{}"),
                           ("ui-00001.json", "{}")):
            (self.out / name).write_text(body)
        self._run["artifacts"]["mp4"] = "screen.mp4"
        self._run["artifacts"]["timeline"] = "screen.frames.csv"
        self._run["artifacts"]["ui"] = {"index": "index.csv",
                                        "events": "events.ndjson",
                                        "actions": "actions.jsonl"}
        self._write()
        return self


class StreamCaptureTest(unittest.TestCase):
    """start, event, tap and stop over the helper's document."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.dir = os.path.join(self.directory.name, "run")
        patches = (
            mock.patch.object(capture.shutil, "which",
                              return_value="/usr/bin/adb"),
            mock.patch.object(capture, "adb",
                              return_value=mock.Mock(returncode=0)),
            mock.patch.object(capture, "sample_clock",
                              return_value={"offset": 50.0, "error": 0.0}),
            mock.patch.object(capture, "host_clock", return_value=1.0),
            mock.patch.object(capture, "container_pts",
                              return_value=[0.0, 1.0, 2.0]),
            mock.patch.object(sources, "run_class",
                              return_value=(FakeRun, FakeRunError)),
            mock.patch.object(
                sources.app, "pin",
                return_value=types.SimpleNamespace(
                    path="/tmp/screenstream-0.6.2.apk", version="0.6.2",
                    sha256=FakeRun.sha)),
        )
        for patch in patches:
            patched = patch.start()
            self.addCleanup(patch.stop)

    def start(self, *argv):
        return run_main(capture, ["start", "--dir", self.dir, *argv])

    def sidecar(self):
        with open(os.path.join(self.dir, capture.SIDECAR)) as handle:
            return json.load(handle)

    def test_start_event_tap_snapshot_and_stop(self):
        code, out, err = self.start("--json", "--ui")
        self.assertEqual((code, err), (0, ""))
        started = json.loads(out)
        self.assertEqual(started["source"], "stream")
        pin = started["screenstream"]
        self.assertEqual(pin["version"], "0.6.2")
        self.assertEqual(pin["sha256"], FakeRun.sha)
        self.assertTrue(pin["ui"])
        with open(os.path.join(self.dir, capture.STATE)) as handle:
            state = json.load(handle)
        self.assertEqual(state["source"], "stream")
        self.assertEqual(state["screenstream"]["version"], "0.6.2")
        self.assertNotIn("reader_pid", state)

        code, out, err = run_main(
            capture, ["event", "--dir", self.dir, "check:diag"])
        self.assertEqual((code, out, err), (0, "", ""))
        with open(os.path.join(self.dir, capture.EVENTS)) as handle:
            events = [json.loads(line) for line in handle if line.strip()]
        self.assertEqual(events[-1]["name"], "check:diag")
        self.assertEqual(events[-1]["data"]["device_ns"],
                         str(BASE + 1_000_000_000))

        code, out, _ = run_main(
            capture, ["tap", "--dir", self.dir, "10", "20", "--json"])
        action = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(action["schema"], "capture-action")
        self.assertTrue(action["ok"])
        self.assertEqual(action["method"], "ui_tap")
        self.assertEqual(action["instruction"], "tap 10 20")

        code, out, _ = run_main(
            capture, ["snapshot", "--dir", self.dir, "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["path"].startswith("snapshot-"))

        code, out, _ = run_main(capture, ["stop", "--dir", self.dir])
        self.assertEqual(code, 0, out)
        sidecar = self.sidecar()
        self.assertEqual(sidecar["recording"], "screen.mp4")
        self.assertEqual(sidecar["source"], "stream")
        self.assertFalse(sidecar["degraded"])
        self.assertEqual(sidecar["screenstream"]["version"], "0.6.2")
        self.assertEqual(sidecar["screenstream"]["sha256"], FakeRun.sha)
        self.assertEqual(sidecar["frames"], [BASE, BASE + 1_000_000_000,
                                             BASE + 2_000_000_000])
        self.assertEqual(sidecar["sync"]["base_ns"], BASE)
        mapped = {event["name"]: event for event in sidecar["events"]}
        self.assertEqual(mapped["check:diag"]["frame"], 1)
        self.assertEqual(mapped["check:diag"]["timed"], "device")
        self.assertEqual(mapped["record:start"]["frame"], 0)
        self.assertEqual(mapped["record:start"]["timed"], "device")
        for name in ("index.csv", "events.ndjson", "actions.jsonl",
                     "latest.json", "ui-00001.json"):
            self.assertTrue(os.path.isfile(os.path.join(self.dir, name)), name)
        with open(os.path.join(self.dir, "run.json")) as handle:
            self.assertEqual(json.load(handle)["state"], "stopped")

    def test_event_json_says_what_was_written(self):
        self.start("--ui")
        code, out, err = run_main(
            capture, ["event", "--dir", self.dir, "check:diag", "--json"])
        event = json.loads(out)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(event["schema"], "capture-event")
        self.assertTrue(event["ok"])
        self.assertTrue(event["recorded"])
        self.assertEqual(event["name"], "check:diag")
        self.assertEqual(event["device_ns"], BASE + 1_000_000_000)
        self.assertEqual(event["events"], os.path.join(self.dir, capture.EVENTS))

    def test_event_json_before_start_is_an_honest_no_op(self):
        code, out, err = run_main(
            capture, ["event", "--dir", self.dir, "early", "--json"])
        event = json.loads(out)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(event["schema"], "capture-event")
        self.assertFalse(event["recorded"])
        self.assertIsNone(event["device_ns"])
        self.assertFalse(os.path.exists(os.path.join(self.dir, capture.EVENTS)))

    def test_stop_json_summarises_what_the_prose_would(self):
        self.start("--ui")
        run_main(capture, ["event", "--dir", self.dir, "check:diag"])
        code, out, err = run_main(capture, ["stop", "--dir", self.dir, "--json"])
        stopped = json.loads(out)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(stopped["schema"], "capture-stop")
        self.assertTrue(stopped["ok"])
        self.assertEqual(stopped["source"], "stream")
        self.assertEqual(stopped["recording"], "screen.mp4")
        self.assertEqual(stopped["frames"], 3)
        self.assertGreaterEqual(stopped["events"], 2)
        self.assertGreaterEqual(stopped["mapped_events"], 2)
        self.assertFalse(stopped["degraded"])
        self.assertEqual(stopped["sync"]["base_ns"], BASE)
        self.assertTrue(os.path.isfile(os.path.join(self.dir, capture.SIDECAR)))

    def test_wait_builds_the_capture_apps_grammar(self):
        self.start("--ui")
        code, out, _ = run_main(
            capture, ["wait", "--dir", self.dir, "--text", "Continue",
                      "--ms", "3000", "--json"])
        action = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(action["instruction"], 'wait "text=Continue" 3000')

    def test_an_action_without_a_run_is_a_failure(self):
        code, out, _ = run_main(capture, ["tap", "--dir", self.dir, "1", "2",
                                          "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["reason"], "no-recording")

    def test_ui_with_screenrecord_is_refused_before_anything_runs(self):
        with mock.patch.object(capture.Stream, "start") as stream, \
                mock.patch.object(capture.Screenrecord, "start") as screenrecord:
            code, out, _ = run_main(
                capture, ["start", "--dir", self.dir, "--source", "screenrecord",
                          "--ui", "--json"])
        self.assertEqual(code, capture.EXIT_USAGE)
        self.assertEqual(json.loads(out)["reason"], "ui-needs-stream")
        stream.assert_not_called()
        screenrecord.assert_not_called()


class InProcessSessionTest(unittest.TestCase):
    """The library keeps the live helper, so UI calls need no adoption round trip."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.dir = os.path.join(self.directory.name, "run")
        patches = (
            mock.patch.object(capture.shutil, "which",
                              return_value="/usr/bin/adb"),
            mock.patch.object(capture, "adb",
                              return_value=mock.Mock(returncode=0)),
            mock.patch.object(capture, "sample_clock",
                              return_value={"offset": 50.0, "error": 0.0}),
            mock.patch.object(capture, "host_clock", return_value=1.0),
            mock.patch.object(capture, "container_pts",
                              return_value=[0.0, 1.0, 2.0]),
            mock.patch.object(sources, "run_class",
                              return_value=(FakeRun, FakeRunError)),
            mock.patch.object(
                sources.app, "pin",
                return_value=types.SimpleNamespace(
                    path="/tmp/screenstream-0.6.2.apk", version="0.6.2",
                    sha256=FakeRun.sha)),
        )
        for patch in patches:
            patched = patch.start()
            self.addCleanup(patch.stop)

    def test_mark_sequence_and_snapshot_use_the_live_run(self):
        session = capture.Session(dir=self.dir, serial="S", source="stream",
                                  ui=True, timeout=30.0)
        session.start()
        self.assertEqual(session._stream_run.timeout, 30.0)
        mark = session.mark("check:diag", note="after login")
        action = session.sequence("tap-text Continue", "wait-change 5000")
        path = session.snapshot("json")
        recording = session.stop()

        self.assertEqual(mark.device_ns, BASE + 1_000_000_000)
        self.assertEqual(action.method, "ui_sequence")
        self.assertEqual(action.instruction,
                         "tap-text Continue; wait-change 5000")
        self.assertEqual(os.path.basename(path), "snapshot-01.json")
        mapped = {event["name"]: event for event in recording.events}
        self.assertEqual(mapped["check:diag"]["frame"], 1)
        self.assertEqual(mapped["check:diag"]["timed"], "device")
        self.assertEqual(mapped["check:diag"]["data"]["note"], "after login")
        with open(os.path.join(self.dir, "run.json")) as handle:
            document = json.load(handle)
        self.assertEqual([item["name"] for item in document["marks"]],
                         ["check:diag"])
        self.assertEqual(document["gestures"][-1]["instruction"],
                         "tap-text Continue; wait-change 5000")
        self.assertEqual(document["state"], "stopped")

    def test_a_finished_recording_extracts_a_marked_frame(self):
        session = capture.Session(dir=self.dir, serial="S", source="stream",
                                  ui=True)
        session.start()
        session.mark("check:diag")
        recording = session.stop()
        with mock.patch.object(capture.shutil, "which",
                               return_value="/usr/bin/ffmpeg"), \
                mock.patch.object(capture.subprocess, "run",
                                  return_value=mock.Mock(returncode=0,
                                                         stderr="")) as ffmpeg:
            path = recording.frame("check:diag")
        self.assertEqual(path, os.path.join(self.dir, "frames",
                                            "001.000s-check-diag.png"))
        command = ffmpeg.call_args[0][0]
        self.assertEqual(command[command.index("-ss") + 1], "0.999000")
        self.assertEqual(command[-1], path)
        with mock.patch.object(capture.shutil, "which", return_value=None):
            with self.assertRaises(capture.CaptureFailed):
                recording.frame("check:diag")

    def test_a_recording_refuses_a_name_it_did_not_map(self):
        recording = capture.Recording(video="/tmp/none.mp4",
                                      sidecar="/tmp/recording.json")
        with self.assertRaises(capture.CaptureFailed):
            recording.frame("check:absent")

    def test_the_ui_calls_refuse_a_run_without_the_ui_stream(self):
        session = capture.Session(dir=self.dir, serial="S", source="stream")
        session.start()
        for call in (lambda: session.mark("check:diag"),
                     lambda: session.sequence("tap 1 2"),
                     lambda: session.snapshot("json")):
            with self.assertRaises(capture.CaptureFailed):
                call()
        session.stop()

    def test_an_unstarted_session_has_no_ui_run(self):
        session = capture.Session(dir=self.dir, serial="S")
        with self.assertRaises(capture.CaptureFailed):
            session.mark("check:diag")


class AdoptSerialTest(unittest.TestCase):
    """A later command keeps using the device `start` recorded."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.dir = self.directory.name
        patch = mock.patch.object(sources, "run_class",
                                  return_value=(FakeRun, FakeRunError))
        patch.start()
        self.addCleanup(patch.stop)

    def write_run(self, **fields):
        document = {
            "source": "screenstream",
            "version": "0.6.2",
            "apk": "/tmp/screenstream-0.6.2.apk",
            "apk_sha256": FakeRun.sha,
            "serial": "XPLO2EEA0001541",
            "state": "running",
            "record": True,
            "ui_record": True,
            "recording_from_ns": BASE,
        }
        document.update(fields)
        with open(os.path.join(self.dir, "run.json"), "w") as handle:
            json.dump(document, handle)
        return document

    def test_no_serial_argument_adopts_the_runs_serial(self):
        self.write_run()
        adopted = sources._adopt(self.dir)
        self.assertEqual(adopted.serial, "XPLO2EEA0001541")

    def test_no_serial_argument_falls_back_to_capture_json(self):
        self.write_run(serial=None)
        with open(os.path.join(self.dir, capture.STATE), "w") as handle:
            json.dump({"serial": "XPLO2EEA0001541"}, handle)
        adopted = sources._adopt(self.dir)
        self.assertEqual(adopted.serial, "XPLO2EEA0001541")

    def test_an_explicit_serial_still_wins(self):
        self.write_run()
        adopted = sources._adopt(self.dir, "emulator-5554")
        self.assertEqual(adopted.serial, "emulator-5554")


class ParserTest(unittest.TestCase):
    """The two verbs scripted callers asked to have a structured reply."""

    def test_event_and_stop_accept_json_after_or_before_the_name(self):
        parser = capture.build_parser()
        for argv in (["event", "check:diag", "--json"],
                     ["event", "--json", "check:diag"],
                     ["stop", "--json"]):
            self.assertTrue(parser.parse_args(argv).json, argv)


class StreamFailureTest(unittest.TestCase):
    """A stream that cannot start is a failure, not a quieter recording."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.dir = os.path.join(self.directory.name, "run")

    def test_a_missing_app_fails_without_touching_screenrecord(self):
        with mock.patch.object(capture.shutil, "which",
                               return_value="/usr/bin/adb"), \
                mock.patch.object(capture, "adb",
                                  return_value=mock.Mock(returncode=0)), \
                mock.patch.object(capture, "sample_clock",
                                  return_value={"offset": 0.0, "error": 0.0}), \
                mock.patch.object(sources, "run_class",
                                  return_value=(FakeRun, FakeRunError)), \
                mock.patch.object(
                    sources.app, "pin",
                    return_value=types.SimpleNamespace(
                        path="/tmp/screenstream-0.6.2.apk", version="0.6.2",
                        sha256=FakeRun.sha)), \
                mock.patch.object(FakeRun, "start",
                                  side_effect=FakeRunError("no app")) as run, \
                mock.patch.object(capture.Screenrecord, "start") as screenrecord:
            code, out, err = run_main(
                capture, ["start", "--dir", self.dir, "--json"])
        data = json.loads(out)
        self.assertEqual((code, err), (1, ""))
        self.assertFalse(data["ok"])
        self.assertEqual(data["reason"], "stream-unavailable")
        self.assertIn("--source screenrecord", data["detail"])
        self.assertFalse(os.path.exists(os.path.join(self.dir, capture.STATE)))
        run.assert_called_once()
        screenrecord.assert_not_called()

    def test_the_explicit_rescue_is_recorded_as_such(self):
        with mock.patch.object(capture.shutil, "which",
                               return_value="/usr/bin/adb"), \
                mock.patch.object(capture, "adb",
                                  return_value=mock.Mock(returncode=0)), \
                mock.patch.object(capture, "sample_clock",
                                  return_value={"offset": 0.0, "error": 0.0}), \
                mock.patch.object(capture, "host_clock", return_value=1.0), \
                mock.patch.object(capture.Stream, "start") as stream, \
                mock.patch.object(capture.Screenrecord, "start",
                                  return_value={"remote": capture.REMOTE}):
            code, out, err = run_main(
                capture, ["start", "--dir", self.dir, "--source", "screenrecord",
                          "--json"])
        self.assertEqual((code, err), (0, ""))
        data = json.loads(out)
        self.assertEqual(data["source"], "screenrecord")
        self.assertIsNone(data["screenstream"])
        with open(os.path.join(self.dir, capture.STATE)) as handle:
            state = json.load(handle)
        self.assertIsNone(state["screenstream"])
        self.assertIn("explicit --source screenrecord", state["why"])
        stream.assert_not_called()


if __name__ == "__main__":
    unittest.main()
