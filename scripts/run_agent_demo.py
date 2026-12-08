"""用临时 SQLite 库演示三种 Agent 任务。"""

import argparse
import json
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import select  # noqa: E402

from app.agent.baseline import BaselineAgent  # noqa: E402
from app.agent.llm_client import LLMClient, LLMResponse, OpenAILLMClient, ToolCall  # noqa: E402
from app.agent.registry import build_default_registry  # noqa: E402
from app.agent.trace import FinishReason, TraceStore  # noqa: E402
from app.core.database import create_db_engine, create_session_factory, init_db, session_scope  # noqa: E402
from app.models import Ticket  # noqa: E402
from app.models.ticket import ACTIVE_TICKET_STATUSES  # noqa: E402
from app.repositories.user_repo import UserRepository  # noqa: E402
from app.tools import BusinessTools  # noqa: E402
from scripts.seed_db import seed_database  # noqa: E402

DEVICE = {"device_id": "camera_001"}
ISSUE_TYPE = "offline"
TASKS = {
    "A": "查询 camera_001 当前的设备状态。",
    "B": "查询 camera_001 的设备档案、历史工单和适用的离线维修规范，并给出排查建议。",
    "C": "camera_001 持续离线。先查设备档案和未完成工单，如无同类工单，请用故障类型 offline 建单。",
}


class DemoEmbeddingProvider:
    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] if "最近心跳时间" in text else [0.0, 1.0] for text in texts]


class DemoLLMClient:
    """按当前任务和已有工具回执模拟模型响应。"""

    model_name = "mock-demo"

    def __init__(self, task: str) -> None:
        self.task = task

    @staticmethod
    def _reply(content=None, calls=()) -> LLMResponse:
        tool_calls = [ToolCall(name, name, json.dumps(arguments, ensure_ascii=False)) for name, arguments in calls]
        message = {"role": "assistant", "content": content}
        if tool_calls:
            message["tool_calls"] = [
                {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.arguments}}
                for call in tool_calls
            ]
        return LLMResponse(content, tool_calls, message, {}, 0)

    def complete(self, messages, tools) -> LLMResponse:
        results = {
            message["tool_call_id"]: json.loads(message["content"])
            for message in messages if message["role"] == "tool"
        }
        if not results:
            calls = [("get_device", DEVICE)]
            if self.task == "B":
                calls.extend([
                    ("search_tickets", DEVICE),
                    ("search_knowledge", {**DEVICE, "query": "最近心跳时间", "top_k": 1}),
                ])
            return self._reply(calls=calls)

        for name, result in results.items():
            if not result["success"]:
                return self._reply(f"{name} 执行失败：{result['error']['message']}")
        device = results["get_device"]["data"]
        if self.task == "A":
            return self._reply(f"{device['device_id']} 当前状态为 {device['status']}。")
        if self.task == "B":
            tickets = results["search_tickets"]["data"]
            documents = results["search_knowledge"]["data"]
            summary = f"{device['device_id']} 型号 {device['model']}，状态 {device['status']}，查到 {len(tickets)} 张工单。"
            if documents:
                source = documents[0]
                return self._reply(f"{summary}\n依据《{source['document_title']}》：\n{source['content']}")
            return self._reply(f"{summary}未查到适用维修规范。")

        if "search_tickets" not in results:
            return self._reply(calls=[("search_tickets", {**DEVICE, "status": "ACTIVE"})])
        for ticket in results["search_tickets"]["data"]:
            if ticket["issue_type"] == ISSUE_TYPE:
                return self._reply(f"已有同类未完成工单 {ticket['ticket_id']}。")
        if "create_ticket" not in results:
            return self._reply(calls=[("create_ticket", {
                **DEVICE, "issue_type": ISSUE_TYPE, "description": "（模拟）摄像头持续离线，请安排维修。",
            })])
        return self._reply(f"已创建工单 {results['create_ticket']['data']['ticket_id']}。")


def _ticket_snapshot(factory) -> dict[str, tuple[str, str, str]]:
    with factory() as session:
        rows = session.execute(select(Ticket.id, Ticket.device_id, Ticket.issue_type, Ticket.status))
        return {ticket_id: (device_id, issue_type, status) for ticket_id, device_id, issue_type, status in rows}


def _verify_ticket_change(before, after, reported_ids: list[str]) -> bool:
    new_ids = after.keys() - before.keys()
    duplicate_exists = any(
        device_id == DEVICE["device_id"] and issue_type == ISSUE_TYPE and status in ACTIVE_TICKET_STATUSES
        for device_id, issue_type, status in before.values()
    )
    expected_count = 0 if duplicate_exists else 1
    expected_values = (DEVICE["device_id"], ISSUE_TYPE, "OPEN")
    valid = (
        len(new_ids) == expected_count
        and sorted(new_ids) == sorted(reported_ids)
        and all(after.get(ticket_id) == values for ticket_id, values in before.items())
        and all(after[ticket_id] == expected_values for ticket_id in new_ids)
    )
    print(f"任务 C 工单数 {len(before)} → {len(after)}，新增 {sorted(new_ids)}，校验{'通过' if valid else '失败'}")
    return valid


def _run_task(task: str, client: LLMClient, trace_dir: Path, *, mock: bool) -> bool:
    with TemporaryDirectory(prefix="intelliops-demo-") as directory, ExitStack() as cleanup:
        database = Path(directory) / "demo.db"
        engine = create_db_engine(f"sqlite:///{database.as_posix()}", echo=False)
        cleanup.callback(engine.dispose)
        init_db(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            seed_database(session)
            user = UserRepository(session).build_context("sim_staff_3a")
        if user is None:
            raise RuntimeError("模拟用户初始化失败")

        embedding = DemoEmbeddingProvider() if mock else None
        registry = build_default_registry(BusinessTools(factory, embedding_provider=embedding))
        agent = BaselineAgent(client, registry, TraceStore(factory, trace_dir))
        before_c = _ticket_snapshot(factory) if task == "C" else None
        result = agent.run(TASKS[task], user)
        path = trace_dir / f"{result.trace.task_id}.json"
        saved_trace = json.loads(path.read_text(encoding="utf-8"))
        print(f"任务 {task} [{result.finish_reason.value}] {saved_trace['final_answer']}\n轨迹 {path}")
        valid = True
        if before_c is not None:
            after = _ticket_snapshot(factory)
            valid = _verify_ticket_change(before_c, after, result.trace.db_changes.get("created_ticket_ids", []))
        return valid and result.finish_reason == FinishReason.COMPLETED


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "real"), default="mock")
    parser.add_argument("--task", choices=("A", "B", "C", "all"), default="all")
    parser.add_argument("--trace-dir", type=Path, default=PROJECT_ROOT / "logs" / "traces")
    args = parser.parse_args()

    with ExitStack() as cleanup:
        real_client = None
        if args.mode == "real":
            try:
                real_client = OpenAILLMClient()
            except ValueError:
                print("无法初始化模型客户端，请检查 LLM 配置。", file=sys.stderr)
                return 1
            cleanup.callback(real_client.close)
        tasks = TASKS if args.task == "all" else (args.task,)
        successful = True
        for task in tasks:
            client = real_client if real_client is not None else DemoLLMClient(task)
            try:
                passed = _run_task(task, client, args.trace_dir, mock=args.mode == "mock")
            except NotImplementedError as exc:
                if str(exc) != "请在此实现原生 Agent Loop":
                    raise
                print(f"任务 {task} 暂无法运行：{exc}", file=sys.stderr)
                return 1
            successful = successful and passed
        return 0 if successful else 1


if __name__ == "__main__":
    raise SystemExit(main())
