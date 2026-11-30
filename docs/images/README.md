# Images

The pictures the README shows, where they came from and how to make them again.
House rules: [MBanucu/phone-link-proxy#141](https://github.com/MBanucu/phone-link-proxy/issues/141).

| file | alt text | provenance |
|---|---|---|
| `capture-run.png` | The phone's screen at a marked moment, above the run's own record: `capture show` mapping `pixel:login:pass` to frame 27 at 8.009 s and `capture frames` writing `out/frames/008.009s-pixel-login-pass.png` | Blackview XPLORE 2, Android 15 (DokeOS 4.2), screenstream app 0.5.1, APK sha256 `93839572e162f6081d6440333793b26576bb2f513bf45bc338583fd4c3efddba`, 2026-11-30. Run `adh-hero`: `capture start --source stream --ui`, an `echo pixel:login:pass` in Termux, `capture event pixel:login:pass`, `capture stop`. The event landed on frame 27, video time 8.009 s, 468 ms after that frame. 720x496, 120 KB. |

## How the hero was made

The top panel is the screenstream frame the sidecar picked for the mark, at
native 720 px width, cropped to the rows above and at the mark (`y=1198..1410`
of 1600) so the `echo` and its output are the whole picture; nothing was painted.
The bottom panel is the real output of the same run's `out/capture`:

```console
$ capture show --json | jq -c '.events[] | {name, frame, video_s}'
{"name":"record:start","frame":0,"video_s":0.0}
{"name":"pixel:login:pass","frame":27,"video_s":8.009}
$ capture frames --event pixel:login:pass --out out/frames
out/frames/008.009s-pixel-login-pass.png  8.009s  pixel:login:pass
$ ls -C -w 68 out/capture
```

The screen is a Termux session: no account, SSID, host name or notification is
shown. To make it again, run the same commands on a phone with screenstream
installed and screenshot the terminal at a width that fits 72 columns.

## Still to come

`adb-connect` (the mDNS lookup and the `adb connect` reply) and `adb-watch` (one
reconnect cycle in the log) need wireless debugging switched on, which the phone
has off today ([MBanucu/wireless-adb-keeper#110](https://github.com/MBanucu/wireless-adb-keeper/issues/110)).
