"""What an LLM request carries for sampling and output length: what the
caller set, then what the app declares for its model, and nothing generic.

LLMInput once defaulted temperature 0.7, top_p 0.95 and max_tokens 64000.
Apps forwarded every non-None value, so those fallbacks reached providers as
if someone had set them (a 64k cap cut DeepSeek V4.1 Flash's reasoning, whose
real limit is 393216), and the input schema carried them into every agent.
"""

from typing import Any, Dict, List

import pytest
from pydantic import ValidationError

from inferencesh import SAMPLING_FIELDS, output_token_limit, sampling_params
from inferencesh.models.llm import LLMInput, ResponseTransformer, stream_generate


class TestNoFallbackDefaults:
    def test_unset_sampling_and_length_are_none(self):
        inp = LLMInput(text="hi")
        for name in SAMPLING_FIELDS + ("max_tokens",):
            assert getattr(inp, name) is None, name

    def test_schema_declares_no_default(self):
        props = LLMInput.model_json_schema()["properties"]
        for name in SAMPLING_FIELDS + ("max_tokens",):
            assert "default" not in props[name] or props[name]["default"] is None, name

    def test_not_required(self):
        required = set(LLMInput.model_json_schema().get("required", []))
        assert not required & set(SAMPLING_FIELDS + ("max_tokens",))

    def test_limits_still_apply(self):
        with pytest.raises(ValidationError):
            LLMInput(text="hi", temperature=1.5)
        with pytest.raises(ValidationError):
            LLMInput(text="hi", max_tokens=0)


class TestSamplingParams:
    def test_unset_field_is_not_sent(self):
        assert sampling_params(LLMInput(text="hi")) == {}

    def test_set_field_is_sent(self):
        got = sampling_params(LLMInput(text="hi", temperature=0.2, top_k=0, seed=7, stop=["END"]))
        assert got == {"temperature": 0.2, "top_k": 0, "seed": 7, "stop": ["END"]}

    def test_zero_is_a_value(self):
        assert sampling_params(LLMInput(text="hi", temperature=0.0)) == {"temperature": 0.0}

    def test_declared_model_default_is_sent(self):
        got = sampling_params(LLMInput(text="hi"), {"temperature": 0.6, "top_p": 0.95})
        assert got == {"temperature": 0.6, "top_p": 0.95}

    def test_caller_value_wins_over_model_default(self):
        got = sampling_params(LLMInput(text="hi", temperature=0.1), {"temperature": 0.6, "top_p": 0.95})
        assert got == {"temperature": 0.1, "top_p": 0.95}

    def test_explicit_null_is_unset(self):
        inp = LLMInput.model_validate({"text": "hi", "temperature": None})
        assert sampling_params(inp, {"temperature": 1.0}) == {"temperature": 1.0}

    def test_empty_stop_is_unset(self):
        assert sampling_params(LLMInput(text="hi", stop=[])) == {}

    def test_fields_narrow(self):
        inp = LLMInput(text="hi", temperature=0.3, seed=1)
        assert sampling_params(inp, fields=("temperature",)) == {"temperature": 0.3}

    def test_defaults_outside_fields_are_ignored(self):
        assert sampling_params(LLMInput(text="hi"), {"bogus": 1}) == {}


class TestOutputTokenLimit:
    def test_unset_is_the_model_max(self):
        assert output_token_limit(LLMInput(text="hi"), 393216) == 393216

    def test_unset_and_unknown_is_none(self):
        assert output_token_limit(LLMInput(text="hi")) is None

    def test_set_is_sent(self):
        assert output_token_limit(LLMInput(text="hi", max_tokens=1000), 393216) == 1000
        assert output_token_limit(LLMInput(text="hi", max_tokens=1000)) == 1000

    def test_set_is_capped_at_the_model_max(self):
        assert output_token_limit(LLMInput(text="hi", max_tokens=500000), 393216) == 393216


class _FakeLlama:
    def __init__(self):
        self.kwargs: Dict[str, Any] = {}

    def create_chat_completion(self, **kwargs):
        self.kwargs = kwargs
        yield {"choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


def _run(**kw) -> Dict[str, Any]:
    model = _FakeLlama()
    list(stream_generate(model=model, messages=[{"role": "user", "content": "hi"}],
                         transformer=ResponseTransformer(), **kw))
    return model.kwargs


class TestStreamGenerate:
    def test_unset_sampling_is_left_to_llamacpp(self):
        sent = _run()
        for name in ("temperature", "top_p", "stop"):
            assert name not in sent

    def test_none_from_an_unset_input_is_not_sent(self):
        inp = LLMInput(text="hi")
        sent = _run(temperature=inp.temperature, top_p=inp.top_p, kwargs={"top_k": inp.top_k})
        for name in ("temperature", "top_p", "top_k"):
            assert name not in sent

    def test_model_defaults_through_kwargs(self):
        inp = LLMInput(text="hi", temperature=0.2)
        sent = _run(kwargs=sampling_params(inp, {"temperature": 0.6, "top_k": 20}))
        assert sent["temperature"] == 0.2 and sent["top_k"] == 20
