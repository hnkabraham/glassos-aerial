"""The sender's side of screen mirroring for hosttest.py: what an iPhone or Mac sends, in the order it sends it.

Standard library only, so the ciphers and curves are here in plain Python: written from their specifications (FIPS 197,
SP 800-38D, RFC 7748, RFC 8032) and slow, which the little data of a test does not mind. The SRP exchange follows
srp.c, with Apple's changes to it. None of this is for anything but tests.
"""
import hashlib
import os
import plistlib
import socket
import struct
import threading
import time

PLIST = "application/x-apple-binary-plist"
OCTETS = "application/octet-stream"
UNIX_TO_NTP = 2208988800


def sha1(*parts):
    return hashlib.sha1(b"".join(parts)).digest()


def sha512(*parts):
    return hashlib.sha512(b"".join(parts)).digest()


# ---------- AES-128 (CTR, CBC, GCM) ----------

def _aes_tables():
    exp, log, x = [0] * 512, [0] * 256, 1
    for i in range(255):
        exp[i] = exp[i + 255] = x
        log[x] = i
        x ^= (x << 1) ^ (0x11B if x & 0x80 else 0)  # times 3
        x &= 0xFF
    sbox = []
    for v in range(256):
        inv = exp[255 - log[v]] if v else 0
        s = 0x63
        for shift in range(5):
            s ^= ((inv << shift) | (inv >> (8 - shift))) & 0xFF
        sbox.append(s)
    def times2(b):
        return ((b << 1) ^ (0x1B if b & 0x80 else 0)) & 0xFF
    t0 = [(times2(s) << 24) | (s << 16) | (s << 8) | (times2(s) ^ s) for s in sbox]
    rotations = [t0] + [[((t >> r) | (t << (32 - r))) & 0xFFFFFFFF for t in t0] for r in (8, 16, 24)]
    return sbox, rotations


SBOX, (T0, T1, T2, T3) = _aes_tables()


class Aes:
    def __init__(self, key):
        w = list(struct.unpack(">4I", key))
        rcon = 1
        for i in range(4, 44):
            t = w[i - 1]
            if i % 4 == 0:
                t = ((t << 8) | (t >> 24)) & 0xFFFFFFFF
                t = (SBOX[t >> 24] << 24) | (SBOX[t >> 16 & 255] << 16) | (SBOX[t >> 8 & 255] << 8) | SBOX[t & 255]
                t ^= rcon << 24
                rcon = (rcon << 1) ^ (0x11B if rcon & 0x80 else 0)
            w.append(w[i - 4] ^ t)
        self.w = w

    def block(self, data):
        w = self.w
        a, b, c, d = (x ^ k for x, k in zip(struct.unpack(">4I", data), w))
        for r in range(4, 40, 4):
            a, b, c, d = (
                T0[a >> 24] ^ T1[b >> 16 & 255] ^ T2[c >> 8 & 255] ^ T3[d & 255] ^ w[r],
                T0[b >> 24] ^ T1[c >> 16 & 255] ^ T2[d >> 8 & 255] ^ T3[a & 255] ^ w[r + 1],
                T0[c >> 24] ^ T1[d >> 16 & 255] ^ T2[a >> 8 & 255] ^ T3[b & 255] ^ w[r + 2],
                T0[d >> 24] ^ T1[a >> 16 & 255] ^ T2[b >> 8 & 255] ^ T3[c & 255] ^ w[r + 3])
        s = SBOX
        return struct.pack(">4I", *(((s[p >> 24] << 24) | (s[q >> 16 & 255] << 16) | (s[u >> 8 & 255] << 8)
                                     | s[v & 255]) ^ k
                                    for p, q, u, v, k in ((a, b, c, d, w[40]), (b, c, d, a, w[41]),
                                                          (c, d, a, b, w[42]), (d, a, b, c, w[43]))))


class AesCtr:
    """One key stream; each call goes on where the last one ended."""

    def __init__(self, key, iv):
        self.aes, self.counter, self.left = Aes(key), int.from_bytes(iv, "big"), b""

    def crypt(self, data):
        stream = [self.left]
        have = len(self.left)
        while have < len(data):
            stream.append(self.aes.block(self.counter.to_bytes(16, "big")))
            self.counter = (self.counter + 1) % (1 << 128)
            have += 16
        stream = b"".join(stream)
        self.left = stream[len(data):]
        return bytes(x ^ y for x, y in zip(data, stream))


def cbc_encrypt(key, iv, data):
    """Whole blocks only; what is left over stays as it is, as in RAOP audio packets."""
    aes, out = Aes(key), []
    whole = len(data) // 16 * 16
    for i in range(0, whole, 16):
        iv = aes.block(bytes(x ^ y for x, y in zip(data[i:i + 16], iv)))
        out.append(iv)
    return b"".join(out) + data[whole:]


def gcm(key, iv, data, encrypt):
    """AES-128-GCM with a 16-byte IV and no associated data. Returns (output, tag of the ciphertext)."""
    aes = Aes(key)
    h = int.from_bytes(aes.block(bytes(16)), "big")

    def ghash(message):
        y = 0
        for i in range(0, len(message), 16):
            y ^= int.from_bytes(message[i:i + 16].ljust(16, b"\0"), "big")
            z, v = 0, h
            for bit in range(127, -1, -1):
                if y >> bit & 1:
                    z ^= v
                v = (v >> 1) ^ (0xE1 << 120 if v & 1 else 0)
            y = z
        return y.to_bytes(16, "big")

    def lengths(n):
        return struct.pack(">QQ", 0, 8 * n)

    start = ghash(iv + lengths(len(iv)))
    counter = AesCtr(key, start[:12] + struct.pack(">I", (int.from_bytes(start[12:], "big") + 1) & 0xFFFFFFFF))
    out = counter.crypt(data)
    cipher = out if encrypt else data
    tag = ghash(cipher + bytes(-len(cipher) % 16) + lengths(len(cipher)))
    return out, bytes(x ^ y for x, y in zip(tag, aes.block(start)))


# ---------- X25519 and Ed25519 ----------

P = 2 ** 255 - 19
L = 2 ** 252 + 27742317777372353535851937790883648493
D = -121665 * pow(121666, -1, P) % P


def x25519(secret, point):
    k = bytearray(secret)
    k[0] &= 248
    k[31] = k[31] & 127 | 64
    k = int.from_bytes(k, "little")
    x1 = int.from_bytes(point, "little") % (1 << 255)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for t in range(254, -1, -1):
        bit = k >> t & 1
        if swap ^ bit:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = bit
        a, b, c, d = x2 + z2, x2 - z2, x3 + z3, x3 - z3
        aa, bb, da, cb = a * a % P, b * b % P, d * a % P, c * b % P
        x3, z3 = (da + cb) ** 2 % P, x1 * (da - cb) ** 2 % P
        e = aa - bb
        x2, z2 = aa * bb % P, e * (aa + 121665 * e) % P
    if swap:
        x2, z2 = x3, z3
    return (x2 * pow(z2, P - 2, P) % P).to_bytes(32, "little")


def _add(p, q):
    a, b = (p[1] - p[0]) * (q[1] - q[0]) % P, (p[1] + p[0]) * (q[1] + q[0]) % P
    c, d = 2 * p[3] * q[3] * D % P, 2 * p[2] * q[2] % P
    e, f, g, h = b - a, d - c, d + c, b + a
    return e * f % P, g * h % P, f * g % P, e * h % P


def _mul(s, p):
    q = (0, 1, 1, 0)
    while s:
        if s & 1:
            q = _add(q, p)
        p = _add(p, p)
        s >>= 1
    return q


def _pack(p):
    inv = pow(p[2], P - 2, P)
    x, y = p[0] * inv % P, p[1] * inv % P
    return (y | (x & 1) << 255).to_bytes(32, "little")


def _unpack(data):
    y = int.from_bytes(data, "little")
    sign, y = y >> 255, y % (1 << 255)
    x2 = (y * y - 1) * pow(D * y * y + 1, P - 2, P) % P
    x = pow(x2, (P + 3) // 8, P)
    if (x * x - x2) % P:
        x = x * pow(2, (P - 1) // 4, P) % P
    if (x * x - x2) % P:
        raise ValueError("not a point of the curve")
    if x & 1 != sign:
        x = P - x
    return x, y, 1, x * y % P


BASE = _unpack((4 * pow(5, P - 2, P) % P).to_bytes(32, "little"))


class Ed25519:
    def __init__(self, seed=None):
        h = sha512(seed or os.urandom(32))
        self.a = int.from_bytes(h[:32], "little") & (1 << 254) - 8 | 1 << 254
        self.prefix = h[32:]
        self.public = _pack(_mul(self.a, BASE))

    def sign(self, message):
        r = int.from_bytes(sha512(self.prefix, message), "little") % L
        big_r = _pack(_mul(r, BASE))
        k = int.from_bytes(sha512(big_r, self.public, message), "little") % L
        return big_r + ((r + k * self.a) % L).to_bytes(32, "little")


def ed25519_verify(public, message, signature):
    k = int.from_bytes(sha512(signature[:32], public, message), "little") % L
    left = _mul(int.from_bytes(signature[32:], "little"), BASE)
    return _pack(left) == _pack(_add(_unpack(signature[:32]), _mul(k, _unpack(public))))


# ---------- SRP-6a as srp.c has it: SHA-1, the 2048-bit group of RFC 5054, a 40-byte session key ----------

SRP_N = int(
    "AC6BDB41324A9A9BF166DE5E1389582FAF72B6651987EE07FC3192943DB56050A37329CBB4A099ED8193E0757767A13DD52312AB4B03310D"
    "CD7F48A9DA04FD50E8083969EDB767B0CF6095179A163AB3661A05FBD5FAAAE82918A9962F0B93B855F97993EC975EEAA80D740ADBF4FF74"
    "7359D041D5C33EA71D281E446B14773BCA97B43A23FB801676BD207A436C6481F1D2B9078717461A5B9D32E688F87748544523B524B0D57D"
    "5EA77A2775D2ECFA032CFBDBF52FB3786160279004E57AE6AF874E7303CE53299CCC041C7BC308D82A5698F3A8D0C38271AE35F8E9DBFBB6"
    "94B5C803D89F7AE435DE236D525F54759B65E372FCD68EF20FA7111F9E4AFF73", 16)
SRP_G = 2


def _num(n):
    return n.to_bytes((n.bit_length() + 7) // 8, "big")


class Srp:
    def __init__(self, user, pin):
        self.user, self.pin = user.encode(), pin.encode()
        self.a = int.from_bytes(os.urandom(32), "big")
        self.public = _num(pow(SRP_G, self.a, SRP_N))

    def answer(self, salt, server_public):
        """The proof for the receiver's salt and public key; keeps the session key and the proof to expect back."""
        big_b = int.from_bytes(server_public, "big")
        u = int.from_bytes(sha1(self.public.rjust(256, b"\0"), server_public.rjust(256, b"\0")), "big")
        k = int.from_bytes(sha1(_num(SRP_N), _num(SRP_G).rjust(256, b"\0")), "big")
        x = int.from_bytes(sha1(salt, sha1(self.user, b":", self.pin)), "big")
        s = _num(pow(big_b - k * pow(SRP_G, x, SRP_N), self.a + u * x, SRP_N))
        self.key = sha1(s, bytes(4)) + sha1(s, b"\0\0\0\1")
        group = bytes(p ^ q for p, q in zip(sha1(_num(SRP_N)), sha1(_num(SRP_G))))
        proof = sha1(group, sha1(self.user), salt, self.public, server_public, self.key)
        self.expected = sha1(self.public, proof, self.key)
        return proof


# ---------- the connection ----------

class Problem(Exception):
    """The receiver did not do what a correct one does. kind: "hang" (no answer) or "wrong" (another one)."""

    def __init__(self, kind, text):
        super().__init__(text)
        self.kind = kind


class Answer:
    """A response; status 0 stands for a connection the receiver closed instead."""

    def __init__(self, status, headers=None, body=b""):
        self.status, self.headers, self.body = status, headers or {}, body

    def __str__(self):
        return f"status {self.status}" if self.status else "a closed connection"

    def plist(self):
        try:
            value = plistlib.loads(self.body)
        except Exception:  # plistlib raises several types for malformed input
            return {}
        return value if isinstance(value, dict) else {}


class TimingServer:
    """The sender's clock: answers the receiver's NTP-like requests, as the timingPort of a SETUP promises."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.asked = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                request, peer = self.sock.recvfrom(128)
                if len(request) < 32:
                    return
                now = struct.pack(">II", UNIX_TO_NTP + int(time.monotonic()), int(time.monotonic() % 1 * 2 ** 32))
                self.sock.sendto(b"\x80\xd3\0\x07" + bytes(4) + request[24:32] + now + now, peer)
                self.asked.set()
            except OSError:
                return

    def close(self):
        self.sock.close()


class Sender:
    """One RTSP connection of a device. `identity` (an Ed25519 key) and `device_id` stay the same when it reconnects."""

    def __init__(self, port, fairplay_key, device_id="0A:00:00:00:00:01", identity=None):
        self.port, self.fairplay_key, self.device_id = port, fairplay_key, device_id
        self.identity = identity or Ed25519()
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.timing = None
        self.cseq = 0
        self.secret = None      # X25519 secret shared with the receiver, once paired
        self.keymsg = None      # the 164-byte fp-setup message
        self.audio_key = self.audio_iv = None
        self.stream_id = 0x1122334455667788

    def close(self):
        self.sock.close()
        if self.timing:
            self.timing.close()

    def request(self, method, url, body=b"", headers=None, protocol="RTSP/1.0", content_type=None, timeout=5):
        self.cseq += 1
        lines = [f"{method} {url} {protocol}", f"CSeq: {self.cseq}", "User-Agent: AirPlay/690.7.1"]
        if content_type:
            lines.append(f"Content-Type: {content_type}")
        if body:
            lines.append(f"Content-Length: {len(body)}")
        lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
        return self.exchange("\r\n".join(lines).encode() + b"\r\n\r\n" + body, f"{method} {url}", timeout)

    def exchange(self, data, what, timeout=5):
        try:
            self.sock.sendall(data)
        except OSError:
            return Answer(0)
        return self.read_answer(what, timeout)

    def read_answer(self, what, timeout=5):
        end = time.monotonic() + timeout
        data = b""

        def more():
            left = end - time.monotonic()
            if left <= 0:
                raise Problem("hang", f"no answer to {what} in {timeout} s")
            self.sock.settimeout(left)
            try:
                return self.sock.recv(65536)
            except socket.timeout:
                raise Problem("hang", f"no answer to {what} in {timeout} s") from None
            except OSError:
                return b""

        while b"\r\n\r\n" not in data:
            chunk = more()
            if not chunk:
                return Answer(0)
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:])}
        parts = lines[0].split(" ")
        if len(parts) < 2 or not parts[0].startswith(("RTSP/", "HTTP/")) or not parts[1].isdigit():
            raise Problem("wrong", f"{what} was answered {lines[0][:60]!r}")
        while len(body) < int(headers.get("content-length", 0)):
            chunk = more()
            if not chunk:
                return Answer(0)
            body += chunk
        return Answer(int(parts[1]), headers, body)

    def ok(self, method, url, body=b"", **kw):
        """A request of a normal session: anything but 200 is the receiver's fault."""
        answer = self.request(method, url, body, **kw)
        if answer.status != 200:
            raise Problem("wrong", f"{method} {url} was answered with {answer}")
        return answer

    def plist(self, method, url, value, **kw):
        return self.request(method, url, plistlib.dumps(value, fmt=plistlib.FMT_BINARY), content_type=PLIST, **kw)

    # ----- the steps of a session, in order -----

    def info(self):
        """The two /info requests every session starts with."""
        qualifier = plistlib.dumps({"qualifier": ["txtAirPlay"]}, fmt=plistlib.FMT_BINARY)
        self.ok("GET", "/info", qualifier, content_type=PLIST)
        return self.ok("GET", "/info").plist()

    def pair_setup(self):
        """Pairing without a PIN, first half. Returns the receiver's public key."""
        answer = self.ok("POST", "/pair-setup", self.identity.public, content_type=OCTETS)
        if len(answer.body) != 32:
            raise Problem("wrong", f"/pair-setup answered {len(answer.body)} bytes instead of the 32 of a key")
        return answer.body

    def verify_start(self, ours=None):
        """pair-verify, first half: an answer of 96 bytes accepts this device."""
        self.ecdh = os.urandom(32)
        self.ecdh_public = ours or x25519(self.ecdh, (9).to_bytes(32, "little"))
        return self.request("POST", "/pair-verify", b"\1\0\0\0" + self.ecdh_public + self.identity.public,
                            content_type=OCTETS)

    def verify_finish(self, answer, receiver_key=None):
        """pair-verify, second half: checks the receiver's signature, sends ours."""
        theirs, sealed = answer.body[:32], answer.body[32:96]
        secret = x25519(self.ecdh, theirs)
        stream = AesCtr(sha512(b"Pair-Verify-AES-Key", secret)[:16], sha512(b"Pair-Verify-AES-IV", secret)[:16])
        signature = stream.crypt(sealed)
        if receiver_key and not ed25519_verify(receiver_key, theirs + self.ecdh_public, signature):
            raise Problem("wrong", "the receiver's pair-verify signature is not its key's")
        signed = stream.crypt(self.identity.sign(self.ecdh_public + theirs))
        self.secret = secret
        return self.request("POST", "/pair-verify", bytes(4) + signed, content_type=OCTETS)

    def pair_verify(self, receiver_key=None):
        answer = self.verify_start()
        if answer.status != 200 or len(answer.body) != 96:
            raise Problem("wrong", f"/pair-verify refused a sender it should know ({answer}, "
                                   f"{len(answer.body)} bytes)")
        answer = self.verify_finish(answer, receiver_key)
        if answer.status != 200:
            raise Problem("wrong", f"/pair-verify refused the right signature with {answer}")

    def pin_user(self):
        """pair-setup-pin, first part. srp.c answers 470 when its random salt or verifier starts with a zero byte
        (about one time in 128), and a sender tries again; so does this."""
        for _ in range(4):
            answer = self.plist("POST", "/pair-setup-pin", {"method": "pin", "user": self.device_id})
            if answer.status != 470:
                break
        return answer

    def pin_proof(self, pin):
        """pair-setup-pin, first and second part. Returns the exchange and the answer to the proof."""
        answer = self.pin_user()
        challenge = answer.plist()
        if answer.status != 200 or not {"salt", "pk"} <= challenge.keys():
            raise Problem("wrong", f"/pair-setup-pin answered its first part with {answer}")
        srp = Srp(self.device_id, pin)
        proof = srp.answer(challenge["salt"], challenge["pk"])
        return srp, self.plist("POST", "/pair-setup-pin", {"pk": srp.public, "proof": proof})

    def pin_accepted(self, pin):
        srp, answer = self.pin_proof(pin)
        if answer.status != 200 or answer.plist().get("proof") != srp.expected:
            raise Problem("wrong", f"/pair-setup-pin answered the right PIN's proof with {answer}")
        return srp

    def pair_with_pin(self, pin):
        """All of pair-setup-pin. Returns the receiver's public key."""
        srp = self.pin_accepted(pin)
        key, iv = sha512(b"Pair-Setup-AES-Key", srp.key)[:16], bytearray(sha512(b"Pair-Setup-AES-IV", srp.key)[:16])
        iv[15] = (iv[15] + 1) & 255
        epk, tag = gcm(key, bytes(iv), self.identity.public, True)
        answer = self.plist("POST", "/pair-setup-pin", {"epk": epk, "authTag": tag})
        reply = answer.plist()
        if answer.status != 200 or not {"epk", "authTag"} <= reply.keys():
            raise Problem("wrong", f"/pair-setup-pin answered its last part with {answer}")
        iv[15] = (iv[15] + 1) & 255
        receiver_key, tag = gcm(key, bytes(iv), reply["epk"], False)
        if tag != reply["authTag"]:
            raise Problem("wrong", "/pair-setup-pin's last answer does not decrypt")
        return receiver_key

    def fairplay(self, mode=3):
        """fp-setup, both halves. Returns the first answer's body."""
        first = self.ok("POST", "/fp-setup", b"FPLY\3\1\1\0\0\0\0\4\2\0" + bytes([mode]) + b"\xbb",
                        content_type=OCTETS, headers={"X-Apple-ET": "32"})
        self.keymsg = b"FPLY\3\1\3\0\0\0\0\x98" + bytes([mode]) + os.urandom(151)
        second = self.ok("POST", "/fp-setup", self.keymsg, content_type=OCTETS, headers={"X-Apple-ET": "32"})
        if len(second.body) != 32 or second.body[12:] != self.keymsg[144:]:
            raise Problem("wrong", f"the second /fp-setup answer is not the expected 32 bytes ({len(second.body)})")
        return first.body

    def setup(self, change=None, url="rtsp://127.0.0.1/1234567890"):
        """The first SETUP: keys and clock. `change` replaces entries of its plist, or takes them out with None."""
        if not self.timing:
            self.timing = TimingServer()
        ekey, self.audio_iv = b"FPLY\1\2\1\0\0\0\0\x3c\0\0\0\0" + os.urandom(56), os.urandom(16)
        if self.keymsg:
            key = self.fairplay_key(self.keymsg, ekey)
            self.audio_key = sha512(key, self.secret)[:16] if self.secret else key
        body = {"deviceID": self.device_id, "macAddress": self.device_id, "name": "Test phone", "model": "iPhone15,2",
                "osName": "iPhone OS", "osVersion": "18.0", "osBuildVersion": "22A3354", "sourceVersion": "690.7.1",
                "sessionUUID": "11111111-2222-3333-4444-555555555555", "isScreenMirroringSession": True,
                "timingProtocol": "NTP", "timingPort": self.timing.port, "et": 32, "ekey": ekey, "eiv": self.audio_iv}
        for k, v in (change or {}).items():
            if v is None:
                del body[k]
            else:
                body[k] = v
        return self.plist("SETUP", url, body)

    def setup_ok(self):
        answer = self.setup()
        if answer.status != 200 or not answer.plist().get("timingPort"):
            raise Problem("wrong", f"the first SETUP was answered with {answer} and no timing port")

    def setup_mirror(self):
        """The mirror stream's SETUP. Returns the answer."""
        self.stream_id += 1
        return self.plist("SETUP", "rtsp://127.0.0.1/1234567890",
                          {"streams": [{"type": 110, "streamConnectionID": self.stream_id, "latencyMs": 90}]})

    def open_mirror(self, what="the mirror SETUP", source="127.0.0.1"):
        """The mirror stream's SETUP and its data connection, from this address of this computer."""
        answer = self.setup_mirror()
        port = stream_port(answer)
        if not port:
            raise Problem("wrong", f"{what} was answered with {answer} and no data port")
        try:
            return MirrorStream(port, self.audio_key, self.stream_id, source)
        except OSError as e:
            raise Problem("wrong", f"{what} named a data port that does not take a connection ({e})") from None

    def connect(self):
        """A session up to the first SETUP, on a receiver without a PIN."""
        self.info()
        self.pair_verify(self.pair_setup())
        self.fairplay()
        self.setup_ok()
        return self


def stream_port(answer):
    """The data port of a SETUP answer's first stream, 0 without one."""
    streams = answer.plist().get("streams") or [{}]
    return streams[0].get("dataPort", 0)


# ---------- mirrored video and its sound ----------

SPS = bytes.fromhex("6764002aac2b402802dd8088000003000800000301e4")
PPS = bytes.fromhex("68ee3cb0")
H265_VPS = bytes.fromhex("40010c01ffff01600000030090000003000003007899980900")
H265_SPS = bytes.fromhex("42010101600000030090000003000003007899a0028080")
H265_PPS = bytes.fromhex("4401c172b46240")


def h264_config(sps=SPS, pps=PPS, sps_len=None, pps_len=None, tail=b"\xfd\xf8\xf8\0"):
    """The codec packet's payload, an avcC box: a High profile one ends with 4 more bytes."""
    return (b"\1\x64\0\x2a\xff\xe1" + struct.pack(">H", len(sps) if sps_len is None else sps_len) + sps
            + b"\1" + struct.pack(">H", len(pps) if pps_len is None else pps_len) + pps + tail)


def h265_config(lengths=(None, None, None), sets=(H265_VPS, H265_SPS, H265_PPS), tail=bytes(8)):
    """The same for HEVC: an hvc1 sample description, the parameter sets at 0x75. The library only takes lengths up to
    255 there."""
    out = (struct.pack(">I", 0x100) + b"hvc1").ljust(0x75, b"\0")
    for kind, data, length in zip((0xA0, 0xA1, 0xA2), sets, lengths):
        out += bytes([kind, 0, 1]) + struct.pack(">H", len(data) if length is None else length) + data
    return out + tail


def with_start_codes(*nals):
    """What the video decoder must get."""
    return b"".join(b"\0\0\0\1" + n for n in nals)


class MirrorStream:
    def __init__(self, port, audio_key, stream_id, source="127.0.0.1"):
        self.port = port
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5, source_address=(source, 0))
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.time = 1 << 40
        key = audio_key or bytes(16)
        self.stream = AesCtr(sha512(b"AirPlayStreamKey%d" % stream_id, key)[:16],
                             sha512(b"AirPlayStreamIV%d" % stream_id, key)[:16])

    def close(self):
        self.sock.close()

    def packet(self, kind, option, payload, size=None):
        """One packet: a 128-byte header, then the payload. `size` announces another length than the payload's."""
        header = struct.pack("<I", (len(payload) if size is None else size) & 0xFFFFFFFF)
        header += bytes(kind) + bytes(option) + struct.pack("<Q", self.time)
        if kind[0] == 1:
            header += struct.pack("<ff16xffffff", 1920, 1080, 1920, 1080, 0, 0, 1920, 1080)
        try:
            self.sock.sendall(header.ljust(128, b"\0") + payload)
        except OSError:
            pass  # closed by the receiver: the checks that follow see it

    def config(self, payload, h265=False):
        self.time += 1 << 26
        self.packet((1, 0), (0x1E if h265 else 0x16, 1), payload)

    def frame(self, *nals):
        self.sealed(b"".join(struct.pack(">I", len(n)) + n for n in nals))

    def sealed(self, payload):
        """An encrypted frame packet with this content."""
        self.packet((0, 0x10), (0, 0), self.stream.crypt(payload))

    def closed(self, timeout=3):
        """Whether the receiver closes the connection within `timeout` seconds."""
        self.sock.settimeout(timeout)
        try:
            return self.sock.recv(1) == b""
        except socket.timeout:
            return False
        except OSError:
            return True
