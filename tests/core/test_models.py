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


def test_init_db_adds_policy_to_a_legacy_database_without_overwriting_it(tmp_path) -> None:
    engine = make_engine(str(tmp_path / "legacy.db"))
    init_db(engine)
    factory = make_session_factory(engine)
    with session_scope(factory) as s:
        s.add(Tenant(slug="old", name="Существующий бизнес"))
    with engine.begin() as conn:
        # Воссоздаем ровно предыдущую схему и оставляем существующую строку.
        columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(tenants)")}
        if "policy" in columns:
            conn.exec_driver_sql("ALTER TABLE tenants DROP COLUMN policy")
    init_db(engine)
    with session_scope(factory) as s:
        tenant = s.scalars(select(Tenant)).one()
        assert tenant.name == "Существующий бизнес"
        assert "При отмене за 24 часа" in tenant.policy
        tenant.policy = "Свои условия."
        s.add(Tenant(slug="new", name="Новый бизнес"))
    init_db(engine)
    with session_scope(factory) as s:
        policies = dict(s.execute(select(Tenant.slug, Tenant.policy)).all())
        assert policies["old"] == "Свои условия."
        assert "При отмене за 24 часа" in policies["new"]
