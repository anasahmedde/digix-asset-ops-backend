from django.conf import settings
from django.db import models

from common.codes import generate_code
from common.models import TimeStampedModel


class Invoice(TimeStampedModel):
    class InvoiceType(models.TextChoices):
        PAYABLE = "payable", "Accounts Payable"
        RECEIVABLE = "receivable", "Accounts Receivable"

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        # Signed off: from here the invoice is money owed to the company and
        # counts as a receivable.
        APPROVED = "approved", "Approved"
        SENT = "sent", "Sent"
        PARTIALLY_PAID = "partially_paid", "Partially Paid"
        PAID = "paid", "Paid"
        OVERDUE = "overdue", "Overdue"
        CANCELLED = "cancelled", "Cancelled"

    class Currency(models.TextChoices):
        PKR = "PKR", "Pakistani Rupee"
        AED = "AED", "UAE Dirham"
        SAR = "SAR", "Saudi Riyal"
        QAR = "QAR", "Qatari Riyal"
        USD = "USD", "US Dollar"
        EUR = "EUR", "Euro"
        GBP = "GBP", "British Pound"

    invoice_number = models.CharField(max_length=50, unique=True, blank=True, db_index=True)
    invoice_type = models.CharField(max_length=15, choices=InvoiceType.choices)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.DRAFT)
    currency = models.CharField(max_length=3, choices=Currency.choices, default=Currency.PKR)
    client = models.ForeignKey(
        "clients.Client", on_delete=models.SET_NULL, null=True, blank=True, related_name="invoices"
    )
    supplier = models.ForeignKey(
        "suppliers.Supplier", on_delete=models.SET_NULL, null=True, blank=True, related_name="invoices"
    )
    # A supplier's invoice is entered against the purchase order it bills.
    purchase_order = models.ForeignKey(
        "procurement.PurchaseOrder", on_delete=models.SET_NULL, null=True, blank=True, related_name="invoices"
    )
    # Or the work order it bills: a vendor's services are payable like goods.
    work_order = models.ForeignKey(
        "workorders.WorkOrder", on_delete=models.SET_NULL, null=True, blank=True, related_name="invoices"
    )
    # The supplier's own number for their invoice, as printed on it.
    reference = models.CharField(max_length=100, blank=True)
    # The accepted quotation this invoice bills. A client is invoiced for
    # what was quoted, in parts (an advance, milestones, the final) or whole;
    # the parts never add up to more than the quotation.
    quotation = models.ForeignKey(
        "quotations.Quotation", on_delete=models.PROTECT, null=True, blank=True, related_name="invoices"
    )
    # What this invoice is for, printed on it: "30% advance", "Final".
    description = models.CharField(max_length=200, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    tax_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    # A supplier's discount off the order: their invoice bills the PO's price
    # less this, and the order is settled once the discounted figure is paid.
    discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2)
    issue_date = models.DateField()
    due_date = models.DateField()
    paid_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="created_invoices"
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="approved_invoices"
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-issue_date"]

    def __str__(self):
        return f"{self.invoice_number} - {self.get_invoice_type_display()}"

    def save(self, *args, **kwargs):
        if not self.invoice_number:
            self.invoice_number = generate_code("invoice", model=type(self), field="invoice_number")
        super().save(*args, **kwargs)

    @property
    def balance_due(self):
        return self.total_amount - self.paid_amount


class Payment(TimeStampedModel):
    """Money that moved against an invoice (received from a client), a
    purchase order (paid to a supplier) or a work order (paid to a vendor). One ledger for both sides, so the
    Financial dashboard adds up one table."""

    class Kind(models.TextChoices):
        # Paid ahead of the goods or the work; listed apart from the
        # payments that follow it.
        ADVANCE = "advance", "Advance"
        PAYMENT = "payment", "Payment"

    class Method(models.TextChoices):
        BANK_TRANSFER = "bank_transfer", "Bank Transfer"
        CHEQUE = "cheque", "Cheque"
        CASH = "cash", "Cash"
        CREDIT_CARD = "credit_card", "Credit Card"
        OTHER = "other", "Other"

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, null=True, blank=True, related_name="payments")
    purchase_order = models.ForeignKey(
        "procurement.PurchaseOrder", on_delete=models.CASCADE, null=True, blank=True, related_name="payments"
    )
    # Paid to a vendor for a work order (services), as a purchase order is for goods.
    work_order = models.ForeignKey(
        "workorders.WorkOrder", on_delete=models.CASCADE, null=True, blank=True, related_name="payments"
    )
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.PAYMENT)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    payment_date = models.DateField()
    method = models.CharField(max_length=15, choices=Method.choices, default=Method.BANK_TRANSFER)
    reference = models.CharField(max_length=200, blank=True)
    notes = models.TextField(blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="recorded_payments"
    )

    class Meta:
        ordering = ["-payment_date"]
        constraints = [
            models.CheckConstraint(
                name="payment_against_one_document",
                condition=(
                    models.Q(invoice__isnull=False, purchase_order__isnull=True, work_order__isnull=True)
                    | models.Q(invoice__isnull=True, purchase_order__isnull=False, work_order__isnull=True)
                    | models.Q(invoice__isnull=True, purchase_order__isnull=True, work_order__isnull=False)
                ),
            ),
        ]

    def __str__(self):
        against = (self.invoice.invoice_number if self.invoice_id
                   else self.purchase_order.po_number if self.purchase_order_id else self.work_order.wo_number)
        return f"Payment {self.amount} for {against}"
