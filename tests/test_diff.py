from conftest import agent, record_headers, replay_headers
from rewind.diff import align, describe, diff_runs, first_divergence, render, request_diff


def test_align_is_an_lcs():
    ops = align(list("abcde"), list("abxde"))
    assert [op for op, _, _ in ops].count("same") == 4
    assert ("del", 2, None) in ops and ("ins", None, 2) in ops

    ops = align(list("abc"), list("abcdd"))
    assert ops == [("same", 0, 0), ("same", 1, 1), ("same", 2, 2), ("ins", None, 3), ("ins", None, 4)]
    assert align([], list("ab")) == [("ins", None, 0), ("ins", None, 1)]
    assert [op for op, _, _ in align(list("xabc"), list("abc"))] == ["del", "same", "same", "same"]


def test_request_diff_names_the_changed_message():
    old = {"model": "m", "temperature": 0, "messages": [
        {"role": "system", "content": "You are a strict critic.\nReject weak drafts."},
        {"role": "user", "content": "draft"}]}
    new = {"model": "m", "temperature": 0.5, "messages": [
        {"role": "system", "content": "You are a constructive critic.\nReject weak drafts."},
        {"role": "user", "content": "draft"},
        {"role": "user", "content": "one more thing"}]}
    lines = request_diff(old, new)
    assert "temperature: 0 -> 0.5" in lines
    assert "messages[0] (system): 1 line changed" in lines
    assert "- You are a strict critic." in lines and "+ You are a constructive critic." in lines
    assert any(l.startswith("+ messages[2] (user)") for l in lines)
    assert not any("Reject weak drafts" in l for l in lines)


def test_describe_cause():
    sys_a = {"messages": [{"role": "system", "content": "a"}]}
    sys_b = {"messages": [{"role": "system", "content": "b"}]}
    assert describe(sys_a, sys_b) == "system prompt"

    call = {"role": "assistant", "tool_calls": [{"id": "call_1", "function": {"name": "search_assets"}}]}
    old = {"messages": [call, {"role": "tool", "tool_call_id": "call_1", "content": "3 assets"}]}
    new = {"messages": [call, {"role": "tool", "tool_call_id": "call_1", "content": "0 assets"}]}
    assert describe(old, new) == "tool result: search_assets"
    assert describe({"tool": "search", "arguments": {"q": 1}}, {"tool": "search", "arguments": {"q": 2}}) == "tool args: search"


def test_identical_runs(proxy):
    agent(proxy, record_headers("run_a"), steps=3)
    agent(proxy, replay_headers("run_b", "run_a"), steps=3)
    store = proxy.app.state.store
    d = diff_runs(store, "run_a", "run_b")
    assert first_divergence(d) is None
    text = render(d)
    assert "lane main: identical (3 steps)" in text and "3/3 steps identical" in text


def test_diff_parent_and_fork(proxy):
    agent(proxy, record_headers("run_a"), steps=5)
    store = proxy.app.state.store
    store.create_run(id="run_f", mode="fork", parent_run_id="run_a",
                     spec={"edit": {"at": 2, "lane": "main", "system": "You are a constructive critic."}})
    agent(proxy, record_headers("run_f"), steps=5)

    d = diff_runs(store, "run_a", "run_f")
    assert first_divergence(d) == ("main", 2, "system prompt")
    text = render(d)
    assert "lane main: first divergence at step 2" in text
    assert "step 2  llm gpt-4o-mini" in text
    assert "messages[0] (system): 1 line changed" in text
    assert "steps 3-4: different (2 live calls" in text
    assert "2/5 steps identical" in text


def test_diff_runs_of_different_length(proxy):
    agent(proxy, record_headers("run_a"), steps=3)
    agent(proxy, record_headers("run_b"), steps=5)
    d = diff_runs(proxy.app.state.store, "run_a", "run_b")
    lane = d["lanes"][0]
    assert lane["first"] == 3 and lane["what"] == "extra step"
    assert d["summary"]["identical"] == 3 and d["summary"]["total"] == 5
    assert d["summary"]["token_delta"] > 0
