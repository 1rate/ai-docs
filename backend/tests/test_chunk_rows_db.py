import os
import uuid

import pytest
from app.models.chunk import DocumentChunk
from app.models.document import Document
from app.models.enums import DocumentStatus, UserRole
from app.models.user import User
from sqlalchemy.exc import IntegrityError

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL not set",
)


@pytest.mark.asyncio
async def test_chunk_unique_document_index_on_real_pg(db_session) -> None:
    # I8: (document_id, chunk_index) is unique on the migrated schema.
    user = User(
        email=f"chunk-{uuid.uuid4()}@example.com",
        first_name="Ada",
        last_name="Lovelace",
        hashed_password="x",
        role=UserRole.admin,
    )
    db_session.add(user)
    await db_session.flush()
    document = Document(
        filename="f.txt",
        storage_key="k/f.txt",
        file_hash=uuid.uuid4().hex,
        size_bytes=1,
        mime_type="text/plain",
        status=DocumentStatus.ready,
        uploaded_by=user.id,
    )
    db_session.add(document)
    await db_session.flush()

    def chunk(index: int, point: uuid.UUID) -> DocumentChunk:
        return DocumentChunk(
            document_id=document.id,
            chunk_index=index,
            content="text",
            content_hash="0" * 64,
            qdrant_point_id=point,
            embedding_model="test",
        )

    db_session.add(chunk(0, uuid.uuid4()))
    await db_session.commit()

    db_session.add(chunk(0, uuid.uuid4()))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()
