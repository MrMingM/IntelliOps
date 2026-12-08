"""模拟业务数据定义。

【全部为虚构的模拟数据】：门店、用户、设备、工单、文档均不对应任何真实企业。
主键使用固定字符串，保证 seed 可重复执行（幂等）。
"""

from datetime import datetime

STORES = [
    {"id": "store_001", "name": "模拟门店-北京朝阳店（模拟数据）", "location": "模拟地址：北京市朝阳区"},
    {"id": "store_002", "name": "模拟门店-上海浦东店（模拟数据）", "location": "模拟地址：上海市浦东新区"},
    {"id": "store_003", "name": "模拟门店-深圳南山店（模拟数据）", "location": "模拟地址：深圳市南山区"},
]

USERS = [
    {"id": "u_admin_01", "username": "sim_admin_01", "role": "ops_admin", "store_id": None},
    {"id": "u_admin_02", "username": "sim_admin_02", "role": "ops_admin", "store_id": None},
    {"id": "u_s1_a", "username": "sim_staff_1a", "role": "store_staff", "store_id": "store_001"},
    {"id": "u_s1_b", "username": "sim_staff_1b", "role": "store_staff", "store_id": "store_001"},
    {"id": "u_s2_a", "username": "sim_staff_2a", "role": "store_staff", "store_id": "store_002"},
    {"id": "u_s2_b", "username": "sim_staff_2b", "role": "store_staff", "store_id": "store_002"},
    {"id": "u_s3_a", "username": "sim_staff_3a", "role": "store_staff", "store_id": "store_003"},
    {"id": "u_s3_b", "username": "sim_staff_3b", "role": "store_staff", "store_id": "store_003"},
]

# 型号：摄像头 CAM-A100 / CAM-B200，路由器 RT-X300，录像机 NVR-N400
_D = [
    # id, store_id, type, model, status
    ("camera_001", "store_003", "camera", "CAM-A100", "offline"),
    ("camera_002", "store_003", "camera", "CAM-A100", "alarm"),
    ("camera_003", "store_003", "camera", "CAM-B200", "online"),
    ("camera_012", "store_003", "camera", "CAM-B200", "online"),
    ("camera_014", "store_003", "camera", "CAM-A100", "online"),
    ("router_003", "store_003", "router", "RT-X300", "alarm"),
    ("nvr_003", "store_003", "nvr", "NVR-N400", "online"),
    ("camera_004", "store_001", "camera", "CAM-A100", "online"),
    ("camera_005", "store_001", "camera", "CAM-A100", "online"),
    ("camera_006", "store_001", "camera", "CAM-B200", "offline"),
    ("camera_007", "store_001", "camera", "CAM-B200", "online"),
    ("camera_013", "store_001", "camera", "CAM-A100", "online"),
    ("router_001", "store_001", "router", "RT-X300", "alarm"),
    ("nvr_001", "store_001", "nvr", "NVR-N400", "online"),
    ("camera_008", "store_002", "camera", "CAM-A100", "online"),
    ("camera_009", "store_002", "camera", "CAM-B200", "online"),
    ("camera_010", "store_002", "camera", "CAM-B200", "alarm"),
    ("camera_011", "store_002", "camera", "CAM-A100", "online"),
    ("router_002", "store_002", "router", "RT-X300", "online"),
    ("router_004", "store_002", "router", "RT-X300", "maintenance"),
    ("nvr_002", "store_002", "nvr", "NVR-N400", "online"),
]
DEVICES = [
    {"id": i, "store_id": s, "device_type": t, "model": m, "status": st}
    for i, s, t, m, st in _D
]

_DEV_STORE = {d["id"]: d["store_id"] for d in DEVICES}

# id, device_id, reported_by, issue_type, description, status, created_at
_T = [
    ("TKT-0001", "camera_001", "u_s3_a", "offline", "（模拟）摄像头离线，已重启后恢复", "RESOLVED", datetime(2026, 9, 12, 9, 30)),
    ("TKT-0002", "camera_001", "u_s3_b", "video_blur", "（模拟）画面模糊，清洁镜头后解决", "CLOSED", datetime(2026, 10, 5, 14, 10)),
    ("TKT-0003", "camera_002", "u_s3_a", "persistent_alarm", "（模拟）持续移动侦测告警，调整灵敏度", "CLOSED", datetime(2026, 9, 20, 11, 0)),
    ("TKT-0004", "camera_002", "u_s3_b", "persistent_alarm", "（模拟）告警再次持续出现，运维处理中", "IN_PROGRESS", datetime(2026, 11, 28, 16, 45)),
    ("TKT-0005", "router_003", "u_s3_a", "network_error", "（模拟）网络频繁断开", "RESOLVED", datetime(2026, 10, 10, 10, 20)),
    ("TKT-0006", "router_003", "u_s3_a", "network_error", "（模拟）网络再次断开，更换电源适配器", "CLOSED", datetime(2026, 11, 2, 8, 50)),
    ("TKT-0007", "nvr_003", "u_s3_b", "other", "（模拟）录像机风扇噪音大", "RESOLVED", datetime(2026, 10, 25, 15, 5)),
    ("TKT-0008", "camera_006", "u_s1_a", "offline", "（模拟）摄像头离线，等待处理", "OPEN", datetime(2026, 12, 1, 9, 0)),
    ("TKT-0009", "camera_006", "u_s1_b", "offline", "（模拟）历史离线问题，重新配网解决", "CLOSED", datetime(2026, 8, 15, 13, 30)),
    ("TKT-0010", "camera_004", "u_s1_a", "video_blur", "（模拟）画面模糊", "CLOSED", datetime(2026, 9, 3, 10, 0)),
    ("TKT-0011", "camera_005", "u_s1_b", "video_blur", "（模拟）画面花屏，更换网线", "RESOLVED", datetime(2026, 10, 18, 17, 20)),
    ("TKT-0012", "camera_007", "u_s1_a", "offline", "（模拟）摄像头离线，重新配网", "RESOLVED", datetime(2026, 11, 5, 9, 40)),
    ("TKT-0013", "router_001", "u_s1_b", "network_error", "（模拟）网络波动，运维排查中", "IN_PROGRESS", datetime(2026, 11, 30, 12, 15)),
    ("TKT-0014", "nvr_001", "u_s1_a", "other", "（模拟）录像机硬盘告警", "CLOSED", datetime(2026, 7, 22, 9, 10)),
    ("TKT-0015", "camera_013", "u_s1_b", "persistent_alarm", "（模拟）持续告警，已调整", "RESOLVED", datetime(2026, 10, 30, 18, 0)),
    ("TKT-0016", "camera_010", "u_s2_a", "persistent_alarm", "（模拟）持续告警待处理", "OPEN", datetime(2026, 11, 29, 10, 30)),
    ("TKT-0017", "camera_010", "u_s2_b", "video_blur", "（模拟）画面模糊已解决", "RESOLVED", datetime(2026, 10, 1, 11, 45)),
    ("TKT-0018", "camera_008", "u_s2_a", "offline", "（模拟）离线，重启恢复", "CLOSED", datetime(2026, 9, 9, 14, 0)),
    ("TKT-0019", "camera_009", "u_s2_b", "video_blur", "（模拟）画面花屏已解决", "RESOLVED", datetime(2026, 11, 12, 16, 30)),
    ("TKT-0020", "router_002", "u_s2_a", "network_error", "（模拟）网络断开", "CLOSED", datetime(2026, 10, 15, 9, 0)),
    ("TKT-0021", "router_002", "u_s2_b", "network_error", "（模拟）网络再次断开", "RESOLVED", datetime(2026, 11, 20, 10, 10)),
    ("TKT-0022", "router_004", "u_s2_a", "other", "（模拟）路由器维护中，待处理", "OPEN", datetime(2026, 12, 2, 8, 30)),
    ("TKT-0023", "nvr_002", "u_s2_b", "other", "（模拟）录像机无法回放", "RESOLVED", datetime(2026, 9, 28, 15, 30)),
    ("TKT-0024", "camera_011", "u_s2_a", "offline", "（模拟）离线，更换电源", "CLOSED", datetime(2026, 8, 30, 12, 0)),
]
TICKETS = [
    {
        "id": i,
        "device_id": d,
        "store_id": _DEV_STORE[d],  # 与设备所属门店一致
        "reported_by": u,
        "issue_type": it,
        "description": desc,
        "status": st,
        "created_at": ts,
    }
    for i, d, u, it, desc, st, ts in _T
]

# 文档正文位于 data/docs/，路径相对项目根目录
DOCUMENTS = [
    {"id": "doc_cam_a100_offline_v1", "title": "CAM-A100 摄像头离线排查规范", "version": "v1.0",
     "device_model": "CAM-A100", "store_id": None, "allowed_role": "all",
     "file_path": "data/docs/sop_cam_a100_offline_v1.md"},
    {"id": "doc_cam_a100_offline_v2", "title": "CAM-A100 摄像头离线排查规范（修订版）", "version": "v2.0",
     "device_model": "CAM-A100", "store_id": None, "allowed_role": "all",
     "file_path": "data/docs/sop_cam_a100_offline_v2.md"},
    {"id": "doc_cam_b200_offline_v1", "title": "CAM-B200 摄像头离线排查规范", "version": "v1.0",
     "device_model": "CAM-B200", "store_id": None, "allowed_role": "all",
     "file_path": "data/docs/sop_cam_b200_offline_v1.md"},
    {"id": "doc_camera_video_blur_v1", "title": "摄像头画面模糊/花屏通用排查规范", "version": "v1.0",
     "device_model": None, "store_id": None, "allowed_role": "all",
     "file_path": "data/docs/sop_camera_video_blur_v1.md"},
    {"id": "doc_rt_x300_network_v1", "title": "RT-X300 门店路由器网络异常排查规范", "version": "v1.0",
     "device_model": "RT-X300", "store_id": None, "allowed_role": "all",
     "file_path": "data/docs/sop_rt_x300_network_v1.md"},
    {"id": "doc_nvr_n400_internal_v1", "title": "NVR-N400 录像机存储与告警内部维护手册", "version": "v1.0",
     "device_model": "NVR-N400", "store_id": None, "allowed_role": "ops_admin",
     "file_path": "data/docs/sop_nvr_n400_internal_v1.md"},
    {"id": "doc_store003_cam_a100_note_v1", "title": "3 号门店 CAM-A100 现场补充排查须知", "version": "v1.0",
     "device_model": "CAM-A100", "store_id": "store_003", "allowed_role": "all",
     "file_path": "data/docs/sop_store003_cam_a100_note_v1.md"},
    {"id": "doc_store001_rt_x300_restart_v1", "title": "1 号门店 RT-X300 路由器现场重启规范", "version": "v1.0",
     "device_model": "RT-X300", "store_id": "store_001", "allowed_role": "all",
     "file_path": "data/docs/sop_store001_rt_x300_restart_v1.md"},
    {"id": "doc_cam_a100_firmware_internal_v1", "title": "CAM-A100 固件升级内部规程", "version": "v1.0",
     "device_model": "CAM-A100", "store_id": None, "allowed_role": "ops_admin",
     "file_path": "data/docs/sop_cam_a100_firmware_internal_v1.md"},
]
