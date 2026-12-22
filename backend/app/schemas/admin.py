import uuid
from datetime import datetime
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, Field, field_validator

from app.models.enums import DocumentStatus, UserRole
from app.schemas.user import UserRead


class AdminUserUpdate(BaseModel):
    role: Optional[UserRole] = None
    is_active: Optional[bool] = None

    @field_validator("role", "is_active")
    @classmethod
    def reject_explicit_null(cls, value):
        if value is None:
            raise ValueError("null is not allowed; omit the field to keep the current value")
        return value


class UserListResponse(BaseModel):
    items: list[UserRead]
    total: int
    page: int
    page_size: int


class AdminStats(BaseModel):
    documents_by_status: dict[str, int]
    chunks: int
    chats: int
    messages: int
    active_users: int


class CostBucket(BaseModel):
    key: str
    currency: Optional[str]
    total: Decimal
    messages: int


class AdminCosts(BaseModel):
    by_model: list[CostBucket]
    by_day: list[CostBucket]
    by_user: list[CostBucket]
    without_cost: int


class IndexStatusItem(BaseModel):
    document_id: uuid.UUID
    filename: str
    status: DocumentStatus
    embedding_model: Optional[str]
    sparse_model: Optional[str]
    qdrant_collection: Optional[str]
    chunk_count: int
    indexed_at: Optional[datetime]
    error_message: Optional[str]


class AdminIndexStatus(BaseModel):
    current_model: str
    current_sparse_model: str
    current_collection: str
    collection_problem: Optional[str] = None
    items: list[IndexStatusItem]
    total: int


class ReindexRequest(BaseModel):
    document_ids: list[uuid.UUID] = Field(min_length=1, max_length=100)
    target_model: Optional[str] = None


class ReindexResponse(BaseModel):
    scheduled: list[uuid.UUID]
