import pytest

from stableprefix import canonical_json, lookup, normalize_text, normalize_usage, split_request
from stableprefix.matrix import UnknownTarget, ttl_seconds
from stableprefix.sections import first_changed_section
from stableprefix.usage import Pricing

from conftest import req


def test_canonical_json_is_order_and_unicode_stable():
    assert canonical_json({"b": 1, "a": "é"}) == canonical_json({"a": "é", "b": 1})


def test_normalize_text_line_endings():
    assert normalize_text("a\r\nb\rc") == "a\nb\nc"


def test_split_sections_and_cache_markers_ignored(tools):
    a = split_request(req(tools))
    tools[0]["cache_control"] = {"type": "ephemeral"}
    b = split_request(req(tools))
    assert [s.name for s in a.sections][:4] == ["model", "tool:read_file", "tool:write_file", "system"]
    assert first_changed_section(a, b) is None


def test_history_growth_is_not_a_change(tools):
    m1 = [{"role": "user", "content": "one"}]
    m2 = m1 + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "two"}]
    assert first_changed_section(split_request(req(tools, messages=m1)), split_request(req(tools, messages=m2))) is None


def test_tool_description_change_is_attributed(tools):
    a = split_request(req(tools))
    tools[1]["description"] = "Write a file. Agents: A, B"
    assert first_changed_section(a, split_request(req(tools))) == "tool:write_file"


def test_rewritten_history_is_a_change(tools):
    a = split_request(req(tools, messages=[{"role": "user", "content": "x"}, {"role": "assistant", "content": "y"}, {"role": "user", "content": "z"}]))
    b = split_request(req(tools, messages=[{"role": "user", "content": "SUMMARY"}, {"role": "user", "content": "z2"}]))
    assert first_changed_section(a, b) == "history"


def test_usage_normalization():
    u = normalize_usage({"cache_read_input_tokens": 900, "cache_creation": {"ephemeral_5m_input_tokens": 100},
                         "input_tokens": 20, "output_tokens": 5}, "anthropic")
    assert (u.cache_read, u.written, u.uncached_input, u.total_input) == (900, 100, 20, 1020)
    o = normalize_usage({"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 800}, "output_tokens": 3}, "openai-responses")
    assert (o.cache_read, o.uncached_input) == (800, 200)
    b = normalize_usage({"cacheReadInputTokens": 5, "cacheWriteInputTokens": 6, "inputTokens": 7, "outputTokens": 1}, "bedrock-converse")
    assert b.total_input == 18


def test_pricing_cost():
    p = Pricing(0.1, {"5m": 1.25})
    u = normalize_usage({"cache_read": 1000, "cache_write": {"5m": 100}, "uncached_input": 10, "output": 0}, "normalized")
    assert p.input_cost(u) == pytest.approx(100 + 125 + 10)


def test_matrix_lookup_and_support_semantics():
    api = lookup(("anthropic", "anthropic-api", "claude-opus-5-5"))
    vertex = lookup(("anthropic", "vertex-google-managed", "claude-opus-5-5"))
    assert api.supports("tool_changes.add_by_value")
    assert vertex.get("tool_changes.remove") == "conflicting"
    assert not vertex.supports("tool_changes.remove")
    assert api.cache_lifetime_seconds() == 300
    assert lookup(("openai", "openai-chat-completions", "anything")).get("id") == "openai.chat-completions"
    with pytest.raises(UnknownTarget):
        lookup(("nope", "x", "y"))
    assert ttl_seconds("12h") == 43200
