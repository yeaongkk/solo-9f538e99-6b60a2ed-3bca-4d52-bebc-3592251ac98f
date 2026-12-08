"""Request/response schemas for the drill control API."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


class AdvanceIn(BaseModel):
    count: int = Field(
        default=1, ge=1, le=12,
        description="Number of low-tier segments to advance the low playlist by.",
        examples=[1],
    )


class FaultIn(BaseModel):
    rendition: Literal["low", "high"] = Field(
        default="high", description="Which tier the injected fault targets."
    )
    segment: Optional[int] = Field(
        default=None, ge=0, le=11,
        description="Segment index on the shared program grid (0-based). "
                    "Mutually alternative with segment_time.",
        examples=[4],
    )
    segment_time: Optional[float] = Field(
        default=None, ge=0.0, le=24.0,
        description="Program time in seconds; converted to segment index by rounding.",
        examples=[8.0],
    )
    kind: Literal["delay", "error"] = Field(
        description="delay: origin holds the response for delay_seconds; "
                    "error: origin returns HTTP 500 on the segment GET."
    )
    delay_seconds: float = Field(
        default=1.0, ge=0.0, le=30.0,
        description="Delay duration for kind=delay.",
    )
    once: Optional[bool] = Field(
        default=None,
        description="Auto-consume after the first matching request. "
                    "Defaults to true for delay, false (persistent) for error.",
    )
    note: str = Field(default="", max_length=200, description="Optional operator note.")

    model_config = {
        "json_schema_extra": {
            "examples": [
                {"rendition": "high", "segment": 4, "kind": "error",
                 "note": "inject read failure on high seg 4"},
                {"rendition": "high", "segment": 5, "kind": "delay",
                 "delay_seconds": 2.5, "once": True,
                 "note": "late high segment"},
            ]
        }
    }


class RetryIn(BaseModel):
    segment: Optional[int] = Field(
        default=None, ge=0, le=11,
        description="Segment to re-queue; omit to retry every non-ready high segment.",
    )


class CacheWriteFaultIn(BaseModel):
    count: int = Field(
        default=1, ge=0, le=100,
        description="Force the next N high-tier temp-file (spool) writes to fail. "
                    "Pass 0 to disarm any pending forced failures. The failed "
                    "segment retries under the normal fetch rules while other "
                    "ready segments keep downloading.",
        examples=[1],
    )


class MessageOut(BaseModel):
    ok: bool = True
    message: str
    data: Optional[dict] = None
