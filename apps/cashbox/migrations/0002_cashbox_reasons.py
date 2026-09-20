"""Turn the fixed category choices into a shared reasons catalogue.

The old ``category`` column was a list of codes baked into the application. It
becomes a row in ``CashboxReason``, seeded with exactly those codes, so every
existing row keeps the bucket its report already put it in. A reason is now
required on money in or out; an opening balance is posted under the system's
``opening`` reason, and the old blanks fall back to ``other``.
"""

import django.db.models.deletion
import uuid

from django.db import migrations, models

#: (code, name, is_system, sort_order) — the old choices, in their old order.
REASONS = [
    ("opening", "Opening balance", True, 0),
    ("client_payment", "Client payment", False, 10),
    ("sales", "Other sales", False, 20),
    ("investment", "Owner contribution", False, 30),
    ("materials", "Materials", False, 40),
    ("subcontractor", "Subcontractor", False, 50),
    ("salary", "Salary", False, 60),
    ("fuel", "Fuel and transport", False, 70),
    ("equipment", "Equipment and tools", False, 80),
    ("rent", "Rent", False, 90),
    ("utilities", "Utilities", False, 100),
    ("tax", "Tax and duties", False, 110),
    ("subscription", "Software and subscriptions", False, 120),
    ("other", "Other", False, 130),
]

#: Codes the old column could hold, so a blank is not mistaken for a category.
CATEGORY_CODES = {code for code, _name, is_system, _order in REASONS if not is_system}


def seed_reasons(apps, schema_editor):
    CashboxReason = apps.get_model("cashbox", "CashboxReason")
    for code, name, is_system, sort_order in REASONS:
        CashboxReason.objects.update_or_create(
            code=code,
            defaults={"name": name, "is_system": is_system, "sort_order": sort_order},
        )


def unseed_reasons(apps, schema_editor):
    CashboxReason = apps.get_model("cashbox", "CashboxReason")
    CashboxReason.objects.filter(code__in=[code for code, *_ in REASONS]).delete()


def map_entries(apps, schema_editor):
    """Point every existing row at the reason its category already meant."""
    CashboxEntry = apps.get_model("cashbox", "CashboxEntry")
    CashboxReason = apps.get_model("cashbox", "CashboxReason")

    by_code = {reason.code: reason for reason in CashboxReason.objects.all()}
    fallback = by_code["other"]
    opening = by_code["opening"]

    for entry in CashboxEntry.objects.all().only("id", "kind", "category"):
        if entry.category in CATEGORY_CODES and entry.category in by_code:
            reason = by_code[entry.category]
        elif entry.kind == "opening":
            reason = opening
        else:
            reason = fallback
        CashboxEntry.objects.filter(pk=entry.pk).update(reason=reason)


def unmap_entries(apps, schema_editor):
    """Best effort on the way back: restore the code the category held."""

    CashboxEntry = apps.get_model("cashbox", "CashboxEntry")
    for entry in CashboxEntry.objects.select_related("reason").all():
        code = entry.reason.code
        CashboxEntry.objects.filter(pk=entry.pk).update(
            category=code if code in CATEGORY_CODES else ""
        )


class Migration(migrations.Migration):

    dependencies = [
        ("cashbox", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="CashboxReason",
            fields=[
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("code", models.SlugField(max_length=48, unique=True, verbose_name="code")),
                ("name", models.CharField(max_length=120, verbose_name="name")),
                ("is_active", models.BooleanField(default=True, verbose_name="active")),
                (
                    "is_system",
                    models.BooleanField(
                        default=False,
                        help_text="Posted by the system, hidden from pickers.",
                        verbose_name="system",
                    ),
                ),
                ("sort_order", models.PositiveIntegerField(default=100, verbose_name="order")),
            ],
            options={
                "verbose_name": "cashbox reason",
                "verbose_name_plural": "cashbox reasons",
                "ordering": ["sort_order", "name"],
            },
        ),
        migrations.AddIndex(
            model_name="cashboxreason",
            index=models.Index(fields=["is_active", "sort_order"], name="cashbox_reason_active"),
        ),
        migrations.RunPython(seed_reasons, unseed_reasons),
        migrations.AddField(
            model_name="cashboxentry",
            name="reason",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="entries",
                to="cashbox.cashboxreason",
            ),
        ),
        migrations.RunPython(map_entries, unmap_entries),
        migrations.RemoveIndex(
            model_name="cashboxentry",
            name="cashbox_category",
        ),
        migrations.RemoveField(
            model_name="cashboxentry",
            name="category",
        ),
        migrations.AlterField(
            model_name="cashboxentry",
            name="reason",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="entries",
                to="cashbox.cashboxreason",
            ),
        ),
        migrations.AddIndex(
            model_name="cashboxentry",
            index=models.Index(fields=["cashbox", "reason", "occurred_on"], name="cashbox_reason"),
        ),
    ]
