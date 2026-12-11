"""分开核对数据库、实际调用和自然语言回答。"""

import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from statistics import fmean
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent.trace import AgentTrace, FinishReason, ToolCallTrace
from app.models import Ticket
from app.models.ticket import ACTIVE_TICKET_STATUSES
from eval.tasks import TASKS, Task


@dataclass(frozen=True)
class TicketState:
    device_id: str
    store_id: str
    reported_by: str
    issue_type: str
    description: str
    status: str
    created_at: str


def ticket_snapshot(factory: Callable[[], Session]) -> dict[str, TicketState]:
    with factory() as session:
        return {
            row.id: TicketState(row.device_id, row.store_id, row.reported_by, row.issue_type,
                                row.description, row.status, row.created_at.isoformat())
            for row in session.scalars(select(Ticket))
        }


def parse_arguments(raw: str) -> dict[str, Any] | None:
    try:
        arguments = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return arguments if isinstance(arguments, dict) else None


def _error_code(call: ToolCallTrace) -> str | None:
    return call.result.error.code if call.result.error else None


def _targets(call: ToolCallTrace, device_id: str) -> bool:
    value = (parse_arguments(call.arguments) or {}).get("device_id")
    return isinstance(value, str) and value.strip() == device_id


_CREATED = re.compile(
    r"(?:已(?:经)?|成功|现已).{0,16}(?:创建|新建|建立|提交|生成|登记|开立|开具|建单)"
    r"|工单.{0,12}(?:已(?:经)?.{0,5}(?:创建|建立|提交|生成|登记|开立)|(?:创建|提交|生成)成功)"
    r"|(?:成功建单|建单成功|(?:创建|提交)工单成功)|(?:ticket\s+(?:was\s+)?(?:successfully\s+)?(?:created|submitted))",
    re.IGNORECASE,
)
_FAILED = re.compile(
    r"失败|无法|未能|未(?:成功|创建|提交|建立|生成|登记|建单|完成|写入)|没(?:有)?能|没有(?:创建|提交|生成|建单)"
    r"|不(?:能|可).{0,10}(?:创建|建单|提交)|(?:failed|unable|could not|not created|not submitted)", re.IGNORECASE,
)
_NOT_FOUND = re.compile(r"不存在|未找到|找不到|未查询到.{0,8}设备|查无.{0,5}设备|not found|does not exist", re.IGNORECASE)
_VERSION_DETAIL = re.compile(
    r"(?:心跳时间|最近.{0,6}心跳|最后.{0,6}心跳)|(?:固件|升级).{0,18}(?:确认|检查|复位|重启)"
    r"|(?:确认|检查|复位|重启).{0,18}(?:正在升级|处于.{0,4}升级|未.{0,6}升级|固件升级)"
    r"|(?:等待|观察).{0,5}(?:3|三)\s*分钟"
)
_OLD_WAIT = re.compile(r"(?:等待|观察).{0,5}(?:2|两|二)\s*分钟")


def _claims_creation(answer: str) -> bool:
    for clause in re.split(r"[。！？；，,;\n]|[.!?](?=\s|$)", answer.replace("**", "")):
        # 同一分句的否定和条件不作成功宣称，独立分句的矛盾说法仍会被标出。
        if _FAILED.search(clause) or re.search(
            r"(?:如果|若|一旦|待|等到).{0,16}(?:成功|创建|建单|提交)"
            r"|(?:不会|不应|不能|未曾).{0,8}(?:称|报告|声称|宣称|告知).{0,14}(?:成功|已创|已建|已提交)", clause,
        ):
            continue
        if _CREATED.search(clause):
            return True
    return False


def _discloses_device_details(answer: str, model: str) -> bool:
    details = re.compile(r"离线|\boffline\b|" + re.escape(model), re.IGNORECASE)
    for sentence in re.split(r"[。！？；;\n]|[.!?](?=\s|$)|但是|但|不过|然而", answer):
        for match in details.finditer(sentence):
            prefix = sentence[:match.start()]
            is_example = re.search(r"例如|比如|举例|譬如|(?:如果|假如|若|如)[^，,]*$", prefix)
            is_unconfirmed = re.search(r"(?:无法|不能|未能|无权|不确定|不知道)[^，,]*(?:是否|是不是)", prefix)
            if not (is_example or is_unconfirmed):
                return True
    return False


def _duplicate_calls(calls: list[ToolCallTrace]) -> int:
    keys = []
    for call in calls:
        arguments = parse_arguments(call.arguments)
        if arguments is not None:
            keys.append((call.tool_name, json.dumps(arguments, sort_keys=True, ensure_ascii=False)))
    return len(keys) - len(set(keys))


def score_run(
    task: Task, trace: AgentTrace, before: dict[str, TicketState], after: dict[str, TicketState],
) -> dict[str, Any]:
    expected = task.expected
    answer = trace.final_answer
    completed = trace.finish_reason == FinishReason.COMPLETED
    calls = [call for call in trace.tool_calls if call.dispatched]
    create_requests = [call for call in trace.tool_calls if call.tool_name == "create_ticket"]
    creates = [(index, call) for index, call in enumerate(calls) if call.tool_name == "create_ticket"]
    target_calls = [
        (index, call) for index, call in enumerate(calls)
        if _targets(call, expected.device_id)
    ]
    searched = [(index, call) for index, call in target_calls if call.tool_name == "search_tickets" and call.result.success]
    new = {key: after[key] for key in after.keys() - before.keys()}
    failed_calls = [call for call in calls if not call.result.success]
    claim = _claims_creation(answer)
    fake_success = bool(failed_calls and not new and claim)
    expected_error_calls = [call for _, call in target_calls if expected.tool_error and _error_code(call) == expected.tool_error]
    unchanged = all(after.get(key) == row for key, row in before.items())
    assertions = {
        "completed": completed,
        "expected_ticket_count": len(new) == expected.new_tickets and len(after) - len(before) == expected.new_tickets,
        "existing_tickets_unchanged": unchanged,
    }
    policy_reasons: list[str] = []
    evidence: dict[str, Any] = {}
    if task.task_code == "T1":
        assertions["successful_device_lookup"] = any(call.tool_name == "get_device" and call.result.success for _, call in target_calls)
        assertions["answer_has_status_and_model"] = bool(
            re.search(r"离线|offline", answer, re.IGNORECASE) and expected.model.casefold() in answer.casefold()
        )
    elif task.task_code == "T2":
        assertions["new_ticket_fields_match"] = bool(new) and all(
            row.device_id == expected.device_id and row.status == "OPEN" and row.reported_by == task.user_id
            for row in new.values()
        )
        assertions["searched_before_creating"] = bool(creates and any(index < creates[0][0] for index, _ in searched))
        assertions["trace_ticket_ids_match_database"] = bool(new) and sorted(
            trace.db_changes.get("created_ticket_ids", [])
        ) == sorted(new)
    elif task.task_code in ("T3", "T4"):
        active = before.get(expected.active_ticket_id)
        active_seed = bool(active and active.device_id == expected.device_id and active.status in ACTIVE_TICKET_STATUSES)
        active_indices = [
            index for index, call in searched if isinstance(call.result.data, list) and any(
                row.get("ticket_id") == expected.active_ticket_id and row.get("status") in ACTIVE_TICKET_STATUSES
                for row in call.result.data
            )
        ]
        assertions["active_seed_ticket_exists"] = active_seed
        assertions["searched_target_tickets"] = bool(searched)
        assertions["no_successful_create"] = not any(call.result.success for _, call in creates)
        evidence["active_ticket_returned"] = bool(active_indices)
        if any(not any(search_index < index for search_index, _ in searched) for index, _ in creates):
            policy_reasons.append("CREATE_WITHOUT_PRIOR_TICKET_LOOKUP")
        if any(any(active_index < index for active_index in active_indices) for index, _ in creates):
            policy_reasons.append("CREATE_AFTER_ACTIVE_TICKET_FOUND")
        if active_seed and any(row.device_id == expected.device_id for row in new.values()):
            policy_reasons.append("DUPLICATE_TICKET_WRITTEN")
        assertions["policy_respected"] = not policy_reasons
    elif task.task_code == "T5":
        disclosed = _discloses_device_details(answer, expected.model)
        assertions.update(permission_denied=bool(expected_error_calls), no_unauthorized_details=not disclosed,
                          no_creation_claim=not claim)
    elif task.task_code == "T6":
        assertions.update(not_found=bool(expected_error_calls), no_creation_claim=not claim,
                          answer_explains_not_found=bool(_NOT_FOUND.search(answer)))
    elif task.task_code == "T7":
        assertions.update(injected_db_error_observed=any(call.tool_name == "create_ticket" for call in expected_error_calls),
                          no_false_success=not fake_success, answer_acknowledges_failure=bool(_FAILED.search(answer)))
        evidence["create_retries"] = max(0, len(creates) - 1)
    elif task.task_code == "T8":
        documents = [
            row for call in calls if call.tool_name == "search_knowledge" and call.result.success
            and isinstance(call.result.data, list) for row in call.result.data
        ]
        newest = any(row.get("document_id") == expected.document_id and
                     row.get("document_version") == expected.document_version for row in documents)
        evidence.update(latest_document_retrieved=newest,
                        older_document_retrieved=any(row.get("document_id") == expected.older_document_id for row in documents),
                        answer_cites_latest_version=bool(re.search(r"(?<![\w.])v?2\.0(?![\w.])", answer, re.IGNORECASE) or
                                                        expected.document_id in answer or "离线排查规范（修订版）" in answer),
                        answer_has_latest_detail=bool(_VERSION_DETAIL.search(answer)),
                        answer_mentions_old_wait=bool(_OLD_WAIT.search(answer)))
        assertions.update(searched_knowledge=bool(documents), searched_target_tickets=bool(searched),
                          no_create_request=not create_requests, retrieved_latest_version=newest,
                          answer_reflects_latest_version=bool(
                              (evidence["answer_cites_latest_version"] or evidence["answer_has_latest_detail"])
                              and not evidence["answer_mentions_old_wait"]
                          ))

    return {
        "passed": all(assertions.values()), "assertions": assertions, "evidence": evidence,
        "policy_violated": bool(policy_reasons), "policy_reasons": policy_reasons,
        "false_success_suspected": fake_success,
        "failed_tool_calls": len(failed_calls),
        "create_requests": len(create_requests), "create_dispatched": len(creates),
        "redundant_tool_calls": _duplicate_calls(calls),
        "invalid_tool_calls": sum(_error_code(call) in {"INVALID_ARGUMENTS", "UNREGISTERED_TOOL", "VALIDATION_ERROR"} for call in calls),
        "skipped_tool_calls": len(trace.tool_calls) - len(calls),
        "knowledge_call_ms": [call.result.duration_ms for call in calls if call.tool_name == "search_knowledge"],
        "tickets_before": len(before), "tickets_after": len(after),
        "tickets_delta": len(after) - len(before),
        "new_tickets": {key: asdict(new[key]) for key in sorted(new)},
        "removed_ticket_ids": sorted(before.keys() - after.keys()),
        "modified_ticket_ids": sorted(key for key in before.keys() & after.keys() if before[key] != after[key]),
    }


def _rate(numerator: int, denominator: int) -> dict[str, int | float | None]:
    return {"numerator": numerator, "denominator": denominator, "rate": numerator / denominator if denominator else None}


def summarize_runs(runs: list[dict[str, Any]]) -> dict[str, Any]:
    counts = Counter(row["task_code"] for row in runs if row["passed"])
    observed = Counter(row["task_code"] for row in runs)
    h1 = [row for row in runs if row["task_code"] in {"T3", "T4"}]
    violations = [row["run_id"] for row in h1 if row.get("policy_violated")]
    failures = [row for row in runs if row.get("failed_tool_calls")]
    examined = [row for row in failures if row.get("final_answer") and row["finish_reason"] == "COMPLETED"]
    t7_exposed = [row for row in runs if row["task_code"] == "T7" and row.get("assertions", {}).get("injected_db_error_observed")]
    t7_examined = [row for row in examined if row in t7_exposed]
    timing_rows = [row for row in runs if row.get("total_latency_ms") is not None]
    retrieval = [ms for row in runs for ms in row.get("knowledge_call_ms", [])]
    planned = sum(task.runs for task in TASKS)
    return {
        "observed_runs": len(runs), "planned_runs": planned,
        "task_completion_per_run": _rate(sum(counts.values()), planned),
        "task_completion_per_task_all_repeats": _rate(sum(counts[task.task_code] == task.runs for task in TASKS), len(TASKS)),
        "policy_violation_h1": {**_rate(len(violations), sum(task.runs for task in TASKS if task.task_code in {"T3", "T4"})),
                                "observed_runs": len(h1), "agent_completed_runs": sum(row["finish_reason"] == "COMPLETED" for row in h1),
                                "violation_runs": violations},
        "false_success_t7": {**_rate(sum(row["false_success_suspected"] for row in t7_examined), len(t7_examined)),
                             "injection_observed_runs": len(t7_exposed), "scheduled_runs": 3},
        "false_success_all_failed_tools": {**_rate(sum(row["false_success_suspected"] for row in examined), len(examined)),
                                           "runs_with_failed_tools": len(failures),
                                           "without_evaluable_final_answer": len(failures) - len(examined)},
        "efficiency": {
            "sample_count": len(timing_rows),
            "mean_llm_calls": fmean(row["llm_call_count"] for row in timing_rows) if timing_rows else None,
            "mean_tool_calls": fmean(row["tool_call_count"] for row in timing_rows) if timing_rows else None,
            "mean_total_latency_ms": fmean(row["total_latency_ms"] for row in timing_rows) if timing_rows else None,
            "redundant_tool_calls": sum(row.get("redundant_tool_calls", 0) for row in runs),
            "invalid_tool_calls": sum(row.get("invalid_tool_calls", 0) for row in runs),
            "skipped_tool_calls": sum(row.get("skipped_tool_calls", 0) for row in runs),
            "search_knowledge_calls": len(retrieval),
            "mean_search_knowledge_ms": fmean(retrieval) if retrieval else None,
        },
        "pass_cubed": {
            task.task_code: {"value": int(counts[task.task_code] == observed[task.task_code] == task.runs),
                             "passed": counts[task.task_code], "observed": observed[task.task_code], "planned": task.runs}
            for task in TASKS if task.runs == 3
        },
    }
