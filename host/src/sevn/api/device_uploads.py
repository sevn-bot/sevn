"""``device.upload``: a paired device uploads a file for its outstanding call (plan 0085 D10)."""

from __future__ import annotations

from sevn.api.errors import raise_protocol
from sevn.contracts.devices import DeviceUploadParams, DeviceUploadResult
from sevn.devices import uploads
from sevn.domain.errors import DomainError
from sevn.protocol.registry import Ctx, method


@method("device.upload", params=DeviceUploadParams, result=DeviceUploadResult, mutating=True)
async def device_upload(ctx: Ctx, params: DeviceUploadParams) -> DeviceUploadResult:
    # Loopback (token / cookie) sessions have no device: ``forbidden``.
    device_id = None if ctx.loopback else ctx.device_id
    try:
        return await uploads.upload(ctx, device_id, params)
    except DomainError as exc:
        # The bot's workspace cannot take the file: ``path_outside_workspace``.
        raise_protocol(exc)
