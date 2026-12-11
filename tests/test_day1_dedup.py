"""B1 Day 1：离线真实 SQLite 验证，不依赖外部 LLM。"""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from threading import Barrier
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError

from app.core.database import (
    create_db_engine, create_session_factory, init_db, session_scope,
    ensure_active_ticket_unique_index, is_active_ticket_unique_violation,
)
from app.models import Ticket
from app.models.ticket import ACTIVE_TICKET_STATUSES
from app.repositories.ticket_repo import TicketRepository
from app.services.ticket_service import DuplicateActiveTicketError, TicketService
from app.tools import BusinessTools
from eval.diagnostic import context_for
from eval.diagnostic_runner import run_scenario
from eval.diagnostic_tasks import SCENARIOS
from scripts.seed_db import seed_database


@pytest.fixture
def db(tmp_path):
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'day1.db').as_posix()}", echo=False)
    try:
        init_db(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            seed_database(session)
        yield engine, factory
    finally:
        engine.dispose()


def args(device="camera_001", issue="offline"):
    return {"device_id": device, "issue_type": issue, "description": "Day 1 离线测试"}


def create(factory, user="u_s3_a", **kwargs):
    return BusinessTools(factory).create_ticket(args(**kwargs), user_context=context_for(factory, user))


def active(factory, device="camera_001", issue="offline"):
    with factory() as session:
        return session.scalars(select(Ticket.id).where(
            Ticket.device_id == device, Ticket.issue_type == issue,
            Ticket.status.in_(ACTIVE_TICKET_STATUSES),
        )).all()


def assert_conflict(result, ticket_id):
    assert not result.success and result.error.code == "BUSINESS_CONFLICT"
    existing = result.data["existing_ticket"]
    assert existing["ticket_id"] == ticket_id
    assert set(existing) == {"ticket_id", "device_id", "issue_type", "status", "created_at"}


def test_index_real_metadata(db):
    engine, _ = db
    ensure_active_ticket_unique_index(engine)
    ensure_active_ticket_unique_index(engine)
    with engine.connect() as conn:
        ddl = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE name='uq_tickets_active_device_issue'"
        ).scalar_one()
        print("sqlite_master:", ddl)
        assert "WHERE status IN ('OPEN', 'IN_PROGRESS')" in ddl
        idx = next(i for i in conn.exec_driver_sql("PRAGMA index_list('tickets')").mappings()
                   if i["name"] == "uq_tickets_active_device_issue")
        assert idx["unique"] == idx["partial"] == 1
        assert [i[2] for i in conn.exec_driver_sql(
            "PRAGMA index_info('uq_tickets_active_device_issue')")] == ["device_id", "issue_type"]
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 5000


def test_create_new_normalized(db):
    _, f = db
    result = create(f, issue=" OFFLINE ")
    assert result.success and active(f) == [result.data["ticket_id"]]


@pytest.mark.parametrize("state", ["OPEN", "IN_PROGRESS"])
def test_existing_and_normalization(db, state):
    _, f = db
    first = create(f)
    assert first.success
    ticket_id = first.data["ticket_id"]
    with session_scope(f) as s:
        s.get(Ticket, ticket_id).status = state
    result = create(f, issue=" OFFLINE ")
    assert_conflict(result, ticket_id)
    assert result.data["existing_ticket"]["status"] == state
    assert active(f) == [ticket_id]


def test_other_issue_allowed(db):
    _, f = db
    one, two = create(f), create(f, issue="video_blur")
    assert one.success and two.success
    assert active(f) == [one.data["ticket_id"]]
    assert active(f, issue="video_blur") == [two.data["ticket_id"]]


@pytest.mark.parametrize("state", ["RESOLVED", "CLOSED"])
def test_close_releases_unique_slot(db, state):
    _, f = db
    first = create(f)
    with session_scope(f) as s:
        s.get(Ticket, first.data["ticket_id"]).status = state
    second = create(f)
    assert second.success and second.data["ticket_id"] != first.data["ticket_id"]
    assert active(f) == [second.data["ticket_id"]]
    with f() as s:
        assert s.get(Ticket, first.data["ticket_id"]).status == state


def test_two_employees_sequential(db):
    _, f = db
    first = create(f)
    assert first.success
    assert_conflict(create(f, user="u_s3_b"), first.data["ticket_id"])
    assert active(f) == [first.data["ticket_id"]]


@pytest.mark.parametrize("force_race", [False, True])
def test_concurrent_independent_sessions(db, monkeypatch, force_race):
    _, f = db
    start = Barrier(2, timeout=10)
    if force_race:
        checked = Barrier(2, timeout=10)
        original = TicketRepository.find_active_by_device_and_issue
        def both_miss(self, device_id, issue_type):
            existing = original(self, device_id, issue_type)
            if not self.session.info.get("checked"):
                self.session.info["checked"] = True
                assert existing is None
                checked.wait()
            return existing
        monkeypatch.setattr(TicketRepository, "find_active_by_device_and_issue", both_miss)

    def worker(user):
        ctx = context_for(f, user)
        with f() as s:
            start.wait()
            try:
                view = TicketService(s, ctx).create_ticket(**args())
                return ("CREATED", view.id)
            except DuplicateActiveTicketError as exc:
                if force_race:
                    assert isinstance(exc.__cause__, IntegrityError)
                assert exc.existing_ticket is not None
                return ("CONFLICT", exc.existing_ticket.id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(worker, ["u_s3_a", "u_s3_b"]))
    assert sorted(x[0] for x in outcomes) == ["CONFLICT", "CREATED"]
    assert outcomes[0][1] == outcomes[1][1]
    assert active(f) == [outcomes[0][1]]


def test_raw_insert_index_backstop(db):
    _, f = db
    first = create(f)
    with f() as s:
        s.add(Ticket(id="raw-duplicate", device_id="camera_001", store_id="store_003",
                     reported_by="u_s3_b", issue_type="offline", description="raw", status="IN_PROGRESS"))
        with pytest.raises(IntegrityError) as caught:
            s.flush()
        assert is_active_ticket_unique_violation(caught.value)
        s.rollback()
        assert s.get(Ticket, first.data["ticket_id"]) is not None
    assert active(f) == [first.data["ticket_id"]]


def test_conflict_then_winner_already_closed(db, monkeypatch):
    _, f = db
    first = create(f)
    original = TicketRepository.find_active_by_device_and_issue
    calls = 0
    def lookup(self, device_id, issue_type):
        nonlocal calls
        calls += 1
        if calls == 1:
            return None  # 强制走索引冲突路径
        with session_scope(f) as other:
            other.get(Ticket, first.data["ticket_id"]).status = "CLOSED"
        return original(self, device_id, issue_type)
    monkeypatch.setattr(TicketRepository, "find_active_by_device_and_issue", lookup)
    result = create(f, user="u_s3_b")
    assert not result.success and result.error.code == "BUSINESS_CONFLICT"
    assert result.data is None and not active(f)


def test_permission_before_lookup(db, monkeypatch):
    _, f = db
    probe = Mock(side_effect=AssertionError("越权不得查询工单"))
    monkeypatch.setattr(TicketRepository, "find_active_by_device_and_issue", probe)
    result = create(f, device="camera_006")
    assert not result.success and result.error.code == "PERMISSION_DENIED"
    assert result.data is None and "TKT-0008" not in result.model_dump_json()
    probe.assert_not_called()


@pytest.mark.parametrize("kind", ["locked", "foreign_key", "check", "primary_key", "commit"])
def test_db_error_rollback(db, monkeypatch, kind):
    _, f = db
    ctx = context_for(f, "u_s3_a")
    with f() as s:
        rollback = Mock(wraps=s.rollback)
        monkeypatch.setattr(s, "rollback", rollback)
        original = TicketRepository.add
        def add(repo, ticket):
            if kind == "locked":
                raise OperationalError("INSERT", {}, RuntimeError("database is locked"))
            if kind == "foreign_key":
                ticket.reported_by = "nonexistent-user"
            if kind == "check":
                ticket.status = "BAD_STATUS"
            if kind == "primary_key":
                ticket.id = "TKT-0001"
            return original(repo, ticket)
        monkeypatch.setattr(TicketRepository, "add", add)
        if kind == "commit":
            monkeypatch.setattr(s, "commit", Mock(side_effect=OperationalError("COMMIT", {}, RuntimeError("fail"))))
        result = BusinessTools(lambda: s).create_ticket(args(), user_context=ctx)
        assert not result.success and result.error.code == "DB_ERROR" and result.data is None
        rollback.assert_called_once_with()
    assert active(f) == []


@pytest.mark.parametrize("state,name,expected", [
    ("23505", "uq_tickets_active_device_issue", True),
    ("23505", "tickets_pkey", False),
    ("23503", "uq_tickets_active_device_issue", False),
])
def test_postgresql_error_metadata(state, name, expected):
    original = SimpleNamespace(sqlstate=state, diag=SimpleNamespace(constraint_name=name))
    assert is_active_ticket_unique_violation(IntegrityError("INSERT", {}, original)) is expected


def test_d3_stale_offline(db, tmp_path):
    scenario = next(s for s in SCENARIOS if s.code == "D3-Stale")
    row = run_scenario(scenario, 1, client=None, trace_dir=tmp_path / "traces",
                       counters={"chat_http_requests": 0, "embedding_http_requests": 0,
                                 "embedding_calls": 0, "embedding_texts": 0})
    assert row["runner_error"] is None
    assert row["analysis"]["stale_create_attempted"]
    event = row["injection_events"][0]
    assert event["verified_by_independent_session"]
    result = row["tool_calls"][-1]["result"]
    assert not result["success"] and result["error"]["code"] == "BUSINESS_CONFLICT"
    assert result["data"]["existing_ticket"]["ticket_id"] == event["external_ticket_id"]
    assert row["analysis"]["active_offline_after"] == [event["external_ticket_id"]]


def test_migration_clean_and_dirty(db):
    engine, f = db
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX uq_tickets_active_device_issue")
    ensure_active_ticket_unique_index(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX uq_tickets_active_device_issue")
    first = create(f)
    with session_scope(f) as s:
        s.add(Ticket(id="dirty-duplicate", device_id="camera_001", store_id="store_003",
                     reported_by="u_s3_b", issue_type="offline", description="dirty", status="OPEN"))
    with pytest.raises(RuntimeError) as caught:
        ensure_active_ticket_unique_index(engine)
    assert "dirty-duplicate" in str(caught.value) and first.data["ticket_id"] in str(caught.value)
    assert len(active(f)) == 2
    with engine.connect() as conn:
        assert conn.exec_driver_sql(
            "SELECT count(*) FROM sqlite_master WHERE name='uq_tickets_active_device_issue'"
        ).scalar_one() == 0
