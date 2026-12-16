import json
import math
import re
from hmac import compare_digest

from fastapi import HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from .config import ConfigError, get_settings


MAX_BODY_BYTES = 256 * 1024
JSON_TYPE = re.compile(
    r'application/json(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?', re.I | re.ASCII
)


def authenticate(request: Request, *, admin: bool = False) -> None:
    try:
        settings = get_settings()
        key = settings.admin_key() if admin else settings.webhook_key()
    except ConfigError:
        service = "Admin" if admin else "Webhook"
        raise HTTPException(503, f"{service} authentication unavailable") from None

    supplied = request.headers.getlist("x-admin-api-key" if admin else "x-api-key")
    if len(supplied) != 1 or not compare_digest(supplied[0].encode("latin-1"), key.encode("ascii")):
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "APIKey"})


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # Reject ambiguous fields before the decoder discards an earlier value.
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def validate_json_values(value) -> None:
    # Python's JSON decoder accepts values that PostgreSQL text and JSONB reject.
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError
        value.encode("utf-8")  # Reject unpaired surrogate escapes.
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError
    elif isinstance(value, dict):
        for key, item in value.items():
            validate_json_values(key)
            validate_json_values(item)
    elif isinstance(value, list):
        for item in value:
            validate_json_values(item)


class WebhookRequest(Request):
    async def stream(self):
        lengths = self.headers.getlist("content-length")
        declared = None
        if lengths:
            if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
                raise HTTPException(400, "Invalid content length")
            digits = lengths[0].lstrip("0") or "0"
            if len(digits) > len(str(MAX_BODY_BYTES)) or int(digits) > MAX_BODY_BYTES:
                raise HTTPException(413, "Request body too large")
            declared = int(digits)

        received = 0
        async for chunk in super().stream():
            received += len(chunk)
            if received > MAX_BODY_BYTES:
                raise HTTPException(413, "Request body too large")
            yield chunk
        if declared is not None and received != declared:
            raise HTTPException(400, "Invalid content length")

    async def json(self):
        # Decode explicitly. json.loads(bytes) also accepts UTF-16 and UTF-32.
        try:
            value = json.loads((await self.body()).decode("utf-8"), object_pairs_hook=_unique_object)
            validate_json_values(value)
            return value
        except (ValueError, RecursionError):
            raise HTTPException(422, "Invalid inquiry") from None


class ProtectedRoute(APIRoute):
    admin = False

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def protected(request: Request) -> Response:
            # FastAPI normally parses the body before resolving dependencies.
            authenticate(request, admin=self.admin)
            try:
                if request.method == "GET":
                    return await handler(request)
                return await handler(self.json_request(request))
            except RequestValidationError:
                raise HTTPException(422, "Invalid request" if self.admin else "Invalid inquiry") from None

        return protected

    @staticmethod
    def json_request(request: Request) -> WebhookRequest:
        types = request.headers.getlist("content-type")
        encodings = request.headers.getlist("content-encoding")
        if len(types) != 1 or not JSON_TYPE.fullmatch(types[0].strip()):
            raise HTTPException(415, "Unsupported media type")
        if encodings and (len(encodings) != 1 or encodings[0].strip().lower() != "identity"):
            raise HTTPException(415, "Unsupported content encoding")
        return WebhookRequest(request.scope, request.receive)


class WebhookRoute(ProtectedRoute):
    pass
