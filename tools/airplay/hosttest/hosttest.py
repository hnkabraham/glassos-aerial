#!/usr/bin/env python3
"""Sends normal and hostile input to the screen-mirroring library, built for this computer with sanitizers.

    tools/airplay/hosttest/run.sh                                   builds the server, then runs every case
    python3 tools/airplay/hosttest/hosttest.py SERVER               the same with a server already built
    python3 tools/airplay/hosttest/hosttest.py SERVER --only NAME   one case (or several: a shell pattern, repeatable)
    python3 tools/airplay/hosttest/hosttest.py --list               the cases and what a correct receiver does in each

Every case gets a server of its own, on a free loopback port. It passes when the receiver did what the table says, no
sanitizer reported anything, the server stopped within STOP_SECS when told to, and it ended by itself with status 0.
Exit status 0 when every case passed, 1 otherwise. Standard library only.
"""
import argparse
import concurrent.futures
import fnmatch
import hashlib
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time

sys.dont_write_bytecode = True
from sender import (H265_PPS, H265_SPS, H265_VPS, PLIST, PPS, SPS, Answer, Ed25519, Problem, Sender,  # noqa: E402
                    cbc_encrypt, h264_config, h265_config, plistlib, stream_port, with_start_codes)

ANSWER_SECS = 3   # a second client's /info, with someone else misbehaving
STOP_SECS = 5     # each thread looks at its stop flag about once a second, the clock's every three
FATAL = re.compile(r"ERROR: AddressSanitizer|AddressSanitizer:DEADLYSIGNAL")   # UBSan's reports are not
IDR = b"\x65\x88\x84" + bytes(range(200))
SLICE = b"\x41\x9a\x24" + bytes(range(255, 100, -1))


class Server:
    """One run of hosttest_server, its events (stdout) and its log and sanitizer reports (stderr)."""

    def __init__(self, binary, pin=False):
        env = dict(os.environ, UBSAN_OPTIONS="print_stacktrace=0")
        # malloc returns NULL for an impossible size, as on the TV. Leaks are not checked: macOS cannot, and the
        # library has small ones in every session.
        env["ASAN_OPTIONS"] = "detect_leaks=0:allocator_may_return_null=1:abort_on_error=0:exitcode=99"
        self.binary, self.events, self.log = binary, [], []
        self.step = None  # which of a case's inputs is on its way, for the table
        self.changed = threading.Condition()
        self.process = subprocess.Popen([binary] + (["--pin"] if pin else []), stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                        errors="replace", env=env)
        self.readers = [threading.Thread(target=self._read, args=(pipe, lines), daemon=True)
                        for pipe, lines in ((self.process.stdout, self.events), (self.process.stderr, self.log))]
        for t in self.readers:
            t.start()
        self.port = int(self.wait("ready port=", 20).split("=")[1])

    def _read(self, pipe, lines):
        for line in pipe:
            with self.changed:
                lines.append(line.rstrip("\n"))
                self.changed.notify_all()

    def seen(self, text):
        """The first event that contains `text`, or None."""
        return next((e for e in list(self.events) if text in e), None)

    def wait(self, text, timeout=5, what=None):
        with self.changed:
            if not self.changed.wait_for(lambda: self.seen(text), timeout):
                raise Problem("wrong", what or f"no \"{text}\" from the receiver in {timeout} s")
            return self.seen(text)

    def crashed(self):
        return self.process.poll() is not None or any(FATAL.search(line) for line in list(self.log))

    def ended(self, timeout):
        try:
            self.process.wait(timeout)
        except subprocess.TimeoutExpired:
            return False
        for t in self.readers:
            t.join(5)
        return True

    def stop(self):
        """Tells the server to stop and waits for that. False when it does not."""
        try:
            self.process.stdin.write("stop\n")
            self.process.stdin.flush()
        except OSError:
            pass
        with self.changed:
            self.changed.wait_for(lambda: self.seen("stopped ms=") or self.crashed(), STOP_SECS)
        return bool(self.seen("stopped ms="))

    def kill(self):
        self.process.kill()
        self.ended(10)
        try:
            self.process.stdin.close()
        except OSError:
            pass  # a "stop" it never read

    def fairplay_key(self, keymsg, ekey):
        """The AES key FairPlay hides in a SETUP. A phone has it to begin with; here the library's code works it out."""
        out = subprocess.run([self.binary, "--fairplay-key", keymsg.hex(), ekey.hex()], capture_output=True, text=True,
                             check=True, env=dict(os.environ, ASAN_OPTIONS="detect_leaks=0"))
        return bytes.fromhex(out.stdout.strip())

    # ----- what the cases use -----

    def sender(self, **kw):
        return Sender(self.port, self.fairplay_key, **kw)

    def raw(self, data=b""):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        if data:
            s.sendall(data)
        return s

    def answers_info(self, timeout=ANSWER_SECS):
        """Another client asks for /info on a connection of its own and must get it."""
        s = self.sender()
        try:
            answer = s.request("GET", "/info", timeout=timeout)
            if answer.status != 200 or "deviceID" not in answer.plist():
                raise Problem("wrong", f"a second client's /info got {answer}")
        except Problem as e:
            raise Problem(e.kind, f"a second client: {e}") from None
        finally:
            s.close()

    def pin(self):
        return self.wait("pin code=").split("=")[1]

    def no_stream(self, answer=None):
        """Whatever was sent must not have opened a stream or handed out its ports."""
        time.sleep(0.2)
        if self.seen("mirror started") or self.seen("audio-format"):
            raise Problem("wrong", "it started a stream")
        if answer is not None and {"timingPort", "streams"} & answer.plist().keys():
            raise Problem("wrong", f"its SETUP answer ({answer}) hands out ports")


# ---------- the cases ----------

CASES = []


def case(name, expected, pin=False, args=()):
    def add(run):
        CASES.append((name, expected, pin, run, args))
        return run
    return add


STAYS_UP = "refuses it and goes on"


# (a) HTTP/1.1 with a CSeq header reaches the video hand-over's handlers, though that is switched off.

def http_request(server, method, url, body=b"", **kw):
    s = server.sender()
    try:
        s.request(method, url, body, protocol="HTTP/1.1", timeout=2, **kw)
    except Problem:
        pass  # no answer, as to a request without a CSeq, is as good as an error
    server.answers_info()
    if server.seen("hls "):
        raise Problem("wrong", "it passed the request on to the video player")


case("http-scrub", STAYS_UP, args=("POST", "/scrub?x"))(http_request)
case("http-rate", STAYS_UP, args=("POST", "/rate?x"))(http_request)
case("http-set-property", STAYS_UP, args=("PUT", "/setProperty?x"))(http_request)
case("http-fp-setup2", STAYS_UP, args=("POST", "/fp-setup2"))(http_request)
case("http-fp-setup2-short", STAYS_UP, args=("POST", "/fp-setup2", b"FPL"))(http_request)


@case("http-set-language", STAYS_UP)
def http_set_language(server):
    """The one property the library acts on, for a video that does not exist."""
    option = {"MediaSelectionOptionsName": "English", "MediaSelectionOptionsUnicodeLanguageIdentifier": "en"}
    http_request(server, "PUT", "/setProperty?selectedMediaArray",
                 plistlib.dumps({"value": [option]}, fmt=plistlib.FMT_BINARY), content_type=PLIST)


@case("http-play", "refuses it at once: video is off")
def http_play(server):
    """The answer to /play waits for a video player, and the server's only thread waits with it."""
    s = server.raw(b"POST /play HTTP/1.1\r\nCSeq: 1\r\nX-Apple-Session-ID: 1\r\nContent-Type: text/parameters\r\n"
                   b"Content-Length: 40\r\n\r\nContent-Location: http://127.0.0.1/a.mp4")
    server.answers_info()
    s.close()
    if server.seen("hls play"):
        raise Problem("wrong", "it handed the video to the player")


# (b) FairPlay modes: there are four, and the byte that names one is the sender's.

@case("fp-setup-modes", "answers modes 0 to 3 and refuses the others")
def fp_setup_modes(server):
    s = server.sender()
    for mode in range(256):
        server.step = f"mode {mode}"
        body = b"FPLY\3\1\1\0\0\0\0\4\2\0" + bytes([mode]) + b"\xbb"
        answer = s.request("POST", "/fp-setup", body, content_type="application/octet-stream")
        if mode < 4:
            if len(answer.body) != 142 or answer.body[:4] != b"FPLY" or answer.body[13] != mode:
                raise Problem("wrong", f"got {answer} and {len(answer.body)} bytes")
        elif sanitizer_report(server.log) or answer.body:
            raise Problem("wrong", f"got {answer} and {len(answer.body)} bytes")
        if not answer.status:  # it may hang up on a bad mode; the next one then needs a new connection
            s.close()
            s = server.sender()
    server.answers_info()


@case("fp-setup-message-mode-255", STAYS_UP, args=(255,))
@case("fp-setup-message-mode-4", STAYS_UP, args=(4,))
def fp_setup_message_mode(server, mode):
    """The second fp-setup message names the mode again, and SETUP uses it."""
    s = server.sender()
    s.info()
    s.pair_verify(s.pair_setup())
    s.fairplay()
    s.request("POST", "/fp-setup", b"FPLY\3\1\3\0\0\0\0\x98" + bytes([mode]) + bytes(151),
              content_type="application/octet-stream")
    s.keymsg = None
    s.setup()
    server.answers_info()


# (c) pair-verify with keys that have no shared secret.

@case("pair-verify-low-order-key", STAYS_UP,
      args=(bytes.fromhex("e0eb7a7c3b41b8ae1656e3faf19fc46ada098deb9c32b1fd866205165f49b800"),))
@case("pair-verify-zero-key", STAYS_UP, args=(bytes(32),))
def pair_verify_key(server, key):
    s = server.sender()
    s.pair_setup()
    answer = s.verify_start(key)
    if len(answer.body) == 96:
        raise Problem("wrong", "it accepted the key")
    server.answers_info()


# (d) SETUP and pair-setup-pin with fields that are too short or missing.

def bad_setup(server, change):
    s = server.sender()
    s.info()
    s.pair_verify(s.pair_setup())
    s.fairplay()
    answer = s.setup(change)
    server.no_stream(answer)
    server.answers_info()


case("setup-empty-keys", STAYS_UP, args=({"ekey": b"", "eiv": b""},))(bad_setup)
case("setup-short-ekey", STAYS_UP, args=({"ekey": bytes(10)},))(bad_setup)
case("setup-short-eiv", STAYS_UP, args=({"eiv": bytes(4)},))(bad_setup)
case("setup-eiv-only", STAYS_UP, args=({"ekey": None},))(bad_setup)
case("setup-ekey-only", STAYS_UP, args=({"eiv": None},))(bad_setup)


@case("setup-empty-body", STAYS_UP)
def setup_empty_body(server):
    s = server.sender()
    s.pair_verify(s.pair_setup())
    s.fairplay()
    server.no_stream(s.request("SETUP", "rtsp://127.0.0.1/1"))
    server.answers_info()


@case("setup-stream-first", STAYS_UP)
def setup_stream_first(server):
    """A mirror stream before the SETUP with its keys."""
    s = server.sender()
    s.pair_verify(s.pair_setup())
    if stream_port(s.setup_mirror()):
        raise Problem("wrong", "it named a data port")
    server.no_stream()
    server.answers_info()


@case("pin-empty-epk", STAYS_UP, pin=True, args=(b"",))
@case("pin-short-epk", STAYS_UP, pin=True, args=(b"\1\2\3",))
def pin_short_epk(server, value):
    """The last part of PIN pairing, after the right PIN, with an epk and authTag of a few bytes."""
    s = server.sender()
    s.ok("POST", "/pair-pin-start")
    s.pin_accepted(server.pin())
    answer = s.plist("POST", "/pair-setup-pin", {"epk": value, "authTag": value})
    if "epk" in answer.plist():
        raise Problem("wrong", "it accepted them")
    server.answers_info()


# (e) Requests that never end.

@case("big-body", "refuses the length before the body comes")
def big_body(server):
    waits = []
    for length in (1 << 30, (1 << 31) + 1, (1 << 32) + 1, (1 << 63) + 1, 1 << 65):
        s = server.sender()
        head = f"SET_PARAMETER /1 RTSP/1.0\r\nCSeq: 1\r\nContent-Type: image/jpeg\r\nContent-Length: {length}\r\n\r\n"
        try:
            answer = s.exchange(head.encode() + bytes(4096), "the headers", 2)
        except Problem:
            waits.append(str(length))
        else:
            if answer.status == 200:
                raise Problem("wrong", f"it accepted a body of {length} bytes")
        s.close()
    if waits:
        raise Problem("wrong", f"it waits for a body of {', '.join(waits)} bytes")
    server.answers_info()


@case("endless-header", "gives up within 2 MB")
def endless_header(server):
    s = server.sender()
    s.sock.sendall(b"GET /info RTSP/1.0\r\nCSeq: 1\r\nX-Long: ")
    s.sock.settimeout(20)
    try:
        for _ in range(32):
            s.sock.sendall(b"a" * 65536)
    except socket.timeout:
        raise Problem("hang", "it stopped reading, with the connection open") from None
    except OSError:
        return server.answers_info()  # closed on us, as it should be
    try:
        s.read_answer("2 MB of one header", 5)
    except Problem:
        raise Problem("wrong", "it took 2 MB of one header and waits for more") from None
    server.answers_info()


@case("long-header", "answers 431 or hangs up")
def long_header(server):
    """raop.c allows 1024 bytes for a value."""
    s = server.sender()
    answer = s.request("GET", "/info", headers={"X-Long": "a" * 60000})
    if answer.status == 200:
        raise Problem("wrong", "it answered as if nothing was wrong")
    server.answers_info()


@case("headers-in-limits", "answers as usual")
def headers_in_limits(server):
    """A long value, an empty one, and most of the 20 headers raop.c allows."""
    s = server.sender()
    s.ok("GET", "/info", headers={"X-Long": "a" * 900, "X-Empty": ""} | {f"X-Test-{n}": "1" for n in range(14)})
    s.ok("GET", "/info")


@case("long-url", "answers an error or hangs up")
def long_url(server):
    """The library reads 1024 bytes at a time: this URL goes on past the first of them."""
    s = server.sender()
    s.request("GET", "/" + "a" * 5000)
    server.answers_info()


# (f) Senders that stop in the middle.

def silent(server, data):
    s = server.raw(data)
    time.sleep(0.3)
    server.answers_info()
    if not server.stop():
        raise Problem("hang", f"stop did not return in {STOP_SECS} s with a silent client connected")
    s.close()


for count in range(1, 8):
    case(f"silent-after-{count}", "answers others, and stops when told", args=(b"GET /in"[:count],))(silent)
case("silent-in-header", "answers others, and stops when told", args=(b"GET /info RTSP/1.0\r\nCSe",))(silent)
case("silent-in-body", "answers others, and stops when told",
     args=(b"POST /pair-setup RTSP/1.0\r\nCSeq: 1\r\nContent-Length: 32\r\n\r\n123",))(silent)


@case("request-in-pieces", "answers it like a whole one")
def request_in_pieces(server):
    """TCP may cut a request anywhere, also within its first 8 bytes and right after the URL."""
    request = b"GET /info RTSP/1.0\r\nCSeq: 7\r\n\r\n"
    bad = []
    for cut in (3, 7, 9, 10, 14, 18, 25):
        s = server.sender()
        s.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.sock.sendall(request[:cut])
        time.sleep(0.1)
        try:
            answer = s.exchange(request[cut:], f"/info cut after {cut} bytes")
            if answer.status != 200 or "deviceID" not in answer.plist():
                bad.append(f"{cut} ({answer})")
        except Problem as e:
            bad.append(f"{cut} ({e})")
        s.close()
    if bad:
        raise Problem("wrong", f"no proper answer to /info cut after this many bytes: {', '.join(bad)}")


# (g) With a PIN, nothing starts a stream but the PIN or a device that gave it before.

NO_STREAM = "starts no stream without the PIN"


def try_stream(server, s):
    """Goes on to SETUP whatever the receiver answered so far. It may refuse at any step."""
    allowed(s.fairplay)
    first = s.setup()
    s.setup_mirror()
    s.plist("SETUP", "rtsp://127.0.0.1/1", {"streams": [{"type": 96, "ct": 8, "spf": 480, "controlPort": 1}]})
    server.no_stream(first)
    server.answers_info()


def allowed(step, *args):
    """A step a receiver may refuse, by an error status or by hanging up, but not by going silent."""
    try:
        step(*args)
    except Problem as e:
        if e.kind == "hang":
            raise


@case("pin-no-pairing", NO_STREAM, pin=True)
def pin_no_pairing(server):
    try_stream(server, server.sender())


@case("pin-legacy-pairing", NO_STREAM, pin=True)
def pin_legacy_pairing(server):
    """/pair-setup and /pair-verify, which need no PIN."""
    s = server.sender()
    allowed(s.pair_setup)
    allowed(s.pair_verify)
    try_stream(server, s)


@case("pin-verify-twice", NO_STREAM, pin=True)
def pin_verify_twice(server):
    """The first half of /pair-verify again after it was refused."""
    s = server.sender()
    s.verify_start()
    answer = s.verify_start()
    if len(answer.body) == 96:
        s.verify_finish(answer)
    try_stream(server, s)


@case("pin-forged-signature", NO_STREAM, pin=True, args=(True,))
@case("pin-borrowed-key", NO_STREAM, pin=True, args=(False,))
def pin_borrowed_key(server, forge):
    """The public key of a device that is paired, which anybody can see, without its signature or with a wrong one."""
    phone = server.sender()
    phone.ok("POST", "/pair-pin-start")
    phone.pair_verify(phone.pair_with_pin(server.pin()))
    phone.fairplay()
    phone.setup_ok()
    phone.close()
    thief = server.sender(device_id="0A:00:00:00:00:02", identity=phone.identity)
    answer = thief.verify_start()
    if forge and len(answer.body) == 96:
        thief.identity = Ed25519()
        thief.verify_finish(answer)
    try_stream(server, thief)


@case("pin-wrong-code", NO_STREAM, pin=True)
def pin_wrong_code(server):
    s = server.sender()
    s.ok("POST", "/pair-pin-start")
    _, answer = s.pin_proof("%04d" % ((int(server.pin()) + 1) % 10000))
    if answer.status == 200:
        raise Problem("wrong", "it accepted the wrong PIN")
    try_stream(server, s)


# (h) The mirror stream's data connection. Its packets say how long they are; codec packets are not even encrypted.

DROPS = "drops the packet or the stream, and goes on"


def bad_packets(server, *packets):
    """Each packet in a session of its own; (kind, option, payload, announced size or None for the real one)."""
    for kind, option, payload, size in packets:
        server.step = f"{len(payload)} bytes" + ("" if size is None else f" announced as {size}")
        s = server.sender().connect()  # in a variable: unreferenced it hangs up, and the packet may go unread
        m = s.open_mirror()
        m.packet(kind, option, payload, size)
        time.sleep(0.3)
        m.close()
        s.close()
        if server.crashed():
            return
        server.answers_info()


FRAME, CODEC = (0, 0x10), (1, 0)
case("mirror-negative-frame", DROPS, args=((FRAME, (0, 0), b"", -1), (FRAME, (0, 0), b"", -(1 << 31))))(bad_packets)
case("mirror-negative-codec", DROPS, args=((CODEC, (0x16, 1), b"", -1),))(bad_packets)
case("mirror-tiny-frame", DROPS, args=tuple((FRAME, (0, 0), bytes(n), None) for n in (1, 2, 3)))(bad_packets)
case("mirror-tiny-codec", DROPS, args=tuple((CODEC, (0x16, 1), bytes(n), None) for n in (1, 7, 10)))(bad_packets)


@case("mirror-huge-frame", "hangs up on the length")
def mirror_huge_frame(server):
    s = server.sender().connect()
    m = s.open_mirror()
    m.packet(FRAME, (0, 0), bytes(1000), 0x7FFFFFFF)
    if not m.closed():
        raise Problem("wrong", "it waits for a frame of 2147483647 bytes")
    server.answers_info()


@case("mirror-truncated-frame", "ends the stream; a new SETUP gets another")
def mirror_truncated_frame(server):
    s = server.sender().connect()
    m = s.open_mirror()
    m.config(h264_config())
    m.packet(FRAME, (0, 0), bytes(100), 1000)
    m.close()
    time.sleep(0.5)
    show_frame(server, s.open_mirror("a second mirror SETUP"))
    server.answers_info()


@case("mirror-empty-last-nal", DROPS)
def mirror_empty_last_nal(server):
    """A frame that ends in a NAL unit of no bytes."""
    s = server.sender().connect()
    m = s.open_mirror()
    m.config(h264_config())
    m.frame(IDR, b"")
    m.frame(b"")
    time.sleep(0.3)
    server.answers_info()


@case("mirror-short-frame", DROPS)
def mirror_short_frame(server):
    """The cipher works in blocks of 16 bytes: the first frame ends early in one, the second within it."""
    s = server.sender().connect()
    m = s.open_mirror()
    m.config(h264_config())
    m.frame(IDR[:13])
    m.frame(b"\x41")
    time.sleep(0.3)
    server.answers_info()


@case("mirror-silent-in-frame", "stops when told")
def mirror_silent_in_frame(server):
    s = server.sender().connect()
    m = s.open_mirror()
    m.packet(FRAME, (0, 0), bytes(100), 1000)
    time.sleep(0.3)
    s.ok("POST", "/feedback")
    if not server.stop():
        raise Problem("hang", f"stop did not return in {STOP_SECS} s with a sender silent in a frame")


def bad_codec(server, h265, *payloads):
    bad_packets(server, *((CODEC, (0x1E if h265 else 0x16, 1), payload, None) for payload in payloads))


def h265_long(n):
    """A codec packet that ends with its parameter set `n`, which claims 8 bytes more than are left."""
    sets = (H265_VPS, H265_SPS, H265_PPS)[:n + 1]
    return h265_config([None] * n + [len(sets[n]) + 8], sets, b"")


SHORT = -5 & 0xFFFF   # these lengths are read as signed
case("h264-sps-too-long", DROPS, args=(False, h264_config(sps_len=0x7000)))(bad_codec)
case("h264-sps-negative", DROPS, args=(False, h264_config(sps_len=SHORT)))(bad_codec)
case("h264-pps-too-long", DROPS, args=(False, h264_config(pps_len=0x7000)))(bad_codec)
case("h264-pps-negative", DROPS, args=(False, h264_config(pps_len=SHORT)))(bad_codec)
case("h265-cut-short", DROPS, args=(True, h265_config()[:0x20]))(bad_codec)
case("h265-vps-too-long", DROPS, args=(True, h265_long(0)))(bad_codec)
case("h265-sps-too-long", DROPS, args=(True, h265_long(1)))(bad_codec)
case("h265-pps-too-long", DROPS, args=(True, h265_long(2)))(bad_codec)
case("h265-over-255", DROPS, args=(True, *(h265_config([None] * n + [size] + [None] * (2 - n))
                                           for n in range(3) for size in (0x7000, SHORT))))(bad_codec)


def refused_codec(server, h265, payload):
    """A good codec packet, then one the library refuses, then the frame with the timestamp of both."""
    s = server.sender().connect()
    m = s.open_mirror()
    m.config(h265_config() if h265 else h264_config(), h265)
    m.packet(CODEC, (0x1E, 1), payload)
    m.frame(b"\x26\1" + SLICE if h265 else IDR)
    time.sleep(0.3)
    server.answers_info()


case("h265-bad-after-good", DROPS, args=(True, h265_config([0x7000, None, None])))(refused_codec)
case("codec-change", DROPS, args=(False, h265_config()))(refused_codec)


def expect_video(server, what, *nals, h265=False):
    """The decoder must get exactly these NAL units, in one piece."""
    data = with_start_codes(*nals)
    server.wait(f"video bytes={len(data)} h265={int(h265)} sha={hashlib.sha256(data).hexdigest()[:16]}", 5,
                f"{what} did not reach the decoder as sent")


def show_frame(server, m, idr=None):
    """Starts H.264 video on a stream: the codec packet, then a first frame of its own."""
    idr = idr or IDR + os.urandom(16).replace(b"\0", b"\1")
    m.config(h264_config())
    m.frame(idr)
    expect_video(server, "the first frame", SPS, PPS, idr)


@case("mirror-reconnect", "a new SETUP gets a working stream")
def mirror_reconnect(server):
    """The data connection closes between two frames; the sender sets the stream up again on the same session."""
    s = server.sender().connect()
    m = s.open_mirror()
    show_frame(server, m)
    m.close()
    time.sleep(0.5)
    show_frame(server, s.open_mirror("a second mirror SETUP"))


@case("mirror-half-close", "closes its end too")
def mirror_half_close(server):
    s = server.sender().connect()
    m = s.open_mirror()
    show_frame(server, m)
    m.sock.shutdown(socket.SHUT_WR)
    if not m.closed():
        raise Problem("wrong", "it keeps the socket of a data connection the sender closed")


@case("mirror-setup-twice", "ends the first session, or refuses the second")
def mirror_setup_twice(server):
    """Both SETUPs again, keys and stream, on the same connection."""
    s = server.sender().connect()
    old = s.open_mirror()
    show_frame(server, old)
    if s.setup().status == 200:
        show_frame(server, s.open_mirror("the second session's mirror SETUP"))
        if not old.closed():
            raise Problem("wrong", "the first session's stream goes on")
    server.answers_info()


# (i) Normal use: what the checks above must not take away.

def finish_session(server, s, m):
    """A stream's life as a phone has it: video, sound, volume, cover art, then both teardowns."""
    show_frame(server, m)
    second = os.urandom(3000).replace(b"\0", b"\1")
    m.frame(b"\x06\5\1\x80", b"\x41" + second)
    expect_video(server, "a frame of two NAL units", b"\x06\5\1\x80", b"\x41" + second)
    m.packet((5, 0), (0, 0), plistlib.dumps({"txUsageAvg": 0.5}, fmt=plistlib.FMT_BINARY))
    m.packet((2, 0), (0x1E, 0), b"")
    m.frame(SLICE)
    expect_video(server, "a frame after the report packets", SLICE)

    control = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    control.bind(("127.0.0.1", 0))
    answer = s.plist("SETUP", "rtsp://127.0.0.1/1234567890", {"streams": [
        {"type": 96, "ct": 8, "spf": 480, "audioFormat": 1 << 24, "sr": 44100, "usingScreen": True, "isMedia": True,
         "controlPort": control.getsockname()[1], "latencyMin": 11025, "latencyMax": 88200}]})
    stream = (answer.plist().get("streams") or [{}])[0]
    if not stream.get("dataPort") or not stream.get("controlPort"):
        raise Problem("wrong", f"the audio SETUP was answered with {answer} and no ports")
    s.ok("RECORD", "rtsp://127.0.0.1/1234567890", headers={"RTP-Info": "seq=1;rtptime=1000"})
    control.sendto(b"\x90\xd4\0\4" + struct.pack(">IQI", 1000, (2208988800 + 5) << 32, 8497),
                   ("127.0.0.1", stream["controlPort"]))
    time.sleep(0.1)
    sound = b"\x8c" + os.urandom(149)
    control.sendto(b"\x80\x60" + struct.pack(">HII", 1, 1000, 0) + cbc_encrypt(s.audio_key, s.audio_iv, sound),
                   ("127.0.0.1", stream["dataPort"]))
    server.wait(f"audio bytes=150 ct=8 sha={hashlib.sha256(sound).hexdigest()[:16]}", 5,
                "an audio packet did not reach the decoder as sent")
    s.ok("SET_PARAMETER", "/1", b"volume: -20.000000\r\n", content_type="text/parameters")
    server.wait("volume db=-20.0")
    s.ok("SET_PARAMETER", "/1", b"\xff\xd8" + bytes(1 << 20), content_type="image/jpeg", timeout=20)
    server.wait(f"coverart bytes={(1 << 20) + 2}")
    s.ok("POST", "/feedback")
    if not s.timing.asked.wait(5):
        raise Problem("wrong", "the receiver never asked the sender for the time")
    s.plist("TEARDOWN", "rtsp://127.0.0.1/1234567890", {"streams": [{"type": 110}]})
    server.wait("mirror ended")
    s.plist("TEARDOWN", "rtsp://127.0.0.1/1234567890", {"streams": [{"type": 96}]})
    s.request("TEARDOWN", "rtsp://127.0.0.1/1234567890")
    control.close()


@case("info", "answers with its name and key")
def info(server):
    # a phone that found the receiver over Bluetooth asks without any header first
    found = server.raw(b"GET /info?txtAirPlay&txtRAOP RTSP/1.0\r\n\r\n")
    found.settimeout(ANSWER_SECS)
    if b"200 OK" not in found.recv(4096):
        raise Problem("wrong", "the Bluetooth form of /info is not answered")
    found.close()
    s = server.sender()
    answer = s.info()
    if answer.get("name") != "Host test" or len(answer.get("pk", b"")) != 32:
        raise Problem("wrong", f"/info has only {sorted(answer)}")
    if "SETUP" not in s.ok("OPTIONS", "*").headers.get("public", ""):
        raise Problem("wrong", "OPTIONS does not name SETUP")


@case("mirror-no-pin", "pairs, and shows video and plays sound")
def mirror_no_pin(server):
    s = server.sender()
    pk = s.info()["pk"]
    receiver_key = s.pair_setup()
    if receiver_key != pk:
        raise Problem("wrong", "/pair-setup and /info name different keys")
    s.pair_verify(receiver_key)
    s.fairplay()
    s.setup_ok()
    s.ok("GET", "/info")
    volume = s.ok("GET_PARAMETER", "/1", b"volume\r\n", content_type="text/parameters")
    if not volume.body.startswith(b"volume: -15"):
        raise Problem("wrong", f"the volume is {volume.body!r}")
    finish_session(server, s, s.open_mirror())
    s.close()
    server.wait("connection closed")


@case("mirror-h265", "shows H.265 video")
def mirror_h265(server):
    s = server.sender().connect()
    m = s.open_mirror()
    m.config(h265_config(), h265=True)
    idr = b"\x26\1" + SLICE
    m.frame(idr)
    expect_video(server, "the first H.265 frame", H265_VPS, H265_SPS, H265_PPS, idr, h265=True)


@case("mirror-big-frame", "takes a frame of 2 MB")
def mirror_big_frame(server):
    """What a detailed 4K picture may need. It is not encrypted properly, only its size matters."""
    s = server.sender().connect()
    m = s.open_mirror()
    m.config(h264_config())
    m.packet(FRAME, (0, 0), b"\xff" * (2 << 20))
    server.wait("video-undecryptable bytes=", 10, "a frame of 2 MB did not arrive")
    s.ok("POST", "/feedback")


@case("mirror-off-and-on", "shows video again after a TEARDOWN")
def mirror_off_and_on(server):
    """A phone ends the mirror stream, not the session, when a video plays; it sets it up again afterwards."""
    s = server.sender().connect()
    show_frame(server, s.open_mirror())
    s.plist("TEARDOWN", "rtsp://127.0.0.1/1234567890", {"streams": [{"type": 110}]})
    server.wait("mirror ended")
    show_frame(server, s.open_mirror("the mirror SETUP after a TEARDOWN"))


@case("pin-right-code", "pairs, and shows video and plays sound", pin=True)
def pin_right_code(server):
    s = server.sender()
    s.info()
    s.ok("POST", "/pair-pin-start")
    s.pair_verify(s.pair_with_pin(server.pin()))
    s.fairplay()
    s.setup_ok()
    server.wait(f"registered device={s.device_id}")
    finish_session(server, s, s.open_mirror())


@case("pin-reconnect", "knows the device again, without the PIN", pin=True)
def pin_reconnect(server):
    phone = server.sender()
    phone.info()
    phone.ok("POST", "/pair-pin-start")
    receiver_key = phone.pair_with_pin(server.pin())
    phone.pair_verify(receiver_key)
    phone.fairplay()
    phone.setup_ok()
    phone.close()
    server.wait("connection closed")
    again = server.sender(identity=phone.identity)
    again.info()
    again.pair_verify(receiver_key)
    again.fairplay()
    again.setup_ok()
    show_frame(server, again.open_mirror())


@case("pin-second-try", "takes the right PIN after a wrong one", pin=True)
def pin_second_try(server):
    s = server.sender()
    s.ok("POST", "/pair-pin-start")
    pin = server.pin()
    _, answer = s.pin_proof("%04d" % ((int(pin) + 1) % 10000))
    if answer.status != 470:
        raise Problem("wrong", f"the wrong PIN's proof got {answer}, not status 470")
    s.close()
    time.sleep(1.2)  # the wait after one wrong code
    s = server.sender()
    s.ok("POST", "/pair-pin-start")
    s.pair_verify(s.pair_with_pin(pin))
    s.fairplay()
    s.setup_ok()
    show_frame(server, s.open_mirror())


@case("new-sender", "lets a second device take over")
def new_sender(server):
    """The app's default (allow_new_conn): the first sender is dropped for the second."""
    first = server.sender().connect()
    show_frame(server, first.open_mirror())
    second = server.sender(device_id="0A:00:00:00:00:02").connect()
    show_frame(server, second.open_mirror())
    server.wait("connection closed")


# ---------- running them ----------

def frames(log, start, count=3):
    """The top stack frames after line `start` of an AddressSanitizer report, without the sanitizer's own."""
    found = []
    for line in log[start:]:
        m = re.match(r"\s*#\d+ 0x[0-9a-f]+ in (\S+) .*?([^/\s]+\.[ch]:\d+)", line)
        if m:
            found.append(f"{m.group(1)} ({m.group(2)})")
        if len(found) == count or found and not line.strip():
            break
    return found


def sanitizer_report(log):
    """What the sanitizers said, in a line; None when they said nothing."""
    crash, others = [], []
    for i, line in enumerate(log):
        m = re.search(r"([^/\s]+\.[ch]:\d+):\d+: runtime error: (.*)", line)
        if m:
            others.append(f"{m.group(2)} at {m.group(1)}")
        m = re.search(r"ERROR: AddressSanitizer: (.*?)(?: on (?:unknown )?address| \(pc|$)", line)
        if m:
            access = next(filter(None, (re.match(r"(?:READ|WRITE) of size \d+", x) for x in log[i:i + 4])), None)
            crash.append(f"{m.group(1)}{' ' + access.group() if access else ''} in {' < '.join(frames(log, i))}")
    others = list(dict.fromkeys(others))
    if len(others) > 2:
        others[2:] = [f"{len(others) - 2} more like it"]
    return "; ".join(crash + others) or None


def run_case(binary, pin, run, args):
    """Returns (result, detail): "ok", or how the receiver failed, and at which step of the case."""
    server = Server(binary, pin)
    result, detail = try_case(server, run, args)
    return result, f"{server.step}: {detail}" if server.step and result != "ok" else detail


def try_case(server, run, args):
    try:
        problem = None
        try:
            run(server, *args)
        except Problem as e:
            problem = e
        except OSError as e:
            problem = Problem("wrong", f"a connection failed: {e}")
        # Its last words may take a while: symbolizing a report is slow.
        ended = server.ended(30 if server.crashed() else 1 if problem else 0.1)
        if ended and not server.seen("destroyed"):
            why = sanitizer_report(server.log)
            if not why:
                last = next((x for x in reversed(server.log) if not x.startswith("log ")), "nothing on stderr")
                why = f"the server ended with status {server.process.returncode}: {last}"
            return "crash", why
        stopped = server.stop()
        if not stopped and server.crashed():
            server.ended(30)
            return "crash", "at stop: " + (sanitizer_report(server.log) or "unknown")
        if stopped and not server.ended(20):
            stopped = False
        report = sanitizer_report(server.log)
        if stopped and server.process.returncode:
            return "crash", f"while stopping, status {server.process.returncode}: {report or 'no report'}"
        said = [str(problem)] if problem else []
        if not stopped and "stop did not return" not in "".join(said):
            said.append(f"stop did not return in {STOP_SECS} s")
        if report:
            said.append(report)
        if said:
            return ("hang" if not stopped or problem and problem.kind == "hang" else "wrong"), "; ".join(said)
        return "ok", "as it should"
    finally:
        server.kill()


def main():
    ap = argparse.ArgumentParser(description="Normal and hostile input for the screen-mirroring library.")
    ap.add_argument("server", nargs="?", help="the hosttest_server run.sh built")
    ap.add_argument("--only", action="append", metavar="NAME", help="run this case; shell patterns work, repeatable")
    ap.add_argument("--jobs", type=int, default=min(6, os.cpu_count() or 2),
                    help="cases at a time (default %(default)s)")
    ap.add_argument("--list", action="store_true", help="list the cases")
    args = ap.parse_args()
    cases = [c for c in CASES if not args.only or any(fnmatch.fnmatch(c[0], p) for p in args.only)]
    if not cases:
        ap.error("no such case; --list names them")
    width = max(len(c[0]) for c in cases)
    if args.list:
        for name, expected, *_ in cases:
            print(f"{name:<{width}}  {expected}")
        return 0
    if not args.server:
        ap.error("which server? run.sh builds one and passes it")

    start, failed = time.monotonic(), 0
    column = max(len(c[1]) for c in cases)
    print(f"{'CASE':<{width}}  {'RESULT':<8}  {'A CORRECT RECEIVER':<{column}}  WHAT IT DID")
    with concurrent.futures.ThreadPoolExecutor(max(1, args.jobs)) as pool:
        results = [pool.submit(run_case, args.server, *rest) for _, _, *rest in cases]
        for (name, expected, *_), result in zip(cases, results):
            kind, detail = result.result()
            failed += kind != "ok"
            print(f"{name:<{width}}  {kind if kind == 'ok' else kind.upper():<8}  {expected:<{column}}  "
                  f"{detail}", flush=True)
    print(f"\n{len(cases) - failed} of {len(cases)} cases passed in {time.monotonic() - start:.0f} s")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
