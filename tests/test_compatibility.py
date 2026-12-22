"""Published contracts never take a breaking change (docs/compatibility.md).

Every *.schema.json is compared with its version at the latest release tag. A
change that would make a previously valid document invalid fails here: a removed
property or file, a new required field, additionalProperties tightened to false,
a narrowed enum or type, a tighter bound or a changed pattern. A breaking change
belongs in a new versioned file. Each schema must also declare its class."""

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = sorted(path.relative_to(ROOT).as_posix() for path in ROOT.glob("*/*.schema.json"))
OPEN = {"ingest/step-report.v1.schema.json", "ingest/log-batch.v1.schema.json", "ingest/trace.v1.schema.json"}
# Published before this policy with an open root; tightening it would be breaking.
# Its nodes, edges and settings are closed (docs/compatibility.md).
OPEN_ROOT_CLOSED_PARTS = {"agent-graph/v2.schema.json": ("node", "edge", "settings")}
# Bounds whose increase (upper) or decrease (lower) is a loosening.
UPPER = ("maxContains", "maximum", "exclusiveMaximum", "maxLength", "maxItems", "maxProperties")
LOWER = ("minContains", "minimum", "exclusiveMinimum", "minLength", "minItems", "minProperties")
CHILD_MAPS = ("properties", "$defs", "definitions", "patternProperties", "dependentSchemas")
CHILD_SCHEMAS = ("items", "additionalProperties", "contains", "propertyNames", "if", "then", "else", "not")
CHILD_LISTS = ("allOf", "anyOf", "oneOf", "prefixItems")


def types(node):
    value = node.get("type")
    return {value} if isinstance(value, str) else set(value or [])


def closed(node):
    return node.get("additionalProperties") is False


def excludes_only_absent_values(old, branch):
    """Prove a closed object's else branch excludes only previously impossible values."""
    if not closed(old) or old.get("type") != "object" or not isinstance(branch, dict):
        return False
    if set(branch) - {"not", "properties"} or "patternProperties" in old:
        return False
    props = old.get("properties", {})
    if "not" in branch:
        excluded = branch["not"]
        if not isinstance(excluded, dict) or set(excluded) != {"anyOf"}:
            return False
        for case in excluded["anyOf"]:
            if not isinstance(case, dict) or set(case) != {"required"}:
                return False
            if not any(key not in props for key in case["required"]):
                return False
    for name, rule in branch.get("properties", {}).items():
        prior = props.get(name, {}).get("enum", [])
        if not prior or not isinstance(rule, dict) or set(rule) != {"not"}:
            return False
        if not isinstance(rule["not"], dict) or set(rule["not"]) != {"const"} or rule["not"]["const"] in prior:
            return False
    return True


def sensitive_reference(node, sensitive=False):
    """A wider match can reject documents under exclusion or an upper count."""
    if isinstance(node, list):
        return any(sensitive_reference(child, sensitive) for child in node)
    if not isinstance(node, dict):
        return False
    if sensitive and "$ref" in node:
        return True
    return any(sensitive_reference(child, sensitive or key in ("oneOf", "not", "if")
                                   or (key == "contains" and "maxContains" in node))
               for key, child in node.items())


def breaking_changes(old, new, path="#"):
    """Every way `new` rejects a document that `old` accepted, as readable strings."""
    if not isinstance(old, dict) or not isinstance(new, dict):
        return [] if old == new or new is True else [f"{path}: schema replaced"]
    found = []
    if (any(old.get(k) != new.get(k) for k in ("$defs", "definitions"))
            and sensitive_reference(old)):
        found.append(f"{path}: review definitions referenced by non-monotone constraints")
    for key in ("anyOf", "oneOf"):
        if key in new and key not in old:
            found.append(f"{path}: added {key}")
    for keyword in ("unevaluatedItems", "unevaluatedProperties"):
        if keyword in new and new[keyword] != old.get(keyword, True):
            found.append(f"{path}: changed {keyword}")
    if new.get("dependentSchemas", {}) != old.get("dependentSchemas", {}):
        found.append(f"{path}: changed dependentSchemas")
    if "maxContains" in new and new.get("contains") != old.get("contains"):
        found.append(f"{path}: changed matching schema under maxContains")
    if "contains" in new and new.get("minContains", 1) > old.get("minContains", 1):
        found.append(f"{path}: increased minimum matches")
    if "oneOf" in old and "oneOf" in new and old["oneOf"] != new["oneOf"]:
        # Widening even one branch can make a previous match ambiguous.
        found.append(f"{path}: review exclusive alternatives")
    if isinstance(old.get("additionalProperties"), dict) or old.get("patternProperties"):
        for name in set(new.get("properties", {})) - set(old.get("properties", {})):
            found.append(f"{path}: review new property {name} overlapping prior constraints")
    if "multipleOf" in new and old.get("multipleOf") != new["multipleOf"]:
        found.append(f"{path}: multipleOf changed")
    if len(new.get("prefixItems", [])) < len(old.get("prefixItems", [])) and "items" in new:
        found.append(f"{path}: earlier application of items")
    if new.get("additionalProperties", True) is not True and set(old.get("patternProperties", {})) - set(new.get("patternProperties", {})):
        found.append(f"{path}: removed allowed property pattern")
    if len(new.get("prefixItems", [])) > len(old.get("prefixItems", [])):
        found.append(f"{path}: new positional constraint")
    if set(new.get("patternProperties", {})) - set(old.get("patternProperties", {})):
        found.append(f"{path}: added property pattern")
    for key, deps in new.get("dependentRequired", {}).items():
        if set(deps) - set(old.get("dependentRequired", {}).get(key, [])):
            found.append(f"{path}: added property dependency")
    if isinstance(new.get("additionalProperties"), dict) and old.get("additionalProperties", True) is True:
        found.append(f"{path}: constrained additionalProperties")
    if new.get("uniqueItems") is True and old.get("uniqueItems") is not True:
        found.append(f"{path}: uniqueness required")
    if new.get("$ref") != old.get("$ref"):
        found.append(f"{path}: reference changed")
    for keyword in ("items", "contains", "propertyNames"):
        if keyword in new and keyword not in old:
            found.append(f"{path}: added {keyword}")
    if closed(new) and not closed(old):
        found.append(f"{path}: additionalProperties tightened to false")
    for name in sorted(set(new.get("required", [])) - set(old.get("required", []))):
        found.append(f"{path}: {name!r} became required")
    for name in sorted(set(old.get("properties", {})) - set(new.get("properties", {}))):
        if new.get("additionalProperties", True) is not True or "properties" in new:
            found.append(f"{path}/properties: {name!r} removed")
    if "enum" in new:
        removed = [value for value in old.get("enum", []) if value not in new["enum"]]
        if removed or "enum" not in old:
            found.append(f"{path}: enum narrowed (removed {removed})" if removed else f"{path}: enum added")
    if "const" in new and old.get("const") != new["const"]:
        found.append(f"{path}: const changed")
    if types(new) and (not types(old) or not types(old) <= types(new)):
        if not (types(old) == {"integer"} and "number" in types(new)):
            found.append(f"{path}: type narrowed from {sorted(types(old))} to {sorted(types(new))}")
    for key in UPPER:
        if key in new and (key not in old or new[key] < old[key]):
            found.append(f"{path}: {key} tightened to {new[key]}")
    for key in LOWER:
        if key in new and (key not in old or new[key] > old[key]):
            found.append(f"{path}: {key} tightened to {new[key]}")
    if "pattern" in new and old.get("pattern") != new["pattern"]:
        found.append(f"{path}: pattern changed")
    if "format" in new and old.get("format") != new["format"]:
        found.append(f"{path}: format changed")
    for key in CHILD_MAPS:
        for name in sorted(set(old.get(key, {})) & set(new.get(key, {}))):
            found += breaking_changes(old[key][name], new[key][name], f"{path}/{key}/{name}")
    if "if" in old and old.get("if") != new.get("if"):
        def enum_guard(node):
            match node.get("if"):
                case {"properties": {"type": {"enum": list(values)}}} if node["if"] == {"properties": {"type": {"enum": values}}}:
                    return values
            return []
        before, after = enum_guard(old), enum_guard(new)
        prior = old.get("properties", {}).get("type", {}).get("enum", [])
        current = new.get("properties", {}).get("type", {}).get("enum", [])
        if (old.get("type") != "object" or "type" not in old.get("required", [])
                or not prior or not before or not after
                or not all(isinstance(k, str) for k in prior + current + before + after)
                or not set(before) < set(after) or not (set(after) - set(before)) <= set(current) - set(prior)):
            found.append(f"{path}: existing conditional guard changed")
    # A new condition may constrain existing instances. Prove its guard
    # unreachable for the old, required string discriminator or flag it.
    if "if" in new and "if" not in old:
        guard = new["if"]
        prior = old.get("properties", {}).get("type", {}).get("enum", [])
        kinds = guard.get("properties", {}).get("type", {}) if isinstance(guard, dict) else {}
        added = kinds.get("enum", []) if isinstance(kinds, dict) else []
        if (("else" in new and not excludes_only_absent_values(old, new["else"]))
                or old.get("type") != "object" or "type" not in old.get("required", []) or not prior or not added
                or any(value in prior for value in added)):
            found.append(f"{path}: conditional may affect existing instances")
    # Negation reverses compatibility. Require review for new or
    # changed exclusions, including replacement of an alternative in place.
    if "not" in new and ("not" not in old or old["not"] != new["not"]):
        found.append(f"{path}/not: new or changed exclusion")
    if "if" in old and "if" in new:
        for branch in ("then", "else"):
            if branch in new and branch not in old and new[branch] not in (True, {}):
                found.append(f"{path}/{branch}: new conditional branch")
    for key in CHILD_SCHEMAS:
        if key in new and key in old:
            found += breaking_changes(old[key], new[key], f"{path}/{key}")
    for key in CHILD_LISTS:
        for index, (before, after) in enumerate(zip(old.get(key, []), new.get(key, []))):
            found += breaking_changes(before, after, f"{path}/{key}/{index}")
        if key in ("allOf",) and len(new.get(key, [])) > len(old.get(key, [])):
            found.append(f"{path}/{key}: new constraint added")
        if key in ("anyOf", "oneOf") and len(new.get(key, [])) < len(old.get(key, [])):
            found.append(f"{path}/{key}: alternative removed")
    return found


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def release_tag():
    result = git("describe", "--tags", "--abbrev=0", "--match", "v[0-9]*")
    if result.returncode != 0:
        if os.environ.get("CI"):
            pytest.fail("no release tag in this checkout; CI must fetch tags (fetch-depth: 0)")
        pytest.skip("no release tag in this checkout")
    return result.stdout.strip()


def published(tag):
    listing = git("ls-tree", "-r", "--name-only", tag).stdout.split()
    return {name: json.loads(git("show", f"{tag}:{name}").stdout) for name in listing if name.endswith(".schema.json")}


# ---- the checker itself -----------------------------------------------------------

BASE = {"type": "object", "required": ["a"], "additionalProperties": True,
        "properties": {"a": {"type": "string", "maxLength": 10}, "b": {"enum": ["x", "y"]}}}


def changed(**edits):
    new = json.loads(json.dumps(BASE))
    for key, value in edits.items():
        target = new
        *parents, leaf = key.split("__")
        for parent in parents:
            target = target[parent]
        if value is None:
            del target[leaf]
        else:
            target[leaf] = value
    return new


@pytest.mark.parametrize("edits,message", [
    ({"additionalProperties": False}, "additionalProperties tightened"),
    ({"required": ["a", "b"]}, "'b' became required"),
    ({"properties__b": None}, "'b' removed"),
    ({"properties__b__enum": ["x"]}, "enum narrowed"),
    ({"properties__a__type": "integer"}, "type narrowed"),
    ({"properties__a__maxLength": 5}, "maxLength tightened"),
    ({"properties__a__pattern": "^a"}, "pattern changed"),
])
def test_checker_flags_breaking_changes(edits, message):
    assert any(message in item for item in breaking_changes(BASE, changed(**edits)))


@pytest.mark.parametrize("edits", [
    {"properties__c": {"type": "string"}},
    {"properties__b__enum": ["x", "y", "z"]},
    {"properties__a__type": ["string", "null"]},
    {"properties__a__maxLength": 20},
    {"required": []},
    {"description": "annotations are free"},
])
def test_checker_allows_compatible_changes(edits):
    assert breaking_changes(BASE, changed(**edits)) == []


def test_checker_allows_loosening_a_closed_contract():
    old = {**BASE, "additionalProperties": False}
    assert breaking_changes(old, BASE) == []


# ---- the repository ---------------------------------------------------------------

@pytest.mark.parametrize("name", SCHEMAS)
def test_schema_declares_its_class(name):
    document = json.loads((ROOT / name).read_text())
    if name in OPEN_ROOT_CLOSED_PARTS:
        assert document.get("additionalProperties") is True
        for part in OPEN_ROOT_CLOSED_PARTS[name]:
            assert document["$defs"][part]["additionalProperties"] is False, f"{name} $defs/{part} must stay closed"
        return
    expected = name in OPEN
    assert document.get("additionalProperties") is expected, (
        f"{name}: root additionalProperties must be {expected} (docs/compatibility.md)")
    if expected:
        assert document.get("x-kionga-policy") == "open"


def test_published_schemas_have_no_breaking_change():
    tag = release_tag()
    before = published(tag)
    problems = [f"{name}: deleted since {tag}" for name in before if not (ROOT / name).exists()]
    for name, old in before.items():
        if (ROOT / name).exists():
            problems += [f"{name} {item}" for item in breaking_changes(old, json.loads((ROOT / name).read_text()))]
    assert not problems, "breaking changes; add a new versioned schema instead:\n" + "\n".join(problems)


def test_open_contracts_stay_open_once_published():
    # Tightening an open ingest contract is the failure this policy prevents.
    tag = release_tag()
    for name in OPEN & set(published(tag)):
        assert json.loads((ROOT / name).read_text())["additionalProperties"] is True, name


def test_conditional_on_new_discriminator_only():
    old = {"type": "object", "additionalProperties": False, "required": ["type"],
           "properties": {"type": {"enum": ["legacy"]}}}
    guard = {"properties": {"type": {"enum": ["new"]}}}
    new = {**old, "if": guard, "then": {"required": ["extra"]}}
    assert not breaking_changes(old, new)
    assert breaking_changes(old, {**new, "if": old})
    assert breaking_changes(old, {**new, "else": {"required": ["extra"]}})
    assert breaking_changes({}, new)
    for key in ("type", "new_field"):
        exclusion = {"not": {"anyOf": [{"required": [key]}]}}
        assert bool(breaking_changes(old, {**new, "else": exclusion})) == (key == "type")
    for value in ("legacy", "new"):
        exclusion = {"properties": {"type": {"not": {"const": value}}}}
        assert bool(breaking_changes(old, {**new, "else": exclusion})) == (value == "legacy")


def test_checker_flags_newly_reachable_existing_condition():
    before = {"if": {"properties": {"type": {"enum": ["step.started"]}}},
              "then": {"required": ["plan_revision"]}}
    after = {**before, "if": {"properties": {"type": {"enum": ["step.started", "run.started"]}}}}
    assert breaking_changes(before, after)


def test_extend_guard_only_for_new_kinds():
    def schema(types, guarded):
        return {"type": "object", "required": ["type"], "properties": {"type": {"enum": types}},
                "if": {"properties": {"type": {"enum": guarded}}}, "then": {"required": ["step_id"]}}
    old = schema(["step", "legacy"], ["step"])
    assert not breaking_changes(old, schema(["step", "legacy", "added"], ["step", "added"]))
    assert breaking_changes(old, schema(["step", "legacy"], ["step", "legacy"]))
    assert breaking_changes(old, schema(["step", "legacy"], ["legacy"]))


def test_new_excluded_alternative_is_breaking():
    old = {"else": {"not": {"anyOf": [{"required": ["step_id"]}]}}}
    new = {"else": {"not": {"anyOf": [{"required": ["step_id"]}, {"required": ["attempt"]}]}}}
    assert breaking_changes(old, new)

def test_exclusions_and_added_branches_require_review():
    old = {"type": "object", "if": {"required": ["kind"]}}
    for key in ("then", "else", "not"):
        assert breaking_changes(old, {**old, key: {"required": ["new"]}})
    assert breaking_changes({"not": {"anyOf": [{"const": "one"}]}},
                            {"not": {"anyOf": [{"const": "two"}]}})

def test_new_container_constraints_require_review():
    for constraint in ({"anyOf": [{"type": "string"}]}, {"oneOf": [{"const": 1}]},
                       {"additionalProperties": {"type": "integer"}}, {"prefixItems": [{"const": 1}]},
                       {"patternProperties": {"a": {"const": 2}}}, {"dependentRequired": {"a": ["b"]}},
                       {"multipleOf": 2}, {"uniqueItems": True}, {"maxContains": 2}, {"minContains": 2},
                       {"items": {"type": "string"}}, {"contains": {"const": 1}},
                       {"propertyNames": {"pattern": "^a"}}):
        assert breaking_changes({}, constraint)
    assert breaking_changes({"$ref": "#/$defs/x"}, {"$ref": "#/$defs/y"})


def test_indirect_tightening_requires_review():
    for keyword in ("unevaluatedItems", "unevaluatedProperties"):
        assert breaking_changes({}, {keyword: False})
    assert breaking_changes({}, {"dependentSchemas": {"x": {"required": ["y"]}}})
    assert breaking_changes({"contains": True, "minContains": 0}, {"contains": True})
    old = {"oneOf": [{"const": 1}, {"const": 2}]}
    assert breaking_changes(old, {"oneOf": old["oneOf"] + [{"type": "integer"}]})
    assert breaking_changes(old, {"oneOf": [{"type": "integer"}, {"const": 2}]})
    assert not breaking_changes(old, old)


def test_more_matches_can_exceed_upper_bound():
    assert breaking_changes({"contains": {"const": 1}, "maxContains": 1},
                            {"contains": {}, "maxContains": 1})


def test_existing_exceptions_removed():
    assert breaking_changes({"patternProperties": {"^x": {}}, "additionalProperties": False},
                            {"additionalProperties": False})
    assert breaking_changes({"prefixItems": [True], "items": False}, {"items": False})


def test_removal_exposes_typed_additional_properties():
    restricted = {"additionalProperties": {"type": "integer"}}
    for key in ("properties", "patternProperties"):
        assert breaking_changes({**restricted, key: {"x": {}}}, restricted)


def test_typed_fallback_replaced_by_property():
    prior = {"additionalProperties": {"type": "integer"}}
    assert breaking_changes(prior, {**prior, "properties": {"x": {"type": "string"}}})


def test_property_can_overlap_a_pattern():
    prior = {"patternProperties": {"^x": {"type": "integer"}}}
    assert breaking_changes(prior, {**prior, "properties": {"x": {"const": 3}}})


def test_definition_widening_can_break_exclusions():
    ref = {"$ref": "#/$defs/match"}
    for rule in ({"oneOf": [ref, {"const": 2}]}, {"not": ref},
                 {"if": ref, "then": {"const": 1}},
                 {"maxContains": 1, "contains": ref}):
        old = {**rule, "$defs": {"match": {"enum": [1]}}}
        findings = breaking_changes(old, {**rule, "$defs": {"match": {"enum": [1, 2]}}})
        assert any("non-monotone constraints" in item for item in findings)
        assert not breaking_changes(old, old)
