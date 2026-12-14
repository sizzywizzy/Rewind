"""A small research agent: two personas draft in parallel lanes, a critic reviews.

Try it offline against the fake upstream:

    python -m rewind.testing 9999
    rewind proxy --port 8787 --upstream http://127.0.0.1:9999/v1
    python examples/minimal_agent.py
    rewind runs
    rewind replay <run> -- python examples/minimal_agent.py
"""
import os
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

import rewind

MODEL = os.environ.get("MODEL", "gpt-4o-mini")
CRITIC_PROMPT = "You are a strict critic. Reject drafts that are vague."

rewind.init(proxy=os.environ.get("REWIND_PROXY", "http://localhost:8787"))
http = rewind.http_client(headers={"Authorization": f"Bearer {os.environ.get('OPENAI_API_KEY', 'none')}"})


def llm(system, user):
    r = http.post("/chat/completions", json={
        "model": MODEL,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    })
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


@rewind.tool
def search_filings(query: str) -> list[dict]:
    return [{"title": f"{query} annual report", "year": 2024}]


@rewind.tool(side_effect=True)
def publish(text: str) -> str:
    print("published:", text[:60])
    return "ok"


def draft(persona, topic):
    with rewind.lane(f"persona-{persona}"):
        sources = search_filings(topic)
        return llm(f"You are {persona}.", f"Write about {topic} using {sources}")


def main(topic="battery supply chains"):
    with rewind.run(tags={"agent": "minimal"}) as run:
        with ThreadPoolExecutor() as pool:
            jobs = [pool.submit(copy_context().run, draft, p, topic) for p in ("analyst", "skeptic")]
            drafts = [j.result() for j in jobs]
        with rewind.lane("critic"):
            verdict = llm(CRITIC_PROMPT, "\n---\n".join(drafts))
        publish(verdict)
        run.set_output({"verdict": verdict})
        print(run.id, verdict)


if __name__ == "__main__":
    main()
