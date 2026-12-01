"""The two ways to record the screen, and what each says about frame times.

The stream is screenstream's own recording: `screenstream_client.run.Run` installs
the pinned APK, starts the capture app, opens the UI stream when asked, and pulls
an MP4 whose frame sidecar names every frame's device time. `capture` keeps the
run's directory and adopts the helper's `run.json` on each later command, so a
shell can write `start`, `event`, `tap` and `stop` as separate processes.

`screenrecord` is still here as an explicit rescue. It is never chosen by
`auto`: the device's own recorder writes a metadata track beside its video, and
that track is the only thing that comes out the same as a stream.
"""
import json
import os
import socket
import struct
import sys
import time

from . import app
from .app import STATUS
from .device import adb, device_shell
from .errors import SourceUnavailable
from .mp4 import boxes, container_pts, parse_metadata

RECORDING = "recording.mp4"
REMOTE = "/data/local/tmp/suite-capture.mp4"

#: The screenstream helper's artifact names, and the contract between the two
#: processes that make one capture. `run.json` is how `event`, `tap` and `stop`
#: find the run `start` began.
RUN_STATE = "run.json"
CAPTURE_STATE = "capture.json"
STREAM_RECORDING = "screen.mp4"
STREAM_TIMELINE = "screen.frames.csv"

STREAM_PORT = 7101
BASE_UUID = bytes.fromhex("6d42414e7563750073747265616d0001")


def device_status(serial=""):
    """The screenstream app's status file as a dict, or nothing when it is absent."""
    result = device_shell("cat %s" % STATUS, serial)
    if result.returncode != 0:
        return {}
    state = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition("=")
        if key.strip():
            state[key.strip()] = value.strip()
    return state


def stream_base(path):
    """The device time of the stream's track zero, from its init segment, or None.

    screenstream writes the device clock's reading for the first frame in a private
    `udta`/`uuid` box: a track's times count from that frame, so without this the
    file says how far apart its frames were but not when any of them happened.
    """
    with open(path, "rb") as handle:
        data = handle.read(1 << 16)
    for kind, pos, header, size in boxes(data, 0, len(data)):
        if kind != b"moov":
            continue
        for kind2, pos2, header2, size2 in boxes(data, pos + header, pos + size):
            if kind2 != b"udta":
                continue
            for kind3, pos3, header3, size3 in boxes(data, pos2 + header2,
                                                     pos2 + size2):
                body = pos3 + header3
                if kind3 != b"uuid" or size3 - header3 < 32:
                    continue
                if data[body:body + 16] != BASE_UUID:
                    continue
                if struct.unpack(">I", data[body + 16:body + 20])[0] != 1:
                    continue
                return struct.unpack(">Q", data[body + 24:body + 32])[0]
    return None


class Screenrecord:
    """The device's own screenrecord, whose metadata track times every frame."""

    name = "screenrecord"

    def start(self, args, serial):
        device_shell("rm -f %s" % REMOTE, serial)
        # A leftover recorder from a dead run would hold the display's capture slot
        # and would also be found by stop, so it is stopped before this one starts.
        device_shell("pkill -INT screenrecord", serial)
        option = ""
        if args.size:
            option += " --size %s" % args.size
        if args.bit_rate:
            option += " --bit-rate %s" % args.bit_rate
        # setsid + & so the recorder outlives this adb call: start and stop are
        # separate commands, and the suite does not hold a client open for a run.
        device_shell("setsid screenrecord --time-limit 0%s %s </dev/null >/dev/null "
                     "2>&1 &" % (option, REMOTE), serial)
        for _ in range(40):
            if device_shell("pidof screenrecord", serial).returncode == 0:
                return {"remote": REMOTE, "size": args.size or "native",
                        "bit_rate": args.bit_rate or "default"}
            time.sleep(0.05)
        raise SourceUnavailable("screenrecord did not start")

    def stop(self, args, state, serial):
        device_shell("pkill -INT screenrecord", serial)
        for _ in range(100):
            if device_shell("pidof screenrecord", serial).returncode != 0:
                break
            time.sleep(0.05)
        else:
            sys.exit("capture: screenrecord would not stop")
        recording = os.path.join(args.dir, RECORDING)
        pull = adb(["pull", state["remote"], os.path.abspath(recording)], serial)
        if pull.returncode != 0:
            sys.exit("capture: could not pull the recording: %s" % pull.stderr.strip())
        device_shell("rm -f %s" % state["remote"], serial)
        # The file screenrecord closes is used as it is. It already keeps `moov`
        # before `mdat`, so seeking it is a seek, and its metadata track carries the
        # per-frame times: remuxing it through ffmpeg would drop that track and make
        # the recording stop explaining itself.
        return recording, parse_metadata(recording), None


def run_class():
    """The helper's `Run` and `RunError`, imported only when a stream is wanted.

    It is a base dependency of this package, but keeping the import here means
    `capture --help`, the screenrecord rescue and the watcher still work in an
    environment where the client package was broken or half-installed.
    """
    try:
        from screenstream_client.run import Run, RunError
    except ImportError as missing:
        raise SourceUnavailable(
            "screenstream-client is not installed (%s); install "
            "adb-harness with its dependencies" % missing) from None
    return Run, RunError


def _adb_prefix():
    return os.environ.get("ADB", "adb")


def _capture_serial(directory):
    """The serial `start` wrote into capture.json, or None when it is absent."""
    try:
        with open(os.path.join(directory, CAPTURE_STATE)) as handle:
            return json.load(handle).get("serial") or None
    except (OSError, ValueError, AttributeError):
        return None


def _adopt(directory, serial=""):
    """The `Run` a previous `capture start` began, rehydrated from its run.json.

    `Run` is a context manager for one process; a capture is three commands in
    three processes. The helper's document already holds everything `mark`,
    `tap` and `stop` need, so adopting it is the smallest seam that keeps the
    lifecycle in the helper instead of copying it here. The private fields are
    the helper's own bookkeeping and the pin is exact (0.6.2).
    """
    # Private-field adoption is a pin constraint: screenstream#116 tracks a public resume API.
    path = os.path.join(directory, RUN_STATE)
    if not os.path.isfile(path):
        raise SourceUnavailable(
            "no screenstream run.json in %s (run start first)" % directory)
    try:
        with open(path) as handle:
            document = json.load(handle)
    except (OSError, ValueError) as failed:
        raise SourceUnavailable(
            "the screenstream run.json in %s is unreadable: %s"
            % (directory, failed)) from None
    if not isinstance(document, dict):
        raise SourceUnavailable(
            "the screenstream run.json in %s is not an object" % directory)
    serial = serial or document.get("serial") or _capture_serial(directory)
    Run, _ = run_class()
    run = Run(
        out=os.path.abspath(directory),
        serial=serial or None,
        apk=document.get("apk") or os.path.join(directory, "screenstream-app.apk"),
        version=document.get("version") or app.PINNED_VERSION,
        sha256=document.get("apk_sha256") or app.PINNED_SHA256,
        record=bool(document.get("record", True)),
        ui_record=bool(document.get("ui_record", False)),
        adb=_adb_prefix(),
    )
    run._run = document
    finished = document.get("state") not in ("starting", "running")
    run._started = not finished
    run._stopped = finished
    run._recording_started = (bool(document.get("record", True))
                              and document.get("recording_from_ns") is not None)
    run._ui_record_started = bool(document.get("ui_record", False))
    run._recording_from_ns = document.get("recording_from_ns")
    run._recorded_ms = document.get("duration_ms")
    run._touched_device = True
    run._digest = document.get("apk_sha256") or ""
    run._marks = list(document.get("marks") or [])
    run._gestures = list(document.get("gestures") or [])
    run._snapshots = list(document.get("snapshots") or [])
    run._snapshot_n = len(run._snapshots)
    run._errors = list(document.get("errors") or [])
    return run


def _ui_run(directory, serial=""):
    run = _adopt(directory, serial)
    if not run.run.get("ui_record"):
        raise SourceUnavailable(
            "the UI stream is off for this run; start it with --ui")
    if run.run.get("state") not in ("running", "starting"):
        raise SourceUnavailable(
            "the UI recording has stopped; run capture stop first")
    return run


def mark_event(directory, name, note="", serial=""):
    """One `ui_marker` call, returning the reply's unchanged `device_ns`."""
    run = _ui_run(directory, serial)
    return int(run.mark(name, note=note).device_ns)


def _action_dict(action):
    return {
        "method": action.method,
        "instruction": action.instruction,
        "result": action.result,
        "state": action.state,
        "device_ns": action.device_ns,
        "revision": action.revision,
        "steps": action.steps,
        "step": action.step,
        "why": action.why,
    }


def action(directory, operation, *, serial="", **values):
    """A UI gesture through the helper's typed wrappers, or a whole script."""
    run = _ui_run(directory, serial)
    if operation == "tap":
        if values.get("resource_id"):
            result = run.tap_id(values["resource_id"])
        elif values.get("text"):
            result = run.tap_text(values["text"])
        else:
            result = run.tap(values["x"], values["y"])
    elif operation == "swipe":
        result = run.swipe(values["x1"], values["y1"], values["x2"],
                           values["y2"], values.get("ms", 200))
    elif operation == "sequence":
        result = run.sequence(*values["instructions"])
    elif operation == "wait":
        result = run.sequence(values["instruction"])
    else:
        raise ValueError("unknown UI operation %r" % operation)
    return _action_dict(result)


def snapshot(directory, *, serial="", format="json"):
    """One UI snapshot, written into the run directory by the helper."""
    run = _ui_run(directory, serial)
    path = run.snapshot(format)
    return {"path": os.path.relpath(path, os.path.abspath(directory))}


class Stream:
    """screenstream's run helper, which is the only successful recording source.

    `start` installs the pinned APK (the release, unless `--apk` names a build),
    starts the app's recorder and optionally the UI recorder, and leaves the
    helper's `run.json` plus its artifacts in the capture directory. `stop`
    adopts that run, finalises and pulls the MP4, the frame sidecar and the UI
    files, restores the projection app-op and the accessibility settings, and
    hands `capture` the frame times.
    """

    name = "stream"

    def start(self, args, serial):
        try:
            pinned = app.pin(getattr(args, "apk", ""),
                             getattr(args, "apk_version", ""),
                             getattr(args, "apk_sha256", ""))
        except OSError as failed:
            raise SourceUnavailable(
                "could not prepare the screenstream APK: %s" % failed) from None
        ui = bool(getattr(args, "ui", False))
        Run, RunError = run_class()
        run = Run(
            out=os.path.abspath(args.dir),
            serial=serial or None,
            apk=pinned.path,
            version=pinned.version,
            sha256=pinned.sha256,
            record=True,
            ui_record=ui,
            adb=_adb_prefix(),
            timeout=getattr(args, "timeout", 20.0),
        )
        try:
            run.start()
        except RunError as failed:
            raise SourceUnavailable(str(failed)) from None
        except OSError as failed:
            raise SourceUnavailable("could not run adb: %s" % failed) from None
        requested = getattr(args, "source", "auto")
        return {
            "why": "screenstream %s stream (%s)"
                   % (pinned.version,
                      "auto" if requested == "auto" else "explicit --source stream"),
            "screenstream": {"version": pinned.version,
                             "sha256": pinned.sha256,
                             "apk": pinned.path,
                             "ui": ui},
            "recording_from_ns": run.recording_from_ns,
            # A private hand-off to `Session.start`: the live helper for
            # `mark`/`sequence`/`snapshot`. It must never reach capture.json.
            "_run": run,
        }

    def stop(self, args, state, serial):
        # In-process, the session already owns the live Run; a separate
        # `capture stop` process adopts it from run.json.
        run = getattr(args, "_stream_run", None) or _adopt(args.dir, serial)
        stop_error = ""
        try:
            # The helper restores the app-op and the accessibility settings even
            # when a pull fails; the run directory is the record of what it could
            # finalise.
            run.stop(raise_errors=False)
        except Exception as failed:  # noqa: BLE001 - a teardown path must return
            stop_error = str(failed)
        document = run.run
        errors = [str(message) for message in (document.get("errors") or [])]
        if stop_error and stop_error not in errors:
            errors.append(stop_error)

        recording = os.path.join(args.dir, STREAM_RECORDING)
        if not os.path.isfile(recording) or os.path.getsize(recording) == 0:
            raise SourceUnavailable(
                "screenstream left no %s in %s%s"
                % (STREAM_RECORDING, args.dir,
                   ": " + "; ".join(errors) if errors else ""))

        extra = {}
        meta = None
        timeline_path = os.path.join(args.dir, STREAM_TIMELINE)
        if os.path.isfile(timeline_path):
            try:
                from screenstream_client.timeline import read_timeline
                timeline = read_timeline(timeline_path)
            except (ImportError, OSError, ValueError) as failed:
                errors.append("the frame sidecar is unreadable: %s" % failed)
                timeline = None
            if timeline is not None and timeline.frames:
                meta = {"clock": "elapsed", "unit": 1e9,
                        "frames": [point.device_ns for point in timeline.frames]}
                if timeline.recording_from_ns is not None:
                    meta["base_ns"] = timeline.recording_from_ns
        if meta is None:
            # The app's MP4 carries the same private base in its init segment;
            # without the CSV this is the one remaining place to read it from.
            base = stream_base(recording)
            points = container_pts(recording) if base is not None else []
            if base is not None and points:
                meta = {"clock": "elapsed", "unit": 1e9,
                        "frames": [base + int(round(point * 1e9))
                                   for point in points],
                        "base_ns": base}
                errors.append(
                    "the app's frame sidecar was missing; frame times came from "
                    "the init segment")
        if meta is None:
            extra["sync_why"] = ("screenstream left no frame sidecar and its "
                                 "init segment carried no device time")
        extra["degraded"] = bool(errors) or meta is None
        if errors:
            extra["why"] = "%s; %s" % (state.get("why") or "screenstream", "; ".join(errors))
        return recording, meta, extra


STRATEGIES = {"screenrecord": Screenrecord, "stream": Stream}


def cmd_read(args):
    """The legacy raw-frame subscriber: kept so an old invocation still works.

    The 0.6.2 app records on the device and `stop` pulls the file, so `start`
    does not run this. It still writes what a local raw stream sends to
    `recording.mp4` for a caller that runs it by hand.
    """
    deadline = time.monotonic() + 5
    while True:
        try:
            link = socket.create_connection((args.host, args.port), timeout=5)
            break
        except OSError:
            if time.monotonic() > deadline:
                return 1
            time.sleep(0.2)
    os.makedirs(args.dir, exist_ok=True)
    with link, open(os.path.join(args.dir, RECORDING), "wb") as out:
        link.settimeout(1.0)
        while True:
            try:
                chunk = link.recv(1 << 16)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            out.write(chunk)
    return 0
