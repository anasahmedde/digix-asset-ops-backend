"""A project starts the day it was created here (client's bug list, Nov 2026).

Projects made from Suite had no start date at all, and others carried a date
typed by hand. Every project's start date becomes its creation date.
"""
from django.db import migrations
from django.utils import timezone


def to_creation_date(apps, schema_editor):
    Project = apps.get_model("teams", "Project")
    for p in Project.objects.all().only("id", "created_at", "start_date"):
        day = timezone.localdate(p.created_at)
        if p.start_date != day:
            Project.objects.filter(pk=p.pk).update(start_date=day)


class Migration(migrations.Migration):
    dependencies = [("teams", "0017_alter_project_phase_alter_project_status")]

    operations = [migrations.RunPython(to_creation_date, migrations.RunPython.noop)]
