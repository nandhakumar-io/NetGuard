from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

from app.core.config import settings

_engine_kwargs: dict = {"pool_pre_ping": True}
if not settings.DATABASE_URL.startswith("sqlite"):
    _engine_kwargs.update(
        {
            "pool_size": max(5, int(settings.DB_POOL_SIZE)),
            "max_overflow": max(0, int(settings.DB_MAX_OVERFLOW)),
            "pool_timeout": max(1, int(settings.DB_POOL_TIMEOUT_SECONDS)),
            "pool_recycle": max(60, int(settings.DB_POOL_RECYCLE_SECONDS)),
        }
    )

engine = create_engine(settings.DATABASE_URL, **_engine_kwargs)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    """FastAPI dependency that yields a DB session and closes it afterwards."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
