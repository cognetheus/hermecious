"""P5.1 WAAD-09: provider connections are bound to one organization; no credential fallthrough. No network."""

import threading
import time
import uuid
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.auth.models import Role
from app.auth.service import Actor
from app.core.errors import Conflict, Forbidden, NotFound
from app.whatsapp import service, transport
from app.whatsapp.models import ProviderConnection
from tests.integration.auth_helpers import add_organization, add_user, db

pytestmark = pytest.mark.usefixtures("app")
NOW = datetime(2026, 10, 29, 7, 0, tzinfo=UTC)


def owner(app: FastAPI, name: str, email: str) -> Actor:
    org = add_organization(app, name)
    user = add_user(app, org, email, role=Role.OWNER)
    return Actor(user_id=user, organization_id=org, role=Role.OWNER, session_id=uuid.uuid4(), verifier="")


def provider_settings(app: FastAPI, phone: str = "200000000000002") -> object:
    return app.state.settings.model_copy(
        update={
            "environment": "development", "whatsapp_mode": "provider_test", "whatsapp_waba_id": "100000000000001",
            "whatsapp_phone_number_id": phone, "whatsapp_test_identity_confirmed_by": "Owner",
            "whatsapp_test_identity_confirmed_at": NOW,
        }
    )  # fmt: skip


def test_waad_09_connections_are_org_bound_and_never_fall_through(app: FastAPI) -> None:
    a, b = owner(app, "Org A", "owner@a.example"), owner(app, "Org B", "owner@b.example")
    settings = provider_settings(app)
    with db(app) as session:
        bound = service.bind_connection(session, actor=a, clock=app.state.clock, settings=settings)  # type: ignore[arg-type]
        assert (bound.organization_id, bound.mode, bound.credential_ref) == (
            a.organization_id,
            "provider_test",
            "env:HERMECIOUS_WHATSAPP_ACCESS_TOKEN",
        )
        again = service.bind_connection(session, actor=a, clock=app.state.clock, settings=settings)  # type: ignore[arg-type]
        assert again.connection_id == bound.connection_id  # idempotent
        with pytest.raises(Conflict):  # one phone-number ID belongs to exactly one organization
            service.bind_connection(session, actor=b, clock=app.state.clock, settings=settings)  # type: ignore[arg-type]
    with db(app) as session:
        with pytest.raises(NotFound):
            service.connection_for(session, b.organization_id, settings)  # type: ignore[arg-type]
        other_phone = provider_settings(app, "200000000000777")
        with pytest.raises(Forbidden):  # configured credentials are for another phone: no fallthrough
            service.connection_for(session, a.organization_id, other_phone)  # type: ignore[arg-type]
        view = service.connection_for(session, a.organization_id, settings)  # type: ignore[arg-type]
    graph_calls: list[str] = []

    class Fake:
        def request_json(self, method: str, url: str, **_kw: object) -> tuple[int, bytes]:
            graph_calls.append(url)
            return 500, b"{}"

    sender = transport.MetaCloudTransport(view, Fake(), lambda: "x", lambda: NOW)
    from tests.unit.test_whatsapp_transport import RECIPIENT_RESOLVED, intent, template  # noqa: PLC0415

    foreign = intent(organization_id=b.organization_id, provider_connection_id=view.connection_id)
    with pytest.raises(transport.ProviderCallError, match="another organization"):
        sender.build_payload(foreign, RECIPIENT_RESOLVED, template())
    assert graph_calls == []
    with db(app) as session, pytest.raises(IntegrityError):  # the database refuses a non-numeric Meta id
        session.execute(text("UPDATE provider_connections SET phone_number_id = '../x'"))
        session.commit()


def test_waad_09_a_rebind_to_another_phone_is_a_typed_conflict(app: FastAPI) -> None:
    a = owner(app, "Org A", "owner@a.example")
    with db(app) as session:
        bound = service.bind_connection(session, actor=a, clock=app.state.clock, settings=provider_settings(app))  # type: ignore[arg-type]
    moved = provider_settings(app, "200000000000777")  # the operator re-pointed the configured phone
    with db(app) as session, pytest.raises(Conflict, match="another phone-number ID") as refused:
        service.bind_connection(session, actor=a, clock=app.state.clock, settings=moved)  # type: ignore[arg-type]
    assert refused.value.status_code == 409  # typed, never an untyped 500 from the unique constraint
    with db(app) as session:
        rows = session.execute(text("SELECT id, phone_number_id FROM provider_connections")).all()
    assert [(r.id, r.phone_number_id) for r in rows] == [(bound.connection_id, "200000000000002")]


def test_waad_09_a_concurrent_first_bind_of_one_phone_is_a_typed_conflict(app: FastAPI) -> None:
    c, d = owner(app, "Org C", "owner@c.example"), owner(app, "Org D", "owner@d.example")
    settings = provider_settings(app, "200000000000888")
    outcome: list[object] = []
    with db(app) as first:  # org C's bind is in flight: inserted, not yet committed (holds the unique index entry)
        first.add(ProviderConnection(
            organization_id=c.organization_id, provider=service.PROVIDER, waba_id="100000000000001",
            phone_number_id="200000000000888", graph_version="v26.0", mode="provider_test", enabled=True,
            credential_ref=service.CREDENTIAL_REF, created_by=c.user_id, created_at=NOW, updated_at=NOW, version=1,
        ))  # fmt: skip
        first.flush()

        def second() -> None:  # org D sees no row yet (FOR UPDATE on a missing row locks nothing) and inserts too
            try:
                with db(app) as session:
                    outcome.append(service.bind_connection(session, actor=d, clock=app.state.clock, settings=settings))  # type: ignore[arg-type]
            except Exception as exc:  # noqa: BLE001  # recorded and asserted below
                outcome.append(exc)

        racer = threading.Thread(target=second)
        racer.start()
        waiting = 0
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:  # wait until D's INSERT is blocked behind C's uncommitted row
            with db(app) as probe:
                waiting = int(probe.scalar(text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                    " AND wait_event_type = 'Lock'"
                )) or 0)  # fmt: skip
            if waiting:
                break
            time.sleep(0.05)
        assert waiting, "the second bind never reached the unique-index wait"
        first.commit()
    racer.join(timeout=30)
    assert len(outcome) == 1 and isinstance(outcome[0], Conflict), outcome
    assert outcome[0].status_code == 409
    with db(app) as session:
        holders = session.scalars(text(
            "SELECT organization_id FROM provider_connections WHERE phone_number_id = '200000000000888'"
        )).all()  # fmt: skip
    assert holders == [c.organization_id]
