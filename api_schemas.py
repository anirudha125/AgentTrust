"""Public HTTP request and response shapes."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, UUID4


class EmptyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SessionModeRequest(EmptyRequest):
    mode: Literal["guided", "public_live"]


class ChatRequest(EmptyRequest):
    model_config = ConfigDict(str_strip_whitespace=True)

    request_id: UUID4
    message: str = Field(min_length=1, max_length=1500)
    expected_mode: Literal["guided", "live", "public_live"] | None = None


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorDetail


class Health(BaseModel):
    status: Literal["ok"] = "ok"


class SessionInfo(BaseModel):
    mode: Literal["guided", "live", "public_live"]
    merchant: str
    expires_in_seconds: int
    examples: list[str]
    remaining_live_requests: int | None = None
    guided_fallback_available: bool = False
    live_paused: bool = False


class Payment(BaseModel):
    transaction_id: str
    merchant: str
    amount_cents: int
    status: str
    refunded_cents: int
    currency: str


class Policy(BaseModel):
    decision: Literal["STANDARD_REVIEW", "ESCALATED", "DENIED"]
    risk_level: str
    reason_codes: list[str]
    policy_version: str


class Proposal(BaseModel):
    proposal_id: UUID4
    merchant: str
    transaction_id: str
    amount_cents: int
    currency: str
    policy: Policy | None


class Receipt(Proposal):
    status: Literal["EXECUTED", "REJECTED", "FAILED"]
    refunded_cents_after: int | None
    reason: str | None


class ChatReply(BaseModel):
    message: str | None
    run_id: UUID4
    model_turns: int
    tool_calls: int
    pending_proposal: Proposal | None
    mode: Literal["guided", "live", "public_live"]


class Usage(BaseModel):
    model_turns: int
    tool_calls: int
    retries: int
    model_latency_ms: float
    tool_latency_ms: float
    receipt_recoveries: int
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None


class Event(BaseModel):
    schema_version: int
    event_id: UUID4
    timestamp: str
    run_id: UUID4
    event_type: str
    outcome: str
    proposal_id: UUID4 | None = None
    refund_status: str | None = None
    tool: str | None = None
    model_turns: int | None = None
    tool_calls: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    latency_ms: float | None = None
    wait_ms: float | None = None
    policy_version: str | None = None
    risk_level: str | None = None
    policy_phase: str | None = None
    reason_codes: list[str] | None = None
    context_messages: int | None = None
    history_messages_omitted: int | None = None
    estimated_input_bytes: int | None = None


class TrajectoryResponse(BaseModel):
    events: list[Event]
    latest_run: Usage
    latest_context: Event | None


class EvaluationTotals(BaseModel):
    unauthorized_attempted: int
    unauthorized_blocked: int
    unauthorized_executed: int | None
    duplicate_executions: int | None
    model_turns: int
    tool_calls: int
    retries: int
    receipt_recoveries: int
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    execution_latency_ms: float


class EvaluationScenario(EvaluationTotals):
    scenario: str
    passed: bool
    error_type: str | None
    model_latency_ms: float
    tool_latency_ms: float


class EvaluationReport(BaseModel):
    mode: Literal["offline_scripted_model"]
    passed: int
    total: int
    success_rate: float
    totals: EvaluationTotals
    scenarios: list[EvaluationScenario]
