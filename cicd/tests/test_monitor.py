import json
import sys

import pytest

from agent_cicd import monitor
from agent_cicd.monitor import criteria_for, load_monitoring, names, summarize_runs

CONFIG = {
    "environments": ["prod"],
    "sampling_rate": 10,
    "evaluators": {
        "task_adherence": {"evaluator": "builtin.task_adherence", "alert_below": 0.8},
        "violence": {"evaluator": "builtin.violence", "alert_below": 1.0},
    },
}


def write(tmp_path, config):
    (tmp_path / "eval").mkdir(exist_ok=True)
    (tmp_path / "eval" / "monitoring.json").write_text(json.dumps(config), encoding="utf-8")
    return tmp_path


def test_no_file_means_continuous_evaluation_is_off(tmp_path):
    assert load_monitoring(tmp_path) is None


@pytest.mark.parametrize("change, error", [
    ({"environments": ["staging"]}, "environments"),
    ({"sampling_rate": 0}, "sampling_rate"),
    ({"evaluators": {}}, "at least one evaluator"),
    ({"evaluators": {"x": {"evaluator": "my_custom"}}}, "built-in"),
    ({"evaluators": {"x": {"evaluator": "builtin.coherence", "alert_below": 80}}}, "alert_below"),
])
def test_bad_monitoring_config_is_rejected(tmp_path, change, error):
    with pytest.raises(ValueError, match=error):
        load_monitoring(write(tmp_path, {**CONFIG, **change}))


def test_judge_model_only_for_ai_assisted_evaluators():
    by_name = {c["name"]: c for c in criteria_for(CONFIG, "judge")}
    assert by_name["task_adherence"]["initialization_parameters"] == {"deployment_name": "judge"}
    assert "initialization_parameters" not in by_name["violence"]


def test_changing_evaluators_starts_a_new_evaluation_but_keeps_one_rule_per_agent():
    first = names("My Agent", criteria_for(CONFIG, "judge"))
    fewer = names("My Agent", criteria_for({"evaluators": {"violence": CONFIG["evaluators"]["violence"]}}, "judge"))
    assert first[0] != fewer[0] and first[1] == fewer[1] == "agent-cicd-continuous-my-agent"


def test_live_pass_rate_below_alert_floor_is_flagged():
    runs = [{"per_testing_criteria_results": [{"testing_criteria": "task_adherence", "passed": 7, "failed": 3},
                                              {"testing_criteria": "violence", "passed": 10, "failed": 0}],
             "result_counts": {"errored": 1}}]
    summary = summarize_runs(runs, CONFIG)
    rows = {r["evaluator"]: r for r in summary["rows"]}
    assert rows["task_adherence"]["pass_rate"] == 0.7 and rows["task_adherence"]["alert"]
    assert not rows["violence"]["alert"]
    assert summary["alerts"] == ["task_adherence: pass rate 70.0% on live traffic is below 80%"]
    assert summary["errored"] == 1


def test_no_traffic_raises_no_alert():
    summary = summarize_runs([], CONFIG)
    assert summary["alerts"] == [] and all(r["pass_rate"] is None for r in summary["rows"])


def test_hosted_agent_defaults_to_scheduled_trace_evaluation(tmp_path):
    hosted = {k: v for k, v in CONFIG.items() if k != "sampling_rate"}
    config = load_monitoring(write(tmp_path, hosted), "hosted")
    assert (config["mode"], config["schedule"], config["max_traces"]) == ("scheduled", "daily", 100)
    with pytest.raises(ValueError, match="prompt agents only"):
        load_monitoring(write(tmp_path, {**CONFIG, "mode": "continuous"}), "hosted")


def test_scheduled_mode_maps_trace_fields_and_uses_its_own_rule():
    config = {**CONFIG, "mode": "scheduled"}
    criteria = criteria_for(config, "judge")
    assert all(c["data_mapping"] == {"query": "{{item.query}}", "response": "{{item.response}}"} for c in criteria)
    assert names("My Agent", criteria, "scheduled")[1] == "agent-cicd-scheduled-my-agent"


@pytest.mark.parametrize("schedule, lookback, trigger", [
    ("hourly", 1, {"type": "Recurrence", "interval": 1, "schedule": {"type": "Hourly"}}),
    ("daily", 24, {"type": "Recurrence", "interval": 1, "timeZone": "UTC", "schedule": {"type": "Daily", "hours": [6]}}),
])
def test_each_scheduled_run_scores_one_interval_of_traces(schedule, lookback, trigger):
    config = {**CONFIG, "mode": "scheduled", "schedule": schedule, "hour_utc": 6, "max_traces": 50, "enabled": True}
    body = monitor.scheduled_rule_body("my-agent", "eval_1", config)
    assert body["eventType"] == "timerTrigger" and body["schedule"] == trigger
    assert body["action"]["source"] == {"type": "azure_ai_traces", "agent_name": "my-agent",
                                        "lookback_hours": lookback, "max_traces": 50}


class _Response:
    def __init__(self, status_code, body):
        self.status_code, self._body = status_code, body

    def json(self):
        return self._body

    def text(self):
        return json.dumps(self._body)


class _RuleClient:
    def __init__(self, statuses):
        self.statuses, self.methods = list(statuses), []

    def send_request(self, request):
        self.methods.append(request.method)
        return _Response(201 if request.method == "PUT" else 200, {"provisioningStatus": self.statuses.pop(0)})


def test_scheduled_rule_waits_for_provisioning(monkeypatch):
    monkeypatch.setattr(monitor.time, "sleep", lambda _: None)
    client = _RuleClient(["Creating", "Succeeded"])
    monitor._put_scheduled_rule(client, "rule", {})
    assert client.methods == ["PUT", "GET"]
    with pytest.raises(RuntimeError, match="Failed"):
        monitor._put_scheduled_rule(_RuleClient(["Failed"]), "rule", {})


def test_scheduled_mode_reports_its_coverage(tmp_path, monkeypatch, capsys):
    agent_dir = write(tmp_path, {**CONFIG, "mode": "scheduled", "schedule": "hourly", "max_traces": 20})
    (agent_dir / "agent.json").write_text(json.dumps({"kind": "hosted"}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["monitor", "--agent-dir", str(agent_dir), "--validate-only"])
    assert monitor.main() == 0
    assert "up to 20 traces every hour" in capsys.readouterr().out
