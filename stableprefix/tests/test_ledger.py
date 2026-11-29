from stableprefix import CapabilityLedger, Policy

NEW = {"name": "run_sql", "description": "Run a read-only SQL query.", "input_schema": {"type": "object"}}
API = ("anthropic", "anthropic-api", "claude-opus-5-5")
BEDROCK = ("anthropic", "bedrock", "claude-opus-5-5")
VERTEX = ("anthropic", "vertex-google-managed", "claude-opus-5-5")
OPENAI = ("openai", "openai-responses", "gpt-5.6")


def start(target, tools, **pol):
    led = CapabilityLedger(target, policy=Policy(**pol))
    led.add_tools(tools)
    first = led.plan_next_request(now=0)
    led.mark_sent(0)
    return led, first


def test_first_plan_is_rebuild_and_sorted(tools):
    led, p = start(API, list(reversed(tools)))
    assert p.rebuild and p.reason == "session start"
    assert [t["name"] for t in p.tools] == ["read_file", "write_file"]


def test_native_add_by_value_keeps_prefix(tools):
    led, first = start(API, tools)
    led.add_tools([NEW])
    p = led.plan_next_request(now=10)
    assert not p.rebuild and p.tools == first.tools
    block = p.native_blocks[0]["content"][0]
    assert block["type"] == "tool_addition" and block["tool"]["definition"]["name"] == "run_sql"
    assert "run_sql" in p.allowed_tools and "inline-tools-2026-09-15" in p.beta_headers


def test_bedrock_unknown_tool_falls_back_to_note(tools):
    led, first = start(BEDROCK, tools)
    led.add_tools([NEW])
    p = led.plan_next_request(now=10)
    assert not p.rebuild and not p.native_blocks and "run_sql" in p.notes[0]
    assert p.tools == first.tools


def test_bedrock_deferred_tool_added_by_reference(tools):
    led = CapabilityLedger(BEDROCK)
    led.add_tools(tools)
    led.add_tools([NEW], deferred=True)
    first = led.plan_next_request(now=0)
    led.mark_sent(0)
    assert any(t.get("defer_loading") for t in first.tools)
    assert "run_sql" not in first.allowed_tools
    led.enable_tool("run_sql")
    p = led.plan_next_request(now=5)
    assert p.native_blocks[0]["content"][0]["tool"] == {"type": "tool_reference", "name": "run_sql"}
    assert p.tools == first.tools and "run_sql" in p.allowed_tools


def test_removal_without_native_support_rebuilds(tools):
    led, _ = start(VERTEX, tools)                       # vertex removal is "conflicting" -> unsupported
    led.remove_tool("write_file")
    p = led.plan_next_request(now=5)
    assert p.rebuild and [t["name"] for t in p.tools] == ["read_file"]
    assert "write_file" not in p.allowed_tools


def test_permission_removal_always_rebuilds_when_not_native(tools):
    led, _ = start(VERTEX, tools, rebuild_on_removal=False)
    led.remove_tool("write_file", reason="permission")
    assert led.plan_next_request(now=5).rebuild


def test_removal_note_only_when_policy_allows(tools):
    led, _ = start(VERTEX, tools, rebuild_on_removal=False)
    led.remove_tool("write_file")
    p = led.plan_next_request(now=5)
    assert not p.rebuild and "no longer available" in p.notes[0] and "write_file" not in p.allowed_tools


def test_native_removal(tools):
    led, first = start(API, tools)
    led.remove_tool("write_file", reason="permission")
    p = led.plan_next_request(now=5)
    assert not p.rebuild and p.native_blocks[0]["content"][0]["type"] == "tool_removal"
    assert p.tools == first.tools


def test_too_many_pending_changes_rebuilds(tools):
    led, _ = start(BEDROCK, tools, max_pending_changes=2)
    for i in range(3):
        led.add_tools([{**NEW, "name": f"t{i}"}])
        p = led.plan_next_request(now=10 + i)
        led.mark_sent(10 + i)
    assert p.rebuild and "pending" in p.reason
    assert {"t0", "t1", "t2"} <= {t["name"] for t in p.tools}


def test_cold_cache_is_a_free_rebase(tools):
    led, _ = start(BEDROCK, tools)
    led.add_tools([NEW])
    p = led.plan_next_request(now=10_000)              # far past the 5 minute TTL
    assert p.rebuild and "rebase" in p.reason and not p.notes


def test_openai_masking(tools):
    led, first = start(OPENAI, tools)
    led.remove_tool("write_file")
    p = led.plan_next_request(now=5)
    assert not p.rebuild and p.tools == first.tools
    assert p.tool_choice["type"] == "allowed_tools"
    assert [t["name"] for t in p.tool_choice["tools"]] == ["read_file"]


def test_subagent_catalog_notes_and_persistence(tools):
    led, _ = start(API, tools)
    led.register_subagent("researcher", "Finds sources.")
    p = led.plan_next_request(now=5)
    assert "researcher" in p.notes[0] and led.listing("subagent") == {"researcher": "Finds sources."}
    clone = CapabilityLedger.from_dict(led.to_dict())
    assert clone.to_dict() == led.to_dict()
