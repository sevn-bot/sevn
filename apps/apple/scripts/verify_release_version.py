#!/usr/bin/env python3
"""Assert a packaged Sevn.app version advances the published Sparkle appcast."""

from __future__ import annotations

import argparse
import plistlib
import re
import sys
from pathlib import Path
from xml.parsers import expat

_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*$")


def _parse_version(raw: str) -> tuple[int, ...]:
    if not _VERSION_RE.fullmatch(raw):
        raise ValueError(f"invalid marketing version: {raw!r}")
    return tuple(int(part) for part in raw.split("."))


def _compare_versions(current: tuple[int, ...], previous: tuple[int, ...]) -> int:
    width = max(len(current), len(previous))
    left = current + (0,) * (width - len(current))
    right = previous + (0,) * (width - len(previous))
    return (left > right) - (left < right)


def _appcast_versions(path: Path) -> tuple[list[str], list[int]]:
    versions: list[str] = []
    builds: list[int] = []
    item_depth = 0
    stack: list[tuple[str, list[str], bool]] = []

    def add_candidate(key: str, value: str) -> None:
        value = value.strip()
        if not value:
            return
        if key == "shortVersionString":
            versions.append(value)
        elif value.isdigit():
            builds.append(int(value))
        else:
            versions.append(value)

    def start_element(name: str, attrs: dict[str, str]) -> None:
        nonlocal item_depth
        local = name.rsplit(":", 1)[-1]
        if local == "item":
            item_depth += 1
        collect = item_depth > 0 and local in {"version", "shortVersionString"}
        stack.append((local, [], collect))
        if item_depth > 0:
            for attr, value in attrs.items():
                key = attr.rsplit(":", 1)[-1]
                if key in {"version", "shortVersionString"}:
                    add_candidate(key, value)

    def character_data(data: str) -> None:
        if stack and stack[-1][2]:
            stack[-1][1].append(data)

    def end_element(_name: str) -> None:
        nonlocal item_depth
        local, text, collect = stack.pop()
        if item_depth > 0 and collect:
            add_candidate(local, "".join(text))
        if local == "item":
            item_depth -= 1

    parser = expat.ParserCreate()
    parser.StartElementHandler = start_element
    parser.CharacterDataHandler = character_data
    parser.EndElementHandler = end_element
    with path.open("rb") as handle:
        parser.ParseFile(handle)
    return versions, builds


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("app", type=Path)
    parser.add_argument("--appcast", type=Path)
    parser.add_argument("--expected-version")
    parser.add_argument("--expected-build")
    args = parser.parse_args(argv)

    info_path = args.app / "Contents" / "Info.plist"
    try:
        with info_path.open("rb") as handle:
            info = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException) as exc:
        print(f"could not read {info_path}: {exc}", file=sys.stderr)
        return 1
    version = str(info.get("CFBundleShortVersionString", ""))
    build_raw = str(info.get("CFBundleVersion", ""))
    try:
        current_version = _parse_version(version)
        current_build = int(build_raw)
    except ValueError:
        print(f"invalid bundle version {version!r} ({build_raw!r})", file=sys.stderr)
        return 1
    if current_build <= 0:
        print(f"invalid bundle build number: {build_raw!r}", file=sys.stderr)
        return 1
    if args.expected_version is not None and version != args.expected_version:
        print(
            f"CFBundleShortVersionString {version!r} != expected {args.expected_version!r}",
            file=sys.stderr,
        )
        return 1
    if args.expected_build is not None and build_raw != args.expected_build:
        print(f"CFBundleVersion {build_raw!r} != expected {args.expected_build!r}", file=sys.stderr)
        return 1
    if args.appcast is not None:
        try:
            prior_versions, prior_builds = _appcast_versions(args.appcast)
        except (OSError, expat.ExpatError) as exc:
            print(f"could not parse appcast {args.appcast}: {exc}", file=sys.stderr)
            return 1
        for prior in prior_versions:
            try:
                prior_version = _parse_version(prior)
            except ValueError:
                print(f"invalid appcast version {prior!r}", file=sys.stderr)
                return 1
            if _compare_versions(current_version, prior_version) <= 0:
                print(
                    f"bundle version {version!r} does not advance appcast version {prior!r}",
                    file=sys.stderr,
                )
                return 1
        for prior_build in prior_builds:
            if current_build <= prior_build:
                print(
                    f"bundle build {current_build} does not advance appcast build {prior_build}",
                    file=sys.stderr,
                )
                return 1
    print(f"release version ok: {version} ({current_build})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
