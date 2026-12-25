# Host test of the screen-mirroring library

Runs the vendored UxPlay library (`airplay/src/main/cpp/third_party/`, unmodified) on a Mac or on Ubuntu, built with
AddressSanitizer and UndefinedBehaviorSanitizer, and sends it what a phone sends and what an attacker on the same
network could. No TV, emulator or phone is involved.

```sh
tools/airplay/hosttest/run.sh                          # build, then every case: under a minute
tools/airplay/hosttest/run.sh --only mirror-no-pin     # one case; shell patterns work: --only 'pin-*'
tools/airplay/hosttest/run.sh --list                   # the cases and what a correct receiver does in each
```

It needs CMake 3.22, a C compiler, OpenSSL 3 and Python 3.9 or newer: `brew install cmake openssl@3.5` on a Mac,
`apt install build-essential cmake libssl-dev python3` on Ubuntu. The build goes to `$HOSTTEST_BUILD`, by default
`glassos-airplay-hosttest-` and a number for this checkout in the system's temporary directory. The exit status is 0
only when every case passed.

## Files

- `CMakeLists.txt` follows `airplay/src/main/cpp/CMakeLists.txt`, with `NDEBUG` as in the app's build. A source file or
  a definition added there is needed here too.
- `server.c` starts the library as `native_bridge.cpp` does, with stand-ins for the dnssd shim and the JNI callbacks.
  It prints a line per event.
- `sender.py` is the phone's side: pairing with and without a PIN, FairPlay, both SETUPs, video and audio packets.
- `hosttest.py` has the cases. Each runs against a server of its own and passes when the receiver did what the table
  says, no sanitizer reported anything, and the server stopped when told to.

A result is `CRASH` (the server died; the sanitizer's top frames follow), `HANG` (another client got no answer, or stop
did not return) or `WRONG` (anything else).

## What differs from the TV

- The library listens on every interface and has no option for it. `netutils.c` is compiled with `bind` renamed, and
  `server.c` binds to loopback instead, so the network never reaches the test.
- Two of UBSan's checks are off for `playfair/`, one for llhttp and one for `byteutils.c`: every ordinary session would
  trip them. `CMakeLists.txt` says which.
- Leaks are not checked: the sanitizer cannot on macOS.
- Discovery, decoding, the Kotlin side and the JNI callbacks are not tested.
