#!/bin/sh
# Rebuild Debian's patched Expat on the runtime distribution, then link the
# matching CPython extension to it. No testing/unstable binary packages are used.
# Sources come from snapshot.debian.org: the live pool drops superseded revisions.
set -eu

mkdir -p /src/expat /src/python /out/python/lib/python3.13/lib-dynload
cd /src
python - <<'PY'
import hashlib
import os
from pathlib import Path
from urllib.request import urlopen

sources = (
    ("https://snapshot.debian.org/archive/debian/20260831T204404Z/pool/main/e/expat/expat_2.8.4.orig.tar.gz",
     "expat.tar.gz", "a8a9c5cbba9110000b13cc9943f50fcd7e552a5cbad49cb191142c500a0a11b7"),
    ("https://snapshot.debian.org/archive/debian/20260831T204404Z/pool/main/e/expat/expat_2.8.4-1.debian.tar.xz",
     "debian.tar.xz", "a90e0731e6ccdee5f4368a69ab12cf8cc9f5f29e7e61959e2e839d4ca00361fc"),
    (f"https://www.python.org/ftp/python/{os.environ['PYTHON_VERSION']}/Python-{os.environ['PYTHON_VERSION']}.tar.xz",
     "python.tar.xz", os.environ["PYTHON_SHA256"]),
)
for url, filename, expected in sources:
    with urlopen(url, timeout=60) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != expected:
        raise SystemExit(f"Source checksum mismatch: {filename}")
    Path(filename).write_bytes(data)
PY
tar -xf expat.tar.gz -C expat --strip-components=1
tar -xf debian.tar.xz -C expat
tar -xf python.tar.xz -C python --strip-components=1
cd /src/expat
dpkg-buildpackage --no-sign -b -j2
make -C build check
dpkg -i /src/libexpat1_2.8.4-1_*.deb /src/libexpat1-dev_2.8.4-1_*.deb
cp /src/libexpat1_2.8.4-1_*.deb /out/

# Use the installed interpreter's headers and compiler flags to preserve its ABI.
extension="$(python3-config --extension-suffix)"
cc -shared -fPIC $(python3-config --cflags) \
    $(dpkg-buildflags --get CFLAGS) $(dpkg-buildflags --get CPPFLAGS) \
    -I/usr/local/include/python3.13/internal \
    /src/python/Modules/pyexpat.c \
    -o "/out/python/lib/python3.13/lib-dynload/pyexpat${extension}" \
    -lexpat $(python3-config --ldflags) $(dpkg-buildflags --get LDFLAGS)
cp "/out/python/lib/python3.13/lib-dynload/pyexpat${extension}" /usr/local/lib/python3.13/lib-dynload/
python -c 'import pyexpat; assert pyexpat.version_info >= (2, 8, 4), pyexpat.EXPAT_VERSION'
PYTHONPATH=/src/python/Lib python -m test test_pyexpat test_xml_etree test_xml_etree_c
