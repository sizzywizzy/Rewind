import httpx

from .context import headers, proxy_url


def _inject(request):
    request.headers.update(headers())


async def _ainject(request):
    request.headers.update(headers())


def http_client(**kwargs):
    """httpx.Client aimed at the proxy that stamps each request with the current run and lane."""
    kwargs.setdefault("base_url", proxy_url() + "/v1")
    kwargs.setdefault("timeout", 600)
    return httpx.Client(event_hooks={"request": [_inject]}, **kwargs)


def async_http_client(**kwargs):
    kwargs.setdefault("base_url", proxy_url() + "/v1")
    kwargs.setdefault("timeout", 600)
    return httpx.AsyncClient(event_hooks={"request": [_ainject]}, **kwargs)


def client(**kwargs):
    """OpenAI client routed through the proxy."""
    from openai import OpenAI

    return OpenAI(base_url=proxy_url() + "/v1",
                  http_client=httpx.Client(event_hooks={"request": [_inject]}, timeout=600),
                  **kwargs)


def async_client(**kwargs):
    from openai import AsyncOpenAI

    return AsyncOpenAI(base_url=proxy_url() + "/v1",
                       http_client=httpx.AsyncClient(event_hooks={"request": [_ainject]}, timeout=600),
                       **kwargs)
