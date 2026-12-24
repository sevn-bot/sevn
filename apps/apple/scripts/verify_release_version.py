#!/usr/bin/env python3
"""Assert a packaged Sevn.app version advances the published Sparkle appcast."""

from __future__ import annotations

import argparse
import plistlib
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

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
    root = ET.parse(path).getroot()  # noqa: S314 — appcast is fetched from our HTTPS feed
    versions: list[str] = []
    builds: list[int] = []
    for item in root.iter():
        if item.tag.rsplit("}", 1)[-1] != "item":
            continue
        for element in item.iter():
            candidates: list[tuple[str, str]] = []
            tag = element.tag.rsplit("}", 1)[-1]
            if tag in {"version", "shortVersionString"} and element.text:
                text = element.text.strip()
                if text:
                    candidates.append((tag, text))
            for attr, value in element.attrib.items():
                key = attr.rsplit("}", 1)[-1]
                if key in {"version", "shortVersionString"} and value.strip():
                    candidates.append((key, value.strip()))
            for key, value in candidates:
                if key == "shortVersionString":
                    versions.append(value)
                elif value.isdigit():
                    builds.append(int(value))
                else:
                    versions.append(value)
    return versions, builds


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("app", type=Path)
    parser.add_argument("--appcast", type=Path)
    parser.add_argument("--expected-version")
    parser.add_argument("--expected-build")
    args = parser.parse_args()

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
        except (OSError, ET.ParseError) as exc:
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
