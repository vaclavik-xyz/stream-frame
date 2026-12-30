# Settings from the player

The daemon is otherwise read-only on purpose. This is the one place that changes a running pipeline,
and it is built so that a mistake costs a second of picture, never a dead stream.

## What can change

| setting | range | reaches |
|---|---|---|
| `bitrate` | 1M – 20M | encoder |
| `height` | 720, 1080 | encoder |
| `fps` | 15 – 120 | encoder |
| `layout` | `mono-flat`, `mono-flat-right`, `mono-round`, `passthrough`, `stereo` | encoder |
| `steady` | `off`, `soft`, `strong` | encoder |
| `level` | on / off | encoder |
| `fov` | 60, 70, 80 degrees | encoder |
| `mic` | on / off, never remembered | encoder |
| `threads` | 0 – 8 (0 = whatever x264 picks; the video chip ignores it) | encoder |
| `nice` | 0 – 19 | encoder |
| `adapt` | on / off: automatic picture; `bitrate`, `height` and `fps` are then the most it may use | encoder |
| `record` | on / off | encoder |
| `record_time` | 30 – 3600 s | encoder |
| `gaze` | on / off | the eye reader only |

Everything except `gaze` lives in the encoder's command line, so it costs a restart: the picture blinks,
live viewers stay connected, the open MP4 chunk is closed properly and a new one starts.
`gaze` only starts or stops the reader, so the picture never notices. `steady`, `level` and `fov` need the
real lens (`docs/architecture.md`); the panel shows them only while a stream uses it.

## Who may change it

Everybody who reaches the page may watch and see the settings. Changing them, the recordings, the list of clips and
the gaze file take a paired device (`server/pairing.py`):

1. "Show a code in the headset" stops the capture, waits until the compositor hands over no more frames, and
   only then shows six digits in front of the wearer (`bin/sfcode`, an overlay of SteamVR). What the headset
   shows is what the stream shows, so without that the one who asks could read the code there.
2. The code disappears after a minute and the stream goes on; it is good for 90 seconds, five guesses and the one browser that asked. After three requests that came
   to nothing the next one has to wait, a minute at first, a quarter of an hour in the end.
3. The browser gets a cookie for a year. `~/.config/streamframe/paired.json` keeps only its hash; the devices
   are listed at the end of the settings and can be removed there. The cookie belongs to one address:
   `frame.local` and `192.168.…` are paired separately.

No code is needed on the headset itself (`http://localhost:8101/`) and with the `--token`. When the code cannot
be shown, `python3 ~/stream-frame/server/pairing.py` prints it on the headset. `--control open` or
`STREAMFRAME_CONTROL=open` turns all of this off. The page is plain HTTP: somebody who can listen in on the
network can copy the cookie, so on a network you do not trust use the tailnet or a proxy with HTTPS.

## The microphone

`mic` mixes the microphone of the headset into the sound of the stream, for viewers and for recordings alike.
It is off, and it goes off again when the last viewer leaves or the daemon restarts; it is never written to
the settings file. Anybody who may change settings can switch it on, so the headset plays a short sound
whenever it goes on or off, and the player shows "mic" while it is live. It takes a paired device.

## What a change does, in order

1. **Validate.** Ranges above, plus types. A value outside them is refused with a sentence that says
   which one and why — never clamped silently.
2. **Apply** the values to the live config.
3. **Prove it.** If the change touches the encoder, it is restarted and watched: a command line that dies
   immediately is a bad setting, not a slow start. The watch ends as soon as the frame counter climbs
   twice — usually about half a second — so a good save feels like a save; the eight-second deadline is
   only for a pipeline that stays up without producing anything.
4. **Roll back** if it did not survive: the old values go back, the old pipeline is restarted, and the
   answer is `409` with the reason.
5. **Persist** — but only what just ran. The file is written after step 3, so a value that failed can
   never come back after a reboot.

## Where it is stored

`~/.config/streamframe/settings.json`, mode `0600`, written atomically. On start the daemon reads it,
validates it again, and applies what passes; a damaged or outdated file is ignored with a log line, not
a crash. The command line stays the baseline.

```bash
curl -s http://<host>:8101/api/settings                     # current values + ranges
curl -s -X POST -H 'Content-Type: application/json' \
     -d '{"bitrate":"6M"}' http://<host>:8101/api/settings   # 200, restarted or not
curl -s -X POST -H 'Content-Type: application/json' \
     -d '{"fps":500}' http://<host>:8101/api/settings        # 400, nothing touched
```

With `--token` on, both need `?token=…` (or the cookie the page sets). Anyone holding the token can
change the pipeline; that is the point of the token.

**Escape hatches.** `--no-settings` ignores the file and writes nothing. Deleting
`~/.config/streamframe/settings.json` has the same effect on the next start. `--settings <path>` puts it
somewhere else.

## The player

- One capsule sits bottom-left: transport, resolution and capture rate, bitrate, how far the picture is
  behind (green when in sync, amber once it is seconds off), and a `rec` timer. It fades to a quarter of
  its opacity after a few idle seconds and comes back on any movement.
- A vignette and the wordmark keep the picture from looking like a bare `<video>` element.
- **Hiding everything** is a state, not a keystroke: the eye button (or `c`) drops the bar, capsule,
  wordmark and vignette and leaves only the picture; a small eye in the corner brings them back. The
  choice survives a reload, and it is the only way to get the overlays back on a phone, where there is
  no keyboard.
- The gear (or `s`) opens the panel; `Esc` closes it. While a change is applied the panel says so and
  the encoder's restart is announced before you press apply, not after.

The panel reads its ranges from `/api/settings`, so the numbers live in the server, not in two places.
