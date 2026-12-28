"""ResponseTransformer.handle_reasoning: <think> / bare </think> handling."""

from inferencesh.models.llm import ResponseTransformer


class FakeTiming:
    def __init__(self):
        self.calls = []

    def start_reasoning(self):
        self.calls.append("start")

    def end_reasoning(self, tokens):
        self.calls.append(("end", tokens))


def feed(chunks, timing=None):
    t = ResponseTransformer()
    t.timing = timing
    for c in chunks:
        t.transform_chunk(c)
    return t


def test_bare_close_tag_splits_reasoning_from_response():
    t = feed(["plan ", "more</think>", "\n\nanswer"])
    assert t.state.reasoning == "plan more"
    assert t.state.response == "answer"
    assert t.state.state_changes["reasoning_started"] is True
    assert t.state.state_changes["reasoning_ended"] is True


def test_no_tags_is_all_response():
    t = feed(["hello ", "world"])
    assert t.state.reasoning is None
    assert t.state.response == "hello world"
    assert t.state.state_changes["reasoning_started"] is False


def test_open_tag_without_close_is_still_reasoning():
    t = feed(["<think>thinking"])
    assert t.state.reasoning == "thinking"
    assert t.state.response == ""
    assert t.state.state_changes["reasoning_ended"] is False


def test_bare_close_tag_split_across_chunks_is_not_early():
    t = feed(["plan</th"])
    assert t.state.reasoning is None
    assert t.state.response == "plan</th"
    t.transform_chunk("ink>done")
    assert t.state.reasoning == "plan"
    assert t.state.response == "done"


def test_explicit_open_tag_wins_over_bare_close():
    t = feed(["<think>a</think>b</think>c"])
    assert t.state.reasoning == "a"
    assert t.state.response == "b</think>c"


def test_timing_called_once_with_open_tag():
    timing = FakeTiming()
    feed(["<think>abcdefgh", "</think>", "x", "y"], timing)
    assert timing.calls == ["start", ("end", 2)]


def test_build_output_carries_reasoning_and_response():
    t = feed(["why</think>because"])
    _, out, _ = t.build_output()
    assert out.reasoning == "why"
    assert out.response == "because"
