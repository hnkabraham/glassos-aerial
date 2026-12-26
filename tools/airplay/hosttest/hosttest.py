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
import functools
import hashlib
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback

sys.dont_write_bytecode = True
from sender import (H265_PPS, H265_SPS, H265_VPS, PLIST, PPS, SPS, Answer, Ed25519, Problem, Sender,  # noqa: E402
                    TimingServer, cbc_encrypt, h264_config, h265_config, plistlib, stream_port, with_start_codes)

ANSWER_SECS = 3   # a second client's /info, with someone else misbehaving
STOP_SECS = 5     # each thread looks at its stop flag about once a second, the clock's every three
FATAL = re.compile(r"ERROR: AddressSanitizer|AddressSanitizer:DEADLYSIGNAL")   # UBSan's reports are not
IDR = b"\x65\x88\x84" + bytes(range(200))
SLICE = b"\x41\x9a\x24" + bytes(range(255, 100, -1))


class Server:
    """One run of hosttest_server, its events (stdout) and its log and sanitizer reports (stderr)."""

    def __init__(self, binary, pin=False):  # pin: True for --pin, or a tuple of the server's options
        env = dict(os.environ, UBSAN_OPTIONS="print_stacktrace=0")
        # malloc returns NULL for an impossible size, as on the TV. Leaks are not checked: macOS cannot, and the
        # library has small ones in every session.
        env["ASAN_OPTIONS"] = "detect_leaks=0:allocator_may_return_null=1:abort_on_error=0:exitcode=99"
        self.binary, self.events, self.log = binary, [], []
        self.step = None  # which of a case's inputs is on its way, for the table
        self.changed = threading.Condition()
        self.process = subprocess.Popen([binary, *(("--pin",) if pin is True else pin or ())], stdin=subprocess.PIPE,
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
        if self.crashed():
            self.ended(30)   # it may have ended before its last lines were read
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


@case("setup-many-streams", "answers promptly, and the one mirror stream works")
def setup_many_streams(server):
    """One stream SETUP that names the mirror stream 3000 times: restarting it for each would hold up every sender."""
    s = server.sender().connect()
    start = time.monotonic()
    s.plist("SETUP", "rtsp://127.0.0.1/1234567890",
            {"streams": [{"type": 110, "streamConnectionID": 1000 + i} for i in range(3000)]}, timeout=20)
    took = time.monotonic() - start
    if took > 2:
        raise Problem("hang", f"the receiver was busy for {took:.1f} s")
    show_frame(server, s.open_mirror("the mirror SETUP after it"))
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


# ---------- control lane: pairing, requests, connections and stopping (patches 0013 to 0015) ----------

from sender import MirrorStream, Srp, gcm, sha512  # noqa: E402


# (j) Pairing with the PIN.

def pair(server, s, pin=None):
    """Shows the PIN and pairs with it, up to fp-setup."""
    s.ok("POST", "/pair-pin-start")
    s.pair_verify(s.pair_with_pin(pin or server.pin()))
    s.fairplay()


def paired_mirror(server, **kw):
    """A device that gave the PIN and shows its screen."""
    s = server.sender(**kw)
    s.info()
    pair(server, s)
    s.setup_ok()
    m = s.open_mirror()
    show_frame(server, m)
    return s, m


def still_showing(server, s, m, what):
    """The stream goes on: another frame arrives, and its connection answers."""
    nal = b"\x41" + os.urandom(200).replace(b"\0", b"\1")
    m.frame(nal)
    expect_video(server, f"a frame sent {what}", nal)
    s.ok("POST", "/feedback")


REFUSED = "Client Authentication Failure"


def refused(what, answer):
    """The library's answer to a sender that is not paired, complete, on a connection that goes on."""
    if answer.status != 470:
        raise Problem("wrong", f"{what} was answered with {answer}, not status 470")


@case("pin-outsider", "leaves the paired device's mirroring alone", pin=True)
def pin_outsider(server):
    """Everything a sender without the PIN can ask for, while a paired one shows its screen."""
    phone, m = paired_mirror(server)
    s = server.sender(device_id="0A:00:00:00:00:02")
    s.info()
    still_showing(server, phone, m, "after another device's /info")
    s.ok("OPTIONS", "*")
    s.ok("POST", "/feedback", headers={"Active-Remote": "1", "DACP-ID": "1"})
    s.ok("POST", "/pair-pin-start")
    s.pair_setup()
    refused("a wrong PIN", s.pin_proof("%04d" % ((int(server.pin()) + 1) % 10000))[1])
    allowed(s.pair_verify)
    for method, url in (("POST", "/fp-setup"), ("SETUP", "/1"), ("TEARDOWN", "/1"), ("SET_PARAMETER", "/1"),
                        ("RECORD", "/1"), ("FLUSH", "/1"), ("POST", "/audioMode"), ("GET", "/other"),
                        ("DESCRIBE", "/1")):
        refused(f"{method} {url}", s.request(method, url, content_type=PLIST))
    allowed(lambda: s.request("POST", "/play", protocol="HTTP/1.1", headers={"X-Apple-Session-ID": "1"}))
    still_showing(server, phone, m, "after all another device could ask")
    s.close()
    still_showing(server, phone, m, "after the other device left")
    if server.seen("video-reset") or server.seen("mirror ended"):
        raise Problem("wrong", "it reset the paired device's video")


@case("pin-outsider-stays", "neither blocks nor counts a device without the PIN", pin=("--pin", "--hold"))
def pin_outsider_stays(server):
    """With "one sender at a time": who has not given the PIN is no sender, but who has keeps the others out."""
    s = server.sender(device_id="0A:00:00:00:00:02")
    s.info()
    s.ok("POST", "/pair-pin-start")
    phone, m = paired_mirror(server)
    late = server.sender(device_id="0A:00:00:00:00:03")
    if late.request("GET", "/info").status != 409:
        raise Problem("wrong", "a third device was not told that the receiver is taken")
    still_showing(server, phone, m, "after others asked")


@case("pin-feedback", "answers it while the user types the PIN", pin=True)
def pin_feedback(server):
    """The heartbeat of a sender that waits for its user: answered, but it is no client's yet."""
    s = server.sender()
    s.info()
    s.ok("POST", "/pair-pin-start")
    for _ in range(3):
        s.ok("POST", "/feedback")
    if server.seen("feedback"):
        raise Problem("wrong", "the heartbeat of a device without the PIN counted")
    s.pair_verify(s.pair_with_pin(server.pin()))
    s.ok("POST", "/feedback")
    server.wait("feedback")
    s.fairplay()
    s.setup_ok()
    show_frame(server, s.open_mirror())


@case("pin-reconnect-early", "knows a device that comes back between the PIN and SETUP", pin=True)
def pin_reconnect_early(server):
    phone = server.sender()
    phone.info()
    phone.ok("POST", "/pair-pin-start")
    receiver_key = phone.pair_with_pin(server.pin())
    phone.close()
    again = server.sender(identity=phone.identity)
    again.pair_verify(receiver_key)
    again.fairplay()
    again.setup_ok()
    show_frame(server, again.open_mirror())


@case("pin-new-sender", "lets a second device take over once it gave the PIN", pin=True)
def pin_new_sender(server):
    phone, m = paired_mirror(server)
    second = server.sender(device_id="0A:00:00:00:00:02")
    second.info()
    second.ok("POST", "/pair-pin-start")
    still_showing(server, phone, m, "before the second device's PIN")
    second.pair_verify(second.pair_with_pin(server.pin()))
    second.fairplay()
    server.wait("mirror ended", what="the first device's stream goes on")
    second.setup_ok()
    show_frame(server, second.open_mirror())
    # and back, the first one only with its key
    first = server.sender(identity=phone.identity)
    first.pair_verify()
    first.fairplay()
    first.setup_ok()
    show_frame(server, first.open_mirror())


@case("pin-borrowed-then-own", NO_STREAM, pin=True)
def pin_borrowed_then_own(server):
    """The key of a paired device in one /pair-verify, and one's own in the next."""
    phone = server.sender()
    pair(server, phone)
    phone.setup_ok()
    phone.close()
    thief = server.sender(device_id="0A:00:00:00:00:02", identity=phone.identity)
    thief.verify_start()
    thief.identity = Ed25519()
    answer = thief.verify_start()
    if len(answer.body) == 96:
        thief.verify_finish(answer)
    try_stream(server, thief)


@case("pin-guess-together", "makes all connections wait after a wrong PIN", pin=True)
def pin_guess_together(server):
    """Two connections begin before either guesses: the second must not get its guess at once."""
    senders = [server.sender(device_id=f"0A:00:00:00:00:0{n}") for n in (1, 2)]
    senders[0].ok("POST", "/pair-pin-start")
    pin = server.pin()
    begun = [s.pin_user().plist() for s in senders]
    for s, start, code in zip(senders, begun, ("%04d" % ((int(pin) + 1) % 10000), pin)):
        srp = Srp(s.device_id, code)
        proof = srp.answer(start["salt"], start["pk"])
        refused("a guess", s.plist("POST", "/pair-setup-pin", {"pk": srp.public, "proof": proof}))
    time.sleep(1.2)
    pair(server, senders[1], pin)


@case("pin-replaced", "forgets the old PIN when it shows a new one", pin=True)
def pin_replaced(server):
    """A pairing that began before the third wrong guess replaced the code."""
    early, s = server.sender(device_id="0A:00:00:00:00:02"), server.sender()
    s.ok("POST", "/pair-pin-start")
    pin = server.pin()
    begun = early.pin_user().plist()
    for wait in (1.2, 2.2, 4.2):
        refused("a wrong PIN", s.pin_proof("%04d" % ((int(pin) + 1) % 10000))[1])
        time.sleep(wait)
    srp = Srp(early.device_id, pin)
    proof = srp.answer(begun["salt"], begun["pk"])
    refused("the old PIN", early.plist("POST", "/pair-setup-pin", {"pk": srp.public, "proof": proof}))


@case("pin-method", "takes no method but \"pin\"", pin=True)
def pin_method(server):
    s = server.sender()
    s.ok("POST", "/pair-pin-start")
    for method in ("", "p", "pi", "pin ", "PIN"):
        answer = s.plist("POST", "/pair-setup-pin", {"method": method, "user": s.device_id})
        if "salt" in answer.plist():
            raise Problem("wrong", f"it took the method {method!r}")
    pair(server, s)


@case("pin-every-time", "never answers its first part with an error", pin=True)
def pin_every_time(server):
    """The salt or the verifier begins with a zero byte once in 128 times."""
    s = server.sender()
    s.ok("POST", "/pair-pin-start")
    for n in range(800):
        answer = s.plist("POST", "/pair-setup-pin", {"method": "pin", "user": s.device_id})
        if answer.status != 200 or len(answer.plist().get("salt", b"")) != 16:
            raise Problem("wrong", f"time {n + 1}: {answer}, a salt of {len(answer.plist().get('salt', b''))} bytes")
    pair(server, s)


@case("pin-odd-lengths", STAYS_UP, pin=True)
def pin_odd_lengths(server):
    """The right PIN, and then a key or a tag that is a byte too long; or a first key or proof of no use at all."""
    s = server.sender()
    s.ok("POST", "/pair-pin-start")
    pin, accepted = server.pin(), []
    for name in ("epk", "authTag"):
        s = server.sender()
        srp = s.pin_accepted(pin)
        key, iv = sha512(b"Pair-Setup-AES-Key", srp.key)[:16], bytearray(sha512(b"Pair-Setup-AES-IV", srp.key)[:16])
        iv[15] = (iv[15] + 1) & 255
        part = dict(zip(("epk", "authTag"), gcm(key, bytes(iv), s.identity.public, True)))
        part[name] += b"\0"
        if s.plist("POST", "/pair-setup-pin", part).status != 470:
            accepted.append(f"{name} of {len(part[name])} bytes")
    if accepted:
        raise Problem("wrong", f"it accepted an {' and an '.join(accepted)}")
    for n, value in enumerate(({"pk": b"", "proof": bytes(20)}, {"pk": bytes(257), "proof": bytes(20)},
                               {"pk": b"\2" * 256, "proof": b""})):
        time.sleep(1.2 * n)
        s = server.sender()
        s.pin_user()
        refused("a pair-setup-pin of odd lengths", s.plist("POST", "/pair-setup-pin", value))
    server.answers_info()


# (k) Requests.

def setup_refused(server, change, fairplay=True):
    """The first SETUP must fail, and leave the connection as it was: the right one works afterwards."""
    s = server.sender()
    s.info()
    s.pair_verify(s.pair_setup())
    if fairplay:
        s.fairplay()
    answer = s.setup(change)
    server.no_stream(answer)
    if answer.status == 200:
        raise Problem("wrong", "it answered 200")
    s.fairplay()
    s.setup_ok()
    show_frame(server, s.open_mirror())


case("setup-long-ekey", STAYS_UP, args=({"ekey": b"FPLY" + bytes(69)},))(setup_refused)
case("setup-long-eiv", STAYS_UP, args=({"eiv": bytes(17)},))(setup_refused)
case("setup-no-fairplay", STAYS_UP, args=(None, False))(setup_refused)


@case("too-many-headers", "answers 431 to more than 20, and goes on")
def too_many_headers(server):
    s = server.sender()
    for n in (30, 101, 18):   # and the two that every request has
        answer = s.request("GET", "/info", headers={f"X-Test-{i}": "1" for i in range(n)})
        if answer.status != (200 if n == 18 else 0 if n > 100 else 431):
            raise Problem("wrong", f"{n + 2} headers were answered with {answer}")
        if n > 100:   # more than the parser takes
            s = server.sender()


@case("header-over-limit", "answers 431 to a value over 1024 bytes, and goes on")
def header_over_limit(server):
    s = server.sender()
    for length, status in ((1024, 200), (1025, 431), (10, 200)):
        answer = s.request("GET", "/info", headers={"X-Long": "a" * length})
        if answer.status != status:
            raise Problem("wrong", f"a value of {length} bytes was answered with {answer}, not {status}")


@case("session-id", "answers mirroring requests that have an X-Apple-Session-ID, but no video ones")
def session_id(server):
    """The header is a video connection's, which has no CSeq; the library compared it with one it did not have."""
    s = server.sender()
    for _ in range(2):
        s.ok("GET", "/info", headers={"X-Apple-Session-ID": "11111111-2222-3333-4444-555555555555"})
    s.ok("POST", "/feedback", headers={"X-Apple-Session-ID": "another"})
    answer = s.request("GET", "/server-info", protocol="HTTP/1.1", headers={"X-Apple-Session-ID": "1"})
    if answer.status != 501:
        raise Problem("wrong", f"a video request with a CSeq was answered with {answer}, not 501")


@case("http-without-cseq", "refuses it at once: video is off")
def http_without_cseq(server):
    for request in (b"GET /server-info HTTP/1.1\r\nX-Apple-Session-ID: 1\r\n\r\n",
                    b"GET /master.m3u8 HTTP/1.1\r\nHost: localhost:7000\r\n\r\n",
                    b"GET /info RTSP/1.0\r\n\r\n", b"POST /info?txtAirPlay RTSP/1.0\r\n\r\n",
                    b"GET /info HTTP/1.1\r\nCSeq: 1\r\n\r\n"):
        s = server.sender()
        answer = s.exchange(request, repr(request[:40]), 2)
        if answer.status != 501:
            raise Problem("wrong", f"{request[:40]!r} was answered with {answer}, not 501")
        if s.sock.recv(1):
            raise Problem("wrong", "it did not hang up")
    beacon = server.sender().exchange(b"GET /info?txtAirPlay?txtRAOP RTSP/1.0\r\n\r\n", "the beacon's /info")
    if beacon.status != 200 or "deviceID" not in beacon.plist():
        raise Problem("wrong", f"the /info a Bluetooth beacon asks for was answered with {beacon}")


@case("http-takeover", "leaves the phone's mirroring alone")
def http_takeover(server):
    """Requests that are refused anyway must not take the place of the sender that is connected."""
    phone = server.sender().connect()
    m = phone.open_mirror()
    show_frame(server, m)
    s = server.sender(device_id="0A:00:00:00:00:02")
    allowed(lambda: s.request("POST", "/play", protocol="HTTP/1.1", timeout=1,
                              headers={"X-Apple-Session-ID": "11111111-2222-3333-4444-555555555555"}))
    time.sleep(1.2)
    still_showing(server, phone, m, "after another device's HTTP request")


@case("debug-log", "logs a plist it cannot read, and goes on", pin=("--debug",))
def debug_log(server):
    """The log has the text of every plist, which some requests claim to have but have not."""
    s = server.sender()
    for body in (b"no plist", b"bplist00", b"\0", b""):
        s.ok("GET", "/info", body, content_type=PLIST)
        s.request("POST", "/feedback", body, content_type="text/parameters")
    server.sender().connect()


@case("two-at-once", "answers both, in order")
def two_at_once(server):
    """A second request in the same packet, whole or in part, with and without a body before it."""
    s = server.sender()
    body = plistlib.dumps({"qualifier": ["txtAirPlay"]}, fmt=plistlib.FMT_BINARY)
    first = b"GET /info RTSP/1.0\r\nCSeq: 1\r\nContent-Type: %s\r\nContent-Length: %d\r\n\r\n" % (PLIST.encode(),
                                                                                              len(body)) + body
    rest = b"OPTIONS * RTSP/1.0\r\nCSeq: 2\r\n\r\nPOST /feedback RTSP/1.0\r\nCSeq: 3\r\n\r\n"
    for cut in (len(rest), 0, 5, 20, len(rest) - 3):
        s.sock.sendall(first + rest[:cut])
        time.sleep(0.05)
        s.sock.sendall(rest[cut:])
        data = b""
        while data.count(b"CSeq: ") < 3 or not data.endswith(b"\r\n\r\n"):
            s.sock.settimeout(2)
            try:
                chunk = s.sock.recv(65536)
            except socket.timeout:
                chunk = b""
            if not chunk:
                raise Problem("wrong", f"{data.count(b'CSeq: ')} answers to 3 requests, cut after {cut} bytes")
            data += chunk
        if re.findall(rb"CSeq: (\d+)", data) != [b"1", b"2", b"3"]:
            raise Problem("wrong", "the answers are not in order")


# (l) Connections and stopping.

def hung_up(s, timeout):
    """Whether the receiver closes this connection within `timeout` seconds."""
    s.settimeout(max(timeout, 0.01))
    try:
        while s.recv(65536):
            pass
        return True
    except socket.timeout:
        return False
    except OSError:
        return True


@case("silent-twelve", "answers others although all places are taken")
def silent_twelve(server):
    """The library takes 12 connections. Who never asked for anything has to make room."""
    held = [server.raw() for _ in range(12)]
    time.sleep(0.3)
    server.answers_info()
    held += [server.raw(b"GET /in") for _ in range(12)]
    time.sleep(0.3)
    phone = server.sender().connect()
    held += [server.raw() for _ in range(30)]
    m = phone.open_mirror()
    show_frame(server, m)
    server.sender().close()
    still_showing(server, phone, m, f"with {len(held)} silent connections")


@case("stops-in-the-middle", "drops those after 10 s, but no sender that is merely idle", pin=True)
def stops_in_the_middle(server):
    phone, m = paired_mirror(server)
    waiting = server.sender(device_id="0A:00:00:00:00:02")   # its user types the PIN
    waiting.info()
    half = server.sender()
    half.ok("GET", "/info")
    half.sock.sendall(b"POST /pair-setup RTSP/1.0\r\nCSeq: 9\r\nContent-Length: 32\r\n\r\n123")
    stopped = {"silent": server.raw(), "after 3 bytes": server.raw(b"GET"),
               "in its first request": server.raw(b"GET /info RTSP/1.0\r\nCSe"), "in a later request": half.sock}
    start = time.monotonic()
    for name, s in stopped.items():
        if hung_up(s, 1):
            raise Problem("wrong", f"it hung up on a client {name} at once")
    time.sleep(max(0, start + 8 - time.monotonic()))
    server.answers_info()
    for name, s in stopped.items():
        if not hung_up(s, start + 13 - time.monotonic()):
            raise Problem("wrong", f"a client {name} still has its connection after 13 s")
    still_showing(server, phone, m, "after 13 s without a request")
    waiting.ok("POST", "/feedback")


@case("trickles", "gives a client 10 s for its first request, however it comes")
def trickles(server):
    """A byte ten times a second, so that there is always something to read. Such a request could go on for hours."""
    s = server.raw(b"GET /info RTSP/1.0\r\n")
    s.settimeout(0.1)     # also the time between two bytes: nothing comes until it hangs up
    start = time.monotonic()
    while time.monotonic() < start + 13:
        try:
            s.sendall(b"X")
            if not s.recv(100):
                break
        except socket.timeout:
            continue
        except OSError:
            break
    else:
        raise Problem("wrong", "it still has its connection after 13 s")
    if time.monotonic() < start + 8:
        raise Problem("wrong", "it hung up before 8 s")
    server.answers_info()


@case("never-reads", "answers others, and gives up on it", pin=True)
def never_reads(server):
    """A client that asks and asks, and never takes an answer. 1024 bytes is what the library reads at a time. (With
    the PIN on, so that the others do not take over from it.)"""
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.connect(("127.0.0.1", server.port))
    request = b"GET /info RTSP/1.0\r\nCSeq: 1\r\nX-A: %s\r\nX-B: " % (b"a" * 900)
    request += b"b" * (1020 - len(request)) + b"\r\n\r\n"
    s.settimeout(1)
    try:
        for _ in range(20000):
            s.sendall(request)
        raise Problem("wrong", "it took 20 MB of requests without an answer read")
    except socket.timeout:
        pass
    server.answers_info()
    deadline = time.monotonic() + 25     # 10 s, from when the system took the last bytes for it: that goes on for some
    while time.monotonic() < deadline:   # not hung_up(): that reads
        time.sleep(0.5)
        try:
            s.sendall(b"a")
        except socket.timeout:
            continue
        except OSError:
            break
    else:
        raise Problem("wrong", "it still has the connection after 25 s")
    server.answers_info()


@case("slow-reader", "sends it all of its answers", pin=True)
def slow_reader(server):
    """One that reads late gets everything: 600 answers, more than the system's buffers hold."""
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.connect(("127.0.0.1", server.port))
    count = 600

    def ask():
        try:
            for n in range(count):
                s.sendall(b"GET /info RTSP/1.0\r\nCSeq: %d\r\n\r\n" % n)
        except OSError:
            pass  # the answers then stop as well

    threading.Thread(target=ask, daemon=True).start()
    time.sleep(1.5)
    server.answers_info()
    data, last = b"", b"CSeq: %d\r\n" % (count - 1)
    s.settimeout(5)
    while last not in data:
        try:
            chunk = s.recv(65536)
        except socket.timeout:
            chunk = b""
        if not chunk:
            raise Problem("wrong", f"{data.count(b'CSeq: ')} of {count} answers came")
        data += chunk
    if re.findall(rb"CSeq: (\d+)", data) != [b"%d" % n for n in range(count)]:
        raise Problem("wrong", "the answers are not complete, or not in order")


@case("stop-at-once", "stops at once with clients connected", pin=True)
def stop_at_once(server):
    """None of them mirrors: ending a stream also waits for its own threads."""
    held = [server.raw(data) for data in (b"", b"GE", b"GET /info RTSP/1.0\r\n")]
    held += [server.sender(device_id=f"0A:00:00:00:00:0{n}") for n in range(2, 6)]
    for s in held[3:]:
        s.info()
    if not server.stop():
        raise Problem("hang", f"stop did not return in {STOP_SECS} s")
    ms = int(server.seen("stopped ms=").split("=")[1])
    if ms > 500:
        raise Problem("wrong", f"stop took {ms} ms")


@case("stop-mirroring", "hangs up at once when the app says so")
def stop_mirroring(server):
    """What the app does when its user ends mirroring, from another thread. New senders are welcome."""
    s = server.sender()
    s.ok("GET", "/info")
    server.process.stdin.write("disconnect\n")
    server.process.stdin.flush()
    if not hung_up(s.sock, 0.5):
        raise Problem("wrong", "the connection was still there after 0.5 s")
    server.sender().connect()


@case("out-of-files", "takes clients again once it has files for them", pin=("--few-files",))
def out_of_files(server):
    """The server may open 4 more files, and 8 clients come."""
    held = [server.raw() for _ in range(8)]
    time.sleep(0.5)
    for s in held:
        s.close()
    server.answers_info()


# ---------- end of the control lane's cases ----------

# (j) media lane: how the streams end and start again, and what reaches their UDP ports.

class DeafClock(TimingServer):
    """A sender's clock that takes the receiver's requests and never answers."""

    def _serve(self):
        pass


def soon(what, step, *args, limit=1):
    """A step that waits for the end of a stream, and must not wait long."""
    start = time.monotonic()
    result = step(*args)
    if time.monotonic() - start > limit:
        raise Problem("hang", f"{what} took {time.monotonic() - start:.1f} s")
    return result


@case("stop-before-data", "ends the session within a second", args=("before",))
@case("stop-in-frame", "ends the session within a second", args=("frame",))
@case("stop-after-close", "ends the session within a second", args=("closed",))
def stop_soon(server, state):
    """The sender hangs up without a TEARDOWN: before it has a data connection, while a frame comes in byte by byte, or
    right after it closed the data connection within a frame. The next client must not have to wait. Its clock does not
    answer, so the receiver is waiting for that too."""
    going = threading.Event()
    going.set()

    def drip(m):
        try:
            while going.is_set():
                m.sock.sendall(b"x")
        except OSError:
            pass

    try:
        for n in range(3):
            server.step = f"session {n + 1}"
            s = server.sender()
            s.timing = DeafClock()
            s.connect()
            if state == "before":
                s.setup_mirror()
            else:
                m = s.open_mirror()
                m.packet(FRAME, (0, 0), b"", 8 << 20)
                if state == "frame":
                    threading.Thread(target=drip, args=(m,), daemon=True).start()
                    time.sleep(0.05)
                else:
                    m.close()
            s.close()
            soon("the end of the session", server.answers_info)
    finally:
        going.clear()


def refuses(port, timeout=1):
    """Whether connections to a port are refused, at the latest after `timeout` seconds."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
        except OSError:
            return True
        time.sleep(0.05)
    return False


@case("mirror-ten-times", "shows video each time")
def mirror_ten_times(server):
    """The mirror stream ends and is set up again on one connection: by TEARDOWN; by TEARDOWN after the data connection
    closed within a frame; by a SETUP alone, after the data connection closed between two frames."""
    s = server.sender().connect()
    for n in range(10):
        server.step = f"stream {n + 1}"
        m = soon("the mirror SETUP", s.open_mirror)
        show_frame(server, m)
        if n % 3 == 1:
            m.packet(FRAME, (0, 0), bytes(100), 1000)
        if n % 3:
            m.close()
        if n % 3 == 1 and not refuses(m.port):
            raise Problem("wrong", "the port of a stream that has ended still takes connections")
        if n % 3 != 2:
            soon("the TEARDOWN", s.plist, "TEARDOWN", "rtsp://127.0.0.1/1234567890", {"streams": [{"type": 110}]})
        if n % 3 == 0 and not m.closed(1):
            raise Problem("wrong", "the data connection is open after a TEARDOWN")
    with server.changed:
        server.changed.wait_for(lambda: server.events.count("mirror ended") >= 10, 2)
    told = [e for e in server.events if e in ("mirror started", "mirror ended")]
    if told != ["mirror started", "mirror ended"] * 10:
        raise Problem("wrong", f"the app was told {told.count('mirror started')} times that mirroring starts and "
                               f"{told.count('mirror ended')} times that it ends")


@case("mirror-empty-payload", "goes on, with the frames after it as sent")
def mirror_empty_payload(server):
    """Packets without a payload, and frames that end within a block of the cipher: the next ones must still decrypt."""
    s = server.sender().connect()
    m = s.open_mirror()
    show_frame(server, m)
    for n in (13, 0, 1, 2, 3, 8, 0, 11, 12, 28, 5, 200):
        server.step = f"{n} bytes"
        if n:
            nal = b"\x41" + os.urandom(n)
            m.frame(nal)
            expect_video(server, "the frame", nal)
        else:
            for kind in (0, 0x10), (0, 0), (2, 0), (5, 0), (9, 0):
                m.packet(kind, (0, 0), b"")


class Sound:
    """The audio stream of a session: AAC-ELD, as with a mirrored screen."""

    def __init__(self, sender):
        self.sender = sender   # unreferenced it hangs up
        self.key, self.iv = sender.audio_key, sender.audio_iv
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 17)   # macOS sends no more than that at once
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(3)
        answer = sender.plist("SETUP", "rtsp://127.0.0.1/1234567890", {"streams": [
            {"type": 96, "ct": 8, "spf": 480, "audioFormat": 1 << 24, "sr": 44100,
             "controlPort": self.sock.getsockname()[1]}]})
        stream = (answer.plist().get("streams") or [{}])[0]
        if not stream.get("dataPort") or not stream.get("controlPort"):
            raise Problem("wrong", f"the audio SETUP was answered with {answer} and no ports")
        self.data, self.control = ("127.0.0.1", stream["dataPort"]), ("127.0.0.1", stream["controlPort"])

    def sync(self, rtp, seconds=5):
        """What the rtp time stands for on the sender's clock."""
        self.sock.sendto(b"\x80\xd4\0\4" + struct.pack(">IQI", rtp, (2208988800 + seconds) << 32,
                                                      (rtp + 7497) % (1 << 32)), self.control)
        time.sleep(0.05)   # it comes to another port than the sound: let it be the first

    def packet(self, seq, rtp):
        """A packet with a sound of its own, and that sound."""
        sound = b"\x8c" + os.urandom(99)
        return b"\x80\x60" + struct.pack(">HII", seq, rtp % (1 << 32), 0) + cbc_encrypt(self.key, self.iv, sound), sound

    def play(self, server, seq, rtp):
        packet, sound = self.packet(seq, rtp)
        self.sock.sendto(packet, self.data)
        self.heard(server, sound)

    @staticmethod
    def heard(server, sound):
        server.wait(f"audio bytes={len(sound)} ct=8 sha={hashlib.sha256(sound).hexdigest()[:16]}", 3,
                    "an audio packet did not reach the decoder as sent")


UDP_SIZES = (*range(33), 1500, 9000, 32767, 32768, 32769, 65507)   # the library's buffer has 32768 bytes


@case("udp-audio-data", "drops them, and plays the sound after them")
def udp_audio_data(server):
    """Audio packets that are too short or too long, or from a time or with a number that is far off."""
    sound = Sound(server.sender().connect())
    sound.sync(1000)
    sound.play(server, 1, 1000)
    seq = 2
    for size in UDP_SIZES:
        server.step = f"{size} bytes"
        sound.sock.sendto((b"\x80\x60" + struct.pack(">HII", seq, 1000, 0) + b"\xaa" * size)[:size], sound.data)
        seq += size > 12
        time.sleep(0.01)
    server.step = "after them"
    sound.play(server, seq, 1480)
    server.step = "2^31 ticks away"
    sound.play(server, seq + 1, 1000 + (1 << 31))
    server.step = "after a number that is 20000 ahead"
    sound.sock.sendto(sound.packet(seq + 20000, 1960)[0], sound.data)
    for n in range(20):
        packet, last = sound.packet(seq + 2 + n, 1960 + 480 * n)
        sound.sock.sendto(packet, sound.data)
    sound.heard(server, last)


@case("udp-audio-control", "drops them, and gets lost packets again")
def udp_audio_control(server):
    """The same for the control port: sync and resent packets."""
    s = server.sender().connect()
    sound = Sound(s)
    for kind in (0xD4, 0xD6, 0xD5, 0):
        for size in UDP_SIZES:
            server.step = f"type {kind:#x}, {size} bytes"
            # the number of a resent packet is before those of the sound below: these are not to be played
            sound.sock.sendto((bytes([0x80, kind, 0, 1, 0x80, 0x60, 0xF0, 0]) + b"\xff" * size)[:size], sound.control)
            time.sleep(0.002)
    server.step = "after them"
    sound.sync((1000 + (1 << 31)) % (1 << 32))
    sound.play(server, 1, 1000)
    sound.sync(1000)
    sound.play(server, 2, 1480)
    server.step = "with a packet lost"
    lost, lost_sound = sound.packet(3, 1960)
    packet, next_sound = sound.packet(4, 2440)
    sound.sock.sendto(packet, sound.data)
    try:
        request = sound.sock.recv(100)
    except socket.timeout:
        raise Problem("wrong", "it did not ask for a lost audio packet") from None
    if request[:2] + request[4:] != b"\x80\xd5" + struct.pack(">HH", 3, 1):
        raise Problem("wrong", f"it asked for a lost audio packet with {request.hex()}")
    sound.sock.sendto(b"\x80\xd6\0\1" + lost, sound.control)
    time.sleep(0.05)
    sound.play(server, 5, 2920)
    sound.heard(server, lost_sound)
    sound.heard(server, next_sound)
    server.step = "with a packet lost and 20 that were asked for long ago"
    lost, lost_sound = sound.packet(6, 3400)
    packet, next_sound = sound.packet(7, 3880)
    sound.sock.sendto(packet, sound.data)
    time.sleep(0.05)
    for n in range(20):
        sound.sock.sendto(b"\x80\xd6\0\1" + sound.packet((6 - 300 + n) % (1 << 16), 1000)[0], sound.control)
    sound.sock.sendto(b"\x80\xd6\0\1" + lost, sound.control)
    time.sleep(0.05)
    sound.play(server, 8, 4360)
    sound.heard(server, lost_sound)
    sound.heard(server, next_sound)


class ShortClock(TimingServer):
    """A clock whose first answers are too short, and the second one too long and nonsense. Keeps the requests."""

    def _serve(self):
        self.requests = []
        try:
            while True:
                request, peer = self.sock.recvfrom(128)
                self.requests.append(request)
                if len(self.requests) == 1:
                    for size in range(32):
                        self.sock.sendto(b"\x77" * size, peer)
                else:
                    self.sock.sendto(b"\x80\xd3\0\7" + os.urandom(5000), peer)
                    self.asked.set()
        except OSError:
            pass


@case("udp-timing", "takes no time from a short answer")
def udp_timing(server):
    """A request names the time of the last answer, so the second one tells whether there was one."""
    s = server.sender()
    s.timing = ShortClock()
    s.connect()
    m = s.open_mirror()
    if not s.timing.asked.wait(6):
        raise Problem("wrong", "the receiver did not ask for the time again")
    if any(s.timing.requests[1][8:24]):
        raise Problem("wrong", "it took a packet of less than 32 bytes for an answer")
    time.sleep(0.1)
    show_frame(server, m)


def reaches_itself(address):
    """Whether 127.0.0.1 can be reached from this address of this computer. A VPN's address may not let it."""
    try:
        with socket.create_server(("127.0.0.1", 0)) as listener:
            socket.create_connection(listener.getsockname(), timeout=1, source_address=(address, 0)).close()
        with (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as a, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as b):
            a.bind(("127.0.0.1", 0))
            a.settimeout(1)
            b.bind((address, 0))
            b.sendto(b"x", a.getsockname())
            return a.recvfrom(1)[1][0] == address
    except OSError:
        return False


@functools.lru_cache(None)
def other_address():
    """An address of this computer other than 127.0.0.1 that reaches 127.0.0.1, or None. connect() on a UDP socket sends
    nothing; it tells which address would be used for that destination."""
    addresses = ["127.0.0.2"]
    for destination in ("192.0.2.1", "192.168.0.1", "192.168.1.1", "10.0.0.1", "172.16.0.1", "224.0.0.251"):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            try:
                probe.connect((destination, 9))
                addresses.append(probe.getsockname()[0])
            except OSError:
                pass
    return next((a for a in dict.fromkeys(addresses) if a != "127.0.0.1" and reaches_itself(a)), None)


@case("udp-from-others", "ignores them while the sender's own come")
def udp_from_others(server):
    """Another device sends sound with numbers far ahead. The packets stay on this computer. Not checked on a Mac
    without a network, which has no second address."""
    sound = Sound(server.sender().connect())
    sound.sync(1000)
    sound.play(server, 1, 1000)
    address = other_address()
    if address:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
            other.bind((address, 0))
            other.sendto(sound.packet(5000, 1000)[0], sound.data)
        time.sleep(0.05)
        sound.play(server, 2, 1480)


# (r) Who a stream and a session belong to (patch 0020).

@case("mirror-port-taken", "keeps the stream for the sender's own connection", args=(0,))
@case("mirror-port-taken-late", "gives it back to the sender's own connection", args=(2.5,))
def mirror_port_taken(server, head_start):
    """Another device connects to the mirror stream's port before the sender, and sends H.265 parameters and a frame.
    Not checked on a Mac without a network, which has no second address."""
    address = other_address()
    if not address:
        return
    s = server.sender().connect()
    port = stream_port(s.setup_mirror())
    other = MirrorStream(port, bytes(16), 1, address)
    other.config(h265_config(), h265=True)
    other.sealed(b"\0\0\0\x10" + SLICE[:16])
    other.packet(FRAME, (0, 0), b"", 1000)   # a packet that stays unfinished
    time.sleep(head_start)
    show_frame(server, MirrorStream(port, s.audio_key, s.stream_id))
    if not other.closed():
        raise Problem("wrong", "it kept the other device's connection")
    late = MirrorStream(port, bytes(16), 1, address)
    late.config(h265_config(), h265=True)
    time.sleep(0.2)
    s.ok("POST", "/feedback")
    if server.seen("mirror ended"):
        raise Problem("wrong", "another device's connection ended the stream")


@case("mirror-half-header", "reads the next connection from its first byte", args=(False,))
@case("mirror-port-half-header", "reads the sender's own connection from its first byte", args=(True,))
def mirror_half_header(server, others):
    """A data connection that closes within a header, then the sender's own: its second one, or its first after another
    device's was in use."""
    address = other_address() if others else "127.0.0.1"
    if not address:
        return
    s = server.sender().connect()
    port = stream_port(s.setup_mirror())
    first = MirrorStream(port, s.audio_key, s.stream_id, address)
    if others:
        time.sleep(2.5)
    first.sock.sendall(b"\xff" * 50)
    time.sleep(0.1)
    first.close()
    time.sleep(0.1)
    show_frame(server, MirrorStream(port, s.audio_key, s.stream_id))


@case("mirror-port-unsupported", "keeps the port open for the sender")
def mirror_port_unsupported(server):
    """Another device's connection is in use as the sender's own has not come, and names no codec, which ends a stream."""
    address = other_address()
    if not address:
        return
    s = server.sender().connect()
    port = stream_port(s.setup_mirror())
    other = MirrorStream(port, bytes(16), 1, address)
    time.sleep(2.3)
    other.config(b"")
    if not other.closed():
        raise Problem("wrong", "it kept the other device's connection")
    if server.seen("mirror ended"):
        raise Problem("wrong", "another device ended the stream")
    show_frame(server, MirrorStream(port, s.audio_key, s.stream_id))


@case("mirror-other-address-again", "takes the second connection when the first one closed", args=(b"",))
@case("mirror-other-address-sent", "takes the second connection when the first one sent and closed", args=(bytes(128),))
def mirror_other_address_again(server, sent):
    """A sender whose stream comes from its other address connects twice before that address is used."""
    address = other_address()
    if not address:
        return
    s = server.sender().connect()
    port = stream_port(s.setup_mirror())
    first = MirrorStream(port, s.audio_key, s.stream_id, address)
    if sent:
        first.sock.sendall(sent)
    first.close()
    time.sleep(0.1)
    show_frame(server, MirrorStream(port, s.audio_key, s.stream_id, address))


@case("mirror-other-address-back", "takes the connection that follows one it was still reading")
def mirror_other_address_back(server):
    """A stream from the sender's other address ends and the sender connects again at once, before the receiver has read
    the last packet. A smoke test: a receiver that does not look for that end first mostly passes too. Not tested: more
    unread than the system's buffers hold, where the end has not arrived yet and the receiver refuses the next one."""
    address = other_address()
    if not address:
        return
    s = server.sender().connect()
    port = stream_port(s.setup_mirror())
    first = MirrorStream(port, s.audio_key, s.stream_id, address)
    show_frame(server, first)
    for n in range(60):
        first.packet((0, 0), (0, 0), bytes(20000))
        first.close()
        first = MirrorStream(port, s.audio_key, s.stream_id, address)
        if first.closed(0.05):
            raise Problem("wrong", f"it refused connection {n + 2}")


@case("mirror-other-address-flood", "goes on reading the stream in use")
def mirror_other_address_flood(server):
    """Others keep connecting to the data port while a stream that comes from the sender's other address plays."""
    address = other_address()
    if not address:
        return
    s = server.sender().connect()
    port = stream_port(s.setup_mirror())
    m = MirrorStream(port, s.audio_key, s.stream_id, address)
    show_frame(server, m)
    stop = threading.Event()

    def connect():
        while not stop.is_set():
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1, source_address=(address, 0)).close()
            except OSError:
                pass

    threads = [threading.Thread(target=connect, daemon=True) for _ in range(4)]
    for thread in threads:
        thread.start()
    try:
        for n in range(20):
            nal = b"\x41" + os.urandom(16).replace(b"\0", b"\1")
            m.frame(nal)
            expect_video(server, f"frame {n} among other connections", nal)
    finally:
        stop.set()
        for thread in threads:
            thread.join()


@case("mirror-two-addresses", "shows a sender whose stream comes from its other address")
def mirror_two_addresses(server):
    address = other_address()
    if not address:
        return
    s = server.sender().connect()
    show_frame(server, s.open_mirror(source=address))


@case("pin-idle-client", "does not count it as a sender", pin=True)
def pin_idle_client(server):
    """A device that asked for the PIN and never gave it stays connected; the paired one comes and leaves."""
    idle = server.sender(device_id="0A:00:00:00:00:03")
    idle.info()
    idle.ok("POST", "/pair-pin-start")
    if server.seen("connection opened"):
        raise Problem("wrong", "it counts a device that has not given the PIN")
    s, m = paired_mirror(server)
    server.wait("connection opened")
    m.close()
    s.close()
    server.wait("connection closed")
    idle.info()
    opened, closed = (sum(text in line for line in list(server.events)) for text in ("connection opened", "connection closed"))
    if opened != closed:
        raise Problem("wrong", f"{opened} senders came and {closed} left, though only the idle device is there")


@case("new-sender-order", "ends the first device's streams before the second one counts")
def new_sender_order(server):
    first = server.sender().connect()
    show_frame(server, first.open_mirror())
    server.sender(device_id="0A:00:00:00:00:02").info()
    server.wait("connection closed")
    order = [line for line in list(server.events) if re.search("mirror ended|connection (opened|closed)", line)]
    kinds = [re.search("mirror ended|opened|closed", line).group() for line in order]
    if kinds[-1] != "opened" or sorted(kinds[-3:-1]) != ["closed", "mirror ended"]:
        raise Problem("wrong", f"the order was {', '.join(kinds)}")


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
        except Exception as e:  # a hole in the case itself must not end the other cases' run
            at = traceback.extract_tb(e.__traceback__)[-1]
            problem = Problem("wrong", f"the test itself failed: {e!r} at {os.path.basename(at.filename)}:{at.lineno}")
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
