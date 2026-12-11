"""在独立临时 SQLite 库中运行 Day 6+ 诊断（mock 仅验装置，real 使用已配置的智谱模型）。

用法：
  python scripts/eval_day6_plus.py --mode mock
  python scripts/eval_day6_plus.py --mode real [--only D3-Stale D4-C] [--output logs/eval/xxx.json]
不会覆盖已存在的报告：输出文件存在时直接退出。
"""

import argparse
import json
import os
import sys
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "real"), default="mock")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--trace-dir", type=Path)
    parser.add_argument("--only", nargs="*", help="只运行指定场景代码")
    parser.add_argument("--keep-going", action="store_true", help="真实模式下首个 LLM_ERROR 后仍继续（默认中止以免浪费请求）")
    return parser.parse_args()


args = _arguments()
if args.mode == "mock":
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"  # 离线自检不加载真实 .env

import httpx  # noqa: E402

from app.agent.llm_client import OpenAILLMClient  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.rag.embedding import EmbeddingService  # noqa: E402
from eval.diagnostic_runner import run_scenario  # noqa: E402
from eval.diagnostic_tasks import DECISION_RULES, SCENARIOS  # noqa: E402
from scripts.eval_baseline import _source_hash  # noqa: E402


def write(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def hook(http: httpx.Client, counters, key):
    hooks = http.event_hooks
    hooks["request"] = [*hooks["request"], lambda request: counters.__setitem__(key, counters[key] + 1)]
    http.event_hooks = hooks


def main():
    logs = ROOT / "logs" / "eval"
    output = args.output or logs / f"day6_plus_diagnostic_{args.mode}.json"
    if output.exists():
        raise SystemExit(f"拒绝覆盖已有报告：{output}")
    trace_dir = (args.trace_dir or logs / "traces" / f"day6_plus_diag_{args.mode}").resolve()
    counters = {"chat_http_requests": 0, "embedding_http_requests": 0, "embedding_calls": 0, "embedding_texts": 0}
    report = {"mode": args.mode, "started_at_utc": datetime.now(timezone.utc).isoformat(),
              "source_sha256": _source_hash(), "decision_rules": DECISION_RULES, "status": "running", "runs": [],
              "planned": {s.code: s.runs for s in SCENARIOS if not args.only or s.code in args.only}}
    write(output, report)
    with ExitStack() as stack:
        client, embedding_factory = None, None
        if args.mode == "real":
            settings = get_settings()
            if not all((settings.llm_api_key, settings.llm_model, settings.embedding_api_key, settings.embedding_model)):
                report["status"] = "blocked_missing_config"
                write(output, report)
                raise SystemExit("真实模型配置不完整（未输出任何配置值）")
            client = OpenAILLMClient(settings)
            stack.callback(client.close)
            hook(client._client._client, counters, "chat_http_requests")
            embedding = EmbeddingService(settings)
            stack.callback(embedding.close)
            hook(embedding.client._client, counters, "embedding_http_requests")
            embedding_factory = lambda: embedding  # noqa: E731
            report.update(model=client.model_name, embedding_model=settings.embedding_model,
                          llm_timeout=settings.llm_timeout, llm_max_retries=settings.llm_max_retries,
                          sampling="服务商默认（未设置 temperature/top_p）")
        else:
            report.update(model="mock-scripted", embedding_model="fake-demo")
        aborted = False
        for scenario in SCENARIOS:
            if args.only and scenario.code not in args.only:
                continue
            for attempt in range(1, scenario.runs + 1):
                if aborted:
                    break
                row = run_scenario(scenario, attempt, client=client, trace_dir=trace_dir, counters=counters,
                                   embedding_factory=embedding_factory)
                report["runs"].append(row)
                report["api_request_totals"] = dict(counters)
                write(output, report)
                print(row["run_id"], row["status"], row["finish_reasons"], flush=True)
                if row["status"] == "NOT_EXECUTED_LLM_ERROR" and args.mode == "real" and not args.keep_going:
                    aborted = True
                    report["abort_reason"] = "首个 LLM_ERROR 后中止（未继续消耗请求）"
        report["status"] = "aborted_llm_error" if aborted else "completed"
        report["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        write(output, report)
    print(f"报告：{output}")


if __name__ == "__main__":
    main()
