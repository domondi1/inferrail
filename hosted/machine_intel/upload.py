"""Sign and upload a profile store to the service that sells from it (operators only).

    INTEL_UPLOAD_SECRET=... python -m hosted.machine_intel.upload profiles.sqlite3 INDEX.json ORIGIN

Refuses unless the store carries exactly the published index. The service verifies the signature,
checks the file, and never replaces a published snapshot with different content.
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import os
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path


def main() -> None:
    store, published, origin = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3].rstrip("/")
    meta = dict(sqlite3.connect(store).execute("SELECT k, v FROM meta"))
    if (json.dumps(json.loads(meta["index"]), indent=1) + "\n").encode() != published.read_bytes():
        raise SystemExit("the store's index is not the published one: refused")
    body = gzip.compress(store.read_bytes(), 6)
    stamp = str(int(time.time()))
    message = f"{stamp}.{hashlib.sha256(body).hexdigest()}".encode()
    secret = os.environ["INTEL_UPLOAD_SECRET"].encode()
    headers = {
        "content-type": "application/octet-stream",
        "x-intel-timestamp": stamp,
        "x-intel-signature": hmac.new(secret, message, hashlib.sha256).hexdigest(),
    }
    request = urllib.request.Request(f"{origin}/intel/ops/v1/snapshot", body, headers)
    with urllib.request.urlopen(request, timeout=300) as r:
        print(r.read().decode())


if __name__ == "__main__":
    main()
