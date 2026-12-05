from datetime import time

from sqlalchemy import select

from bron.core.models import Client, PrepayKind, Service, Staff, Tenant, WorkingHours
from bron.db import init_db, make_engine, make_session_factory, session_scope


def test_catalog_roundtrip() -> None:
    engine = make_engine(":memory:")
    init_db(engine)
    factory = make_session_factory(engine)
    with session_scope(factory) as s:
        t = Tenant(slug="yulia", name="Реснички от Юли")
        t.services.append(Service(name="2D", duration_min=120, price_kop=350_000))
        master = Staff(name="Юля")
        master.hours.append(WorkingHours(weekday=5, start=time(10), end=time(20)))
        t.staff.append(master)
        s.add(t)
    with session_scope(factory) as s:
        t = s.scalars(select(Tenant).where(Tenant.slug == "yulia")).one()
        assert t.services[0].prepay_kind is PrepayKind.PERCENT
        assert t.staff[0].hours[0].end == time(20)
        assert t.staff[0].does(t.services[0].id)
        s.add(Client(tenant_id=t.id, name="Аня", phone="79000000000"))
    with session_scope(factory) as s:
        assert s.scalars(select(Client)).one().phone == "79000000000"
