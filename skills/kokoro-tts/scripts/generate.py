"""Generate a WAV file from local Kokoro ONNX assets."""

import argparse
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("text_file", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--voices", type=Path, required=True)
    parser.add_argument("--voice", default="af_heart")
    parser.add_argument("--speed", type=float, default=1.0)
    args = parser.parse_args()
    if args.speed <= 0:
        parser.error("--speed must be positive")

    import soundfile
    from kokoro_onnx import Kokoro

    synthesis = Kokoro(str(args.model), str(args.voices))
    samples, sample_rate = synthesis.create(
        args.text_file.read_text(encoding="utf-8"), voice=args.voice, speed=args.speed
    )
    soundfile.write(str(args.output), samples, sample_rate)


if __name__ == "__main__":
    main()
