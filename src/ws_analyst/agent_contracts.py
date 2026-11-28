from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


class WriterInput(BaseModel):
    run_id: int
    analysis: dict[str, Any]
    retry_errors: list[str] = Field(default_factory=list)
    reviewer_feedback: list[str] = Field(default_factory=list)


class MatcherInput(BaseModel):
    run_id: int
    competitor: dict[str, Any]
    candidates: list[dict[str, Any]]
    retry_error: str | None = None


class ExtractorInput(BaseModel):
    run_id: int
    retailer_name: str
    source_url: str
    page_text: str
    links_text: str
    embedded_text: str
    retry_error: str | None = None


class ReviewerInput(BaseModel):
    run_id: int
    review_attempt: int
    review_text: str
    evidence_manifest: dict[str, Any]


class ReviewFailure(BaseModel):
    section: str
    claim: str
    failure_reason: str
    required_correction: str
    supporting_evidence_refs: list[str] = Field(default_factory=list)
    writer_fixable: bool = True

    @model_validator(mode='after')
    def failure_must_require_correction(self):
        text = f'{self.failure_reason} {self.required_correction}'.lower()
        if 'no correction needed' in text or 'not a failure' in text or 'no failure here' in text:
            raise ValueError('review failure entries must identify an actual failure requiring correction')
        return self


class ReviewResult(BaseModel):
    status: Literal['pass', 'fail']
    claims_checked: int = Field(ge=0)
    failures: list[ReviewFailure] = Field(default_factory=list)

    @model_validator(mode='after')
    def fail_requires_failure_details(self):
        if self.status == 'fail' and not self.failures:
            raise ValueError('review status fail requires at least one failure')
        if self.status == 'pass' and self.failures:
            raise ValueError('review status pass cannot include failures')
        return self


class WeeklyRunResult(BaseModel):
    status: Literal['completed', 'degraded', 'failed']
    run_id: int
    completed_steps: list[str]
    failed_step: str | None = None
    failure_class: str | None = None
    brief_artifact_ref: str | None = None
    review_attempts: int = 0
    total_tokens: int = 0
    total_cost_usd: float = 0.0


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
