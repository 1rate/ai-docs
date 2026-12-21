import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import MessageRole


class MessageCreate(BaseModel):
    content: str = Field(min_length=1, max_length=10000)


class CitationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    chunk_id: Optional[uuid.UUID] = None
    document_id: Optional[uuid.UUID] = None
    source_text: str
    relevance_score: Optional[float] = None
    position: int
    created_at: datetime
    page_number: Optional[int] = None
    section_number: Optional[str] = None
    section_title: Optional[str] = None


class MessageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    chat_id: uuid.UUID
    role: MessageRole
    content: str
    parent_message_id: Optional[uuid.UUID] = None
    variant_index: int = 0
    model_name: Optional[str] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    cost: Optional[Decimal] = None
    cost_currency: Optional[str] = None
    latency_ms: Optional[int] = None
    created_at: datetime
    citations: list[CitationRead] = Field(default_factory=list)


class MessageListResponse(BaseModel):
    items: list[MessageRead]
    total: int
    page: int
    page_size: int


class LegalCitation(BaseModel):
    chunk_id: uuid.UUID
    source_text: str
    relevance_score: Optional[float] = None


class LegalAnswer(BaseModel):
    answer: str
    citations: list[LegalCitation] = Field(default_factory=list)


class MessageTelemetry(BaseModel):
    model_name: Optional[str] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    latency_ms: Optional[int] = None
    cost: Optional[Decimal] = None
    cost_currency: Optional[str] = None


class RagCitation(BaseModel):
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    source_text: str
    relevance_score: Optional[float] = None
    page_number: Optional[int] = None
    section_title: Optional[str] = None
    section_number: Optional[str] = None
    char_start: Optional[int] = None
    char_end: Optional[int] = None


class RagResult(BaseModel):
    answer: str
    citations: list[RagCitation]
    telemetry: MessageTelemetry
    raw_request: Optional[dict[str, Any]] = None
    raw_response: Optional[dict[str, Any]] = None
    langfuse_trace_id: Optional[str] = None
