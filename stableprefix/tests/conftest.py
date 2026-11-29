import pytest

TOOLS = [
    {"name": "read_file", "description": "Read a file.", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "write_file", "description": "Write a file.", "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
]


@pytest.fixture
def tools():
    import copy
    return copy.deepcopy(TOOLS)


def req(tools, system="You are a coding assistant.", messages=None, **kw):
    r = {"model": "claude-opus-5-5", "tools": tools, "system": system,
         "messages": messages or [{"role": "user", "content": "hi"}]}
    r.update(kw)
    return r
