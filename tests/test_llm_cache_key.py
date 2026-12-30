"""cache_key is the conversation's stable id, set by the platform on each of
an agent's model calls. An app reads it from LLMInput; a field the model
does not declare would be dropped on validation."""

from inferencesh.models.llm import LLMInput


def test_cache_key_kept():
    inp = LLMInput.model_validate({"text": "hi", "cache_key": "chat-01"})
    assert inp.cache_key == "chat-01"


def test_cache_key_unset_is_none():
    assert LLMInput(text="hi").cache_key is None


def test_schema_declares_cache_key_optional():
    schema = LLMInput.model_json_schema()
    assert "cache_key" in schema["properties"]
    assert "cache_key" not in schema.get("required", [])
