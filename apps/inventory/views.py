from django.contrib.postgres.aggregates import ArrayAgg
from django.db import transaction
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.utils import timezone
from common.noops import RefusesSilentNoOps
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from common.exports import EXPORT_MAX_ROWS, export_params, log_export, xlsx_response
from common.money import scrub
from apps.notifications import service as notices
from common.permissions import CapabilityGate, can, can_any, can_for_project

from .models import (
    StockWriteOff,
    ReorderRequest,
    GoodsReceipt,
    GoodsReceiptLine,
    InventoryCategory,
    InventoryItem,
    InventoryUnit,
    InventoryUnitType,
    Issuance,
    IssuanceRequest,
    StockMovement,
)
from .serializers import (
    PigeonHoleSerializer,
    StockWriteOffSerializer,
    ReorderRequestSerializer,
    GoodsReceiptLineInspectSerializer,
    GoodsReceiptLineReceiveSerializer,
    GoodsReceiptLineSerializer,
    GoodsReceiptSerializer,
    InventoryCategorySerializer,
    InventoryItemSerializer,
    InventoryUnitBulkSerializer,
    InventoryUnitSerializer,
    InventoryUnitTransitionSerializer,
    InventoryUnitTypeSerializer,
    IssuanceRequestIssueSerializer,
    IssuanceRequestSerializer,
    IssuanceSerializer,
    StockMovementSerializer,
)
from .services import apply_issuance_stock_out, batch_moves, issue_against_request, stock_inspected_line


# Who may read what the store carries: the store and its readers, and
# anyone whose work asks it for parts.
ASKS_FOR_PARTS = ("view_stock", "request_material", "work_maintenance")


class InventoryCategoryViewSet(viewsets.ModelViewSet):
    queryset = InventoryCategory.objects.all()
    serializer_class = InventoryCategorySerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = "view_stock"
    write_capability = "manage_stock"
    filterset_fields = ["is_active"]
    search_fields = ["name"]


class InventoryItemViewSet(RefusesSilentNoOps, viewsets.ModelViewSet):
    # Reading this is a permission, not just a menu entry. Asking for a part
    # means naming one, so whoever may ask reads the list too - a role that
    # had view_stock withdrawn could otherwise request from an empty picker.
    read_capability = ASKS_FOR_PARTS
    # Costs and the full export stay with the store.
    action_capabilities = {"export": "view_stock", "batches": "view_stock", "write_off": "adjust_stock"}
    # Coalesce so unpriced items sort as zero value instead of NULLs-first.
    queryset = (
        InventoryItem.objects.select_related("material_type", "category")
        .annotate(
            total_value=Coalesce(
                ExpressionWrapper(
                    F("quantity") * F("unit_cost"),
                    output_field=DecimalField(max_digits=14, decimal_places=2),
                ),
                Value(0),
                output_field=DecimalField(max_digits=14, decimal_places=2),
            )
        )
        .all()
    )
    serializer_class = InventoryItemSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    write_capability = "manage_stock"
    filterset_fields = ["location", "category", "material_type", "watch_on_dashboard"]
    search_fields = ["sku", "material_type__name", "category__name"]

    def perform_create(self, serializer):
        """A component opened with stock starts its ledger with that balance.

        The quantity typed on 'Add Component' is the opening stock; from then
        on stock only moves through receipts, issues and returns, so the
        opening entry is what makes the first number traceable.
        """
        item = serializer.save()
        if item.quantity > 0:
            unit = item.material_type.unit if item.material_type_id else "piece"
            rate = f" at {item.unit_cost} per {unit}" if item.unit_cost is not None else ""
            StockMovement.objects.create(
                item=item,
                movement_type=StockMovement.MovementType.OPENING,
                quantity=item.quantity,
                unit_cost=item.unit_cost,
                reference="Opening stock",
                notes=f"Opening balance of {item.quantity} {unit}{rate}.",
                performed_by=self.request.user,
            )
    ordering_fields = ["quantity", "total_value", "material_type__name", "created_at"]

    def get_queryset(self):
        qs = super().get_queryset()
        # ?low_stock=true|false — quantity at/below the min stock level (or
        # its complement). Handled here so list AND export share it; unknown
        # values are ignored.
        low_stock = self.request.query_params.get("low_stock")
        if low_stock is not None:
            value = low_stock.strip().lower()
            if value in ("true", "1"):
                qs = qs.filter(quantity__lte=F("min_stock_level"))
            elif value in ("false", "0"):
                qs = qs.filter(quantity__gt=F("min_stock_level"))
        # Each row's value and bins come from its batches: read together.
        return qs.prefetch_related(batch_moves()) if self.action == "list" else qs

    @action(detail=True, methods=["post"], url_path="write-off")
    def write_off(self, request, pk=None):
        """Take some of this stock off the books: obsolete, damaged, stolen or lost."""
        from .services import write_off

        try:
            quantity = int(request.data.get("quantity"))
        except (TypeError, ValueError):
            return Response({"quantity": ["Must be a whole number."]}, status=400)
        with transaction.atomic():
            record = write_off(request.user, item=self.get_object(), quantity=quantity,
                               reason=request.data.get("reason"), notes=str(request.data.get("notes") or ""))
        return Response(StockWriteOffSerializer(record).data, status=201)

    @action(detail=True, methods=["get"])
    def batches(self, request, pk=None):
        """Every batch on the shelf for this component, with its bin and cost."""
        from .services import batches_for

        return Response(batches_for(self.get_object()))

    @action(detail=False, methods=["get"], url_path="export")
    def export(self, request):
        """Excel export of in-hand stock — filter-aware (XC-01)."""
        qs = self.filter_queryset(self.get_queryset())[:EXPORT_MAX_ROWS]
        columns = [
            "SKU", "Material", "Category", "Quantity", "Min Stock Level",
            "Location", "Unit Cost", "Low Stock",
        ]
        rows = []
        for item in qs:
            rows.append([
                item.sku,
                item.material_type.name if item.material_type_id else "",
                item.category.name if item.category_id else "",
                item.quantity,
                item.min_stock_level,
                item.get_location_display(),
                item.unit_cost,
                item.is_low_stock,
            ])
        log_export(request.user, "inventory_item", len(rows), export_params(request))
        return xlsx_response("inventory", "Inventory", columns, rows)

    @action(detail=False, methods=["get"])
    def summary(self, request):
        """In-hand stock totals for dashboard widgets.

        ``total_value`` only counts items with a known unit_cost; ``unpriced_items``
        tells the client how many items are excluded from the valuation.
        """
        agg = InventoryItem.objects.aggregate(
            items=Count("id"),
            total_quantity=Sum("quantity"),
            total_value=Sum(
                ExpressionWrapper(
                    F("quantity") * F("unit_cost"),
                    output_field=DecimalField(max_digits=14, decimal_places=2),
                ),
                filter=Q(unit_cost__isnull=False),
            ),
            unpriced_items=Count("id", filter=Q(unit_cost__isnull=True)),
            low_stock=Count("id", filter=Q(quantity__lte=F("min_stock_level"))),
        )
        return Response({
            "items": agg["items"] or 0,
            "total_quantity": agg["total_quantity"] or 0,
            "total_value": agg["total_value"] or 0,
            "unpriced_items": agg["unpriced_items"] or 0,
            "low_stock": agg["low_stock"] or 0,
        })


class InventoryUnitTypeViewSet(viewsets.ModelViewSet):
    """Unique products: opened here with their details, stocked later."""

    queryset = InventoryUnitType.objects.select_related(
        "material_type", "category", "brand", "supplier"
    ).annotate(
        stock_count=Count("units", filter=Q(units__status=InventoryUnit.Status.IN_STOCK)),
        # Where its units on the shelf are kept, so the list can say without
        # opening every product.
        shelf_places=ArrayAgg(
            "units__storage_location", distinct=True,
            filter=Q(units__status=InventoryUnit.Status.IN_STOCK) & ~Q(units__storage_location=""),
        ),
    ).all()
    serializer_class = InventoryUnitTypeSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = ASKS_FOR_PARTS
    write_capability = "manage_stock"
    filterset_fields = [
        "is_active", "category", "material_type", "brand", "supplier", "is_high_value",
    ]
    search_fields = ["type_code", "name", "model_name", "brand__name", "material_type__name"]
    ordering_fields = ["name", "created_at", "stock_count"]

    @action(detail=False, methods=["post"], url_path="read-serials")
    def read_serials(self, request):
        """Pull a column of serial numbers out of an uploaded sheet.

        Two hundred serials typed by hand is not a job to give anybody, so
        the list the supplier sent can be handed over instead. Nothing is
        saved here — the serials go back to the form, into the same boxes
        somebody would have typed, where they can still be corrected.
        """
        from .serial_import import read_serials as _read

        upload = request.FILES.get("file")
        if upload is None:
            return Response({"file": ["Choose a file to read."]}, status=400)
        if upload.size > 2 * 1024 * 1024:
            return Response(
                {"file": ["That file is larger than 2 MB — it is a list of serials, not a document."]},
                status=400,
            )
        try:
            serials, notes = _read(upload)
        except ValueError as problem:
            return Response({"file": [str(problem)]}, status=400)
        except Exception:
            return Response(
                {"file": ["That file could not be read. Save it as .xlsx or .csv and try again."]},
                status=400,
            )
        return Response({"serials": serials, "notes": notes})

    @action(detail=True, methods=["get"])
    def units(self, request, pk=None):
        """The physical units registered against this product.

        ``?in_store=1`` narrows it to the ones the store still holds. A unit
        that was issued, scrapped or registered as an asset has left, and
        listing it as stock overstates the shelf; where it went is the
        issuance log's business, not this list's.
        """
        product = self.get_object()
        qs = product.units.select_related("supplier", "goods_receipt_line__receipt").all()
        if request.query_params.get("in_store") in ("1", "true", "True"):
            qs = qs.exclude(status__in=GONE_FROM_STORE)
        status = request.query_params.get("status")
        if status:
            qs = qs.filter(status__in=[s.strip() for s in status.split(",") if s.strip()])
        qs = qs.order_by("-created_at")
        # With the request in the context the reader's right to see prices applies.
        ctx = self.get_serializer_context()
        page = self.paginate_queryset(qs)
        if page is not None:
            return self.get_paginated_response(InventoryUnitSerializer(page, many=True, context=ctx).data)
        return Response(InventoryUnitSerializer(qs, many=True, context=ctx).data)


# Statuses that mean the unit is no longer on the shelf. Each one is a way of
# leaving: handed over, written off, or turned into an asset in its own right.
GONE_FROM_STORE = ("issued", "scrapped", "converted", "written_off")


class InventoryUnitViewSet(viewsets.ModelViewSet):
    """Unique (serialized) inventory items — the counterpart to InventoryItem."""

    queryset = InventoryUnit.objects.select_related(
        "material_type", "category", "brand", "supplier", "converted_device", "unit_type",
        "goods_receipt_line__receipt__purchase_order",
        # Where the unit ended up — one query, not one per row.
        "asset_component__device",
    ).all()
    serializer_class = InventoryUnitSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = "view_stock"
    write_capability = "manage_stock"
    action_capabilities = {
        "set_warranty": "manage_vendor_warranties", "extend_warranty": "manage_vendor_warranties",
        "write_off": "adjust_stock",
    }

    @action(detail=True, methods=["post"], url_path="write-off")
    def write_off(self, request, pk=None):
        """Take this unit off the books: obsolete, damaged, stolen or lost."""
        from .services import write_off

        with transaction.atomic():
            record = write_off(request.user, unit=self.get_object(),
                               reason=request.data.get("reason"), notes=str(request.data.get("notes") or ""))
        return Response(StockWriteOffSerializer(record).data, status=201)
    filterset_fields = ["status", "location", "category", "material_type", "brand", "supplier", "has_warranty", "unit_type"]
    search_fields = ["unit_code", "serial_number", "model_name", "batch_number", "material_type__name", "brand__name"]
    ordering_fields = ["created_at", "serial_number", "purchase_date", "warranty_end"]

    def get_queryset(self):
        qs = super().get_queryset()
        # ?warranty=active|expired|none — computed from warranty_end, so it is
        # applied here rather than via filterset_fields.
        warranty = self.request.query_params.get("warranty")
        if warranty:
            today = timezone.now().date()
            value = warranty.strip().lower()
            if value == "active":
                qs = qs.filter(has_warranty=True, warranty_end__gte=today)
            elif value == "expired":
                qs = qs.filter(has_warranty=True, warranty_end__lt=today)
            elif value == "none":
                qs = qs.filter(Q(has_warranty=False) | Q(warranty_end__isnull=True))
        return qs

    @action(detail=False, methods=["post"], url_path="bulk")
    def bulk(self, request):
        """Register N identical unique items at once — one row per unit."""
        serializer = InventoryUnitBulkSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            units = serializer.save()
        return Response(
            {"created": len(units), "units": InventoryUnitSerializer(units, many=True, context=self.get_serializer_context()).data},
            status=201,
        )

    @action(detail=True, methods=["post"], url_path="warranty")
    def set_warranty(self, request, pk=None):
        """Record the vendor's cover on one part by hand.

        Cover is normally typed at inspection in Procurement; this is for a
        part whose paperwork came later. It is the same component warranty,
        listed and extended with the others.
        """
        from dateutil.relativedelta import relativedelta
        from django.utils.dateparse import parse_date

        from apps.warranties.services import term_months

        unit = self.get_object()
        # The cover runs from the delivery inspection, never from a typed date.
        line = unit.goods_receipt_line
        start = (
            timezone.localdate(line.inspected_at) if line is not None and line.inspected_at
            else unit.purchase_date or timezone.localdate()
        )
        raw_end, raw_months = request.data.get("end_date"), request.data.get("months")
        try:
            end = (parse_date(str(raw_end)) if raw_end
                   else start + relativedelta(months=int(raw_months)) if raw_months else None)
        except (TypeError, ValueError):
            end = None
        if end is None or end <= start:
            return Response({"detail": "Give the cover in months, or an end date after its start."}, status=400)
        unit.has_warranty = True
        unit.warranty_type = "supplier"
        unit.warranty_start = start
        unit.warranty_end = end
        unit.warranty_months = term_months(start, end)
        unit.warranty_vendor_reference = (request.data.get("vendor_reference") or "").strip()[:200]
        if request.data.get("supplier"):
            unit.supplier_id = request.data["supplier"]
        unit.save()
        return Response(InventoryUnitSerializer(unit).data)

    @action(detail=True, methods=["post"], url_path="extend-warranty")
    def extend_warranty(self, request, pk=None):
        """The vendor extended a part's cover: a later expiry, on record."""
        from apps.warranties.services import extended_expiry, extension_entry, term_months

        unit = self.get_object()
        if not (unit.has_warranty and unit.warranty_end):
            return Response({"detail": "This part has no warranty to extend — record its cover first."}, status=400)
        old_end = unit.warranty_end
        new_end = extended_expiry(old_end, request.data)
        unit.warranty_end = new_end
        unit.warranty_months = term_months(unit.warranty_start or old_end, new_end)
        entry = extension_entry(old_end, new_end, request.user, request.data)
        unit.notes = f"{unit.notes}\n{entry}" if unit.notes else entry
        unit.save(update_fields=["warranty_end", "warranty_months", "notes", "updated_at"])
        return Response(InventoryUnitSerializer(unit).data)

    @action(detail=True, methods=["post"])
    def transition(self, request, pk=None):
        """Guarded status change — mirrors the Device/Ticket transition action."""
        unit = self.get_object()
        serializer = InventoryUnitTransitionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_status = serializer.validated_data["status"]

        if new_status == unit.status:
            return Response({"detail": "Unit is already in that status."}, status=400)
        if not unit.can_transition_to(new_status):
            allowed = ", ".join(unit.VALID_TRANSITIONS.get(unit.status, ())) or "none"
            return Response(
                {"detail": f"Cannot move from '{unit.status}' to '{new_status}'. Allowed: {allowed}."},
                status=400,
            )

        unit.status = new_status
        if serializer.validated_data.get("notes"):
            unit.notes = serializer.validated_data["notes"]
        unit.save(update_fields=["status", "notes", "updated_at"])
        return Response(InventoryUnitSerializer(unit).data)

    @action(detail=False, methods=["get"], url_path="export")
    def export(self, request):
        """Excel export of unique items — filter-aware (XC-01)."""
        qs = self.filter_queryset(self.get_queryset())[:EXPORT_MAX_ROWS]
        columns = [
            "Unit Code", "Serial No", "Material", "Category", "Make", "Model",
            "Status", "Location", "Supplier", "Purchase Date", "Purchase Price",
            "Batch No", "Warranty", "Warranty Type", "Warranty Start", "Warranty End",
        ]
        rows = []
        for unit in qs:
            rows.append([
                unit.unit_code,
                unit.serial_number,
                unit.material_type.name if unit.material_type_id else "",
                unit.category.name if unit.category_id else "",
                unit.brand.name if unit.brand_id else "",
                unit.model_name,
                unit.get_status_display(),
                unit.get_location_display(),
                unit.supplier.name if unit.supplier_id else "",
                unit.purchase_date,
                unit.purchase_price,
                unit.batch_number,
                unit.warranty_state,
                unit.get_warranty_type_display() if unit.warranty_type else "",
                unit.warranty_start,
                unit.warranty_end,
            ])
        log_export(request.user, "inventory_unit", len(rows), export_params(request))
        return xlsx_response("unique-items", "Unique Items", columns, rows)

    @action(detail=False, methods=["get"])
    def summary(self, request):
        """Counts for the Unique Items tab header."""
        today = timezone.now().date()
        agg = InventoryUnit.objects.aggregate(
            units=Count("id"),
            in_stock=Count("id", filter=Q(status=InventoryUnit.Status.IN_STOCK)),
            issued=Count("id", filter=Q(status=InventoryUnit.Status.ISSUED)),
            under_warranty=Count("id", filter=Q(has_warranty=True, warranty_end__gte=today)),
            warranty_expired=Count("id", filter=Q(has_warranty=True, warranty_end__lt=today)),
            no_warranty=Count("id", filter=Q(has_warranty=False) | Q(warranty_end__isnull=True)),
            total_value=Sum("purchase_price", filter=Q(purchase_price__isnull=False)),
        )
        return Response({key: agg[key] or 0 for key in agg})


class GoodsReceiptLineViewSet(viewsets.ReadOnlyModelViewSet):
    """Received lines and their inspection gate.

    Goods land here on receipt and wait for a technician to inspect them —
    nothing is in the warehouse until ``inspect`` routes it there.
    """

    queryset = (
        GoodsReceiptLine.objects.select_related(
            "receipt", "receipt__purchase_order", "receipt__purchase_order__supplier",
            "po_item", "po_item__material_type", "po_item__device_model",
            "inventory_item__material_type", "inspected_by",
        )
        .prefetch_related("units")
        .all()
    )
    serializer_class = GoodsReceiptLineSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = "view_stock"
    action_capabilities = {"receive_into_stock": "receive_goods", "inspect": "inspect_goods"}
    filterset_fields = ["inspection_status", "routed_to", "receipt", "po_item"]
    search_fields = [
        "batch_number", "receipt__grn_number", "po_item__description",
        "receipt__purchase_order__po_number",
    ]
    ordering_fields = ["created_at", "inspected_at"]

    @action(detail=False, methods=["get"], url_path="export")
    def export_receiving(self, request):
        """The receiving log as Excel — one row per inspected delivery line."""
        from common.exports import EXPORT_MAX_ROWS, export_params, log_export, xlsx_response

        qs = (
            self.filter_queryset(self.get_queryset())
            .exclude(inspection_status=GoodsReceiptLine.Inspection.PENDING)
            .order_by("-inspected_at", "-created_at")
        )
        ser = GoodsReceiptLineSerializer(qs[:EXPORT_MAX_ROWS], many=True)
        columns = [
            "GRN", "Received", "Inspected", "Source", "PO", "Supplier", "Reference", "Component", "Code", "Kind",
            "UOM", "Received Qty", "Accepted", "Rejected", "Batch", "Filed Into", "Serial Numbers",
            "Placed At", "Inspected By", "Result", "Notes",
        ]
        rows = []
        for line in ser.data:
            rows.append([
                line["grn_number"], (line.get("received_at") or "")[:10], (line.get("inspected_at") or "")[:10],
                line.get("source_display"), line.get("po_number"), line.get("supplier_name"), line.get("reference"),
                line.get("known_component") or line.get("po_item_description") or line.get("material_name"),
                line.get("stocked_item_sku") or "", {"generic": "Generic stock", "unique": "Unique item", "asset": "Whole asset"}.get(line.get("kind") or "", ""),
                line.get("unit"), line["quantity"], line.get("accepted_quantity"), line.get("rejected_quantity"),
                line.get("batch_number"), line.get("routed_to_display"),
                ", ".join(u["serial_number"] for u in line.get("stocked_units") or []) or ", ".join(line.get("serial_numbers") or []),
                line.get("storage_location"), line.get("inspected_by_name"), line.get("inspection_status_display"),
                line.get("inspection_notes"),
            ])
        log_export(request.user, "goods_receipt_line", len(rows), export_params(request))
        return xlsx_response("receiving-log", "Receiving Log", columns, rows)

    @action(detail=False, methods=["get"], url_path="pending")
    def pending(self, request):
        """The technician's inspection queue."""
        qs = self.filter_queryset(
            self.get_queryset().filter(inspection_status=GoodsReceiptLine.Inspection.PENDING)
        )
        page = self.paginate_queryset(qs)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(qs, many=True).data)

    @action(detail=False, methods=["get"], url_path="awaiting-stock")
    def awaiting_stock(self, request):
        """Lines that passed inspection and are waiting at the warehouse door.

        Procurement checks the delivery against the order and writes the GRN;
        this is what the store then counts onto the shelf.
        """
        qs = self.filter_queryset(
            self.get_queryset().filter(
                inspection_status=GoodsReceiptLine.Inspection.PASSED,
                stocked_at__isnull=True,
            )
        )
        page = self.paginate_queryset(qs)
        if page is not None:
            return self.get_paginated_response(self.get_serializer(page, many=True).data)
        return Response(self.get_serializer(qs, many=True).data)

    @action(detail=True, methods=["post"], url_path="receive")
    def receive_into_stock(self, request, pk=None):
        """Take a line onto the shelf.

        The store does not judge goods. A purchase delivery was judged in
        Procurement and arrives with its verdict; anything else — a part back
        from a job, a leftover off a project — is simply taken in, the whole
        of it. The only thing the store changes is a serial number that does
        not match what is in the box.
        """
        line = self.get_object()
        if line.inspection_status == GoodsReceiptLine.Inspection.REJECTED:
            return Response({"detail": (
                "Procurement turned this line away — it goes back to the supplier, "
                "not onto the shelf."
            )}, status=400)
        if line.stocked_at is not None:
            return Response(
                {"detail": f"Already received into stock on {line.stocked_at:%Y-%m-%d}."},
                status=400,
            )

        serializer = GoodsReceiptLineReceiveSerializer(
            data=request.data, context={"line": line, "request": request}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        with transaction.atomic():
            # What was judged in Procurement is stocked as judged. What never
            # met an inspector is taken in whole — the store counts, it does
            # not decide.
            if line.inspection_status == GoodsReceiptLine.Inspection.PASSED:
                kept, turned_away = line.accepted_quantity or 0, line.rejected_quantity or 0
            else:
                kept, turned_away = line.quantity, 0
            result = stock_inspected_line(
                line,
                user=request.user,
                route=data.get("route", ""),
                accepted_quantity=kept,
                rejected_quantity=turned_away,
                notes=line.inspection_notes,
                generic=data.get("generic"),
                units=data.get("units"),
            )
            # The place the store put it: on the stock row for counted goods,
            # on each unit for serialised ones.
            where = data["storage_location"].strip()
            if result["inventory_item"]:
                result["inventory_item"].storage_location = where
                result["inventory_item"].save(update_fields=["storage_location", "updated_at"])
            for unit in result["units"]:
                unit.storage_location = where
            InventoryUnit.objects.filter(pk__in=[u.pk for u in result["units"]]).update(
                storage_location=where,
            )
            # The first place given for a product becomes the product's own.
            for product in {u.unit_type for u in result["units"] if u.unit_type_id}:
                if where and not product.storage_location:
                    product.storage_location = where
                    product.save(update_fields=["storage_location", "updated_at"])
            line.refresh_from_db()
            line.stocked_at = timezone.now()
            line.stocked_by = request.user
            line.receiving_notes = data.get("notes", "")
            line.save(update_fields=[
                "stocked_at", "stocked_by", "receiving_notes", "updated_at",
            ])

        line.refresh_from_db()
        if not line.receipt.lines.filter(stocked_at__isnull=True).exclude(
            inspection_status=GoodsReceiptLine.Inspection.REJECTED
        ).exists():
            notices.resolve(f"grn:{line.receipt_id}")
        self._tell_who_was_waiting(line, request.user)
        return Response({
            "line": GoodsReceiptLineSerializer(line).data,
            "stocked_item": (
                InventoryItemSerializer(result["inventory_item"]).data
                if result["inventory_item"] else None
            ),
            "stocked_units": InventoryUnitSerializer(result["units"], many=True, context=self.get_serializer_context()).data,
            "ready_requests": result.get("ready_requests", []),
        })

    def _tell_who_was_waiting(self, line, actor):
        """Goods on the shelf: the project or store that asked for them hears so."""
        po_item = line.po_item
        if po_item is None:
            return
        from apps.assets.serializers import _project_of

        people, projects = [], {}
        for component in po_item.asset_components.select_related("device"):
            project = _project_of(component.device)
            if project is not None and project.manager_id:
                projects[project.pk] = project
        for rr in po_item.reorder_requests.select_related("requested_by"):
            if rr.requested_by_id:
                people.append(rr.requested_by)
        what = po_item.description
        taken = line.accepted_quantity or line.quantity
        for project in projects.values():
            notices.tell(
                [project.manager], exclude=[actor],
                title=f"Received into stock: {what}",
                message=f"{taken} for {project.name} · {line.receipt.grn_number}",
                link=f"/projects?project={project.pk}&tab=execution", data={"grn": str(line.receipt_id)},
            )
        if people:
            notices.tell(
                people, exclude=[actor],
                title=f"Received into stock: {what}",
                message=f"{taken} · {line.receipt.grn_number}",
                link="/inventory", data={"grn": str(line.receipt_id)},
            )

    @action(detail=True, methods=["post"])
    def inspect(self, request, pk=None):
        """Record the verdict and route accepted goods into inventory."""
        line = self.get_object()
        serializer = GoodsReceiptLineInspectSerializer(
            data=request.data, context={"line": line, "request": request}
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        with transaction.atomic():
            result = stock_inspected_line(
                line,
                user=request.user,
                route=data.get("route", ""),
                accepted_quantity=data["accepted_quantity"],
                rejected_quantity=data.get("rejected_quantity", 0),
                notes=data.get("notes", ""),
                generic=data.get("generic"),
                units=data.get("units"),
            )

        line.refresh_from_db()
        return Response({
            "line": GoodsReceiptLineSerializer(line).data,
            "stocked_item": (
                InventoryItemSerializer(result["inventory_item"]).data
                if result["inventory_item"] else None
            ),
            "stocked_units": InventoryUnitSerializer(result["units"], many=True, context=self.get_serializer_context()).data,
            # Material requests waiting on this line: the store issues against them.
            "ready_requests": result.get("ready_requests", []),
        })


class StockWriteOffViewSet(viewsets.ReadOnlyModelViewSet):
    """The write-off register: everything taken off the books, why, and its value."""

    serializer_class = StockWriteOffSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = "view_stock"
    filterset_fields = ["reason", "item"]
    queryset = StockWriteOff.objects.select_related(
        "item__material_type", "unit__unit_type", "written_off_by",
    ).all()


class PigeonHoleViewSet(viewsets.ReadOnlyModelViewSet):
    """What each project keeps in its pigeon hole, and the way out of it:
    a material request, issued by the store like any other."""

    serializer_class = PigeonHoleSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = "view_stock"
    action_capabilities = {"request_issue": None}
    filterset_fields = ["project"]

    def get_queryset(self):
        from .models import PigeonHole

        qs = PigeonHole.objects.select_related(
            "project", "item__material_type", "unit_type",
        ).prefetch_related("requests")
        if self.request.query_params.get("held") == "true":
            qs = qs.filter(quantity__gt=0)
        return qs

    @action(detail=True, methods=["post"], url_path="request")
    def request_issue(self, request, pk=None):
        """Ask the store for some of what the project keeps here."""
        hole = self.get_object()
        user = request.user
        if not (can_for_project(user, hole.project, "decide_requirements") or can(user, "issue_stock")):
            raise PermissionDenied("Drawing on a project's pigeon hole is for its manager or the store.")
        try:
            quantity = int(request.data.get("quantity"))
        except (TypeError, ValueError):
            return Response({"quantity": ["Must be a whole number."]}, status=400)
        waiting = sum(r.outstanding_quantity for r in hole.requests.exclude(status=IssuanceRequest.Status.CANCELLED))
        free = hole.quantity - waiting
        if quantity < 1:
            return Response({"quantity": ["Ask for at least one."]}, status=400)
        if quantity > free:
            return Response({"quantity": [
                f"Only {max(free, 0)} free in this pigeon hole" + (f" ({waiting} already asked for)." if waiting else ".")
            ]}, status=400)
        purpose = str(request.data.get("purpose") or "").strip()
        label = hole.project.project_code or hole.project.name
        asked = IssuanceRequest.objects.create(
            item=hole.item, unit_type=hole.unit_type, quantity_requested=quantity,
            source=IssuanceRequest.Source.PROJECT, project=hole.project, pigeon_hole=hole,
            purpose=f"From pigeon hole · {label}" + (f" · {purpose}" if purpose else ""), requested_by=user,
        )
        notices.ask(
            "issue_stock", exclude=[user], kind="request_raised",
            title=f"From pigeon hole: {asked.what}",
            message=f"{quantity} for {label} · {asked.request_number}",
            link="/inventory?tab=requests", ref=f"issue:{asked.pk}", data={"request": str(asked.pk)},
        )
        return Response(IssuanceRequestSerializer(asked).data, status=201)


class StockMovementViewSet(viewsets.ModelViewSet):
    queryset = StockMovement.objects.select_related(
        "item", "performed_by", "goods_receipt_line__receipt__purchase_order__supplier",
    ).all()
    serializer_class = StockMovementSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = "view_stock"
    write_capability = "adjust_stock"
    filterset_fields = ["item", "movement_type"]
    ordering_fields = ["created_at"]


class GoodsReceiptViewSet(viewsets.ModelViewSet):
    queryset = (
        GoodsReceipt.objects.select_related("item", "work_order", "purchase_order", "received_by")
        .prefetch_related("lines", "lines__po_item", "lines__inventory_item__material_type")
        .all()
    )
    serializer_class = GoodsReceiptSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = "view_stock"
    write_capability = "receive_goods"
    filterset_fields = ["item", "work_order", "purchase_order", "source"]
    ordering_fields = ["created_at"]

    @action(detail=True, methods=["get"], url_path="document")
    def document(self, request, pk=None):
        """The goods received note as a PDF: what arrived, and who received,
        inspected and stocked it."""
        from .documents import render_goods_receipt_pdf

        receipt = self.get_object()
        response = HttpResponse(render_goods_receipt_pdf(receipt), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{receipt.grn_number or "goods-receipt"}.pdf"'
        return response

    @action(detail=False, methods=["post"], url_path="return")
    def record_return(self, request):
        """Material coming back from a project or a maintenance job.

        It is received the same way a delivery is — a receipt with a line that
        waits for inspection — so nothing re-enters stock unchecked. Body:
        source (project_return | maintenance_return), inventory_item or
        unit_type, quantity, optional serial_numbers, reference, notes.
        """
        from .returns import record_return as book_in

        receipt = book_in(
            source=request.data.get("source"),
            rows=[{
                "item": request.data.get("inventory_item") or None,
                "unit_type": request.data.get("unit_type") or None,
                "quantity": request.data.get("quantity"),
                "serials": request.data.get("serial_numbers") or [],
            }],
            reference=request.data.get("reference") or "",
            notes=request.data.get("notes") or "",
            user=request.user,
        )
        return Response(GoodsReceiptSerializer(receipt).data, status=201)

    def perform_create(self, serializer):
        with transaction.atomic():
            receipt = serializer.save(received_by=self.request.user)
            item = InventoryItem.objects.select_for_update().get(pk=receipt.item_id)
            item.quantity += receipt.quantity
            item.save(update_fields=["quantity", "updated_at"])
            StockMovement.objects.create(
                item=item,
                movement_type=StockMovement.MovementType.IN,
                quantity=receipt.quantity,
                unit_cost=item.unit_cost,
                reference=receipt.grn_number,
                performed_by=self.request.user,
                notes=f"Goods receipt {receipt.grn_number}",
            )


class IssuanceViewSet(viewsets.ModelViewSet):
    queryset = Issuance.objects.select_related(
        "item", "item__material_type", "issued_to_site", "issued_to_work_order",
        "issued_to_project", "issued_to_user", "issued_by",
    ).all()
    serializer_class = IssuanceSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = "view_stock"
    write_capability = "issue_stock"
    filterset_fields = [
        "item", "issued_to_site", "issued_to_work_order", "issued_to_project",
        "issued_to_user", "bom_line",
    ]
    ordering_fields = ["created_at"]

    def perform_create(self, serializer):
        with transaction.atomic():
            issuance = serializer.save(issued_by=self.request.user)
            apply_issuance_stock_out(issuance, self.request.user)


class IssuanceRequestViewSet(viewsets.ModelViewSet):
    """The store's queue: everything waiting to be handed out.

    Anyone running work can ask for material; only the warehouse hands it over,
    so raising a request is open and issuing is not.
    """

    queryset = IssuanceRequest.objects.select_related(
        "item", "item__material_type", "unit_type", "project",
        "asset_component", "asset_component__device",
        "maintenance_schedule", "requested_by", "issued_by",
    ).prefetch_related("reorders__purchase_order_item__purchase_order").all()
    serializer_class = IssuanceRequestSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = "view_stock"
    action_capabilities = {
        "issue": "issue_stock", "send_back": "issue_stock", "units": "issue_stock",
        "destroy": "cancel_material_request", "cancel": "cancel_material_request",
        # The store, or whoever decides requirements, sends a short line to be bought.
        "procure": ("manage_stock", "request_material", "decide_requirements", "review_maintenance"),
        # Who may put a line on the store's queue is checked inside.
        "create": None,
    }
    filterset_fields = ["status", "source", "project", "item", "unit_type", "asset_component"]
    search_fields = ["request_number", "purpose", "item__sku", "unit_type__name"]
    ordering_fields = ["created_at", "status"]

    def create(self, request, *args, **kwargs):
        """A technician asks on the job; the approval is what reaches the store.

        Posting straight here put a line on the store's queue that nobody had
        agreed to, and the store issues against the queue — so the supervisor's
        decision, which is the whole of the approval, was simply skipped.
        """
        user = request.user
        if not can_any(user, "decide_requirements", "review_maintenance", "issue_stock", "manage_stock"):
            return Response(
                {"detail": (
                    "Ask for the part on the job. Your supervisor's approval "
                    "is what puts it on the store's queue."
                )},
                status=403,
            )
        return super().create(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        """A request comes off the queue by being cancelled, not deleted.

        DELETE was open to anyone signed in, and it took the request's history
        with it. Cancelling says the same thing and leaves the record.
        """
        if self.get_object().quantity_issued:
            return Response(
                {"detail": "Stock has already gone out against this — cancel it so the issue stays on record."},
                status=400,
            )
        return super().destroy(request, *args, **kwargs)

    def perform_create(self, serializer):
        req = serializer.save(requested_by=self.request.user)
        notices.ask(
            "issue_stock", exclude=[self.request.user], kind="request_raised",
            title=f"Material requested: {req.what}",
            message=f"{req.quantity_requested} · {req.request_number}"
                    + (f" · {req.project.name}" if req.project_id else ""),
            link="/inventory?tab=requests", ref=f"issue:{req.pk}", data={"request": str(req.pk)},
        )

    @action(detail=True, methods=["post"])
    def procure(self, request, pk=None):
        """The shelf cannot cover this ask: buy the shortfall for it.

        Raises a reorder request for what is missing, tied to this line, and
        marks the line as on order. It then follows the usual road - a
        purchase order, delivery, inspection, into stock - and the moment the
        goods are stocked the line is back on the store's queue to issue.
        """
        from .models import ReorderRequest

        row = self.get_object()
        if row.status in (IssuanceRequest.Status.FULFILLED, IssuanceRequest.Status.CANCELLED):
            return Response({"detail": "This request is settled."}, status=400)
        if row.status == IssuanceRequest.Status.APPROVAL:
            return Response({"detail": "A manager has not approved this yet."}, status=400)
        if row.awaiting_procurement:
            return Response({"detail": "Already on order for this request."}, status=400)
        try:
            wanted = int(request.data.get("quantity") or 0)
        except (TypeError, ValueError):
            wanted = 0
        available = row.available_quantity or 0
        shortfall = max(row.outstanding_quantity - available, 0)
        quantity = wanted or shortfall
        if quantity < 1:
            return Response(
                {"detail": "The shelf covers this request - issue it instead of buying more."},
                status=400,
            )
        reorder = ReorderRequest.objects.create(
            item=row.item, unit_type=row.unit_type, quantity=quantity,
            reason=f"For {row.request_number}" + (f" - {row.purpose}" if row.purpose else ""),
            issuance_request=row, requested_by=request.user,
        )
        row.awaiting_procurement = True
        row.save(update_fields=["awaiting_procurement", "updated_at"])
        notices.ask(
            "raise_po", exclude=[request.user], kind="request_raised",
            title=f"Procurement needed: {row.what}",
            message=f"{quantity} {reorder.unit} short for {row.request_number} · {reorder.request_number}",
            link="/procurement?tab=requisitions", ref=f"reorder:{reorder.pk}", data={"request": str(reorder.pk)},
        )
        return Response(self.get_serializer(row).data)

    def _store_only(self, request):
        # Approval gate 3: the store hands material over; management may too.
        if not can(request.user, "issue_stock"):
            return Response(
                {"detail": "Only the warehouse can issue material."}, status=403
            )
        return None

    @action(detail=True, methods=["post"])
    def issue(self, request, pk=None):
        """Hand over some or all of what was asked for."""
        denied = self._store_only(request)
        if denied is not None:
            return denied

        serializer = IssuanceRequestIssueSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        issuance_request = self.get_object()
        # Who took it away. The notices below read it from here: the issue
        # result never carried it, so "received by" was always left out.
        received_by = (serializer.validated_data.get("received_by") or "").strip()

        with transaction.atomic():
            result = issue_against_request(
                issuance_request,
                request.user,
                serializer.validated_data["quantity"],
                received_by=received_by,
                notes=serializer.validated_data.get("notes", ""),
                unit_ids=serializer.validated_data.get("unit_ids") or None,
            )

        issuance_request.refresh_from_db()
        if issuance_request.status in (IssuanceRequest.Status.FULFILLED, IssuanceRequest.Status.CANCELLED):
            notices.resolve(f"issue:{issuance_request.pk}")
        # A part asked for on a maintenance job: the job's history says it
        # left the store, and to whom.
        part = getattr(issuance_request, "maintenance_part_request", None)
        if part is not None and result["quantity"]:
            from apps.maintenance.activity import log

            log(part.schedule, "part_issued", (
                f"Store issued {result['quantity']} {part.unit} of {part.what} ({issuance_request.request_number})"
                + (f" - serials {', '.join(result['serials'])}" if result.get("serials") else "")
                + (f", received by {received_by}" if received_by else "")
            ), user=request.user, visit=part.visit)
        if issuance_request.requested_by_id:
            notices.tell(
                [issuance_request.requested_by], exclude=[request.user], kind="request_answered",
                title=(f"Kept in pigeon hole: {issuance_request.what}" if issuance_request.into_pigeon_hole
                       else f"Issued: {issuance_request.what}"),
                message=(f"{result['quantity']} set aside by {notices.who(request.user)}" if issuance_request.into_pigeon_hole
                         else f"{result['quantity']} handed over by {notices.who(request.user)}"
                         + (f" · received by {received_by}" if received_by else "")),
                link="/inventory?tab=requests", data={"request": str(issuance_request.pk)},
            )
        return Response({
            "request": IssuanceRequestSerializer(issuance_request).data,
            "issued": result["quantity"],
            "serials": result["serials"],
            "closed": result.get("closed", False),
            "reason": result.get("reason", ""),
        })

    @action(detail=True, methods=["get"])
    def units(self, request, pk=None):
        """The serial numbers that may go out against this request, oldest
        first: the store picks which ones it hands over."""
        denied = self._store_only(request)
        if denied is not None:
            return denied
        from .services import units_for_request

        qs = units_for_request(self.get_object())
        if qs is None:
            return Response([])
        # ponytail: first 500 only; page it if one product ever holds more.
        return Response([
            {"id": str(u.pk), "serial_number": u.serial_number, "unit_code": u.unit_code,
             "storage_location": u.storage_location, "received_at": u.created_at}
            for u in qs.order_by("created_at")[:500]
        ])

    @action(detail=True, methods=["post"], url_path="send-back")
    def send_back(self, request, pk=None):
        """Hand a request back to whoever raised it.

        The store is not the place to decide whether a job needs a part. A
        request it cannot or should not fill goes back one step instead of
        vanishing: to the supervisor who released it on a maintenance job, or
        to the requirement on a project, for that decision to be made again.
        Anything already issued stays issued; only the balance comes off the
        queue.
        """
        from django.utils import timezone

        denied = self._store_only(request)
        if denied is not None:
            return denied

        issuance_request = self.get_object()
        if issuance_request.status == IssuanceRequest.Status.CANCELLED:
            return Response({"detail": "This request is already off the queue."}, status=400)
        if issuance_request.outstanding_quantity == 0:
            return Response(
                {"detail": "Everything asked for has been issued — there is nothing to send back."},
                status=400,
            )

        note = (request.data.get("note") or "").strip()
        if not note:
            return Response({"note": ["Say why it is going back."]}, status=400)
        part = getattr(issuance_request, "maintenance_part_request", None)
        component = issuance_request.asset_component

        with transaction.atomic():
            issuance_request.status = IssuanceRequest.Status.CANCELLED
            who = request.user.get_full_name() or request.user.username
            trail = f"Sent back by {who} on {timezone.localdate():%d %b %Y}"
            if issuance_request.quantity_issued:
                trail += f" — {issuance_request.quantity_issued} already issued stays issued"
            if note:
                trail += f": {note}"
            issuance_request.notes = "\n".join(
                x for x in [issuance_request.notes, trail] if x
            )
            issuance_request.save(update_fields=["status", "notes", "updated_at"])

            where = "the store"
            if part is not None:
                from apps.maintenance.models import MaintenancePartRequest

                already = issuance_request.quantity_issued
                if already:
                    # Some of it is already in the technician's hands. That
                    # much was approved and was issued, so the line stays
                    # approved for it — clearing the link made the job say
                    # nothing had been issued at all, and the visit could
                    # then not be settled for parts the technician was
                    # holding. Only the balance goes back.
                    part.quantity_approved = already
                    balance = issuance_request.outstanding_quantity
                    part.decision_note = (
                        f"{already} issued; the balance of {balance} sent back by the store"
                        + (f": {note}" if note else ".")
                    )
                    part.save(update_fields=[
                        "quantity_approved", "decision_note", "updated_at",
                    ])
                else:
                    # Nothing went out, so the answer is undecided again: the
                    # supervisor decides afresh, and approving raises a new
                    # request on the store's queue.
                    part.status = MaintenancePartRequest.Status.REQUESTED
                    part.quantity_approved = None
                    part.decided_by = None
                    part.decided_at = None
                    part.decision_note = note or f"Sent back by the store on {timezone.localdate():%d %b %Y}"
                    part.issuance_request = None
                    part.save(update_fields=[
                        "status", "quantity_approved", "decided_by", "decided_at",
                        "decision_note", "issuance_request", "updated_at",
                    ])
                from apps.maintenance.activity import log

                log(part.schedule, "part_sent_back", f"Store sent back the request for {part.what}: {note}",
                    user=request.user, visit=part.visit)
                where = part.schedule.title
            elif component is not None:
                # A cancelled request stops counting against the requirement,
                # so the quantity is undecided again; all that is left is to
                # say so on the line itself.
                from apps.assets.models import AssetComponent

                component.refresh_from_db()
                if component.outstanding_quantity == 0:
                    component.fulfilment = AssetComponent.Fulfilment.FULFILLED
                elif component.procure_quantity:
                    component.fulfilment = AssetComponent.Fulfilment.PROCUREMENT
                elif component.stock_requested_quantity:
                    component.fulfilment = AssetComponent.Fulfilment.FROM_STOCK
                else:
                    component.fulfilment = AssetComponent.Fulfilment.PENDING
                component.save(update_fields=["fulfilment", "updated_at"])
                where = f"{component.device.asset_code} · {component.name}"

        return Response({
            "request": IssuanceRequestSerializer(issuance_request).data,
            "sent_back_to": where,
        })

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        """Close a request that is no longer needed; issued stock is untouched."""
        issuance_request = self.get_object()
        note = (request.data.get("reason") or "").strip()
        issuance_request.status = IssuanceRequest.Status.CANCELLED
        issuance_request.save(update_fields=["status", "updated_at"])
        notices.resolve(f"issue:{issuance_request.pk}")
        if issuance_request.requested_by_id:
            notices.tell(
                [issuance_request.requested_by], exclude=[request.user], kind="request_answered",
                title=f"Sent back by the store: {issuance_request.what}",
                message=note or "The store could not fill this request.",
                link="/inventory?tab=requests", data={"request": str(issuance_request.pk)},
            )
        return Response(IssuanceRequestSerializer(issuance_request).data)

    @action(detail=False, methods=["get"], url_path="export")
    def export_log(self, request):
        """The issuance log as Excel — one row per hand-over."""
        from common.exports import EXPORT_MAX_ROWS, export_params, log_export, xlsx_response

        qs = self.filter_queryset(self.get_queryset()).filter(quantity_issued__gt=0).order_by("-last_issued_at", "-updated_at")
        columns = [
            "Request No.", "Date", "Component", "Code", "Kind", "UOM", "Qty Issued", "Received By", "Issued By",
            "Serial Numbers", "Requested", "Issued Total", "Balance", "Status", "Raised For", "Project", "Asset",
            "Component Line", "Purpose", "Requested By",
        ]
        rows = []

        def name_of(user):
            return (user.get_full_name() or user.username) if user else ""

        for r in qs[:EXPORT_MAX_ROWS]:
            if r.unit_type_id:
                name, code, kind, unit = r.unit_type.name, r.unit_type.type_code, "Unique item", r.unit_type.unit or "piece"
            elif r.item_id:
                mt = r.item.material_type if r.item.material_type_id else None
                name, code, kind, unit = (mt.name if mt else r.item.sku), r.item.sku, "Generic stock", (mt.unit if mt else None) or "piece"
            else:
                name, code, kind, unit = r.what, "", "", "piece"
            handovers = r.handovers or [{
                "at": (r.last_issued_at or r.updated_at).isoformat(), "quantity": r.quantity_issued,
                "received_by": r.received_by, "issued_by": name_of(r.issued_by), "serials": r.issued_serials or [],
            }]
            for h in handovers:
                rows.append([
                    r.request_number, (h.get("at") or "")[:10], name, code, kind, unit, h.get("quantity"),
                    h.get("received_by") or "", h.get("issued_by") or "", ", ".join(h.get("serials") or []),
                    r.quantity_requested, r.quantity_issued, r.outstanding_quantity, r.get_status_display(),
                    r.get_source_display(), r.project.name if r.project_id else "",
                    r.asset_component.device.asset_code if r.asset_component_id else "",
                    r.asset_component.name if r.asset_component_id else "", r.purpose, name_of(r.requested_by),
                ])
        log_export(request.user, "issuance_request", len(rows), export_params(request))
        return xlsx_response("issuance-log", "Issuance Log", columns, rows)

    @action(detail=True, methods=["get"])
    def slip(self, request, pk=None):
        """The issue slip: what went out, what for, and who handled it."""
        from .documents import render_issue_slip_pdf

        issuance_request = self.get_object()
        pdf = render_issue_slip_pdf(issuance_request)
        response = HttpResponse(pdf, content_type="application/pdf")
        name = issuance_request.request_number or "issue-slip"
        response["Content-Disposition"] = f'attachment; filename="{name}.pdf"'
        return response


class LowStockView(APIView):
    """Everything at or below its reorder level: stock items and unique
    products alike, with the open reorder request on each, if any."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        live = {
            ("item", r.item_id): r for r in
            ReorderRequest.objects.filter(status__in=("open", "ordered"), item__isnull=False)
            .select_related("purchase_order_item__purchase_order")
        }
        live.update({
            ("unit_type", r.unit_type_id): r for r in
            ReorderRequest.objects.filter(status__in=("open", "ordered"), unit_type__isnull=False)
            .select_related("purchase_order_item__purchase_order")
        })

        declines = {}
        for r in (
            ReorderRequest.objects.filter(status=ReorderRequest.Status.CANCELLED)
            .exclude(declined_at=None).select_related("declined_by").order_by("-declined_at")
        ):
            key = ("item", r.item_id) if r.item_id else ("unit_type", r.unit_type_id)
            who = r.declined_by
            declines[key] = {
                "reason": r.declined_reason,
                "at": r.declined_at,
                "by": (who.get_full_name() or who.username) if who else None,
            }

        def last_decline(kind, pk):
            return declines.get((kind, pk))

        def open_request(kind, pk):
            r = live.get((kind, pk))
            if r is None:
                return None
            return {
                "id": str(r.pk), "request_number": r.request_number, "status": r.status, "status_display": r.get_status_display(),
                "quantity": r.quantity,
                "po_number": r.purchase_order_item.purchase_order.po_number if r.purchase_order_item_id else None,
            }

        rows = []
        items = (
            InventoryItem.objects.select_related("material_type")
            .filter(min_stock_level__gt=0, quantity__lte=F("min_stock_level"))
            .order_by("material_type__name")
        )
        for it in items:
            rows.append({
                "kind": "generic", "id": str(it.pk),
                "name": it.material_type.name if it.material_type_id else it.sku, "code": it.sku,
                "unit": (it.material_type.unit if it.material_type_id else None) or "piece",
                "on_hand": it.quantity, "reorder_level": it.min_stock_level,
                "shortfall": max(it.min_stock_level - it.quantity, 0),
                "unit_cost": it.unit_cost,
                "open_request": open_request("item", it.pk),
                "last_decline": last_decline("item", it.pk),
            })
        products = InventoryUnitType.objects.filter(min_stock_level__gt=0, is_active=True).order_by("name")
        for p in products:
            on_hand = p.in_stock_count
            if on_hand > p.min_stock_level:
                continue
            rows.append({
                "kind": "unique", "id": str(p.pk), "name": p.name, "code": p.type_code,
                "unit": p.unit or "piece", "on_hand": on_hand, "reorder_level": p.min_stock_level,
                "shortfall": max(p.min_stock_level - on_hand, 0),
                "unit_cost": p.unit_cost,
                "open_request": open_request("unit_type", p.pk),
                "last_decline": last_decline("unit_type", p.pk),
            })
        # Hand-built payload: it never meets a serializer, so the
        # price gate has to be applied here.
        return Response(scrub({"results": rows, "count": len(rows), "unrequested": sum(1 for r in rows if not r["open_request"])}, self.get_serializer_context()
                              if hasattr(self, 'get_serializer_context')
                              else {'request': request}))


class ReorderRequestViewSet(viewsets.ModelViewSet):
    """Reorder requests: raised from Low Stock, bought under To Procure."""

    queryset = ReorderRequest.objects.select_related(
        "item__material_type", "unit_type", "purchase_order_item__purchase_order", "requested_by",
    ).all()
    serializer_class = ReorderRequestSerializer
    permission_classes = [IsAuthenticated, CapabilityGate]
    read_capability = "view_stock"
    write_capability = "manage_stock"
    filterset_fields = ["status", "item", "unit_type"]
    http_method_names = ["get", "post", "head", "options"]

    def perform_create(self, serializer):
        req = serializer.save(requested_by=self.request.user)
        notices.ask(
            "raise_po", exclude=[self.request.user], kind="request_raised",
            title=f"Reorder requested: {req.name}",
            message=f"{req.quantity} {req.unit} · on hand {req.on_hand}, reorder level {req.reorder_level} · {req.request_number}",
            link="/procurement?tab=requisitions", ref=f"reorder:{req.pk}", data={"request": str(req.pk)},
        )

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        """Withdraw a request that has not been ordered yet."""
        req = self.get_object()
        if req.status == ReorderRequest.Status.ORDERED:
            return Response({"detail": f"Already on {req.purchase_order_item.purchase_order.po_number} — cancel that order instead."}, status=400)
        if req.status != ReorderRequest.Status.OPEN:
            return Response({"detail": f"This request is {req.get_status_display().lower()}."}, status=400)
        req.status = ReorderRequest.Status.CANCELLED
        req.notes = (req.notes + "\n" if req.notes else "") + (request.data.get("reason") or "Withdrawn.").strip()
        req.save(update_fields=["status", "notes", "updated_at"])
        notices.resolve(f"reorder:{req.pk}")
        return Response(ReorderRequestSerializer(req).data)
