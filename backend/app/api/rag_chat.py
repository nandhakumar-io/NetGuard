"""Read-only Infrastructure RAG Chat API."""
from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import get_current_user, get_tenant_scope
from app.models.user import User
from app.services import rag_chat_service

router = APIRouter(prefix="/rag", tags=["rag"])


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(..., min_length=1, max_length=2000)


class RagChatRequest(BaseModel):
    question: str = Field(..., min_length=2, max_length=2000)
    history: list[ChatTurn] = Field(default_factory=list, max_length=10)
    device_id: uuid.UUID | None = None
    max_sources: int | None = Field(default=None, ge=1, le=25)


@router.get("/status")
def get_rag_status(_: User = Depends(get_current_user)):
    return rag_chat_service.get_rag_status()


@router.post("/chat")
def rag_chat(
    payload: RagChatRequest,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    if not settings.RAG_CHAT_ENABLED:
        raise HTTPException(status_code=404, detail="Infrastructure RAG chat is disabled.")

    return rag_chat_service.answer_infra_question(
        db,
        payload.question.strip(),
        history=[t.model_dump() for t in payload.history],
        tenant_id=tenant_id,
        device_id=payload.device_id,
        max_sources=payload.max_sources,
    )
