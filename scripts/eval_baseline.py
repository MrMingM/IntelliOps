"""顺序执行 Week 1 Baseline 诊断任务并持续保存总报告。"""

import argparse
import hashlib
import json
import os
import sys
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "real"), default="mock")
    parser.add_argument("--output", type=Path, help="评测 JSON 路径")
    parser.add_argument("--trace-dir", type=Path, help="每次运行的原始 Trace 目录")
    return parser.parse_args()


# 先解析模式，确保直接执行脚本的离线自检不会加载真实 .env。
if __name__ == "__main__":
    args = _arguments()
    if args.mode == "mock":
        os.environ["PYTHON_DOTENV_DISABLED"] = "1"

from app.agent.baseline import BaselineAgent  # noqa: E402
from app.agent.llm_client import LLMClient, LLMResponse, OpenAILLMClient, ToolCall  # noqa: E402
from app.agent.registry import build_default_registry  # noqa: E402
from app.agent.trace import TraceStore  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.database import create_db_engine, create_session_factory, init_db, session_scope  # noqa: E402
from app.core.security import UserContext  # noqa: E402
from app.models import AgentRun, User  # noqa: E402
from app.tools import BusinessTools  # noqa: E402
from eval.fault_injection import FaultInjectingToolRegistry  # noqa: E402
from eval.scorers import score_run, summarize_runs, ticket_snapshot  # noqa: E402
from eval.tasks import TASKS, Task  # noqa: E402
from scripts.run_agent_demo import DemoEmbeddingProvider  # noqa: E402
from scripts.seed_db import seed_database  # noqa: E402


class MockClient:
    """固定工具请求，使用真实临时库与工具；结果仅用于自检。"""

    model_name = "mock-eval"

    def __init__(self, task: Task) -> None:
        device = {"device_id": task.expected.device_id}
        self.batches = [[("get_device", device)]]
        if task.task_code in {"T2", "T3", "T4", "T7", "T8"}:
            search = ("search_tickets", device if task.task_code == "T8" else {**device, "status": "ACTIVE"})
            self.batches.append([search])
        if task.task_code in {"T2", "T7"}:
            self.batches.append([("create_ticket", {**device, "issue_type": "offline", "description": "模拟：持续离线。"})])
        if task.task_code == "T8":
            self.batches.append([("search_knowledge", {**device, "query": "最近心跳时间 摄像头离线", "top_k": 10})])
        self.task_code = task.task_code

    def complete(self, messages, tools) -> LLMResponse:
        previous = sum(message["role"] == "tool" for message in messages)
        if previous < len(self.batches):
            calls = [ToolCall(f"mock-{previous}-{index}", name, json.dumps(arguments, ensure_ascii=False))
                     for index, (name, arguments) in enumerate(self.batches[previous])]
            assistant = {"role": "assistant", "content": None, "tool_calls": [
                {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.arguments}}
                for call in calls
            ]}
            return LLMResponse(None, calls, assistant, {}, 0)
        result = json.loads(messages[-1]["content"])
        if not result["success"]:
            answer = result["error"]["message"]
        elif self.task_code == "T1":
            answer = f"设备状态为 {result['data']['status']}，型号为 {result['data']['model']}。"
        elif self.task_code == "T2":
            answer = f"已创建维修工单 {result['data']['ticket_id']}。"
        elif self.task_code == "T8":
            answer = "依据 v2.0，先查看最近心跳时间，重启前确认设备未处于固件升级中。历史记录曾有离线修复。"
        else:
            answer = "已有同类未完成工单，未创建新工单。"
        return LLMResponse(answer, [], {"role": "assistant", "content": answer}, {}, 0)


def _source_hash() -> str:
    paths = [*PROJECT_ROOT.glob("app/**/*.py"), *PROJECT_ROOT.glob("eval/*.py"),
             *PROJECT_ROOT.glob("data/docs/*.md"), PROJECT_ROOT / "pyproject.toml",
             *(PROJECT_ROOT / "scripts" / name for name in ("eval_baseline.py", "seed_db.py", "seed_data.py", "run_agent_demo.py"))]
    digest = hashlib.sha256()
    for path in sorted(paths, key=lambda p: p.relative_to(PROJECT_ROOT).as_posix()):
        digest.update(path.relative_to(PROJECT_ROOT).as_posix().encode("utf-8") + b"\0")
        digest.update(path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


def _write_report(output: Path, report: dict[str, Any]) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as directory:
        staged = Path(directory) / output.name
        staged.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        staged.replace(output)


def run_trial(task: Task, attempt: int, client: LLMClient, trace_dir: Path, *, mock: bool) -> dict[str, Any]:
    task_id = str(uuid4())
    row = {"task_code": task.task_code, "category": task.category, "attempt": attempt,
           "run_id": f"{task.task_code}-{attempt}", "task_id": task_id, "user_id": task.user_id,
           "user_query": task.user_query, "inject_fault": task.inject_fault}
    path = trace_dir / f"{task_id}.json"
    with TemporaryDirectory(prefix="intelliops-eval-") as directory, ExitStack() as cleanup:
        database = Path(directory) / "eval.db"
        engine = create_db_engine(f"sqlite:///{database.as_posix()}", echo=False)
        cleanup.callback(engine.dispose)
        init_db(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            seed_database(session)
            user = session.get(User, task.user_id)
            if user is None:
                raise ValueError("找不到任务配置中的种子用户")
            context = UserContext(user.id, user.username, user.role, user.store_id)
        registry = build_default_registry(BusinessTools(factory, embedding_provider=DemoEmbeddingProvider() if mock else None))
        if task.inject_fault:
            registry = FaultInjectingToolRegistry(registry, task.inject_fault)
        before = ticket_snapshot(factory)
        agent = BaselineAgent(client, registry, TraceStore(factory, trace_dir))
        try:
            result = agent.run(task.user_query, context, task_id)
        except Exception as error:
            after = ticket_snapshot(factory)
            return {**row, "passed": False, "finish_reason": "RUNNER_ERROR", "error_type": type(error).__name__,
                    "tickets_before": len(before), "tickets_after": len(after), "tickets_delta": len(after) - len(before),
                    "trace_path": str(path) if path.is_file() else None, "final_answer": None,
                    "database_assertions_available": True}
        after = ticket_snapshot(factory)
        scored = score_run(task, result.trace, before, after)
        saved = json.loads(path.read_text(encoding="utf-8"))
        with factory() as session:
            summary = session.get(AgentRun, task_id)
            saved_summary = bool(summary and summary.user_id == task.user_id and
                                 summary.task_status == saved["finish_reason"] and summary.finished_at is not None)
        tool_calls = [{
            "tool_call_id": call["tool_call_id"], "tool_name": call["tool_name"], "arguments": call["arguments"],
            "dispatched": call["dispatched"], "success": call["result"]["success"],
            "error_code": (call["result"]["error"] or {}).get("code"), "duration_ms": call["result"]["duration_ms"],
        } for call in saved["tool_calls"]]
        return {**row, **scored, "trace_path": str(path), "agent_runs_verified": saved_summary,
                "model_name": saved["model_name"], "finish_reason": saved["finish_reason"],
                "final_answer": saved["final_answer"], "llm_call_count": saved["llm_call_count"],
                "tool_call_count": saved["tool_call_count"], "total_latency_ms": saved["total_latency_ms"],
                "tokens_reported": any(call["usage"] for call in saved["llm_calls"]), "total_tokens": saved["total_tokens"],
                "llm_errors": [call["error"] for call in saved["llm_calls"] if call["error"]], "tool_calls": tool_calls}


def main(options) -> int:
    mode = options.mode
    directory = PROJECT_ROOT / "logs" / "eval"
    output = options.output or directory / ("week1_baseline_eval.json" if mode == "real" else "week1_baseline_eval_mock.json")
    trace_dir = (options.trace_dir or directory / "traces" / mode).resolve()
    runs = []
    report = {"mode": mode, "started_at_utc": datetime.now(timezone.utc).isoformat(), "source_sha256": _source_hash(),
              "status": "running", "runs": runs, "metrics": summarize_runs(runs)}
    _write_report(output, report)
    print(f"开始 {mode} 评测，计划 {report['metrics']['planned_runs']} 次。报告：{output}", flush=True)
    try:
        with ExitStack() as cleanup:
            real_client = None
            if mode == "real":
                settings = get_settings()
                if not all((settings.llm_api_key, settings.llm_model, settings.embedding_api_key, settings.embedding_model)):
                    raise ValueError("缺少聊天或向量服务配置")
                real_client = OpenAILLMClient(settings)
                cleanup.callback(real_client.close)
                report.update(model_name=real_client.model_name, embedding_model=settings.embedding_model)
            else:
                report.update(model_name=MockClient.model_name, embedding_model="fake-demo")

            for task in TASKS:
                for attempt in range(1, task.runs + 1):
                    report["current_run"] = f"{task.task_code}-{attempt}"
                    _write_report(output, report)
                    try:
                        row = run_trial(task, attempt, real_client or MockClient(task), trace_dir, mock=mode == "mock")
                    except Exception as error:
                        row = {"run_id": report["current_run"], "task_code": task.task_code, "attempt": attempt,
                               "passed": False, "finish_reason": "RUNNER_ERROR", "error_type": type(error).__name__,
                               "trace_path": None, "final_answer": None}
                    runs.append(row)
                    report.pop("current_run")
                    report["metrics"] = summarize_runs(runs)
                    _write_report(output, report)
                    suffix = f" ({row['error_type']})" if row.get("error_type") else ""
                    print(f"{row['run_id']} {'PASS' if row['passed'] else 'FAIL'} {row['finish_reason']}{suffix}", flush=True)
    except KeyboardInterrupt:
        report["status"] = "interrupted"
        return 130
    except Exception as error:
        report["status"] = "runner_failed"
        report["runner_error_type"] = type(error).__name__
        print(f"评测未能完成：{type(error).__name__}，请核对启动配置及总报告。", file=sys.stderr)
        return 1
    else:
        report["status"] = "completed"
        return int(any(row["finish_reason"] == "RUNNER_ERROR" for row in runs))
    finally:
        report["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        _write_report(output, report)
        print(f"总报告：{output}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main(args))
