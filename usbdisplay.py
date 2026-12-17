#!/usr/bin/env python3
"""Linux sender for pangn USBDisplay (efef:0036). Protocol: PROTOCOL.md.

  usbdisplay.py probe              poll status once
  usbdisplay.py watch [--wait S]   reset + poll, print link state changes
  usbdisplay.py send [options]     handshake + stream X11 screen (+ --audio)
  usbdisplay.py selftest           fake dongle + test pattern, no hardware

Video: ffmpeg grab -> x264 via PyAV (forced IDR on dongle request); --cli-encoder = plain ffmpeg.
"""
import argparse
import contextlib
from fractions import Fraction
import glob
import os
import re
import select
import signal
import struct
import subprocess
import sys
import time
from enum import IntEnum

MAGIC = b"EZOB"
HID_ID = "HID_ID=0003:0000EFEF:00000036"


class Size(IntEnum):
    REPORT = 2048
    IN_REPORT = 64
    HEADER = 40
    FIRST_PAYLOAD = 2008
    NEXT_PAYLOAD = 2046
    CMD_BODY = 16
    CMD_DATA = 12
    MAX_MSG = 0x200000


class Msg(IntEnum):
    VIDEO = 1
    AUDIO = 2
    PING = 3
    CMD = 4


class Timeout(IntEnum):
    VIDEO = 2000
    CMD = 3000
    PING = 1000


class St(IntEnum):  # offsets in the 64 B IN report
    OK = 1
    VERSION = 8
    BUFS = 0x10
    DEVS = 0x11
    RESP = 0x12
    BUTTON = 0x18
    APPS = 0x20
    PING = 0x24
    CMDS = 0x2F
    KIND = 0x32
    CODE = 0x33
    ARGS = 0x34
    DATA = 0x38


class Btn(IntEnum):  # IN[BUTTON] bits; press = 0x5, held = 0x1, release = 0x8
    HELD = 1
    PRESS = 4
    RELEASE = 8
    LONG_MS = 1000


class Dev(IntEnum):  # IN[DEVS] thresholds
    PING_MIN = 2
    CMD_MIN = 5
    STREAM = 7


class Req(IntEnum):  # dongle -> host requests
    STOP = 0x02
    KEY = 0x12
    KEYFRAME = 0x18
    RATE = 0x26


class Key(IntEnum):  # IN[0x38] of a Req.KEY request (presenter buttons)
    PGDN = 1
    PGUP = 2
    ESC = 3


KEYSYM = {Key.PGDN: "Next", Key.PGUP: "Prior", Key.ESC: "Escape"}


class Cmd(IntEnum):  # (group, cmd) pairs; group in comment
    SEND_REQ = 0x01  # 4
    STOP_REQ = 0x02  # 4
    MDS_STATE = 0x09  # 3
    PLUG = 0x0C  # 3
    RECV_VER = 0x0E  # 4
    SIZE = 0x0D  # 4: u16 LE w, h
    PPT = 0x11  # 4
    OPT = 0x14  # 4
    RECV_IP = 0x17  # 4
    HOST_TYPE = 0x27  # 4
    NAME = 0x24  # 4
    MOUSE = 0x21  # 3: data[0]=1 send cursor pos in polls


class Mp3(IntEnum):  # matches the Windows app: LAME 44.1 kHz 128 kbit/s CBR joint stereo
    SAMPLES = 1152
    HZ = 44100
    KBPS = 128


MP3_KBPS = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
MP3_HZ = (44100, 48000, 32000, 0)
SINK = "usbdisplay"
PING_WANTED = 0x6C
H264_SKIP = (6, 9, 12)  # SEI, AUD, filler
NAL_IDR = 5
NAL_SPS = 7
NAL_PPS = 8
RES = {0: (1920, 1080), 1: (352, 240), 2: (480, 360), 3: (858, 480),
       4: (1280, 720), 5: (1920, 1080)}


T0 = time.monotonic()


def log(*a):
    print(f"[{time.monotonic() - T0:6.2f}]", *a, file=sys.stderr, flush=True)


def ms_of_day():
    t = time.time()
    lt = time.localtime(t)
    return ((lt.tm_hour * 60 + lt.tm_min) * 60 + lt.tm_sec) * 1000 + int(t % 1 * 1000)


def find_hidraw():
    for p in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            if HID_ID in open(p + "/device/uevent").read():
                return "/dev/" + os.path.basename(p)
        except OSError:
            pass
    return None


def hexs(b, n=64):
    return b[:n].hex(" ")


class Dongle:
    def __init__(self, path, verbose=False):
        self.fd = os.open(path, os.O_RDWR) if path else None
        self.verbose = verbose
        self.seq = 1
        self.st = bytes(Size.IN_REPORT)
        self.timed_out = False
        self.nacks = 0
        self.pos = None  # callable -> (x, y) | None; set while mouse mode is on
        self.clicks = self.long_presses = 0  # dongle button, counted from IN reports
        self._t_press = None

    # raw io
    def _write(self, b):
        if os.write(self.fd, bytes(b)) != len(b):
            raise OSError("short hidraw write")

    def _read_in(self, timeout=3.0):
        self.timed_out = True
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return None
            if not select.select([self.fd], [], [], left)[0]:
                return None
            d = os.read(self.fd, 4096)
            if d[:1] not in (b"\1", b"\2", b"\3"):  # mouse/touch are 2/3
                log(f"unexpected HID report id={d[0] if d else None} len={len(d)}", hexs(d, 24))
            if len(d) == Size.IN_REPORT and d[0] == 1:
                self._button(d[St.BUTTON])
                self.st = d
                self.timed_out = False
                if d[St.OK] != 1:
                    self.nacks += 1
                    if self.verbose:
                        log(f"NACK code={d[2]:#x}")
                elif self.verbose:
                    log("IN ", hexs(d))
                return d

    def _button(self, b):
        now = time.monotonic()
        if b & Btn.PRESS:
            self._t_press = now
        if b & Btn.RELEASE and self._t_press is not None:
            if (now - self._t_press) * 1000 < Btn.LONG_MS:
                self.clicks += 1
            else:
                self.long_presses += 1
            self._t_press = None

    # status accessors
    def u32(self, off):
        return struct.unpack_from("<I", self.st, off)[0]

    @property
    def devs(self):
        return self.st[St.DEVS]

    @property
    def bufs(self):
        return self.st[St.BUFS]

    # polling: 2048 B write, then one IN report
    def poll_report(self, flag=0):
        b = bytearray(b"\xe6" * Size.REPORT)
        b[0:4] = b"\x01\0\0\0"
        b[4:8] = MAGIC
        b[8] = flag
        pos = self.pos() if self.pos else None
        if pos:  # host cursor, BE16 x,y relative to the grabbed area
            b[9] = 0
            b[10:14] = struct.pack(">HH", pos[0] & 0xFFFF, pos[1] & 0xFFFF)
        return b

    def poll(self, flag=0, timeout=3.0):
        self._write(self.poll_report(flag))
        r = self._read_in(timeout)
        return r is not None and r[St.OK] == 1

    def recover(self):
        """Un-wedge a dongle stuck mid-message (killed sender): pad with polls until it answers."""
        limit = Size.MAX_MSG // Size.NEXT_PAYLOAD + 8
        for i in range(limit):
            self.poll(0, 0.3 if i == 0 else 0.02)
            if not self.timed_out:
                if i:
                    log(f"dongle was mid-message, recovered after {i} filler reports")
                return True
        log("dongle not answering")
        return False

    def wait_ready(self, mtype, timeout_ms):
        end = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < end:
            if not self.poll():
                if self.timed_out:
                    return False
                time.sleep(0.002)  # dongle busy (NACK): retry
                continue
            if mtype in (Msg.VIDEO, Msg.AUDIO):
                if self.devs != Dev.STREAM:
                    return False
            elif mtype == Msg.PING:
                if self.devs < Dev.PING_MIN:
                    return False
            elif self.devs < Dev.CMD_MIN:
                return False
            if self.bufs and (mtype < Msg.PING or self.bufs & 1):
                return True
            time.sleep(0.001)
        self.poll(1)
        return False

    def reset(self):
        self.recover()
        ok = self.poll(1)
        self.seq = 1
        return ok

    # messages
    def build(self, mtype, payload, timeout_ms):
        n = len(payload)
        extra = max(n - Size.FIRST_PAYLOAD, 0)
        count = 1 + -(-extra // Size.NEXT_PAYLOAD)
        first = bytearray(Size.REPORT)
        first[0] = 1
        first[1:4] = count.to_bytes(3, "big")
        first[4:8] = MAGIC
        struct.pack_into("<II", first, 8, n, self.seq)
        struct.pack_into("<III", first, 24, timeout_ms, mtype, 0xFFFFFFFF)
        first[Size.HEADER:Size.HEADER + min(n, Size.FIRST_PAYLOAD)] = payload[:Size.FIRST_PAYLOAD]
        reports = [first]
        rest = payload[Size.FIRST_PAYLOAD:]
        for i in range(0, len(rest), Size.NEXT_PAYLOAD):
            r = bytearray(Size.REPORT)
            r[0], r[1] = 1, 0xFF
            chunk = rest[i:i + Size.NEXT_PAYLOAD]
            r[2:2 + len(chunk)] = chunk
            reports.append(r)
        return reports

    def send(self, mtype, payload, timeout_ms):
        if len(payload) > Size.MAX_MSG:
            return False
        if not self.wait_ready(mtype, timeout_ms):
            return False
        if mtype == Msg.PING:
            self.seq = 1
        reports = self.build(mtype, payload, timeout_ms)
        self.seq += 1
        for r in reports:
            self._write(r)
        ack = self._read_in()
        return ack is not None and ack[St.OK] == 1

    def ping(self):
        return self.send(Msg.PING, b"\0", Timeout.PING)

    def video(self, nal, pts_ms, t_cap):
        now = ms_of_day()
        hdr = struct.pack(">7I", len(nal) + 24, 0, t_cap, t_cap, now, now, pts_ms & 0xFFFFFFFF)
        return self.send(Msg.VIDEO, hdr + nal, Timeout.VIDEO)

    def audio(self, frame, pts_ms):
        hdr = struct.pack(">II", len(frame) + 4, pts_ms & 0xFFFFFFFF)
        return self.send(Msg.AUDIO, hdr + frame, Timeout.VIDEO)

    # commands (type 4, 16 B body, answer in IN[0x30..])
    def xfer(self, body):
        if not self.send(Msg.CMD, body, Timeout.CMD):
            if self.u32(St.PING) == PING_WANTED:
                self.ping()
            return False
        end = time.monotonic() + Timeout.CMD / 1000
        while time.monotonic() < end:
            if not self.poll():
                if self.timed_out:
                    return False
                time.sleep(0.002)
                continue
            if self.bufs & 1 and self.u32(St.APPS) == 1 and self.st[St.CMDS] == 1:
                return True
            time.sleep(0.005)
        return False

    def query(self, cmd=Cmd.SEND_REQ):
        body = bytes([4, 1, 3, cmd]) + bytes(Size.CMD_DATA)
        if not self.xfer(body):
            return None
        s = self.st
        if (s[St.KIND], s[St.CODE], s[St.ARGS], s[St.ARGS + 1], s[St.ARGS + 2]) != (4, 1, 4, 1, cmd):
            return None
        return bytes(s[St.DATA:])

    def target(self):
        q = self.query(1)
        if not q:
            return None
        return q[4] if q[0] == 4 else q[6] if q[0] == 6 else None

    def set(self, group, cmd, data=b""):
        t = self.target()
        if t is None:
            return None
        body = bytes([t, group, 1, cmd]) + data.ljust(Size.CMD_DATA, b"\0")[:Size.CMD_DATA]
        if not self.xfer(body):
            return None
        s = self.st
        if (s[St.KIND], s[St.CODE], s[St.ARGS], s[St.ARGS + 1], s[St.ARGS + 2]) != (2, 1, t, group, cmd):
            return None
        return bytes(s[St.DATA:])

    def fetch_request(self):
        body = bytes([4, 1, 3, 3]) + bytes(Size.CMD_DATA)
        if not self.xfer(body):
            return None, b""
        return self.st[St.CODE], bytes(self.st[St.ARGS:St.ARGS + 12])

    def describe(self):
        s = self.st
        ver = s[St.VERSION:St.VERSION + 10].split(b"\0")[0].decode("ascii", "replace")
        return f"fw={ver!r} bufs={s[St.BUFS]:#x} devs={s[St.DEVS]} resp={s[St.RESP]}"


class NalSplitter:
    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        self.buf += data
        out = []
        while True:
            i = self.buf.find(b"\0\0\1")
            if i < 0:
                break
            j = self.buf.find(b"\0\0\1", i + 3)
            if j < 0:
                del self.buf[:i]
                break
            out.append(bytes(self.buf[i + 3:j]).rstrip(b"\0"))
            del self.buf[:j]
        return out


def video_input(a, fps):
    sw, sh, ox, oy = a.src
    if a.source == "testsrc":
        return ["-re", "-f", "lavfi", "-i", f"testsrc2=size={sw}x{sh}:rate={fps}"]
    return ["-f", "x11grab", "-framerate", str(fps), "-draw_mouse", "1",
            "-video_size", f"{sw}x{sh}", "-i", f"{a.display}+{ox},{oy}"]


def split_annexb(b):
    """All NAL units of one Annex-B access unit (start codes stripped)."""
    pos = []
    i = b.find(b"\0\0\1")
    while i >= 0:
        pos.append(i)
        i = b.find(b"\0\0\1", i + 3)
    ends = pos[1:] + [len(b)]
    return [b[p + 3:e].rstrip(b"\0") for p, e in zip(pos, ends)]


class Encoder:
    """ffmpeg CLI x264 (fallback): cannot force key frames."""

    def __init__(self, a, w, h, fps):
        self.a, self.w, self.h, self.fps = a, w, h, fps
        self.split = NalSplitter()
        inp = video_input(a, fps)
        br = int(a.bitrate * 1_000_000)
        gop = max(fps * a.gop, 1)
        cmd = ["ffmpeg", "-loglevel", "error", "-nostdin", *inp,
               "-vf", f"scale={w}:{h},format=yuv420p",
               "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
               "-profile:v", "baseline", "-bf", "0", "-g", str(gop),
               "-b:v", str(br), "-maxrate", str(br), "-bufsize", str(br // 8),
               "-x264-params", f"repeat-headers=1:aud=0:scenecut=0:keyint={gop}:min-keyint={gop}:slices=1:sliced-threads=0",
               "-f", "h264", "-"]
        self.p = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=0)
        self.fd = self.p.stdout.fileno()

    def read(self):
        d = os.read(self.fd, 1 << 16)
        return self.split.feed(d) if d else None

    def force_key(self):
        return False

    def stop(self):
        self.p.kill()
        self.p.wait()


class AvEncoder:
    """ffmpeg grabs raw I420; x264 runs in-process via PyAV so IDRs can be forced."""

    def __init__(self, a, w, h, fps):
        import av
        import numpy
        self.np, self.av = numpy, av
        self.w, self.h = w, h
        self.size = w * h * 3 // 2
        self.buf, self.n, self.force = bytearray(), 0, False
        br = int(a.bitrate * 1_000_000)
        gop = max(fps * a.gop, 1)
        c = av.CodecContext.create("libx264", "w")
        c.width, c.height, c.pix_fmt = w, h, "yuv420p"
        c.time_base, c.framerate = Fraction(1, fps), Fraction(fps, 1)
        c.bit_rate, c.gop_size, c.max_b_frames, c.thread_count = br, gop, 0, 1  # 1 thread: no delay
        c.options = {"preset": "ultrafast", "tune": "zerolatency", "profile": "baseline",
                     "forced-idr": "1", "maxrate": str(br), "bufsize": str(br // 8),
                     "x264-params": f"repeat-headers=1:aud=0:scenecut=0:keyint={gop}:min-keyint={gop}:slices=1:sliced-threads=0"}
        c.open()
        self.ctx = c
        cmd = ["ffmpeg", "-loglevel", "error", "-nostdin", *video_input(a, fps),
               "-vf", f"scale={w}:{h},format=yuv420p", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-"]
        self.p = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=0)
        self.fd = self.p.stdout.fileno()

    def read(self):
        d = os.read(self.fd, min(self.size - len(self.buf), 1 << 20))
        if not d:
            return None
        self.buf += d
        out = []
        while len(self.buf) >= self.size:
            raw = bytes(self.buf[:self.size])
            del self.buf[:self.size]
            out += self._encode(raw)
        return out

    def _encode(self, raw):
        arr = self.np.frombuffer(raw, self.np.uint8).reshape(self.h * 3 // 2, self.w)
        f = self.av.VideoFrame.from_ndarray(arr, format="yuv420p")
        f.pts, self.n = self.n, self.n + 1
        if self.force:
            f.pict_type = self.av.video.frame.PictureType.I
            self.force = False
        return [n for pkt in self.ctx.encode(f) for n in split_annexb(bytes(pkt))]

    def force_key(self):
        self.force = True
        return True

    def stop(self):
        self.p.kill()
        self.p.wait()


def make_encoder(a, w, h, fps):
    if not a.cli_encoder:
        try:
            return AvEncoder(a, w, h, fps)
        except ImportError:
            log("python3-av/numpy missing: key frame requests cannot be honoured")
    return Encoder(a, w, h, fps)


class Mp3Splitter:
    """Cuts an MPEG1 layer III stream into frames."""

    def __init__(self):
        self.buf = bytearray()

    @staticmethod
    def frame_len(h):
        if h[0] != 0xFF or (h[1] & 0xFE) != 0xFA:
            return 0
        kbps, hz = MP3_KBPS[h[2] >> 4], MP3_HZ[(h[2] >> 2) & 3]
        if not kbps or not hz:
            return 0
        return 144000 * kbps // hz + ((h[2] >> 1) & 1)

    def feed(self, data):
        b = self.buf
        b += data
        out = []
        while len(b) >= 4:
            n = self.frame_len(b)
            if not n:
                j = b.find(b"\xff", 1)
                del b[:j if j > 0 else len(b)]
                continue
            if len(b) < n:
                break
            out.append(bytes(b[:n]))
            del b[:n]
        return out


class AudioEncoder:
    def __init__(self, source):
        if source == "testtone":
            inp = ["-re", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100"]
        else:
            inp = ["-f", "pulse", "-fragment_size", "2048", "-i", source]
        cmd = ["ffmpeg", "-loglevel", "error", "-nostdin", *inp,
               "-ac", "2", "-ar", str(int(Mp3.HZ)), "-c:a", "libmp3lame",
               "-b:a", f"{int(Mp3.KBPS)}k", "-compression_level", "3", "-joint_stereo", "1",
               "-write_xing", "0", "-id3v2_version", "0", "-flush_packets", "1",
               "-f", "mp3", "-"]
        self.p = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=0)
        self.fd = self.p.stdout.fileno()
        self.split = Mp3Splitter()

    def read(self):
        d = os.read(self.fd, 1 << 14)
        return self.split.feed(d) if d else None

    def stop(self):
        self.p.kill()
        self.p.wait()


class AudioClock:
    """PTS in ms on the video clock: frame counter anchored to wall time."""

    def __init__(self, delay_ms):
        self.delay, self.base, self.n = delay_ms, None, 0

    def pts(self, now_ms):
        now_ms -= self.delay
        if self.base is None:
            self.base = now_ms
        p = self.base + self.n * Mp3.SAMPLES * 1000 / Mp3.HZ
        self.n += 1
        if now_ms - p > 200:  # fell behind: jump forward; never go back
            self.base += now_ms - p
        return max(int(p), 0)


def pactl(*args):
    try:
        r = subprocess.run(["pactl", *args], capture_output=True, text=True)
    except OSError:
        return None
    return r.stdout.strip() if r.returncode == 0 else None


class VirtualSink:
    """Null sink 'usbdisplay' (like Virtual Audio Cable); optionally the default output."""

    def __init__(self, route=True):
        self.route, self.module, self.prev = route, None, None

    def __enter__(self):
        sinks = pactl("list", "short", "sinks") or ""
        if any(l.split("\t")[1:2] == [SINK] for l in sinks.splitlines()):  # leftover of a killed run: adopt
            for l in (pactl("list", "short", "modules") or "").splitlines():
                if "module-null-sink" in l and f"sink_name={SINK}" in l:
                    self.module = l.split("\t")[0]
        else:
            self.module = pactl("load-module", "module-null-sink", f"sink_name={SINK}",
                                "sink_properties=device.description=USBDisplay",
                                "channels=2", "rate=48000")
            if self.module is None:
                sys.exit("cannot create virtual sink (is pactl/pipewire-pulse running?)")
            log(f"virtual sink '{SINK}' created")
        if self.route:
            self.prev = pactl("get-default-sink")
            if self.prev == SINK:  # stale from a killed run: pick a real output instead
                real = [l.split("\t")[1] for l in sinks.splitlines() if l.split("\t")[1:2] and l.split("\t")[1] != SINK]
                self.prev = real[0] if real else None
            pactl("set-default-sink", SINK)
            log(f"default output: {SINK} (was {self.prev})")
        return SINK + ".monitor"

    def __exit__(self, *exc):
        if self.route and self.prev and self.prev != SINK and pactl("get-default-sink") == SINK:
            pactl("set-default-sink", self.prev)
            log("default output restored:", self.prev)
        if self.module:
            pactl("unload-module", self.module)
            log("virtual sink removed")


def key_for(args):
    """X keysym name for a Req.KEY request (args[0:4] LE == 1, args[4] = key), else None."""
    if len(args) > 4 and struct.unpack_from("<I", args)[0] == 1:
        try:
            return KEYSYM.get(Key(args[4]))
        except ValueError:
            return None
    return None


class HostInput:
    """X11 side of input: cursor position for polls, key presses for dongle requests."""

    def __init__(self, display, origin):
        from Xlib import X, XK, display as xdisplay
        from Xlib.ext import xtest
        self.X, self.XK, self.xtest = X, XK, xtest
        self.dpy = xdisplay.Display(display)
        self.root = self.dpy.screen().root
        self.ox, self.oy = origin
        if not self.dpy.has_extension("XTEST"):
            raise RuntimeError("X server has no XTEST extension")

    def cursor(self):
        p = self.root.query_pointer()
        if p.root_x < self.ox:
            return None
        return p.root_x - self.ox, p.root_y - self.oy

    def key(self, keysym_name):
        code = self.dpy.keysym_to_keycode(self.XK.string_to_keysym(keysym_name))
        if not code:
            return False
        for ev in (self.X.KeyPress, self.X.KeyRelease):
            self.xtest.fake_input(self.dpy, ev, code)
        self.dpy.sync()
        return True


def parse_grab(s):
    m = re.fullmatch(r"(\d+)x(\d+)\+(\d+)\+(\d+)", s)
    if not m:
        sys.exit("bad --grab, want WxH+X+Y")
    return tuple(int(x) for x in m.groups())


def default_grab():
    try:
        out = subprocess.run(["xrandr"], capture_output=True, text=True).stdout
    except OSError:
        return (1920, 1080, 0, 0)
    for pat in (r" connected primary (\d+)x(\d+)\+(\d+)\+(\d+)", r" connected (\d+)x(\d+)\+(\d+)\+(\d+)"):
        m = re.search(pat, out)
        if m:
            return tuple(int(x) for x in m.groups())
    return (1920, 1080, 0, 0)


def out_size(res, src):
    w, h = RES.get(res, RES[4])
    return min(w, src[0]) & ~1, min(h, src[1]) & ~1


def end_session(d, wait=5.0):
    """Stop a stale/previous session so the dongle drops from sharing (7) to connected (6)."""
    if d.set(4, Cmd.STOP_REQ, b"\0") is not None:
        d.set(3, Cmd.MOUSE, b"\0")
    end = time.monotonic() + wait
    while time.monotonic() < end:
        d.poll()
        if d.devs != Dev.STREAM:
            return True
        time.sleep(0.1)
    return False


def connect(d, a):
    d.reset()
    if d.timed_out:
        sys.exit("dongle not answering; unplug and replug it")
    log("status:", d.describe())
    end = time.monotonic() + a.wait
    while d.devs < Dev.CMD_MIN:
        if time.monotonic() > end:
            sys.exit(f"sink not ready (devs={d.devs}); is the receiver connected?")
        time.sleep(0.5)
        d.poll()
    log("ready:", d.describe())
    if d.devs == Dev.STREAM:
        log("stale session, stopping it:", "ok" if end_session(d) else "still sharing")
    q = d.query(1)
    log("query:", hexs(q) if q else None)
    if not a.minimal:
        for g, c, data in ((4, Cmd.HOST_TYPE, b""), (4, Cmd.PPT, b""), (3, Cmd.PLUG, b"\1"),
                           (4, Cmd.RECV_IP, b""), (4, Cmd.NAME, b"linux"),
                           (4, Cmd.OPT, b"\1\1"), (4, Cmd.RECV_VER, b"")):
            r = d.set(g, c, data)
            log(f"cmd {g}/{c:#x}:", hexs(r, 16) if r else "fail")
    fps, res = a.fps, a.res
    for _ in range(5):
        r = d.set(4, Cmd.SEND_REQ)
        if r:
            log("send-req ok:", hexs(r, 8))
            if not a.fps_set and 0 < r[0] < 60:
                fps = r[0]
            if not a.res_set and 0 < r[1] < 6:
                res = r[1]
            break
        log("send-req no answer, ending session and retrying")
        end_session(d, 2.0)
    else:
        log("send-req failed, continuing with defaults")
    return fps, res


def requested(a, fps, res, args):
    """Dongle's rate/res request; explicit --fps/--res win, invalid values keep the current ones."""
    nf = args[0] if 0 < args[0] < 60 and not a.fps_set else fps
    nr = args[1] if 0 < args[1] < 6 and not a.res_set else res
    return nf, nr


def announce(d, w, h, hin=None):
    r = d.set(4, Cmd.SIZE, struct.pack("<HH", w, h))
    log(f"size {w}x{h}:", "ok" if r is not None else "fail")
    d.set(3, Cmd.MOUSE, b"\1" if hin else b"\0")
    d.pos = hin.cursor if hin else None


def stream(d, a, fps, res, seconds=None, audio_src=None, hin=None):
    w, h = out_size(res, a.src)
    announce(d, w, h, hin)
    for _ in range(4):  # initial dongle request: serve it before audio/video start flowing
        d.poll()
        if d.st[St.RESP] != 1:
            break
        code, args = d.fetch_request()
        if code == Req.RATE and requested(a, fps, res, args) != (fps, res):
            fps, res = requested(a, fps, res, args)
            w, h = out_size(res, a.src)
            announce(d, w, h, hin)
        log("initial request", code, args[:2].hex())
    enc = make_encoder(a, w, h, fps)
    aenc = AudioEncoder(audio_src) if audio_src else None
    clock, afails, started, last_key = AudioClock(a.audio_delay), 0, False, 0.0
    btn = d.st[St.BUTTON]
    d.clicks = 0
    log(f"streaming {w}x{h}@{fps} {a.bitrate} Mbit/s" + (f" + audio from {audio_src}" if aenc else ""))
    t0, sps, pps, fails, need_idr = time.monotonic(), None, None, 0, False
    try:
        while seconds is None or time.monotonic() - t0 < seconds:
            fds = [enc.fd] + ([aenc.fd] if aenc else [])
            ready = select.select(fds, [], [], 0.2)[0]
            if aenc and aenc.fd in ready:
                frames = aenc.read()
                if frames is None:
                    log("audio encoder exited, continuing without audio")
                    aenc.stop()
                    aenc = None
                    frames = []
                for f in frames:
                    if not started:  # hold audio until video is out
                        continue
                    if d.audio(f, clock.pts((time.monotonic() - t0) * 1000)):
                        afails = 0
                    else:
                        afails += 1
                        if afails in (1, 50, 500):
                            log(f"audio send failed ({afails} in a row)")
            nals = []
            if enc.fd in ready:
                nals = enc.read()
                if nals is None:
                    sys.exit("encoder exited")
            for nal in nals:
                t = nal[0] & 0x1F
                if t in H264_SKIP:
                    continue
                if t == NAL_SPS:
                    sps = b"\0\0\0\1" + nal
                elif t == NAL_PPS:
                    pps = b"\0\0\0\1" + nal
                if need_idr and t != NAL_IDR and t not in (NAL_SPS, NAL_PPS):
                    continue
                data = b"\0\0\0\1" + nal
                if t == NAL_IDR:
                    need_idr = False
                    if a.bundle_idr and sps and pps:
                        data = sps + pps + data
                pts = int((time.monotonic() - t0) * 1000)
                if d.video(data, pts, ms_of_day()) or d.video(data, pts, ms_of_day()):
                    fails = 0
                    started = True
                else:
                    fails += 1
                    log("send failed", fails)
                    if fails > 3:
                        sys.exit("too many send failures")
                    d.reset()
                    enc.force_key()
                    need_idr = True
            if d.st[St.RESP] == 1:
                code, args = d.fetch_request()
                if code == Req.STOP:
                    log("dongle requested stop")
                    break
                if code == Req.KEYFRAME:
                    if time.monotonic() - last_key > 0.5:
                        last_key = time.monotonic()
                        log("key frame requested:", "forcing IDR" if enc.force_key() else "next GOP (no PyAV)")
                elif code == Req.RATE:
                    nf, nr = requested(a, fps, res, args)
                    if (nf, nr) == (fps, res):
                        log("rate/res unchanged")
                        continue
                    log(f"rate/res change fps={nf} res={nr}")
                    fps, res = nf, nr
                    enc.stop()
                    w, h = out_size(res, a.src)
                    announce(d, w, h, hin)
                    enc = make_encoder(a, w, h, fps)
                    need_idr = True
                elif code == Req.KEY:
                    name = key_for(args)
                    log("key press request", args.hex(), "->", name)
                    if name and hin:
                        hin.key(name)
                else:
                    log(f"unhandled request {code:#x}", args.hex())
            if d.st[St.BUTTON] != btn:
                btn = d.st[St.BUTTON]
                log(f"dongle button state {btn:#x}")
            if a.click_stops and d.clicks:
                log("dongle button click: stopping")
                break
    finally:
        enc.stop()
        if aenc:
            aenc.stop()
        d.pos = None
        d.recover()
        d.set(4, Cmd.STOP_REQ, b"\0")
        d.set(3, Cmd.MOUSE, b"\0")


class FakeDongle(Dongle):
    """Emulates the IN side and reassembles OUT messages for testing."""

    def __init__(self, verbose=False):
        super().__init__(None, verbose)
        self.msgs, self._q, self._left, self._hdr = [], [], 0, None
        self._pending, self._cmd_state = bytearray(), None

    def _in(self, **kw):
        s = bytearray(Size.IN_REPORT)
        s[0], s[1] = 1, 1
        s[St.BUFS], s[St.DEVS] = 3, 7
        s[St.VERSION:St.VERSION + 5] = b"1.2.3"
        for k, v in kw.items():
            s[k] = v
        return bytes(s)

    def _write(self, b):
        b = bytes(b)
        assert len(b) == Size.REPORT and b[0] == 1
        if self._left:
            assert b[1] == 0xFF or b[4:8] == MAGIC  # polls pad a wedged message
            self._pending += b[2:]
            self._left -= 1
        elif b[4:8] == MAGIC and b[32:36] == b"\xff" * 4:
            n = int.from_bytes(b[1:4], "big")
            ln, seq = struct.unpack_from("<II", b, 8)
            self._hdr = (struct.unpack_from("<I", b, 28)[0], ln, seq, n)
            self._pending = bytearray(b[Size.HEADER:])
            self._left = n - 1
        else:  # poll
            self._q.append(self._cmd_state or self._in())
            return
        if not self._left:
            mtype, ln, seq, n = self._hdr
            payload = bytes(self._pending[:ln])
            self.msgs.append((mtype, seq, n, payload))
            self._q.append(self._in())
            if mtype == Msg.CMD:
                self._cmd_reply(payload)

    def _cmd_reply(self, body):
        t, g, k, c = body[:4]
        s = bytearray(self._in())
        s[St.APPS], s[St.CMDS] = 1, 1
        if k == 3:
            s[St.KIND], s[St.CODE] = 4, 1
            s[St.ARGS:St.ARGS + 3] = bytes([4, 1, c])
            s[St.DATA:St.DATA + 8] = bytes([4, 0, 0, 0, 9, 0, 0, 0])
        else:
            s[St.KIND], s[St.CODE] = 2, 1
            s[St.ARGS:St.ARGS + 3] = bytes([t, g, c])
            if c == Cmd.SEND_REQ:
                s[St.DATA:St.DATA + 2] = bytes([30, 3])
        self._cmd_state = bytes(s)

    def _read_in(self, timeout=0):
        self.timed_out = not self._q
        if not self._q:
            return None
        self.st = self._q.pop(0)
        return self.st


def selftest(a):
    a.source, a.src, a.display = "testsrc", (640, 360, 0, 0), ":0"
    a.bitrate, a.gop, a.bundle_idr, a.minimal = 1.0, 1, True, False
    a.fps_set = a.res_set = True
    a.audio_delay = 0
    d = FakeDongle(a.verbose)
    fps, res = connect(d, a)
    d.st = d._in()
    stream(d, a, 15, 1, seconds=3, audio_src="testtone")
    video = [m for m in d.msgs if m[0] == Msg.VIDEO]
    cmds = [m for m in d.msgs if m[0] == Msg.CMD]
    assert video, "no video messages"
    seqs = [m[1] for m in d.msgs]
    assert seqs == sorted(seqs), "sequence not monotonic"
    big = 0
    for _, seq, n, p in video:
        inner, zero = struct.unpack_from(">II", p)
        assert zero == 0 and inner == len(p) - 4, (inner, len(p))
        assert p[28:32] == b"\0\0\0\1", "missing start code"
        exp = 1 + -(-max(len(p) - Size.FIRST_PAYLOAD, 0) // Size.NEXT_PAYLOAD)
        assert n == exp, (n, exp)
        big += n > 1
    audio = [m for m in d.msgs if m[0] == Msg.AUDIO]
    assert len(audio) > 60, f"too few audio msgs: {len(audio)}"
    last = None
    for _, seq, n, p in audio:
        inner, pts = struct.unpack_from(">II", p)
        frame = p[8:]
        assert inner == len(p) - 4 and n == 1, (inner, len(p), n)
        assert frame[:2] == b"\xff\xfb" and len(frame) in (417, 418), (frame[:4].hex(), len(frame))
        assert last is None or pts >= last, "audio pts not monotonic"
        last = pts
    span = (struct.unpack_from(">II", audio[-1][3])[1] - struct.unpack_from(">II", audio[0][3])[1]) / (len(audio) - 1)
    assert 25 < span < 27.5, f"audio pts step {span:.2f} ms"
    seqs = [m[1] for m in d.msgs]
    assert seqs == sorted(seqs), "sequence not monotonic"
    enc = make_encoder(a, 320, 180, 15)
    assert isinstance(enc, AvEncoder), "PyAV encoder not used"
    types, forced_at = [], None
    t_end = time.monotonic() + 6
    while time.monotonic() < t_end and len(types) < 60:
        for nal in enc.read() or []:
            t = nal[0] & 31
            if t in (1, 5):
                types.append(t)
                if len(types) == 4:
                    enc.force_key()
                    forced_at = len(types)
    enc.stop()
    assert 5 in types[forced_at:forced_at + 3], f"forced IDR missing: {types[:12]}"
    pr = Dongle(None)
    assert pr.poll_report(1)[8] == 1 and pr.poll_report()[10:14] == b"\xe6" * 4
    pr.pos = lambda: (1234, 45)
    r = pr.poll_report()
    assert r[9] == 0 and r[10:14] == bytes([0x04, 0xD2, 0, 45]) and r[14] == 0xE6, r[:16].hex()
    pr.pos = lambda: (-1, -2)
    assert pr.poll_report()[10:14] == b"\xff\xff\xff\xfe"
    assert key_for(bytes([1, 0, 0, 0, 1])) == "Next" and key_for(bytes([1, 0, 0, 0, 2])) == "Prior"
    assert key_for(bytes([1, 0, 0, 0, 3])) == "Escape" and key_for(bytes([1, 0, 0, 0, 9])) is None
    assert key_for(bytes([2, 0, 0, 0, 1])) is None
    w = FakeDongle()
    w._write(w.build(Msg.VIDEO, bytes(200000), Timeout.VIDEO)[0])  # first report only: wedged
    assert not w._q
    w.fd = None
    assert w.recover() and not w.timed_out, "recover failed"
    assert w.poll(), "dongle still wedged after recover"
    log(f"selftest ok: {len(video)} video ({big} multi-report), {len(audio)} audio (step {span:.1f} ms), {len(cmds)} commands")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("cmd", choices=("probe", "watch", "send", "selftest"))
    ap.add_argument("--dev", help="hidraw path (default: autodetect)")
    ap.add_argument("--display", default=os.environ.get("DISPLAY", ":0"))
    ap.add_argument("--grab", help="WxH+X+Y source area (default: primary output)")
    ap.add_argument("--source", choices=("x11", "testsrc"), default="x11")
    ap.add_argument("--fps", type=int, help="override dongle request")
    ap.add_argument("--res", type=int, help="resolution code 1..5, override dongle request")
    ap.add_argument("--bitrate", type=float, default=8.0, help="Mbit/s")
    ap.add_argument("--gop", type=int, default=1, help="key frame interval, seconds")
    ap.add_argument("--wait", type=float, default=30, help="seconds to wait for sink")
    ap.add_argument("--minimal", action="store_true", help="skip cosmetic setup commands")
    ap.add_argument("--bundle-idr", action="store_true", help="send SPS+PPS+IDR in one message like OpenH264 path")
    ap.add_argument("--click-stops", action="store_true", help="stop sharing on a dongle button click")
    ap.add_argument("--no-input", action="store_true", help="no cursor position in polls, no key injection")
    ap.add_argument("--cli-encoder", action="store_true", help="use plain ffmpeg x264 (no forced key frames)")
    ap.add_argument("--audio", action="store_true",
                    help="send desktop audio as MP3 via virtual sink 'usbdisplay' (made default output while running)")
    ap.add_argument("--audio-source", help="capture this existing pulse/pipewire source instead of the virtual sink")
    ap.add_argument("--no-route", action="store_true", help="with --audio: do not change the default output")
    ap.add_argument("--audio-delay", type=int, default=0, help="ms subtracted from audio PTS")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    a.fps_set, a.res_set = a.fps is not None, a.res is not None
    a.fps = a.fps or 30
    a.res = a.res or 4
    a.src = parse_grab(a.grab) if a.grab else default_grab()
    if a.cmd == "selftest":
        return selftest(a)
    path = a.dev or find_hidraw()
    if not path:
        sys.exit("dongle not found (efef:0036)")
    try:
        d = Dongle(path, a.verbose)
    except PermissionError:
        sys.exit(f"cannot open {path}: install 99-usbdisplay.rules or run as root")
    log("using", path)
    if a.cmd == "watch":
        d.reset()
        last, end = None, time.monotonic() + a.wait
        while time.monotonic() < end:
            if d.poll():
                cur = (d.devs, d.bufs, d.u32(St.APPS), d.st[St.RESP], d.st[St.CMDS], d.u32(St.BUTTON))
                if cur != last:
                    log(f"{time.strftime('%H:%M:%S')} devs={cur[0]} bufs={cur[1]:#x} "
                        f"apps={cur[2]} resp={cur[3]} cmds={cur[4]} btn={cur[5]:#x} | {hexs(d.st, 48)}")
                    last = cur
            time.sleep(0.02)
        return
    if a.cmd == "probe":
        ok = d.poll(0)
        log("poll ok" if ok else "poll failed", "|", d.describe())
        log("IN:", hexs(d.st))
        return
    signal.signal(signal.SIGINT, signal.default_int_handler)  # bg shells ignore it
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    fps, res = connect(d, a)
    hin = None
    if not a.no_input:
        try:
            hin = HostInput(a.display, a.src[2:])
        except Exception as e:  # no python-xlib / no X
            log("input disabled:", e)
    with contextlib.ExitStack() as stack:
        src = None
        if a.audio:
            src = a.audio_source or stack.enter_context(VirtualSink(not a.no_route))
        try:
            stream(d, a, fps, res, audio_src=src, hin=hin)
        except KeyboardInterrupt:
            log("stopped")


if __name__ == "__main__":
    main()
