"""The local, origin-guarded webhook endpoint."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Request
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse

from sevn.log import logger
from sevn.protocol.hub import Hub
from sevn.routines.webhooks import MAX_BODY, WebhookError, accept, parse_headers
from sevn.secrets.errors import SecretsBackendError

type HubLookup = Callable[[], Hub]


def hooks_router(hub_for_request: HubLookup) -> APIRouter:
    router = APIRouter()

    @router.post("/hooks/{route_id}")
    async def signed_webhook(request: Request, route_id: str) -> JSONResponse:
        try:
            digest, delivery = parse_headers(
                request.headers.get("x-sevn-signature"), request.headers.get("x-sevn-delivery")
            )
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_BODY:
                    raise WebhookError(413, "body_too_large")
                body.extend(chunk)
            job_id = await accept(hub_for_request(), route_id, digest, delivery, bytes(body))
        except WebhookError as exc:
            return JSONResponse({"error": exc.code}, status_code=exc.status)
        except ClientDisconnect:
            return JSONResponse({"error": "client_disconnected"}, status_code=400)
        except SecretsBackendError:
            return JSONResponse({"error": "secrets_unavailable"}, status_code=503)
        except SQLAlchemyError:
            logger.error("webhook persistence failed")
            return JSONResponse({"error": "webhook_persistence_failed"}, status_code=500)
        if job_id is None:
            return JSONResponse({"duplicate": True})
        return JSONResponse({"job_id": job_id}, status_code=202)

    return router
