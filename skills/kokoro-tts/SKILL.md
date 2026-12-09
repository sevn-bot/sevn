---
name: kokoro-tts
description: Generate offline speech from text using provisioned Kokoro ONNX assets.
version: "1.0.0"
---

# Kokoro TTS

Use the host's Kokoro voice capability when available. For a local script run,
install `kokoro-onnx` and `soundfile` in the operator-managed environment and
use model and voice assets already provisioned on the host.

Run `scripts/generate.py` with a UTF-8 input text file and explicit local
model, voice-asset, and WAV output paths. Choose a voice that is available in
the provisioned assets, and keep the original text. Report the output path and
voice used.
