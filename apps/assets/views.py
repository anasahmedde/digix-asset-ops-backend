from apps.notifications.service import inform_line, who as _who
import uuid

from django.db import transaction
from django.db.models import Count, F, Prefetch, Q
from django.http import HttpResponse
from django.utils import timezone
from common.noops import RefusesSilentNoOps
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from common.exports import EXPORT_MAX_ROWS, export_params, log_export, xlsx_response
from apps.notifications import service as notices
from common.permissions import (
    can,
    can_for_project,
    MANAGER_ROLES,
    CapabilityGate,
    AdminManagerWriteElseRead,
    WarehouseWriteElseRead,
)

from .labels import render_label, render_labels_pdf

from .models import (
    AssetCode,
    AssetComponent,
    ComponentTemplate,
    ComponentTemplateLine,
    AssetType,
    Brand,
    Device,
    DeviceImage,
    DeviceLifecycleEvent,
    DeviceModel,
    MaterialType,
    ProductionRouteTemplate,
    ProductionRouteTemplateStep,
    ProductionStep,
)
from .serializers import (
    AssetCodeSerializer,
    AssetComponentSerializer,
    AssetTypeSerializer,
    BrandSerializer,
    DeviceAssignmentSerializer,
    DeviceDetailSerializer,
    DeviceImageSerializer,
    DeviceLifecycleEventSerializer,
    DeviceListSerializer,
    DeviceModelSerializer,
    DeviceTransitionSerializer,
    MaterialTypeSerializer,
    ProductionStepSerializer,
    ProductionStepTransitionSerializer,
    _project_of,
    assignee_label,
    same_kind,
)

# Who may move assets through the status machine: oversight roles plus the
# warehouse team (who receive stock, dispatch and process RMAs).
# Which capability moves an asset to each status. Anything not named here
# is a lifecycle move (handing over, decommissioning, writing off).
TRANSITION_CAPABILITIES = {
    "assigned": "assign_installation",
    "under_maintenance": "manage_maintenance",
}

# Hard cap on a bulk label print — one PDF page per device.
LABEL_BATCH_MAX = 200


def persist_asset_code(device, fmt, label_size=None):
    """Create or refresh the device's current AssetCode row for ``fmt``.

    Reuses the ``is_current`` row per (device, format) so repeated prints
    don't stack duplicate records — shared by the single-label and bulk
    label actions so both leave the same ledger behind.
    """
    code_obj = AssetCode.objects.filter(
        device=device, format=fmt, is_current=True
    ).first()
    if code_obj is None:
        code_obj = AssetCode(device=device, format=fmt)
    code_obj.label_size = label_size or code_obj.label_size or "60x30"

    content = render_label(device, fmt)
    code_obj.generated_file.save(content.name, content, save=True)
    return code_obj


class AssetTypeViewSet(viewsets.ModelViewSet):
    queryset = AssetType.objects.all()
    serializer_class = AssetTypeSerializer
    permission_classes = [IsAuthenticated, AdminManagerWriteElseRead]
    filterset_fields = ["is_active"]
    search_fields = ["name", "code"]
    ordering_fields = ["name", "created_at"]


class BrandViewSet(viewsets.ModelViewSet):
    queryset = Brand.objects.all()
    serializer_class = BrandSerializer
    permission_classes = [IsAuthenticated, AdminManagerWriteElseRead]
    filterset_fields = ["is_active"]
    search_fields = ["name"]


class DeviceModelViewSet(viewsets.ModelViewSet):
    queryset = DeviceModel.objects.select_related("brand").all()
    serializer_class = DeviceModelSerializer
    permission_classes = [IsAuthenticated, AdminManagerWriteElseRead]
    filterset_fields = ["brand", "is_active"]
    search_fields = ["name", "model_number"]


class MaterialTypeViewSet(viewsets.ModelViewSet):
    # Inventory master data: the warehouse team open stock items and need to
    # name a new material at that moment, so they get the same write access
    # they already have on inventory items and categories.
    queryset = MaterialType.objects.all()
    serializer_class = MaterialTypeSerializer
    permission_classes = [IsAuthenticated, WarehouseWriteElseRead]
    filterset_fields = ["category"]
    search_fields = ["name", "category__name"]


class DeviceViewSet(RefusesSilentNoOps, viewsets.ModelViewSet):
    # Reading the register is a permission, and the Excel export
    # carries the same rows, so it answers to the same one.
    read_capability = "view_assets"
    queryset = Device.objects.select_related(
        "asset_type", "device_model", "device_model__brand", "current_site", "held_at",
        "assigned_client", "supplier", "assigned_technician", "installed_by", "project__client",
        "current_site__client",
    ).prefetch_related(
        "images", "warranties", "clients", "project_scope_items__project__client",
    ).all()
    permission_classes = [IsAuthenticated, CapabilityGate]
    write_capability = "edit_assets"
    action_capabilities = {
        "destroy": "delete_assets",
        "export": "view_assets", "bom": "view_assets", "generated_documents": "view_assets",
        # Printing a label registers the code on the asset, so it is a write.
        "label": "edit_assets", "labels": "edit_assets",
        # Checked inside against the status asked for and the project.
        "transition": None, "reassign": None,
    }
    filterset_fields = [
        "status", "source", "held_as", "asset_type", "device_model", "current_site",
        "assigned_client", "assigned_technician", "project",
    ]
    search_fields = [
        "asset_code", "serial_number", "mobile_id", "mac_address", "display_name",
        "device_model__name", "current_site__name", "assigned_client__name",
    ]
    ordering_fields = ["created_at", "asset_code", "status", "installation_date"]

    def perform_create(self, serializer):
        device = serializer.save()
        # The registration is journalled as the asset is saved, before the
        # request's user can be attached; name the registrar on it now.
        from apps.accounts.models import AuditLog

        DeviceLifecycleEvent.objects.filter(
            device=device, description="Registered", performed_by__isnull=True,
        ).update(performed_by=self.request.user)
        AuditLog.objects.filter(
            resource_type="device", resource_id=str(device.pk), action=AuditLog.Action.CREATE, user__isnull=True,
        ).update(user=self.request.user)
        # The people above the registrar hear of a new asset, for information.
        inform_line(
            self.request.user,
            title=f"Asset registered: {device.asset_code}",
            message=f"{device.display_name or ''} - by {_who(self.request.user)}".strip(" -"),
            link=f"/assets?device={device.pk}", ref=f"fyi-device:{device.pk}",
        )

    def get_queryset(self):
        qs = super().get_queryset()
        # Vendor scope (XC-04): portal users only see devices that appear in
        # tickets assigned to their supplier or installations their supplier
        # is doing — read-only (vendors are in no write-role group).
        user = self.request.user
        if getattr(user, "role", "") == "vendor" and not user.is_superuser:
            if not user.supplier_id:
                return qs.none()
            qs = qs.filter(
                Q(tickets__assigned_vendor_id=user.supplier_id)
                | Q(linked_tickets__assigned_vendor_id=user.supplier_id)
                | Q(installations__vendor_id=user.supplier_id)
            ).distinct()
        # ?flag=operational|warranty_expired — dashboard drill-downs; lives
        # here (not filterset_fields) so list AND export share it. Unknown
        # values are ignored.
        flag = self.request.query_params.get("flag")
        if flag == "operational":
            qs = qs.filter(status__in=[Device.Status.ACTIVE, Device.Status.INSTALLED])
        elif flag == "pipeline":
            # In production, as the dashboard counts it: bought or being built -
            # everything before it is in stock, ready to install.
            qs = qs.filter(status__in=[
                Device.Status.PROCURED, Device.Status.IN_TRANSIT, Device.Status.IN_PRODUCTION,
            ])
        elif flag == "warranty_expired":
            qs = (
                qs.filter(warranties__isnull=False)
                .exclude(warranties__status="active")
                .distinct()
            )

        # ?unassigned=true — assets no project has claimed yet, for the scope
        # picker. An asset belongs to a project by its own field or by a scope
        # row, and a picker that honoured only the first went on offering
        # assets the server then refused.
        if self.request.query_params.get("unassigned") in ("1", "true", "True"):
            qs = qs.filter(project__isnull=True, project_scope_items__isnull=True)
        if self.action == "retrieve":
            # The parts list says where each part stands with the store and the
            # supplier: read together, not part by part.
            qs = qs.prefetch_related(Prefetch("components", queryset=AssetComponent.objects.select_related(
                "supplier", "inventory_item__material_type", "inventory_unit_type", "inventory_unit",
                "purchase_order_item__purchase_order", "increase_requested_by",
            ).prefetch_related("issuance_requests", "pigeon_requests__requested_by", "warranties", "fitted_units")))
        return qs

    def get_serializer_class(self):
        if self.action == "list":
            return DeviceListSerializer
        return DeviceDetailSerializer

    # ── Status transition (guarded state machine) ─────────────────────

    @action(detail=True, methods=["post"], url_path="return-leftovers")
    def return_leftovers(self, request, pk=None):
        """Parts issued for the build and not used, back to the store."""
        from .services import return_leftovers

        device = self.get_object()
        if not can_for_project(request.user, _project_of(device), "decide_requirements"):
            return Response(
                {"detail": "Returning leftovers is for the supervisor, the project's manager, or whoever decides requirements."},
                status=status.HTTP_403_FORBIDDEN,
            )
        receipt = return_leftovers(device, user=request.user, rows=request.data.get("rows") or [])
        device.refresh_from_db()
        body = DeviceDetailSerializer(device, context=self.get_serializer_context()).data
        body["return_grn"] = receipt.grn_number if receipt else None
        return Response(body)

    @action(detail=True, methods=["post"], url_path="transition")
    def transition(self, request, pk=None):
        """Move the device through the status machine, journalling the flip.

        The reason is mandatory — signals write it into the lifecycle event
        and the audit trail alongside who performed the change.
        """
        device = self.get_object()
        ser = DeviceTransitionSerializer(data=request.data, context={"device": device})

        # Each move is its own right - assigning for installation, taking out
        # of service, or moving the lifecycle - and a project's manager holds
        # the assignment for their own project's assets. The right is checked
        # before the move is validated: somebody with no say gets "not yours",
        # not a lecture on which moves are legal.
        new_status = request.data.get("status")
        needed = TRANSITION_CAPABILITIES.get(new_status, "move_asset_stage")
        if not can_for_project(request.user, _project_of(device), needed):
            owns_installation = request.user.id in (
                device.assigned_technician_id, device.installed_by_id,
            )
            if owns_installation:
                # The installer's own asset: Installed and Active are recorded
                # in the Installation Tracker with the work and photo, and
                # every other move is the office's.
                return Response(
                    {"detail": (
                        "Installation progress is recorded in the Installation Tracker, not in "
                        "the registry. Ask operations for any other status change."
                    )},
                    status=status.HTTP_403_FORBIDDEN,
                )
            return Response(
                {"detail": "You do not have permission to change asset status."},
                status=status.HTTP_403_FORBIDDEN,
            )
        # Installation waits until the build's leftover parts are squared up.
        if new_status == Device.Status.ASSIGNED:
            from .services import leftovers_pending

            if leftovers_pending(device):
                return Response({"detail": (
                    "Settle the leftover parts from production first - return what was not used, "
                    "or say nothing is left over - then assign the installation."
                )}, status=status.HTTP_400_BAD_REQUEST)
        ser.is_valid(raise_exception=True)
        new_status = ser.validated_data["status"]
        update_fields = ["status", "updated_at"]
        reason = ser.validated_data["reason"]

        # Moving to `assigned` records who it went to — an internal technician
        # or an external vendor — and names them in the journalled reason.
        if new_status == Device.Status.ASSIGNED:
            technician = ser.validated_data.get("assigned_technician")
            supplier = ser.validated_data.get("assigned_vendor")
            vendor, contact = _vendor_details(ser.validated_data)

            # Only a turnkey job has an installing vendor, and there our
            # technician oversees them; every other route is one or the
            # other, so naming a technician clears the vendor.
            vendor_route = device.source == Device.Source.VENDOR_TURNKEY
            keeps_vendor = vendor_route or not technician
            device.assigned_technician = technician
            device.assigned_vendor = supplier if keeps_vendor else None
            device.assigned_vendor_name = vendor if keeps_vendor else ""
            device.assigned_vendor_contact = contact if keeps_vendor else ""
            update_fields += [
                "assigned_technician", "assigned_vendor", "assigned_vendor_name",
                "assigned_vendor_contact",
            ]

            site = ser.validated_data.get("current_site") or device.current_site
            if site != device.current_site:
                device.current_site = site
                update_fields.append("current_site")

            # The date the job has to be done by, carried onto the tracker
            # record that open_installation_for opens from this assignment.
            due = ser.validated_data.get("installation_date")
            if due is not None:
                device.installation_date = due
                update_fields.append("installation_date")

            reason = f"{reason} · Assigned to {assignee_label(technician, vendor, contact)}"

        if new_status == Device.Status.UNDER_MAINTENANCE:
            # Read by the maintenance app's signal when it raises the job.
            device._maintenance_details = {
                "next_due": ser.validated_data.get("maintenance_due"),
                "priority": ser.validated_data.get("maintenance_priority") or "high",
                "assigned_to": ser.validated_data.get("maintenance_assigned_to"),
                "instructions": ser.validated_data.get("maintenance_instructions", ""),
            }

        device.status = new_status
        device._transition_user = request.user
        device._transition_reason = reason
        device.save(update_fields=update_fields)
        # Helpers named with the assignment go on the installation it opened.
        if new_status == Device.Status.ASSIGNED and "helpers" in request.data:
            from apps.sites.views import set_helpers_for_asset

            set_helpers_for_asset(device, request.data.get("helpers"), request.user)

        device.refresh_from_db()
        return Response(DeviceDetailSerializer(device, context={"request": request}).data)

    @action(detail=True, methods=["post"])
    def reassign(self, request, pk=None):
        """Hand an assigned asset to a different technician or vendor.

        Status is untouched — this is for changing the assignee mid-flight,
        which the status machine can't express (``assigned`` is not a valid
        transition target from ``assigned``). Journalled as a Reassignment.
        """
        device = self.get_object()
        if not can_for_project(request.user, _project_of(device), "assign_installation"):
            return Response(
                {"detail": "You do not have permission to reassign assets."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if device.status != Device.Status.ASSIGNED and not (
            device.assigned_technician_id or device.assigned_vendor_name
        ):
            return Response(
                {"detail": (
                    f"Only an assigned asset can be reassigned (this one is "
                    f"'{device.get_status_display()}' with no assignee)."
                )},
                status=status.HTTP_400_BAD_REQUEST,
            )

        ser = DeviceAssignmentSerializer(data=request.data, context={"device": device})
        ser.is_valid(raise_exception=True)

        previous = DeviceDetailSerializer(device, context={"request": request}).data["assigned_to_display"]
        technician = ser.validated_data.get("assigned_technician")
        supplier = ser.validated_data.get("assigned_vendor")
        vendor, contact = _vendor_details(ser.validated_data)

        keeps_vendor = device.source == Device.Source.VENDOR_TURNKEY or not technician
        device.assigned_technician = technician
        device.assigned_vendor = supplier if keeps_vendor else None
        device.assigned_vendor_name = vendor if keeps_vendor else ""
        device.assigned_vendor_contact = contact if keeps_vendor else ""
        device.save(update_fields=[
            "assigned_technician", "assigned_vendor", "assigned_vendor_name",
            "assigned_vendor_contact", "updated_at",
        ])

        if "helpers" in request.data:
            from apps.sites.views import set_helpers_for_asset

            set_helpers_for_asset(device, request.data.get("helpers"), request.user)

        new_label = assignee_label(technician, vendor, contact)
        # No status change here, so the status signal won't fire — journal it.
        DeviceLifecycleEvent.objects.create(
            device=device,
            event_type=DeviceLifecycleEvent.EventType.REASSIGNMENT,
            from_value=previous or "",
            to_value=new_label,
            description=f"{ser.validated_data['reason']} · Reassigned to {new_label}",
            performed_by=request.user,
        )

        device.refresh_from_db()
        return Response(DeviceDetailSerializer(device, context={"request": request}).data)

    @action(detail=True, methods=["get"], url_path="same-kind")
    def same_kind(self, request, pk=None):
        """The other assets "Add from existing asset" can be applied to as well."""
        return Response([
            {"id": str(d.pk), "asset_code": d.asset_code, "display_name": d.display_name}
            for d in same_kind(self.get_object())
        ])

    @action(detail=True, methods=["post"], url_path="apply-route-template")
    def apply_route_template(self, request, pk=None):
        """Lay out this asset's build from the standard route for its type."""
        device = self.get_object()
        if device.source != Device.Source.INHOUSE:
            return Response(
                {"detail": "Only in-house builds have a production route."}, status=400
            )
        if not device.asset_type_id:
            return Response(
                {"detail": "Give the asset a type first — routes are held per asset type."},
                status=400,
            )
        template = ProductionRouteTemplate.objects.filter(asset_type=device.asset_type).first()
        if template is None:
            return Response(
                {"detail": (
                    f"No standard route saved for {device.asset_type.name} yet — "
                    f"define the steps here and save them as the route."
                )},
                status=404,
            )
        if device.production_steps.exists():
            return Response(
                {"detail": "This asset already has a route; clear it before applying another."},
                status=400,
            )

        with transaction.atomic():
            created = [
                ProductionStep.objects.create(
                    device=device,
                    step_number=step.step_number,
                    name=step.name,
                    # Where each operation happens is decided per project, so a
                    # standard route supplies the operations only.
                    expected_days=step.expected_days,
                )
                for step in template.steps.all()
            ]
        return Response(
            {"applied": len(created), "steps": ProductionStepSerializer(created, many=True).data}
        )

    @action(detail=True, methods=["post"], url_path="save-route-template")
    def save_route_template(self, request, pk=None):
        """Keep this asset's route as the standard for its type.

        Producing a type for the first time means working the sequence out;
        saving it means the next one starts from it.
        """
        device = self.get_object()
        if not device.asset_type_id:
            return Response(
                {"detail": "Give the asset a type first — routes are held per asset type."},
                status=400,
            )
        steps = list(device.production_steps.all())
        if not steps:
            return Response({"detail": "There is no route on this asset to save."}, status=400)

        with transaction.atomic():
            template, _ = ProductionRouteTemplate.objects.get_or_create(
                asset_type=device.asset_type, defaults={"created_by": request.user},
            )
            # Replace wholesale: the asset in hand is the current definition.
            template.steps.all().delete()
            for step in steps:
                ProductionRouteTemplateStep.objects.create(
                    template=template,
                    step_number=step.step_number,
                    name=step.name,
                    location=step.location,
                    workshop=step.workshop,
                    workshop_name=step.workshop_name,
                    expected_days=step.expected_days,
                )
        return Response({
            "asset_type": device.asset_type.name,
            "saved_steps": len(steps),
            "detail": f"Saved as the standard route for {device.asset_type.name}.",
        })

    @action(detail=True, methods=["post"], url_path="apply-component-template")
    def apply_component_template(self, request, pk=None):
        """Fill this asset's parts list from the standard one for its type."""
        device = self.get_object()
        if device.source != Device.Source.INHOUSE:
            return Response(
                {"detail": "Only in-house builds are assembled from our inventory."}, status=400
            )
        if not device.asset_type_id:
            return Response(
                {"detail": "Give the asset a type first — parts lists are held per asset type."},
                status=400,
            )
        template = ComponentTemplate.objects.filter(asset_type=device.asset_type).first()
        if template is None:
            return Response(
                {"detail": (
                    f"No standard components saved for {device.asset_type.name} yet — "
                    f"add them here and save them as the standard."
                )},
                status=404,
            )
        if device.components.exists():
            return Response(
                {"detail": "This asset already has components; clear them before applying a set."},
                status=400,
            )

        created = []
        with transaction.atomic():
            for line in template.lines.select_related("inventory_item", "inventory_unit_type"):
                # Go through the serializer so the name, category and supplier
                # are derived from inventory exactly as a hand-added line is.
                ser = AssetComponentSerializer(data={
                    "device": str(device.pk),
                    "inventory_item": str(line.inventory_item_id) if line.inventory_item_id else None,
                    "inventory_unit_type": (
                        str(line.inventory_unit_type_id) if line.inventory_unit_type_id else None
                    ),
                    "quantity": line.quantity,
                })
                ser.is_valid(raise_exception=True)
                created.append(ser.save())
        return Response({
            "applied": len(created),
            "components": AssetComponentSerializer(created, many=True).data,
        })

    @action(detail=True, methods=["post"], url_path="save-component-template")
    def save_component_template(self, request, pk=None):
        """Keep this asset's parts list as the standard for its type."""
        device = self.get_object()
        if not device.asset_type_id:
            return Response(
                {"detail": "Give the asset a type first — parts lists are held per asset type."},
                status=400,
            )
        components = list(device.components.all())
        if not components:
            return Response({"detail": "There are no components on this asset to save."}, status=400)

        with transaction.atomic():
            template, _ = ComponentTemplate.objects.get_or_create(
                asset_type=device.asset_type, defaults={"created_by": request.user},
            )
            # Replace wholesale: the asset in hand is the current definition.
            template.lines.all().delete()
            for component in components:
                ComponentTemplateLine.objects.create(
                    template=template,
                    inventory_item=component.inventory_item,
                    inventory_unit_type=component.inventory_unit_type,
                    quantity=component.quantity,
                )
        return Response({
            "asset_type": device.asset_type.name,
            "saved_lines": len(components),
            "detail": f"Saved as the standard components for {device.asset_type.name}.",
        })

    @action(detail=True, methods=["get"])
    def lifecycle(self, request, pk=None):
        device = self.get_object()
        events = device.lifecycle_events.order_by("-created_at")
        page = self.paginate_queryset(events)
        if page is not None:
            serializer = DeviceLifecycleEventSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = DeviceLifecycleEventSerializer(events, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=["get"])
    def status_summary(self, request):
        """Device count per status for dashboard widgets."""
        summary = Device.objects.values("status").annotate(count=Count("id")).order_by("status")
        return Response(summary)

    @action(detail=False, methods=["get"])
    def dashboard_stats(self, request):
        """Comprehensive device stats for the main dashboard."""
        total = Device.objects.count()
        by_status = dict(
            Device.objects.values_list("status").annotate(c=Count("id")).values_list("status", "c")
        )
        active_count = by_status.get("active", 0) + by_status.get("installed", 0)

        by_city = list(
            Device.objects.filter(current_site__isnull=False)
            .values(city=F("current_site__city"))
            .annotate(count=Count("id"))
            .order_by("-count")[:10]
        )
        by_region = list(
            Device.objects.filter(current_site__isnull=False)
            .values(region=F("current_site__state_province"))
            .annotate(count=Count("id"))
            .order_by("-count")
        )
        by_model_type = list(
            Device.objects.values(screen_type=F("device_model__screen_type"))
            .annotate(count=Count("id"))
            .order_by("-count")
        )

        return Response({
            "total": total,
            "working": active_count,
            "installed": by_status.get("installed", 0) + by_status.get("active", 0),
            "out_of_order": by_status.get("decommissioned", 0),
            "under_maintenance": by_status.get("under_maintenance", 0),
            "in_stock": by_status.get("in_stock", 0),
            "by_status": by_status,
            "by_city": by_city,
            "by_region": by_region,
            "by_model_type": by_model_type,
        })

    @action(detail=False, methods=["get"])
    def map_data(self, request):
        """Device locations with status for map rendering.

        Each pin names the project the asset belongs to, so the map can be
        read one project at a time. An asset reaches a project by its own
        link or by a scope row added from the project screen, and the second
        is how most of them get there — both are resolved here.
        """
        from apps.teams.models import Project, ProjectScopeItem

        devices = (
            Device.objects.filter(
                current_site__isnull=False,
                current_site__latitude__isnull=False,
                current_site__longitude__isnull=False,
            )
            .select_related("current_site")
            .annotate(
                open_tickets=Count(
                    "tickets",
                    filter=~Q(tickets__status__in=["closed", "approved", "rejected"]),
                )
            )
            .values(
                "id", "asset_code", "status", "open_tickets",
                "project_id", "project__name",
                "current_site__id",
                "current_site__name", "current_site__city",
                "current_site__state_province", "current_site__country",
                "current_site__latitude", "current_site__longitude",
            )
        )
        rows = list(devices)
        # One query for the scope rows, rather than one per pin.
        scoped = dict(
            ProjectScopeItem.objects.filter(device__in=[r["id"] for r in rows])
            .exclude(project=None)
            .values_list("device_id", "project_id")
        )
        names = dict(
            Project.objects.filter(pk__in=set(scoped.values())).values_list("id", "name")
        )
        for row in rows:
            if not row["project_id"] and row["id"] in scoped:
                row["project_id"] = scoped[row["id"]]
                row["project__name"] = names.get(scoped[row["id"]])
        return Response(rows)

    @action(detail=False, methods=["get"], url_path="export")
    def export(self, request):
        """Excel export of the asset registry (XC-01).

        Respects the caller's filters/search/ordering; capped at
        EXPORT_MAX_ROWS; journalled in the audit trail.
        """
        from .serializers import _warranty_status

        qs = self.filter_queryset(self.get_queryset())
        # ?ids=a,b,c - only the rows somebody ticked on the list.
        ids = [i for i in request.query_params.get("ids", "").split(",") if i]
        if ids:
            qs = qs.filter(id__in=ids)
        qs = qs[:EXPORT_MAX_ROWS]
        columns = [
            "Asset Code", "Serial Number", "Name", "Model", "Asset Type",
            "Status", "Category", "Source", "Batch Number", "Client", "Site", "Project",
            "Purchase Date", "Purchase Price", "Warranty Status",
        ]
        rows = []
        for d in qs:
            rows.append([
                d.asset_code,
                d.serial_number or "",
                d.display_name,
                str(d.device_model) if d.device_model_id else "",
                d.asset_type.name if d.asset_type_id else "",
                d.get_status_display(),
                d.get_held_as_display(),
                d.get_source_display(),
                d.batch_number,
                d.assigned_client.name if d.assigned_client_id else "",
                d.current_site.name if d.current_site_id else "",
                d.project.name if d.project_id else "",
                d.purchase_date,
                d.purchase_price,
                _warranty_status(d),
            ])
        log_export(request.user, "device", len(rows), export_params(request))
        return xlsx_response("assets", "Assets", columns, rows)

    @action(detail=True, methods=["get"], url_path="generated-documents")
    def generated_documents(self, request, pk=None):
        """Every document the system has produced for this asset, oldest first:
        the purchase order that bought it (and those for its components), the
        goods received notes, its work orders, the store's issue slips for its
        parts and the handover certificate. Each names the API path that
        prints it; that path checks its own rights."""
        from apps.inventory.models import GoodsReceipt, IssuanceRequest
        from apps.sites.models import DeviceInstallation
        from apps.workorders.models import WorkOrder

        device = self.get_object()

        def who(user):
            return (user.get_full_name() or user.username) if user else None

        docs = []
        lines = []
        if device.procurement_item_id:
            lines.append((device.procurement_item, "this asset"))
        for comp in device.components.filter(purchase_order_item__isnull=False).select_related(
            "purchase_order_item__purchase_order__supplier"
        ):
            lines.append((comp.purchase_order_item, comp.name))
        seen = {}
        for item, what in lines:
            po = item.purchase_order
            if po.pk in seen:
                seen[po.pk]["detail"] += f", {what}"
                continue
            seen[po.pk] = {
                "kind": "purchase_order", "title": f"Purchase order {po.po_number}",
                "detail": (f"{po.supplier.name} · " if po.supplier_id else "") + f"for {what}",
                "at": po.created_at, "url": f"/procurement/purchase-orders/{po.pk}/document/",
                "filename": f"{po.po_number}.pdf",
            }
            docs.append(seen[po.pk])
        receipts = (
            GoodsReceipt.objects.filter(lines__po_item__in=[item.pk for item, _ in lines])
            .select_related("purchase_order", "received_by").distinct()
        )
        for grn in receipts:
            docs.append({
                "kind": "goods_receipt", "title": f"Goods received note {grn.grn_number}",
                "detail": (f"against {grn.purchase_order.po_number}" if grn.purchase_order_id else grn.get_source_display())
                + (f" · received by {who(grn.received_by)}" if grn.received_by_id else ""),
                "at": grn.created_at, "url": f"/inventory/receipts/{grn.pk}/document/",
                "filename": f"{grn.grn_number}.pdf",
            })
        for wo in WorkOrder.objects.filter(device=device).exclude(status="cancelled").select_related("supplier"):
            docs.append({
                "kind": "work_order", "title": f"Work order {wo.wo_number}",
                "detail": (f"{wo.supplier.name} · " if wo.supplier_id else "") + wo.get_status_display(),
                "at": wo.created_at, "url": f"/work-orders/{wo.pk}/print/", "filename": f"{wo.wo_number}.pdf",
            })
        for req in IssuanceRequest.objects.filter(asset_component__device=device, quantity_issued__gt=0):
            docs.append({
                "kind": "issue_slip", "title": f"Material issue slip {req.request_number}",
                "detail": f"{req.quantity_issued} x {req.what}",
                "at": req.last_issued_at or req.updated_at,
                "url": f"/inventory/issuance-requests/{req.pk}/slip/", "filename": f"{req.request_number}.pdf",
            })
        for inst in DeviceInstallation.objects.filter(device=device).select_related("site"):
            record = getattr(inst, "handover", None)
            docs.append({
                "kind": "handover", "title": "Handover certificate",
                "detail": f"{inst.site.name} · " + (f"accepted by {record.accepted_by_name}" if record else "not signed yet"),
                "at": record.created_at if record else inst.created_at,
                "url": f"/sites/installations/{inst.pk}/handover-document/",
                "filename": f"handover-{device.asset_code}.pdf",
            })
        docs.sort(key=lambda d: d["at"])
        return Response([{**d, "at": d["at"].isoformat()} for d in docs])

    @action(detail=True, methods=["get"], url_path="issued-parts")
    def issued_parts(self, request, pk=None):
        """Everything the store has issued for this asset: for its build and
        for its maintenance visits, as the inventory log records it."""
        from django.db.models import Q

        from apps.inventory.models import IssuanceRequest

        device = self.get_object()
        rows = (
            IssuanceRequest.objects.filter(quantity_issued__gt=0)
            .filter(Q(asset_component__device=device) | Q(pigeon_component__device=device)
                    | Q(maintenance_schedule__device=device))
            .select_related("item", "unit_type", "maintenance_schedule", "maintenance_part_request")
            .order_by("-last_issued_at", "-created_at")
        )
        out = []
        for r in rows:
            part = getattr(r, "maintenance_part_request", None)
            out.append({
                "id": str(r.pk), "request_number": r.request_number,
                "name": r.what, "sku": r.item.sku if r.item_id else "",
                "quantity": r.quantity_issued,
                "returned": part.quantity_returned if part else 0,
                "serials": r.issued_serials or [],
                "for": "Maintenance" if r.maintenance_schedule_id else "Build",
                "schedule": str(r.maintenance_schedule_id) if r.maintenance_schedule_id else None,
                "schedule_title": r.maintenance_schedule.title if r.maintenance_schedule_id else "",
                "issued_at": r.last_issued_at,
                "received_by": r.received_by,
            })
        return Response(out)

    @action(detail=True, methods=["get"], url_path="bom")
    def bom_document(self, request, pk=None):
        """The asset's bill of materials as a PDF, for the floor."""
        from .documents import render_bom_pdf

        device = self.get_object()
        pdf = render_bom_pdf(device)
        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="bom-{device.asset_code}.pdf"'
        return response

    @action(detail=True, methods=["post"], url_path="ready-for-installation")
    def ready_for_installation(self, request, pk=None):
        """The build is finished: a finished route takes the asset to In Stock so
        it can be assigned to a site. Already stocked assets pass straight through."""
        device = self.get_object()
        if device.status == Device.Status.IN_STOCK:
            return Response(DeviceDetailSerializer(device, context={"request": request}).data)
        if device.status != Device.Status.IN_PRODUCTION:
            return Response(
                {"detail": f"{device.asset_code} is {device.get_status_display()} — only an asset in production is finished into stock."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # A vendor-supplied asset has no route of its own to finish.
        if device.source == Device.Source.INHOUSE and not device.route_complete:
            return Response(
                {"detail": "The production route is not finished yet — complete or skip every operation first."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        device._transition_user = request.user
        device._transition_reason = (
            "Production route complete — ready to assign for installation"
            if device.source == Device.Source.INHOUSE else "Vendor-supplied asset in hand — ready to assign for installation"
        )
        device.status = Device.Status.IN_STOCK
        device.save(update_fields=["status", "updated_at"])
        return Response(DeviceDetailSerializer(device, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="label")
    def label(self, request, pk=None):
        """Generate (or refresh) the printable QR/barcode label for this device.

        The label encodes ``asset_code``, which the mobile scanner resolves via
        the device search endpoint. Re-generating reuses the current AssetCode
        row so repeated prints don't stack duplicate records.
        """
        device = self.get_object()
        fmt = request.data.get("format", AssetCode.LabelFormat.QR)
        if fmt not in AssetCode.LabelFormat.values:
            return Response(
                {"format": [f"Must be one of: {', '.join(AssetCode.LabelFormat.values)}."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        code_obj = persist_asset_code(device, fmt, request.data.get("label_size"))
        return Response(AssetCodeSerializer(code_obj, context={"request": request}).data)

    @action(detail=False, methods=["post"], url_path="labels")
    def labels(self, request):
        """Bulk label print (WF-05): one PDF, one label per page.

        Body: ``{"ids": [uuid, ...], "format": "qr"|"code128"}``. Uses the
        same rendering, AssetCode ledger and role gate as the single-label
        action (POST under AdminManagerWriteElseRead → managers only).
        Capped at ``LABEL_BATCH_MAX`` devices per request; any id that
        doesn't resolve fails the whole batch with a 400 naming it.
        """
        ids = request.data.get("ids")
        if not isinstance(ids, list) or not ids:
            return Response(
                {"ids": ["Provide a non-empty list of device ids."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(ids) > LABEL_BATCH_MAX:
            return Response(
                {"ids": [f"At most {LABEL_BATCH_MAX} devices per batch (got {len(ids)})."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            ids = [uuid.UUID(str(i)) for i in ids]
        except (ValueError, AttributeError, TypeError):
            return Response(
                {"ids": ["All ids must be valid UUIDs."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Repeated ids collapse to one page/label — dedupe before resolving
        # so the missing-id check compares against distinct ids only.
        ids = list(dict.fromkeys(ids))

        fmt = request.data.get("format", AssetCode.LabelFormat.QR)
        if fmt not in AssetCode.LabelFormat.values:
            return Response(
                {"format": [f"Must be one of: {', '.join(AssetCode.LabelFormat.values)}."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        devices = list(
            self.get_queryset().filter(pk__in=ids).order_by("asset_code")
        )
        # A partial batch must not silently print fewer pages — name every
        # id that didn't resolve so the caller can fix the selection.
        found = {d.pk for d in devices}
        missing = [str(i) for i in ids if i not in found]
        if missing:
            return Response(
                {"ids": [f"Unknown device ids: {', '.join(missing)}."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Persist the ledger exactly like the single-label action so bulk
        # prints leave the same AssetCode trail behind.
        label_size = request.data.get("label_size")
        for device in devices:
            persist_asset_code(device, fmt, label_size)

        pdf = render_labels_pdf(devices, fmt)
        filename = f"labels-{fmt}-{timezone.localdate().isoformat()}.pdf"
        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


def _approved_budget_project(device):
    """The project whose approved budget priced this asset, if any."""
    from apps.teams.models import ProjectScopeItem

    plan = getattr(device.project, "cost_plan", None) if device.project_id else None
    if plan is not None and plan.status == "approved":
        return device.project
    row = (
        ProjectScopeItem.objects.filter(device=device, project__cost_plan__status="approved")
        .select_related("project").first()
    )
    return row.project if row else None


def _refuse_if_priced_in_approved_budget(device):
    """Prices are not structure: they may change while the budget is open,
    and are fixed once it is approved — revise the budget to change them."""
    project = _approved_budget_project(device) if device is not None else None
    if project is not None:
        raise PermissionDenied(
            f"{device.asset_code} is priced in the approved budget of {project.name} — "
            "revise that budget to change prices."
        )


def _vendor_details(data):
    """(name, contact) of the installing vendor.

    A vendor picked from the register names itself and brings its own contact;
    one that is not on the register is described by hand.
    """
    supplier = data.get("assigned_vendor")
    contact = (data.get("assigned_vendor_contact") or "").strip()
    if supplier is None:
        return (data.get("assigned_vendor_name") or "").strip(), contact
    if not contact:
        contact = " · ".join(x for x in (supplier.contact_person, supplier.contact_phone) if x)
    return supplier.name, contact


def _budget_block_response(component):
    """A 400 when the asset's project has a budget that is not approved yet.

    Planning precedes execution: until the estimate is signed off, nothing is
    drawn from stock or bought for the project.
    """
    from apps.teams.costing import blocking_budget

    project = blocking_budget(component.device)
    if project is None:
        return None
    plan = project.cost_plan
    return Response(
        {"detail": (
            f"The budget for {project.name} is {plan.get_status_display().lower()} — "
            f"execution starts once it is approved."
        )},
        status=400,
    )


def _refuse_if_vendor_asset(device, what: str):
    """A vendor-supplied asset arrives complete: it is bought, not built, so
    it carries no components or production route of its own."""
    if device is not None and device.source != Device.Source.INHOUSE:
        raise ValidationError({
            "device": f"{device.asset_code} is {device.get_source_display()} — it arrives complete "
                      f"from the vendor and has no {what} of its own."
        })


class AssetComponentViewSet(viewsets.ModelViewSet):
    queryset = (
        AssetComponent.objects.select_related(
            "device", "supplier", "inventory_item__material_type", "inventory_unit", "inventory_unit_type"
        )
        .prefetch_related("warranties")
        .all()
    )
    serializer_class = AssetComponentSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = "view_assets"
    write_capability = "edit_assets"
    action_capabilities = {
        # Asking for more is not the same as being granted it. The people who
        # meet the shortfall on site are the ones who know about it, so anyone
        # may raise the request; deciding it is checked inside.
        "increase_quantity": None, "approve_increase": None, "reject_increase": None,
        # How a requirement is met is the project's call: checked inside,
        # where the project is known, so its manager's word counts.
        "fulfil_from_stock": None, "mark_for_procurement": None, "reset_fulfilment": None,
        "keep_in_pigeon_hole": None,
    }
    filterset_fields = ["device", "component_type", "inventory_item", "inventory_unit", "inventory_unit_type"]
    search_fields = ["name", "serial_number"]

    # Components are requirements, not withdrawals: adding or removing one
    # never moves stock. The warehouse is touched only by the fulfilment
    # actions below, which the project screen drives.

    def _require(self, request, component, capability):
        if can_for_project(request.user, _project_of(component.device), capability):
            return None
        return Response(
            {"detail": "That is for the project's manager or whoever decides how requirements are met."},
            status=status.HTTP_403_FORBIDDEN,
        )

    # 10: once the project is executing, the build definition is frozen. The
    # budget approved this parts list and this route; only status moves now.
    def _refuse_if_locked(self, device):
        if device is not None and device.is_locked:
            raise PermissionDenied(
                f"{device.asset_code} is in execution — its components and production "
                "route are fixed. Only the asset's status can change now."
            )

    def perform_create(self, serializer):
        self._refuse_if_locked(serializer.validated_data.get("device"))
        _refuse_if_vendor_asset(serializer.validated_data.get("device"), "components" if isinstance(self, AssetComponentViewSet) else "production route")
        super().perform_create(serializer)

    # Cost fields a planner may type while the budget is open; everything
    # else on a component is structure and freezes with execution.
    PRICE_FIELDS = {"planned_unit_price"}

    def perform_update(self, serializer):
        touched = set(serializer.validated_data)
        if touched and touched <= self.PRICE_FIELDS:
            _refuse_if_priced_in_approved_budget(serializer.instance.device)
        else:
            self._refuse_if_locked(serializer.instance.device)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        self._refuse_if_locked(instance.device)
        super().perform_destroy(instance)


    @action(detail=True, methods=["post"])
    def replace(self, request, pk=None):
        """Swap the part on a line for another of the same kind - a stock item
        for a stock item, a unique product for a unique product. The quantity
        stays; frozen with the rest of the build once execution starts."""
        from apps.assets.serializers import describe_requirement
        from apps.inventory.models import InventoryItem, InventoryUnitType, IssuanceRequest

        component = self.get_object()
        self._refuse_if_locked(component.device)
        unique = component.inventory_unit_type_id is not None
        if not unique and component.inventory_item_id is None:
            return Response({"detail": "This line is not tied to a generic item, so there is nothing to swap."}, status=400)
        key = "inventory_unit_type" if unique else "inventory_item"
        new = (InventoryUnitType if unique else InventoryItem).objects.filter(pk=request.data.get(key) or None).first()
        if new is None:
            return Response({key: ["Pick the unique item to use instead." if unique else "Pick the generic item to use instead."]}, status=400)
        if new.pk == getattr(component, f"{key}_id"):
            return Response({key: ["That is the part already on this line."]}, status=400)
        decided = component.fulfilment != AssetComponent.Fulfilment.PENDING or component.issuance_requests.exclude(
            status=IssuanceRequest.Status.CANCELLED).exists()
        if decided:
            return Response({"detail": (
                f"How '{component.name}' is met is already decided ({component.get_fulfilment_display()}) - "
                "undo that decision first, then replace it."
            )}, status=400)
        clash = component.device.components.exclude(pk=component.pk).filter(**{key: new}).first()
        if clash is not None:
            return Response({key: [
                f"'{clash.name}' is already on this asset (×{clash.quantity}) - increase that line instead."
            ]}, status=400)

        setattr(component, key, new)
        for field, value in describe_requirement(None if unique else new, new if unique else None).items():
            setattr(component, field, value)
        # A different part is priced afresh in the budget.
        component.planned_unit_price = None
        component.save()
        return Response(AssetComponentSerializer(component, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["post"], url_path="fulfil-from-stock")
    def fulfil_from_stock(self, request, pk=None):
        denied = self._require(request, self.get_object(), "decide_requirements")
        if denied is not None:
            return denied
        """Ask the store to cover this requirement (or part of it) from stock.

        Stock leaves the warehouse from one desk only, so deciding to use
        inventory raises a request rather than moving the goods here. The
        storekeeper issues it — in full or in part — and that is what advances
        the requirement.
        """
        from apps.inventory.models import IssuanceRequest

        component = self.get_object()
        blocked = _budget_block_response(component)
        if blocked is not None:
            return blocked
        try:
            quantity = int(request.data.get("quantity", component.outstanding_quantity))
        except (TypeError, ValueError):
            return Response({"quantity": ["Must be a whole number."]}, status=400)
        if quantity < 1:
            return Response({"quantity": ["Ask for at least one."]}, status=400)
        if quantity > component.outstanding_quantity:
            return Response({"quantity": [
                f"Only {component.outstanding_quantity} of this requirement is still outstanding."
            ]}, status=400)

        # Anything already queued counts against what is left to ask for.
        already_open = sum(
            row.outstanding_quantity
            for row in component.issuance_requests.exclude(
                status=IssuanceRequest.Status.CANCELLED
            )
        )
        if already_open + quantity > component.outstanding_quantity:
            return Response({"quantity": [
                f"Only {component.undecided_quantity} of this line is still to be decided "
                f"({already_open} already asked for)."
            ]}, status=400)

        # The store can only give what is on the shelf and not already promised.
        on_shelf = component.available_quantity
        free = component.free_quantity
        if on_shelf <= 0:
            return Response({"quantity": ["Nothing in stock — procure this line instead."]}, status=400)
        if quantity > free:
            return Response({"quantity": [
                f"Only {free} in stock" + (f" not already asked for" if already_open else "")
                + f" — ask the store for {free} and procure the rest."
            ]}, status=400)

        with transaction.atomic():
            component.fulfilment = (
                AssetComponent.Fulfilment.PROCUREMENT if component.procure_quantity
                else AssetComponent.Fulfilment.FROM_STOCK
            )
            component.save(update_fields=["fulfilment", "updated_at"])
            issuance_request = IssuanceRequest.objects.create(
                item=component.inventory_item,
                unit_type=component.inventory_unit_type,
                quantity_requested=quantity,
                source=IssuanceRequest.Source.PROJECT,
                purpose=f"{component.device.asset_code} · {component.name}",
                project=component.device.project,
                asset_component=component,
                requested_by=request.user,
            )

        component.refresh_from_db()
        # The store has a request on its queue from this moment.
        notices.ask(
            "issue_stock", exclude=[request.user], kind="request_raised",
            title=f"Material requested: {component.name}",
            message=f"{quantity} for {component.device.asset_code} · {issuance_request.request_number}",
            link="/inventory?tab=requests", ref=f"issue:{issuance_request.pk}",
            data={"request": str(issuance_request.pk)},
        )
        return Response({
            "component": AssetComponentSerializer(component).data,
            "requested": quantity,
            "request_number": issuance_request.request_number,
        })

    @action(detail=True, methods=["post"], url_path="pigeon-hole")
    def keep_in_pigeon_hole(self, request, pk=None):
        """Keep some of this part apart for the project, as contingency.

        The store is asked, like any material request, and sets the quantity
        aside in the project's pigeon hole rather than handing it over. Short
        on the shelf, the store procures it the usual way.
        """
        from apps.inventory.models import IssuanceRequest

        component = self.get_object()
        denied = self._require(request, component, "decide_requirements")
        if denied is not None:
            return denied
        blocked = _budget_block_response(component)
        if blocked is not None:
            return blocked
        project = component.device.project_on
        if project is None:
            return Response({"detail": "This asset is on no project, so there is no pigeon hole to keep it in."}, status=400)
        if not (component.inventory_item_id or component.inventory_unit_type_id):
            return Response({"detail": "This line is not tied to a generic item, so there is nothing to keep."}, status=400)
        try:
            quantity = int(request.data.get("quantity"))
        except (TypeError, ValueError):
            return Response({"quantity": ["Must be a whole number."]}, status=400)
        if quantity < 1:
            return Response({"quantity": ["Keep at least one."]}, status=400)
        # The pigeon hole is a rack in the store: say which, so the store
        # knows where to put it and anyone can find it later.
        from apps.inventory.models import PigeonHole

        rack = (request.data.get("rack") or "").strip()[:50]
        hole, _ = PigeonHole.objects.get_or_create(
            project=project, item=component.inventory_item, unit_type=component.inventory_unit_type,
        )
        if not rack and not hole.rack:
            return Response({"rack": ["Say which rack it is kept on."]}, status=400)
        if rack and rack != hole.rack:
            hole.rack = rack
            hole.save(update_fields=["rack", "updated_at"])
        from .services import pigeon_deciders

        # Holding stock back from general use is the asker's manager's call:
        # the store is asked only once it is approved. Somebody at the top of
        # their line approves their own.
        asked = IssuanceRequest.objects.create(
            item=component.inventory_item, unit_type=component.inventory_unit_type,
            quantity_requested=quantity, source=IssuanceRequest.Source.PROJECT,
            purpose=f"Pigeon hole · {component.device.asset_code} · {component.name}",
            project=project, into_pigeon_hole=True, pigeon_component=component, requested_by=request.user,
            status=IssuanceRequest.Status.APPROVAL,
        )
        deciders = pigeon_deciders(asked)
        if [u.pk for u in deciders] == [request.user.pk]:
            self._approve_pigeon(asked, request.user)
        else:
            notices.notify(
                deciders, exclude=[request.user], kind="approval_requested", actionable=True, email=True,
                title=f"Pigeon hole needs approval: {component.name}",
                message=(f"{notices.who(request.user)} wants {quantity} kept on rack {hole.rack} for "
                         f"{project.project_code or project.name} · {asked.request_number}"),
                link=f"/projects?project={project.pk}&tab=execution", ref=f"pigeon:{asked.pk}",
                data={"request": str(asked.pk)},
            )
        component = AssetComponent.objects.prefetch_related("pigeon_requests").get(pk=component.pk)
        return Response({
            "component": AssetComponentSerializer(component).data,
            "requested": quantity, "request_number": asked.request_number,
            "approved": asked.status != IssuanceRequest.Status.APPROVAL,
        }, status=201)

    def _approve_pigeon(self, asked, user):
        """Approved: now the store is asked to set it aside."""
        from django.utils import timezone

        from apps.inventory.models import IssuanceRequest, PigeonHole

        asked.status = IssuanceRequest.Status.PENDING
        asked.approved_by, asked.approved_at = user, timezone.now()
        asked.save(update_fields=["status", "approved_by", "approved_at", "updated_at"])
        rack = PigeonHole.objects.filter(
            project_id=asked.project_id, item_id=asked.item_id, unit_type_id=asked.unit_type_id,
        ).values_list("rack", flat=True).first()
        project = asked.project
        notices.ask(
            "issue_stock", exclude=[user], kind="request_raised",
            title=f"Keep in pigeon hole: {asked.what}",
            message=(f"{asked.quantity_requested} for {project.project_code or project.name}"
                     + (f" on rack {rack}" if rack else "") + f" · {asked.request_number}"),
            link="/inventory?tab=requests", ref=f"issue:{asked.pk}", data={"request": str(asked.pk)},
        )

    @action(detail=True, methods=["post"], url_path="pigeon-decision")
    def pigeon_decision(self, request, pk=None):
        """The asker's manager approves, or turns down, keeping stock in the
        project's pigeon hole. Body: {"request": id, "approve": bool, "note"}."""
        from apps.inventory.models import IssuanceRequest

        from .services import may_decide, pigeon_deciders

        component = self.get_object()
        asked = IssuanceRequest.objects.filter(
            pk=request.data.get("request"), pigeon_component=component, status=IssuanceRequest.Status.APPROVAL,
        ).select_related("project", "requested_by").first()
        if asked is None:
            return Response({"detail": "Nothing is waiting for approval here."}, status=400)
        deciders = pigeon_deciders(asked)
        if not may_decide(request.user, deciders):
            names = ", ".join(
                u.get_full_name() or u.username for u in deciders
                if u.role != u.Role.SUPER_ADMIN and not u.is_superuser
            )
            return Response(
                {"detail": "Approved above the person who asked for it" + (f" — {names}." if names else ".")},
                status=403,
            )
        approve = request.data.get("approve") in (True, "true", "1", 1)
        note = (request.data.get("note") or "").strip()
        notices.resolve(f"pigeon:{asked.pk}")
        if approve:
            self._approve_pigeon(asked, request.user)
        else:
            asked.status = IssuanceRequest.Status.CANCELLED
            asked.notes = ((asked.notes + "\n") if asked.notes else "") + (
                f"Turned down by {notices.who(request.user)}" + (f": {note}" if note else "")
            )
            asked.save(update_fields=["status", "notes", "updated_at"])
        if asked.requested_by_id:
            project = asked.project
            notices.tell(
                [asked.requested_by], exclude=[request.user], kind="approval_decided",
                title=f"Pigeon hole {'approved' if approve else 'turned down'}: {component.name}",
                message=f"{asked.quantity_requested} · {asked.request_number}" + (f" — {note}" if note else ""),
                link=f"/projects?project={project.pk}&tab=execution" if project else "/inventory?tab=requests",
                data={"request": str(asked.pk)},
            )
        component = AssetComponent.objects.prefetch_related("pigeon_requests").get(pk=component.pk)
        return Response(AssetComponentSerializer(component).data)

    @action(detail=True, methods=["post"], url_path="mark-for-procurement")
    def mark_for_procurement(self, request, pk=None):
        """Flag this requirement to be bought.

        Deliberately allowed even when the warehouse has enough — whether to
        consume stock or buy new is the user's call, not the system's.
        """
        component = self.get_object()
        denied = self._require(request, component, "decide_requirements")
        if denied is not None:
            return denied
        blocked = _budget_block_response(component)
        if blocked is not None:
            return blocked
        if component.outstanding_quantity == 0:
            return Response(
                {"detail": "This requirement is already fully covered."}, status=400
            )
        undecided = component.undecided_quantity
        if undecided == 0:
            return Response({"quantity": ["Every unit of this line already has a decision."]}, status=400)
        try:
            quantity = int(request.data.get("quantity", undecided))
        except (TypeError, ValueError):
            return Response({"quantity": ["Must be a whole number."]}, status=400)
        if quantity < 1:
            return Response({"quantity": ["Buy at least one."]}, status=400)
        if quantity > undecided:
            return Response({"quantity": [
                f"Only {undecided} of this line is still to be decided."
            ]}, status=400)
        from apps.inventory.models import IssuanceRequest

        with transaction.atomic():
            component.fulfilment = AssetComponent.Fulfilment.PROCUREMENT
            component.save(update_fields=["fulfilment", "updated_at"])
            # The goods still come through the store: queue the issue now,
            # marked as waiting on procurement, for exactly what is being bought.
            IssuanceRequest.objects.create(
                item=component.inventory_item,
                unit_type=component.inventory_unit_type,
                quantity_requested=quantity,
                source=IssuanceRequest.Source.PROJECT,
                purpose=f"{component.device.asset_code} · {component.name} — procurement in progress",
                project=component.device.project,
                asset_component=component,
                requested_by=request.user,
                awaiting_procurement=True,
            )
        # Journalled on the asset so the decision is visible there, but the
        # build has not started, so the status is left alone.
        DeviceLifecycleEvent.objects.create(
            device=component.device,
            event_type=DeviceLifecycleEvent.EventType.NOTE,
            description=(
                f"{component.name} × {quantity} flagged for procurement"
            ),
            performed_by=request.user,
            metadata={"component": str(component.pk)},
        )
        project = _project_of(component.device)
        notices.ask(
            "raise_po", exclude=[request.user], kind="request_raised",
            title=f"To procure: {component.name}",
            message=f"{quantity} for {component.device.asset_code}" + (f" · {project.name}" if project else ""),
            link="/procurement?tab=requisitions", ref=f"procure:{component.pk}", data={"component": str(component.pk)},
        )
        return Response(AssetComponentSerializer(component).data)

    # Why a requirement grew once the job was under way. On site the plan
    # meets reality: parts get damaged in handling, the count was wrong, or
    # something arrives faulty — and the project still has to be finished.
    INCREASE_REASONS = {
        "damaged": "Damaged / manhandled",
        "miscalculated": "Miscalculated",
        "faulty": "Faulty on arrival",
        "other": "Other",
    }

    @action(detail=True, methods=["post"], url_path="increase-quantity")
    def increase_quantity(self, request, pk=None):
        """Ask for more than was planned, recording why.

        The extra spends money that was already signed off, so the request
        waits for a manager instead of taking effect where it is typed.
        """
        component = self.get_object()
        if component.pending_increase:
            return Response(
                {"detail": "An increase is already waiting for approval on this line."},
                status=400,
            )
        try:
            additional = int(request.data.get("additional", 0))
        except (TypeError, ValueError):
            return Response({"additional": ["Must be a whole number."]}, status=400)
        if additional < 1:
            return Response({"additional": ["Add at least one."]}, status=400)
        reason = str(request.data.get("reason", ""))
        if reason not in self.INCREASE_REASONS:
            return Response(
                {"reason": [f"Choose one of: {', '.join(self.INCREASE_REASONS)}."]}, status=400
            )
        notes = (request.data.get("notes") or "").strip()
        if reason == "other" and not notes:
            return Response({"notes": ["Say what happened."]}, status=400)

        component.pending_increase = additional
        component.increase_reason = reason
        component.increase_notes = notes
        component.increase_requested_by = request.user
        component.increase_requested_at = timezone.now()
        component.save(update_fields=[
            "pending_increase", "increase_reason", "increase_notes",
            "increase_requested_by", "increase_requested_at", "updated_at",
        ])

        label = self.INCREASE_REASONS[reason]
        project = _project_of(component.device)
        # Up the asker's line only: a request goes to the people above them.
        from .services import increase_deciders

        notices.notify(
            increase_deciders(component), kind="approval_requested", actionable=True, email=True,
            exclude=[request.user],
            title=f"Quantity increase needs approval: {component.name}",
            message=f"+{additional} on {component.device.asset_code} · {label}" + (f" — {notes}" if notes else ""),
            link=(f"/projects?project={project.pk}&tab=execution" if project else f"/assets?device={component.device_id}"),
            ref=f"increase:{component.pk}", data={"component": str(component.pk)},
        )
        DeviceLifecycleEvent.objects.create(
            device=component.device,
            event_type=DeviceLifecycleEvent.EventType.NOTE,
            description=(
                f"{component.name}: increase of {additional} requested "
                f"({label})" + (f" — {notes}" if notes else "")
            ),
            performed_by=request.user,
            metadata={
                "component": str(component.pk), "reason": reason, "additional": additional,
            },
        )
        component.refresh_from_db()
        return Response(AssetComponentSerializer(component).data)

    def _increase_decision(self, request, component):
        """Guard shared by the two decisions on a requested increase."""
        from .services import increase_deciders, may_decide_increase

        if not component.pending_increase:
            return Response(
                {"detail": "Nothing is waiting for approval on this line."}, status=400
            )
        # Decided above the asker, never below: a subordinate does not sign
        # off their manager's request.
        if not may_decide_increase(request.user, component):
            names = ", ".join(
                u.get_full_name() or u.username for u in increase_deciders(component)
                if u.role != u.Role.SUPER_ADMIN and not u.is_superuser
            )
            return Response(
                {"detail": "This increase is decided above the person who asked for it"
                           + (f" — {names}." if names else ".")},
                status=403,
            )
        return None

    def _tell_the_asker(self, component, asked_by, approved, additional, notes=""):
        notices.resolve(f"increase:{component.pk}")
        project = _project_of(component.device)
        notices.tell(
            [asked_by], exclude=[self.request.user], kind="approval_decided",
            title=f"Increase {'approved' if approved else 'turned down'}: {component.name}",
            message=f"+{additional} on {component.device.asset_code}" + (f" — {notes}" if notes else ""),
            link=(f"/projects?project={project.pk}&tab=execution" if project else f"/assets?device={component.device_id}"),
            data={"component": str(component.pk)},
        )

    CLEARED_INCREASE_FIELDS = [
        "pending_increase", "increase_reason", "increase_notes",
        "increase_requested_by", "increase_requested_at", "updated_at",
    ]

    def _clear_increase(self, component):
        component.pending_increase = None
        component.increase_reason = ""
        component.increase_notes = ""
        component.increase_requested_by = None
        component.increase_requested_at = None

    @action(detail=True, methods=["post"], url_path="approve-increase")
    def approve_increase(self, request, pk=None):
        """Grant a requested increase, raising what the asset needs."""
        component = self.get_object()
        denied = self._increase_decision(request, component)
        if denied is not None:
            return denied

        additional = component.pending_increase
        label = self.INCREASE_REASONS.get(component.increase_reason, component.increase_reason)
        notes, asked_by = component.increase_notes, component.increase_requested_by
        before = component.quantity
        component.quantity = before + additional
        fields = ["quantity", *self.CLEARED_INCREASE_FIELDS]
        # A line that was fully covered is short again, so it needs a fresh
        # stock-or-procure decision for the extra.
        if component.fulfilment == AssetComponent.Fulfilment.FULFILLED:
            component.fulfilment = AssetComponent.Fulfilment.PENDING
            fields.append("fulfilment")
        self._clear_increase(component)
        component.save(update_fields=fields)

        DeviceLifecycleEvent.objects.create(
            device=component.device,
            event_type=DeviceLifecycleEvent.EventType.NOTE,
            description=(
                f"{component.name}: required quantity raised {before} → {component.quantity} "
                f"({label}, approved)" + (f" — {notes}" if notes else "")
            ),
            performed_by=request.user,
            metadata={
                "component": str(component.pk), "reason": label,
                "from": before, "to": component.quantity,
                "requested_by": str(asked_by.pk) if asked_by else None,
            },
        )
        component.refresh_from_db()
        self._tell_the_asker(component, asked_by, True, additional)
        return Response(AssetComponentSerializer(component).data)

    @action(detail=True, methods=["post"], url_path="reject-increase")
    def reject_increase(self, request, pk=None):
        """Turn a requested increase down; the requirement does not move."""
        component = self.get_object()
        denied = self._increase_decision(request, component)
        if denied is not None:
            return denied

        additional = component.pending_increase
        asked_by = component.increase_requested_by
        decision_notes = (request.data.get("notes") or "").strip()
        self._clear_increase(component)
        component.save(update_fields=self.CLEARED_INCREASE_FIELDS)

        DeviceLifecycleEvent.objects.create(
            device=component.device,
            event_type=DeviceLifecycleEvent.EventType.NOTE,
            description=(
                f"{component.name}: increase of {additional} turned down"
                + (f" — {decision_notes}" if decision_notes else "")
            ),
            performed_by=request.user,
            metadata={"component": str(component.pk), "additional": additional},
        )
        component.refresh_from_db()
        self._tell_the_asker(component, asked_by, False, additional, decision_notes)
        return Response(AssetComponentSerializer(component).data)

    @action(detail=True, methods=["post"], url_path="reset-fulfilment")
    def reset_fulfilment(self, request, pk=None):
        """Undo the decision, returning anything already issued to stock."""
        from apps.inventory.models import IssuanceRequest
        from apps.inventory.services import return_stock_for_component

        component = self.get_object()
        # Deciding is the supervisor's; taking a decision back is above them.
        denied = self._require(request, component, "undo_requirement_decisions")
        if denied is not None:
            return denied
        notices.resolve(f"procure:{component.pk}")
        for req in component.issuance_requests.all():
            notices.resolve(f"issue:{req.pk}")
        with transaction.atomic():
            # Anything still queued with the store is no longer wanted.
            component.issuance_requests.exclude(
                status=IssuanceRequest.Status.CANCELLED
            ).update(status=IssuanceRequest.Status.CANCELLED)
            return_stock_for_component(component, request.user)
            component.refresh_from_db()
            component.fulfilment = AssetComponent.Fulfilment.PENDING
            # Release the PO link too: the decision is being undone, so the
            # requirement must be offerable for procurement again.
            component.purchase_order_item = None
            component.save(update_fields=["fulfilment", "purchase_order_item", "updated_at"])
        component.refresh_from_db()
        return Response(AssetComponentSerializer(component).data)


class ProductionStepViewSet(viewsets.ModelViewSet):
    """The production route for an in-house build.

    The initiator lays the steps out up front; the shop floor walks them
    through a guarded status flow so the asset always says where it physically
    is — including while it sits at an outside workshop.
    """

    queryset = ProductionStep.objects.select_related(
        "device", "workshop", "assigned_to"
    ).all()
    serializer_class = ProductionStepSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = "view_assets"
    write_capability = "edit_assets"
    action_capabilities = {
        # The floor advances steps; the project decides where each is done.
        # Both are checked inside, against the step and its project.
        "transition": None, "decide": None, "send_back": None,
    }

    # 10: once the project is executing, the build definition is frozen. The
    # budget approved this parts list and this route; only status moves now.
    def _refuse_if_locked(self, device):
        if device is not None and device.is_locked:
            raise PermissionDenied(
                f"{device.asset_code} is in execution — its components and production "
                "route are fixed. Only the asset's status can change now."
            )

    def perform_create(self, serializer):
        self._refuse_if_locked(serializer.validated_data.get("device"))
        _refuse_if_vendor_asset(serializer.validated_data.get("device"), "components" if isinstance(self, AssetComponentViewSet) else "production route")
        super().perform_create(serializer)

    # The planned cost may be typed while the budget is open and freezes with
    # approval; the route itself (names, order, where) freezes with execution.
    PRICE_FIELDS = {"planned_cost"}
    # What the work really cost is recorded while it happens — after approval,
    # while execution is locked — so these fields are never frozen.
    EXECUTION_FIELDS = {"actual_cost", "notes"}

    def perform_update(self, serializer):
        touched = set(serializer.validated_data)
        step = serializer.instance
        if "actual_cost" in touched:
            # An operation given to a vendor costs what its work order charges,
            # the way a bought part costs what its PO charged — not typed in.
            order = step.live_work_order
            if order is not None:
                raise ValidationError({"actual_cost": [
                    f"'{step.name}' is on work order {order.wo_number} — its cost is what that order "
                    "charges, not typed in."
                ]})
        if touched and touched <= self.EXECUTION_FIELDS:
            pass
        elif touched and touched <= self.PRICE_FIELDS | self.EXECUTION_FIELDS:
            _refuse_if_priced_in_approved_budget(step.device)
        else:
            self._refuse_if_locked(step.device)
        super().perform_update(serializer)

    def perform_destroy(self, instance):
        self._refuse_if_locked(instance.device)
        super().perform_destroy(instance)

    filterset_fields = ["device", "status", "location"]
    search_fields = ["name", "workshop_name", "device__asset_code"]
    ordering_fields = ["step_number", "created_at"]

    @action(detail=True, methods=["post"])
    def move(self, request, pk=None):
        """Shift a step one place up or down the route.

        Sequence is the whole point of a routing, and the order it was typed in
        is rarely the order it should run in. Numbers are swapped with the
        neighbour rather than renumbered, so nothing else in the route shifts.
        """
        step = self.get_object()
        self._refuse_if_locked(step.device)
        direction = str(request.data.get("direction", "")).lower()
        if direction not in ("up", "down"):
            return Response({"direction": "Send 'up' or 'down'."}, status=400)

        siblings = ProductionStep.objects.filter(device_id=step.device_id)
        if direction == "up":
            neighbour = siblings.filter(step_number__lt=step.step_number).order_by("-step_number").first()
        else:
            neighbour = siblings.filter(step_number__gt=step.step_number).order_by("step_number").first()
        if neighbour is None:
            return Response(
                {"detail": f"'{step.name}' is already {'first' if direction == 'up' else 'last'}."},
                status=400,
            )

        with transaction.atomic():
            # (device, step_number) is unique, so park one number out of the
            # way before the swap instead of colliding mid-update.
            parking = (
                siblings.order_by("-step_number").values_list("step_number", flat=True).first() or 0
            ) + 1
            mine, theirs = step.step_number, neighbour.step_number
            ProductionStep.objects.filter(pk=step.pk).update(step_number=parking)
            ProductionStep.objects.filter(pk=neighbour.pk).update(step_number=mine)
            ProductionStep.objects.filter(pk=step.pk).update(step_number=theirs)
            # Renumber so the sequence reads 1..n with no gaps left by deletes;
            # park everything high first so no two rows collide on the way.
            ordered = list(siblings.order_by("step_number", "created_at").values_list("pk", flat=True))
            offset = len(ordered) + parking
            for n, pk in enumerate(ordered, start=1):
                ProductionStep.objects.filter(pk=pk).update(step_number=offset + n)
            for n, pk in enumerate(ordered, start=1):
                ProductionStep.objects.filter(pk=pk).update(step_number=n)

        steps = ProductionStep.objects.filter(device_id=step.device_id).select_related(
            "workshop", "assigned_to"
        )
        return Response(ProductionStepSerializer(steps, many=True).data)

    @action(detail=True, methods=["post"], url_path="decide")
    def decide(self, request, pk=None):
        """Execution decision for one operation: done in-house, or given to a
        vendor. 'external' asks for a work order — the request lands under
        Work Orders › Requests, where the vendor is chosen and the order raised."""
        step = self.get_object()
        if not can_for_project(request.user, _project_of(step.device), "decide_requirements"):
            return Response(
                {"detail": "Where an operation is done is the project's call — its manager or whoever decides requirements."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if step.live_work_orders().exists():
            return Response(
                {"detail": f"'{step.name}' is on a work order — cancel that first to change the decision."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if step.work_order_requested:
            # Asking for a work order hands the operation to Work Orders. It
            # comes back the way it went — they send it back under Work
            # Orders > Requests, with a reason, and it is undecided again.
            # Taking it back quietly from this screen left their queue
            # holding a request for work the floor had already started.
            return Response(
                {"detail": (
                    f"'{step.name}' is with Work Orders. They send it back under "
                    "Work Orders > Requests, and then it can be decided again."
                )},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if step.status in (ProductionStep.Status.COMPLETED, ProductionStep.Status.SKIPPED):
            return Response({"detail": f"'{step.name}' is already finished."}, status=400)
        where = request.data.get("location", ProductionStep.Location.IN_HOUSE)
        if where == ProductionStep.Location.EXTERNAL:
            step.location = ProductionStep.Location.EXTERNAL
            step.work_order_requested_at = timezone.now()
        elif where == ProductionStep.Location.IN_HOUSE:
            step.location = ProductionStep.Location.IN_HOUSE
            step.work_order_requested_at = None
        else:
            return Response({"location": ["Choose 'in_house' or 'external'."]}, status=400)
        step.workshop = None
        step.workshop_name = ""
        step.save(update_fields=["location", "workshop", "workshop_name", "work_order_requested_at", "updated_at"])
        if where == ProductionStep.Location.EXTERNAL:
            # Work Orders has a request on its desk from this moment.
            project = _project_of(step.device)
            notices.ask(
                "raise_work_order", exclude=[request.user], kind="request_raised",
                title=f"Work order requested: {step.name}",
                message=f"{step.device.asset_code}" + (f" · {project.name}" if project else ""),
                link="/work-orders?tab=requests", ref=f"wo-request:{step.pk}", data={"step": str(step.pk)},
            )
        else:
            notices.resolve(f"wo-request:{step.pk}")
        return Response(ProductionStepSerializer(step).data)

    @action(detail=True, methods=["post"], url_path="send-back")
    def send_back(self, request, pk=None):
        """Hand the decision back to the project, to be taken again.

        In-house and work order are both final once chosen - a decision
        that can be flipped from either side is not a decision anybody can
        rely on. This is the way to change one: it goes back undecided, and
        the project's Execution tab chooses afresh.
        """
        step = self.get_object()
        if not can_for_project(request.user, _project_of(step.device), "decide_requirements"):
            return Response(
                {"detail": "Where an operation is done is the project's call — its manager or whoever decides requirements."},
                status=status.HTTP_403_FORBIDDEN,
            )
        notices.resolve(f"wo-request:{step.pk}")
        if step.live_work_orders().exists():
            return Response(
                {"detail": f"'{step.name}' is on a work order — cancel that first."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if step.status != ProductionStep.Status.PENDING:
            return Response(
                {"detail": f"'{step.name}' has already started — there is nothing to decide again."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not step.on_project:
            return Response(
                {"detail": "This asset is not on a project, so there is nobody to send it back to."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        step.location = ProductionStep.Location.UNDECIDED
        step.workshop = None
        step.workshop_name = ""
        step.work_order_requested_at = None
        step.save(update_fields=[
            "location", "workshop", "workshop_name", "work_order_requested_at", "updated_at",
        ])
        DeviceLifecycleEvent.objects.create(
            device=step.device,
            event_type=DeviceLifecycleEvent.EventType.NOTE,
            description=f"'{step.name}' sent back to the project to be decided again",
            performed_by=request.user,
            metadata={"step": str(step.pk), "sent_back": True},
        )
        return Response(ProductionStepSerializer(step).data)

    @action(detail=True, methods=["post"])
    def transition(self, request, pk=None):
        """Advance one step, stamping the time that matters for that move."""
        step = self.get_object()
        owns = request.user.id in (step.assigned_to_id, step.device.assigned_technician_id)
        # The floor works its own build; whoever runs production works any.
        if not (owns and can(request.user, "work_production")) and not can(request.user, "edit_assets"):
            return Response(
                {"detail": "You do not have permission to advance this production step."},
                status=status.HTTP_403_FORBIDDEN,
            )

        ser = ProductionStepTransitionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        new_status = ser.validated_data["status"]

        if new_status == step.status:
            return Response({"detail": "The step is already in that status."}, status=400)
        if new_status not in step.manual_moves:
            if step.hold_reason:
                return Response({"detail": step.hold_reason}, status=400)
            allowed = ", ".join(step.manual_moves) or "none"
            return Response(
                {"detail": f"Cannot move from '{step.status}' to '{new_status}'. Allowed: {allowed}."},
                status=400,
            )

        now = timezone.now()
        stamps = {
            ProductionStep.Status.IN_PROGRESS: "started_at",
            ProductionStep.Status.SENT_OUT: "sent_at",
            ProductionStep.Status.RETURNED: "returned_at",
            ProductionStep.Status.COMPLETED: "completed_at",
        }
        fields = ["status", "updated_at"]
        step.status = new_status
        stamp = stamps.get(new_status)
        if stamp and getattr(step, stamp) is None:
            setattr(step, stamp, now)
            fields.append(stamp)
        if ser.validated_data.get("notes"):
            step.notes = ser.validated_data["notes"]
            fields.append("notes")
        step.save(update_fields=fields)

        # The asset's own history shows the build moving, including trips out.
        where = step.workshop_display
        DeviceLifecycleEvent.objects.create(
            device=step.device,
            event_type=DeviceLifecycleEvent.EventType.NOTE,
            description=(
                f"Production step {step.step_number} '{step.name}' → "
                f"{step.get_status_display()}" + (f" ({where})" if where else "")
            ),
            performed_by=request.user,
            metadata={"step": str(step.pk), "location": step.location},
        )
        return Response(ProductionStepSerializer(step).data)


class DeviceImageViewSet(viewsets.ModelViewSet):
    queryset = DeviceImage.objects.select_related("device").all()
    serializer_class = DeviceImageSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = "view_assets"
    write_capability = "edit_assets"
    # Field technicians photograph the assets they installed; the object
    # level check in perform_create keeps that to their own assets.
    action_capabilities = {"create": None}
    filterset_fields = ["device", "is_primary"]

    def perform_create(self, serializer):
        device = serializer.validated_data.get("device")
        user = self.request.user
        owns_installation = device is not None and user.id in (
            device.assigned_technician_id, device.installed_by_id,
        )
        if not can(user, "edit_assets") and not (owns_installation and can(user, "edit_installation")):
            raise PermissionDenied("You can only add photos to assets assigned to you.")
        serializer.save()


class DeviceLifecycleEventViewSet(viewsets.ModelViewSet):
    queryset = DeviceLifecycleEvent.objects.select_related("device", "performed_by").all()
    serializer_class = DeviceLifecycleEventSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = "view_assets"
    write_capability = "edit_assets"
    filterset_fields = ["device", "event_type"]
    ordering_fields = ["created_at"]


class AssetCodeViewSet(viewsets.ModelViewSet):
    queryset = AssetCode.objects.select_related("device").all()
    serializer_class = AssetCodeSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = "view_assets"
    write_capability = "edit_assets"
    filterset_fields = ["device", "format", "is_current"]
