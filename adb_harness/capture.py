#!/usr/bin/env python3
"""A screen recording of a run, and the moments in it.

The suite records the device's screen once, from the first check to the last, and
writes an event next to every moment worth finding later: a check starting, a
key typed, a frame asked for. Nothing is extracted while the tests run. This
script is the recording, the events, and the "extract that frame now" part.

    capture start --dir out/capture
    capture event session:typed
    capture stop
    capture frames --event session:typed --out out/frames
    capture frames --at 12.5,40 --out out/frames
    capture show

A test suite can skip the shell and keep the recording in process:

    from adb_harness import capture

    with capture.Session(dir="out/capture", serial=serial, ui=True) as run:
        run.event("check:diag")       # one append; one control call with ui=True
        run.mark("check:login")       # one control call, in the helper's run too
        run.sequence("tap-text Continue", "wait-change 5000")
        run.snapshot("json")
        frames = run.stop()           # Recording(video, sidecar, events)
        frame = frames.frame_for("check:login")

`Session.event` appends a line (`Session(ui=True)` also makes one `ui_marker`
control call); `Session.stop` stops the recorder, maps the events to frames,
writes the sidecar, and raises `CaptureFailed` when a step fails rather than
exiting the process. ffmpeg is only needed to extract frames with `capture
frames`, not to record or map them.

screenstream is the recording, and the UI stream is beside it
------------------------------------------------------------
The recording is screenstream's own run: `start` installs the pinned APK,
starts its recorder (and, with `--ui`, its accessibility recorder), and `stop`
finalises and pulls the MP4 and its frame sidecar. Every frame has a device time
from the app's sidecar, so an event marked with `--ui` is the control reply's
`device_ns` itself - one clock, no host/device fit.

There is one success path. `--source auto` (the default) and `--source stream`
both mean "the stream"; when the app cannot start, `start` exits non-zero with
`stream-unavailable` instead of leaving a screenrecord file that looks the same.
`--source screenrecord` remains an explicit rescue for a break-glass run, and
the sidecar records `source`, `why` and the screenstream version/SHA (null for a
rescue) so a later reader can tell the two apart.

The rescue is the device's own screenrecord, timed by its Winscope metadata
track - the same clock, a different place to read it from. Everything after
`stop` is the same for both: a frame time in device nanoseconds per frame, then
the last frame at or before each event.

Why the mapping is exact, and not "the video starts when I pressed start"
-----------------------------------------------------------------------
Both sources time every frame on the device's elapsed-realtime clock: the same
clock `/proc/uptime` reports, so a moment logged on the device and a frame in the
video are comparable numbers rather than two clocks to be eyeballed at each other.
`screenrecord` writes those times into a metadata track beside the video (
`writeWinscopeMetadata` in frameworks/av's screenrecord.cpp: a magic string, the
frame count, and one 64-bit timestamp per frame), while screenstream writes one
`device_ns` per frame into `screen.frames.csv`, and this script reads it. If
that sidecar is missing, the stream's init segment still carries the reading for
the track's zero and the container's pts say the rest. Either way this script ends
up with one timestamp per frame.

It pairs those with the container's own pts, so an event becomes a frame index:
the last frame presented at or before the event. An event therefore maps to the
picture that was on screen at that moment, which is what a screenshot means. No
frame rate is assumed; both sources record a frame only when the screen changes,
and gaps in time are gaps in the list.

The one number that is not from the video is the offset between the device's
clock and this machine's: the suite logs `event` on this side, the frames are
timed on that side. It is sampled twice, half a round trip each way, and the
spread between the samples is reported as the accuracy of the mapping. A round
trip is tens of milliseconds; a frame is 33 ms at 30 fps, and the sidecar says
which of the two dominated. An event that already carries a device time
(`--data device_ns=...`, as the pixel watch's do) skips the offset altogether:
its frame is on the recording's own clock, and `timed: device` says so.

Where the device predates the metadata track (Android 12 and older screenrecord),
`stop` falls back to the offset from the recording's own start and says so; the
mapping is then only as good as that assumption, and `accuracy` names it.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field

from . import __version__
from .device import adb, device_shell, host_clock, sample_clock  # noqa: F401
from .errors import CaptureFailed, NoAdb, NotConnected, SourceUnavailable  # noqa: F401
from .mp4 import MAGIC_V1, MAGIC_V2, boxes, container_pts, parse_metadata  # noqa: F401
from .output import EXIT_FAILURE, EXIT_PREREQUISITE, EXIT_USAGE, emit
from .sources import (BASE_UUID, REMOTE, RUN_STATE, STRATEGIES, RECORDING,  # noqa: F401
                      STREAM_PORT, Screenrecord, Stream, action as ui_action,
                      cmd_read, mark_event, snapshot as ui_snapshot, stream_base)

STATE = "capture.json"
EVENTS = "events.jsonl"
SIDECAR = "recording.json"
SCHEMA_START = "capture-start"
SCHEMA_RECORDING = "capture-recording"
SCHEMA_ACTION = "capture-action"
SCHEMA_EVENT = "capture-event"
SCHEMA_STOP = "capture-stop"
VERSION = "capture %s" % __version__


def wants_json(args):
    """Only a parsed `--json`, not any truthy attribute a test's Mock carries."""
    return getattr(args, "json", False) is True


def quiet(args):
    return getattr(args, "quiet", False) is True


def fail(args, schema, reason, message, code):
    if wants_json(args):
        emit(schema, ok=False, reason=reason, detail=message)
    else:
        print(message, file=sys.stderr)
    return code


def load_state(directory):
    path = os.path.join(directory, STATE)
    if not os.path.isfile(path):
        raise CaptureFailed("no recording in %s (run start first)" % directory)
    with open(path) as handle:
        return json.load(handle)


def save_state(directory, state):
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, STATE), "w") as handle:
        json.dump(state, handle, indent=2)


def append_event(directory, name, data=None):
    """One event line. A file append and nothing else: no process, no adb."""
    record = {"name": name, "host": host_clock()}
    if data:
        record["data"] = {str(key): str(value) for key, value in data.items()}
    with open(os.path.join(directory, EVENTS), "a") as handle:
        handle.write(json.dumps(record) + "\n")
    return record


def record_event(directory, name, data=None, serial="", ui=None):
    """Append one event, anchored to the device clock when the UI stream is on.

    Without `--ui` this stays one append. With it, one `ui_marker` control call
    returns the device's `device_ns`, which goes into the event's `data` so
    `stop` maps it without a host/device fit. A failed marker is not allowed to
    break the run: the event still gets its host time and the host/device
    fit is the fallback.
    """
    data = dict(data or {})
    if ui is None:
        try:
            state = load_state(directory)
        except CaptureFailed:
            state = {}
        ui = bool((state.get("screenstream") or {}).get("ui"))
    if ui and not data.get("device_ns"):
        try:
            data["device_ns"] = str(mark_event(directory, name, serial=serial))
        except (SourceUnavailable, RuntimeError, OSError, ValueError):
            # One control call that did not answer: the host time is still a
            # moment, and the sidecar will say it was timed that way.
            pass
    return append_event(directory, name, data)


@dataclass(frozen=True)
class Recording:
    """What `Session.stop` produced.

    `video` and `sidecar` are paths; `events` are the mapped event objects (the
    sidecar's `events`), and `data` is the sidecar as a dict. `frame_for(name)`
    is the first mapped event of that name, or None when nothing of that name was
    marked (or it could not be mapped).
    """

    video: str
    sidecar: str
    events: tuple = ()
    data: dict = field(default_factory=dict)

    def frame_for(self, name):
        """The first mapped event called `name`, or None."""
        for event in self.events:
            if event.get("name") == name and "frame" in event:
                return event
        return None

    def frames_for(self, name):
        """Every mapped event called `name`; a repeated name keeps every moment."""
        return tuple(event for event in self.events
                     if event.get("name") == name and "frame" in event)

    def frame(self, name, out=""):
        """Extracts the picture at the first event called `name`.

        The sidecar maps the event to `video_s`; ffmpeg seeks just before it and
        writes one frame. `out` names the PNG, defaulting to
        `<sidecar dir>/frames/<video_s>s-<slug>.png`. Needs ffmpeg, and raises
        `CaptureFailed` when the name is not mapped or ffmpeg cannot write it.
        """
        event = self.frame_for(name)
        if event is None or "video_s" not in event:
            raise CaptureFailed("no mapped event named %r" % name)
        if shutil.which("ffmpeg") is None:
            raise CaptureFailed("ffmpeg is not in PATH; it extracts the frame")
        if not out:
            slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(name)).strip("-")
            out = os.path.join(os.path.dirname(self.sidecar), "frames",
                               "%07.3fs-%s.png" % (event["video_s"], slug))
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        result = subprocess.run(frame_command(self.video, event["video_s"], out),
                                capture_output=True, text=True)
        if result.returncode != 0:
            raise CaptureFailed("ffmpeg failed at %.3fs: %s"
                                % (event["video_s"], result.stderr.strip()))
        return out


class Session:
    """One recording, owned from start to stop.

    `Session(dir=..., serial=...)` records the named device; the serial is what
    makes a machine with two attached devices unambiguous. Use it as a context
    manager and it stops itself, or call `stop()` for the `Recording`:

        with capture.Session(dir="out/capture", serial="127.0.0.1:38109") as run:
            run.event("check:diag")
            frames = run.stop()
            frame = frames.frame_for("check:diag")

    The library path never prints. `on_note` receives the progress lines the
    commands print (why the stream was chosen, a container/metadata frame-count
    mismatch); with no callback they are dropped.
    """

    def __init__(self, dir="out/capture", serial="", *, source="auto", size="",
                 bit_rate="6M", apk="", apk_version="", apk_sha256="", ui=False,
                 timeout=20.0, on_note=None):
        self.dir = dir
        self.serial = serial
        self.source = source
        self.size = size
        self.bit_rate = bit_rate
        self.apk = apk
        self.apk_version = apk_version
        self.apk_sha256 = apk_sha256
        self.ui = ui
        self.timeout = timeout
        self.on_note = on_note
        self.state = {}
        self._started = False
        self._stream_run = None
        self._recording = None

    def _note(self, message):
        if self.on_note is not None:
            self.on_note(message)

    @staticmethod
    def _require_adb():
        if shutil.which(os.environ.get("ADB", "adb")) is None:
            raise NoAdb("adb is not in PATH")

    def start(self):
        """Starts the recording and writes the state and the start event.

        `source=auto` and `source=stream` both require screenstream and raise
        `SourceUnavailable` when it cannot start; there is no silent fallback.
        `source=screenrecord` is the explicit rescue.
        """
        if self._started:
            raise CaptureFailed("this session is already recording")
        self._require_adb()
        requested = self.source
        if requested in ("auto", "stream"):
            chosen = "stream"
        elif requested == "screenrecord":
            chosen = "screenrecord"
        else:
            raise CaptureFailed("unknown source %r" % requested)
        if chosen == "screenrecord" and self.ui:
            raise CaptureFailed("--ui needs the screenstream source; screenrecord "
                                "is a rescue without the UI stream")
        os.makedirs(self.dir, exist_ok=True)
        self.serial = self.serial or os.environ.get("ANDROID_SERIAL", "")
        if adb(["get-state"], self.serial).returncode != 0:
            raise NotConnected("no device (set ANDROID_SERIAL or --serial)")
        clock = sample_clock(self.serial)
        if clock is None:
            raise CaptureFailed("could not read the device clock")
        if chosen == "stream":
            try:
                extra = Stream().start(self, self.serial)
            except SourceUnavailable as why:
                raise SourceUnavailable(
                    "%s; the screenstream stream is the only success path "
                    "(pass --source screenrecord for a rescue)" % why) from None
            # The started Run is the in-process handle for `mark`, `sequence`
            # and `snapshot`; it is not part of capture.json.
            self._stream_run = extra.pop("_run", None)
        else:
            try:
                extra = Screenrecord().start(self, self.serial)
            except SourceUnavailable as why:
                raise SourceUnavailable(str(why)) from None
            extra = dict(extra)
            extra["why"] = ("explicit --source screenrecord rescue; "
                            "screenstream was not used")
            extra["screenstream"] = None
        self.source = chosen
        state = {"source": chosen, "requested": requested, "serial": self.serial,
                 "started": time.time(), "host_clock": host_clock(),
                 "clock": [clock],
                 "why": extra.pop("why", None),
                 "degraded": bool(extra.pop("degraded", False)),
                 "screenstream": extra.pop("screenstream", None)}
        state.update(extra)
        save_state(self.dir, state)
        start_event = {}
        if state.get("recording_from_ns") is not None:
            # The app's own recording zero: the start event is on the same clock
            # as the frames, so it needs no host/device offset either.
            start_event["device_ns"] = state["recording_from_ns"]
        start_line = {"name": "record:start", "host": host_clock()}
        if start_event:
            start_line["data"] = {key: str(value)
                                  for key, value in start_event.items()}
        with open(os.path.join(self.dir, EVENTS), "w") as handle:
            handle.write(json.dumps(start_line) + "\n")
        self.state = state
        self._started = True
        return self

    def event(self, name, data=None):
        """Marks a moment.

        Without `--ui` this is a file append only: no process and no adb call.
        With it, one control call reads the device clock so the event does not
        need the host/device fit.
        """
        if self._recording is not None:
            raise CaptureFailed("this session has already stopped")
        if not self._started and not os.path.isfile(
                os.path.join(self.dir, STATE)):
            raise CaptureFailed("no recording in %s (run start first)" % self.dir)
        ui = (self.state.get("screenstream") or {}).get("ui") if self.state else None
        record_event(self.dir, name, data, serial=self.serial, ui=ui)
        return self

    def mark(self, name, note=""):
        """Puts `name` on the recording's clock, in the helper's run too.

        The helper's `ui_marker` call returns the device time; the mark goes
        into its `run.json`, and an event with that same `device_ns` is written
        for `Recording.frame_for(name)`. This is the in-process counterpart of
        `capture event` with the UI stream on: one control call, no second
        host/device fit.
        """
        run = self._require_ui()
        try:
            mark = run.mark(name, note=note)
        except Exception as failed:  # noqa: BLE001 - the helper's reason is the answer
            raise CaptureFailed(str(failed)) from None
        data = {"device_ns": str(mark.device_ns)}
        if note:
            data["note"] = note
        # The mark already made the control call; the event must not make one.
        append_event(self.dir, name, data)
        return mark

    def sequence(self, *instructions):
        """Runs one UI script (selectors, waits, taps) in this recording."""
        run = self._require_ui()
        try:
            return run.sequence(*instructions)
        except Exception as failed:  # noqa: BLE001
            raise CaptureFailed(str(failed)) from None

    def snapshot(self, format="json"):
        """Writes one UI snapshot into the run directory and returns its path."""
        run = self._require_ui()
        try:
            return run.snapshot(format)
        except Exception as failed:  # noqa: BLE001
            raise CaptureFailed(str(failed)) from None

    def _require_ui(self):
        if self._stream_run is None:
            raise CaptureFailed(
                "this session has no live screenstream run; start it with "
                "ui=True, or use the capture tap/sequence/snapshot commands")
        if not (self.state.get("screenstream") or {}).get("ui"):
            raise CaptureFailed("the UI stream is off for this recording; "
                                "start it with ui=True")
        return self._stream_run

    def stop(self, serial=None):
        """Stops, pulls, maps, writes the sidecar, and returns the `Recording`."""
        if self._recording is not None:
            return self._recording
        self._require_adb()
        state = dict(self.state) if self.state else load_state(self.dir)
        serial = serial or self.serial or state.get("serial", "")
        stop_sampled = sample_clock(serial)
        name = state.get("source", "screenrecord")
        strategy = STRATEGIES.get(name, Screenrecord)()
        try:
            recording, meta, extra = strategy.stop(self, state, serial)
        except SystemExit as stopped:
            message = stopped.code if isinstance(stopped.code, str) else "capture failed"
            raise CaptureFailed(message) from None
        except SourceUnavailable as why:
            raise CaptureFailed(str(why)) from None
        if extra:
            state.update(extra)
        sidecar = self._finish(recording, state, meta, stop_sampled)
        self._recording = Recording(
            video=recording,
            sidecar=os.path.join(self.dir, SIDECAR),
            events=tuple(sidecar.get("events") or ()),
            data=sidecar)
        return self._recording

    def _finish(self, recording, state, meta, stop_sampled):
        """The sidecar both strategies end with: frame times, then the events on them."""
        pts = container_pts(recording)
        duration = pts[-1] - pts[0] if len(pts) > 1 else 0.0
        if meta and len(meta["frames"]) > 1:
            # The frame times span the recording even when ffprobe is absent;
            # a container that reports a longer span keeps that.
            duration = max(duration,
                           (meta["frames"][-1] - meta["frames"][0]) / meta["unit"])
        sidecar = {"recording": os.path.basename(recording),
                   "source": state.get("source", "screenrecord"),
                   "degraded": bool(state.get("degraded", False)),
                   "screenstream": state.get("screenstream"),
                   "size": os.path.getsize(recording),
                   "duration": duration,
                   "events": [], "frames": []}
        if state.get("why"):
            sidecar["why"] = state["why"]
        if state.get("clock") and stop_sampled:
            state["clock"].append(stop_sampled)
        if meta is None:
            sidecar["sync"] = {"clock": "none", "accuracy_ms": None,
                               "why": state.get("sync_why")
                                      or "this recording has no per-frame times"}
        else:
            sidecar["frames"] = meta["frames"]
            sidecar["sync"] = {"clock": meta["clock"], "unit_ns": int(meta["unit"]),
                               "frame_count": len(meta["frames"]),
                               "epoch_offset_ns": meta.get("epoch_offset_ns")}
            if meta.get("base_ns") is not None:
                # A stream's frames are its own pts plus this base, so the file that
                # produced them is in the sidecar too: the mapping explains itself.
                sidecar["sync"]["base_ns"] = meta["base_ns"]
            clocks = state.get("clock") or []
            if clocks:
                offsets = [sample["offset"] for sample in clocks]
                errors = [sample["error"] for sample in clocks]
                sidecar["sync"]["offset"] = sum(offsets) / len(offsets)
                sidecar["sync"]["offset_samples"] = len(offsets)
                # The spread of the samples is the honest error of the offset; half a
                # round trip is the floor. A frame at 30 fps is 33 ms, so this says
                # whether the mapping is frame accurate or only approximate.
                sidecar["sync"]["offset_spread_ms"] = 1000.0 * (
                    max(offsets) - min(offsets)) / 2.0
                sidecar["sync"]["round_trip_ms"] = 1000.0 * sum(errors) / len(errors)
            if pts and len(pts) != len(meta["frames"]):
                # A count that differs means an index would point at the wrong
                # picture; the timestamps are still good for --at.
                self._note("capture: %d frames in the container, %d in the metadata: "
                           "events keep their frame index, and --at still works"
                           % (len(pts), len(meta["frames"])))
        sidecar["events"] = map_events(self.dir, sidecar)
        with open(os.path.join(self.dir, SIDECAR), "w") as handle:
            json.dump(sidecar, handle, indent=2)
        return sidecar

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        if self._recording is not None:
            return False
        if exc_type is None:
            self.stop()
        else:
            # Do not leave a recorder behind, but keep the exception that was
            # already travelling to the caller.
            try:
                self.stop()
            except Exception:
                pass
        return False


def cmd_start(args):
    if getattr(args, "ui", False) and getattr(args, "source", "auto") == "screenrecord":
        return fail(args, SCHEMA_START, "ui-needs-stream",
                    "capture: --ui needs the screenstream source; --source "
                    "screenrecord is a rescue without the UI stream", EXIT_USAGE)
    session = Session(dir=args.dir, serial=getattr(args, "serial", ""),
                      source=getattr(args, "source", "auto"),
                      size=getattr(args, "size", ""),
                      bit_rate=getattr(args, "bit_rate", "6M"),
                      apk=getattr(args, "apk", ""),
                      apk_version=getattr(args, "apk_version", ""),
                      apk_sha256=getattr(args, "apk_sha256", ""),
                      ui=bool(getattr(args, "ui", False)),
                      on_note=None if (wants_json(args) or quiet(args)) else print)
    try:
        session.start()
    except NoAdb as why:
        return fail(args, SCHEMA_START, "no-adb", "capture: %s" % why,
                    EXIT_PREREQUISITE)
    except NotConnected as why:
        return fail(args, SCHEMA_START, "no-device", "capture: %s" % why,
                    EXIT_FAILURE)
    except SourceUnavailable as why:
        reason = ("stream-unavailable"
                  if getattr(args, "source", "auto") != "screenrecord"
                  else "source-unavailable")
        return fail(args, SCHEMA_START, reason, "capture: %s" % why,
                    EXIT_FAILURE)
    except CaptureFailed as why:
        return fail(args, SCHEMA_START, "record-failed", "capture: %s" % why,
                    EXIT_FAILURE)
    if wants_json(args):
        # `version` stays the JSON shape's version; the app's own version and
        # SHA go in `screenstream`, the same block the sidecar carries.
        emit(SCHEMA_START, recording=True, source=session.source, dir=args.dir,
             serial=session.serial,
             screenstream=session.state.get("screenstream"))
    else:
        print("capture: %s recording, events in %s"
              % (session.source, os.path.join(args.dir, EVENTS)))
    return 0


def event_device_ns(record):
    """The marker time in an event record as an int, or None when it has none."""
    raw = (record.get("data") or {}).get("device_ns")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return raw


def cmd_event(args):
    directory = args.dir
    name = args.name
    if not os.path.isdir(directory) or not os.path.isfile(
            os.path.join(directory, STATE)):
        # Before start this is a no-op; --json still gets one object so a
        # scripted caller can see that nothing was written.
        if wants_json(args):
            emit(SCHEMA_EVENT, ok=True, recorded=False, name=name,
                 device_ns=None, events=None)
        return 0
    data = {}
    for pair in args.data or []:
        key, _, value = pair.partition("=")
        data[key.strip()] = value.strip()
    record = record_event(directory, name, data,
                          serial=getattr(args, "serial", ""))
    if wants_json(args):
        emit(SCHEMA_EVENT, ok=True, recorded=True, name=name,
             device_ns=event_device_ns(record),
             events=os.path.join(directory, EVENTS),
             host=record.get("host"))
    return 0


def ui_fail(args, reason, message):
    return fail(args, SCHEMA_ACTION, reason, message, EXIT_USAGE)


def run_action(args, operation, **values):
    directory = args.dir
    if not os.path.isfile(os.path.join(directory, RUN_STATE)):
        return fail(args, SCHEMA_ACTION, "no-recording",
                    "capture: no screenstream run in %s (run start --ui first)"
                    % directory, EXIT_FAILURE)
    try:
        result = ui_action(directory, operation,
                           serial=getattr(args, "serial", ""), **values)
    except (SourceUnavailable, RuntimeError, OSError, ValueError) as why:
        return fail(args, SCHEMA_ACTION, "action-failed", "capture: %s" % why,
                    EXIT_FAILURE)
    if wants_json(args):
        emit(SCHEMA_ACTION, ok=True, **result)
    else:
        print("capture: %s %s%s"
              % (result.get("method"), result.get("instruction"),
                 "  device_ns %s" % result["device_ns"]
                 if result.get("device_ns") is not None else ""))
    return 0


def cmd_tap(args):
    point = list(getattr(args, "point", []) or [])
    resource_id = getattr(args, "resource_id", "")
    text = getattr(args, "text", "")
    if resource_id and text:
        return ui_fail(args, "usage", "capture: tap wants --id or --text, not both")
    if resource_id or text:
        if point:
            return ui_fail(args, "usage",
                           "capture: tap takes X Y or a selector, not both")
        return run_action(args, "tap",
                          **({"resource_id": resource_id} if resource_id
                             else {"text": text}))
    if len(point) != 2:
        return ui_fail(args, "usage", "capture: tap wants X Y, --id ID or --text TEXT")
    return run_action(args, "tap", x=point[0], y=point[1])


def cmd_swipe(args):
    points = list(getattr(args, "points", []) or [])
    if len(points) != 4:
        return ui_fail(args, "usage", "capture: swipe wants X1 Y1 X2 Y2")
    return run_action(args, "swipe", x1=points[0], y1=points[1],
                      x2=points[2], y2=points[3], ms=args.ms)


def cmd_sequence(args):
    instructions = [item for item in (getattr(args, "instructions", []) or [])
                    if item.strip()]
    if not instructions:
        return ui_fail(args, "usage", "capture: sequence wants at least one instruction")
    return run_action(args, "sequence", instructions=instructions)


def wait_instruction(args):
    """The capture app's wait grammar, built from the verb's flags."""
    milliseconds = getattr(args, "ms", 0) or 0
    text = getattr(args, "text", "")
    resource_id = getattr(args, "resource_id", "")
    change = getattr(args, "change", False)
    quiet = getattr(args, "quiet", False)
    gone = getattr(args, "gone", False)
    if change or quiet:
        if text or resource_id or gone or (change and quiet):
            return None
        if change:
            return "wait-change" + (" %d" % milliseconds if milliseconds else "")
        return "wait-quiet %d" % (milliseconds or 500)
    if bool(text) == bool(resource_id):
        return None
    selector = ("id=%s" % resource_id) if resource_id else ("text=%s" % text)
    if '"' in selector or ";" in selector:
        return None
    verb = "wait-gone" if gone else "wait"
    return '%s "%s"%s' % (verb, selector,
                          " %d" % milliseconds if milliseconds else "")


def cmd_wait(args):
    instruction = wait_instruction(args)
    if instruction is None:
        return ui_fail(
            args, "usage",
            "capture: wait wants --text/--id and optional --ms/--gone, or "
            "--change, or --quiet --ms")
    return run_action(args, "wait", instruction=instruction)


def cmd_snapshot(args):
    directory = args.dir
    if not os.path.isfile(os.path.join(directory, RUN_STATE)):
        return fail(args, SCHEMA_ACTION, "no-recording",
                    "capture: no screenstream run in %s (run start --ui first)"
                    % directory, EXIT_FAILURE)
    try:
        result = ui_snapshot(directory, serial=getattr(args, "serial", ""),
                             format=args.format)
    except (SourceUnavailable, RuntimeError, OSError, ValueError) as why:
        return fail(args, SCHEMA_ACTION, "action-failed", "capture: %s" % why,
                    EXIT_FAILURE)
    if wants_json(args):
        emit(SCHEMA_ACTION, ok=True, method="ui", result=0,
             path=result["path"])
    else:
        print("capture: snapshot %s" % result["path"])
    return 0


def cmd_stop(args):
    session = Session(dir=args.dir, serial=getattr(args, "serial", ""),
                      on_note=None if wants_json(args) else print)
    try:
        recording = session.stop()
    except NoAdb as why:
        return fail(args, SCHEMA_STOP, "no-adb", "capture: %s" % why,
                    EXIT_PREREQUISITE)
    except CaptureFailed as why:
        return fail(args, SCHEMA_STOP, "stop-failed", "capture: %s" % why,
                    EXIT_FAILURE)
    sidecar = recording.data
    if wants_json(args):
        events = sidecar.get("events") or []
        emit(SCHEMA_STOP, ok=True, dir=args.dir,
             source=sidecar.get("source"),
             recording=sidecar.get("recording"),
             size=sidecar.get("size"),
             duration=sidecar.get("duration"),
             frames=len(sidecar.get("frames") or ()),
             events=len(events),
             mapped_events=sum(1 for event in events if "frame" in event),
             degraded=bool(sidecar.get("degraded")),
             why=sidecar.get("why"),
             sync=sidecar.get("sync"))
    else:
        print_summary(args.dir, sidecar)
    return 0


def finish(args, state, recording, meta, stop_sampled, extra=None):
    """Kept for callers of the old internal helper; the CLI uses `Session`."""
    session = Session(dir=args.dir, on_note=print)
    if extra:
        state.update(extra)
    sidecar = session._finish(recording, state, meta, stop_sampled)
    print_summary(args.dir, sidecar)
    return 0


def map_events(directory, sidecar):
    frames = sidecar.get("frames") or []
    sync = sidecar.get("sync") or {}
    reference = sidecar.get("recording") or RECORDING
    pts = container_pts(os.path.join(directory, reference))
    out = []
    path = os.path.join(directory, EVENTS)
    if not os.path.isfile(path):
        return out
    with open(path, errors="replace") as handle:
        lines = handle.read().splitlines()
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        mapped = {"name": event.get("name"), "host": event.get("host")}
        data = event.get("data") or {}
        if data:
            mapped["data"] = data
        device_ns = None
        from_host = False
        if data.get("device_ns"):
            # A moment the device timed itself is already on the clock the frames
            # are timed by, so it needs no offset and is not made worse by one.
            # The pixel watch is this case: it passes on a frame of the screen it
            # took, which the recording has its own timestamp for.
            try:
                device_ns = float(data["device_ns"])
            except (TypeError, ValueError):
                device_ns = None
        if device_ns is None and frames and "offset" in sync:
            device_ns = (event["host"] + sync["offset"]) * 1e9
            from_host = True
        if frames and device_ns is not None:
            mapped["timed"] = "host" if from_host else "device"
            at = 0
            for index, stamp in enumerate(frames):
                if stamp <= device_ns:
                    at = index
                else:
                    break
            mapped["frame"] = at
            # How long before the event that frame had appeared. A still screen
            # produces no new frames, so this is often seconds and is not an
            # error: that frame was what was on screen. Negative means the event
            # came before anything had been drawn, which only the start event of
            # a run does.
            mapped["since_frame_ms"] = round((device_ns - frames[at]) / 1e6, 1)
            if device_ns < frames[0]:
                mapped["before_video"] = True
            if at < len(pts):
                mapped["video_s"] = round(pts[at], 3)
            elif pts:
                # The container lists fewer frames than the metadata does: the
                # last time it knows is extended by the gap the metadata reports.
                mapped["video_s"] = round(pts[-1] + (device_ns - frames[-1]) / 1e9, 3)
            # With no container times at all (no ffprobe, or a file it cannot
            # read) there is no presentation time to report, and the frame index
            # and the time since that frame are still the answer.
        out.append(mapped)
    return out


def print_summary(directory, sidecar):
    sync = sidecar.get("sync") or {}
    frames = sidecar.get("frames") or []
    events = sidecar.get("events") or []
    print("capture: %s  %.1f s  %.1f MB  %d frame(s)"
          % (sidecar["recording"], sidecar["duration"],
             sidecar["size"] / 1e6, len(frames)))
    source = sidecar.get("source") or "screenrecord"
    stream = sidecar.get("screenstream") or {}
    if stream:
        print("capture: source %s (screenstream %s, sha256 %s%s)"
              % (source, stream.get("version"), stream.get("sha256"),
                 ", UI on" if stream.get("ui") else ""))
    else:
        print("capture: source %s (no screenstream)" % source)
    if sidecar.get("degraded"):
        print("capture: degraded: %s"
              % (sidecar.get("why") or "no reason recorded"))
    elif sidecar.get("why"):
        print("capture: %s" % sidecar["why"])
    if sync.get("clock") == "none":
        print("capture: no per-frame timestamps: events are not mapped")
        return
    period = 0.0
    if len(frames) > 1:
        gaps = sorted((b - a) / sync["unit_ns"] for a, b in zip(frames, frames[1:]))
        period = gaps[len(gaps) // 2]
    print("capture: clock %s%s, events mapped %d/%d, typical frame %.0f ms, "
          "clock offset error %.0f ms (%.1f ms round trip)"
          % (sync["clock"], " (per-frame)" if frames else "",
             sum(1 for e in events if "frame" in e), len(events), period * 1000,
             sync.get("offset_spread_ms") or 0.0, sync.get("round_trip_ms") or 0.0))


def cmd_show(args):
    directory = args.dir
    sidecar_path = os.path.join(directory, SIDECAR)
    if not os.path.isfile(sidecar_path):
        return fail(args, SCHEMA_RECORDING, "no-recording",
                    "capture: no recording.json in %s (run stop first)" % directory,
                    EXIT_FAILURE)
    with open(sidecar_path) as handle:
        sidecar = json.load(handle)
    if wants_json(args):
        # The sidecar as it stands, so `capture frames --sidecar` accepts this
        # written back to a file: one format, with the schema added to it.
        emit(SCHEMA_RECORDING, **sidecar)
        return 0
    print_summary(directory, sidecar)
    for event in sidecar.get("events") or []:
        if "frame" not in event:
            print("  %-40s (not mapped)" % event["name"])
            continue
        print("  %-40s frame %4d  at %7.3fs  %6.0f ms after that frame"
              % (event["name"], event["frame"], event["video_s"],
                 event["since_frame_ms"]))
    return 0


def frame_command(recording, video_s, out):
    # Seek just before the frame's own pts: ffmpeg seeks to a keyframe and decodes
    # forward, and `-frames:v 1` then hands over the first frame at or after the
    # seek, which is the frame that was on screen.
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-ss", "%.6f" % max(0.0, video_s - 0.001), "-i", recording,
            "-map", "0:v:0", "-frames:v", "1", out]


def cmd_frames(args):
    if shutil.which("ffmpeg") is None:
        print("capture: ffmpeg is not in PATH", file=sys.stderr)
        return EXIT_PREREQUISITE
    directory = args.dir
    sidecar_path = args.sidecar or os.path.join(directory, SIDECAR)
    if not os.path.isfile(sidecar_path):
        print("capture: no recording.json; run stop first", file=sys.stderr)
        return EXIT_FAILURE
    with open(sidecar_path) as handle:
        sidecar = json.load(handle)
    recording = args.recording or os.path.join(directory, sidecar["recording"])
    if not os.path.isfile(recording):
        print("capture: no recording at %s" % recording, file=sys.stderr)
        return EXIT_FAILURE
    events = sidecar.get("events") or []
    wanted = [name.strip() for name in (args.event or "").split(",") if name.strip()]
    missing = [name for name in wanted
               if not any(e["name"] == name and "video_s" in e for e in events)]
    if missing:
        print("capture: no mapped event named: " + ", ".join(missing), file=sys.stderr)
        return EXIT_USAGE
    picks = []
    if args.all:
        picks = [e for e in events if "video_s" in e]
    for name in wanted:
        # A repeated name (a check that marks its own start and end with the same
        # name) gives every moment, not one of them.
        picks.extend([e for e in events if e["name"] == name and "video_s" in e])
    for value in (args.at or "").split(","):
        value = value.strip()
        if value:
            try:
                picks.append({"name": "at-%s" % value, "video_s": float(value)})
            except ValueError:
                print("capture: --at wants seconds, not %r" % value, file=sys.stderr)
                return EXIT_USAGE
    if not picks:
        print("capture: say what to extract: --event NAME, --at SECONDS, or --all",
              file=sys.stderr)
        return EXIT_USAGE
    os.makedirs(args.out, exist_ok=True)
    for pick in picks:
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", pick["name"]).strip("-")
        out = os.path.join(args.out, "%07.3fs-%s.png" % (pick["video_s"], slug))
        result = subprocess.run(frame_command(recording, pick["video_s"], out),
                                capture_output=True, text=True)
        if result.returncode != 0:
            print("capture: ffmpeg failed at %.3fs: %s"
                  % (pick["video_s"], result.stderr.strip()), file=sys.stderr)
            return EXIT_FAILURE
        print("%s  %.3fs  %s" % (out, pick["video_s"], pick.get("name", "")))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        description="Record a run once, keep the moments as events, extract "
                    "frames when asked.")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--dir", default="out/capture",
                        help="where the recording and its events live")
    parser.add_argument("--serial", default="",
                        help="serial to use when more than one device is attached")
    sub = parser.add_subparsers(dest="command", required=True)

    def with_dir(parser, **kwargs):
        """Every subcommand takes --dir and --serial: the shell writes them after
        the verb, and naming a serial makes two attached devices unambiguous."""
        parser.add_argument("--dir", dest="sub_dir", default="")
        parser.add_argument("--serial", dest="sub_serial", default="")
        parser.add_argument("--version", action="version", version=VERSION)
        return parser

    start = with_dir(sub.add_parser("start", help="start recording the device's screen"))
    start.add_argument("--size", default="", help="WxH; native by default")
    start.add_argument("--bit-rate", dest="bit_rate", default="6M")
    # screenstream is the recording, not a preference: auto and stream both
    # require it, and screenrecord is an explicit rescue for a break-glass run.
    start.add_argument("--source", choices=("auto", "stream", "screenrecord"),
                       default="auto",
                       help="auto/stream: the screenstream stream, the only "
                            "success path (default); screenrecord: an explicit "
                            "rescue run")
    start.add_argument("--ui", action="store_true",
                       help="record the UI stream too: accessibility events, "
                            "snapshots and actions.jsonl in --dir")
    start.add_argument("--apk", default="",
                       help="APK to install instead of the pinned release; "
                            "CAPTURE_APK also works")
    start.add_argument("--apk-version", dest="apk_version", default="",
                       help="versionName of a named --apk (default: from its "
                            "file name, else the pin)")
    start.add_argument("--apk-sha256", dest="apk_sha256", default="",
                       help="require a named --apk to have this SHA-256")
    start.add_argument("--json", action="store_true",
                       help="print one JSON object on stdout instead of prose")
    start.add_argument("--quiet", action="store_true",
                       help="no progress lines; the final output is still printed")
    start.set_defaults(run=cmd_start)

    event = with_dir(sub.add_parser("event", help="mark a moment; no adb call "
                                                   "unless --ui is recording"))
    event.add_argument("name")
    event.add_argument("--data", action="append", metavar="KEY=VALUE")
    event.add_argument("--json", action="store_true",
                       help="print the event that was written as one JSON object")
    event.set_defaults(run=cmd_event)

    tap = with_dir(sub.add_parser("tap", help="tap a point, id or text"))
    tap.add_argument("point", nargs="*", type=int, metavar="X Y")
    tap.add_argument("--id", dest="resource_id", default="",
                     help="the last part of a resource id")
    tap.add_argument("--text", default="", help="a node's exact text")
    tap.add_argument("--json", action="store_true",
                     help="print the control reply as one JSON object")
    tap.set_defaults(run=cmd_tap)

    swipe = with_dir(sub.add_parser("swipe", help="swipe one straight line"))
    swipe.add_argument("points", nargs=4, type=int,
                       metavar=("X1", "Y1", "X2", "Y2"))
    swipe.add_argument("--ms", type=int, default=200, help="gesture duration")
    swipe.add_argument("--json", action="store_true",
                       help="print the control reply as one JSON object")
    swipe.set_defaults(run=cmd_swipe)

    sequence = with_dir(sub.add_parser(
        "sequence", help="run capture-app instructions in one control call"))
    sequence.add_argument("instructions", nargs="+", metavar="INSTRUCTION")
    sequence.add_argument("--json", action="store_true",
                          help="print the control reply as one JSON object")
    sequence.set_defaults(run=cmd_sequence)

    wait = with_dir(sub.add_parser(
        "wait", help="wait for a selector, an event or a quiet screen"))
    wait.add_argument("--id", dest="resource_id", default="",
                      help="the last part of a resource id")
    wait.add_argument("--text", default="", help="a node's exact text")
    wait.add_argument("--gone", action="store_true",
                      help="wait until the selector no longer holds")
    wait.add_argument("--change", action="store_true",
                      help="wait for the next accessibility event")
    wait.add_argument("--quiet", action="store_true",
                      help="wait until the screen has said nothing")
    wait.add_argument("--ms", type=int, default=0,
                      help="milliseconds: a wait timeout, or the quiet window "
                           "with --quiet (default: the app's)")
    wait.add_argument("--json", action="store_true",
                      help="print the control reply as one JSON object")
    wait.set_defaults(run=cmd_wait)

    snap = with_dir(sub.add_parser(
        "snapshot", help="write one UI snapshot into --dir"))
    snap.add_argument("--format", choices=("json", "xml", "text"), default="json")
    snap.add_argument("--json", action="store_true",
                      help="print the written path as one JSON object")
    snap.set_defaults(run=cmd_snapshot)

    stop = with_dir(sub.add_parser("stop", help="stop, pull, and map the events to frames"))
    stop.add_argument("--json", action="store_true",
                      help="print the recording summary as one JSON object")
    stop.set_defaults(run=cmd_stop)

    show = with_dir(sub.add_parser("show", help="the mapped events of a recording"))
    show.add_argument("--json", action="store_true",
                      help="print the sidecar as one JSON object, with a schema")
    show.set_defaults(run=cmd_show)

    frames = with_dir(sub.add_parser("frames", help="extract frames, now"))
    frames.add_argument("--event", default="", help="event name(s), comma separated")
    frames.add_argument("--at", default="", help="seconds into the video, comma separated")
    frames.add_argument("--all", action="store_true", help="every mapped event")
    frames.add_argument("--out", default="out/frames")
    frames.add_argument("--recording", default="")
    frames.add_argument("--sidecar", default="")
    frames.set_defaults(run=cmd_frames)

    # Kept as a compatibility verb: the 0.6.2 app records on the device and
    # `stop` pulls its MP4, so `start` no longer runs a subscriber.
    read = with_dir(sub.add_parser(
        "read", help="write a raw stream to recording.mp4 (legacy helper)"))
    read.add_argument("--host", default="127.0.0.1")
    read.add_argument("--port", type=int, default=STREAM_PORT)
    read.set_defaults(run=cmd_read)

    return parser


def main(argv=None):
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    # `--dir` and `--serial` are accepted on either side of the verb; the shell
    # writes them after.
    args.dir = args.sub_dir or args.dir
    args.serial = args.sub_serial or args.serial
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
