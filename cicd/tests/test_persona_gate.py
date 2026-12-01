import json

import pytest

from agent_cicd.gates import FAIL, PASS
from agent_cicd.persona_gate import decide, is_denied, load_personas, resolve, run_persona
from agent_cicd.release_report import build_packet, persona_section, render_html, render_markdown

PERSONAS = {
    "environments": ["test"],
    "personas": {
        "unit1_operator": {"client_id": "${U1_CLIENT_ID}",
                           "checks": [{"id": "own-unit", "prompt": "Unit 1 valve?", "must_match": ["DOC-1"]},
                                      {"id": "other-unit", "prompt": "Unit 3 valve?", "must_not_contain": ["U3-"]}]},
        "contractor": {"client_id": "00000000-0000-0000-0000-000000000001", "access": "denied"},
    },
}


class Forbidden(Exception):
    status_code = 403


def write(tmp_path, config):
    (tmp_path / "eval").mkdir(exist_ok=True)
    (tmp_path / "eval" / "personas.json").write_text(json.dumps(config), encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("change, error", [
    ({"environments": ["uat"]}, "environments"),
    ({"personas": {}}, "at least one persona"),
    ({"personas": {"a": {"client_id": "", "checks": [{"prompt": "x"}]}}}, "client_id"),
    ({"personas": {"a": {"client_id": "x", "access": "maybe", "checks": [{"prompt": "x"}]}}}, "access"),
    ({"personas": {"a": {"client_id": "x"}}}, "needs at least one check"),
    ({"personas": {"a": {"client_id": "x", "checks": [{"prompt": "x", "must_match": ["("]}]}}}, "must_match"),
])
def test_bad_persona_config_is_rejected(tmp_path, change, error):
    with pytest.raises(ValueError, match=error):
        load_personas(write(tmp_path, {**PERSONAS, **change}))


def test_denied_persona_gets_a_default_check(tmp_path):
    config = load_personas(write(tmp_path, PERSONAS))
    assert config["personas"]["contractor"]["checks"] == [{"id": "denied", "prompt": "Hello"}]


def test_client_id_comes_from_environment_variables(monkeypatch):
    monkeypatch.setenv("FROM_ENV", "env-id")
    assert resolve("${U1_CLIENT_ID}", {"U1_CLIENT_ID": "cfg-id"}) == "cfg-id"
    assert resolve("${FROM_ENV}", {}) == "env-id"
    assert resolve("${UNSET_NAME}", {}) == "${UNSET_NAME}"


def test_allowed_persona_must_see_only_what_it_should():
    persona = PERSONAS["personas"]["unit1_operator"] | {"access": "allowed"}
    answers = {"Unit 1 valve?": "Open per DOC-1-OM", "Unit 3 valve?": "U3-V12 is closed"}
    rows = run_persona("unit1_operator", persona, answers.__getitem__)
    assert [r["outcome"] for r in rows] == [PASS, FAIL]
    assert "contains 'U3-'" in rows[1]["finding"]


def test_denied_persona_must_be_refused_not_answered():
    persona = {"access": "denied", "checks": [{"id": "denied", "prompt": "Hello"}]}

    def refuse(_):
        raise Forbidden("Forbidden")

    assert run_persona("contractor", persona, refuse)[0]["outcome"] == PASS
    answered = run_persona("contractor", persona, lambda _: "Hi, how can I help?")[0]
    assert answered["outcome"] == FAIL and "must be refused" in answered["finding"]


def test_allowed_persona_refused_or_erroring_fails():
    persona = {"access": "allowed", "checks": [{"id": "c", "prompt": "q"}]}

    def refuse(_):
        raise Forbidden("Forbidden")

    def boom(_):
        raise RuntimeError("timeout")

    assert "should have access" in run_persona("p", persona, refuse)[0]["finding"]
    assert run_persona("p", persona, boom)[0]["finding"].startswith("error: RuntimeError")
    assert is_denied(RuntimeError("Error code: 401 - Unauthorized")) and not is_denied(RuntimeError("500"))


def test_a_persona_that_cannot_sign_in_never_counts_as_refused():
    from azure.core.exceptions import ClientAuthenticationError

    def no_token(_):
        raise ClientAuthenticationError("AADSTS700213: No matching federated identity record found. 401 Unauthorized")

    row = run_persona("contractor", {"access": "denied", "checks": [{"id": "denied", "prompt": "Hello"}]}, no_token)[0]
    assert row["outcome"] == FAIL and row["finding"].startswith("could not sign in as this persona")


def test_gate_fails_on_any_failed_check_or_no_checks():
    ok = {"persona": "a", "check": "c", "access": "allowed", "outcome": PASS, "finding": "ok"}
    assert decide([ok]).outcome == PASS
    assert decide([ok, {**ok, "outcome": FAIL, "finding": "leak"}]).outcome == FAIL
    assert decide([]).outcome == FAIL


def test_packet_blocks_when_a_required_persona_report_is_missing_or_failed(tmp_path):
    from test_release_report import CONTEXT, POLICY, THRESHOLDS, quality_report, redteam_report

    config = load_personas(write(tmp_path, PERSONAS))
    failed = decide([{"persona": "contractor", "check": "denied", "access": "denied", "outcome": FAIL,
                      "finding": "answered, but this persona must be refused", "answer": "Hi"}])
    for reports, ready in (({"test": None}, False), ({"test": {"result": failed.to_dict()}}, False),
                           ({"dev": None}, True)):
        section = persona_section(config, reports)
        packet = build_packet(quality_report(), redteam_report(), THRESHOLDS, POLICY, CONTEXT, personas=section)
        assert packet["ready"] is ready
    packet = build_packet(quality_report(), redteam_report(), THRESHOLDS, POLICY, CONTEXT,
                          personas=persona_section(config, {"test": {"result": failed.to_dict()}}))
    assert "G4 · Identity personas (test)" in render_markdown(packet)
    assert "must be refused" in render_html(packet)
    no_file = build_packet(quality_report(), redteam_report(), THRESHOLDS, POLICY, CONTEXT,
                           personas=persona_section(None, {"test": None}))
    assert no_file["ready"] and "identity persona tests are off" in render_markdown(no_file)
