import logging
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Response, status
from fastapi.security import APIKeyHeader
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from .admin import router as admin_router
from .config import get_settings
from .database import SessionLocal
from .events import configure_events, log_event
from .models import Inquiry
from .schemas import InquiryCreate, InquiryRead
from .webhook import WebhookRoute


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_settings().validate_api()
    configure_events()
    yield


app = FastAPI(lifespan=lifespan)
# Declare the security scheme for OpenAPI. WebhookRoute verifies it before parsing.
webhooks = APIRouter(
    route_class=WebhookRoute, dependencies=[Depends(APIKeyHeader(name="X-API-Key"))]
)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/db", responses={503: {"description": "Database unavailable"}})
def database_health() -> dict[str, str]:
    try:
        with SessionLocal() as session:
            session.execute(text("SELECT 1")).scalar_one()
    except SQLAlchemyError:
        log_event("database_health_failed", level=logging.ERROR, database_error=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable",
        ) from None
    return {"status": "ok"}


@webhooks.post(
    "/webhooks/inquiries",
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"model": InquiryRead, "description": "Existing inquiry"},
        400: {"description": "Invalid content length"},
        401: {"description": "Missing or invalid API key"},
        413: {"description": "Request body exceeds 256 KiB"},
        415: {"description": "Unsupported media type or content encoding"},
        422: {"description": "Invalid inquiry"},
        503: {"description": "Webhook authentication or database unavailable"},
    },
)
def receive_inquiry(payload: InquiryCreate, response: Response) -> InquiryRead:
    statement = (
        insert(Inquiry)
        .values(**payload.model_dump())
        .on_conflict_do_nothing(index_elements=[Inquiry.source, Inquiry.external_id])
        .returning(Inquiry)
    )

    try:
        with SessionLocal.begin() as session:
            inquiry = session.scalars(statement).one_or_none()
            if inquiry is None:
                # A separate query can see the row committed by a concurrent request.
                inquiry = session.scalars(
                    select(Inquiry).where(
                        Inquiry.source == payload.source,
                        Inquiry.external_id == payload.external_id,
                    )
                ).one()
                response.status_code = status.HTTP_200_OK

            result = InquiryRead.model_validate(inquiry)
        log_event("inquiry_duplicate" if response.status_code == 200 else "inquiry_received", result.id)
        return result
    except SQLAlchemyError:
        log_event("intake_failed", level=logging.ERROR, database_error=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable",
        ) from None


app.include_router(webhooks)
app.include_router(admin_router)
