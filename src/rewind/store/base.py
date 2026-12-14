from abc import ABC, abstractmethod
from typing import Iterator

from pydantic import BaseModel, Field


class Run(BaseModel):
    id: str
    parent_run_id: str | None = None
    fork_step: int | None = None
    fork_lane: str | None = None
    created_at: str
    status: str = "running"
    mode: str = "record"
    git_sha: str | None = None
    tags: dict = Field(default_factory=dict)
    spec: dict = Field(default_factory=dict)
    output_hash: str | None = None


class Step(BaseModel):
    run_id: str
    lane: str = "main"
    seq: int
    kind: str
    name: str | None = None
    request_hash: str
    response_hash: str | None = None
    started_at: str
    latency_ms: float | None = None
    ttft_ms: float | None = None
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    source: str = "live"
    error: str | None = None


class TraceStore(ABC):
    @abstractmethod
    def create_run(self, **fields) -> Run: ...

    @abstractmethod
    def get_run(self, run_id: str) -> Run | None: ...

    @abstractmethod
    def append_step(self, run_id: str, lane: str, **fields) -> Step: ...

    @abstractmethod
    def get_step(self, run_id: str, lane: str, seq: int) -> Step | None: ...

    @abstractmethod
    def iter_steps(self, run_id: str) -> Iterator[Step]: ...

    @abstractmethod
    def put_blob(self, data: bytes) -> str: ...

    @abstractmethod
    def get_blob(self, sha: str) -> bytes: ...
