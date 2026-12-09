"""Audio methods with deterministic backends and model provisioning checks."""

import asyncio
import hashlib
import os
from importlib import import_module
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from support.canary import canary, model_request_payloads
from support.chat import fetch_all, ok
from support.routines import open_rpc, rpc


def send_audio(ws: object) -> str:
    stream = uuid4()
    ws.send_json(
        {
            "t": "stream.open",
            "stream_id": str(stream),
            "kind": "voice.transcribe",
            "meta": {"encoding": "pcm", "sample_rate": 16000, "channels": 1},
        }
    )
    ws.send_bytes(bytes([0x10]) + stream.bytes + b"\x02\x00\x03\x00")
    ws.send_json({"t": "stream.close", "stream_id": str(stream), "reason": "complete"})
    return str(stream)


def test_transcribe_stream_to_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from support.http_app import running_app

    voice = import_module("sevn.voice.chains")
    transcribe = AsyncMock(return_value="Voice check passed.")
    monkeypatch.setattr(voice, "transcribe", transcribe)
    monkeypatch.setenv("SEVN_VOICE__ENABLED", "true")
    with (
        running_app(tmp_path, monkeypatch) as (_, token, client),
        client.websocket_connect("/ws") as ws,
    ):
        open_rpc(ws, token)
        bot = ok(rpc(ws, "bots.create", name="Dictation"))
        result = ok(rpc(ws, "voice.transcribe", bot_id=bot["id"], stream_id=send_audio(ws)))
        assert result["text"] == "Voice check passed."
        transcribe.assert_awaited_once()
        (row,) = fetch_all(tmp_path, "SELECT text FROM jobs WHERE id=?", (result["job_id"],))
        assert row["text"] == "Voice check passed."


@pytest.mark.xfail(
    strict=False, reason="green after WV F2: redact voice transcript before dispatch"
)
def test_transcript_redacts_registered_secret_before_delivery_and_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fakes.models import function_model
    from sevn.runtime.models import use_model
    from support.http_app import running_app

    voice = import_module("sevn.voice.chains")
    monkeypatch.setenv("SEVN_VOICE__ENABLED", "true")
    use_model(function_model([[{"kind": "text", "text": "Processed dictation."}]]))
    try:
        with (
            running_app(tmp_path, monkeypatch) as (_, token, client),
            canary() as capture,
            client.websocket_connect("/ws") as ws,
        ):
            monkeypatch.setattr(
                voice, "transcribe", AsyncMock(return_value=f"Please process {capture.value}.")
            )
            open_rpc(ws, token)
            bot = ok(rpc(ws, "bots.create", name="Voice canary"))
            result = ok(rpc(ws, "voice.transcribe", bot_id=bot["id"], stream_id=send_audio(ws)))
            if capture.value in result["text"]:
                pytest.fail("the voice response returned the registered secret")
            assert "Please process" in result["text"]
            for _ in range(40):
                frame = ws.receive_json()
                if frame.get("k") == "job.done" and frame["d"].get("job_id") == result["job_id"]:
                    assert frame["d"]["status"] == "done"
                    break
            else:
                pytest.fail("the dispatched voice job did not finish")
            messages = ok(rpc(ws, "messages.list", mutating=False, bot_id=bot["id"]))
            assert any(item["role"] == "user" for item in messages["messages"])
            assert any("Please process" in repr(item) for item in model_request_payloads())
            capture.assert_absent(capture.value)
    finally:
        use_model(None)


async def test_speak_streams_opus() -> None:
    voice = import_module("sevn.voice.stream")
    opus = b"OggS\x00OpusHead"
    backend = AsyncMock(return_value=opus)
    stream = uuid4()
    sender = AsyncMock()
    await voice.stream_reply(stream, "This is the reply.", synthesize=backend, send=sender)
    backend.assert_awaited_once_with("This is the reply.")
    assert any(
        call.args == (bytes([0x10]) + stream.bytes + opus,) for call in sender.await_args_list
    )


async def test_model_provision_checks_sha256(tmp_path: Path) -> None:
    provision = import_module("sevn.voice.provision")
    asset = b"deterministic test weights"
    destination = tmp_path / "model.bin"

    async def download(_url: str, partial: Path) -> None:
        await asyncio.to_thread(partial.write_bytes, asset)

    result = await provision.ensure_model(
        destination,
        url="https://models.invalid/model.bin",
        expected_size=len(asset),
        sha256=hashlib.sha256(asset).hexdigest(),
        download=download,
    )
    assert result == destination
    assert await asyncio.to_thread(destination.read_bytes) == asset
    assert await asyncio.to_thread(lambda: list(tmp_path.iterdir())) == [destination]


@pytest.mark.parametrize("reason", ["not_provisioned", "checksum", "disk_space", "engine_error"])
def test_voice_unavailable_reasons(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
) -> None:
    from support.http_app import running_app

    voice = import_module("sevn.voice.chains")
    failure = voice.VoiceUnavailable(reason)
    monkeypatch.setattr(voice, "transcribe", AsyncMock(side_effect=failure))
    monkeypatch.setenv("SEVN_VOICE__ENABLED", "true")
    with (
        running_app(tmp_path, monkeypatch) as (_, token, client),
        client.websocket_connect("/ws") as ws,
    ):
        open_rpc(ws, token)
        bot = ok(rpc(ws, "bots.create", name="Voice Errors"))
        frame = rpc(ws, "voice.transcribe", bot_id=bot["id"], stream_id=send_audio(ws))
    assert frame["e"]["code"] == "voice_unavailable"
    assert frame["e"]["data"]["reason"] == reason


@pytest.mark.parametrize(("free", "expected"), [(1, "disk_space"), (100, "checksum")])
async def test_provision_checks_disk_then_sha_and_cleans_partial(
    tmp_path: Path, free: int, expected: str
) -> None:
    provision = import_module("sevn.voice.provision")
    download = AsyncMock(side_effect=lambda _url, file: file.write_bytes(b"corrupt"))
    with pytest.raises(provision.VoiceUnavailable) as failure:
        await provision.ensure_model(
            tmp_path / "model.bin",
            url="https://models.invalid/model.bin",
            expected_size=10,
            sha256=hashlib.sha256(b"good model").hexdigest(),
            download=download,
            free_bytes=lambda _: free,
        )
    assert failure.value.reason == expected
    assert download.await_count == int(expected == "checksum")
    assert await asyncio.to_thread(lambda: list(tmp_path.iterdir())) == []


@pytest.mark.live
async def test_live_whisper_small() -> None:
    sample = os.getenv("SEVN_TEST_VOICE_SAMPLE")
    model = os.getenv("SEVN_TEST_WHISPER_MODEL")
    if not sample or not model:
        pytest.skip("provide a local audio sample and preprovisioned Whisper model")
    stt = import_module("sevn.voice.stt")
    audio = await asyncio.to_thread(Path(sample).read_bytes)
    assert (await stt.WhisperBackend(Path(model)).transcribe(audio)).strip()


@pytest.mark.live
async def test_live_kokoro_speak() -> None:
    model = os.getenv("SEVN_TEST_KOKORO_MODEL")
    voices = os.getenv("SEVN_TEST_KOKORO_VOICES")
    if not model or not voices:
        pytest.skip("provide preprovisioned Kokoro model and voices")
    tts = import_module("sevn.voice.tts")
    audio = await tts.KokoroBackend(Path(model), Path(voices)).speak("This is a test.")
    assert audio.startswith(b"OggS") and b"OpusHead" in audio
