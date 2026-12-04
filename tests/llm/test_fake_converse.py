from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

from firstline.llm.converse import ConverseRequest, ModelUsage, UserTurn
from firstline.llm.fake import FakeCall, FakeProvider, FakeTurn
from firstline.llm.types import LLMRefusal, LLMRejected, LLMRequest, LLMRetryable, Usage

KEY = ("investigate", "case-1")


def _req(case: str = "case-1", tag: str = "investigate@1") -> ConverseRequest:
    return ConverseRequest(
        model="m1",
        system="s",
        turns=(UserTurn("go"),),
        tools=(),
        max_tokens=100,
        effort="low",
        timeout_s=5.0,
        prompt_tag=tag,
        case_key=case,
    )


def test_fake_converse_cursor_ids_state_and_usage() -> None:
    fake = FakeProvider(
        {},
        turns={
            KEY: [
                FakeTurn(calls=(FakeCall("a", {"x": 1}), FakeCall("b"))),
                FakeTurn(calls=(FakeCall("c", id="dup"),), stop="max_tokens"),
                FakeTurn(text="done"),
            ]
        },
    )
    r0 = fake.converse(_req())
    assert [c.id for c in r0.turn.tool_calls] == ["fake-0-0", "fake-0-1"]
    assert r0.turn.tool_calls[0].arguments == {"x": 1}
    assert r0.turn.tool_calls[1].arguments == {}
    assert r0.turn.state == ("fake", 0)
    assert r0.stop == "tool_use"
    assert r0.usage == (ModelUsage("m1", Usage(100, 50)),)
    r1 = fake.converse(_req())
    assert r1.turn.tool_calls[0].id == "dup"
    assert r1.stop == "max_tokens"
    r2 = fake.converse(_req())
    assert (r2.turn.text, r2.stop, r2.turn.state) == ("done", "end_turn", ("fake", 2))
    # other cases have their own cursor; the tag version is ignored
    assert fake.converse(_req(tag="investigate@2")).turn.state == ("fake", 3)
    assert fake.converse(_req(case="other")).turn.state == ("fake", 0)
    assert fake.model_available("anything") is True
    assert fake.name == "fake"


def test_fake_converse_scripted_errors() -> None:
    u = (ModelUsage("m1", Usage(7, 3)),)
    fake = FakeProvider(
        {},
        turns={
            KEY: [
                FakeTurn(error="retryable"),
                FakeTurn(error="retryable_unbilled"),
                FakeTurn(error="rejected"),
                FakeTurn(error="refusal", usage=u),
                FakeTurn(text="ok"),
            ]
        },
    )
    with pytest.raises(LLMRetryable) as e1:
        fake.converse(_req())
    assert e1.value.maybe_billed is True
    with pytest.raises(LLMRetryable) as e2:
        fake.converse(_req())
    assert e2.value.maybe_billed is False
    with pytest.raises(LLMRejected):
        fake.converse(_req())
    with pytest.raises(LLMRefusal) as e4:
        fake.converse(_req())
    assert e4.value.usage == Usage(7, 3)
    assert e4.value.model_usage == u
    assert fake.converse(_req()).turn.text == "ok"


def test_fake_refusal_keeps_usage_per_model() -> None:
    # A model-less entry (as YAML scripts it) is stamped with the request's model.
    u = (ModelUsage("", Usage(7, 3)), ModelUsage("fallback-model", Usage(5, 2, 1)))
    fake = FakeProvider({}, turns={KEY: [FakeTurn(error="refusal", usage=u)]})
    with pytest.raises(LLMRefusal) as info:
        fake.converse(_req())
    assert info.value.model_usage == (
        ModelUsage("m1", Usage(7, 3)),
        ModelUsage("fallback-model", Usage(5, 2, 1)),
    )
    assert info.value.usage == Usage(12, 5, 1)


def test_fake_invalid_json_call() -> None:
    fake = FakeProvider({}, turns={KEY: [FakeTurn(calls=(FakeCall("t", invalid_json=True),))]})
    call = fake.converse(_req()).turn.tool_calls[0]
    assert call.arguments is None
    assert call.error == "arguments are not valid JSON"


def test_fake_block_waits_for_event() -> None:
    gate = threading.Event()
    fake = FakeProvider({}, turns={KEY: [FakeTurn(text="late", block=gate)]})
    out: list[str] = []
    t = threading.Thread(target=lambda: out.append(fake.converse(_req()).turn.text))
    t.start()
    t.join(0.2)
    assert t.is_alive() and out == []
    gate.set()
    t.join(5)
    assert out == ["late"]


def test_fake_records_requests() -> None:
    fake = FakeProvider({})
    r = _req()
    fake.converse(r)
    assert fake.converse_requests == [r]


def test_fake_past_script_end_turn() -> None:
    fake = FakeProvider({}, turns={KEY: [FakeTurn(text="a")]})
    fake.converse(_req())
    r = fake.converse(_req())
    assert r.stop == "end_turn" and r.turn.tool_calls == () and r.turn.text == ""


def test_fake_yaml_agent_turns_section(tmp_path: Path) -> None:
    p = tmp_path / "s.yaml"
    p.write_text(
        """
llm:
  - prompt: triage
    case: c1
    response: {text: hi}
investigate:
  - something: else
agent_turns:
  - prompt: investigate
    case: case-1
    turns:
      - calls:
          - {name: Read, arguments: {path: a.py}}
          - {name: Bad, invalid_json: true}
        usage: {input_tokens: 11, output_tokens: 5, cache_read_tokens: 2}
      - error: retryable_unbilled
      - text: done
        stop: end_turn
""",
        encoding="utf-8",
    )
    fake = FakeProvider.from_yaml(p)
    resp = fake.complete(LLMRequest("m", "s", [], 10, "low", "triage@1", "sha", "c1"))
    assert resp.text == "hi"
    r0 = fake.converse(_req())
    assert [c.name for c in r0.turn.tool_calls] == ["Read", "Bad"]
    assert r0.turn.tool_calls[1].error is not None
    assert r0.usage[0].usage == Usage(11, 5, 2, 0)
    assert r0.usage[0].model == "m1"
    with pytest.raises(LLMRetryable) as e:
        fake.converse(_req())
    assert e.value.maybe_billed is False
    assert fake.converse(_req()).turn.text == "done"


@pytest.mark.parametrize(
    ("turn", "message"),
    [
        ("{error: timeout}", "unknown error kind 'timeout'"),
        ("{text: done, stop: tool_calls}", "unknown stop 'tool_calls'"),
    ],
)
def test_fake_yaml_rejects_unknown_error_and_stop(tmp_path: Path, turn: str, message: str) -> None:
    """A misspelled scripted `error` or `stop` fails the load instead of reaching a run."""
    p = tmp_path / "s.yaml"
    p.write_text(
        f"agent_turns:\n  - prompt: investigate\n    case: c1\n    turns:\n      - {turn}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=message):
        FakeProvider.from_yaml(p)


def test_fake_cursor_is_safe_across_threads() -> None:
    """Calls from many threads (an abandoned call still running beside the next one) each take
    their own scripted turn: none is served twice or skipped."""
    n = 4096
    fake = FakeProvider(
        {}, turns={("investigate", "case-1"): [FakeTurn(text=str(i)) for i in range(n)]}
    )
    texts: list[str] = []
    lock = threading.Lock()
    start = threading.Barrier(8)

    def worker() -> None:
        start.wait()
        for _ in range(n // 8):
            text = fake.converse(_req()).turn.text
            with lock:
                texts.append(text)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # switch threads as often as possible, to expose a race
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
    finally:
        sys.setswitchinterval(interval)
    assert sorted(texts, key=int) == [str(i) for i in range(n)]
    assert len(fake.converse_requests) == n
