"""Package the sevn A2UI catalog used to construct the host models."""

import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "contracts/a2ui/sevn-catalog.schema.json"
PACKAGED = ROOT / "host/src/sevn/genui/catalog.schema.json"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    data = SOURCE.read_bytes()
    if parser.parse_args().check:
        if not PACKAGED.is_file() or PACKAGED.read_bytes() != data:
            parser.exit(1, "A2UI catalog drift; run make contracts\n")
    else:
        PACKAGED.write_bytes(data)


if __name__ == "__main__":
    main()
