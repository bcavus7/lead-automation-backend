from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import ConfigError, get_settings


try:
    engine = create_engine(
        get_settings().database(),
        connect_args={"connect_timeout": 3},
        pool_pre_ping=True,
        hide_parameters=True,
    )
except (SQLAlchemyError, ValueError, TypeError):
    raise ConfigError("DATABASE_URL is invalid.") from None

SessionLocal = sessionmaker(bind=engine)


class Base(DeclarativeBase):
    pass
