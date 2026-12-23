"""Database configuration with SQLAlchemy."""

import logging
from collections.abc import Generator

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy models."""

    pass


def resolve_database_url(url: str) -> str:
    """Name the PostgreSQL driver explicitly instead of inheriting a default.

    A bare `postgresql://` URL does not say which DBAPI to load — SQLAlchemy
    picks one, and on 2026-09-29 it changed its mind. SQLAlchemy 2.1 made
    `psycopg` (v3) the default for that scheme where 2.0 had used `psycopg2`,
    and `requirements.txt` carried `sqlalchemy>=2.0.0` against
    `psycopg2-binary`, so the first Render build after 2.1.1 shipped resolved a
    driver that was not installed:

        File "sqlalchemy/dialects/postgresql/psycopg.py", line 497, in import_dbapi
            import psycopg
        ModuleNotFoundError: No module named 'psycopg'

    The container never finished importing `app.main`, so the deploy failed and
    the previous release kept serving. Nothing about the application changed;
    the driver underneath it did.

    Rewriting the scheme here is the durable half of the fix. The pin in
    requirements.txt stops the surprise; this stops the *class* of surprise, by
    removing SQLAlchemy's freedom to choose. It also means the pin can be
    relaxed deliberately later without this breaking again.

    `postgresql+psycopg2://` and every other explicit scheme is left alone, as
    is sqlite.
    """
    if url.startswith("postgresql://"):
        return "postgresql+psycopg2://" + url[len("postgresql://"):]
    if url.startswith("postgres://"):
        # Heroku-style alias. SQLAlchemy dropped it in 1.4 and Render hands it
        # out for some databases, so it is normalised rather than left to fail.
        return "postgresql+psycopg2://" + url[len("postgres://"):]
    return url


def _get_engine_kwargs() -> dict:
    """Get database engine kwargs based on database URL."""
    if settings.database_url.startswith("sqlite"):
        return {"connect_args": {"check_same_thread": False}}
    # Render Postgres (since 2026-05-22) has no external pooler; the old 3 + 2
    # was sized for Supabase's. Every in-flight request holds one connection,
    # so 5 let one caller's burst of concurrent reads exhaust the pool and take
    # the service down on 2026-12-10. The shared cluster allows ~100
    # connections with ~58 in use; 15 here (30 during a deploy overlap) fits.
    return {
        "pool_pre_ping": True,  # Check connections before use
        "pool_size": 10,
        "max_overflow": 5,
        "pool_recycle": 300,  # Recycle connections every 5 min
        "pool_timeout": 30,  # Wait up to 30s for connection
    }


# Create engine
engine = create_engine(
    resolve_database_url(settings.database_url),
    echo=settings.debug,
    # A failed save would otherwise print the values it was saving, OAuth tokens
    # included, in the error text that callers log.
    hide_parameters=True,
    **_get_engine_kwargs(),
)

# Session factory
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def init_db() -> None:
    """Create all database tables and apply additive column migrations."""
    # Import models to ensure they're registered with Base
    from app import models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    _ensure_additive_columns()


def _ensure_additive_columns() -> None:
    """Idempotently add new nullable/defaulted columns to existing tables.

    This service has no migration runner wired into deploy — startup relies on
    ``Base.metadata.create_all``, which creates missing tables but never alters
    existing ones. So a new column added to a model would be absent on the
    already-provisioned production table until a manual ALTER is run, breaking
    every query that selects it. This guard closes that gap by adding known
    additive columns when missing, before any request is served. New tables
    (fresh databases) already get the column from ``create_all``; this is a
    no-op there.

    Alembic migrations remain the source of truth for schema history; this is
    the deploy-time safety net given create_all is the only startup hook.
    """
    # Each ALTER is spelled out whole rather than assembled from parts. An
    # f-string reaching sqlalchemy.text() is a SQL-injection taint source
    # whatever it interpolates, so building the statement here keeps every
    # character of executed SQL a literal you can read at its call site.
    # BOOLEAN NOT NULL DEFAULT false is valid on both PostgreSQL and SQLite.
    _add_column_if_missing(
        "qbo_companies",
        "is_sandbox",
        "ALTER TABLE qbo_companies ADD COLUMN is_sandbox BOOLEAN NOT NULL DEFAULT false",
    )
    _add_column_if_missing(
        "api_keys",
        "can_write",
        "ALTER TABLE api_keys ADD COLUMN can_write BOOLEAN NOT NULL DEFAULT false",
        # Runs ONLY on the boot that adds the column, never afterwards. The
        # column defaults to false, so without this every key already in use
        # would start answering 403 to its writes — the Payouts keys create
        # bill payments and vendor credits today.
        #
        # It has to sit inside the add, not beside it: this guard runs on every
        # boot, so a backfill outside that condition would re-grant write to
        # every active key on each deploy and silently undo any key an admin had
        # since made read-only.
        backfill="UPDATE api_keys SET can_write = true WHERE is_active = true",
    )


def _add_column_if_missing(
    table: str, column: str, add_column_sql: str, backfill: str | None = None
) -> None:
    """Run ``add_column_sql`` when ``table.column`` is absent, seeding existing rows.

    ``table`` and ``column`` are what this function INSPECTS; ``add_column_sql``
    is the complete statement it EXECUTES. They are separate parameters rather
    than one assembled string so that no SQL is built here — see the note at the
    call sites.

    ``backfill`` executes in the same transaction as the ALTER and only on the
    boot that performs it, so it describes the state existing rows should start
    in rather than a state this function keeps re-asserting.
    """
    inspector = inspect(engine)
    if table not in inspector.get_table_names():
        return
    if column in {col["name"] for col in inspector.get_columns(table)}:
        return

    try:
        with engine.begin() as conn:
            conn.execute(text(add_column_sql))
            if backfill:
                conn.execute(text(backfill))
        logger.info("Added missing column %s.%s", table, column)
    except (OperationalError, ProgrammingError):
        # Another instance may add the column concurrently on first deploy
        # (Postgres -> DuplicateColumn/ProgrammingError, SQLite ->
        # OperationalError). Re-check rather than crash the boot; only
        # re-raise if the column is genuinely still missing.
        columns_after = {col["name"] for col in inspect(engine).get_columns(table)}
        if column in columns_after:
            logger.info("%s.%s was added concurrently; continuing", table, column)
        else:
            raise


def get_db() -> Generator[Session, None, None]:
    """Dependency that provides a database session.

    expire_on_commit=False: async routes use this session on the event loop.
    With expiry, reading any attribute after a commit (verify_api_key's
    last_used_at commit, an in-request token refresh) reloads the row there,
    checking a connection out of the pool on the loop. When the pool is
    exhausted that freezes the whole process (outage 2026-12-10). Every column
    default here is set in Python at flush, so nothing needs a reload.
    """
    db = SessionLocal(expire_on_commit=False)
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
