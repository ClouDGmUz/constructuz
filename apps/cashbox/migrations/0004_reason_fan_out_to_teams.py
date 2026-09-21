"""Clone the shared catalogue onto every team, and repoint every entry.

Rows only, in a transaction of its own. Postgres refuses to ``ALTER`` or
``CREATE INDEX`` on a table that still has pending trigger events from writes
earlier in the same transaction, and Django's foreign keys are deferrable, so
every insert here leaves one queued until this migration commits.

No row changes bucket and no report moves: an entry ends up on its own team's
copy of the reason it already quoted. The globals are deleted once nothing
references them, which ``PROTECT`` is what proves — it would refuse otherwise.

The backward path is best effort, like ``0002``'s: several teams' catalogues
collapse into one global set keyed by code, so a name one team changed may win
over another's.
"""

from django.db import migrations

#: code -> direction, for the rows this project seeded. Anything else a
#: deployment added keeps the column default.
SEED_DIRECTIONS = {
    "opening": "in",
    "client_payment": "in",
    "sales": "in",
    "investment": "in",
    "materials": "out",
    "subcontractor": "out",
    "salary": "out",
    "fuel": "out",
    "equipment": "out",
    "rent": "out",
    "utilities": "out",
    "tax": "out",
    "subscription": "out",
    "other": "both",
}


def fan_out_to_teams(apps, schema_editor):
    """Clone the shared catalogue onto every team, then repoint every entry."""
    CashboxReason = apps.get_model("cashbox", "CashboxReason")
    CashboxEntry = apps.get_model("cashbox", "CashboxEntry")
    Team = apps.get_model("teams", "Team")

    shared = list(CashboxReason.objects.filter(team__isnull=True))
    if not shared:
        return

    for team in Team.objects.all():
        CashboxReason.objects.bulk_create(
            [
                CashboxReason(
                    team=team,
                    code=reason.code,
                    name=reason.name,
                    direction=SEED_DIRECTIONS.get(reason.code, reason.direction),
                    is_active=reason.is_active,
                    is_system=reason.is_system,
                    sort_order=reason.sort_order,
                )
                for reason in shared
            ]
        )

        # One query per team rather than one per entry: the entries of a team
        # are found through their box, and the clone is found by code.
        clones = {clone.code: clone.pk for clone in CashboxReason.objects.filter(team=team)}
        for reason in shared:
            CashboxEntry.objects.filter(cashbox__team=team, reason_id=reason.pk).update(
                reason_id=clones[reason.code]
            )

    # Nothing points at them now, so PROTECT has nothing to refuse.
    CashboxReason.objects.filter(team__isnull=True).delete()


def fold_back_to_shared(apps, schema_editor):
    """Best effort: one global row per code, and every entry back onto it."""
    CashboxReason = apps.get_model("cashbox", "CashboxReason")
    CashboxEntry = apps.get_model("cashbox", "CashboxEntry")

    shared: dict[str, object] = {}
    for reason in CashboxReason.objects.order_by("sort_order", "name"):
        if reason.code in shared:
            continue
        shared[reason.code] = CashboxReason.objects.create(
            team=None,
            code=reason.code,
            name=reason.name,
            direction=reason.direction,
            is_active=reason.is_active,
            is_system=reason.is_system,
            sort_order=reason.sort_order,
        )

    for code, target in shared.items():
        CashboxEntry.objects.filter(reason__code=code, reason__team__isnull=False).update(
            reason_id=target.pk
        )

    CashboxReason.objects.filter(team__isnull=False).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("cashbox", "0003_reason_team_and_direction"),
    ]

    operations = [
        migrations.RunPython(fan_out_to_teams, fold_back_to_shared),
    ]
