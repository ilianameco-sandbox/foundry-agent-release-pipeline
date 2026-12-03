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


def test_hosted_agent_is_skipped_without_calling_foundry(tmp_path, monkeypatch, capsys):
    agent_dir = write(tmp_path, CONFIG)
    (agent_dir / "agent.json").write_text(json.dumps({"kind": "hosted"}), encoding="utf-8")

    def no_foundry(*args, **kwargs):
        raise AssertionError("Foundry must not be called for a hosted agent")

    monkeypatch.setattr(monitor, "render_agent", no_foundry)
    monkeypatch.setattr(monitor, "project_client", no_foundry)
    monkeypatch.setattr(sys, "argv", ["monitor", "--agent-dir", str(agent_dir), "--env", "prod"])
    assert monitor.main() == 0
    assert "prompt agents only" in capsys.readouterr().out
