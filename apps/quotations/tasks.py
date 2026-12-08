"""Suite news for the people here.

Every ten minutes the Suite job board is read once. A job newly at Production
Go-Ahead (the quotation was approved) and every stage change of a job that has
a project here are told to whoever runs projects. When Sales closes a job, its
project here is Completed.
"""
import logging

from celery import shared_task
from django.utils import timezone

logger = logging.getLogger(__name__)

# Suite's own names for its stages, for the messages.
STAGE_NAMES = {
    "production_go_ahead": "Production Go-Ahead",
    "execution": "Execution",
    "completion_request": "Sales check",
    "sales_verification": "Sales check",
    "closed": "Closed",
}


@shared_task
def sync_suite_jobs():
    from apps.notifications import service as notices
    from apps.teams.models import Project

    from . import suite
    from .models import Quotation, SuiteJobStage

    if not suite.enabled():
        return 0
    rows = (suite.call("operations:list") or {}).get("rows") or []
    seen = dict(SuiteJobStage.objects.values_list("record_id", "stage"))
    first_run = not seen
    linked = {
        q.suite_record_id: q
        for q in Quotation.objects.filter(suite_record_id__isnull=False).prefetch_related("spawned_projects")
    }
    told = 0
    for row in rows:
        if not (row.get("operations") or {}).get("execution"):
            continue
        job = suite._job(row)
        record, stage = job["record_id"], job["stage"]
        if not record or seen.get(record) == stage:
            continue
        SuiteJobStage.objects.update_or_create(record_id=record, defaults={"stage": stage})
        if first_run:
            continue  # the first read only learns where every job stands
        name = job["stage_display"] or STAGE_NAMES.get(stage, stage)
        ref = " · ".join(x for x in (job["quote_number"], job["job_number"] and f"JO {job['job_number']}", job["client"]) if x)
        quotation = linked.get(record)
        project = quotation.spawned_projects.first() if quotation else None
        if project is None:
            if stage == "production_go_ahead":
                notices.tell(
                    notices.holders_of("edit_projects"), kind="work_assigned",
                    title=f"Quotation approved in Suite: {job['quote_number'] or job['project']}",
                    message=f"{ref} — Production Go-Ahead given. Make its project here.",
                    link="/quotations?view=suite", data={"suite_record": record},
                )
                told += 1
            continue
        if stage == "closed" and not quotation.suite_closed_at:
            quotation.suite_closed_at = timezone.now()
            quotation.save(update_fields=["suite_closed_at", "updated_at"])
            # Invoicing in full opens now: Finance gets the draft for whatever is still to invoice.
            from apps.finance.ledger import draft_rest_invoice

            draft_rest_invoice(quotation)
            if project.status == Project.Status.SALES_CHECK:
                project.status = Project.Status.COMPLETED
                project.save(update_fields=["status", "updated_at"])
                from apps.teams import activity
                activity.log(project, "status", "Status: Sales Check for Request Completion → Completed (Sales closed the job in Suite)")
        notices.tell(
            [project.manager, *notices.holders_of("edit_projects")], kind="workflow_update",
            title=(f"Sales approved {project.project_code} in Suite: project Completed" if stage == "closed"
                   else f"{project.project_code} moved to {name} in Suite"),
            message=f"{project.name} — {ref}",
            link=f"/projects?project={project.pk}", data={"project": str(project.pk), "suite_record": record},
        )
        told += 1
    return told
