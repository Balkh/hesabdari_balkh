from decimal import Decimal

from django.conf import settings
from django.db import models

from accounting.models import PostedImmutabilityError
from core.evidence_files import MAX_EVIDENCE_BYTES


class PurchaseStatus(models.TextChoices):
    DRAFT = "DRAFT", "Draft"
    SUBMITTED = "SUBMITTED", "Submitted for review"
    APPROVED = "APPROVED", "Commercially approved"
    RETURNED = "RETURNED", "Returned for correction"
    POSTED = "POSTED", "Posted"
    CANCELLED = "CANCELLED", "Cancelled before posting"


EDITABLE_PURCHASE_STATUSES = (PurchaseStatus.DRAFT, PurchaseStatus.RETURNED)
_LOCKED_PURCHASE_STATUSES = (PurchaseStatus.SUBMITTED, PurchaseStatus.APPROVED, PurchaseStatus.POSTED, PurchaseStatus.CANCELLED)
_RETAINED_PURCHASE_STATUSES = (*_LOCKED_PURCHASE_STATUSES, PurchaseStatus.RETURNED)
_PURCHASE_REVIEW_TRANSITIONS = {
    PurchaseStatus.SUBMITTED: (PurchaseStatus.APPROVED, PurchaseStatus.RETURNED),
    PurchaseStatus.APPROVED: (PurchaseStatus.RETURNED, PurchaseStatus.CANCELLED),
}


class PurchaseDeliveryMode(models.TextChoices):
    IMMEDIATE = "IMMEDIATE", "Immediate warehouse receipt"
    IN_TRANSIT = "IN_TRANSIT", "Owned in transit"


class PurchaseQuerySet(models.QuerySet):
    def _transition_review_version(self, *, pk, version, expected_status, new_status):
        if new_status not in _PURCHASE_REVIEW_TRANSITIONS.get(expected_status, ()):
            raise PostedImmutabilityError("This purchase transition is outside the review workflow")
        current = self.filter(pk=pk, status=expected_status, submitted_version=version)
        return super(PurchaseQuerySet, current).update(status=new_status)

    def _post_approved_version(self, *, pk, version, posted_at):
        approved = self.filter(pk=pk, status=PurchaseStatus.APPROVED, submitted_version=version)
        return super(PurchaseQuerySet, approved).update(status=PurchaseStatus.POSTED, posted_at=posted_at)

    def _contains_locked(self):
        return self.filter(status__in=_LOCKED_PURCHASE_STATUSES).exists()

    def update(self, **kwargs):
        if self._contains_locked() or "status" in kwargs:
            raise PostedImmutabilityError(
                "Locked purchases cannot be changed through bulk ORM updates"
            )
        return super().update(**kwargs)

    def delete(self):
        if self.filter(status__in=_RETAINED_PURCHASE_STATUSES).exists():
            raise PostedImmutabilityError(
                "Locked purchases cannot be deleted through bulk ORM deletion"
            )
        return super().delete()


class PurchaseLineQuerySet(models.QuerySet):
    def _contains_locked_parent(self):
        return self.filter(purchase__status__in=_LOCKED_PURCHASE_STATUSES).exists()

    def _targets_locked_parent(self, kwargs):
        target = kwargs.get("purchase_id", kwargs.get("purchase"))
        if target is None:
            return False
        target_id = getattr(target, "pk", target)
        return Purchase.objects.filter(
            pk=target_id, status__in=_LOCKED_PURCHASE_STATUSES,
        ).exists()

    def update(self, **kwargs):
        if self._contains_locked_parent() or self._targets_locked_parent(kwargs):
            raise PostedImmutabilityError(
                "Lines belonging to locked purchases cannot be changed "
                "through bulk ORM updates"
            )
        return super().update(**kwargs)

    def delete(self):
        if self._contains_locked_parent():
            raise PostedImmutabilityError(
                "Lines belonging to locked purchases cannot be deleted "
                "through bulk ORM deletion"
            )
        return super().delete()

    def bulk_create(self, objs, *args, **kwargs):
        lines = list(objs)
        if Purchase.objects.filter(pk__in={line.purchase_id for line in lines}, status__in=_LOCKED_PURCHASE_STATUSES).exists():
            raise PostedImmutabilityError("Lines cannot be added to locked purchases")
        return super().bulk_create(lines, *args, **kwargs)


class Purchase(models.Model):
    document_number = models.CharField(max_length=30, unique=True)
    supplier = models.ForeignKey("parties.Party", on_delete=models.PROTECT, related_name="purchases")
    purchase_date = models.DateField()
    currency = models.ForeignKey("currencies.Currency", on_delete=models.PROTECT, related_name="purchases")
    exchange_rate = models.DecimalField(max_digits=20, decimal_places=4)
    rate_date = models.DateField()
    warehouse = models.ForeignKey("warehouses.Warehouse", on_delete=models.PROTECT, related_name="purchases")
    delivery_mode = models.CharField(max_length=12, choices=PurchaseDeliveryMode.choices, default=PurchaseDeliveryMode.IMMEDIATE)
    description = models.CharField(max_length=500, blank=True, default="")
    subtotal = models.DecimalField(max_digits=20, decimal_places=2, default=Decimal("0.00"))
    discount = models.DecimalField(max_digits=20, decimal_places=2, default=Decimal("0.00"))
    freight = models.DecimalField(max_digits=20, decimal_places=2, default=Decimal("0.00"))
    total = models.DecimalField(max_digits=20, decimal_places=2, default=Decimal("0.00"))
    status = models.CharField(max_length=10, choices=PurchaseStatus.choices, default=PurchaseStatus.DRAFT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="purchases_created")
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    submitted_at = models.DateTimeField(null=True, blank=True)
    submitted_version = models.CharField(max_length=64, blank=True, default="")
    posted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = PurchaseQuerySet.as_manager()

    class Meta:
        ordering = ["purchase_date", "document_number"]
        constraints = [models.CheckConstraint(
            condition=(~models.Q(status__in=(
                PurchaseStatus.SUBMITTED, PurchaseStatus.APPROVED, PurchaseStatus.RETURNED, PurchaseStatus.CANCELLED,
            )) | (
                models.Q(submitted_at__isnull=False, submitted_by__isnull=False, posted_at__isnull=True)
                & ~models.Q(submitted_version="")
            )),
            name="purchase_review_requires_version",
        )]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            previous = Purchase.objects.filter(pk=self.pk).values_list("status", flat=True).first()
            if previous in _LOCKED_PURCHASE_STATUSES:
                raise PostedImmutabilityError("Locked purchases are immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.pk is not None and Purchase.objects.filter(pk=self.pk, status__in=_RETAINED_PURCHASE_STATUSES).exists():
            raise PostedImmutabilityError("Locked purchases cannot be deleted")
        return super().delete(*args, **kwargs)


class PurchaseEvidenceKind(models.TextChoices):
    INVOICE = "INVOICE", "Supplier invoice"
    WAREHOUSE_RECEIPT = "WAREHOUSE_RECEIPT", "Warehouse receipt"


class PurchaseWorkflowHistoryQuerySet(models.QuerySet):
    def bulk_create(self, objs, *args, **kwargs):
        raise PostedImmutabilityError("Create purchase workflow records through the domain service")

    def update(self, **kwargs):
        raise PostedImmutabilityError("Purchase workflow history is immutable")

    def delete(self):
        raise PostedImmutabilityError("Purchase workflow history cannot be deleted")


class PurchaseWorkflowHistory(models.Model):
    objects = PurchaseWorkflowHistoryQuerySet.as_manager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PostedImmutabilityError("Purchase workflow history is immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PostedImmutabilityError("Purchase workflow history cannot be deleted")


class PurchaseReviewAssignment(PurchaseWorkflowHistory):
    purchase = models.ForeignKey(Purchase, on_delete=models.PROTECT, related_name="review_assignments")
    version = models.CharField(max_length=64)
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    assigned_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    assigned_at = models.DateTimeField(auto_now_add=True)
    reason = models.CharField(max_length=500)

    class Meta:
        ordering = ["-id"]
        indexes = [models.Index(fields=["purchase", "version", "-id"], name="purchase_review_latest")]


class PurchaseReviewReturn(PurchaseWorkflowHistory):
    assignment = models.OneToOneField(PurchaseReviewAssignment, on_delete=models.PROTECT, related_name="returned_review")
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    submitted_at = models.DateTimeField()
    returned_at = models.DateTimeField(auto_now_add=True)
    reason = models.CharField(max_length=500)
    submitted_snapshot = models.JSONField()


class PurchaseEvidence(PurchaseWorkflowHistory):
    purchase = models.ForeignKey(Purchase, on_delete=models.PROTECT, related_name="evidence_files")
    version = models.CharField(max_length=64)
    kind = models.CharField(max_length=17, choices=PurchaseEvidenceKind.choices)
    filename = models.CharField(max_length=180)
    size_bytes = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    uploaded_at = models.DateTimeField(auto_now_add=True)
    content = models.BinaryField(editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["purchase", "version", "kind", "sha256"], name="purchase_evidence_unique_file"),
            models.CheckConstraint(condition=models.Q(kind__in=PurchaseEvidenceKind.values),
                                   name="purchase_evidence_known_kind"),
            models.CheckConstraint(condition=models.Q(size_bytes__range=(1, MAX_EVIDENCE_BYTES)),
                                   name="purchase_evidence_bounded_file"),
        ]


class PurchaseCommercialApproval(PurchaseWorkflowHistory):
    purchase = models.ForeignKey(Purchase, on_delete=models.PROTECT, related_name="commercial_approvals")
    version = models.CharField(max_length=64)
    invoice = models.ForeignKey(PurchaseEvidence, on_delete=models.PROTECT, related_name="commercial_approvals")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    approved_at = models.DateTimeField(auto_now_add=True)
    submitted_snapshot = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["purchase", "version"], name="one_approval_per_purchase_version"),
        ]


class PurchaseApprovalRevocation(PurchaseWorkflowHistory):
    approval = models.OneToOneField(PurchaseCommercialApproval, on_delete=models.PROTECT, related_name="revocation")
    revoked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    revoked_at = models.DateTimeField(auto_now_add=True)
    reason = models.CharField(max_length=500)


class PurchaseFinancialPosting(PurchaseWorkflowHistory):
    approval = models.OneToOneField(PurchaseCommercialApproval, on_delete=models.PROTECT, related_name="posting")
    journal_entry = models.OneToOneField("accounting.JournalEntry", on_delete=models.PROTECT, related_name="+")
    posted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")


class PurchaseCancellation(PurchaseWorkflowHistory):
    approval = models.OneToOneField(PurchaseCommercialApproval, on_delete=models.PROTECT, related_name="cancellation")
    cancelled_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    cancelled_at = models.DateTimeField(auto_now_add=True)
    reason = models.CharField(max_length=500)


class PurchaseLine(models.Model):
    purchase = models.ForeignKey(Purchase, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey("products.Product", on_delete=models.PROTECT, related_name="purchase_lines")
    quantity = models.IntegerField()
    unit_price = models.DecimalField(max_digits=20, decimal_places=4)
    line_total = models.DecimalField(max_digits=20, decimal_places=2)
    discount_allocated = models.DecimalField(max_digits=20, decimal_places=2, default=Decimal("0.00"))
    net_total = models.DecimalField(max_digits=20, decimal_places=2)
    measured_weight_kg = models.DecimalField(max_digits=20, decimal_places=4, null=True, blank=True)
    freight_allocated = models.DecimalField(max_digits=20, decimal_places=2, default=Decimal("0.00"))

    objects = PurchaseLineQuerySet.as_manager()

    class Meta:
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(condition=models.Q(quantity__gt=0), name="purchase_line_qty_gt0"),
            models.CheckConstraint(condition=models.Q(unit_price__gte=0), name="purchase_line_price_gte0"),
            models.CheckConstraint(condition=models.Q(line_total__gte=0), name="purchase_line_total_gte0"),
            models.CheckConstraint(condition=models.Q(discount_allocated__gte=0), name="purchase_line_discount_gte0"),
            models.CheckConstraint(condition=models.Q(net_total__gte=0), name="purchase_line_net_gte0"),
            models.CheckConstraint(condition=models.Q(measured_weight_kg__isnull=True) | models.Q(measured_weight_kg__gt=0), name="purchase_line_weight_kg_gt0"),
            models.CheckConstraint(condition=models.Q(freight_allocated__gte=0), name="purchase_line_freight_allocated_gte0"),
        ]

    def save(self, *args, **kwargs):
        parents = models.Q(pk=self.purchase_id)
        if self.pk is not None:
            parents |= models.Q(lines__pk=self.pk)
        if Purchase.objects.filter(parents, status__in=_LOCKED_PURCHASE_STATUSES).exists():
            raise PostedImmutabilityError("Locked purchase lines are immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.pk and PurchaseLine.objects.filter(pk=self.pk, purchase__status__in=_LOCKED_PURCHASE_STATUSES).exists():
            raise PostedImmutabilityError("Locked purchase lines cannot be deleted")
        return super().delete(*args, **kwargs)


class PurchaseReturnStatus(models.TextChoices):
    POSTED = "POSTED", "Posted"
    REVERSED = "REVERSED", "Reversed"


class PurchaseReturnQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if self.filter(status=PurchaseReturnStatus.POSTED).exists() or "status" in kwargs:
            raise PostedImmutabilityError("Posted purchase returns are immutable")
        return super().update(**kwargs)

    def delete(self):
        if self.filter(status=PurchaseReturnStatus.POSTED).exists():
            raise PostedImmutabilityError("Posted purchase returns cannot be deleted")
        return super().delete()


class PurchaseReturn(models.Model):
    """Financial document for one immutable inventory purchase return.

    InventoryReturn remains the stock truth. This document adds the supplier
    claim/payable effect: Dr 2110 / Cr warehouse inventory at original cost.
    """

    document_number = models.CharField(max_length=30, unique=True)
    purchase = models.ForeignKey(Purchase, on_delete=models.PROTECT, related_name="purchase_returns")
    inventory_return = models.OneToOneField("inventory.InventoryReturn", null=True, blank=True, on_delete=models.PROTECT, related_name="purchase_financial_return")
    transit_lot = models.ForeignKey("goods_in_transit.GoodsInTransitLot", null=True, blank=True, on_delete=models.PROTECT, related_name="purchase_returns")
    supplier = models.ForeignKey("parties.Party", on_delete=models.PROTECT, related_name="purchase_returns")
    warehouse = models.ForeignKey("warehouses.Warehouse", on_delete=models.PROTECT, related_name="purchase_returns")
    currency = models.ForeignKey("currencies.Currency", on_delete=models.PROTECT, related_name="purchase_returns")
    return_date = models.DateField()
    quantity = models.IntegerField()
    amount = models.DecimalField(max_digits=20, decimal_places=2)
    journal_entry = models.OneToOneField("accounting.JournalEntry", on_delete=models.PROTECT, related_name="purchase_return_document")
    status = models.CharField(max_length=10, choices=PurchaseReturnStatus.choices, default=PurchaseReturnStatus.POSTED)
    reason = models.CharField(max_length=500)
    idempotency_key = models.CharField(max_length=128, unique=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="purchase_returns_created")
    posted_at = models.DateTimeField(auto_now_add=True)

    objects = PurchaseReturnQuerySet.as_manager()

    class Meta:
        ordering = ["return_date", "document_number"]
        constraints = [
            models.CheckConstraint(condition=models.Q(quantity__gt=0), name="purchase_return_qty_gt0"),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="purchase_return_amount_gt0"),
        ]

    def save(self, *args, **kwargs):
        allow_reversal = kwargs.pop("allow_reversal", False)
        if self.pk is not None:
            current = type(self).objects.filter(pk=self.pk).values_list("status", flat=True).first()
            if current == PurchaseReturnStatus.POSTED:
                if not (
                    allow_reversal
                    and self.status == PurchaseReturnStatus.REVERSED
                    and kwargs.get("update_fields") is not None
                    and set(kwargs["update_fields"]) == {"status"}
                ):
                    raise PostedImmutabilityError("Posted purchase returns are immutable; correct through reversal")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.pk is not None and type(self).objects.filter(pk=self.pk, status=PurchaseReturnStatus.POSTED).exists():
            raise PostedImmutabilityError("Posted purchase returns cannot be deleted")
        return super().delete(*args, **kwargs)


class SupplierRefundStatus(models.TextChoices):
    POSTED = "POSTED", "Posted"
    REVERSED = "REVERSED", "Reversed"


class SupplierRefund(models.Model):
    """Settlement of a supplier claim created by a Purchase Return."""
    document_number = models.CharField(max_length=30, unique=True)
    purchase_return = models.ForeignKey(PurchaseReturn, on_delete=models.PROTECT, related_name="refunds")
    refund_date = models.DateField()
    claim_amount = models.DecimalField(max_digits=20, decimal_places=2)
    refund_amount = models.DecimalField(max_digits=20, decimal_places=2)
    claim_currency = models.ForeignKey("currencies.Currency", on_delete=models.PROTECT, related_name="supplier_refund_claims")
    refund_currency = models.ForeignKey("currencies.Currency", on_delete=models.PROTECT, related_name="supplier_refund_cash")
    agreed_rate = models.DecimalField(max_digits=20, decimal_places=8)
    rate_direction = models.CharField(max_length=80)
    status = models.CharField(max_length=10, choices=SupplierRefundStatus.choices, default=SupplierRefundStatus.POSTED)
    reason = models.CharField(max_length=500)
    idempotency_key = models.CharField(max_length=128, unique=True)
    journal_entry = models.ForeignKey("accounting.JournalEntry", null=True, blank=True, on_delete=models.PROTECT, related_name="supplier_refunds")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="supplier_refunds_created")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["refund_date", "document_number"]
        constraints = [
            models.CheckConstraint(condition=models.Q(claim_amount__gt=0), name="supplier_refund_claim_amount_gt0"),
            models.CheckConstraint(condition=models.Q(refund_amount__gt=0), name="supplier_refund_amount_gt0"),
            models.CheckConstraint(condition=models.Q(agreed_rate__gt=0), name="supplier_refund_rate_gt0"),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PostedImmutabilityError("Supplier refunds are immutable; correct through reversal")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PostedImmutabilityError("Supplier refunds cannot be deleted; correct through reversal")


class CrossCurrencySupplierRefundStatus(models.TextChoices):
    POSTED = "POSTED", "Posted"
    REVERSED = "REVERSED", "Reversed"


class CrossCurrencySupplierRefund(models.Model):
    """Coordinator for a supplier claim settled in a different currency."""
    refund = models.OneToOneField(SupplierRefund, on_delete=models.PROTECT, related_name="cross_currency_refund")
    claim_currency = models.ForeignKey("currencies.Currency", on_delete=models.PROTECT, related_name="cross_supplier_refunds_as_claim")
    claim_amount = models.DecimalField(max_digits=20, decimal_places=2)
    refund_currency = models.ForeignKey("currencies.Currency", on_delete=models.PROTECT, related_name="cross_supplier_refunds_as_cash")
    refund_amount = models.DecimalField(max_digits=20, decimal_places=2)
    agreed_rate = models.DecimalField(max_digits=20, decimal_places=8)
    rate_direction = models.CharField(max_length=80)
    claim_journal = models.OneToOneField("accounting.JournalEntry", on_delete=models.PROTECT, related_name="cross_currency_supplier_refund_claim")
    cash_journal = models.OneToOneField("accounting.JournalEntry", on_delete=models.PROTECT, related_name="cross_currency_supplier_refund_cash")
    status = models.CharField(max_length=10, choices=CrossCurrencySupplierRefundStatus.choices, default=CrossCurrencySupplierRefundStatus.POSTED)
    idempotency_key = models.CharField(max_length=128, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(condition=models.Q(claim_amount__gt=0), name="cross_supplier_refund_claim_gt0"),
            models.CheckConstraint(condition=models.Q(refund_amount__gt=0), name="cross_supplier_refund_amount_gt0"),
            models.CheckConstraint(condition=models.Q(agreed_rate__gt=0), name="cross_supplier_refund_rate_gt0"),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PostedImmutabilityError("Cross-currency supplier refunds are immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PostedImmutabilityError("Cross-currency supplier refunds cannot be deleted")


class SupplierRefundReversal(models.Model):
    refund = models.OneToOneField(SupplierRefund, on_delete=models.PROTECT, related_name="reversal")
    journal_entry = models.OneToOneField("accounting.JournalEntry", on_delete=models.PROTECT, related_name="supplier_refund_reversal")
    cross_currency = models.OneToOneField(CrossCurrencySupplierRefund, null=True, blank=True, on_delete=models.PROTECT, related_name="reversal")
    reason = models.CharField(max_length=500)
    idempotency_key = models.CharField(max_length=128, unique=True)
    reversed_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="supplier_refund_reversals_created")

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PostedImmutabilityError("Supplier refund reversals are immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PostedImmutabilityError("Supplier refund reversals cannot be deleted")


class PurchaseReturnReversal(models.Model):
    purchase_return = models.OneToOneField(PurchaseReturn, on_delete=models.PROTECT, related_name="reversal")
    journal_entry = models.OneToOneField("accounting.JournalEntry", on_delete=models.PROTECT, related_name="purchase_return_reversal")
    stock_movement = models.OneToOneField("inventory.StockMovement", null=True, blank=True, on_delete=models.PROTECT, related_name="purchase_return_reversal")
    reason = models.CharField(max_length=500)
    idempotency_key = models.CharField(max_length=128, unique=True)
    reversed_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="purchase_return_reversals_created")

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PostedImmutabilityError("Purchase return reversals are immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PostedImmutabilityError("Purchase return reversals cannot be deleted")



class LandedCostStatus(models.TextChoices):
    DRAFT = "DRAFT", "Draft"
    POSTED = "POSTED", "Posted"


class LandedCostAllocationMethod(models.TextChoices):
    DIRECT = "DIRECT", "Direct to purchase line"
    WEIGHT = "WEIGHT", "Measured-weight allocation"


class LandedCostDocumentQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if self.filter(status=LandedCostStatus.POSTED).exists() or "status" in kwargs:
            raise PostedImmutabilityError("Posted landed-cost documents are immutable")
        return super().update(**kwargs)

    def delete(self):
        if self.filter(status=LandedCostStatus.POSTED).exists():
            raise PostedImmutabilityError("Posted landed-cost documents cannot be deleted")
        return super().delete()


class LandedCostAllocationQuerySet(models.QuerySet):
    def _contains_posted_parent(self):
        return self.filter(cost_document__status=LandedCostStatus.POSTED).exists()

    def update(self, **kwargs):
        target = kwargs.get("cost_document_id", kwargs.get("cost_document"))
        target_id = getattr(target, "pk", target)
        if self._contains_posted_parent() or (
            target_id is not None
            and LandedCostDocument.objects.filter(
                pk=target_id, status=LandedCostStatus.POSTED
            ).exists()
        ):
            raise PostedImmutabilityError("Allocations of posted landed costs are immutable")
        return super().update(**kwargs)

    def delete(self):
        if self._contains_posted_parent():
            raise PostedImmutabilityError("Allocations of posted landed costs cannot be deleted")
        return super().delete()


class LandedCostDocument(models.Model):
    """Immutable later direct-cost source; valuation effects are separate adjustments.

    Amount/rate fields preserve the cost document's own historical transaction
    context. They must never overwrite the source Purchase or its posted journal.
    """

    document_number = models.CharField(max_length=30, unique=True)
    payee = models.ForeignKey(
        "parties.Party", on_delete=models.PROTECT, related_name="landed_cost_documents"
    )
    cost_date = models.DateField()
    currency = models.ForeignKey(
        "currencies.Currency", on_delete=models.PROTECT, related_name="landed_cost_documents"
    )
    amount = models.DecimalField(max_digits=20, decimal_places=2)
    exchange_rate = models.DecimalField(max_digits=20, decimal_places=4)
    rate_date = models.DateField()
    afn_amount = models.DecimalField(max_digits=20, decimal_places=2)
    category = models.CharField(max_length=40)
    description = models.CharField(max_length=500, blank=True, default="")
    status = models.CharField(max_length=10, choices=LandedCostStatus.choices, default=LandedCostStatus.DRAFT)
    journal_entry = models.ForeignKey(
        "accounting.JournalEntry", null=True, blank=True, on_delete=models.PROTECT,
        related_name="landed_cost_documents",
    )
    idempotency_key = models.CharField(max_length=128, unique=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="landed_cost_documents_created",
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = LandedCostDocumentQuerySet.as_manager()

    class Meta:
        ordering = ["cost_date", "document_number"]
        constraints = [
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="landed_cost_amount_gt0"),
            models.CheckConstraint(condition=models.Q(exchange_rate__gt=0), name="landed_cost_rate_gt0"),
            models.CheckConstraint(condition=models.Q(afn_amount__gt=0), name="landed_cost_afn_gt0"),
            models.CheckConstraint(condition=~models.Q(document_number=""), name="landed_cost_doc_nonblank"),
            models.CheckConstraint(condition=~models.Q(category=""), name="landed_cost_category_nonblank"),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            current = type(self).objects.filter(pk=self.pk).values_list("status", flat=True).first()
            if current == LandedCostStatus.POSTED:
                raise PostedImmutabilityError(
                    "Posted landed-cost documents are immutable; correct through traceable adjustment/reversal"
                )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.pk is not None and type(self).objects.filter(pk=self.pk, status=LandedCostStatus.POSTED).exists():
            raise PostedImmutabilityError("Posted landed-cost documents cannot be deleted")
        return super().delete(*args, **kwargs)


class LandedCostAllocation(models.Model):
    """Immutable allocation snapshot for one source purchase line."""

    cost_document = models.ForeignKey(
        LandedCostDocument, on_delete=models.PROTECT, related_name="allocations"
    )
    purchase_line = models.ForeignKey(
        PurchaseLine, on_delete=models.PROTECT, related_name="landed_cost_allocations"
    )
    method = models.CharField(max_length=10, choices=LandedCostAllocationMethod.choices)
    amount = models.DecimalField(max_digits=20, decimal_places=2)
    afn_amount = models.DecimalField(max_digits=20, decimal_places=2)
    measured_weight_kg = models.DecimalField(max_digits=20, decimal_places=4, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = LandedCostAllocationQuerySet.as_manager()

    class Meta:
        ordering = ["cost_document_id", "id"]
        constraints = [
            models.UniqueConstraint(fields=["cost_document", "purchase_line"], name="uniq_lc_doc_purchase_line"),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="landed_cost_alloc_amount_gt0"),
            models.CheckConstraint(condition=models.Q(afn_amount__gt=0), name="landed_cost_alloc_afn_gt0"),
            models.CheckConstraint(
                condition=models.Q(measured_weight_kg__isnull=True) | models.Q(measured_weight_kg__gt=0),
                name="landed_cost_alloc_weight_gt0",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            original_document_id = type(self).objects.filter(pk=self.pk).values_list(
                "cost_document_id", flat=True
            ).first()
            if original_document_id and LandedCostDocument.objects.filter(
                pk=original_document_id, status=LandedCostStatus.POSTED
            ).exists():
                raise PostedImmutabilityError("Allocations of posted landed-cost documents are immutable")
        if self.cost_document_id and LandedCostDocument.objects.filter(
            pk=self.cost_document_id, status=LandedCostStatus.POSTED
        ).exists():
            raise PostedImmutabilityError("Cannot add or move allocations into a posted landed-cost document")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.pk is not None and type(self).objects.filter(
            pk=self.pk, cost_document__status=LandedCostStatus.POSTED
        ).exists():
            raise PostedImmutabilityError("Allocations of posted landed-cost documents cannot be deleted")
        return super().delete(*args, **kwargs)


class LandedCostValuationAdjustmentQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise PostedImmutabilityError("Landed-cost valuation adjustments are immutable")

    def bulk_update(self, objs, fields, batch_size=None):
        raise PostedImmutabilityError("Landed-cost valuation adjustments are immutable")

    def bulk_create(self, objs, **kwargs):
        raise PostedImmutabilityError("Create valuation adjustments only through the posting service")

    def delete(self):
        raise PostedImmutabilityError("Landed-cost valuation adjustments cannot be deleted")


class LandedCostValuationAdjustment(models.Model):
    """Immutable posted reallocation of a late landed cost to its final destination.

    The source invoice journal capitalizes the complete cost first. These
    linked journals then reclassify the amount to COGS, another warehouse,
    supplier-return claim, or returned inventory without rewriting history.
    """
    cost_document = models.ForeignKey(
        LandedCostDocument, on_delete=models.PROTECT,
        related_name="valuation_adjustments",
    )
    source_reference = models.CharField(max_length=200)
    adjustment_type = models.CharField(max_length=40)
    movement = models.ForeignKey(
        "inventory.StockMovement", null=True, blank=True,
        on_delete=models.PROTECT, related_name="landed_cost_valuation_adjustments",
    )
    amount_afn = models.DecimalField(max_digits=20, decimal_places=2)
    journal_entry = models.OneToOneField(
        "accounting.JournalEntry", on_delete=models.PROTECT,
        related_name="landed_cost_valuation_adjustment",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = LandedCostValuationAdjustmentQuerySet.as_manager()

    class Meta:
        ordering = ["cost_document_id", "id"]
        constraints = [
            models.CheckConstraint(condition=models.Q(amount_afn__gt=0), name="landed_cost_adjustment_afn_gt0"),
            models.UniqueConstraint(
                fields=["cost_document", "source_reference", "adjustment_type"],
                name="uniq_lc_valuation_adjustment_ref",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PostedImmutabilityError("Landed-cost valuation adjustments are immutable")
        if self.cost_document_id and self.cost_document.status != LandedCostStatus.POSTED:
            raise PostedImmutabilityError("Valuation adjustments require a posted landed-cost document")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PostedImmutabilityError("Landed-cost valuation adjustments cannot be deleted")


class ImmutableLandedCostReversalQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise PostedImmutabilityError("Landed-cost reversals are immutable")

    def bulk_update(self, objs, fields, batch_size=None):
        raise PostedImmutabilityError("Landed-cost reversals are immutable")

    def bulk_create(self, objs, **kwargs):
        raise PostedImmutabilityError("Create landed-cost reversals through the reversal service")

    def delete(self):
        raise PostedImmutabilityError("Landed-cost reversals cannot be deleted")


class LandedCostReversal(models.Model):
    """Compensating reversal of a posted landed-cost source and its valuation journals.

    Original source/adjustment journals remain immutable and POSTED. The
    reversal has its own date, reason and compensating journals.
    """

    cost_document = models.OneToOneField(
        LandedCostDocument, on_delete=models.PROTECT, related_name="reversal",
    )
    reversal_date = models.DateField()
    reason = models.CharField(max_length=500)
    journal_entry = models.OneToOneField(
        "accounting.JournalEntry", on_delete=models.PROTECT,
        related_name="landed_cost_source_reversal",
    )
    idempotency_key = models.CharField(max_length=128, unique=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="landed_cost_reversals_created",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = ImmutableLandedCostReversalQuerySet.as_manager()

    class Meta:
        ordering = ["reversal_date", "id"]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PostedImmutabilityError("Landed-cost reversals are immutable")
        if self.cost_document_id is None or self.journal_entry_id is None:
            raise PostedImmutabilityError("A landed-cost reversal requires a source and compensating journal")
        if self.cost_document.status != LandedCostStatus.POSTED:
            raise PostedImmutabilityError("Only a posted landed-cost source can be reversed")
        if (
            self.journal_entry.status != "POSTED"
            or self.journal_entry.source_type != "LANDED_COST_REVERSAL"
            or self.journal_entry.source_id != self.cost_document.document_number
        ):
            raise PostedImmutabilityError("Reversal must reference its posted compensating source journal")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PostedImmutabilityError("Landed-cost reversals cannot be deleted")


class LandedCostReversalAdjustment(models.Model):
    """Immutable link from an original valuation adjustment to its compensation."""

    reversal = models.ForeignKey(
        LandedCostReversal, on_delete=models.PROTECT,
        related_name="adjustment_reversals",
    )
    original_adjustment = models.OneToOneField(
        LandedCostValuationAdjustment, on_delete=models.PROTECT,
        related_name="reversal_record",
    )
    journal_entry = models.OneToOneField(
        "accounting.JournalEntry", on_delete=models.PROTECT,
        related_name="landed_cost_adjustment_reversal",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = ImmutableLandedCostReversalQuerySet.as_manager()

    class Meta:
        ordering = ["id"]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PostedImmutabilityError("Landed-cost adjustment reversals are immutable")
        if self.reversal_id is None or self.original_adjustment_id is None or self.journal_entry_id is None:
            raise PostedImmutabilityError("A valuation reversal requires all source links and its compensating journal")
        reversal = self.reversal
        original = self.original_adjustment
        journal = self.journal_entry
        expected_source = f"{reversal.cost_document.document_number}:ADJ:{original.pk}"
        if original.cost_document_id != reversal.cost_document_id:
            raise PostedImmutabilityError("A valuation reversal must belong to the same landed-cost source")
        if (
            journal.status != "POSTED"
            or journal.source_type != "LANDED_COST_REVERSAL_ADJUSTMENT"
            or journal.source_id != expected_source
        ):
            raise PostedImmutabilityError("Valuation reversal must reference its posted compensating journal")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PostedImmutabilityError("Landed-cost adjustment reversals cannot be deleted")
