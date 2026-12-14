import json
import math
import os
import re
from hmac import compare_digest

from fastapi import HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute


MAX_BODY_BYTES = 256 * 1024
JSON_TYPE = re.compile(
    r'application/json(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?', re.I | re.ASCII
)


def authenticate(request: Request) -> None:
    key = os.getenv("WEBHOOK_API_KEY", "")
    if len(key) < 32 or not key.isascii() or not key.isprintable() or " " in key:
        raise HTTPException(503, "Webhook authentication unavailable")

    supplied = request.headers.getlist("x-api-key")
    if len(supplied) != 1 or not compare_digest(supplied[0].encode("latin-1"), key.encode("ascii")):
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "APIKey"})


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
            value = json.loads((await self.body()).decode("utf-8"))
            validate_json_values(value)
            return value
        except (ValueError, RecursionError):
            raise HTTPException(422, "Invalid inquiry") from None


class WebhookRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def protected(request: Request) -> Response:
            # FastAPI normally parses the body before resolving dependencies.
            authenticate(request)
            types = request.headers.getlist("content-type")
            encodings = request.headers.getlist("content-encoding")
            if len(types) != 1 or not JSON_TYPE.fullmatch(types[0].strip()):
                raise HTTPException(415, "Unsupported media type")
            if encodings and (len(encodings) != 1 or encodings[0].strip().lower() != "identity"):
                raise HTTPException(415, "Unsupported content encoding")

            try:
                return await handler(WebhookRequest(request.scope, request.receive))
            except RequestValidationError:
                raise HTTPException(422, "Invalid inquiry") from None

        return protected
