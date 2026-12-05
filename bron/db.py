"""База данных: движок SQLite, сессии, базовый класс моделей."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.schema import CreateColumn


class Base(DeclarativeBase):
    pass


def make_engine(path: str) -> Engine:
    """Движок SQLite в режиме WAL. `:memory:` – для тестов."""
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record) -> None:  # type: ignore[no-untyped-def]
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        if path != ":memory:":
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    return engine


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)


def init_db(engine: Engine) -> None:
    from bron.core import booking, journal, models, payments, refunds, reminders, waitlist  # noqa: F401

    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        # SQLite: проверка схемы и ALTER под одной блокировкой записи.
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        if not any(row[1] == "policy" for row in conn.exec_driver_sql("PRAGMA table_info(tenants)")):
            column = CreateColumn(models.Tenant.__table__.c.policy).compile(dialect=conn.dialect)
            conn.exec_driver_sql(f"ALTER TABLE tenants ADD COLUMN {column}")


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
