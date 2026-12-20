"""Read-only Infrastructure RAG Chat API with zero-API-key Local LLM attachment."""
from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import get_current_user, get_tenant_scope, require_roles
from app.models.user import User, UserRole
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


class LocalLLMConfigRequest(BaseModel):
    provider: Literal["ollama", "local_openai", "none"]
    base_url: str = Field(default="http://host.docker.internal:11434", max_length=500)
    model: str = Field(default="", max_length=200)
    num_ctx: int = Field(default=8192, ge=1024, le=131072)
    timeout_seconds: float = Field(default=60.0, ge=5.0, le=300.0)


class LocalLLMTestRequest(BaseModel):
    provider: Literal["ollama", "local_openai"] = "ollama"
    base_url: str = Field(..., min_length=4, max_length=500)


@router.get("/status")
def get_rag_status(_: User = Depends(get_current_user)):
    return rag_chat_service.get_rag_status()


@router.get("/llm-config")
def get_local_llm_config(_: User = Depends(get_current_user)):
    return rag_chat_service.get_local_llm_config()


@router.put("/llm-config")
def update_local_llm_config(
    payload: LocalLLMConfigRequest,
    _: User = Depends(require_roles(UserRole.NETWORK_ADMIN)),
):
    try:
        saved = rag_chat_service.save_local_llm_config(
            provider=payload.provider,
            base_url=payload.base_url,
            model=payload.model,
            num_ctx=payload.num_ctx,
            timeout_seconds=payload.timeout_seconds,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"config": saved, "status": rag_chat_service.get_rag_status()}


@router.post("/llm-test")
def test_local_llm(
    payload: LocalLLMTestRequest,
    _: User = Depends(require_roles(UserRole.NETWORK_ADMIN)),
):
    return rag_chat_service.test_local_llm_connection(
        provider=payload.provider,
        base_url=payload.base_url,
    )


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
