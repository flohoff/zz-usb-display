# pangn USBDisplay: video protocol (host -> dongle)

Source: static RE of `USBDisplay.exe` (x86, built 2019-07-31) + `UsbDeviceSDK.dll`,
Ghidra 11.2.1 headless + objdump. **No USB traffic was captured**; nothing was sent to the device.

Tags: **[obs]** read from code/descriptors, **[inf]** inferred, **[?]** unverified.

## 1. Device

`efef:0036`, "USBDisplay", USB 2.0 high speed, one config, 2 interfaces **[obs, sysfs descriptors]**:

| If | Class | Endpoints |
|----|-------|-----------|
| 0 | Mass storage, SCSI, BOT | bulk IN 0x81, bulk OUT 0x01, 512 B (CD-ROM with installer) |
| 1 | HID (no boot), report desc 809 B | int IN 0x82 64 B, int OUT 0x02 768 B, bInterval 1 |

Video does **not** use the bulk interface. The app has no SCSI/DeviceIoControl/WinUSB imports
and sends everything with `WriteFile`/`ReadFile` on the HID handle **[obs]**.
(Launcher.exe / AutorunService.exe not analysed: firmware upgrade may use another path **[?]**.)

Host opens the HID path matching `hid#vid_efef&pid_0036` and `&mi_01&col01`
(`CreateFileW`, overlapped, R/W) **[obs]**.

## 2. HID report descriptor

| Report ID | Dir | Size | Use |
|-----------|-----|------|-----|
| 1 | IN | 63 B (+ID = 64) | vendor page 0xFFFF: device -> host status/response |
| 1 | OUT | 2047 B (+ID = 2048) | vendor page 0xFFFF: host -> device data (video/audio/commands) |
| 2 | IN | mouse, 3 buttons, abs X/Y 16 bit (0..0x2000) | input from sink |
| 3 | IN | multitouch, 10 contacts | input from sink |
| 4 | Feature | contact count max | |

## 3. Message framing (host -> device)

A *message* is split into 2048-byte OUT reports **[obs: FUN_00590c00, FUN_00590710]**.
Multi-byte header fields are **little endian**.

First report:

```
off  size  field
0    1     0x01            report ID
1    3     n               number of reports in this message, big endian 24 bit
4    4     "EZOB"          magic 45 5A 4F 42
8    4     len             payload length (LE32)
12   4     seq             message counter, LE32
16   8     0
24   4     timeout_ms      2000 video/audio, 3000 type 4, 1000 type 3
28   4     type            1 video, 2 audio, 3 ping/resync, 4 poll/ack, 7 control(?)
32   4     0xFFFFFFFF
36   4     (uninitialised)
40   2008  payload[0 .. 2008)
```

Continuation reports (2nd..nth):

```
0    1     0x01
1    1     0xFF
2    2046  payload continues
```

- `n = 1 + ceil(max(len - 2008, 0) / 2046)` **[inf from FUN_00590d50]**; last report is zero/garbage padded.
- `seq` starts at 1, +1 per message; message type 3 resets it to 1 **[obs]**.
- Up to 8 overlapped writes in flight; the writer waits on the 8th, then reads one 64 B IN report
  as ack **[obs]**. IN report byte 0 must be 1 and 64 bytes long; byte 1 == 1 means OK **[obs]**.
- Failure => host closes handle, reopens, resends type 3 (reset, `seq=1`, key frame) **[obs]**.

## 4. Video message (type 1)

One message per H.264 NAL unit **[obs]**. Payload, all fields **big endian** (`htonl`):

```
0   4  inner_len   = nal_len + 24 (bytes after this field)
4   4  0
8   4  t_cap_start   ms of day (local time) before capture
12  4  t_cap_end     ms of day after capture
16  4  t_enc_done    ms of day after encode
20  4  t_send        ms of day at send
24  4  pts_ms        ms since stream start (QPC based)   [inf]
28  .. NAL           Annex-B, 4-byte start code 00 00 00 01 kept
```

`ms of day = ((h*60+m)*60+s)*1000+ms`. Outer `len` = nal_len + 28.

Stream properties:
- H.264 Annex-B. Default encoder OpenH264 (`libopenh264.dll`); alternatives x264 (built in) and
  a HW Media Foundation path, chosen by `%APPDATA%-ish\Andisplay\usbdisplaycfg.ini`
  `[Default] CfgEncodeAlgorithm_OPENH264=1 / _X264 / _HWMFT` **[obs]**.
- OpenH264 key frame sends SPS, PPS, then a message with SPS+PPS+IDR slice concatenated;
  NAL type 14 (prefix) is dropped **[obs, FUN_00598650]**.
- Source: D3D9 screen grab, BGRA32, cursor drawn in by the host; scaled/converted to YUV with swscale **[obs]**.
- Max 60 fps. Default bitrate 8 Mbit/s (5 Mbit/s for host type 4/0xB, 20 fps) **[inf]**.
- Key frame on start and when the device asks (type 0x18, below). Linux sender forces an IDR
  on the next frame (PyAV `pict_type=I` + x264 `forced-idr`; needs 1 encoder thread, else x264
  delays output ~6 frames); verified on hardware.
- Profile / GOP / rate-control details: not extracted **[?]**.

Resolution code (device request -> encoded size, clamped to source) **[obs, FUN_00595310]**:

| code | size |
|------|------|
| 0, 5 | 1920x1080 |
| 4 | 1280x720 |
| 3 | 858x480 |
| 2 | 480x360 |
| 1 | 352x240 |

Hardware-confirmed: the receiver decodes **single-slice frames only**. x264 `zerolatency`
defaults to ~18 slices/frame (sliced threads); the receiver then shows just the first slice
(green picture with a thin top strip). Use `slices=1:sliced-threads=0`. SEI/AUD are dropped.

## 5. Audio message (type 2)

Payload: `BE32 len = data_len + 4`, `BE32 pts_ms`, data **[obs]**.
One MP3 frame per message (MPEG1 L3, 44.1 kHz, 128 kbit/s CBR, joint stereo, 417/418 B,
1152 samples = 26.1 ms), timeout 2000 ms **[obs: encoder thread FUN_00598b20, LAME params]**.
PTS on the video clock (ms). The app loopback-captures an output device whose name contains
"USBDisplay" or "Virtual" **[obs]**.
Timing **[hw]**: one HID message blocks the link, so a 200+ KB IDR (45-90 ms) or a command
round trip (~280 ms for the initial request poll) leaves a hole in audio. Sender mitigations:
serve the initial request before streaming, hold audio until the first video frame, VBV
bufsize = bitrate/8 (IDR ~97 KB, ~30 ms).
Linux sender: `--audio` makes a null sink `usbdisplay`, routes default output to it, encodes
its monitor with ffmpeg/libmp3lame. Dongle acks every audio message and the receiver plays it **[hw, heard]**.

## 6. Polling and status (IN report 1, 64 B)

Every OUT message (poll or data) is answered by exactly one 64 B IN report **[obs]**.

Poll = 2048 B report: `01 00 00 00 "EZOB" flag`, rest `0xE6`. `flag`=1 resets the session
(sent on (re)open, host then sets `seq=1`), 0 otherwise. With mouse mode on, bytes 10..13 =
cursor x, y as BE16 relative to the captured area **[obs]**.

IN layout (host-side offsets):

| off | meaning |
|-----|---------|
| 0 | report ID 1 (host drops anything else) |
| 1 | must be 1 |
| 8..17 | dongle FW version string "a.b.c" |
| 0x10 | buffer flags: video/audio need !=0, other types need bit0 |
| 0x11 | link state: ping needs >=2, commands >=5, video/audio ==7 |
| 0x12 | 1 = dongle has a request pending (fetch with query cmd 3) |
| 0x20 | u32 outstanding messages (command answer ready when !=0 and bit0 of 0x10) |
| 0x24 | u32 0x6C = dongle wants a ping (type 3) |
| 0x2F | outstanding commands (answer valid when 1) |
| 0x32 | answer kind: 2 = set ack, 4 = query reply |
| 0x33 | 1 = OK; for request fetch: request code |
| 0x34.. | echoed `target, group, cmd`; request args |
| 0x38.. | answer data |

Flow control: a poll or ack with `IN[1]==0` is a transient NACK (`IN[2]` = reason, seen 0x02,
0x6C) while the dongle is busy; retry after a few ms, do not reset. Only one process may talk to
the dongle: a second poller steals IN reports and causes NACKs. **[obs, hardware]**

Wedged/stale states **[hw]**: a sender killed between the reports of one message leaves the dongle
waiting for the rest; it answers nothing until padded (any 2048 B reports, polls work) up to the
announced count (seen 8..60). A killed sender also leaves link state 7: setup commands still
answer but 4/0x01 never does. Fix: pad with polls until an IN arrives, then 4/0x02 (+3/0x21=0)
until state 6, then start normally.

Link state `IN[0x11]` (from the Windows UI strings): 0,1 = launching, 2..5 = connecting
receiver, 6 = connected, 7 = sharing; 0xFF.. = no device. So the dongle sends to a separate
receiver; commands need >= 5, video needs 7. `IN[0x18]` carries the dongle button state: press `0x05` (edge+held), held `0x01`, release `0x08`,
idle `0x00` **[hw]**; release < ~1 s after press = click (Windows: start/stop sharing), longer = long
press (Windows: separate action, unknown). Edge values last one poll, so poll at <= 20 ms when idle.
Observed idle report on hardware (FW `V2.4.7`, no receiver, after a plain poll, devs=0):
`bufs=3, IN[0x0F]=0x6C (unknown), IN[0x20]=2, IN[0x24]=0xFFFFFFFF`. **[obs, hardware]**

Before each message the host polls until the state allows sending, else fails after the
message timeout and polls with flag 1 **[obs, FUN_00590970]**.

## 7. Commands (type 4, body 16 B, timeout 3000)

```
body[0]   target id   (4 for queries; for sets: from query reply data[4] if data[0]==4, data[6] if ==6)
body[1]   group       (queries: 1; sets: 3 or 4)
body[2]   3 = query, 1 = set
body[3]   cmd
body[4..] 12 B data
```

After sending, host polls until `IN[0x10]&1 && IN[0x20]!=0`, then needs `IN[0x20]==1 && IN[0x2F]==1`.
Reply checks: set -> `IN[0x32]==2, IN[0x33]==1, IN[0x34..0x36]==target,group,cmd`;
query -> `IN[0x32]==4, IN[0x33]==1, IN[0x34..0x36]==4,1,cmd`. Every set is preceded by query cmd 1
to get the target id **[obs, FUN_005911a0 / FUN_00591110]**.

Queries (group 1, target 4): cmd 1 = status (data[0] 4|6, target id), cmd 3 = fetch dongle request.

Sets used by the Windows app **[obs]**:

| grp/cmd | data | meaning (name from log strings) |
|---------|------|---------|
| 4/0x27 | 0 | host type / requested fps, res (data[0..2]) |
| 4/0x11 | 0 | "PPT mode none" |
| 3/0x0C | 01 | plug |
| 4/0x17 | 0 | receiver IP in data[0..3] |
| 4/0x24 | <=12 B name | host name |
| 4/0x14 | 01 01 | options |
| 4/0x0E | 0 | receiver version string |
| 4/0x01 | 0 | send request: reply data[0]=fps, data[1]=res code |
| 4/0x0D | u16 LE w, u16 LE h | video size (inferred w,h) **[inf]** |
| 3/0x21 | 00/01 | cursor position in polls off/on |
| 4/0x02 | 0 | stop request |
| 3/0x09 | 01 | MDS state: data[0]=1 ok, [1] type, [2] connected (2 = locked), [3] target |
| 4/0x20 | 0 | "enlarge current window" |

Which of these the dongle strictly requires is unknown **[?]**.

Dongle requests (fetch with query cmd 3, code in `IN[0x33]`) **[obs, FUN_00597150]**:

| code | meaning |
|------|---------|
| 0x02 | stop streaming |
| 0x18 | key frame please |
| 0x26 | args[0]=fps (1..59), args[1]=res code (1..5) |
| 0x12 | key: args u32==1, data[0]=1 PgDn, 2 PgUp, 3 Esc |

## 8. Session flow (host) **[obs, FUN_0059b530]**

1. Open HID, poll flag 1, `seq=1`; wait link state >= 5.
2. Query status; setup sets (4/0x27, 4/0x11, 3/0x0C, 4/0x17, 4/0x24, 4/0x14, 4/0x0E).
3. 4/0x01 send request (retry up to 5x) -> fps, res.
4. Start capture + encoder, 4/0x0D size, 3/0x21 cursor mode.
5. Loop: type 1 per NAL (and type 2 audio); when `IN[0x12]==1` fetch and act on request.
6. Stop: 4/0x02, 3/0x21 = 0.

## 9. Linux sender

`usbdisplay.py` implements the above (x11grab + x264 baseline, MP3 audio, forced IDR, cursor
position in polls, presenter keys). Not implemented: touch/mouse mapping of the sink's input.
Cursor: `3/0x21=1`, then each poll carries `byte9=0`, x, y as BE16 at 10..13, unscaled, relative
to the grabbed area's origin; Windows omits it when x < origin **[obs]**. Mouse mode on does not
disturb video **[hw]**. Keys: `0x12` request, `args[0:4]`==1 LE, `args[4]` 1/2/3 -> PgDn/PgUp/Esc
(`keybd_event` VK_NEXT/VK_PRIOR/VK_ESCAPE); the sender injects them with XTEST **[obs, X11 tested]**.
No other key path **[hw]**: the HID descriptor has no keyboard or consumer-control page; with
letters, Enter, arrows and media keys pressed, the dongle sent no request, button change or extra
report. Only the three presenter keys exist.
Sink mouse/touch (reports 2, 3) arrive as a normal evdev absolute device; X maps it to the whole
screen, so it only matches a full-screen grab **[inf]**.
`selftest` checks framing against a fake dongle. `99-usbdisplay.rules` gives `plugdev` access to hidraw.
Verified on hardware (FW V2.4.7, 1080p25 via HDMI grabber): handshake, video, stop.

## 10. Open items

- Capture real traffic (usbmon + Wireshark) to confirm framing, `n`, padding, IN layout.
- Start-up takes ~3-4 s (link-up state 0->5, then receiver switches input); ffmpeg start is ~1 s of that.
- Which setup commands are mandatory; exact meaning of 4/0x0D data.
- Audio (type 2), touch/mouse reports, Launcher.exe (second path?).
