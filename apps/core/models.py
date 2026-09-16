"""Abstract base models reused across apps."""

import uuid

from django.db import models


class TimeStampedModel(models.Model):
    """Adds self-updating ``created_at`` and ``updated_at`` fields."""

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
        ordering = ["-created_at"]


class UUIDModel(models.Model):
    """Uses a non-guessable UUID as the public primary key."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    class Meta:
        abstract = True


class BaseModel(UUIDModel, TimeStampedModel):
    """UUID primary key + timestamps. Default base for domain models."""

    class Meta:
        abstract = True
        ordering = ["-created_at"]
