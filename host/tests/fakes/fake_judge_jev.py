"""Fake ``judge-jev`` binary for the ``JevJudge`` evaluator tests (plan 0095).

``install(bin_dir, verdict=..., code=...)`` writes an executable ``judge-jev`` shim
into ``bin_dir`` and returns the log file it appends to. Put ``bin_dir`` first on
``PATH``. Each run records its argv and the text of every argument that names an
existing file (the ``--input`` payload) as one JSON line, prints
``{"verdict": <verdict>}`` (unless ``verdict`` is empty) and exits with ``code``.
The verdict and log path are baked into the shim, so a caller that strips the
environment still reaches this fake. No network.

Each run also records ``key_sha256``: the SHA-256 of its ``TYPESAFE_API_KEY``, or
``None`` when that is not set; and ``env_names``, the names of its environment
variables. No environment value is ever written.
"""

from __future__ import annotations

import hashlib
import json
import os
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


def key_hash(key: str) -> str:
    """The ``key_sha256`` a run records when it is given ``key``."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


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
    record = {
        "argv": rest,
        "files": files,
        "stdin": stdin,
        "key_sha256": None if key is None else key_hash(key),
        "env_names": sorted(os.environ),
    }
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
    if verdict:
        sys.stdout.write(json.dumps({"verdict": verdict}) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
