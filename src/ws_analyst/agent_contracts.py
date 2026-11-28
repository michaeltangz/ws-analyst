from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class WriterInput(BaseModel):
    run_id: int
    analysis: dict[str, Any]
    retry_errors: list[str] = Field(default_factory=list)


class MatcherInput(BaseModel):
    run_id: int
    competitor: dict[str, Any]
    candidates: list[dict[str, Any]]
    retry_error: str | None = None


class BlockPolicyInput(BaseModel):
    retailer_key: str
    status: int | None = None
    title: str = ''
    html: str = ''
    error: str = ''


class BlockPolicyOutput(BaseModel):
    hard_stop: bool
    retryable: bool
    stop_retailer: bool
    reason: str | None = None
    classifier: Literal['deterministic_policy'] = 'deterministic_policy'
