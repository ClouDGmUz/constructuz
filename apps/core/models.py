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


class AppendOnlyQuerySet(models.QuerySet):
    """The queryset of a book: nothing it holds is changed or removed in bulk.

    A model's ``save`` refusing a second write guards one row at a time;
    ``QuerySet.update`` and ``QuerySet.delete`` go straight to SQL and never
    call it. On a book either one rewrites the history every balance is
    summed from, so they are refused here, loudly, like the edit is.

    Cascades are untouched: Django collects related rows through the base
    manager and deletes them with its own SQL, not through this queryset, so
    a parent the schema lets go of still takes its book rows with it.
    """

    def update(self, **kwargs):
        raise self.model.immutable_error(
            f"{self.model._meta.verbose_name_plural.capitalize()} are append-only. "
            "Post a reversal instead of editing them."
        )

    def delete(self):
        raise self.model.immutable_error(
            f"{self.model._meta.verbose_name_plural.capitalize()} are append-only. "
            "Post a reversal instead of deleting them."
        )


class AppendOnlyModel(models.Model):
    """A row in a book, which ``delete()`` refuses as ``save()`` refuses an edit.

    Subclasses name the exception they raise in ``immutable_error``, so each
    book keeps its own and callers catching it need not change.
    """

    immutable_error: type[Exception] = Exception

    class Meta:
        abstract = True

    def delete(self, *args, **kwargs):
        raise self.immutable_error(
            f"{self._meta.verbose_name_plural.capitalize()} are append-only. "
            "Post a reversal instead of deleting one."
        )
