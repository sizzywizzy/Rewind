import httpx

# USD per 1M tokens (input, output). Override with `rewind price`.
PRICES = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gemini-2.0-flash": (0.10, 0.40),
}

_HOP = {"host", "content-length", "accept-encoding", "connection", "transfer-encoding"}


def make_client():
    return httpx.AsyncClient(
        timeout=httpx.Timeout(600, connect=10),
        limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
    )


def forward_headers(headers):
    """Client headers minus hop-by-hop and Rewind control headers. Never persisted."""
    return {
        k: v for k, v in headers.items()
        if k.lower() not in _HOP and not k.lower().startswith("x-rewind-")
    }


def cost_usd(model, prompt_tokens, output_tokens, overrides=None):
    if not model or prompt_tokens is None:
        return None
    prices = {**PRICES, **{k: tuple(v) for k, v in (overrides or {}).items()}}
    match = max((p for p in prices if model.startswith(p)), key=len, default=None)
    if match is None:
        return None
    inp, out = prices[match]
    return (prompt_tokens * inp + (output_tokens or 0) * out) / 1e6
