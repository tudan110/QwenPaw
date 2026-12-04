# -*- coding: utf-8 -*-
"""Minimal public response contract for the AI system-summary endpoint."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel


SystemHealthStatus = Literal["normal", "abnormal", "unknown"]


class AiSystemSummaryResponse(BaseModel):
    """The concise AI narrative exposed to external callers.

    Collection facts, source state and model fallback details remain internal
    implementation data.  The generated narrative itself contains the
    operational overview, key problems and recommended priority.
    Health status is scoped to the active-alarm query, not global health.
    """

    summary: str
    summaryHtml: str
    healthStatus: SystemHealthStatus
