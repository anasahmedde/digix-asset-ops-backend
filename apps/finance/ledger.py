"""The Financial module's arithmetic: what the company owes, what it is owed,
and what it holds. Kept in one place so the dashboard and the lists under it
can never disagree."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from apps.assets.costs import money

from .models import Invoice, Payment

ZERO = Decimal("0.00")

# How late an unpaid balance is, in the buckets an aging report uses.
AGING = (
    ("current", "Not yet due"),
    ("1_30", "1-30 days"),
    ("31_60", "31-60 days"),
    ("61_90", "61-90 days"),
    ("90_plus", "Over 90 days"),
)


def aging_bucket(days: int) -> str:
    if days <= 0:
        return "current"
    if days <= 30:
        return "1_30"
    if days <= 60:
        return "31_60"
    if days <= 90:
        return "61_90"
    return "90_plus"


def split_payments(payments) -> dict:
    """The advance, then the 1st, 2nd and 3rd payments after it, in the order
    they were made. A 4th and later are added to the 3rd and counted, so
    the columns still add up to what was paid."""
    pays = sorted(payments, key=lambda p: (p.payment_date, p.created_at))
    advance = sum((p.amount for p in pays if p.kind == Payment.Kind.ADVANCE), ZERO)
    rest = [p.amount for p in pays if p.kind != Payment.Kind.ADVANCE]
    return {
        "advance": money(advance),
        "first": money(rest[0]) if len(rest) > 0 else None,
        "second": money(rest[1]) if len(rest) > 1 else None,
        "third": money(sum(rest[2:], ZERO)) if len(rest) > 2 else None,
        "later_payments": max(0, len(rest) - 3),
        "paid": money(advance + sum(rest, ZERO)),
        "payments": [
            {
                "id": str(p.id), "kind": p.kind, "amount": money(p.amount), "payment_date": p.payment_date,
                "method": p.method, "method_display": p.get_method_display(), "reference": p.reference,
                "notes": p.notes,
            }
            for p in pays
        ],
    }


PAY_STATUS = {"unpaid": "Unpaid", "partially_paid": "Partially Paid", "paid": "Paid"}


def _row(total, payments, due, today, discount=ZERO) -> dict:
    row = split_payments(payments)
    balance = max(money(total) - money(discount) - row["paid"], ZERO)
    overdue = (today - due).days if due and balance > 0 and today > due else 0
    paid_state = "paid" if balance <= 0 else "partially_paid" if row["paid"] > 0 else "unpaid"
    row.update(
        total=money(total), discount=money(discount), balance=balance, due_date=due, overdue_days=overdue,
        aging=aging_bucket(overdue) if balance > 0 else None,
        pay_status=paid_state, pay_status_display=PAY_STATUS[paid_state],
    )
    return row


def _invoice_line(inv) -> dict:
    return {
        "id": str(inv.id), "number": inv.invoice_number, "reference": inv.reference,
        "amount": money(inv.amount), "discount": money(inv.discount_amount), "total": money(inv.total_amount),
        "issue_date": inv.issue_date,
        "due_date": inv.due_date, "status": inv.status, "status_display": inv.get_status_display(),
    }


def po_due_date(po):
    """When the supplier is to be paid, and whether somebody set it.

    Unset, it is read off the order: the order date plus the payment terms'
    days, or the expected delivery when the terms give no days."""
    if po.payment_due_date:
        return po.payment_due_date, True
    base = po.order_date or timezone.localtime(po.created_at).date()
    days = po.payment_terms.days if po.payment_terms_id else 0
    if days:
        return base + timedelta(days=days), False
    return po.expected_delivery or base, False


def payable_orders():
    """Orders the company is committed to pay: signed off, not cancelled."""
    from apps.procurement.models import PurchaseOrder as PO

    return (
        PO.objects.filter(status__in=(PO.Status.APPROVED, PO.Status.ORDERED, PO.Status.PARTIALLY_RECEIVED, PO.Status.RECEIVED))
        .select_related("supplier", "payment_terms")
        .prefetch_related(
            "payments", "invoices", "items__bom_line__project",
            "items__asset_components__device__project", "items__procured_devices__project",
            "items__asset_components__device__project_scope_items__project",
            "items__procured_devices__project_scope_items__project", "items__reorder_requests",
        )
    )


def payable_work_orders():
    """Work orders the company is committed to pay its vendor for: signed off, not cancelled. A vendor's
    services are owed like a supplier's goods (they were left out of payables until 8-Dec-2026)."""
    from apps.workorders.models import WorkOrder as WO

    return (
        WO.objects.filter(supplier__isnull=False, status__in=(
            WO.Status.APPROVED, WO.Status.ISSUED, WO.Status.IN_PROGRESS,
            WO.Status.PARTIALLY_DELIVERED, WO.Status.DELIVERED, WO.Status.COMPLETED,
        ))
        .select_related("supplier", "payment_terms", "project")
        .prefetch_related("payments", "invoices")
    )


def wo_due_date(wo):
    """When the vendor is to be paid: its terms from when it was ordered (or issued)."""
    start = wo.order_date or (timezone.localtime(wo.issued_at).date() if wo.issued_at else timezone.localtime(wo.created_at).date())
    return start + timedelta(days=wo.payment_terms.days if wo.payment_terms_id else 0)


def po_projects(po) -> list[dict]:
    """The projects an order buys for: the requirement a line covers, or the
    asset a line's goods went into (read the same way as the order's purpose)."""
    seen = {}
    for item in po.items.all():
        found = [item.bom_line.project if item.bom_line_id else None]
        found += [c.device.project_on for c in item.asset_components.all()]
        found += [d.project_on for d in item.procured_devices.all()]
        for project in found:
            if project is not None:
                seen[project.pk] = {"id": str(project.pk), "name": project.name}
    return list(seen.values())


def po_discount(po):
    """What the supplier knocked off the order on their invoices."""
    return money(sum(
        (i.discount_amount for i in po.invoices.all() if i.status != Invoice.Status.CANCELLED), ZERO,
    ))


def payables(today=None) -> list[dict]:
    from apps.procurement.purpose import describe_purpose

    today = today or timezone.localdate()
    rows = []
    for po in payable_orders():
        due, due_set = po_due_date(po)
        # A discount on the supplier's invoice lowers what is owed, so paying
        # the discounted invoice in full settles the order.
        row = _row(po.total_amount, po.payments.all(), due, today, po_discount(po))
        # The supplier's invoices against it, beside what was ordered.
        bills = [i for i in po.invoices.all() if i.status != Invoice.Status.CANCELLED]
        projects = po_projects(po)
        row.update(
            id=str(po.id), number=po.po_number, party=po.supplier.name, party_id=str(po.supplier_id),
            currency=po.currency, status=po.status, status_display=po.get_status_display(),
            date=po.order_date or timezone.localtime(po.created_at).date(),
            due_date_set=due_set,
            terms=po.payment_terms.name if po.payment_terms_id else po.payment_terms_note,
            terms_days=po.payment_terms.days if po.payment_terms_id else 0,
            projects=projects,
            # Bought for no project: what it was for instead ("Stock purchase").
            purpose="" if projects else describe_purpose(po)["label"],
            invoiced=money(sum((i.total_amount for i in bills), ZERO)),
            invoices=[_invoice_line(i) for i in sorted(bills, key=lambda i: i.issue_date)],
            kind="purchase_order",
        )
        rows.append(row)
    for wo in payable_work_orders():
        row = _row(wo.total_amount, wo.payments.all(), wo_due_date(wo), today)
        bills = [i for i in wo.invoices.all() if i.status != Invoice.Status.CANCELLED]
        row.update(
            id=str(wo.id), kind="work_order", number=wo.wo_number, party=wo.supplier.name, party_id=str(wo.supplier_id),
            currency=wo.currency, status=wo.status, status_display=f"Work order · {wo.get_status_display()}",
            date=wo.order_date or timezone.localtime(wo.created_at).date(),
            due_date_set=False,
            terms=wo.payment_terms.name if wo.payment_terms_id else wo.payment_terms_note,
            terms_days=wo.payment_terms.days if wo.payment_terms_id else 0,
            projects=[{"id": str(wo.project_id), "name": wo.project.name}] if wo.project_id else [],
            purpose="" if wo.project_id else wo.get_order_type_display(),
            invoiced=money(sum((i.total_amount for i in bills), ZERO)),
            invoices=[_invoice_line(i) for i in sorted(bills, key=lambda i: i.issue_date)],
        )
        rows.append(row)
    return rows


def receivable_invoices():
    """Client invoices signed off and not cancelled: money owed to us."""
    return (
        Invoice.objects.filter(invoice_type=Invoice.InvoiceType.RECEIVABLE)
        .exclude(status__in=(Invoice.Status.DRAFT, Invoice.Status.CANCELLED))
        .select_related("client")
        .prefetch_related("payments")
    )


def quotation_billing(quotation, exclude=None) -> dict:
    """How much of an accepted quotation has been invoiced, received, and is
    left to invoice. Cancelled invoices bill nothing. Tax is on top, except
    on a quotation whose value already includes it (one from Suite)."""
    invoices = [
        i for i in quotation.invoices.all()
        if i.status != Invoice.Status.CANCELLED and (exclude is None or i.pk != exclude.pk)
    ]
    invoiced = money(sum((i.amount for i in invoices), ZERO))
    received = money(sum((p.amount for i in invoices for p in i.payments.all()), ZERO))
    total = money(quotation.total_amount)
    po = quotation.client_po_amount
    return {
        "quoted": total, "invoiced": invoiced, "received": received, "tax_included": quotation.tax_included,
        # A Suite job's final invoice waits until Sales closes the job in Suite; advances may come first.
        "final_open": final_invoice_open(quotation),
        "to_invoice": max(total - invoiced, ZERO), "invoices": len(invoices),
        # The client's PO, and how much of it is not invoiced yet.
        "client_po_number": quotation.client_po_number, "client_po_date": quotation.client_po_date,
        "client_po_amount": money(po) if po is not None else None,
        "po_left": max(money(po) - invoiced, ZERO) if po is not None else None,
    }


def final_invoice_open(quotation) -> bool:
    """Whether the invoice that bills the rest of a quotation may be raised.

    For a job from Suite only once Sales has closed it there (the user's rule,
    8-Dec-2026: invoicing opens when Sales completes the project). Advances, for
    less than what is left to invoice, may be raised before. A quotation made in
    Asset Management itself has no Suite job and is not held back."""
    return not quotation.suite_record_id or quotation.suite_closed_at is not None


def final_invoice_refusal(quotation, amount, exclude=None) -> str | None:
    """Why this invoice may not be raised or approved yet, or None."""
    if amount is None or final_invoice_open(quotation):
        return None
    left = quotation_billing(quotation, exclude=exclude)["to_invoice"]
    if Decimal(amount) >= left:
        return ("The final invoice opens once Sales closes this job in Suite. "
                f"An advance of less than {quotation.currency} {left:,.2f} may be raised now.")
    return None


def draft_full_invoice(quotation, user=None):
    """On acceptance: the invoice for the whole quotation, drafted from it.

    Client, currency and value come from the quotation and the PDF lists its
    items. It stays a draft until approved, so it can be cut down to an
    advance first, or deleted to bill in parts instead."""
    if quotation.total_amount <= 0 or quotation.invoices.exists():
        return None
    today = timezone.localdate()
    return Invoice.objects.create(
        invoice_type=Invoice.InvoiceType.RECEIVABLE, quotation=quotation, client=quotation.client,
        currency=quotation.currency, description="Full quotation value incl. GST" if quotation.tax_included else "Full quotation value",
        amount=quotation.total_amount,
        tax_amount=ZERO, total_amount=quotation.total_amount, issue_date=today, due_date=today + timedelta(days=30),
        created_by=user,
    )


def draft_rest_invoice(quotation, user=None):
    """When Sales closes a Suite job: the draft invoice for what is still to
    invoice — all of it, or what advances have left. Nothing when it is billed."""
    left = quotation_billing(quotation)["to_invoice"]
    if left <= 0:
        return None
    today = timezone.localdate()
    whole = left == money(quotation.total_amount)
    return Invoice.objects.create(
        invoice_type=Invoice.InvoiceType.RECEIVABLE, quotation=quotation, client=quotation.client,
        currency=quotation.currency,
        description=("Full quotation value" if whole else "Final invoice") + (" incl. GST" if quotation.tax_included else ""),
        amount=left, tax_amount=ZERO, total_amount=left, issue_date=today, due_date=today + timedelta(days=30),
        created_by=user,
    )


def uninvoiced() -> dict:
    """Per currency: what accepted quotations are worth that has not been
    invoiced yet. It becomes a receivable once invoiced and approved."""
    from apps.quotations.models import Quotation

    out = defaultdict(lambda: {"amount": ZERO, "quotations": 0})
    for q in Quotation.objects.filter(status=Quotation.Status.ACCEPTED).prefetch_related("invoices__payments"):
        left = quotation_billing(q)["to_invoice"]
        if left > 0:
            out[q.currency]["amount"] += left
            out[q.currency]["quotations"] += 1
    return dict(out)


def receivables(today=None) -> list[dict]:
    today = today or timezone.localdate()
    rows = []
    for inv in receivable_invoices().select_related("quotation").prefetch_related("quotation__spawned_projects"):
        row = _row(inv.total_amount, inv.payments.all(), inv.due_date, today)
        q = inv.quotation
        row.update(
            id=str(inv.id), number=inv.invoice_number, party=inv.client.name if inv.client_id else "",
            party_id=str(inv.client_id) if inv.client_id else None,
            currency=inv.currency, status=inv.status, status_display=inv.get_status_display(),
            date=inv.issue_date, due_date_set=True, terms="", description=inv.description,
            quotation=str(inv.quotation_id) if q else None,
            quote_number=q.quote_number if q else None,
            client_po_number=q.client_po_number if q else "",
            projects=[{"id": str(p.pk), "name": p.name} for p in q.spawned_projects.all()] if q else [],
        )
        rows.append(row)
    rows += not_invoiced_rows(today)
    return rows


def not_invoiced_rows(today=None) -> list[dict]:
    """An approved quotation is owed in full from its Go-Ahead (the user's
    rule, 8-Dec-2026), not only once invoiced: the part no approved invoice
    bills yet is a receivable row of its own, with nothing paid against it and
    no due date. Raising and approving its invoices moves the value onto them."""
    from apps.quotations.models import Quotation

    today = today or timezone.localdate()
    rows = []
    accepted = (Quotation.objects.filter(status=Quotation.Status.ACCEPTED)
                .select_related("client").prefetch_related("invoices", "spawned_projects"))
    for q in accepted:
        billed = sum((i.amount for i in q.invoices.all()
                      if i.status not in (Invoice.Status.DRAFT, Invoice.Status.CANCELLED)), ZERO)
        left = max(money(q.total_amount) - money(billed), ZERO)
        if left <= 0:
            continue
        row = _row(left, [], None, today)
        row.update(
            id=f"quotation-{q.pk}", number=q.quote_number, party=q.client.name if q.client_id else (q.suite_client_name or ""),
            party_id=str(q.client_id) if q.client_id else None,
            currency=q.currency, status="not_invoiced", status_display="Approved · not invoiced yet",
            date=timezone.localtime(q.accepted_at).date() if q.accepted_at else None, due_date_set=True, terms="",
            description="Not invoiced yet", not_invoiced=True,
            quotation=str(q.pk), quote_number=q.quote_number, client_po_number=q.client_po_number,
            projects=[{"id": str(p.pk), "name": p.name} for p in q.spawned_projects.all()],
        )
        rows.append(row)
    return rows


STATUS_FILTERS = {
    "outstanding": lambda r: r["balance"] > 0,
    "overdue": lambda r: r["overdue_days"] > 0,
    "unpaid": lambda r: r["pay_status"] == "unpaid",
    "partially_paid": lambda r: r["pay_status"] == "partially_paid",
    "paid": lambda r: r["pay_status"] == "paid",
}


def filter_rows(rows, params) -> list[dict]:
    """Narrow a payable or receivable list the way the Finance tabs and their
    exports do: by date, supplier or client, project, status and a search."""
    from django.utils.dateparse import parse_date

    start, end = parse_date(params.get("date_from") or ""), parse_date(params.get("date_to") or "")
    party, project = params.get("party"), params.get("project")
    status_test = STATUS_FILTERS.get(params.get("status") or "")
    q = (params.get("q") or "").strip().lower()
    # Rows ticked on screen: an export of just those.
    ids = {i for i in (params.get("ids") or "").split(",") if i}

    def keep(r):
        if ids and r["id"] not in ids:
            return False
        if start and (r["date"] is None or r["date"] < start):
            return False
        if end and (r["date"] is None or r["date"] > end):
            return False
        if party and r.get("party_id") != party:
            return False
        if project and project not in {p["id"] for p in r.get("projects", [])}:
            return False
        if status_test and not status_test(r):
            return False
        if q:
            words = " ".join(str(r.get(k) or "") for k in ("number", "party", "description", "quote_number", "client_po_number", "terms"))
            words += " " + " ".join(i["reference"] + " " + i["number"] for i in r.get("invoices", []))
            if q not in words.lower():
                return False
        return True

    return [r for r in rows if keep(r)]


def totals(rows) -> dict:
    """Per currency: the value, paid, outstanding, overdue and aging. Amounts
    in different currencies are never added together."""
    out = defaultdict(lambda: {
        "total": ZERO, "discount": ZERO, "paid": ZERO, "balance": ZERO, "overdue": ZERO, "open": 0, "overdue_count": 0,
        "open_work_orders": 0, "open_not_invoiced": 0,
        "aging": {key: ZERO for key, _ in AGING},
    })
    for r in rows:
        t = out[r["currency"]]
        t["total"] += r["total"]
        t["discount"] += r.get("discount") or ZERO
        t["paid"] += r["paid"]
        t["balance"] += r["balance"]
        if r["balance"] > 0:
            t["open"] += 1
            t["open_work_orders"] += r.get("kind") == "work_order"
            t["open_not_invoiced"] += bool(r.get("not_invoiced"))
            t["aging"][r["aging"]] += r["balance"]
        if r["overdue_days"] > 0:
            t["overdue"] += r["balance"]
            t["overdue_count"] += 1
    return dict(out)


def sync_invoice(invoice):
    """Paid amount and status follow the payments recorded against it."""
    paid = money(sum((p.amount for p in invoice.payments.all()), ZERO))
    invoice.paid_amount = paid
    if invoice.status not in (Invoice.Status.DRAFT, Invoice.Status.CANCELLED):
        if paid >= money(invoice.total_amount):
            invoice.status = Invoice.Status.PAID
        elif paid > 0:
            invoice.status = Invoice.Status.PARTIALLY_PAID
        elif invoice.status in (Invoice.Status.PAID, Invoice.Status.PARTIALLY_PAID):
            invoice.status = Invoice.Status.APPROVED
    invoice.save(update_fields=["paid_amount", "status", "updated_at"])


# --- Inventory in hand -------------------------------------------------------

def asset_group(device):
    """Where an asset counts in inventory, or None once it is the client's.

    The asset's own category wins; one left as a finished product takes its
    project's contract (a rental or sample project). In stock, a rented or
    sold asset not yet delivered is still a finished product in hand; out at a
    site, a sold one is the client's."""
    H = device.HeldAs
    kind = device.held_as
    if kind == H.STOCK:
        project = device.project_on
        kind = {"rental": H.RENTED, "sold": H.SOLD, "sample_foc": H.FOC_SAMPLE, "sample_paid": "sample_paid"}.get(
            getattr(project, "contract_type", ""), H.STOCK)
    if device.status == device.Status.IN_STOCK:
        return "stock" if kind in (H.RENTED, H.SOLD) else kind
    return None if kind == H.SOLD else kind


def inventory() -> dict:
    """What the company holds, at cost: material in the store (shelf stock,
    pigeon holes and unique units), and the assets it has built or bought
    that are in stock: finished products, office display and FOC samples."""
    from apps.assets.models import Device
    from apps.inventory.models import InventoryItem, InventoryUnit, PigeonHole
    from apps.inventory.serializers import InventoryItemSerializer
    from apps.inventory.services import batch_moves
    from apps.reports.builders import _asset_costs

    valuer = InventoryItemSerializer(context={})
    materials = []
    for item in InventoryItem.objects.filter(quantity__gt=0).select_related("material_type").prefetch_related(batch_moves()):
        value = valuer.get_total_value(item)
        materials.append({
            "id": str(item.id), "name": item.material_type.name, "where": "Store",
            "quantity": item.quantity, "unit": item.material_type.unit,
            "value": money(value) if value is not None else None,
        })
    for hole in (
        PigeonHole.objects.filter(quantity__gt=0, item__isnull=False)
        .select_related("item__material_type", "project").prefetch_related(batch_moves("item__movements"))
    ):
        cost = valuer.get_latest_cost(hole.item)
        materials.append({
            "id": str(hole.id), "name": hole.item.material_type.name,
            "where": f"Pigeon hole · {hole.project.name}" + (f" · {hole.rack}" if hole.rack else ""),
            "quantity": hole.quantity, "unit": hole.item.material_type.unit,
            "value": money(hole.quantity * Decimal(str(cost))) if cost is not None else None,
        })
    held = (InventoryUnit.Status.IN_STOCK, InventoryUnit.Status.RESERVED, InventoryUnit.Status.RETURNED)
    for unit in InventoryUnit.objects.filter(status__in=held).select_related("unit_type"):
        materials.append({
            "id": str(unit.id), "name": f"{unit.unit_type.name if unit.unit_type_id else 'Unique item'} · {unit.serial_number}",
            "where": "Pigeon hole" if unit.status == InventoryUnit.Status.RESERVED else "Store",
            "quantity": 1, "unit": "pc",
            "value": money(unit.purchase_price) if unit.purchase_price is not None else None,
        })

    # Every asset built or bought, wherever it is, until it is sold or
    # written off: in stock, or out at a site but still ours (rented, a
    # sample, on display).
    S = Device.Status
    gone = (S.PROCURED, S.IN_PRODUCTION, S.CLIENT_PROPERTY, S.DECOMMISSIONED)
    devices = list(
        Device.objects.exclude(status__in=gone).select_related("asset_type", "current_site", "project")
        .prefetch_related("project_scope_items__project").order_by("asset_code")
    )
    costs = [{} for _ in devices]
    _asset_costs(devices, costs)
    assets = {key: [] for key in ("stock", "rented", "foc_sample", "sample_paid", "office_display")}
    for d, c in zip(devices, costs):
        group = asset_group(d)
        if group is None:
            continue
        held = d.status == S.IN_STOCK
        site = d.current_site.name if d.current_site_id else ""
        assets[group].append({
            "id": str(d.id), "name": d.display_name or d.asset_code, "asset_code": d.asset_code,
            "asset_type": d.asset_type.name if d.asset_type_id else "", "held_as": d.held_as,
            "held_as_display": d.get_held_as_display(),
            "status": d.status, "status_display": d.get_status_display(),
            "where": "In stock" if held else " · ".join(x for x in (d.get_status_display(), site) if x),
            "value": c["manufacturing"],
        })

    def total(lines):
        return money(sum((line["value"] or ZERO for line in lines), ZERO))

    groups = [
        {"key": "material", "label": "Material", "lines": materials},
        {"key": "stock", "label": "Finished products", "lines": assets["stock"]},
        {"key": "rented", "label": "Rented out", "lines": assets["rented"]},
        {"key": "foc_sample", "label": "FOC samples", "lines": assets["foc_sample"]},
        {"key": "sample_paid", "label": "Paid samples", "lines": assets["sample_paid"]},
        {"key": "office_display", "label": "Assets on office display", "lines": assets["office_display"]},
    ]
    for g in groups:
        g["total"] = total(g["lines"])
        g["unpriced"] = sum(1 for line in g["lines"] if line["value"] is None)
    return {"groups": groups, "total": money(sum((g["total"] for g in groups), ZERO))}
