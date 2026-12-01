"""Identity persona tests: call the deployed agent as different people and check who can see what.

`<agent-dir>/eval/personas.json` lists test personas. Each persona is a service principal (one per role, for
example "Unit 1 operator" and "contractor") with a federated credential that trusts this repository's GitHub
environment, so no secret is stored. Each persona either may use the agent (`"access": "allowed"`, the default)
and runs its checks (`must_match` regexes, `must_not_contain` text, like the smoke checks), or must be refused
outright (`"access": "denied"`: the call has to fail with 401 or 403).

The checks only prove something if the agent's tools act as the caller (for example search with document-level
security trimming, or a tool that passes the user's token on). The pipeline identity is never used for a persona.

In GitHub Actions each persona signs in with the job's OIDC token; locally there is no OIDC token, so use
--validate-only.

Examples:
  python -m agent_cicd.persona_gate --agent-dir agents/my-agent --validate-only
  python -m agent_cicd.persona_gate --agent-dir agents/my-agent --env test --version 7 --report out/personas-test.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .definition import render_agent
from .foundry import add_summary, agent_openai_client, set_outputs, write_report
from .gates import FAIL, PASS, GateResult
from .smoke import check_answer

ENVIRONMENTS = ("dev", "test", "prod")
_VARIABLE = re.compile(r"\$\{([A-Z0-9_]+)\}")


def load_personas(agent_dir: Path) -> dict[str, Any] | None:
    path = agent_dir / "eval" / "personas.json"
    if not path.exists():
        return None
    config = json.loads(path.read_text(encoding="utf-8"))
    problems = []
    environments = config.setdefault("environments", ["test"])
    if not environments or any(e not in ENVIRONMENTS for e in environments):
        problems.append(f"environments must be a non-empty list of {', '.join(ENVIRONMENTS)}")
    personas = config.get("personas") or {}
    if not personas:
        problems.append("personas: define at least one persona")
    for name, persona in personas.items():
        if not str(persona.get("client_id") or "").strip():
            problems.append(f"{name}: client_id is required (a literal app ID or ${{VARIABLE}})")
        access = persona.setdefault("access", "allowed")
        if access not in ("allowed", "denied"):
            problems.append(f"{name}: access must be 'allowed' or 'denied'")
        checks = persona.get("checks") or []
        if access == "allowed" and not checks:
            problems.append(f"{name}: an allowed persona needs at least one check")
        if access == "denied" and not checks:
            persona["checks"] = [{"id": "denied", "prompt": "Hello"}]
        for check in persona.get("checks") or []:
            if not str(check.get("prompt") or "").strip():
                problems.append(f"{name}: check '{check.get('id')}' has no prompt")
            try:
                for pattern in check.get("must_match") or []:
                    re.compile(pattern)
            except re.error as error:
                problems.append(f"{name}: check '{check.get('id')}' has a bad must_match pattern: {error}")
    if problems:
        raise ValueError("eval/personas.json: " + "; ".join(problems))
    return config


def resolve(value: str, variables: dict[str, str]) -> str:
    """Replace ${NAME} with config/<env>.json variables, then the environment; unset names stay visible."""
    return _VARIABLE.sub(lambda m: variables.get(m.group(1)) or os.environ.get(m.group(1)) or m.group(0), value)


def is_denied(error: Exception) -> bool:
    status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
    return status in (401, 403) or bool(re.search(r"\b(401|403)\b|Unauthorized|Forbidden|PermissionDenied",
                                                  f"{type(error).__name__} {error}"))


def is_sign_in_failure(error: Exception) -> bool:
    """The persona never got a token (for example a federated credential with the wrong subject). That proves
    nothing about the agent's access control, so it must never count as 'refused as expected'."""
    names = {cls.__name__ for cls in type(error).__mro__}
    return bool(names & {"ClientAuthenticationError", "CredentialUnavailableError", "AuthenticationRequiredError"}) \
        or "AADSTS" in str(error)


def _describe(error: Exception) -> str:
    return f"{type(error).__name__}: {' '.join(str(error).split())[:240]}"


def run_persona(name: str, persona: dict[str, Any], ask: Callable[[str], str]) -> list[dict[str, Any]]:
    """Run one persona's checks; `ask` sends a prompt as that persona and returns the answer text."""
    rows = []
    for check in persona["checks"]:
        row = {"persona": name, "check": check.get("id", "?"), "access": persona["access"]}
        try:
            text = ask(check["prompt"])
        except Exception as error:  # noqa: BLE001 - a refusal is the expected result for a denied persona
            if is_sign_in_failure(error):
                row.update(outcome=FAIL, answer="", finding=f"could not sign in as this persona: {_describe(error)}")
                rows.append(row)
                continue
            denied = is_denied(error)
            ok = denied and persona["access"] == "denied"
            row.update(outcome=PASS if ok else FAIL, answer="",
                       finding=(f"refused as expected ({_describe(error)})" if ok else
                                f"refused, but this persona should have access ({_describe(error)})" if denied
                                else f"error: {_describe(error)}"))
            rows.append(row)
            continue
        if persona["access"] == "denied":
            row.update(outcome=FAIL, answer=text[:500], finding="answered, but this persona must be refused")
        else:
            problems = check_answer(check, text)
            row.update(outcome=FAIL if problems else PASS, answer=text[:500], finding="; ".join(problems) or "ok")
        rows.append(row)
    return rows


def decide(rows: list[dict[str, Any]]) -> GateResult:
    result = GateResult(gate="personas")
    result.rows = rows
    failed = [r for r in rows if r["outcome"] != PASS]
    result.outcome = FAIL if failed or not rows else PASS
    if not rows:
        result.reasons.append("No persona check ran")
    for row in failed:
        result.reasons.append(f"{row['persona']} / {row['check']}: {row['finding']}")
    if not failed and rows:
        personas = sorted({r["persona"] for r in rows})
        result.reasons.append(f"{len(rows)} check(s) passed for {len(personas)} persona(s): {', '.join(personas)}")
    return result


def github_oidc_assertion() -> str:
    url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=api://AzureADTokenExchange"
    request = urllib.request.Request(url, headers={"Authorization": f"bearer {os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']}"})
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - GitHub's own OIDC endpoint
        return json.load(response)["value"]


def persona_asker(endpoint: str, agent_name: str, kind: str, version: str, tenant_id: str,
                  client_id: str) -> Callable[[str], str]:
    from azure.ai.projects import AIProjectClient
    from azure.identity import ClientAssertionCredential

    credential = ClientAssertionCredential(tenant_id=tenant_id, client_id=client_id, func=github_oidc_assertion)
    client = AIProjectClient(endpoint=endpoint, credential=credential, allow_preview=kind == "hosted")
    openai_client = agent_openai_client(client, agent_name, kind)
    reference = {"name": agent_name, "version": str(version), "type": "agent_reference"}

    def ask(prompt: str) -> str:
        response = openai_client.responses.create(input=prompt, extra_body={"agent_reference": reference})
        return (response.output_text or "").strip()

    return ask


def render(result: GateResult, env: str) -> str:
    icon = "✅" if result.outcome == PASS else "❌"
    lines = [f"## {icon} identity persona tests ({env}): {result.outcome}", ""]
    lines += [f"- {reason}" for reason in result.reasons]
    lines += ["", "| Persona | Access | Check | Outcome | Finding |", "|---|---|---|---|---|"]
    lines += [f"| {r['persona']} | {r['access']} | {r['check']} | {r['outcome']} | {r['finding'][:160]} |"
              for r in result.rows]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--agent-dir", type=Path, required=True)
    parser.add_argument("--env", default="test")
    parser.add_argument("--version")
    parser.add_argument("--validate-only", action="store_true", help="Check personas.json offline")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()

    config = load_personas(args.agent_dir)
    if config is None:
        print("No eval/personas.json: identity persona tests are off for this agent")
        return 0
    if args.validate_only:
        print(f"personas.json is valid: {', '.join(config['personas'])} on {', '.join(config['environments'])}")
        return 0
    if args.env not in config["environments"]:
        print(f"Identity persona tests are not configured for {args.env} (personas.json environments)")
        return 0
    if not args.version:
        parser.error("--version is required unless --validate-only is set")
    if not os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL"):
        parser.error("persona tests sign in with the GitHub Actions OIDC token (permissions: id-token: write)")
    tenant_id = os.environ.get("AZURE_TENANT_ID") or ""
    if not tenant_id:
        parser.error("AZURE_TENANT_ID is not set")

    rendered = render_agent(args.agent_dir, args.env, require_configured=True)
    variables = json.loads((args.agent_dir / "config" / f"{args.env}.json").read_text(encoding="utf-8")).get(
        "variables") or {}
    rows = []
    for name, persona in config["personas"].items():
        client_id = resolve(str(persona["client_id"]), variables)
        if _VARIABLE.search(client_id):
            rows.append({"persona": name, "check": "-", "access": persona["access"], "outcome": FAIL, "answer": "",
                         "finding": f"client_id {client_id} is not set (config/{args.env}.json variables)"})
            continue
        ask = persona_asker(rendered.project_endpoint, rendered.agent_name, rendered.kind, args.version,
                            tenant_id, client_id)
        rows += run_persona(name, persona, ask)
    result = decide(rows)
    result.details.update({"env": args.env, "agent_name": rendered.agent_name, "version": args.version})
    markdown = render(result, args.env)
    print(markdown)
    add_summary(markdown)
    write_report(args.report, {"result": result.to_dict()})
    set_outputs(persona_outcome=result.outcome)
    return 0 if result.outcome == PASS else 1


if __name__ == "__main__":
    raise SystemExit(main())
