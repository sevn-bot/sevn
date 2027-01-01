"""Fake ``judge-jev`` binary for the ``JevJudge`` evaluator tests (plan 0095).

``install(bin_dir, verdict=..., code=...)`` writes an executable ``judge-jev`` shim
into ``bin_dir`` and returns the log file it appends to. Put ``bin_dir`` first on
``PATH``. Each run records its argv and the text of every argument that names an
existing file (the ``--input`` payload) as one JSON line, prints
``{"verdict": <verdict>}`` (unless ``verdict`` is empty) and exits with ``code``.
The verdict and log path are baked into the shim, so a caller that strips the
environment still reaches this fake. No network.

Each run records a salted scrypt verifier for the synthetic ``TYPESAFE_API_KEY``, or
``None`` when that is not set; and ``env_names``, the names of its environment
variables. No environment value is ever written.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shlex
import sys
from pathlib import Path


def install(bin_dir: Path, *, verdict: str = "pass", code: int = 0) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    log = bin_dir / "judge-jev.log"
    log.write_text("", encoding="utf-8")
    shim = bin_dir / "judge-jev"
    args = " ".join(
        shlex.quote(item)
        for item in (sys.executable, str(Path(__file__).resolve()), str(log), verdict, str(code))
    )
    shim.write_text(f'#!/bin/sh\nexec {args} -- "$@"\n', encoding="utf-8")
    shim.chmod(0o700)
    return log


def calls(log: Path) -> list[dict[str, object]]:
    """Every recorded run, oldest first."""
    found: list[dict[str, object]] = []
    for line in log.read_text(encoding="utf-8").splitlines():
        if line.strip():
            found.append(json.loads(line))
    return found


def _derive(key: str, salt: bytes) -> str:
    return hashlib.scrypt(key.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def matches_key(record: dict[str, object], expected: str | None) -> bool:
    """Check a synthetic key without recording the key or a stable fingerprint."""
    proof = record["key_proof"]
    if expected is None:
        return proof is None
    if not isinstance(proof, str):
        return False
    salt, digest = proof.split(":")
    return secrets.compare_digest(_derive(expected, bytes.fromhex(salt)), digest)


def _main(argv: list[str]) -> int:
    log, verdict, code = Path(argv[0]), argv[1], int(argv[2])
    rest = argv[4:] if len(argv) > 3 and argv[3] == "--" else argv[3:]
    files: dict[str, str] = {}
    for item in rest:
        path = Path(item)
        if path.is_file():
            files[item] = path.read_text(encoding="utf-8", errors="replace")
    stdin = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
    key = os.environ.get("TYPESAFE_API_KEY")
    salt = secrets.token_bytes(16)
    record = {
        "argv": rest,
        "files": files,
        "stdin": stdin,
        "key_proof": None if key is None else f"{salt.hex()}:{_derive(key, salt)}",
        "env_names": sorted(os.environ),
    }
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
    if verdict:
        sys.stdout.write(json.dumps({"verdict": verdict}) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
