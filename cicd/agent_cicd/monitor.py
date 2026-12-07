"""Live-traffic evaluation: score the agent's real responses in Foundry, and report on them.

`<agent-dir>/eval/monitoring.json` lists the evaluators and the environments (default prod). After each deploy the
pipeline creates or updates one Foundry evaluation rule per agent, so every version is covered without anyone
setting it up in the portal. Results appear on the agent's Monitor tab; the daily prod check reads them with
`--results` and flags any evaluator whose pass rate drops below `alert_below`.

Two modes, because Foundry scores the two agent kinds differently:
  continuous  (prompt agents, the default for them) scores a share of responses as they complete.
  scheduled   (hosted agents, the only mode for them) scores up to `max_traces` of the agent's traces from
              Application Insights every hour or day. Foundry doesn't run the loop of a hosted agent, so it can't
              hook its responses; it reads the traces the agent sends instead.

The Foundry project's managed identity needs Foundry User; scheduled mode also needs the project connected to
Application Insights and Reader + Privileged Monitoring Data Reader for that identity on it (see cicd/README.md).

Examples:
  python -m agent_cicd.monitor --agent-dir agents/my-agent --env prod
  python -m agent_cicd.monitor --agent-dir agents/my-agent --env prod --results --hours 24
  python -m agent_cicd.monitor --agent-dir agents/my-agent --validate-only
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from .definition import agent_kind, render_agent
from .foundry import add_summary, project_client, set_outputs, to_plain, write_report

ENVIRONMENTS = ("dev", "test", "prod")
MODES = ("continuous", "scheduled")
SCHEDULES = ("hourly", "daily")
# Each scheduled run looks back exactly one interval, so no trace is scored twice.
LOOKBACK_HOURS = {"hourly": 1, "daily": 24}
TRACE_MAPPING = {"query": "{{item.query}}", "response": "{{item.response}}"}
PENDING = ("Creating", "Updating")
# Evaluators that score with a judge model; the safety evaluators use the Foundry service instead.
JUDGE_FREE = {"builtin.violence", "builtin.sexual", "builtin.self_harm", "builtin.hate_unfairness",
              "builtin.protected_material", "builtin.indirect_attack", "builtin.code_vulnerability"}


def load_monitoring(agent_dir: Path, kind: str = "prompt") -> dict[str, Any] | None:
    path = agent_dir / "eval" / "monitoring.json"
    if not path.exists():
        return None
    config = json.loads(path.read_text(encoding="utf-8"))
    problems = []
    environments = config.setdefault("environments", ["prod"])
    if not environments or any(e not in ENVIRONMENTS for e in environments):
        problems.append(f"environments must be a non-empty list of {', '.join(ENVIRONMENTS)}")
    mode = config.setdefault("mode", "continuous" if kind == "prompt" else "scheduled")
    if mode not in MODES:
        problems.append(f"mode must be one of {', '.join(MODES)}")
    elif mode == "continuous" and kind != "prompt":
        problems.append(f"mode 'continuous' works for prompt agents only; Foundry can't hook the responses of a {kind} "
                        "agent, so use 'scheduled' (scores its traces)")
    if mode == "continuous":
        rate = config.setdefault("sampling_rate", 10)
        if not isinstance(rate, (int, float)) or not 0 < rate <= 100:
            problems.append("sampling_rate is the percentage of responses to score: more than 0, at most 100")
        hourly = config.setdefault("max_hourly_runs", 50)
        if not isinstance(hourly, int) or hourly < 1:
            problems.append("max_hourly_runs must be a whole number of at least 1")
    else:
        schedule = config.setdefault("schedule", "daily")
        if schedule not in SCHEDULES:
            problems.append(f"schedule must be one of {', '.join(SCHEDULES)}")
        hour = config.setdefault("hour_utc", 6)
        if not isinstance(hour, int) or not 0 <= hour <= 23:
            problems.append("hour_utc is the hour (UTC, 0-23) a daily schedule runs")
        traces = config.setdefault("max_traces", 100)
        if not isinstance(traces, int) or not 1 <= traces <= 1000:
            problems.append("max_traces is how many traces each scheduled run scores: 1 to 1000")
    evaluators = config.get("evaluators") or {}
    if not evaluators:
        problems.append("evaluators: name at least one evaluator")
    for name, rule in evaluators.items():
        if not re.fullmatch(r"[a-z0-9_]+", name):
            problems.append(f"evaluator name '{name}': use lowercase letters, digits and _")
        if not str(rule.get("evaluator") or "").startswith("builtin."):
            problems.append(f"{name}: 'evaluator' must be a Foundry built-in evaluator such as builtin.task_adherence")
        floor = rule.get("alert_below")
        if floor is not None and not (isinstance(floor, (int, float)) and 0 <= floor <= 1):
            problems.append(f"{name}: alert_below is a pass rate between 0 and 1")
    if problems:
        raise ValueError("eval/monitoring.json: " + "; ".join(problems))
    config.setdefault("enabled", True)
    return config


def criteria_for(config: dict[str, Any], judge_deployment: str) -> list[dict[str, Any]]:
    scheduled = config.get("mode", "continuous") == "scheduled"
    criteria = []
    for name, rule in config["evaluators"].items():
        criterion: dict[str, Any] = {"type": "azure_ai_evaluator", "name": name, "evaluator_name": rule["evaluator"]}
        if rule.get("needs_judge", rule["evaluator"] not in JUDGE_FREE):
            criterion["initialization_parameters"] = {"deployment_name": judge_deployment}
        # Responses carry their own query and answer; traces expose them as item fields.
        mapping = rule.get("data_mapping") or (TRACE_MAPPING if scheduled else None)
        if mapping:
            criterion["data_mapping"] = mapping
        criteria.append(criterion)
    return criteria


def names(agent_name: str, criteria: list[dict[str, Any]], mode: str = "continuous") -> tuple[str, str]:
    """(evaluation name, rule id). The evaluation is per criteria set, so changing evaluators starts a new history."""
    digest = hashlib.sha256(json.dumps(criteria, sort_keys=True).encode()).hexdigest()[:8]
    slug = re.sub(r"[^a-z0-9-]+", "-", agent_name.lower()).strip("-")[:40]
    return f"agent-cicd-{mode}-{slug}-{digest}", f"agent-cicd-{mode}-{slug}"


def schedule_for(config: dict[str, Any]) -> dict[str, Any]:
    if config["schedule"] == "hourly":
        return {"type": "Recurrence", "interval": 1, "schedule": {"type": "Hourly"}}
    return {"type": "Recurrence", "interval": 1, "timeZone": "UTC",
            "schedule": {"type": "Daily", "hours": [config["hour_utc"]]}}


def scheduled_rule_body(agent_name: str, eval_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """REST body of a scheduled trace-evaluation rule (azure-ai-projects 2.3.0 has no model for it)."""
    return {
        "displayName": f"Scheduled evaluation: {agent_name}",
        "description": "Managed by the agent release pipeline (eval/monitoring.json); edit there, not in the portal.",
        "action": {"type": "traceEvaluation", "evalId": eval_id,
                   "source": {"type": "azure_ai_traces", "agent_name": agent_name,
                              "lookback_hours": LOOKBACK_HOURS[config["schedule"]],
                              "max_traces": config["max_traces"]}},
        "eventType": "timerTrigger",
        "schedule": schedule_for(config),
        "enabled": bool(config["enabled"]),
    }


def _find_eval(openai_client: Any, name: str) -> Any | None:
    return next((e for e in openai_client.evals.list(limit=100) if e.name == name), None)


def ensure_rule(client: Any, openai_client: Any, agent_name: str, config: dict[str, Any],
                judge_deployment: str) -> dict[str, Any]:
    mode = config.get("mode", "continuous")
    criteria = criteria_for(config, judge_deployment)
    eval_name, rule_id = names(agent_name, criteria, mode)
    evaluation = _find_eval(openai_client, eval_name) or openai_client.evals.create(
        name=eval_name,
        data_source_config={"type": "azure_ai_source", "scenario": "responses" if mode == "continuous" else "traces"},
        testing_criteria=criteria,
        metadata={"agent_name": agent_name, "created_by": "agent-cicd"},
    )
    result = {"mode": mode, "eval_id": evaluation.id, "eval_name": eval_name, "rule_id": rule_id,
              "enabled": bool(config["enabled"]), "evaluators": list(config["evaluators"])}
    if mode == "scheduled":
        _put_scheduled_rule(client, rule_id, scheduled_rule_body(agent_name, evaluation.id, config))
        return {**result, "schedule": config["schedule"], "max_traces": config["max_traces"]}

    from azure.ai.projects.models import (ContinuousEvaluationRuleAction, EvaluationRule, EvaluationRuleEventType,
                                          EvaluationRuleFilter)

    client.evaluation_rules.create_or_update(id=rule_id, evaluation_rule=EvaluationRule(
        display_name=f"Continuous evaluation: {agent_name}",
        description="Managed by the agent release pipeline (eval/monitoring.json); edit there, not in the portal.",
        action=ContinuousEvaluationRuleAction(eval_id=evaluation.id, sampling_rate=float(config["sampling_rate"]),
                                              max_hourly_runs=config["max_hourly_runs"]),
        event_type=EvaluationRuleEventType.RESPONSE_COMPLETED,
        filter=EvaluationRuleFilter(agent_name=agent_name),
        enabled=bool(config["enabled"]),
    ))
    return {**result, "sampling_rate": config["sampling_rate"], "max_hourly_runs": config["max_hourly_runs"]}


def _put_scheduled_rule(client: Any, rule_id: str, body: dict[str, Any], timeout_seconds: float = 300) -> None:
    from azure.core.exceptions import HttpResponseError
    from azure.core.rest import HttpRequest

    def call(method: str, **kwargs: Any) -> dict[str, Any]:
        response = client.send_request(HttpRequest(method, f"/evaluationrules/{rule_id}",
                                                   params={"api-version": "v1"}, **kwargs))
        if response.status_code >= 300:
            raise HttpResponseError(response=response, message=f"{method} evaluation rule {rule_id}: "
                                                               f"{response.status_code} {response.text()[:500]}")
        return response.json()

    rule = call("PUT", json=body)
    # The schedule is provisioned in the background; wait so a failure shows here, not silently later.
    deadline = time.monotonic() + timeout_seconds
    while rule.get("provisioningStatus") in PENDING and time.monotonic() < deadline:
        time.sleep(5)
        rule = call("GET")
    status = rule.get("provisioningStatus")
    if status not in (None, "Succeeded"):
        raise RuntimeError(f"Scheduled evaluation rule {rule_id} provisioning ended as {status}")


def summarize_runs(runs: list[dict[str, Any]], config: dict[str, Any]) -> dict[str, Any]:
    """Pass rate per evaluator across the runs, and the evaluators below their alert_below."""
    totals: dict[str, list[int]] = {name: [0, 0] for name in config["evaluators"]}
    errored = 0
    for run in runs:
        for row in run.get("per_testing_criteria_results") or []:
            name = str(row.get("testing_criteria") or "")
            # Foundry reports criteria as "<name>" or "<name>-<suffix>"; match on the configured name.
            key = next((n for n in totals if name == n or name.startswith(f"{n}-")), None)
            if key is None:
                continue
            totals[key][0] += int(row.get("passed") or 0)
            totals[key][1] += int(row.get("passed") or 0) + int(row.get("failed") or 0)
        errored += int((run.get("result_counts") or {}).get("errored") or 0)
    rows, alerts = [], []
    for name, (passed, scored) in totals.items():
        rate = passed / scored if scored else None
        floor = config["evaluators"][name].get("alert_below")
        low = rate is not None and floor is not None and rate < float(floor)
        rows.append({"evaluator": name, "passed": passed, "scored": scored,
                     "pass_rate": None if rate is None else round(rate, 4), "alert_below": floor, "alert": low})
        if low:
            alerts.append(f"{name}: pass rate {rate:.1%} on live traffic is below {float(floor):.0%}")
    return {"runs": len(runs), "errored": errored, "rows": rows, "alerts": alerts}


def recent_runs(openai_client: Any, eval_id: str, hours: float) -> list[dict[str, Any]]:
    cutoff = time.time() - hours * 3600
    runs = []
    for run in openai_client.evals.runs.list(eval_id=eval_id, limit=100, order="desc"):
        if (run.created_at or 0) < cutoff:
            break
        runs.append(to_plain(run))
    return runs


def render_summary(agent_name: str, env: str, hours: float, summary: dict[str, Any]) -> str:
    lines = [f"## Live traffic ({env}): {agent_name}, last {hours:g} h",
             f"{summary['runs']} continuous evaluation run(s), {summary['errored']} errored item(s)", "",
             "| Evaluator | Passed | Pass rate | Alert below |", "|---|---|---|---|"]
    for row in summary["rows"]:
        rate = "–" if row["pass_rate"] is None else f"{row['pass_rate']:.1%}"
        floor = "–" if row["alert_below"] is None else f"{float(row['alert_below']):.0%}"
        lines.append(f"| {row['evaluator']}{' ⚠️' if row['alert'] else ''} | {row['passed']}/{row['scored']} | "
                     f"{rate} | {floor} |")
    lines += [""] + [f"- ⚠️ {a}" for a in summary["alerts"]]
    if not summary["runs"]:
        lines.append("No scored responses yet: there was no traffic, or the sampling rate skipped all of it.")
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--agent-dir", type=Path, required=True)
    parser.add_argument("--env", default="prod")
    parser.add_argument("--results", action="store_true", help="Summarize recent scores instead of setting up the rule")
    parser.add_argument("--hours", type=float, default=24)
    parser.add_argument("--validate-only", action="store_true", help="Check monitoring.json offline")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    config = load_monitoring(args.agent_dir, agent_kind(args.agent_dir))
    if config is None:
        print("No eval/monitoring.json: live-traffic evaluation is off for this agent")
        return 0
    if args.validate_only:
        print(f"monitoring.json is valid: {', '.join(config['evaluators'])} on {', '.join(config['environments'])}, "
              f"{coverage(config)}")
        return 0
    if args.env not in config["environments"]:
        print(f"Live-traffic evaluation is not configured for {args.env} (monitoring.json environments)")
        return 0

    rendered = render_agent(args.agent_dir, args.env, require_configured=True)
    with project_client(rendered.project_endpoint) as client:
        openai_client = client.get_openai_client()
        if args.results:
            eval_name, _ = names(rendered.agent_name, criteria_for(config, rendered.judge_deployment), config["mode"])
            evaluation = _find_eval(openai_client, eval_name)
            runs = recent_runs(openai_client, evaluation.id, args.hours) if evaluation else []
            summary = summarize_runs(runs, config)
            markdown = render_summary(rendered.agent_name, args.env, args.hours, summary)
            print(markdown)
            add_summary(markdown)
            set_outputs(alerts=str(len(summary["alerts"])))
            write_report(args.report, {"agent_name": rendered.agent_name, "env": args.env, **summary})
            return 1 if summary["alerts"] else 0
        result = ensure_rule(client, openai_client, rendered.agent_name, config, rendered.judge_deployment)
    state = "on" if result["enabled"] else "paused"
    message = (f"{config['mode'].capitalize()} evaluation {state} for {rendered.agent_name} in {args.env}: "
               f"{', '.join(result['evaluators'])}, {coverage(config)} "
               f"(rule {result['rule_id']}, evaluation {result['eval_id']})")
    print(message)
    add_summary(f"{message}\n")
    write_report(args.report, result)
    return 0


def coverage(config: dict[str, Any]) -> str:
    if config["mode"] == "continuous":
        return f"{config['sampling_rate']}% of responses as they complete"
    when = "every hour" if config["schedule"] == "hourly" else f"daily at {config['hour_utc']:02d}:00 UTC"
    return f"up to {config['max_traces']} traces {when}"


if __name__ == "__main__":
    raise SystemExit(main())
