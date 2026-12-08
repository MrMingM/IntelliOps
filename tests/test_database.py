"""数据库层测试：每个用例使用独立的临时 SQLite 库，互不污染。"""

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from app.core.database import create_db_engine, create_session_factory, init_db, session_scope
from app.core.security import PermissionDenied, UserContext
from app.models import Device, Store, Ticket
from app.repositories.document_repo import DocumentRepository
from app.repositories.user_repo import UserRepository
from app.services.device_service import DeviceNotFound, DeviceService
from app.services.ticket_service import TicketService
from scripts import seed_data
from scripts.seed_db import ALL_MODELS, count_rows, seed_database

EXPECTED_TABLES = {"stores", "users", "devices", "documents", "tickets", "agent_runs"}


@pytest.fixture
def engine(tmp_path):
    eng = create_db_engine(f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
    init_db(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def factory(engine):
    return create_session_factory(engine)


@pytest.fixture
def seeded(factory):
    with session_scope(factory) as s:
        seed_database(s)
    return factory


def _ctx(factory, username: str) -> UserContext:
    with session_scope(factory) as s:
        ctx = UserRepository(s).build_context(username)
    assert ctx is not None
    return ctx


# 1. 建表
def test_all_six_tables_created(engine):
    tables = set(inspect(engine).get_table_names())
    assert EXPECTED_TABLES <= tables
    assert "approvals" not in tables  # approvals 留待第 2-3 周


# 2. 幂等
def test_seed_is_idempotent(factory):
    with session_scope(factory) as s:
        first_inserted = seed_database(s)
    with session_scope(factory) as s:
        first = count_rows(s)
    with session_scope(factory) as s:
        second_inserted = seed_database(s)
    with session_scope(factory) as s:
        second = count_rows(s)

    assert first == second
    assert all(v == 0 for v in second_inserted.values())
    assert sum(first_inserted.values()) == sum(first.values())
    assert first["stores"] == 3
    assert 6 <= first["users"] <= 10
    assert 15 <= first["devices"] <= 30
    assert 20 <= first["tickets"] <= 40
    assert 6 <= first["documents"] <= 10
    assert len(ALL_MODELS) == 6


# 3. 设备档案
def test_get_device_returns_correct_profile(seeded):
    ctx = _ctx(seeded, "sim_staff_3a")
    with session_scope(seeded) as s:
        view = DeviceService(s, ctx).get_device("camera_001")
    assert view.id == "camera_001"
    assert view.store_id == "store_003"
    assert "深圳南山店" in view.store_name
    assert view.device_type == "camera"
    assert view.model == "CAM-A100"
    assert view.status == "offline"


# 4. 历史工单 / 未完成工单
def test_ticket_overview_splits_active_and_history(seeded):
    ctx = _ctx(seeded, "sim_staff_3a")
    with session_scope(seeded) as s:
        svc = TicketService(s, ctx)
        busy = svc.get_device_ticket_overview("camera_002")
        history_only = svc.get_device_ticket_overview("camera_001")
        clean = svc.get_device_ticket_overview("camera_003")

    assert [t.status for t in busy.active] == ["IN_PROGRESS"]
    assert [t.status for t in busy.history] == ["CLOSED"]
    assert busy.has_active_ticket

    assert not history_only.has_active_ticket
    assert {t.status for t in history_only.history} == {"RESOLVED", "CLOSED"}

    assert clean.active == [] and clean.history == []


# 5. 外键
def test_foreign_keys_enforced(seeded):
    with session_scope(seeded) as s:
        assert s.execute(text("PRAGMA foreign_keys")).scalar() == 1
        dev = s.get(Device, "camera_001")
        assert dev.store.id == "store_003"

    with pytest.raises(IntegrityError):
        with session_scope(seeded) as s:
            s.add(
                Ticket(
                    id="TKT-BAD",
                    device_id="no_such_device",
                    store_id="store_003",
                    reported_by="u_s3_a",
                    issue_type="offline",
                    description="bad fk",
                    status="OPEN",
                )
            )

    with pytest.raises(IntegrityError):  # 非法状态被 CHECK 约束拒绝
        with session_scope(seeded) as s:
            s.add(
                Ticket(
                    id="TKT-BAD2",
                    device_id="camera_001",
                    store_id="store_003",
                    reported_by="u_s3_a",
                    issue_type="offline",
                    description="bad status",
                    status="DONE",
                )
            )


# 6. 回滚与隔离
def test_rollback_discards_uncommitted_writes(seeded):
    with pytest.raises(RuntimeError):
        with session_scope(seeded) as s:
            s.add(Store(id="store_rollback", name="临时门店"))
            s.flush()
            assert s.get(Store, "store_rollback") is not None  # 事务内可见
            raise RuntimeError("boom")

    with session_scope(seeded) as s:
        assert s.get(Store, "store_rollback") is None


def test_isolation_part1_writes_committed_data(factory):
    with session_scope(factory) as s:
        s.add(Store(id="store_leak", name="不应泄漏到其他用例"))


def test_isolation_part2_does_not_see_previous_test_data(factory):
    with session_scope(factory) as s:
        assert s.get(Store, "store_leak") is None
        assert count_rows(s)["stores"] == 0


# 7. 门店权限隔离
def test_store_staff_can_only_access_own_store(seeded):
    staff3 = _ctx(seeded, "sim_staff_3a")
    with session_scope(seeded) as s:
        svc = DeviceService(s, staff3)
        assert svc.get_device("camera_001").store_id == "store_003"
        with pytest.raises(PermissionDenied):
            svc.get_device("camera_004")  # 属于 store_001
        with pytest.raises(PermissionDenied):
            svc.list_devices(store_id="store_001")
        assert {d.store_id for d in svc.list_devices()} == {"store_003"}
        with pytest.raises(DeviceNotFound):
            svc.get_device("camera_999")

        # 越权时不会泄露工单
        with pytest.raises(PermissionDenied):
            TicketService(s, staff3).get_device_ticket_overview("camera_006")


def test_ops_admin_can_access_all_stores(seeded):
    admin = _ctx(seeded, "sim_admin_01")
    with session_scope(seeded) as s:
        svc = DeviceService(s, admin)
        assert svc.get_device("camera_001").store_id == "store_003"
        assert svc.get_device("camera_004").store_id == "store_001"
        assert len(svc.list_devices()) == len(seed_data.DEVICES)


def test_document_visibility_filtered_in_db(seeded):
    staff3 = _ctx(seeded, "sim_staff_3a")
    staff1 = _ctx(seeded, "sim_staff_1a")
    admin = _ctx(seeded, "sim_admin_01")
    with session_scope(seeded) as s:
        repo = DocumentRepository(s)
        ids3 = {d.id for d in repo.list_accessible(staff3)}
        ids1 = {d.id for d in repo.list_accessible(staff1)}
        ids_admin = {d.id for d in repo.list_accessible(admin)}
    assert "doc_store003_cam_a100_note_v1" in ids3
    assert "doc_store003_cam_a100_note_v1" not in ids1
    assert "doc_store001_rt_x300_restart_v1" in ids1
    assert "doc_nvr_n400_internal_v1" not in ids3 | ids1
    assert "doc_cam_a100_firmware_internal_v1" not in ids3 | ids1
    assert len(ids_admin) == len(seed_data.DOCUMENTS)
