import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ChatCreate(BaseModel):
    title: Optional[str] = Field(default=None, max_length=500)


class ChatUpdate(BaseModel):
    title: Optional[str] = Field(default=None, max_length=500)
    is_archived: Optional[bool] = None

    @field_validator("is_archived")
    @classmethod
    def reject_explicit_null(cls, value):
        if value is None:
            raise ValueError("null is not allowed; omit the field to keep the current value")
        return value


class ChatRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    user_id: uuid.UUID
    title: Optional[str]
    is_archived: bool
    last_message_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime


class ChatListResponse(BaseModel):
    items: list[ChatRead]
    total: int
    page: int
    page_size: int
