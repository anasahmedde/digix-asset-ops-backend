from __future__ import annotations

import json
import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone

from apps.accounts.models import User
from apps.analytics.models import Alert
from apps.chat.models import ChatMessage
from apps.maintenance.models import MaintenanceSchedule
from apps.sites.models import DeviceInstallation
from apps.tickets.models import Ticket

from . import tasks as notification_tasks
from .models import Notification
from .push import send_push_to_user
from .serializers import NotificationSerializer

logger = logging.getLogger(__name__)

RESOLVED_STATUSES = (Ticket.Status.APPROVED, Ticket.Status.CLOSED)


def _send(group_name: str, payload: dict):
    """One message down the socket - once the request's work is saved.

    Every request runs in one transaction. Sent straight away, the message
    reached the other screen first, it reloaded, and read the database
    before the change was committed: it showed the old state.

    And as plain JSON: the serializer hands back UUIDs for linked records,
    which neither the socket nor Redis can carry - every live notification
    failed on them and was only logged, so no banner ever arrived."""
    payload = json.loads(json.dumps(payload, cls=DjangoJSONEncoder))

    def send():
        channel_layer = get_channel_layer()
        if channel_layer is None:
            return
        try:
            async_to_sync(channel_layer.group_send)(group_name, {"type": "send_notification", "notification": payload})
        except Exception:
            logger.exception("Failed to send WS message to %s", group_name)

    transaction.on_commit(send)


def _push_ws(notification: Notification):
    _send(f"notifications_{notification.recipient_id}", NotificationSerializer(notification).data)

    # Also deliver an OS-level push to the recipient's registered devices.
    recipient, title, message = notification.recipient_id, notification.title, notification.message
    data = {**(notification.data or {}), "notification_type": notification.notification_type}

    def push():
        try:
            send_push_to_user(recipient, title, message, data)
        except Exception:
            logger.exception("Failed push to %s", recipient)

    transaction.on_commit(push)


# Every signed-in page listens here (see the consumer).
EVERYONE = "everyone"


def project_changed(project_id):
    """Something on this project moved: every screen open on it reloads,
    whether or not that person was sent a notification about it."""
    if project_id:
        _send(EVERYONE, {"type": "changed", "data": {"project": str(project_id)}})


def section_changed(section):
    """Something on this page's list moved (a PO, a delivery, a material
    request): every screen open on it reloads."""
    _send(EVERYONE, {"type": "changed", "data": {"section": section}})


def _device_project_changed(device):
    from apps.assets.serializers import _project_of

    project = _project_of(device) if device is not None else None
    project_changed(project.pk if project else None)


def _wire_project_changes():
    """What a project's screen shows: its record, budget, activity, assets,
    their parts and operations, and what happened to them."""
    from apps.assets.models import AssetComponent, Device, DeviceLifecycleEvent, ProductionStep
    from apps.teams.models import Project, ProjectActivity, ProjectBudget

    def on_project(sender, instance, **kwargs):
        project_changed(instance.pk)

    def on_project_row(sender, instance, **kwargs):
        project_changed(instance.project_id)

    def on_device(sender, instance, **kwargs):
        _device_project_changed(instance)

    def on_device_row(sender, instance, **kwargs):
        _device_project_changed(instance.device)

    post_save.connect(on_project, sender=Project, weak=False, dispatch_uid="changed-project")
    for model in (ProjectActivity, ProjectBudget):
        post_save.connect(on_project_row, sender=model, weak=False, dispatch_uid=f"changed-{model.__name__}")
    post_save.connect(on_device, sender=Device, weak=False, dispatch_uid="changed-device")
    for model in (AssetComponent, ProductionStep, DeviceLifecycleEvent):
        post_save.connect(on_device_row, sender=model, weak=False, dispatch_uid=f"changed-{model.__name__}")

    # The store's and the buyers' lists: whoever has them open reloads.
    from apps.inventory.models import GoodsReceipt, GoodsReceiptLine, IssuanceRequest
    from apps.procurement.models import PurchaseOrder
    from apps.workorders.models import WorkOrder

    for model, sections in (
        (PurchaseOrder, ("/procurement",)),
        (GoodsReceipt, ("/procurement", "/inventory")),
        (GoodsReceiptLine, ("/procurement", "/inventory")),
        (IssuanceRequest, ("/inventory",)),
        (WorkOrder, ("/work-orders",)),
    ):
        def on_section(sender, instance, _sections=sections, **kwargs):
            for section in _sections:
                section_changed(section)

        post_save.connect(on_section, sender=model, weak=False, dispatch_uid=f"section-{model.__name__}")


_wire_project_changes()


# ── Chat message → push to the other participants ────────────────────

@receiver(post_save, sender=ChatMessage)
def push_chat_message(sender, instance: ChatMessage, created: bool, **kwargs):
    if not created or instance.message_type == ChatMessage.MessageType.SYSTEM:
        return
    try:
        sender_name = instance.sender.get_full_name().strip() or instance.sender.username
        recipient_ids = (
            instance.room.participants.exclude(id=instance.sender_id)
            .values_list("id", flat=True)
        )
        preview = instance.content if instance.message_type == ChatMessage.MessageType.TEXT else "📎 Attachment"
        for uid in recipient_ids:
            send_push_to_user(
                uid,
                sender_name,
                preview[:140],
                {"notification_type": "chat_message", "room_id": str(instance.room_id)},
            )
    except Exception:
        logger.exception("Failed chat push for message %s", instance.pk)


# ── Alert → Notification ─────────────────────────────────────────────

@receiver(post_save, sender=Alert)
def create_notifications_for_alert(sender, instance: Alert, created: bool, **kwargs):
    if not created:
        return

    from .service import holders_of

    recipients = holders_of("receive_alerts")

    alert_data = {
        "severity": instance.severity,
        "category": instance.category,
        "alert_id": str(instance.id),
    }
    if instance.device_id:
        alert_data["device_id"] = str(instance.device_id)
    if instance.site_id:
        alert_data["site_id"] = str(instance.site_id)

    notifications = Notification.objects.bulk_create(
        [
            Notification(
                recipient=user,
                notification_type=Notification.Type.ALERT,
                title=instance.title,
                message=instance.message,
                alert=instance,
                data=alert_data,
            )
            for user in recipients
        ]
    )

    for notif in notifications:
        _push_ws(notif)


# ── Installation assignment → notify the installer ──────────────────

@receiver(pre_save, sender=DeviceInstallation)
def capture_installation_previous_state(sender, instance: DeviceInstallation, **kwargs):
    if instance.pk:
        try:
            old = DeviceInstallation.objects.get(pk=instance.pk)
            instance._prev_installed_by_id = old.installed_by_id
            instance._prev_inst_status = getattr(old, "status", None)
        except DeviceInstallation.DoesNotExist:
            instance._prev_installed_by_id = None
            instance._prev_inst_status = None
    else:
        instance._prev_installed_by_id = None
        instance._prev_inst_status = None


@receiver(post_save, sender=DeviceInstallation)
def notify_installer_on_assignment(sender, instance: DeviceInstallation, created: bool, **kwargs):
    prev = getattr(instance, "_prev_installed_by_id", None)
    status_now = getattr(instance, "status", None)
    if not created and getattr(instance, "_prev_inst_status", None) != status_now and status_now not in (None, "not_started", "pending"):
        from .service import resolve

        resolve(f"installation-assign:{instance.pk}")
    if not instance.installed_by_id or (not created and prev == instance.installed_by_id):
        return
    try:
        data = {
            "installation_id": str(instance.id),
            "device_id": str(instance.device_id),
            "site_id": str(instance.site_id),
        }
        if instance.due_date:
            data["due_date"] = str(instance.due_date)
        notification = Notification.objects.create(
            recipient=instance.installed_by,
            notification_type=Notification.Type.INSTALLATION_ASSIGNED,
            title="Installation assigned to you",
            message=(
                f"{instance.device.asset_code} at {instance.site.name}"
                + (f" — due {instance.due_date}" if instance.due_date else "")
            ),
            link=f"/installation-tracker?installation={instance.pk}",
            ref=f"installation-assign:{instance.pk}",
            data=data,
            is_actionable=True,
        )
        _push_ws(notification)
        notification_tasks.queue_notification_email(notification)
    except Exception:  # pragma: no cover - notification failure must not block saves
        logger.exception("Failed installer notification for installation %s", instance.pk)


# ── Maintenance assignment → notify the assignee ────────────────────

@receiver(pre_save, sender=MaintenanceSchedule)
def capture_schedule_previous_state(sender, instance: MaintenanceSchedule, **kwargs):
    if instance.pk:
        try:
            old = MaintenanceSchedule.objects.get(pk=instance.pk)
            instance._prev_assigned_to_id = old.assigned_to_id
            instance._prev_status = old.status
        except MaintenanceSchedule.DoesNotExist:
            instance._prev_assigned_to_id = None
            instance._prev_status = None
    else:
        instance._prev_assigned_to_id = None
        instance._prev_status = None


@receiver(post_save, sender=MaintenanceSchedule)
def notify_maintenance_assignee(sender, instance: MaintenanceSchedule, created: bool, **kwargs):
    from .service import resolve

    prev = getattr(instance, "_prev_assigned_to_id", None)
    # Once the job moves off pending, the "assigned to you" notice is answered.
    if not created and getattr(instance, "_prev_status", None) != instance.status and instance.status != "pending":
        resolve(f"maintenance-assign:{instance.pk}")
    if not instance.assigned_to_id or (not created and prev == instance.assigned_to_id):
        return
    # A corrective job is the ticket's work: the ticket carries the same
    # technician and reads Assigned - the ticket then tells them itself,
    # with its own link - so the ticket list and every screen reading it
    # agree, and the technician is let through to start.
    ticket = instance.ticket if instance.ticket_id else None
    if ticket is not None:
        from apps.maintenance.lifecycle import land_assigned

        # The job's notice below is the one they get; the ticket stays quiet.
        ticket._assigned_via_job = True
        land_assigned(instance, getattr(ticket, "_transition_user", None))
    try:
        data = {"schedule_id": str(instance.id), "priority": instance.priority}
        if instance.device_id:
            data["device_id"] = str(instance.device_id)
        if instance.site_id:
            data["site_id"] = str(instance.site_id)
        notification = Notification.objects.create(
            recipient=instance.assigned_to,
            notification_type=Notification.Type.MAINTENANCE_REMINDER,
            title="Maintenance assigned to you",
            message=(
                f"{instance.title}"
                + (f" — {instance.device.asset_code}" if instance.device_id else "")
                + (f" · due {instance.next_due}" if instance.next_due else "")
            ),
            # Opens the job itself; stays until the job is started or acknowledged.
            link=f"/maintenance?schedule={instance.pk}",
            ref=f"maintenance-assign:{instance.pk}",
            data=data,
            is_actionable=True,
        )
        _push_ws(notification)
    except Exception:  # pragma: no cover - notification failure must not block saves
        logger.exception("Failed maintenance notification for schedule %s", instance.pk)


# ── Ticket → Notification ────────────────────────────────────────────

@receiver(pre_save, sender=Ticket)
def capture_ticket_previous_state(sender, instance: Ticket, **kwargs):
    if instance.pk:
        try:
            old = Ticket.objects.get(pk=instance.pk)
            instance._prev_assigned_to_id = old.assigned_to_id
            instance._prev_vendor_id = old.assigned_vendor_id
            instance._prev_status = old.status
        except Ticket.DoesNotExist:
            instance._prev_assigned_to_id = None
            instance._prev_vendor_id = None
            instance._prev_status = None
    else:
        instance._prev_assigned_to_id = None
        instance._prev_vendor_id = None
        instance._prev_status = None


@receiver(post_save, sender=Ticket)
def handle_ticket_notifications(sender, instance: Ticket, created: bool, **kwargs):
    prev_assigned = getattr(instance, "_prev_assigned_to_id", None)
    prev_status = getattr(instance, "_prev_status", None)

    if instance.assigned_to_id and (created or prev_assigned != instance.assigned_to_id):
        # Assigned through its corrective job: that job already said so.
        if not getattr(instance, "_assigned_via_job", False):
            _create_ticket_assignment_notification(instance, created)

    # A new ticket always reaches whoever hands tickets out. Unassigned, it
    # waits on them. On an asset with its own technician the job opened with
    # it has already gone to them (the maintenance app's receiver runs
    # first), and that used to be the only notice anyone got: the people
    # who run tickets never heard one was raised.
    if created:
        from .service import ask, holders_of, tell, who

        about = f"{instance.title} · {instance.get_priority_display()} priority"
        if not instance.assigned_to_id:
            ask(
                "assign_ticket", exclude=[instance.reported_by_id], kind=Notification.Type.TICKET_UPDATE,
                title=f"New ticket awaiting assignment: {instance.ticket_number}",
                message=about, link=f"/tickets?open={instance.pk}", ref=f"ticket-assign:{instance.pk}",
                ticket=instance, email=False, data=_build_ticket_data(instance, True),
            )
        else:
            tell(
                holders_of("assign_ticket"), exclude=[instance.reported_by_id, instance.assigned_to_id],
                kind=Notification.Type.TICKET_UPDATE,
                title=f"New ticket {instance.ticket_number} — with {who(instance.assigned_to)}",
                message=about, link=f"/tickets?open={instance.pk}",
                ticket=instance, data=_build_ticket_data(instance, True),
            )
    if not created and instance.assigned_to_id and prev_assigned != instance.assigned_to_id:
        from .service import resolve

        resolve(f"ticket-assign:{instance.pk}")
    # A vendor given the ticket hears it on their portal login.
    if instance.assigned_vendor_id and (created or getattr(instance, "_prev_vendor_id", None) != instance.assigned_vendor_id):
        from .service import tell

        tell(
            User.objects.filter(is_active=True, role="vendor", supplier_id=instance.assigned_vendor_id),
            kind=Notification.Type.TICKET_ASSIGNED,
            title=f"Ticket assigned to your company: {instance.ticket_number}",
            message=instance.title, link=f"/tickets?open={instance.pk}", ticket=instance, email=True,
            data=_build_ticket_data(instance, created),
        )

    if not created and prev_status != instance.status:
        from .service import resolve as _resolve

        _resolve(f"ticket-work:{instance.pk}")
        from .service import ask, resolve

        if prev_status in (Ticket.Status.PENDING_OPS_APPROVAL, Ticket.Status.PENDING_CLIENT_APPROVAL):
            resolve(f"ticket-approval:{instance.pk}")
        if instance.status == Ticket.Status.PENDING_OPS_APPROVAL:
            ask(
                "approve_ticket_cost", exclude=[instance.assigned_to_id],
                title=f"Approval needed on {instance.ticket_number}",
                message=instance.title, link=f"/tickets?open={instance.pk}",
                ref=f"ticket-approval:{instance.pk}", ticket=instance,
            )
        elif instance.status == Ticket.Status.PENDING_CLIENT_APPROVAL:
            ask(
                "relay_client_decision", exclude=[instance.assigned_to_id],
                title=f"Client's decision needed on {instance.ticket_number}",
                message=instance.title, link=f"/tickets?open={instance.pk}",
                ref=f"ticket-approval:{instance.pk}", ticket=instance,
            )
        if instance.status == Ticket.Status.PENDING_REVIEW:
            _create_review_request_notification(instance)
        elif instance.status == Ticket.Status.APPROVED:
            _create_approval_notification(instance)
        elif instance.status == Ticket.Status.REJECTED:
            _create_rejection_notification(instance)
        elif instance.status in RESOLVED_STATUSES:
            _resolve_ticket_notifications(instance)
        elif instance.assigned_to_id and not getattr(instance, "_assigned_via_job", False):
            # Assigned through its job: the job's notice is the one they get.
            _create_ticket_status_notification(instance)


def _build_ticket_data(ticket: Ticket, new: bool = False):
    data = {
        "ticket_id": str(ticket.id),
        # Sent when the ticket was raised: the web app shows it as a pop-up with the ticket's contents.
        **({"new_ticket": True} if new else {}),
        "priority": ticket.priority,
        "status": ticket.status,
        "category": ticket.category,
        "ticket_title": ticket.title,
    }
    if ticket.site_id:
        data["site_id"] = str(ticket.site_id)
    if ticket.device_id:
        data["device_id"] = str(ticket.device_id)
    return data


def _create_ticket_assignment_notification(ticket: Ticket, new: bool = False):
    title = f"Ticket assigned: {ticket.title}"
    message = (
        f"You have been assigned ticket #{str(ticket.id)[:8]}. "
        f"Priority: {ticket.get_priority_display()}."
    )

    notif = Notification.objects.create(
        recipient_id=ticket.assigned_to_id,
        notification_type=Notification.Type.TICKET_ASSIGNED,
        title=title,
        message=message,
        ticket=ticket,
        is_actionable=True,
        link=f"/tickets?open={ticket.pk}",
        ref=f"ticket-work:{ticket.pk}",
        data=_build_ticket_data(ticket, new),
    )
    _push_ws(notif)
    notification_tasks.queue_notification_email(notif)


def _create_ticket_status_notification(ticket: Ticket):
    title = f"Ticket updated: {ticket.title}"
    message = f"Status changed to {ticket.get_status_display()}."

    notif = Notification.objects.create(
        recipient_id=ticket.assigned_to_id,
        notification_type=Notification.Type.TICKET_UPDATE,
        title=title,
        message=message,
        ticket=ticket,
        data=_build_ticket_data(ticket),
    )
    _push_ws(notif)


def _create_review_request_notification(ticket: Ticket):
    """Notify the reporter / supervisors that work is submitted for review."""
    from .service import holders_of

    recipients = []
    if ticket.reported_by_id:
        recipients.append(ticket.reported_by_id)

    # The worker's own supervisor, and whoever reviews across teams.
    worker = ticket.completed_by or ticket.assigned_to
    for user in holders_of("review_tickets", scope_to=worker, exclude=recipients):
        if user.pk not in recipients and user.pk != getattr(worker, "pk", None):
            recipients.append(user.pk)

    data = _build_ticket_data(ticket)
    data["submitted_by"] = str(ticket.completed_by_id) if ticket.completed_by_id else None

    for uid in recipients:
        notif = Notification.objects.create(
            recipient_id=uid,
            notification_type=Notification.Type.TICKET_REVIEW,
            title=f"Review requested: {ticket.title}",
            message=f"Ticket #{str(ticket.id)[:8]} has been submitted for your review.",
            ticket=ticket,
            link=f"/tickets?open={ticket.pk}",
            is_actionable=True,
            data=data,
        )
        _push_ws(notif)


def _create_approval_notification(ticket: Ticket):
    """Notify the assignee that their work was approved."""
    if not ticket.assigned_to_id:
        return

    notif = Notification.objects.create(
        recipient_id=ticket.assigned_to_id,
        notification_type=Notification.Type.TICKET_UPDATE,
        title=f"Ticket approved: {ticket.title}",
        message=f"Your work on ticket #{str(ticket.id)[:8]} has been approved.",
        ticket=ticket,
        data=_build_ticket_data(ticket),
    )
    _push_ws(notif)


def _create_rejection_notification(ticket: Ticket):
    """Notify the assignee that their work was rejected."""
    if not ticket.assigned_to_id:
        return

    comments = ticket.review_comments or "No comments provided."
    notif = Notification.objects.create(
        recipient_id=ticket.assigned_to_id,
        notification_type=Notification.Type.TICKET_UPDATE,
        title=f"Ticket rejected: {ticket.title}",
        message=f"Your submission was rejected. Feedback: {comments}",
        ticket=ticket,
        is_actionable=True,
        data=_build_ticket_data(ticket),
    )
    _push_ws(notif)


def _resolve_ticket_notifications(ticket: Ticket):
    now = timezone.now()

    actionable = Notification.objects.filter(
        ticket=ticket,
        is_actionable=True,
        resolved_at__isnull=True,
    )
    actionable.update(resolved_at=now)

    if ticket.assigned_to_id:
        notif = Notification.objects.create(
            recipient_id=ticket.assigned_to_id,
            notification_type=Notification.Type.TICKET_UPDATE,
            title=f"Ticket closed: {ticket.title}",
            message=f"Status: {ticket.get_status_display()}.",
            ticket=ticket,
            data=_build_ticket_data(ticket),
        )
        _push_ws(notif)
