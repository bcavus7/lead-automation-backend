import logging

from fastapi import FastAPI, HTTPException, Response, status
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from .database import SessionLocal
from .models import Inquiry
from .schemas import InquiryCreate, InquiryRead


app = FastAPI()
logger = logging.getLogger(__name__)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/db", responses={503: {"description": "Database unavailable"}})
def database_health() -> dict[str, str]:
    try:
        with SessionLocal() as session:
            session.execute(text("SELECT 1")).scalar_one()
    except SQLAlchemyError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable",
        ) from error
    return {"status": "ok"}


@app.post(
    "/webhooks/inquiries",
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"model": InquiryRead, "description": "Existing inquiry"},
        503: {"description": "Database unavailable"},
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

            return InquiryRead.model_validate(inquiry)
    except SQLAlchemyError as error:
        logger.error("Database error while saving inquiry (%s)", type(error).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable",
        ) from None
