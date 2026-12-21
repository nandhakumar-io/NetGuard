import datetime
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class AlertIgnoreRuleCreate(BaseModel):
    device_id: uuid.UUID
    category: str = Field(max_length=128)
    interface_name: str | None = Field(default=None, max_length=128)
    reason: str = Field(max_length=2000)

    @field_validator("category")
    @classmethod
    def normalize_category(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("An alert category is required.")
        return value

    @field_validator("interface_name")
    @classmethod
    def normalize_interface_name(cls, value: str | None) -> str | None:
        return value.strip() or None if value is not None else None

    @field_validator("reason")
    @classmethod
    def strip_reason(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def validate_scope(self):
        if not self.reason:
            raise ValueError("A reason is required to ignore alerts.")
        if self.interface_name and self.category != "Interface Down":
            raise ValueError("An interface name can only be used with the Interface Down category.")
        return self


class AlertIgnoreRuleRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    device_id: uuid.UUID
    device_hostname: str | None = None
    category: str
    interface_name: str | None = None
    reason: str
    enabled: bool
    created_by: str
    created_at: datetime.datetime | None = None
    disabled_by: str | None = None
    disabled_at: datetime.datetime | None = None
