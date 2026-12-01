# adb-harness

![The phone's screen at a marked moment, above the run's own record: capture show mapping pixel:login:pass to frame 27 at 8.009 s and capture frames writing out/frames/008.009s-pixel-login-pass.png](docs/images/capture-run.png)

Three commands for driving one phone over `adb` from a shell: find it when its
wireless-debugging port changes, keep it connected, and record the screen so a
moment in a run can be looked at afterwards.

They are what `android-accessible-terminal` uses to test an accessibility service
on a real device, published on their own so another project can use them without
taking that suite along.

```sh
pip install adb-harness
pip install "adb-harness[mdns]"   # and python-zeroconf, which adb-connect needs
```

| command | what it does | needs |
|---|---|---|
| `adb-connect` | finds the wireless-debugging port over mDNS and runs `adb connect` | `adb`, `zeroconf` |
| `adb-watch` | loop that reconnects whenever the device list goes empty | `adb`, `adb-connect` |
| `capture` | one recording for a run, an event beside each moment, and the exact frame for an event | `adb`, screenstream (pinned, installed on first use), `ffmpeg` for `frames` |

## Use as a library

The same three commands are importable, and the library path does not print:
return values and the exceptions in `adb_harness.errors` are the contract. This
is for a test suite that wants to embed the recorder instead of forking it.

```python
from adb_harness import capture, connect

port = connect.find(timeout=8)          # Port | None
result = connect.connect(port)          # ConnectResult(serial, address, already)

with capture.Session(dir="out/capture", serial=result.serial) as run:
    run.event("check:diag")             # a file append: no process, no adb call
    frames = run.stop()                 # Recording(video, sidecar, events)
    frame = frames.frame_for("check:diag")
```

`connect.find` returns a `Port(address, port, serial, source)`, or `None` when
nothing is advertised; `source` is `mdns`, `port` (named with `port=...`) or
`attached`. `connect.connect` returns a `ConnectResult(serial, address, already)`
and does nothing to adb when the port is already attached. `find` and `connect`
raise `NoAdb` when adb is missing, `NoMdns` when python-zeroconf is, and
`NotConnected` when no address answers.

`capture.Session` owns start, event, mark and stop. `event(name, data=None)`
appends one line, so a hundred moments cost a hundred appends and no adb calls;
with `ui=True` each event is also one `ui_marker` control call, which is what
puts it on the recording's own device clock. `mark(name, note="")` is the
one-call form: the helper keeps the mark in its `run.json`, and the event with
the same `device_ns` is what `frame_for(name)` resolves. `sequence(...)` runs a
capture-app script (selectors, waits, taps) and `snapshot(format)` writes one
snapshot into the run directory; both need `ui=True` and go through the live
run the session started.
`stop()` returns a `Recording`: `video` and `sidecar` are paths, `events` is the
mapped list, `data` is the sidecar dict, `frame_for(name)` is the first mapped
event of that name (`frames_for` keeps every moment of a repeated name), and
`frame(name, out="")` extracts that moment's PNG with ffmpeg.
Stop raises `CaptureFailed` instead of exiting. ffmpeg is only needed by
`capture frames`, not by recording or mapping. `source="auto"` and
`source="stream"` both require screenstream; `source="screenrecord"` is the
explicit rescue, and `ui=True` refuses it.

`watch.Watcher(interval=15, max_attempts=0, on_event=None)` is the reconnect loop
as an object: `.run()` blocks until `.stop()` or the attempt bound, `.status()`
returns `WatchStatus(running, pid, devices, attempts)`, and `on_event` receives a
`WatchEvent` for each state change. `adb_harness/watch.sh` is only a caller of
this module now.

A serial is what makes two attached devices unambiguous. It can be passed to
`connect.find`, `capture.Session`/`Session.stop`, and every command:
`adb-connect --serial S`, `adb-watch --serial S`, and
`capture start --serial S` (also accepted after any capture verb). The commands
still keep their documented output and exit codes; only the library skips the
printing.

## adb-connect

```sh
adb-connect               # discover, connect, say which port
adb-connect --pair        # same lookup, for the pairing port
adb-connect --port 38109  # skip discovery
adb-connect --json        # one JSON object on stdout, for a harness
adb-connect --quiet       # no progress lines; the final output still prints
adb-connect --serial S    # prefer this device when more than one is attached
adb-connect --version     # print the version and exit
```

The port changes every time Wireless debugging is turned off and on again, so a
session that worked yesterday finds nothing today. Termux's adb cannot answer
`adb mdns services` ("mdns is not supported by this version of adb") and `ss` and
`/proc/net/tcp6` are closed to an app, which is why the lookup goes through
[python-zeroconf](https://pypi.org/project/zeroconf/).

A phone that has never been paired with this adb key has to be paired once, by
hand, with the code it shows: `adb-connect --pair` prints the command.

## adb-watch

```sh
adb-watch                        # run in the foreground
adb-watch --status               # is it running, and is a device attached
adb-watch --status --json        # the same, as one JSON object
adb-watch --json                 # one JSON object per state change
adb-watch --interval 5 --max-attempts 10
adb-watch --serial S             # watch one device when several are attached
kill "$(cat out/adb-watch.pid)"  # stop a running watcher
```

While `adb devices` shows nothing, it runs `adb-connect` and logs the result. A
repeated failure is logged again only when the message changes or ten minutes have
passed, so a phone left with Wireless debugging off does not fill the log.
`ADB_WATCH_INTERVAL` (default 15 s), `ADB_WATCH_OUT` (pid and log directory,
default `out/` in the working directory) and `ADB_WATCH_LOG` change that.
`--interval` overrides the interval; `--max-attempts N` stops after `N` reconnect
attempts (`0`, the default, means no bound) and exits `0` if a device is attached
and `1` if not. `--quiet` leaves the log alone but still writes the JSON objects.

## capture

```sh
capture start --dir out/capture     # one screenstream recording for the run
capture start --ui                  # ... and the UI stream: events, gestures, snapshots
capture start --serial S            # the device to record, when two are attached
capture start --json                # {"recording":true,"source":"stream","screenstream":{...}}
capture event session:typed         # mark a moment; one ui_marker call with --ui
capture tap 540 1200                # tap a point (or --id/--text)
capture swipe 540 0 540 1000        # one swipe
capture sequence 'tap-text Continue; wait-quiet 500'
capture wait --text Continue --ms 3000
capture snapshot --format json      # write snapshot-NN.json into --dir
capture stop                        # stop, and map events to frames
capture show                        # every event of a recording, with its frame
capture show --json                 # the sidecar as one object, with a schema
capture frames --event session:typed --out out/frames
capture frames --at 12.5,40 --out out/frames
capture --version                   # print the version and exit
```

Every capture subcommand accepts `--serial` (before or after the verb). `start`
records it and `stop` uses it, so two attached devices are not ambiguous;
`event`, the UI verbs, `show` and `frames` accept it for a caller that writes one
command line shape.

`stop` keeps the video, the events and a sidecar in `--dir`; `frames` takes a
single frame out of the recording when somebody asks, which is what a screenshot
is for once the run is over. The mapping is exact rather than "the video starts
when I pressed start": every frame carries its device time in the sidecar the
app writes, so a moment the device timed is the frame that was on screen then.

**screenstream is the recording.** `start` installs the pinned APK, starts its
recorder (and, with `--ui`, its accessibility recorder), and `stop` finalises and
pulls `screen.mp4` and `screen.frames.csv`. `--source auto` (the default) and
`--source stream` are the same success path: when the app cannot start, `start`
exits `1` with `reason: "stream-unavailable"` and leaves no sidecar, rather than
quietly producing a file that looks like the same thing.

`--source screenrecord` is an explicit rescue for a break-glass run. It uses the
device's own recorder, whose Winscope metadata track times every frame, and it
cannot open the UI stream: `--ui` with it is a usage error. The sidecar records
`source`, `why`, `degraded` and the screenstream `{version, sha256, apk, ui}`
(null for a rescue), so a later reader can tell the two apart.

A machine that has never had the app installed does not need a build step: the
release APK for the pinned `0.6.2` and its `.sha256` are fetched once with `gh
release download`, checked against that checksum and a compiled-in SHA-256, and
cached. `--apk PATH` or `CAPTURE_APK` uses a build from a checkout instead;
`--apk-version` names its `versionName` and `--apk-sha256` requires an exact
file. An APK that does not match is refused rather than installed.

The UI verbs are one control call each; `event` with `--ui` is one `ui_marker`
call whose returned `device_ns` goes into the event, so it needs no host/device
offset. The UI artifacts (`index.csv`, `events.ndjson`, `actions.jsonl`,
`latest.json`, snapshots) are pulled into `--dir` by `stop`.

`frames` needs `ffmpeg` on `PATH`; the mapping itself needs only the frame times
in the sidecar. On a device older than the metadata track (Android 12 and older)
the `screenrecord` rescue has no per-frame times to offer, and its sidecar says
so.

## Machine-readable output

Every JSON object names its shape and the version of that shape, so a harness can
refuse a tool it does not know:

```json
{"schema":"adb-connect","version":1,"ok":true,"address":"127.0.0.1:38109","port":38109,"serial":"127.0.0.1:38109","source":"mdns","waited_s":1.2}
```

`adb-connect --json` prints one object, success or failure, on stdout. On success
`source` is `mdns`, `port` (a named `--port`) or `attached` (a device was already
there). A failure keeps the same keys `ok` and `port` (`null` when no port is
known), and adds `reason` and `detail`; `reason` is one of `no-service`,
`stale-port`, `no-adb` and `no-mdns`:

```json
{"schema":"adb-connect","version":1,"ok":false,"reason":"stale-port","detail":"127.0.0.1:38109: failed to connect: Connection refused","port":38109}
```

`adb-watch --status --json` is one object; without `--status`, `--json` writes one
object per state change to stdout:

```json
{"schema":"adb-watch","version":1,"running":true,"pid":4242,"devices":["127.0.0.1:38109"],"attempts":0}
{"schema":"adb-watch","version":1,"event":"reconnected","devices":["127.0.0.1:38109"],"attempts":2,"serial":"127.0.0.1:38109"}
```

`event` is `connected`, `reconnected`, `disconnected` or `error`; an `error` also
carries the `detail` adb-connect last said.

`capture start --json` names the recording that started:

```json
{"schema":"capture-start","version":1,"recording":true,"source":"stream","dir":"out/capture","serial":"127.0.0.1:38109","screenstream":{"version":"0.6.2","sha256":"7e579d9e6e14ba20e5ab898544121322529c95bf87b9eb1f74a2e9064e10f3f7","apk":"~/.cache/adb-harness/screenstream-0.6.2.apk","ui":true}}
```

A rescue run has `"source":"screenrecord"` and `"screenstream":null`. A start that
cannot bring the stream up is one failure object with
`"reason":"stream-unavailable"` and a non-zero exit; nothing was started.

`capture show --json` is the sidecar `stop` wrote, with the schema added rather
than a second format. Written back to a file it is a `--sidecar` for `frames`:

```sh
capture show --json > out/capture/shown.json
capture frames --sidecar out/capture/shown.json --event session:typed --out out/frames
```

```json
{"schema":"capture-recording","version":1,"recording":"screen.mp4","source":"stream","why":"screenstream 0.6.2 stream (auto)","degraded":false,"screenstream":{"version":"0.6.2","sha256":"7e579d9e6e14ba20e5ab898544121322529c95bf87b9eb1f74a2e9064e10f3f7","apk":"~/.cache/adb-harness/screenstream-0.6.2.apk","ui":true},"size":1843200,"duration":12.34,"events":[{"name":"session:typed","host":51.02,"data":{"device_ns":"51021000000"},"timed":"device","frame":8,"since_frame_ms":21.0,"video_s":0.264}],"frames":[51000000000,51033000000],"sync":{"clock":"elapsed","unit_ns":1000000000,"frame_count":2,"base_ns":51000000000,"offset":-49.9,"offset_samples":2,"offset_spread_ms":2.1,"round_trip_ms":18.4}}
```

`--quiet` suppresses progress lines for `adb-connect`, `start` and the watcher's
log, but never the final object. `--version` on `adb-connect`, `adb-watch` and
`capture` prints the command and its version and exits `0`.

### Exit codes

One table, used by all three commands:

| code | meaning |
|---|---|
| `0` | success |
| `1` | failed to connect or record: nothing advertised, a port that nothing answers, no device, a screenstream run that cannot start (`stream-unavailable`), screenrecord would not start, frames could not be written |
| `2` | usage error: an unknown flag, a missing verb or argument, `--at` that is not seconds, nothing asked for with `frames` |
| `3` | a prerequisite is missing: no `adb`, no `python-zeroconf`, or no `ffmpeg` for `frames` |

The JSON objects carry the matching `reason`; the exit code is what a shell
should branch on.

## From a checkout

Each module is also runnable, so a checkout needs no install:

```sh
python3 -m adb_harness.capture show --dir out/capture
python3 -m adb_harness.connect --timeout 4
python3 -m adb_harness.watch --status
```

and `bash adb_harness/watch.sh` runs the same Python watcher from a checkout. The
script is only a caller now: it finds the package and runs
`python3 -m adb_harness.watch` with the arguments it was given.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Everything under `tests/` runs without a phone, adb on `PATH` or a network.
`tests/fakeadb.py` writes an `adb` (and `adb-connect`) executable into the test's
`TemporaryDirectory` and puts it first on `PATH`; a JSON scenario says what
`devices`, `connect`, `get-state` and a device shell answer, and a successful
connect updates the device table the next call sees. Each test file covers one
module:

| file | module it covers |
|---|---|
| `tests/test_capture.py` | `capture.py`'s event-to-frame mapping, over a synthetic MP4 of the shape `screenrecord` writes: an `ftyp`, a `moov` with a metadata track whose one sample is a Winscope payload, and that sample in `mdat`. Checks the frame that was on screen, how long before the event it appeared, the container time it gets, events the device timed itself, events before the first and after the last frame, a container and metadata track that disagree, both magic versions, the elapsed clock winning over the monotonic one, no metadata track, frame times out of order, and a truncated file. Also the source decision and the APK pin. |
| `tests/test_capture_stream.py` | the stream path without a phone: a fake `screenstream_client.run.Run` writes `run.json`, `start`/`event`/`tap`/`snapshot`/`stop` run as separate processes, and the in-process `Session` uses the same live run for `mark`/`sequence`/`snapshot`. An event gets the marker's `device_ns`, the sidecar names `screen.mp4` and the pin, the UI artifacts are kept, a stream failure is `stream-unavailable`, and the explicit `screenrecord` rescue is recorded as such. |
| `tests/test_connect_deviceless.py` | `connect.py`'s `attached`, `adb`, `discover`, `find` and `connect`. The fake adb covers a device table with offline and unauthorised entries, an already-attached device, a named serial, and the `stale-port` and `no-service` JSON reasons. Real `zeroconf.ServiceInfo` objects fed through `discover`'s callback cover the connect service winning over the pairing one, a phone advertising its own loopback address, no service within the timeout, and two advertised phones where the one that answers wins. Those cases skip with the reason when the optional `zeroconf` extra is not installed; the fake-adb cases do not need it. |
| `tests/test_watch_deviceless.py` | `watch.py`'s `Watcher` and `--status`. Three ticks at a millisecond interval cover one `adb-connect` per tick with no device, a repeated failure whose log line waits ten minutes, a device that appears causing an attached exit, the JSON state-change stream, and status with a live pidfile, no pidfile and a stale one. |
| `tests/test_capture_lifecycle.py` | `capture.py`'s `Session` order: `stop` with no `start`, two `start`s on one session, an event before `start` (raised by the library, a no-op from the command), `show` with no recording, and a sidecar whose video is missing, each with the documented error or exit code. |
| `tests/test_library.py` | the library surface of `connect`, `capture.Session` and `watch.Watcher`: return values, exceptions, an event that costs no process, and a watcher asked about in process. |
| `tests/test_cli.py` | the commands' machine-readable output, exit codes and unchanged prose, with adb and mDNS replaced by Mocks. |
| `tests/test_emulator_script.py` | `tests/emulator.sh`'s preflight: it fails, with a clear message, when `adb devices` has no attached `emulator-*`, and accepts one. The full smoke test runs only in the emulator workflow. |

### Emulator smoke test

`.github/workflows/emulator-e2e.yml` runs after a merge to `main` (and on a
manual dispatch). It boots an API 35 `google_apis` x86_64 AVD with KVM and runs
`tests/emulator.sh`, which:

- refuses to start without an `emulator-*` in `adb devices`, so a missing device
  is a failed job, not a skipped one;
- installs this checkout into a throwaway virtualenv and asks `adb-connect
  --json` for the attached serial, asserting that `source` is `attached`;
- starts the pinned screenstream app with `--ui`, proves no `screenrecord`
  process is running beside it, changes the screen with `input
  keyevent`/`input swipe`, marks an event, taps, snapshots, stops, and asserts a
  non-empty `screen.mp4`, the version/SHA in start and sidecar, the device-timed
  event, the UI artifacts, and the frame mapped to that event;
- makes `auto` fail on a missing APK and asserts it exits non-zero, says
  `stream-unavailable`, leaves no sidecar and starts no `screenrecord`;
- records the explicit `--source screenrecord` rescue and asserts
  `source=screenrecord`, no screenstream block and a `why` that says why;
- exercises `adb-watch --status --json` against the attached serial;
- uses `ffprobe`/`ffmpeg` only when they are already present; the base recording
  and mapping path still needs nothing beyond `adb` and the package.

On failure the job uploads `out/emulator/` — both recordings, the sidecars,
events and the JSON from each command. The scope is deliberately narrow:
**attached-emulator smoke only**. It does not cover the wireless mDNS/reconnect
path, the MediaTek encoder, real-radio behaviour or an exact Blackview XPLORE 2.
Those still need the self-hosted phone and `android-accessible-terminal`'s e2e
suite. The workflow runs on `main`, not on pull requests, so the first green is
the post-merge run; a pull request can only show the preflight and the deviceless
suite.

The attached-emulator job covers recording, pulling and mapping against a real
Android runtime. Wireless reconnect after a reboot, the vendor encoder and
exact-device behaviour are still checked where the tools are used, in
`android-accessible-terminal`'s e2e suite. CI also builds the package on every
push and installs the wheel and the sdist in a fresh virtualenv, because tests
against the checkout cannot see a wheel with the wrong entry points or a missing
`watch.sh`.

## Contributing

`main` is protected by the `main: pull requests only` ruleset: every change
lands through a pull request, deletions and force-pushes are refused, and the
four `ci` checks (`check (3.10)`, `check (3.12)`, `check (3.13)`, `package`)
must be green. There are no required approvals and no bypass actors, so the
maintainer can still self-merge a green pull request. `attached-emulator smoke`
runs on push or by hand only and is deliberately not required.

## Releasing

```sh
# bump __version__ in adb_harness/__init__.py, commit, then
git tag v0.2.0 && git push origin v0.2.0
```

The tag runs `.github/workflows/release.yml`, which refuses a tag that disagrees
with the package, builds, installs the wheel in a directory with no checkout to
fall back on, and uploads to PyPI with
[trusted publishing](https://docs.pypi.org/trusted-publishers/) — no token is
stored here. PyPI trusts `MBanucu/adb-harness`, workflow `release.yml`,
environment `pypi`; that entry started as a pending publisher, which is what
created the project.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
