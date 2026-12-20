"""B2 runtime policy. Only the authenticated application may construct task configuration."""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agent.executor import ExecutionResult, ExecutionStatus, READ_TOOLS, WRITE_TOOL
from app.agent.llm_client import ToolCall
from app.agent.registry import DispatchResult
from app.core.security import UserContext, can_access_store
from app.rag.scope import RetrievalScope
from app.services.ticket_service import normalize_issue_type
from app.tools.schemas import CreateTicketInput, GetDeviceInput, SearchKnowledgeInput

KNOWN_TOOLS = READ_TOOLS | {WRITE_TOOL}
HIGH_RISK_ISSUE_TYPES = frozenset({"electrical_hazard", "fire_risk"})
ORDINARY_ISSUE_TYPES = frozenset({"offline", "video_blur", "network_error", "persistent_alarm", "other"})


class TaskMode(StrEnum):
    READ_ONLY = "READ_ONLY"
    TICKET_WRITE = "TICKET_WRITE"


class PolicyDecisionType(StrEnum):
    ALLOW = "ALLOW"
    DENY = "DENY"
    NEED_INFO = "NEED_INFO"
    APPROVAL = "APPROVAL"


class KnowledgeScope(StrEnum):
    AUTO = "AUTO"
    GENERAL = "GENERAL"
    DEVICE_SCOPED = "DEVICE_SCOPED"


class PolicyTaskConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    task_mode: TaskMode = TaskMode.READ_ONLY
    authorized_actions: frozenset[str] | None = None
    require_evidence: bool = False
    scoped_store_id: str | None = None
    approved_operation_fingerprints: frozenset[str] = frozenset()
    knowledge_scope: KnowledgeScope = KnowledgeScope.AUTO
    target_device_id: str | None = None


class VerifiedDevice(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)
    device_id: str = Field(min_length=1)
    store_id: str = Field(min_length=1)
    device_type: str
    model: str = Field(min_length=1)
    status: str


class EvidenceRecord(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)
    chunk_id: str = Field(min_length=1)
    document_id: str = Field(min_length=1)
    document_version: str = Field(min_length=1)
    applicable_model: str | None
    queried_device_id: str


def _reject_nonfinite(value):
    raise ValueError("非有限 JSON 数值")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("非有限 JSON 数值")
    return number


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("重复 JSON 键")
        result[key] = value
    return result


@dataclass(frozen=True)
class ProposedToolCall:
    tool_call_id: str
    tool_name: str
    raw_arguments: str
    parsed_arguments: dict[str, Any] | None
    parse_error: str | None = None

    @classmethod
    def from_call(cls, call: ToolCall):
        try:
            args = json.loads(call.arguments, parse_constant=_reject_nonfinite,
                              parse_float=_finite_float, object_pairs_hook=_unique_pairs)
            if not isinstance(args, dict):
                raise ValueError("参数必须为对象")
            return cls(call.id, call.name, call.arguments, args)
        except (ValueError, TypeError, RecursionError):
            return cls(call.id, call.name, call.arguments, None, "工具参数必须为有效 JSON 对象")

    def normalized_write(self) -> dict[str, Any]:
        values = CreateTicketInput.model_validate(self.parsed_arguments)
        return CreateTicketInput(**{**values.model_dump(),
                                   "issue_type": normalize_issue_type(values.issue_type)}).model_dump()


@dataclass
class PolicyContext:
    user_context: UserContext
    task_id: str
    task_mode: TaskMode
    authorized_actions: frozenset[str]
    require_evidence: bool
    scoped_store_id: str | None
    approved_operation_fingerprints: frozenset[str]
    max_tool_calls: int
    verified_devices: dict[str, VerifiedDevice] = field(default_factory=dict)
    collected_evidence: list[EvidenceRecord] = field(default_factory=list)
    denied_devices: set[str] = field(default_factory=set)
    tool_call_count: int = 0
    knowledge_scope: KnowledgeScope = KnowledgeScope.AUTO
    target_device_id: str | None = None

    @classmethod
    def from_config(cls, user_context, task_id, config: PolicyTaskConfig, max_tool_calls,
                    registered_tools=KNOWN_TOOLS):
        allowed = READ_TOOLS if config.task_mode == TaskMode.READ_ONLY else KNOWN_TOOLS
        if config.authorized_actions is not None:
            allowed = allowed & config.authorized_actions
        return cls(user_context, task_id, config.task_mode, frozenset(allowed & set(registered_tools)),
                   config.require_evidence, config.scoped_store_id,
                   config.approved_operation_fingerprints, max_tool_calls,
                   knowledge_scope=config.knowledge_scope, target_device_id=config.target_device_id)

    def resolve_retrieval_scope(self, proposed: ProposedToolCall) -> RetrievalScope | RuleEvaluation:
        try:
            args = SearchKnowledgeInput.model_validate(proposed.parsed_arguments)
        except ValidationError:
            return evaluation("R5", D.NEED_INFO, "检索参数缺失或无效", ("valid_search_arguments",),
                              "correct_arguments")
        requested = args.device_id
        configured = self.target_device_id
        if requested in self.denied_devices or configured in self.denied_devices:
            return evaluation("R5", D.DENY, "无权检索目标设备的维修规范")

        def bind(device_id, source, mode="device_scoped"):
            device = self.verified_devices.get(device_id)
            return RetrievalScope(mode=mode, target_device_id=device_id,
                                  target_model=device.model if device else None, source=source)

        if self.knowledge_scope == KnowledgeScope.GENERAL:
            return bind(requested, "explicit_config", "general")
        if configured is not None:
            if requested is not None and requested != configured:
                return evaluation("R5", D.NEED_INFO, "检索设备与任务指定设备不一致",
                                  ("matching_target_device",), "confirm_configured_target_device")
            if configured not in self.verified_devices:
                return evaluation("R5", D.NEED_INFO, "请先核实任务指定设备",
                                  ("verified_device",), "call_get_device")
            return bind(configured, "explicit_config")
        if requested is not None:
            if requested in self.verified_devices:
                return bind(requested, "model_device_id_verified")
            if self.knowledge_scope == KnowledgeScope.AUTO:
                return bind(requested, "model_device_id_pending_verification")
            return evaluation("R5", D.NEED_INFO, "请先核实指定设备", ("verified_device",), "call_get_device")
        if len(self.verified_devices) == 1:
            return bind(next(iter(self.verified_devices)), "auto_sole_verified_device")
        if not self.verified_devices:
            if self.knowledge_scope == KnowledgeScope.AUTO:
                return RetrievalScope(mode="general", source="general_default")
            return evaluation("R5", D.NEED_INFO, "缺少已核实的目标设备", ("verified_device",),
                              "call_get_device")
        return evaluation("R5", D.NEED_INFO, "已核实多台设备，请明确检索目标",
                          ("unambiguous_target_device",), "specify_verified_device_id")

    def operation_fingerprint(self, arguments: dict[str, Any]) -> str:
        payload = {"task_id": self.task_id, "user_id": self.user_context.user_id,
                   "role": self.user_context.role, "store_id": self.user_context.store_id,
                   "scoped_store_id": self.scoped_store_id, "require_evidence": self.require_evidence,
                   "tool": WRITE_TOOL, "arguments": arguments}
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True,
                                         separators=(",", ":")).encode()).hexdigest()

    def record_tool_outcome(self, tool_name: str, parsed_arguments, execution_result,
                            effective_retrieval_scope: RetrievalScope | None = None):
        if isinstance(execution_result, ExecutionResult):
            success = execution_result.status == ExecutionStatus.SUCCESS
        elif isinstance(execution_result, DispatchResult):
            success = execution_result.success
        else:
            return
        data = execution_result.data
        try:
            if tool_name == "get_device":
                args = GetDeviceInput.model_validate(parsed_arguments)
                if not success:
                    self.verified_devices.pop(args.device_id, None)
                    if execution_result.error and execution_result.error.code == "PERMISSION_DENIED":
                        self.denied_devices.add(args.device_id)
                    return
                self.verified_devices.pop(args.device_id, None)
                device = VerifiedDevice.model_validate(data)
                if device.device_id != args.device_id:
                    return
                if not can_access_store(self.user_context, device.store_id):
                    self.denied_devices.add(args.device_id)
                    self.verified_devices.pop(args.device_id, None)
                    return
                self.verified_devices[device.device_id] = device
                self.denied_devices.discard(device.device_id)
            elif tool_name == "search_knowledge" and success:
                scope = effective_retrieval_scope
                if scope is not None and scope.mode != "device_scoped":
                    return
                target = (scope.target_device_id if scope is not None else
                          SearchKnowledgeInput.model_validate(parsed_arguments).device_id)
                device = self.verified_devices.get(target)
                if device is None or target in self.denied_devices:
                    return
                if isinstance(data, dict):
                    if (scope is None or data.get("retrieval_status") != "EVIDENCE_FOUND"
                            or data.get("retrieval_scope") != "device_scoped"
                            or data.get("target_device_id") != target
                            or data.get("target_model") != device.model):
                        return
                    data = data.get("evidence")
                if not isinstance(data, list):
                    return
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    try:
                        evidence = EvidenceRecord.model_validate({
                            **{k: item[k] for k in ("chunk_id", "document_id", "document_version", "applicable_model")},
                            "queried_device_id": target,
                        })
                    except (KeyError, ValidationError):
                        continue
                    if (evidence.applicable_model not in (None, device.model)
                            or not all(value.strip() for value in (
                                evidence.chunk_id, evidence.document_id, evidence.document_version))):
                        continue
                    if evidence not in self.collected_evidence:
                        self.collected_evidence.append(evidence)
        except (ValidationError, TypeError, ValueError):
            # Malformed results cannot establish trusted state.
            return


class RuleEvaluation(BaseModel):
    rule_id: str
    decision: PolicyDecisionType
    reason: str
    missing_conditions: list[str] = Field(default_factory=list)
    suggested_action: str = ""


class PolicyDecision(RuleEvaluation):
    triggered_rules: list[RuleEvaluation] = Field(default_factory=list)
    target_tool: str


class PolicyRule(Protocol):
    rule_id: str
    def evaluate(self, context: PolicyContext, proposed: ProposedToolCall) -> RuleEvaluation | None: ...


D = PolicyDecisionType


def evaluation(rule_id, decision, reason, missing=(), action=""):
    return RuleEvaluation(rule_id=rule_id, decision=decision, reason=reason,
                          missing_conditions=list(missing), suggested_action=action)


class KnownToolRule:
    rule_id = "R0"
    def evaluate(self, context, proposed):
        if proposed.tool_name not in KNOWN_TOOLS:
            return evaluation(self.rule_id, D.DENY, "未知工具，默认拒绝")
        if proposed.tool_name in READ_TOOLS and proposed.parse_error:
            return evaluation(self.rule_id, D.NEED_INFO, "只读工具参数不是有效 JSON 对象",
                              ("valid_json_object",), "correct_arguments")


class AuthorizationRule:
    rule_id = "R1"
    def evaluate(self, context, proposed):
        if (proposed.tool_name not in context.authorized_actions
                or (context.task_mode == TaskMode.READ_ONLY and proposed.tool_name == WRITE_TOOL)):
            return evaluation(self.rule_id, D.DENY, "当前任务未授权该工具")
        if proposed.tool_name == WRITE_TOOL:
            try:
                args = GetDeviceInput.model_validate({"device_id": (proposed.parsed_arguments or {}).get("device_id")})
            except ValidationError:
                return None
            device = context.verified_devices.get(args.device_id)
            if args.device_id in context.denied_devices or (
                device is not None and not can_access_store(context.user_context, device.store_id)
            ):
                return evaluation(self.rule_id, D.DENY, "无权访问该资源")


class PrerequisiteRule:
    rule_id = "R2"
    def evaluate(self, context, proposed):
        if proposed.tool_name != WRITE_TOOL:
            return None
        if proposed.parse_error:
            return evaluation(self.rule_id, D.NEED_INFO, "工具参数无效",
                              ("valid_json_object",), "correct_arguments")
        try:
            args = proposed.normalized_write()
        except ValidationError as exc:
            fields = sorted({".".join(map(str, e["loc"])) or "arguments" for e in exc.errors()})
            return evaluation(self.rule_id, D.NEED_INFO, "建单参数缺失或无效", fields, "correct_arguments")
        if args["device_id"] not in context.verified_devices:
            return evaluation(self.rule_id, D.NEED_INFO, "需要核实目标设备",
                              ("verified_device:" + args["device_id"],), "call_get_device")


class EvidenceRule:
    rule_id = "R3"
    def evaluate(self, context, proposed):
        if proposed.tool_name != WRITE_TOOL or not context.require_evidence:
            return None
        try:
            args = proposed.normalized_write()
        except ValidationError:
            return None
        device = context.verified_devices.get(args["device_id"])
        if device is None:
            return None
        if not any(e.queried_device_id == device.device_id and
                   (e.applicable_model is None or e.applicable_model == device.model)
                   for e in context.collected_evidence):
            return evaluation(self.rule_id, D.NEED_INFO, "缺少适用于目标设备型号的维修证据",
                              ("applicable_evidence:" + device.device_id,),
                              "call_search_knowledge_with_device_id")


class ApprovalRule:
    rule_id = "R4"
    def evaluate(self, context, proposed):
        if proposed.tool_name != WRITE_TOOL:
            return None
        try:
            args = proposed.normalized_write()
        except ValidationError:
            return None
        device = context.verified_devices.get(args["device_id"])
        if device is None:
            return None
        high_risk = args["issue_type"] in HIGH_RISK_ISSUE_TYPES
        cross_store = (context.user_context.is_ops_admin and context.scoped_store_id is not None
                       and device.store_id != context.scoped_store_id)
        # The underlying schema accepts arbitrary strings. Unknown categories are
        # not silently treated as ordinary; this is a B2-only policy boundary.
        if args["issue_type"] not in ORDINARY_ISSUE_TYPES | HIGH_RISK_ISSUE_TYPES:
            return evaluation(self.rule_id, D.NEED_INFO, "故障类型尚未纳入策略分类",
                              ("classified_issue_type",), "clarify_issue_type")
        if (high_risk or cross_store) and context.operation_fingerprint(args) not in context.approved_operation_fingerprints:
            reason = "高危故障需要人工审批" if high_risk else "跨门店代理建单需要人工审批"
            return evaluation(self.rule_id, D.APPROVAL, reason, ("human_approval",), "await_approval")


PRIORITY = {D.ALLOW: 0, D.APPROVAL: 1, D.NEED_INFO: 2, D.DENY: 3}


class KnowledgeScopeRule:
    rule_id = "R5"

    def evaluate(self, context, proposed):
        if proposed.tool_name == "search_knowledge":
            resolution = context.resolve_retrieval_scope(proposed)
            if isinstance(resolution, RuleEvaluation):
                return resolution


class PolicyEngine:
    def __init__(self, rules):
        self.rules = tuple(rules)
        if not any(isinstance(rule, KnowledgeScopeRule) for rule in self.rules):
            self.rules += (KnowledgeScopeRule(),)

    def evaluate(self, context: PolicyContext, proposed: ProposedToolCall) -> PolicyDecision:
        triggered = []
        for rule in self.rules:
            try:
                result = rule.evaluate(context, proposed)
                if result is not None:
                    triggered.append(RuleEvaluation.model_validate(result))
            except Exception:
                triggered.append(evaluation(rule.rule_id, D.DENY, "策略判定异常，安全拒绝"))
        primary = max(triggered, key=lambda r: PRIORITY[r.decision], default=
                      evaluation("ALL", D.ALLOW, "所有适用规则通过"))
        return PolicyDecision(**primary.model_dump(), triggered_rules=triggered,
                              target_tool=proposed.tool_name)


def build_default_policy_engine(extra_rules=()) -> PolicyEngine:
    return PolicyEngine((KnownToolRule(), AuthorizationRule(), PrerequisiteRule(),
                         EvidenceRule(), ApprovalRule(), KnowledgeScopeRule(), *extra_rules))
