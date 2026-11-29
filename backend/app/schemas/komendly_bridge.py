"""Komendly voice bridge request/response schemas (contract v1)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class KomendlyLeadIn(BaseModel):
    external_id: str = Field(min_length=1, max_length=255)
    business_name: str = Field(min_length=1, max_length=255)
    phone: str = Field(max_length=40)
    email: str | None = Field(default=None, max_length=320)
    website: str | None = Field(default=None, max_length=500)
    niche: str | None = Field(default=None, max_length=200)
    city: str | None = Field(default=None, max_length=200)
    timezone: str | None = Field(default=None, max_length=64)
    gift_url: str | None = Field(default=None, max_length=1000)
    reason: Literal["cold", "callback_requested"] = "cold"


class KomendlyLeadsRequest(BaseModel):
    leads: list[KomendlyLeadIn] = Field(max_length=50)


class KomendlyLeadResult(BaseModel):
    external_id: str
    accepted: bool
    reason: str


class KomendlyLeadsResponse(BaseModel):
    results: list[KomendlyLeadResult]


class KomendlyEventOut(BaseModel):
    id: int
    external_id: str | None
    type: str
    email: str | None
    detail: str | None
    call_id: str | None
    delivery: Literal["sms", "email"] | None = None
    sms_phone: str | None = None
    at: datetime


class KomendlyEventsResponse(BaseModel):
    events: list[KomendlyEventOut]
    next: int


class KomendlySuppressRequest(BaseModel):
    phone: str | None = None
    email: str | None = None
    external_id: str | None = None
    reason: Literal["unsubscribe", "complaint", "bounce", "customer", "manual"]


class KomendlyOkResponse(BaseModel):
    ok: bool = True


class KomendlySmsRequest(BaseModel):
    external_id: str = Field(min_length=1, max_length=255)
    to: str = Field(min_length=1, max_length=40)
    body: str = Field(min_length=1, max_length=320)


class KomendlySmsResponse(BaseModel):
    ok: bool = True
    message_id: str | None = None


class KomendlySmsError(BaseModel):
    reason: Literal["sms_disabled", "not_requested", "opted_out", "limit", "send_failed"]
