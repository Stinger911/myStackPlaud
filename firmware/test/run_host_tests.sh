#!/usr/bin/env bash
# Build and run every firmware host test (pure logic, no ESP-IDF). Used by CI; run locally the same way:
#   firmware/test/run_host_tests.sh            (CXX=clang++ or g++; default: clang++ if present, else g++)
set -euo pipefail

cd "$(dirname "$0")/.."
CXX="${CXX:-$(command -v clang++ || command -v g++)}"
out="$(mktemp -d)"
trap 'rm -rf "$out"' EXIT

fail=0
for src in test/*_test.cpp; do
    name="$(basename "$src" .cpp)"
    if ! "$CXX" -std=c++20 -Wall -I main -I test/stubs "$src" -o "$out/$name"; then
        echo "FAIL $name (build)"; fail=1; continue
    fi
    if [ "$name" = wav_header_test ]; then
        # Writes a WAV; check that a standard reader accepts it as 48 kHz mono 16-bit, one second long.
        if "$out/$name" "$out/hdr.wav" >/dev/null && python3 - "$out/hdr.wav" <<'EOF'
import sys, wave
with wave.open(sys.argv[1]) as w:
    assert (w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()) == (48000, 1, 2, 48000), w.getparams()
EOF
        then echo "ok   $name"; else echo "FAIL $name"; fail=1; fi
        continue
    fi
    if "$out/$name" >/dev/null; then echo "ok   $name"; else echo "FAIL $name"; fail=1; fi
done
exit "$fail"
