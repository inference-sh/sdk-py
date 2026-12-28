"""LLMInput.context_size default (32768) and override behaviour."""
from inferencesh import LLMInput


def _input(**kw):
    return LLMInput(text="hi", **kw)


def test_context_size_default_is_32768():
    assert _input().context_size == 32768


def test_context_size_default_in_json_schema():
    props = LLMInput.model_json_schema()["properties"]
    assert props["context_size"]["default"] == 32768


def test_context_size_explicit_override():
    assert _input(context_size=4096).context_size == 4096
