"""Day 2：真实文件型 SQLite + 独立 Session，完全离线。"""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import func, inspect, select
from sqlalchemy.exc import IntegrityError, OperationalError

from app.core.database import (
    create_db_engine, create_session_factory, init_db, session_scope,
    is_active_ticket_unique_violation, is_idempotency_pk_violation,
)
from app.core.security import UserContext
from app.models import IdempotencyRecord, Ticket
from app.repositories.idempotency_repo import IdempotencyRepository
from app.repositories.ticket_repo import TicketRepository
from app.services.ticket_service import TicketService, compute_request_hash
from app.tools import BusinessTools, get_openai_tool_schemas
from eval.diagnostic import context_for
from scripts.seed_db import seed_database


ARGS = {"device_id": "camera_001", "issue_type": "offline", "description": "Day 2 报修"}
OP = "op-day2"
SEED_TICKETS = 24


@pytest.fixture
def db(tmp_path):
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'day2.db').as_posix()}", echo=False)
    try:
        init_db(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            seed_database(session)
        yield engine, factory
    finally:
        engine.dispose()


def call(factory, op=OP, user="u_s3_a", **overrides):
    return BusinessTools(factory).create_ticket(
        {**ARGS, **overrides}, user_context=context_for(factory, user), operation_id=op,
    )


def counts(factory):
    with factory() as s:
        return (
            s.scalar(select(func.count()).select_from(Ticket)) - SEED_TICKETS,
            s.scalar(select(func.count()).select_from(IdempotencyRecord)),
        )


def close(factory, ticket_id, status="CLOSED"):
    with session_scope(factory) as s:
        s.get(Ticket, ticket_id).status = status


def assert_success(result, replayed, op=OP):
    assert result.success and result.error is None
    assert result.data["operation_id"] == op
    assert result.data["idempotent_replay"] is replayed
    assert result.data["execution_status"] == ("ALREADY_EXECUTED" if replayed else "SUCCESS")
    assert result.data["execution_result"]["success"] is True


def assert_error(result, code):
    assert not result.success and result.error.code == code
    assert result.data is None


def assert_same_snapshot(first, replay):
    for key in ("ticket_id", "status", "execution_result", "operation_id"):
        assert replay.data[key] == first.data[key]


def test_schema_and_first_commit(db):
    engine, f = db
    inspector = inspect(engine)
    assert "idempotency_records" in inspector.get_table_names()
    assert inspector.get_pk_constraint("idempotency_records")["constrained_columns"] == ["operation_id"]
    with engine.connect() as conn:
        ddl = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE name='idempotency_records'"
        ).scalar_one()
        print("idempotency_records DDL:", ddl)
    first = call(f, op=" op-day2 ", issue_type=" OFFLINE ")
    assert_success(first, False)
    assert counts(f) == (1, 1)
    with f() as s:
        record = s.get(IdempotencyRecord, OP)
        assert record.user_id == "u_s3_a" and record.operation_type == "create_ticket"
        assert record.ticket_id == first.data["ticket_id"]
        canonical = json.dumps(
            {"operation_type": "create_ticket", "payload": ARGS},
            sort_keys=True, ensure_ascii=False, separators=(",", ":"),
        )
        assert record.request_hash == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        snapshot = json.loads(record.response_json)
        assert snapshot["id"] == record.ticket_id and snapshot["status"] == "OPEN"
        assert s.get(Ticket, record.ticket_id).issue_type == "offline"
    assert compute_request_hash("create_ticket", dict(reversed(list(ARGS.items())))) == compute_request_hash("create_ticket", ARGS)


def test_same_operation_replay(db):
    _, f = db
    first = call(f)
    replay = call(f, issue_type=" OFFLINE ")
    assert_success(first, False)
    assert_success(replay, True)
    assert_same_snapshot(first, replay)
    assert counts(f) == (1, 1)


@pytest.mark.parametrize("overrides", [
    {"device_id": "camera_002"}, {"issue_type": "video_blur"}, {"description": "changed"},
])
def test_parameter_tampering(db, overrides):
    _, f = db
    first = call(f)
    assert_success(first, False)
    assert_error(call(f, **overrides), "IDEMPOTENCY_CONFLICT")
    assert counts(f) == (1, 1)


def test_operation_type_conflict(db):
    _, f = db
    assert_success(call(f), False)
    with session_scope(f) as s:
        s.get(IdempotencyRecord, OP).operation_type = "update_ticket"
    assert_error(call(f), "IDEMPOTENCY_CONFLICT")
    assert counts(f) == (1, 1)


def test_distinct_operation_business_conflict(db):
    _, f = db
    first = call(f)
    result = call(f, op="other-op")
    assert not result.success and result.error.code == "BUSINESS_CONFLICT"
    assert result.data["existing_ticket"]["ticket_id"] == first.data["ticket_id"]
    assert counts(f) == (1, 1)
    with f() as s:
        assert s.get(IdempotencyRecord, "other-op") is None


@pytest.mark.parametrize("status", ["CLOSED", "RESOLVED"])
def test_closed_replay_returns_original_snapshot(db, status):
    _, f = db
    first = call(f)
    assert_success(first, False)
    close(f, first.data["ticket_id"], status)
    replay = call(f)
    assert_success(replay, True)
    assert_same_snapshot(first, replay)
    assert replay.data["status"] == "OPEN"
    assert counts(f) == (1, 1)
    with f() as s:
        assert s.get(Ticket, first.data["ticket_id"]).status == status


def test_new_operation_after_close(db):
    _, f = db
    first = call(f)
    close(f, first.data["ticket_id"])
    second = call(f, op="fresh-op")
    assert_success(second, False, "fresh-op")
    assert second.data["ticket_id"] != first.data["ticket_id"]
    assert counts(f) == (2, 2)
    assert_same_snapshot(first, call(f))


@pytest.mark.parametrize("user,device", [
    ("u_s3_b", "camera_001"), ("u_s1_a", "camera_001"), ("u_s1_a", "camera_004"),
])
def test_cross_user_no_disclosure(db, user, device):
    _, f = db
    first = call(f)
    result = call(f, user=user, device_id=device)
    assert_error(result, "PERMISSION_DENIED")
    assert first.data["ticket_id"] not in result.model_dump_json()
    assert OP not in result.model_dump_json()
    assert counts(f) == (1, 1)


def test_permission_before_record_lookup_even_on_replay(db, monkeypatch):
    _, f = db
    first = call(f)
    assert_success(first, False)
    # 同一用户已调离原门店，不能通过原 ID 跳过当前权限。
    ctx = UserContext("u_s3_a", "sim_staff_3a", "store_staff", "store_001")
    lookup = Mock(side_effect=AssertionError("越权时不得查幂等记录"))
    monkeypatch.setattr(IdempotencyRepository, "get_by_operation_id", lookup)
    result = BusinessTools(f).create_ticket(ARGS, user_context=ctx, operation_id=OP)
    assert_error(result, "PERMISSION_DENIED")
    lookup.assert_not_called()
    assert counts(f) == (1, 1)


@pytest.mark.parametrize("kind", ["idempotency_write", "commit", "locked"])
def test_atomic_rollback(db, monkeypatch, kind):
    _, f = db
    ctx = context_for(f, "u_s3_a")
    with f() as s:
        rollback = Mock(wraps=s.rollback)
        monkeypatch.setattr(s, "rollback", rollback)
        def fail_add(repo, record):
            assert repo.session.get(Ticket, record.ticket_id) is not None
            raise OperationalError("INSERT", {}, RuntimeError("injected write failure"))
        def fail_commit():
            assert s.scalar(select(func.count()).select_from(IdempotencyRecord)) == 1
            assert s.scalar(select(func.count()).select_from(Ticket)) == SEED_TICKETS + 1
            raise OperationalError("COMMIT", {}, RuntimeError("injected commit failure"))
        if kind == "idempotency_write":
            monkeypatch.setattr(IdempotencyRepository, "add", fail_add)
        elif kind == "commit":
            monkeypatch.setattr(s, "commit", fail_commit)
        else:
            monkeypatch.setattr(TicketRepository, "add", Mock(
                side_effect=OperationalError("INSERT", {}, RuntimeError("database is locked"))
            ))
        result = BusinessTools(lambda: s).create_ticket(ARGS, user_context=ctx, operation_id=OP)
        assert_error(result, "DB_ERROR")
        rollback.assert_called()
    assert counts(f) == (0, 0)


def test_unrelated_integrity_error_remains_db_error(db, monkeypatch):
    _, f = db
    original = IdempotencyRepository.add
    def invalid_fk(repo, record):
        record.user_id = "missing-user"
        return original(repo, record)
    monkeypatch.setattr(IdempotencyRepository, "add", invalid_fk)
    assert_error(call(f), "DB_ERROR")
    assert counts(f) == (0, 0)


def test_raw_idempotency_pk_classifier(db):
    _, f = db
    assert_success(call(f), False)
    with f() as s:
        original = s.get(IdempotencyRecord, OP)
        clone = IdempotencyRecord(
            operation_id=OP, user_id=original.user_id, operation_type=original.operation_type,
            request_hash=original.request_hash, ticket_id=original.ticket_id, response_json=original.response_json,
        )
        s.expunge(original)
        with pytest.raises(IntegrityError) as caught:
            IdempotencyRepository(s).add(clone)
        assert is_idempotency_pk_violation(caught.value)
        assert not is_active_ticket_unique_violation(caught.value)
        s.rollback()
    assert counts(f) == (1, 1)


@pytest.mark.parametrize("state,name,expected", [
    ("23505", "pk_idempotency_records", True),
    ("23505", "uq_tickets_active_device_issue", False),
    ("23503", "pk_idempotency_records", False),
])
def test_pg_classifier_metadata(state, name, expected):
    original = SimpleNamespace(sqlstate=state, diag=SimpleNamespace(constraint_name=name))
    assert is_idempotency_pk_violation(IntegrityError("INSERT", {}, original)) is expected


@pytest.mark.parametrize("race", ["natural", "active_index", "operation_pk", "cross_owner"])
def test_concurrent_same_operation(db, monkeypatch, race):
    _, f = db
    start = Barrier(2, timeout=15)
    if race != "natural":
        checked = Barrier(2, timeout=15)
        original = TicketRepository.find_active_by_device_and_issue
        def both_miss(repo, device_id, issue_type):
            result = original(repo, device_id, issue_type)
            if not repo.session.info.get("day2_checked"):
                repo.session.info["day2_checked"] = True
                assert result is None
                checked.wait()
            return result
        monkeypatch.setattr(TicketRepository, "find_active_by_device_and_issue", both_miss)

    # 相同参数撞活跃索引；不同设备撞幂等主键，验证落败工单也被回滚。
    def worker(index):
        user = "u_s3_b" if race == "cross_owner" and index else "u_s3_a"
        device = "camera_003" if race in ("operation_pk", "cross_owner") and index else "camera_001"
        ctx = context_for(f, user)
        with f() as s:
            start.wait()
            return BusinessTools(lambda: s).create_ticket(
                {**ARGS, "device_id": device}, user_context=ctx, operation_id=OP,
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        one, two = list(pool.map(worker, [0, 1]))
    if race in ("natural", "active_index"):
        assert {one.data["execution_status"], two.data["execution_status"]} == {"SUCCESS", "ALREADY_EXECUTED"}
        assert one.success and two.success
        assert_same_snapshot(one, two)
    else:
        winner, loser = (one, two) if one.success else (two, one)
        assert_success(winner, False)
        assert_error(loser, "PERMISSION_DENIED" if race == "cross_owner" else "IDEMPOTENCY_CONFLICT")
    assert counts(f) == (1, 1)


def test_same_operation_wins_between_record_lookup_and_business_precheck(db, monkeypatch):
    _, f = db
    original = TicketRepository.find_active_by_device_and_issue
    winner = []
    injected = False
    def inject(repo, device_id, issue_type):
        nonlocal injected
        if not injected:
            injected = True
            winner.append(call(f))
        return original(repo, device_id, issue_type)
    monkeypatch.setattr(TicketRepository, "find_active_by_device_and_issue", inject)
    replay = call(f)
    assert_success(winner[0], False)
    assert_success(replay, True)
    assert_same_snapshot(winner[0], replay)
    assert counts(f) == (1, 1)


@pytest.mark.parametrize("bad_id", ["", "   ", "a" * 65, 123])
def test_invalid_operation_id(db, bad_id):
    _, f = db
    assert_error(call(f, op=bad_id), "VALIDATION_ERROR")
    assert counts(f) == (0, 0)
    with f() as s, pytest.raises(ValueError):
        TicketService(s, context_for(f, "u_s3_a")).create_ticket(**ARGS, operation_id=bad_id)


def test_schema_rejects_forged_operation_id(db):
    _, f = db
    ctx = context_for(f, "u_s3_a")
    tools = BusinessTools(f)
    schema = next(s["function"]["parameters"] for s in get_openai_tool_schemas()
                  if s["function"]["name"] == "create_ticket")
    assert "operation_id" not in schema["properties"] and schema["additionalProperties"] is False
    for trusted_id in (None, OP):
        result = tools.create_ticket({**ARGS, "operation_id": "forged"}, user_context=ctx, operation_id=trusted_id)
        assert_error(result, "VALIDATION_ERROR")
    assert counts(f) == (0, 0)


@pytest.mark.parametrize("status", ["OPEN", "CLOSED"])
def test_d4_response_lost_replay_after_reconnect(db, status):
    engine, f = db
    # 首次提交成功，但调用方丢弃回执；保留可信操作标识。
    assert_success(call(f), False)
    with f() as s:
        ticket_id = s.get(IdempotencyRecord, OP).ticket_id
    if status == "CLOSED":
        close(f, ticket_id)
    engine.dispose()
    reopened = create_db_engine(engine.url.render_as_string(hide_password=False), echo=False)
    try:
        init_db(reopened)
        f2 = create_session_factory(reopened)
        result = call(f2)
        assert_success(result, True)
        assert result.data["ticket_id"] == ticket_id
        assert counts(f2) == (1, 1)
    finally:
        reopened.dispose()


def test_commit_succeeds_but_receipt_lost(db, monkeypatch):
    _, f = db
    ctx = context_for(f, "u_s3_a")
    with f() as s:
        original_commit = s.commit
        def commit_then_lose_receipt():
            original_commit()
            raise OperationalError("COMMIT", {}, RuntimeError("receipt lost"))
        monkeypatch.setattr(s, "commit", commit_then_lose_receipt)
        result = BusinessTools(lambda: s).create_ticket(ARGS, user_context=ctx, operation_id=OP)
        assert_error(result, "DB_ERROR")
    assert counts(f) == (1, 1)
    replay = call(f)
    assert_success(replay, True)
    assert counts(f) == (1, 1)


def test_legacy_no_operation_id_is_not_automatically_idempotent(db):
    _, f = db
    ctx = context_for(f, "u_s3_a")
    with f() as s:
        first = TicketService(s, ctx).create_ticket(**ARGS)
    assert first.status == "OPEN"
    close(f, first.id)
    second = call(f, op=None)
    assert_success(second, False, None)
    assert second.data["ticket_id"] != first.id
    assert counts(f) == (2, 0)
