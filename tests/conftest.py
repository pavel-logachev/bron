from collections.abc import Iterator
from datetime import time

import pytest
from sqlalchemy.orm import Session, sessionmaker

from bron.core.models import Client, PrepayKind, Service, Staff, Tenant, WorkingHours
from bron.db import init_db, make_engine, make_session_factory


@pytest.fixture
def factory(tmp_path) -> sessionmaker[Session]:
    engine = make_engine(str(tmp_path / "test.db"))
    init_db(engine)
    return make_session_factory(engine)


@pytest.fixture
def s(factory) -> Iterator[Session]:
    session = factory()
    yield session
    session.close()


def make_studio(s: Session) -> Tenant:
    """Студия с одним мастером, работает в субботу и воскресенье 10:00–20:00."""
    t = Tenant(slug="yulia", name="Реснички от Юли", hold_minutes=15, buffer_minutes=15, min_lead_minutes=60)
    t.services += [
        Service(
            name="2D", duration_min=120, price_kop=350_000, prepay_kind=PrepayKind.PERCENT, prepay_value=30
        ),
        Service(
            name="Классика",
            duration_min=90,
            price_kop=300_000,
            prepay_kind=PrepayKind.PERCENT,
            prepay_value=30,
        ),
        Service(
            name="Уголки", duration_min=60, price_kop=250_000, prepay_kind=PrepayKind.FULL, prepay_value=0
        ),
    ]
    master = Staff(name="Юля")
    master.hours += [WorkingHours(weekday=d, start=time(10), end=time(20)) for d in (5, 6)]
    t.staff.append(master)
    s.add(t)
    s.flush()
    return t


@pytest.fixture
def studio(s) -> Tenant:
    t = make_studio(s)
    s.commit()
    return t


_phones = iter(range(79_500_000_000, 79_999_999_999))
AUTO = "auto"


def add_client(s: Session, tenant: Tenant, name: str = "Аня", phone: str | None = AUTO) -> Client:
    c = Client(tenant_id=tenant.id, name=name, phone=str(next(_phones)) if phone == AUTO else phone)
    s.add(c)
    s.flush()
    return c
