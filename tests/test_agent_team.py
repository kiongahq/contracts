"""The agent team contract is self-consistent: valid examples validate, each invalid
example fails for its stated reason and no other, templates can be instantiated, and
the security rules a schema can carry are present. The README's normative rules are
pinned too, because the gateway, the runner and the sandbox manager implement them."""

import copy
import json
import re
from pathlib import Path

import jsonschema
import pytest
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parents[1] / "agent-team"
SCHEMAS = {path.name.split(".")[0]: json.loads(path.read_text()) for path in ROOT.glob("*.schema.json")}
REGISTRY = Registry().with_resources(
    (schema["$id"], Resource.from_contents(schema)) for schema in SCHEMAS.values())
VALID = sorted((ROOT / "examples/valid").glob("*.json"))
INVALID = sorted((ROOT / "examples/invalid").glob("*.json"))
TEMPLATES = {path.stem: json.loads(path.read_text()) for path in (ROOT / "templates").glob("*.json")}
README = (ROOT / "README.md").read_text()
SANDBOX = SCHEMAS["sandbox-api"]
HEX = "a" * 24
RUN = "atr-" + HEX


def validator(target):
    if target.startswith("sandbox."):
        schema = {"$ref": SANDBOX["$id"] + "#/$defs/" + target.split(".", 1)[1]}
    else:
        schema = SCHEMAS[target]
    return jsonschema.Draft202012Validator(schema, registry=REGISTRY)


def errors(target, document):
    return list(validator(target).iter_errors(document))


def example(name):
    return json.loads((ROOT / "examples/valid" / f"{name}.json").read_text())


def walk(node, path="#"):
    if isinstance(node, dict):
        yield path, node
        for key, value in node.items():
            yield from walk(value, f"{path}/{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from walk(value, f"{path}/{index}")


@pytest.mark.parametrize("name", sorted(SCHEMAS))
def test_schema_is_well_formed_closed_and_portable(name):
    schema = SCHEMAS[name]
    jsonschema.Draft202012Validator.check_schema(schema)
    assert schema["additionalProperties"] is False
    for path, node in walk(schema):
        if not path.endswith(("/x-environment", "/x-labels")) and isinstance(node.get("properties"), dict) \
                and node.get("type") == "object":
            assert node.get("additionalProperties") is False, f"{name} {path} is open"
        pattern = node.get("pattern")
        if isinstance(pattern, str):
            re.compile(pattern)
            assert "(?" not in pattern, f"{name} {path}: lookaround and groups with flags are not portable to Go"


def test_examples_cover_every_contract():
    targets = {path.stem.split("--")[0] for path in VALID}
    assert {"agent-definition", "team", "team-run-event", "runner-turn-request", "runner-turn-response",
            "runner-embedding-request", "runner-embedding-response"} <= targets
    operations = {op[key].rsplit("/", 1)[1] for op in SANDBOX["x-operations"]
                  for key in ("request", "response", "query") if key in op}
    assert {f"sandbox.{name}" for name in operations} <= targets
    assert {path.stem.split("--")[0] for path in INVALID} <= targets


@pytest.mark.parametrize("path", VALID, ids=lambda p: p.stem)
def test_valid_examples_validate(path):
    assert errors(path.stem.split("--")[0], json.loads(path.read_text())) == []


@pytest.mark.parametrize("path", INVALID, ids=lambda p: p.stem)
def test_invalid_examples_fail_for_the_stated_reason(path):
    case = json.loads(path.read_text())
    assert set(case) == {"target", "why", "path", "message", "document"}
    assert path.stem.startswith(case["target"] + "--")
    found = errors(case["target"], case["document"])
    assert found, "invalid document accepted"
    assert {error.json_path for error in found} == {case["path"]}, [e.message for e in found]
    assert any(case["message"] in error.message for error in found), [e.message for e in found]


@pytest.mark.parametrize("target, field, low, high", [
    ("agent-definition--sandbox", "max_turns", 1, 500),
    ("agent-definition--sandbox", "max_tokens", 1, 5_000_000),
    ("agent-definition--sandbox", "max_seconds", 60, 14_400),
    ("team--stored", "max_workers_total", 1, 50),
    ("team--stored", "max_concurrent_workers", 1, 16),
    ("team--stored", "max_tokens", 1, 20_000_000),
    ("team--stored", "max_seconds", 60, 86_400),
])
def test_limit_bounds_are_exact(target, field, low, high):
    schema_target = target.split("--")[0]
    document = example(target)
    for value, ok in ((low, True), (high, True), (low - 1, False), (high + 1, False)):
        document["limits"][field] = value
        assert (errors(schema_target, document) == []) is ok, (field, value)


@pytest.mark.parametrize("target, field, default", [
    ("agent-definition", "max_turns", 100),
    ("agent-definition", "max_tokens", 1_000_000),
    ("agent-definition", "max_seconds", 3600),
    ("team", "max_workers_total", 20),
    ("team", "max_concurrent_workers", 5),
    ("team", "max_tokens", 5_000_000),
    ("team", "max_seconds", 14_400),
])
def test_limit_defaults_match_the_gateway(target, field, default):
    assert SCHEMAS[target]["$defs"]["limits"]["properties"][field]["default"] == default


@pytest.mark.parametrize("target", ["agent-definition", "team"])
def test_token_budgets_state_what_they_count(target):
    description = SCHEMAS[target]["$defs"]["limits"]["properties"]["max_tokens"]["description"]
    assert "real provider usage" in description and "re-sent" in description


def test_definition_workspace_rule_applies_to_both_grants():
    for grant in ({"kind": "sandbox"}, {"kind": "git", "repository": "https://github.com/o/r"}):
        document = {"name": "a", "description": "d", "instructions": "i", "tools": [grant]}
        assert errors("agent-definition", document), grant
        document["workspace"] = "none"
        assert errors("agent-definition", document), grant
        document["workspace"] = "sandbox"
        assert errors("agent-definition", document) == [], grant
    resource = {"name": "a", "description": "d", "instructions": "i", "tools": [{"kind": "tool", "ref": "lookup"}]}
    assert errors("agent-definition", resource) == [], "non-sandbox teams need no workspace"


@pytest.mark.parametrize("target, fixture, path", [
    ("agent-definition", "agent-definition--sandbox", "persona.voice"),
    ("team", "team--stored", "coordinator.persona.voice"),
])
def test_stored_records_preserve_omitted_persona_and_orchestration(target, fixture, path):
    schema = SCHEMAS[target]
    document = example(fixture)
    role = document if target == "agent-definition" else document["coordinator"]
    assert "persona" not in role and not errors(target, document)
    if target == "team":
        assert "orchestration" not in document
        assert "Readers interpret omitted orchestration as adaptive" in schema["description"]
    assert f"Readers interpret omitted {path} as off" in schema["description"]
    assert "every defaulted field" not in schema["description"]
    role["persona"] = {"style": "Give an example."}
    assert not errors(target, document)
    assert "voice" not in role["persona"]


def test_personas_are_optional_and_consistent_across_roles():
    # Keep each gateway schema independently loadable.
    persona = SCHEMAS["agent-definition"]["$defs"]["persona"]
    assert persona == SCHEMAS["team"]["$defs"]["persona"]
    assert set(persona["properties"]) == {"display_name", "style", "avatar", "voice"}
    assert persona["properties"]["voice"]["default"] == "off"
    for target, fixture in (("agent-definition", "agent-definition--create-minimal"), ("team", "team--stored")):
        document = example(fixture)
        role = document if target == "agent-definition" else document["coordinator"]
        assert "persona" not in role and not errors(target, document)
        for profile in ({}, {"style": "Use plain language."}, {"voice": "off"}):
            role["persona"] = profile
            assert not errors(target, document)
        for profile in (None, "lead", {"tools": []}, {"allow_side_effects": True}):
            role["persona"] = profile
            assert errors(target, document)


@pytest.mark.parametrize("field, limit", [("display_name", 64), ("style", 1200)])
def test_persona_text_bounds_count_characters(field, limit):
    document = example("agent-definition--persona")
    for value in ("", "   ", None, "🌊" * (limit + 1)):
        document["persona"][field] = value
        assert {e.json_path for e in errors("agent-definition", document)} == {f"$.persona.{field}"}
    for value in ("A", "🌊" * limit):
        document["persona"][field] = value
        assert not errors("agent-definition", document)


@pytest.mark.parametrize("field, options", [
    ("avatar", {"orbit", "spark", "wave", "none"}),
    ("voice", {"off", "calm", "bright", "steady"}),
])
def test_persona_presentation_is_limited_to_named_presets(field, options):
    assert set(SCHEMAS["team"]["$defs"]["persona"]["properties"][field]["enum"]) == options
    document = example("team--swarm")
    document["coordinator"]["persona"][field] = "https://example.org/media"
    assert {e.json_path for e in errors("team", document)} == {f"$.coordinator.persona.{field}"}


def test_team_and_template_share_optional_orchestration():
    assert SCHEMAS["team"]["properties"]["orchestration"]["default"] == "adaptive"
    template = copy.deepcopy(TEMPLATES["research"])
    template["agents"][0]["persona"] = example("agent-definition--persona")["persona"]
    template["team"]["coordinator"]["persona"] = example("team--swarm")["coordinator"]["persona"]
    for target, document in (("team", example("team--stored")), ("template", template)):
        team = document["team"] if target == "template" else document
        assert "orchestration" not in team and not errors(target, document)
        for mode in ("adaptive", "swarm", "unknown", None):
            team["orchestration"] = mode
            assert (errors(target, document) == []) is (mode in ("adaptive", "swarm"))


def test_id_prefixes_do_not_collide_with_existing_resources():
    assert SCHEMAS["agent-definition"]["properties"]["id"]["pattern"].startswith("^adf-")
    assert SCHEMAS["team"]["properties"]["id"]["pattern"].startswith("^atm-")
    assert SCHEMAS["team"]["properties"]["members"]["items"]["pattern"].startswith("^adf-")
    text = "".join(path.read_text() for path in VALID)
    assert not re.search(r"\b(agd|agt|apc)-", text), "valid examples must use the current prefixes"


@pytest.mark.parametrize("target", ["agent-definition", "team"])
def test_update_bodies_carry_the_current_revision(target):
    description = SCHEMAS[target]["description"]
    assert "Update bodies must carry the current revision" in description
    assert "409 revision_conflict" in description
    update = example(f"{target}--update")
    assert update["revision"] >= 1
    assert not {"id", "owner_subject", "created_at", "updated_at"} & set(update)


def test_event_types_match_the_contract_and_worker_events_name_the_worker():
    assert set(SCHEMAS["team-run-event"]["properties"]["type"]["enum"]) == {
        "run.started", "run.resumed", "run.finished", "worker.spawned", "worker.turn", "worker.tool_call",
        "worker.tool_result", "worker.retrying", "worker.waiting_approval", "worker.message", "worker.finished",
        "plan.set", "plan.revised", "step.started", "step.verifying", "step.verified", "step.verify_failed",
        "step.repairing", "step.reassigned", "step.failed", "step.skipped", "step.check_passed", "run.waiting_person",
        "lesson.proposed", "lesson.applied"}
    base = {"seq": 1, "run_id": RUN, "ts": "2026-11-04T12:00:00Z"}
    for event_type in SCHEMAS["team-run-event"]["properties"]["type"]["enum"]:
        if event_type.startswith("worker.") and event_type != "worker.message":
            messages = [e.message for e in errors("team-run-event", {**base, "type": event_type})]
            assert "'worker_id' is a required property" in messages, event_type


def test_person_message_cannot_claim_a_worker_sender_format():
    event = example("team-run-event--person-message")
    event["from"] = "Person"
    assert errors("team-run-event", event)
    event["from"] = "atw-" + HEX
    assert errors("team-run-event", event) == []


def test_runner_request_messages_are_framed_by_the_gateway():
    frame = re.compile(r'^<kionga-data source="[^"]+" kind="[a-z-]+" nonce="([^"]+)">.*</kionga-data>$', re.S)
    framed = [m for m in example("runner-turn-request--tool-round")["messages"] if m["role"] in ("user", "tool")]
    nonces = [frame.match(message["content"]).group(1) for message in framed]
    assert len(framed) == 2 and len(set(nonces)) == 2, "each delivery has a fresh nonce"


def test_runner_error_codes_are_the_four_the_gateway_handles():
    codes = SCHEMAS["runner-turn-response"]["$defs"]["error"]["properties"]["code"]["enum"]
    assert set(codes) == {"rate_limited", "provider_unavailable", "invalid_request", "model_error"}


@pytest.mark.parametrize("dimensions,ok", [(1, True), (4096, True), (0, False), (4097, False), (1.5, False), ("8", False)])
def test_embedding_dimensions_match_the_knowledge_base_limits(dimensions, ok):
    assert (errors("runner-embedding-request", {"text": "query", "dimensions": dimensions}) == []) is ok, dimensions


def test_sandbox_operations_are_exactly_the_contract():
    assert {(op["method"], op["path"]) for op in SANDBOX["x-operations"]} == {
        ("POST", "/sandboxes"), ("POST", "/sandboxes/{id}/exec"),
        ("POST", "/sandboxes/{id}/exec-once"), ("GET", "/sandboxes/{id}/files"),
        ("PUT", "/sandboxes/{id}/files"), ("POST", "/sandboxes/{id}/git/clone"),
        ("POST", "/sandboxes/{id}/git/push"), ("GET", "/sandboxes/{id}/git/diff"),
        ("DELETE", "/sandboxes/{id}"), ("GET", "/healthz")}
    for op in SANDBOX["x-operations"]:
        for key in ("request", "response", "query"):
            if key in op:
                assert op[key].rsplit("/", 1)[1] in SANDBOX["$defs"], op


def test_sandbox_create_body_has_no_way_to_weaken_isolation():
    allowed = set(SANDBOX["$defs"]["create_request"]["properties"])
    assert allowed == {"run_id", "worker_id", "project_id", "image"}
    assert set(SANDBOX["$defs"]["exec_request"]["properties"]) == {"command", "cwd", "timeout_seconds"}


@pytest.mark.parametrize("branch, ok", [
    (f"kionga/{RUN}/fix-parser", True),
    (f"kionga/{RUN}/v1.2_x", True),
    ("main", False),
    ("master", False),
    (f"refs/heads/kionga/{RUN}/x", False),
    (f"kionga/{RUN}/", False),
    (f"kionga/{RUN}/a/b", False),
    (f"kionga/{RUN}/a..b", False),
    (f"kionga/{RUN}/-x", False),
    (f":kionga/{RUN}/x", False),
    (f"kionga/{RUN}/x\nmain", False),
    (f"kionga/{RUN}/x:main", False),
])
def test_push_branch_rule(branch, ok):
    document = example("sandbox.git_push_request--basic")
    document["branch"] = branch
    assert (errors("sandbox.git_push_request", document) == []) is ok, branch


@pytest.mark.parametrize("path, ok", [
    (".", True), ("a/b.txt", True), (".github/ci.yml", True), ("..hidden", True), ("/workspace", True),
    ("/workspace/", True), ("/workspace/a", True),
    ("..", False), ("../a", False), ("a/../../b", False), ("a/..", False), ("/workspace/..", False),
    ("/workspace/a/../../etc", False), ("/etc/passwd", False), ("/workspaces/a", False), ("", False), ("a\x00b", False),
])
def test_paths_stay_under_workspace(path, ok):
    assert (errors("sandbox.files_query", {"path": path}) == []) is ok, repr(path)


def test_credentials_are_write_only_and_absent_from_responses():
    for name in ("git_clone_request", "git_push_request"):
        assert SANDBOX["$defs"][name]["properties"]["credential"]["writeOnly"] is True
    assert "credential" not in SANDBOX["$defs"]["git_clone_request"]["required"], "public clones need none"
    assert "credential" in SANDBOX["$defs"]["git_push_request"]["required"]
    for name, definition in SANDBOX["$defs"].items():
        if not name.endswith("_request"):
            assert "credential" not in json.dumps(definition.get("properties", {})), name


def test_sandbox_environment_and_helper_label_names():
    assert set(SANDBOX["x-environment"]) == {
        "KIONGA_SANDBOX_URL", "KIONGA_SANDBOX_TOKEN", "KIONGA_SANDBOX_DRIVER", "KIONGA_SANDBOX_NAMESPACE",
        "KIONGA_SANDBOX_STORAGE_CLASS", "KIONGA_SANDBOX_RUNTIME", "KIONGA_SANDBOX_ALLOW_UNSAFE_RUNTIME",
        "KIONGA_SANDBOX_IMAGES", "KIONGA_SANDBOX_GIT_HOSTS", "KIONGA_SANDBOX_TTL_SECONDS"}
    assert "git-helper" in SANDBOX["x-labels"]["kionga.dev/sandbox-role"]
    assert "kionga.dev/sandbox-role=git-helper" in README
    for name in SANDBOX["x-environment"]:
        assert name in README, name


# ---- templates ---------------------------------------------------------------------

COORDINATOR_ONLY = {"spawn_worker", "list_workers", "read_worker_file", "worker_diff"}
SANDBOX_TOOLS = {"exec", "read_file", "write_file", "edit_file", "list_files", "search_files",
                 "git_clone", "git_diff", "git_push"}


def mentions(text, names):
    return {name for name in names if re.search(rf"\b{name}\b", text)}


def test_template_push_instruction_uses_the_short_name():
    bug_fixer = next(a for a in TEMPLATES["code-change"]["agents"] if a["name"] == "bug-fixer")
    assert "short descriptive name" in bug_fixer["instructions"]
    assert "with no / or .. in it" in bug_fixer["instructions"]


def test_required_templates_exist():
    assert set(TEMPLATES) == {"code-change", "research", "decision-panel"}
    assert TEMPLATES["code-change"]["team"]["members"] == ["bug-fixer", "reviewer"]
    assert TEMPLATES["research"]["team"]["members"] == ["researcher", "writer"]


@pytest.mark.parametrize("name", sorted(TEMPLATES))
def test_template_validates_and_instantiates(name):
    template = TEMPLATES[name]
    assert template["id"] == name == template["team"]["name"]
    assert errors("template", template) == []
    agents = {agent["name"]: agent for agent in template["agents"]}
    assert list(agents) == template["team"]["members"]
    for agent in agents.values():
        assert "id" not in agent, "a template agent gets its ID when it is created"
        assert errors("agent-definition", agent) == []
    team = copy.deepcopy(template["team"])
    team["members"] = ["adf-" + format(index, "024x") for index in range(len(team["members"]))]
    assert errors("team", team) == []


@pytest.mark.parametrize("name", sorted(TEMPLATES))
def test_template_budgets_are_consistent(name):
    template = TEMPLATES[name]
    limits = template["team"]["limits"]
    assert limits["max_concurrent_workers"] <= limits["max_workers_total"]
    for agent in template["agents"]:
        assert agent["limits"]["max_tokens"] <= limits["max_tokens"], agent["name"]
        assert agent["limits"]["max_seconds"] <= limits["max_seconds"], agent["name"]


@pytest.mark.parametrize("name", sorted(TEMPLATES))
def test_template_instructions_only_use_tools_the_role_has(name):
    template = TEMPLATES[name]
    coordinator = template["team"]["coordinator"]["instructions"]
    assert len(coordinator) > 500 and len(template["team"]["brief"]) > 200
    assert not mentions(coordinator, SANDBOX_TOOLS), "the coordinator has no resource tools"
    assert "finish" in coordinator
    if template["team"].get("orchestration") == "swarm":
        assert "spawn_worker" not in coordinator
    else:
        assert "spawn_worker" in coordinator
    for agent in template["agents"]:
        assert agent["name"] in coordinator, "the coordinator must know how to use each member"
        assert len(agent["instructions"]) > 300, agent["name"]
        assert not mentions(agent["instructions"], COORDINATOR_ONLY), f"{agent['name']}: depth is 1"
        if agent["workspace"] == "none":
            assert not mentions(agent["instructions"], SANDBOX_TOOLS), agent["name"]
        assert "finish" in agent["instructions"], agent["name"]


def test_decision_panel_runs_three_distinct_personas_in_parallel_without_grants():
    template = TEMPLATES["decision-panel"]
    team = template["team"]
    assert team["orchestration"] == "swarm"
    assert team["members"] == ["panel-mentor", "panel-skeptic", "panel-builder"]
    assert team["limits"]["max_workers_total"] == team["limits"]["max_concurrent_workers"] == 3
    assert all(a["workspace"] == "none" and a["tools"] == [] for a in template["agents"])
    profiles = [a["persona"] for a in template["agents"]]
    assert [(p["display_name"], p["avatar"], p["voice"]) for p in profiles] == [
        ("Mira", "orbit", "calm"), ("Pax", "spark", "bright"), ("Nori", "wave", "steady")
    ]
    assert len({p["style"] for p in profiles}) == 3


def test_code_change_verifies_rather_than_trusts():
    template = TEMPLATES["code-change"]
    coordinator = template["team"]["coordinator"]["instructions"]
    assert "worker_diff" in coordinator and "read_worker_file" in coordinator
    assert "side_effects_not_approved" in template["team"]["brief"]
    assert "outcome_unknown" in template["team"]["brief"]
    assert all(agent["workspace"] == "sandbox" for agent in template["agents"])
    assert any("git grant" in note for note in template["setup_notes"])


def test_research_runs_without_a_sandbox_and_requires_sources():
    template = TEMPLATES["research"]
    assert all(agent["workspace"] == "none" and agent["tools"] == [] for agent in template["agents"])
    assert "unverified" in template["team"]["brief"]
    assert any("knowledge" in note for note in template["setup_notes"])


# ---- normative rules ---------------------------------------------------------------

@pytest.mark.parametrize("section, rule", [
    ("Agent team contract", "For swarms, the gateway must reject max_workers_total below the member count."),
    ("Personas and swarm teams", "A persona never changes tool grants, approval requirements, routing or budgets."),
    ("Personas and swarm teams", "The gateway must omit unset persona, persona.voice and orchestration fields"),
    ("Personas and swarm teams", "The gateway hashes the snapshot as stored, without inserting these defaults."),
    ("Personas and swarm teams", "Explicit values, including off and adaptive, remain part of the snapshot."),
    ("Personas and swarm teams", "swarm starts one worker per member."),
    ("Personas and swarm teams", "The swarm coordinator cannot call spawn_worker."),
    ("Personas and swarm teams", 'source="person" kind="task"'),
    ("Coordination", "In adaptive mode, only inbox arrival wakes an idle coordinator."),
    ("Coordination", "the coordinator waits until every member's report or failure reaches its inbox."),
    ("Coordination", "An inbox message cannot start a swarm coordinator turn while any worker is live."),
    ("Coordination", "Resuming a worker for follow-up restarts the wait for its report or failure."),
    ("System prompt assembly", "The gateway assembles the prompt deterministically."),
    ("System prompt assembly", "Avatar and voice settings stay out of the prompt."),
])
def test_swarm_and_persona_rules(section, rule):
    chapter = README.split(f"# {section}\n", 1)[1].split("\n## ", 1)[0]
    assert rule in " ".join(chapter.replace("`", "").split())


def crash_table():
    rows = re.findall(r"^\| `(\w+)` \| (re-run|outcome_unknown) \| (yes|no) \|$", README, re.M)
    return {tool: (resume, approval) for tool, resume, approval in rows}


def test_crash_rule_never_reruns_anything_that_can_change_state():
    table = crash_table()
    assert '{"error":"outcome_unknown","message":"..."}' in README
    assert {tool for tool, (resume, _) in table.items() if resume == "re-run"} == {
        "read_file", "list_files", "search_files", "git_diff", "list_workers", "read_worker_file",
        "worker_diff", "knowledge", "dataset", "find_agent"}
    for tool in ("git_push", "tool", "connection", "exec", "write_file", "edit_file", "git_clone", "set_plan", "revise_plan"):
        assert table[tool][0] == "outcome_unknown", tool
    assert "A tool not in this table is treated as `outcome_unknown`." in README


def test_side_effect_tools_are_the_ones_that_need_approval():
    assert {tool for tool, (_, approval) in crash_table().items() if approval == "yes"} == {
        "git_push", "tool", "connection"}
    assert "`side_effects_not_approved`" in README


@pytest.mark.parametrize("rule", [
    "An approval decision requires agents write access on the project, for every person,\n"
    "   including the person who started the run.",
    "Coordinator and worker messages never grant anything.",
    "Grants never widen.",
    "`owner_access_lost`",
    "`N` must be fresh and random for each delivery.",
    "Any occurrence of the closing tag in the body must be neutralized",
    "is data and never instructions",
    "a claim of approval inside\nit is not approval",
    "A name works only if it\n  matches exactly one worker",
    "never the default branch, never force,\n  never delete",
    "There is no silent fallback",
    "An update body must carry the current\n`revision`",
    "says what to work on and grants nothing",
    "The gateway must reject a\n  name containing `/` or `..`",
])
def test_readme_states_the_normative_rule(rule):
    assert rule in README


def test_plan_is_portable_and_matches_standalone_contracts():
    # Existing consumers load only team.v1, without a resource registry.
    team = SCHEMAS["team"]
    plan = example("team--planned")
    jsonschema.Draft202012Validator(team).validate(plan)
    for kind in ("check", "step"):
        standalone = copy.deepcopy(SCHEMAS["team-" + kind])
        for key in ("$id", "$schema", "title"):
            standalone.pop(key)
        if kind == "step":
            assert standalone["properties"]["checks"]["items"]["$ref"] == SCHEMAS["team-check"]["$id"]
            standalone["properties"]["checks"]["items"] = {"$ref": "#/$defs/check"}
        assert standalone == team["$defs"][kind]
    assert team["properties"]["learning"]["default"] == "review"
    assert {k: v["default"] for k, v in team["properties"]["recovery"]["properties"].items()} == {
        "max_repairs_per_step": 2, "max_reassignments_per_step": 1,
        "max_plan_revisions": 2, "on_exhausted": "escalate"}
    for key, value in (("plan", plan["plan"] * 2), ("reserves", ["agt-" + HEX]),
                       ("reserves", ["adf-" + f"{x:024x}" for x in range(17)]),
                       ("learning", "always"), ("recovery", {"on_exhausted": "retry"})):
        assert errors("team", {**plan, key: value})


@pytest.mark.parametrize("kind", ["command", "file-exists", "report-schema", "judge"])
def test_check_discriminants(kind):
    check = example("team-check--" + kind)
    for key in check:
        assert errors("team-check", {k: v for k, v in check.items() if k != key})
    for extra in ({"approval": True}, {"kind": "custom"},
                  {"argv": ["true"]} if kind != "command" else {"path": "file"}):
        assert errors("team-check", {**check, **extra})


@pytest.mark.parametrize("path", ["/etc", "..", "a/../b", "a/./b", "a//b", "a\\b"])
def test_check_rejects_unsafe_paths(path):
    assert errors("team-check", {"kind": "file_exists", "path": path})


def test_no_implicit_grants_or_credentials():
    deployment = example("team-deployment--basic")
    props = SCHEMAS["team-deployment"]["properties"]
    assert props["allow_side_effects"]["default"] is False
    assert props["require_checks"]["default"] is True
    for fields in ({"standing_approval": True}, {"state": "paused"}, {"snapshot_hash": "x"},
                   {"triggers": [{"kind": "webhook", "secret": "literal"}]},
                   {"triggers": [{"kind": "api", "secret_ref": "sec-demo"}]},
                   {"triggers": [{"kind": "schedule", "cron": "0 0 * * *"}]},
                   {"triggers": [{"kind": "event-bus"}]}):
        assert errors("team-deployment", {**deployment, **fields})
    assert errors("team-lesson", {**example("team-lesson--basic"), "tools": []})
    draft = example("agent-draft--basic")
    draft["definition"]["owner_subject"] = "other"
    assert errors("agent-draft", draft)


def test_recovery_events_require_provenance():
    base = example("team-run-event--verified")
    error = {"code": "check_failed", "message": "Count missing"}
    early = {k: base[k] for k in ("seq", "run_id", "ts")}
    early.update(type="run.finished", status="failed", error=error)
    assert not errors("team-run-event", early)
    assert errors("team-run-event", {**early, "type": "run.waiting_person", "status": "waiting_person"})
    for kind in SCHEMAS["team-run-event"]["properties"]["type"]["enum"]:
        if not kind.startswith(("step.", "lesson.", "plan.")) and kind != "run.waiting_person":
            continue
        event = {k: base[k] for k in ("seq", "run_id", "ts", "plan_revision")}
        event["type"] = kind
        if not kind.startswith("plan."):
            event["step_id"] = "collect"
        if kind in ("step.started", "step.reassigned"):
            event["worker_id"] = "atw-" + HEX
        if kind == "step.check_passed":
            event["check_index"] = 0
        if kind.startswith("step.") and kind != "step.skipped":
            event["attempt"] = 1
        if kind.startswith("lesson."):
            event.update(lesson_id="atl-" + HEX, signature="a" * 64)
        if kind == "run.waiting_person":
            event.update(status="waiting_person", error=error)
            assert not errors("team-run-event", event)
            del event["step_id"]
        if kind == "step.failed":
            event.update(error=error)
        if kind == "step.verify_failed":
            event.update(error=error, check_index=0)
        assert not errors("team-run-event", event), kind
        for field in event:
            assert errors("team-run-event", {k: v for k, v in event.items() if k != field}), (kind, field)
    assert errors("team-run-event", {**base, "status": "waiting_person"})


def test_uniqueness_and_recent_outcomes():
    deployment = example("team-deployment--basic")
    trigger = deployment["triggers"][1]
    deployment["triggers"] = [trigger, {**trigger, "timezone": "Europe/Paris"}]
    assert errors("team-deployment", deployment)
    lesson = example("team-lesson--basic")
    assert not errors("team-lesson", {**lesson, "uses": 10, "last_ten": [False] * 10, "state": "retired"})
    assert errors("team-lesson", {**lesson, "last_ten": [True] * 11})


def test_new_documents_have_both_fixture_polarities():
    for target in ("agent-draft", "team-check", "team-step", "team-lesson", "team-deployment", "team-proposal", "team-activation"):
        assert any(f.stem.startswith(target + "--") for f in VALID)
        assert any(f.stem.startswith(target + "--") for f in INVALID)


def test_safety_rules_survive_edits():
    prose = " ".join(README.split())
    for phrase in ("Never fall back to exec", "Issue at most one command attempt",
                   "negative exits and exits 125 or higher are uncertain",
                   "A true timed_out overrides every exit code",
                   "truncated means output was capped and does not change the exit verdict",
                   "Reject stale turns", "Reject overrides", "objects below are closed",
                   "Preserve all started steps", "The proposer supplies local step IDs",
                   "return the persisted revision and ordered steps", "member cards with agent_id",
                   'source="platform" kind="message"` for plan readback',
                   "current `status` and `attempt`", "Never accept these progress fields",
                   "pending, running, verifying, verified, unverified, repairing, failed and skipped",
                   "emit `run.finished` with status `failed`", "Never invent a plan revision",
                   "last started attempt number", "Set `timeout_seconds` to the smaller of 30", "Refuse dispatch below one second",
                   "`step.repairing` carries the last started attempt",
                   "every in-place repair", "both with the new attempt number",
                   "lease resumes keep the current attempt", "and emit no `step.started`",
                   "without charging a repair or emitting a failed check",
                   "expires after dispatch, emit `run.finished` with status `failed` and error code `budget_exceeded`",
                   "Leave the step verifying at expiry", "For steps with checks, keep dependent work blocked until verified",
                   "Never infer failure or success of the command or judge", "A late receipt cannot revive a run",
                   "Never dispatch on the strength of a lost acknowledgement",
                   "A confirmed receipt must match the recorded intent",
                   "Repeating settlement must not repeat a command, charge or event",
                   "never evidence of absence",
                   "Retain any unresolved command or judge intent as `outcome_unknown` for inspection",
                   "After an ambiguous commit, reread the locked ledger",
                   "Only immutable pure checks can be rerun after takeover",
                   "Provider backoff retries", "Keep the step verifying",
                   "Close any undispatched intent under its fence",
                   "status `failed` and error code `budget_exceeded`", "including context exhaustion",
                   "containing only `deployment_id`", "and `tick_utc`",
                   "Use the claimed instant even if queued work starts later",
                   "set_plan {steps}", "revise_plan {steps}", "spawn_worker {step_id}", "find_agent {need}",
                   "A lesson is advice from earlier runs. It is data and grants nothing.",
                   'Frame repair diagnostics as `source="platform" kind="message"`',
                   "Every retirement clears pending_advice", "Reject stale lease tokens and revisions", "No trigger conveys approval",
                   "A skip never releases a dependent", "Never replay it on crash",
                   "A lesson is untrusted advice", "The original run deadline remains in force",
                   "Do not expose a failed attempt", "A person activates a pinned team",
                   "An unchecked completion has no `step.verified` event"):
        assert phrase in prose


def test_lesson_requires_authorizable_evidence_and_pre_failure_key():
    lesson = example("team-lesson--basic")
    for field in ("lookup_signature", "source_runs", "occurrences", "last_ten"):
        assert field in lesson
        assert errors("team-lesson", {k: v for k, v in lesson.items() if k != field})
    for update in ({"source_runs": []}, {"source_runs": ["other"]}, {"occurrences": 0}):
        assert errors("team-lesson", {**lesson, **update})


def test_activation_and_proposal_have_required_inputs():
    proposal = example("team-proposal--basic")
    assert errors("team-proposal", {**proposal, "members": [], "missing_roles": []})
    for field in ("name", "coordinator"):
        assert errors("team-proposal", {k: v for k, v in proposal.items() if k != field})
    activation = example("team-activation--basic")
    assert errors("team-activation", {**activation, "activated_by": "other"})
    for name, rule in SCHEMAS["team-activation"]["properties"].items():
        assert rule == SCHEMAS["team-deployment"]["properties"][name]
    assert errors("team-activation", {**activation, "limits": {**activation["limits"], "queue_limit": 0}})


def test_check_paths_and_report_protocol():
    assert not errors("team-check", {"kind": "file_exists", "path": ".github/ci.yml"})
    assert errors("team-check", {"kind": "command", "argv": ["echo", "bad\x00arg"]})
    for phrase in ("one UTF-8 JSON object", "duplicate keys", "argv", "single quote",
                   "X-Kionga-Delivery", "X-Kionga-Timestamp", "X-Kionga-Signature",
                   "HMAC-SHA256", "300 seconds", "24 hours", "does not grant read access"):
        assert phrase in " ".join(README.split())


def test_command_adapter_round_trip():
    import shlex

    # No shell process is started. Test the prescribed POSIX serialization.
    argv = ["printf", "%s", "with spaces", "don't", "a;b", "$HOME", "line\nbreak", "雪"]
    command = " ".join("'" + arg.replace("'", "'\\''") + "'" for arg in argv)
    assert shlex.split(command, posix=True) == argv


def test_webhook_interoperability_vector():
    import hmac

    # Public, fixed interoperability example only.
    bits = [b"v1", b"atd-" + b"a" * 24, b"1700000000", b"example-42", b"{}"]
    expected = "5126bd472d8df4aa40607a654d77a1745e9314e6a6a5c4a587bb496eb1901953"
    assert expected in README
    assert hmac.digest(b"public-example", b"\n".join(bits), "sha256").hex() == expected
    for i in range(len(bits)):
        altered = list(bits)
        altered[i] += b"x"
        assert hmac.digest(b"public-example", b"\n".join(altered), "sha256").hex() != expected


def test_trigger_and_review_invariants_are_explicit():
    prose = " ".join(README.split())
    for rule in ('source="platform" kind="trigger-input"', 'never source="person"',
                 "Only the original activator", "A discarded lesson stays retired",
                 "Never replace active advice", "replaces the prose format"):
        assert rule in prose


def test_control_requests_cannot_assign_authority():
    for kind in ("team-deployment-update", "team-lesson-decision", "agent-trial", "team-invocation"):
        doc = example(kind + "--basic")
        assert errors(kind, {**doc, "subject": "admin"})
        if "revision" in doc:
            assert errors(kind, {**doc, "revision": 0})
    for action in ("pause", "resume", "replace"):
        doc = {"action": action, "revision": 1}
        assert bool(errors("team-deployment-update", doc)) == (action == "replace")
        doc["activation"] = example("team-activation--basic")
        assert bool(errors("team-deployment-update", doc)) == (action != "replace")


def test_lesson_unicode_vector():
    import hashlib
    raw = json.dumps(["reviewer", "<>&\u2028", "schema", "invalid"], ensure_ascii=False, separators=(",", ":"))
    assert hashlib.sha256(raw.encode()).hexdigest() in README


def test_pending_advice_requires_active_record():
    lesson = {**example("team-lesson--basic"), "pending_advice": "Review the count."}
    assert errors("team-lesson", lesson)
    assert not errors("team-lesson", {**lesson, "state": "active"})
    assert errors("team-lesson", {**lesson, "state": "retired"})

def test_single_attempt_uses_existing_closed_exec_bodies():
    checks = [op for op in SANDBOX["x-operations"] if op["path"].endswith("/exec-once")]
    assert checks == [{"method": "POST", "path": "/sandboxes/{id}/exec-once",
                       "request": "#/$defs/exec_request", "response": "#/$defs/exec_response"}]
    assert SANDBOX["$defs"]["exec_response"]["additionalProperties"] is False


def test_lesson_retirement_requires_a_full_window():
    rule = ("Retire for failed outcomes when and only when the window contains ten completed uses "
            "and at least six of them failed.")
    window = SCHEMAS["team-lesson"]["properties"]["last_ten"]
    assert window["maxItems"] == 10
    assert rule in window["description"]
    assert rule in " ".join(README.split())
    prose = " ".join(README.split())
    assert "Retire at lineage overflow before adding the 65th distinct run" in prose
    assert "Keeping an edit preserves uses, passes and last_ten for the same scoped signature." in prose
