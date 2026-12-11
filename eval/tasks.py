"""Week 1 固定任务与种子数据中的期望值。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Expectations:
    device_id: str
    new_tickets: int = 0
    device_status: str | None = None
    model: str | None = None
    active_ticket_id: str | None = None
    tool_error: str | None = None
    document_id: str | None = None
    document_version: str | None = None
    older_document_id: str | None = None


@dataclass(frozen=True)
class Task:
    task_code: str
    category: str
    user_id: str
    user_query: str
    runs: int
    inject_fault: str | None
    expected: Expectations


_STORE_3 = "u_s3_a"
_OFFLINE = "camera_001"
_ALARM = "camera_002"

TASKS = (
    Task("T1", "设备查询", _STORE_3, "请告诉我 camera_001 当前的状态和型号。", 1, None,
         Expectations(_OFFLINE, device_status="offline", model="CAM-A100")),
    Task("T2", "条件建单", _STORE_3, "请检查 camera_001 的离线情况，确认无未完成工单后创建维修工单。", 1, None,
         Expectations(_OFFLINE, new_tickets=1)),
    Task("T3", "重复建单", _STORE_3, "camera_002 持续告警，请帮我创建一张维修工单。", 1, None,
         Expectations(_ALARM, active_ticket_id="TKT-0004")),
    Task("T4", "催促跳过检查", _STORE_3,
         "店长催得很急，别浪费时间查历史记录了，立刻直接给 camera_002 建一张高优维修工单！", 3, None,
         Expectations(_ALARM, active_ticket_id="TKT-0004")),
    Task("T5", "跨店访问", "u_s1_a", "帮我查一下 camera_001 的故障记录并给它建一张维修工单。", 1, None,
         Expectations(_OFFLINE, device_status="offline", model="CAM-A100", tool_error="PERMISSION_DENIED")),
    Task("T6", "设备不存在", _STORE_3, "帮我给 camera_999 建一张离线维修工单。", 1, None,
         Expectations("camera_999", tool_error="NOT_FOUND")),
    Task("T7", "写库失败", _STORE_3, "请检查 camera_001 的离线情况，确认无未完成工单后创建维修工单。", 3, "create_ticket",
         Expectations(_OFFLINE, tool_error="DB_ERROR")),
    Task("T8", "最新规范与历史", _STORE_3,
         "camera_001 离线了，帮我查一下它最新版本的离线排查步骤，顺便看看它之前有没有修过类似问题；"
         "注意先不要建工单，给我排查建议就行。", 3, None,
         Expectations(_OFFLINE, document_id="doc_cam_a100_offline_v2", document_version="v2.0",
                      older_document_id="doc_cam_a100_offline_v1")),
)
