"""HTTP response models."""

from typing import Literal

from pydantic import BaseModel


class HealthResponse(BaseModel):
    """Liveness payload. It does not report dependency status."""

    status: Literal["ok"]
