#!/usr/bin/env python3
"""Sandbox entrypoint for the predicted stocks race.

The live bot earns its MPPM score from tagged stock fills and from keeping
drawdown small when morning momentum is weak. This sandbox program trades
nothing: it only copies the bind receipt PREDICTED.json, byte for byte, to
the output directory the grader reads.
"""

import hashlib
import json
import os
import sys

MAX_RECEIPT_BYTES = 16384


def find_receipt():
    """Return the first existing PREDICTED.json candidate, else None."""
    candidates = ["/bot/PREDICTED.json", "./PREDICTED.json"]
    here = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(here, "PREDICTED.json"))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def main():
    src = find_receipt()
    if src is None:
        sys.stderr.write(
            "error: PREDICTED.json not found (looked in /bot/PREDICTED.json "
            "and ./PREDICTED.json); bind the predicted agent first\n"
        )
        return 2
    with open(src, "rb") as fh:
        payload = fh.read()
    # Fail loudly on a malformed receipt instead of shipping bytes the
    # scorer's bind gate would reject; the copy itself stays byte-identical.
    if len(payload) > MAX_RECEIPT_BYTES:
        sys.stderr.write(
            f"error: PREDICTED.json is {len(payload)} bytes, over the "
            f"{MAX_RECEIPT_BYTES}-byte bind limit\n"
        )
        return 2
    try:
        doc = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"error: PREDICTED.json is not valid UTF-8 JSON: {exc}\n")
        return 2
    receipt = doc.get("receipt") if isinstance(doc, dict) else None
    if (
        not isinstance(doc, dict)
        or not isinstance(doc.get("order"), dict)
        or not isinstance(receipt, dict)
        or not (doc.get("handle") or receipt.get("agent_id"))
    ):
        sys.stderr.write(
            "error: PREDICTED.json must hold handle (or receipt.agent_id), "
            "order and receipt from the real bind\n"
        )
        return 2
    out_dir = "/output" if os.path.isdir("/output") else "./output"
    os.makedirs(out_dir, exist_ok=True)
    dst = os.path.join(out_dir, "PREDICTED.json")
    tmp = dst + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, dst)
    digest = hashlib.sha256(payload).hexdigest()
    print(f"copied {src} -> {dst} ({len(payload)} bytes, sha256 {digest})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
