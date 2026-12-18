"""Whether an eval run is still alive (plan 0095 D3).

An eval run, offline or online, holds an exclusive ``flock`` on
``$SEVN_HOME/evals/runs/<run_id>/lock`` for its whole life. An offline run also keeps one
empty file per case job in ``jobs/`` beside it. The folder
is removed when the run ends; the case workspaces stay apart, under ``evals/work/``. Another
process (a starting host) reads the lock without waiting: held means the runner is alive
and its jobs and run must be left alone. The kernel drops the lock when the runner exits,
however it exits.
"""

from __future__ import annotations

import fcntl
import os
import shutil
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from sevn.paths import Paths

_LOCK = "lock"
_JOBS = "jobs"


def work_root() -> Path:
    """Case workspaces: ``<run_id>/<case>``."""
    return Paths.from_env().home / "evals" / "work"


def _runs_root() -> Path:
    return Paths.from_env().home / "evals" / "runs"


@contextmanager
def hold(run_id: str) -> Generator[None]:
    """Hold the run's lock while the block runs, then remove its folder."""
    run_dir = _runs_root() / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(run_dir / _LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)
        os.close(fd)


def note_job(run_id: str, job_id: str) -> None:
    """Record that ``job_id`` belongs to the run ``run_id``."""
    jobs = _runs_root() / run_id / _JOBS
    jobs.mkdir(parents=True, exist_ok=True)
    (jobs / job_id).touch()


def live() -> tuple[set[str], set[str]]:
    """The run ids whose runner is alive, and the job ids of those runs. Blocks briefly."""
    runs: set[str] = set()
    jobs: set[str] = set()
    root = _runs_root()
    if not root.is_dir():
        return runs, jobs
    for run_dir in root.iterdir():
        if run_dir.is_dir() and _held(run_dir / _LOCK):
            runs.add(run_dir.name)
            listed = run_dir / _JOBS
            if listed.is_dir():
                jobs.update(path.name for path in listed.iterdir())
    return runs, jobs


def _held(lock: Path) -> bool:
    try:
        fd = os.open(lock, os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


__all__ = ["hold", "live", "note_job", "work_root"]
