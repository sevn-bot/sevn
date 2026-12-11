"""Owner-scoped speech methods using the authenticated session's streams."""

from __future__ import annotations

import asyncio
from importlib.util import find_spec
from uuid import uuid4

from sevn.api.messages import messages_send
from sevn.config import Settings
from sevn.contracts.errors import ProtocolError
from sevn.contracts.methods import (
    EmptyParams,
    MessagesSendParams,
    VoiceSpeakParams,
    VoiceSpeakResult,
    VoiceStatusResult,
    VoiceTranscribeParams,
    VoiceTranscribeResult,
)
from sevn.decisions.base import object_dict, redact_text
from sevn.domain.session import open_session
from sevn.protocol.registry import Ctx, method
from sevn.protocol.session import Session
from sevn.store.models import Message
from sevn.voice import chains
from sevn.voice.provision import KOKORO, WHISPER, VoiceUnavailable
from sevn.voice.stream import stream_reply


def _transport(ctx: Ctx) -> Session:
    if not isinstance(ctx, Session) or not ctx.supports_streams:
        raise _error(VoiceUnavailable("engine_error"))
    return ctx


def _error(exc: VoiceUnavailable) -> ProtocolError:
    return ProtocolError("voice_unavailable", "voice unavailable", {"reason": exc.reason})


async def _enabled() -> bool:
    settings = await asyncio.to_thread(Settings.load)
    return settings.voice.enabled


@method(
    "voice.transcribe",
    params=VoiceTranscribeParams,
    result=VoiceTranscribeResult,
    mutating=True,
    scope="owner",
)
async def voice_transcribe(ctx: Ctx, params: VoiceTranscribeParams) -> VoiceTranscribeResult:
    session = _transport(ctx)
    stream = session.streams.consume(params.stream_id, "voice.transcribe")
    if not await _enabled():
        raise _error(VoiceUnavailable("not_provisioned"))
    encoding = stream.meta.get("encoding", "opus")
    if encoding not in ("pcm", "opus"):
        raise ProtocolError("invalid_params", "voice encoding must be pcm or opus")
    if encoding == "pcm" and (
        stream.meta.get("sample_rate", 16000) != 16000
        or stream.meta.get("channels", 1) != 1
        or len(stream.audio) % 2 != 0
    ):
        raise ProtocolError("invalid_params", "PCM voice audio must be 16 kHz, mono, and 16-bit")
    if not stream.audio:
        raise ProtocolError("invalid_params", "voice stream is empty")
    try:
        text = redact_text(await chains.transcribe(bytes(stream.audio), encoding)).strip()
    except VoiceUnavailable as exc:
        raise _error(exc) from None
    if text == "":
        raise ProtocolError("invalid_params", "no speech recognized")
    sent = await messages_send(
        ctx, MessagesSendParams(bot_id=params.bot_id, agent_id=params.agent_id, text=text)
    )
    return VoiceTranscribeResult(text=text, job_id=sent.job_id, agent_id=sent.agent_id)


@method(
    "voice.speak", params=VoiceSpeakParams, result=VoiceSpeakResult, mutating=False, scope="owner"
)
async def voice_speak(ctx: Ctx, params: VoiceSpeakParams) -> VoiceSpeakResult:
    session = _transport(ctx)
    if not await _enabled():
        raise _error(VoiceUnavailable("not_provisioned"))
    async with open_session() as db:
        message = await db.get(Message, params.message_id)
        if message is None or message.hidden or message.role != "assistant":
            raise ProtocolError("not_found", "message not found")
        parts = [part for item in message.parts if (part := object_dict(item)) is not None]
        text = " ".join(
            value
            for part in parts
            if part.get("type") == "text"
            if isinstance(value := part.get("text"), str)
        )
    if not text:
        raise ProtocolError("invalid_params", "message has no speech text")
    stream_id = uuid4()
    try:
        await stream_reply(
            stream_id, text, synthesize=chains.synthesize, send=session.send_stream_frame
        )
    except VoiceUnavailable as exc:
        raise _error(exc) from None
    return VoiceSpeakResult(stream_id=stream_id)


@method("voice.status", params=EmptyParams, result=VoiceStatusResult, mutating=False)
async def voice_status(ctx: Ctx, _params: EmptyParams) -> VoiceStatusResult:
    enabled = await _enabled() and isinstance(ctx, Session) and ctx.supports_streams
    if not enabled:
        return VoiceStatusResult(enabled=False, can_transcribe=False, can_speak=False)
    root = chains.model_root()

    def status() -> VoiceStatusResult:
        return VoiceStatusResult(
            enabled=True,
            can_transcribe=find_spec("faster_whisper") is not None
            and all((root / "whisper-small" / item.filename).is_file() for item in WHISPER),
            can_speak=find_spec("kokoro_onnx") is not None
            and all((root / "kokoro" / item.filename).is_file() for item in KOKORO),
        )

    return await asyncio.to_thread(status)
