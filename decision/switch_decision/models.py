from typing import Literal

from pydantic import BaseModel, Field


class Agent(BaseModel):
    name: str
    description: str
    role: str | None = None


class Attachment(BaseModel):
    name: str
    kind: Literal["image", "file"]


class Message(BaseModel):
    sender: str
    sender_kind: Literal["person", "agent"] = "person"
    text: str
    # Who this message addressed by name (@mentions or targeted messages).
    addressed: list[str] = Field(default_factory=list)
    # The files posted with it. A post of files alone carries their names as
    # its text.
    attachments: list[Attachment] = Field(default_factory=list)


class Room(BaseModel):
    name: str
    instructions: str | None = None


class Incoming(BaseModel):
    sender: str
    text: str
    thread_id: str | None = None
    attachments: list[Attachment] = Field(default_factory=list)


class DecideRequest(BaseModel):
    room: Room
    message: Incoming
    agents: list[Agent]
    # The thread the message is in (oldest first), empty for a top-level message.
    thread: list[Message] = Field(default_factory=list)
    # Recent top-level messages in the room (oldest first).
    recent: list[Message] = Field(default_factory=list)
    # Per-request override of the configured threshold.
    confidence_threshold: float | None = Field(default=None, ge=0.0, le=1.0)


class DecideResponse(BaseModel):
    agent: str | None
    model_choice: str
    confidence: float
    threshold: float
    # How the pick was made: "threshold" (confidence >= threshold) or "lead"
    # (the top option leads the next one by at least min_lead).
    rule: Literal["threshold", "lead"] = "threshold"
    min_lead: float | None = None
    # The chosen option's probability minus the next option's, when the
    # backend scores every option.
    lead: float | None = None
    reason: str
    model: str
    # The backend that answered: the configured one, the per-request
    # override, or the fallback.
    backend: str
    # The answering backend's own call time.
    latency_ms: int
    # How the fallback race went: not_needed, won, lost or primary_failed;
    # None when the backend asked has no fallback.
    fallback: Literal["not_needed", "won", "lost", "primary_failed"] | None
    # The backend whose answer this is (the same as `backend`).
    answered_by: str
    # What the answering call cost, when its backend reports it.
    prompt_tokens: int | None
    output_tokens: int | None
