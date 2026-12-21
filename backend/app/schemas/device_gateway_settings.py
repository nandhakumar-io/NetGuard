from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.device_gateway_settings import MAX_CONFIGURABLE_POLL_CONCURRENCY


class SnmpPollingSettingsRead(BaseModel):
    max_concurrent_polls: int
    effective_max_concurrent_polls: int
    updated_by: str | None = None
    updated_at: datetime | None = None


class SnmpPollingSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_concurrent_polls: int = Field(ge=1, le=MAX_CONFIGURABLE_POLL_CONCURRENCY)
