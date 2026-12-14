import json
import random
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from rewind.canonical import canonical_request, canonical_tool_call, dumps, hash_request

GOLDEN = json.loads((Path(__file__).parent / "golden" / "cases.json").read_text())


@pytest.mark.parametrize("case", GOLDEN["equal"], ids=lambda c: c["name"])
def test_golden_equal(case):
    assert hash_request(case["a"]) == hash_request(case["b"])


@pytest.mark.parametrize("case", GOLDEN["different"], ids=lambda c: c["name"])
def test_golden_different(case):
    assert hash_request(case["a"]) != hash_request(case["b"])


def test_scrubbers():
    rule = [(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", "<TIMESTAMP>")]
    a = {"model": "m", "messages": [{"role": "system", "content": "Now: 2025-01-02T03:04:05"}]}
    b = {"model": "m", "messages": [{"role": "system", "content": "Now: 2026-11-30T23:59:59"}]}
    assert hash_request(a) != hash_request(b)
    assert hash_request(a, rule) == hash_request(b, rule)
    assert "<TIMESTAMP>" in canonical_request(a, rule)["messages"][0]["content"]


def test_tool_call_ignores_argument_order():
    a = canonical_tool_call("search", {"query": "x", "limit": 3})
    b = canonical_tool_call("search", {"limit": 3, "query": "x"})
    assert dumps(a) == dumps(b)
    assert dumps(a) != dumps(canonical_tool_call("search", {"query": "y", "limit": 3}))


def test_rejects_nan():
    with pytest.raises(ValueError):
        hash_request({"model": "m", "temperature": float("nan"), "messages": []})


json_values = st.recursive(
    st.none() | st.booleans() | st.integers(-10**6, 10**6) | st.text(max_size=20)
    | st.floats(allow_nan=False, allow_infinity=False, width=32),
    lambda children: st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=8), children, max_size=4),
    max_leaves=15,
)
messages = st.lists(
    st.fixed_dictionaries({"role": st.sampled_from(["system", "user", "assistant"]), "content": st.text(max_size=40)}),
    max_size=5,
)
requests = st.fixed_dictionaries(
    {"model": st.text(min_size=1, max_size=10), "messages": messages},
    optional={"temperature": st.floats(0, 2), "seed": st.integers(0, 100), "extra": json_values,
              "user": st.text(max_size=5), "stream": st.booleans()},
)


def shuffled(value, rng):
    if isinstance(value, dict):
        items = [(k, shuffled(v, rng)) for k, v in value.items()]
        rng.shuffle(items)
        return dict(items)
    if isinstance(value, list):
        return [shuffled(v, rng) for v in value]
    return value


@given(requests)
def test_idempotent(body):
    once = canonical_request(body)
    assert canonical_request(once) == once


@given(requests, st.integers())
def test_key_order_never_matters(body, seed):
    assert hash_request(shuffled(body, random.Random(seed))) == hash_request(body)


@given(requests, messages)
def test_any_message_change_changes_hash(body, other):
    if other != body["messages"]:
        assert hash_request({**body, "messages": other}) != hash_request(body)
