"""NetGuard AI Gateway API router (/ai).

Provides:
  - Authentication (via get_current_user / require_roles / get_tenant_scope)
  - Request routing (to LangGraph AI Orchestrator)
  - Rate limiting (HTTP 429 with Retry-After)
  - Bounded queue protection (HTTP 503 / 504)
"""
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
from app.services import ai_gateway, rag_chat_service

router = APIRouter(prefix="/ai", tags=["ai-gateway"])


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(..., min_length=1, max_length=2000)


class AIChatRequest(BaseModel):
    question: str = Field(..., min_length=2, max_length=2000)
    history: list[ChatTurn] = Field(default_factory=list, max_length=10)
    device_id: uuid.UUID | None = None
    max_sources: int | None = Field(default=None, ge=1, le=25)


class LocalLLMConfigRequest(BaseModel):
    provider: Literal["ollama", "local_openai", "none"]
    base_url: str = Field(default="http://llama-cpp:8080/v1", max_length=500)
    model: str = Field(default="Qwen3.5-9B", max_length=200)
    num_ctx: int = Field(default=8192, ge=1024, le=131072)
    timeout_seconds: float = Field(default=90.0, ge=5.0, le=300.0)


class LocalLLMTestRequest(BaseModel):
    provider: Literal["ollama", "local_openai"] = "local_openai"
    base_url: str = Field(..., min_length=4, max_length=500)


@router.get("/status")
def get_ai_status(_: User = Depends(get_current_user)):
    return ai_gateway.get_gateway_status()


@router.get("/gateway/metrics")
def get_ai_gateway_metrics(_: User = Depends(get_current_user)):
    return ai_gateway.get_gateway_metrics()


@router.get("/tools")
def get_ai_tools(_: User = Depends(get_current_user)):
    return ai_gateway.get_tool_catalog()


@router.get("/llm-config")
def get_ai_llm_config(_: User = Depends(get_current_user)):
    return rag_chat_service.get_local_llm_config()


@router.put("/llm-config")
def update_ai_llm_config(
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
    return {"config": saved, "status": ai_gateway.get_gateway_status()}


@router.post("/llm-test")
def test_ai_llm(
    payload: LocalLLMTestRequest,
    _: User = Depends(require_roles(UserRole.NETWORK_ADMIN)),
):
    return rag_chat_service.test_local_llm_connection(
        provider=payload.provider,
        base_url=payload.base_url,
    )


@router.post("/chat")
def ai_chat(
    payload: AIChatRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    tenant_id=Depends(get_tenant_scope),
):
    if not settings.AI_GATEWAY_ENABLED:
        raise HTTPException(status_code=404, detail="NetGuard AI Gateway is disabled.")

    user_key = str(getattr(current_user, "id", None) or getattr(current_user, "username", "anonymous"))
    try:
        return ai_gateway.route_chat_request(
            db,
            user_key=user_key,
            question=payload.question.strip(),
            history=[t.model_dump() for t in payload.history],
            tenant_id=tenant_id,
            device_id=payload.device_id,
            max_sources=payload.max_sources,
        )
    except ai_gateway.RateLimitExceededError as exc:
        raise HTTPException(
            status_code=429,
            detail=str(exc),
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )
    except ai_gateway.PromptInjectionBlockedError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ai_gateway.QueueFullError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except ai_gateway.QueueTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc))


class OutageSummaryConfigRequest(BaseModel):
    enabled: bool | None = None
    include_affected_links: bool | None = None
    include_downstream_devices: bool | None = None
    include_protocol_status: bool | None = None
    include_suggested_checks: bool | None = None
    notify_channel: bool | None = None
    attach_to_alert: bool | None = None
    cooldown_minutes: int | None = Field(default=None, ge=1, le=1440)
    custom_prompt: str | None = Field(default=None, max_length=1000)


@router.get("/outage-summary/config")
def get_outage_summary_config(_: User = Depends(get_current_user)):
    from app.services import ai_outage_summary_service

    return ai_outage_summary_service.get_config()


@router.put("/outage-summary/config")
def update_outage_summary_config(
    payload: OutageSummaryConfigRequest,
    _: User = Depends(require_roles(UserRole.NETWORK_ADMIN)),
):
    from app.services import ai_outage_summary_service

    return ai_outage_summary_service.save_config(payload.model_dump(exclude_unset=True))


@router.post("/outage-summary/test/{device_id}")
def test_outage_summary(
    device_id: uuid.UUID,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles(UserRole.NETWORK_ADMIN)),
):
    from app.models.device import Device
    from app.services import ai_outage_summary_service

    device = db.get(Device, device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found.")
    return ai_outage_summary_service.generate_outage_summary(
        db,
        device,
        reachability_summary="Test preview (no alert/notification dispatched)",
    )
