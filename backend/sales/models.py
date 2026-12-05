from decimal import Decimal

from django.conf import settings
from django.db import models

from accounting.models import PostedImmutabilityError


class SalesChannel(models.TextChoices):
    WHOLESALE = "WHOLESALE", "Wholesale"
    RETAIL = "RETAIL", "Retail"


class PaymentMode(models.TextChoices):
    CASH = "CASH", "Cash"
    CREDIT = "CREDIT", "Credit"


class SaleType(models.TextChoices):
    AVAILABLE = "AVAILABLE", "Available"
    FUTURE = "FUTURE", "Future"


class SaleStatus(models.TextChoices):
    DRAFT = "DRAFT", "Draft"
    SUBMITTED = "SUBMITTED", "Submitted for review"
    APPROVED = "APPROVED", "Commercially approved"
    RETURNED = "RETURNED", "Returned for correction"
    FINALIZED = "FINALIZED", "Finalized"


EDITABLE_SALE_STATUSES = (SaleStatus.DRAFT, SaleStatus.RETURNED)
_SALE_LOCKED_STATES = (SaleStatus.SUBMITTED, SaleStatus.APPROVED, SaleStatus.FINALIZED)
_REVIEW_TRANSITIONS = {
    SaleStatus.SUBMITTED: (SaleStatus.APPROVED, SaleStatus.RETURNED),
    SaleStatus.APPROVED: (SaleStatus.RETURNED,),
}


class SaleQuerySet(models.QuerySet):
    def _transition_review_version(self, *, pk, version, expected_status, new_status):
        if new_status not in _REVIEW_TRANSITIONS.get(expected_status, ()):
            raise PostedImmutabilityError("This sale transition is outside the review workflow")
        locked_version = self.filter(pk=pk, status=expected_status, submitted_version=version)
        return super(SaleQuerySet, locked_version).update(status=new_status)

    def _post_approved_version(self, *, pk, version, journal_id, finalized_at):
        approved = self.filter(
            pk=pk, status=SaleStatus.APPROVED, submitted_version=version,
            journal_entry__isnull=True, finalized_at__isnull=True,
        )
        return super(SaleQuerySet, approved).update(
            status=SaleStatus.FINALIZED, finalized_at=finalized_at, journal_entry_id=journal_id,
        )

    def update(self, **kwargs):
        if "status" in kwargs or self.filter(status__in=_SALE_LOCKED_STATES).exists():
            raise PostedImmutabilityError("Sale workflow state and locked sales require the domain service")
        return super().update(**kwargs)

    def delete(self):
        if self.filter(status__in=_SALE_LOCKED_STATES).exists():
            raise PostedImmutabilityError("A locked sale cannot be deleted")
        return super().delete()


class SaleLineQuerySet(models.QuerySet):
    def bulk_create(self, objs, *args, **kwargs):
        objs = list(objs)
        parents = models.Q(pk__in={obj.sale_id for obj in objs}) | models.Q(lines__pk__in={obj.pk for obj in objs})
        if Sale.objects.filter(parents, status__in=_SALE_LOCKED_STATES).exists():
            raise PostedImmutabilityError("Lines cannot be added to a locked sale")
        return super().bulk_create(objs, *args, **kwargs)

    def update(self, **kwargs):
        target = kwargs.get("sale_id", kwargs.get("sale"))
        if (self.filter(sale__status__in=_SALE_LOCKED_STATES).exists()
                or (target is not None and Sale.objects.filter(
                    pk=getattr(target, "pk", target), status__in=_SALE_LOCKED_STATES,
                ).exists())):
            raise PostedImmutabilityError("Lines of a locked sale cannot be changed")
        return super().update(**kwargs)

    def delete(self):
        if self.filter(sale__status__in=_SALE_LOCKED_STATES).exists():
            raise PostedImmutabilityError("Lines of a locked sale cannot be deleted")
        return super().delete()


class CheckStatus(models.TextChoices):
    DRAFT = "DRAFT", "Draft"
    FINALIZED = "FINALIZED", "Finalized"


class Sale(models.Model):
    document_number = models.CharField(max_length=30, unique=True)
    customer = models.ForeignKey("parties.Party", on_delete=models.PROTECT, related_name="sales")
    sale_date = models.DateField()
    currency = models.ForeignKey("currencies.Currency", on_delete=models.PROTECT, related_name="sales")
    exchange_rate = models.DecimalField(max_digits=20, decimal_places=4, null=True, blank=True)
    rate_date = models.DateField(null=True, blank=True)
    sale_type = models.CharField(max_length=10, choices=SaleType.choices, default=SaleType.AVAILABLE)
    channel = models.CharField(max_length=10, choices=SalesChannel.choices)
    payment_mode = models.CharField(max_length=8, choices=PaymentMode.choices)
    subtotal = models.DecimalField(max_digits=20, decimal_places=2, default=Decimal("0.00"))
    total_discount = models.DecimalField(max_digits=20, decimal_places=2, default=Decimal("0.00"))
    total = models.DecimalField(max_digits=20, decimal_places=2, default=Decimal("0.00"))
    status = models.CharField(max_length=10, choices=SaleStatus.choices, default=SaleStatus.DRAFT)
    journal_entry = models.ForeignKey("accounting.JournalEntry", null=True, blank=True, on_delete=models.PROTECT, related_name="sales")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="sales_created")
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="sales_submitted")
    submitted_at = models.DateTimeField(null=True, blank=True)
    submitted_version = models.CharField(max_length=64, blank=True, default="")
    finalized_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = SaleQuerySet.as_manager()

    class Meta:
        ordering = ["sale_date", "document_number"]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(status__in=(SaleStatus.SUBMITTED, SaleStatus.APPROVED, SaleStatus.RETURNED)) | (
                    models.Q(submitted_by__isnull=False, submitted_at__isnull=False,
                             journal_entry__isnull=True, finalized_at__isnull=True)
                    & ~models.Q(submitted_version="")
                ),
                name="submitted_sale_requires_review_snapshot",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None and Sale.objects.filter(pk=self.pk, status__in=_SALE_LOCKED_STATES).exists():
            raise PostedImmutabilityError("A locked sale is immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.pk is not None and Sale.objects.filter(pk=self.pk, status__in=_SALE_LOCKED_STATES).exists():
            raise PostedImmutabilityError("A locked sale cannot be deleted")
        return super().delete(*args, **kwargs)


class SaleReviewHistoryQuerySet(models.QuerySet):
    def bulk_create(self, objs, *args, **kwargs):
        raise PostedImmutabilityError("Create sale review history through the domain service")

    def update(self, **kwargs):
        raise PostedImmutabilityError("Sale review history is immutable")

    def delete(self):
        raise PostedImmutabilityError("Sale review history cannot be deleted")


class SaleReviewHistory(models.Model):
    objects = SaleReviewHistoryQuerySet.as_manager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PostedImmutabilityError("Sale review history is immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PostedImmutabilityError("Sale review history cannot be deleted")


class SaleReviewAssignment(SaleReviewHistory):
    sale = models.ForeignKey(Sale, on_delete=models.PROTECT, related_name="review_assignments")
    version = models.CharField(max_length=64)
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="assigned_sale_reviews")
    assigned_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="sale_reviews_assigned")
    assigned_at = models.DateTimeField(auto_now_add=True)
    reason = models.CharField(max_length=500)

    class Meta:
        ordering = ["-id"]
        indexes = [models.Index(fields=["sale", "version", "-id"], name="sale_review_version_latest")]

class SaleReviewReturn(SaleReviewHistory):
    assignment = models.OneToOneField(SaleReviewAssignment, on_delete=models.PROTECT, related_name="returned_review")
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    submitted_at = models.DateTimeField()
    returned_at = models.DateTimeField(auto_now_add=True)
    reason = models.CharField(max_length=500)
    submitted_snapshot = models.JSONField()


class SaleEvidenceKind(models.TextChoices):
    INVOICE = "INVOICE", "Sales invoice"
    SUPPORTING = "SUPPORTING", "Other supporting evidence"


class SaleEvidence(SaleReviewHistory):
    sale = models.ForeignKey(Sale, on_delete=models.PROTECT, related_name="evidence_files")
    version = models.CharField(max_length=64)
    kind = models.CharField(max_length=12, choices=SaleEvidenceKind.choices)
    filename = models.CharField(max_length=180)
    size_bytes = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    uploaded_at = models.DateTimeField(auto_now_add=True)
    content = models.BinaryField(editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["sale", "version", "kind", "sha256"], name="sale_evidence_unique_file"),
        ]


class SaleCommercialApproval(SaleReviewHistory):
    sale = models.ForeignKey(Sale, on_delete=models.PROTECT, related_name="commercial_approvals")
    version = models.CharField(max_length=64)
    invoice = models.ForeignKey(SaleEvidence, on_delete=models.PROTECT, related_name="commercial_approvals")
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    approved_at = models.DateTimeField(auto_now_add=True)
    submitted_snapshot = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["sale", "version"], name="one_commercial_approval_per_sale_version"),
        ]


class SaleApprovalRevocation(SaleReviewHistory):
    approval = models.OneToOneField(SaleCommercialApproval, on_delete=models.PROTECT, related_name="revocation")
    revoked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    revoked_at = models.DateTimeField(auto_now_add=True)
    reason = models.CharField(max_length=500)


class SaleLine(models.Model):
    sale = models.ForeignKey(Sale, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey("products.Product", on_delete=models.PROTECT, related_name="sale_lines")
    unit = models.ForeignKey("uom.UnitOfMeasure", on_delete=models.PROTECT, related_name="sale_lines")
    quantity = models.IntegerField()
    unit_price = models.DecimalField(max_digits=20, decimal_places=4)
    discount = models.DecimalField(max_digits=20, decimal_places=2, default=Decimal("0.00"))
    line_total = models.DecimalField(max_digits=20, decimal_places=2)
    net_total = models.DecimalField(max_digits=20, decimal_places=2)
    transit_lot = models.ForeignKey("goods_in_transit.GoodsInTransitLot", null=True, blank=True, on_delete=models.PROTECT, related_name="sale_lines")

    objects = SaleLineQuerySet.as_manager()

    class Meta:
        ordering = ["id"]
        constraints = [models.CheckConstraint(condition=models.Q(quantity__gt=0), name="sale_line_qty_gt0")]

    def save(self, *args, **kwargs):
        parents = models.Q(pk=self.sale_id)
        if self.pk is not None:
            parents |= models.Q(lines__pk=self.pk)
        if Sale.objects.filter(parents, status__in=_SALE_LOCKED_STATES).exists():
            raise PostedImmutabilityError("Lines of a locked sale are immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.pk and SaleLine.objects.filter(pk=self.pk, sale__status__in=_SALE_LOCKED_STATES).exists():
            raise PostedImmutabilityError("Lines of a locked sale cannot be deleted")
        return super().delete(*args, **kwargs)


class WarehouseCheck(models.Model):
    number = models.CharField(max_length=30, unique=True)
    sale = models.ForeignKey(Sale, on_delete=models.PROTECT, related_name="warehouse_checks")
    sale_line = models.ForeignKey(SaleLine, on_delete=models.PROTECT, related_name="warehouse_checks")
    warehouse = models.ForeignKey("warehouses.Warehouse", on_delete=models.PROTECT, related_name="warehouse_checks")
    quantity = models.IntegerField()
    requires_handover = models.BooleanField(default=False, editable=False)
    status = models.CharField(max_length=10, choices=CheckStatus.choices, default=CheckStatus.DRAFT)
    stock_movement = models.ForeignKey("inventory.StockMovement", null=True, blank=True, on_delete=models.PROTECT, related_name="warehouse_checks")
    cogs_journal = models.ForeignKey("accounting.JournalEntry", null=True, blank=True, on_delete=models.PROTECT, related_name="warehouse_check_cogs")
    finalized_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["number"]
        constraints = [models.CheckConstraint(condition=models.Q(quantity__gt=0), name="warehouse_check_qty_gt0")]

    def save(self, *args, **kwargs):
        if self.pk is not None and WarehouseCheck.objects.filter(pk=self.pk, status=CheckStatus.FINALIZED).exists():
            raise PostedImmutabilityError("Finalized Warehouse Checks are immutable")
        return super().save(*args, **kwargs)


class WarehouseCheckHandover(SaleReviewHistory):
    """Immutable confirmation that the quantity on an issued check was handed over."""

    warehouse_check = models.OneToOneField(WarehouseCheck, on_delete=models.PROTECT, related_name="handover")
    confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    confirmed_at = models.DateTimeField(auto_now_add=True)


class WarehouseCheckReversal(models.Model):
    """Immutable cancellation of a finalized Warehouse Check before delivery.

    This aggregate records the explicit operator decision that the goods were
    not physically delivered. It is distinct from SalesReturn, which records
    goods physically returned after delivery.
    """
    warehouse_check = models.OneToOneField(
        WarehouseCheck, on_delete=models.PROTECT, related_name="reversal"
    )
    reversal_date = models.DateField()
    reason = models.CharField(max_length=500)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="warehouse_check_reversals_created",
    )
    idempotency_key = models.CharField(max_length=128, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["reversal_date", "id"]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PostedImmutabilityError("Warehouse Check reversals are immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PostedImmutabilityError("Warehouse Check reversals cannot be deleted")


class OwnershipEvent(models.Model):
    warehouse_check = models.OneToOneField(WarehouseCheck, on_delete=models.PROTECT, related_name="ownership_event")
    sale_line = models.ForeignKey(SaleLine, on_delete=models.PROTECT, related_name="ownership_events")
    customer = models.ForeignKey("parties.Party", on_delete=models.PROTECT, related_name="ownership_events")
    product = models.ForeignKey("products.Product", on_delete=models.PROTECT, related_name="ownership_events")
    warehouse = models.ForeignKey("warehouses.Warehouse", on_delete=models.PROTECT, related_name="ownership_events")
    quantity = models.IntegerField()
    created_at = models.DateTimeField(auto_now_add=True)


class NegativeCOGSObligation(models.Model):  # exactly one of warehouse_check / sale_allocation (DB constraint below)
    movement = models.OneToOneField("inventory.StockMovement", on_delete=models.PROTECT, related_name="negative_cogs_obligation")
    # Legacy obligations were created by a Warehouse Check; invoice-time
    # obligations link to the SaleLine warehouse allocation instead. Exactly
    # one source is set for new records; legacy rows keep their check link.
    warehouse_check = models.OneToOneField(WarehouseCheck, null=True, blank=True, on_delete=models.PROTECT, related_name="negative_cogs_obligation")
    sale_allocation = models.OneToOneField("SaleLineWarehouseAllocation", null=True, blank=True, on_delete=models.PROTECT, related_name="negative_cogs_obligation")
    product = models.ForeignKey("products.Product", on_delete=models.PROTECT, related_name="negative_cogs_obligations")
    warehouse = models.ForeignKey("warehouses.Warehouse", on_delete=models.PROTECT, related_name="negative_cogs_obligations")
    original_quantity = models.PositiveIntegerField()
    resolved_quantity = models.PositiveIntegerField(default=0)
    temporary_unit_cost_afn = models.DecimalField(max_digits=20, decimal_places=4)
    movement_date = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["movement_date", "id"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(warehouse_check__isnull=True, sale_allocation__isnull=False)
                    | models.Q(warehouse_check__isnull=False, sale_allocation__isnull=True)
                ),
                name="negative_cogs_obligation_exactly_one_source",
            ),
        ]


class COGSAdjustment(models.Model):
    obligation = models.ForeignKey(NegativeCOGSObligation, on_delete=models.PROTECT, related_name="adjustments")
    receipt_movement = models.ForeignKey("inventory.StockMovement", on_delete=models.PROTECT, related_name="cogs_adjustments")
    quantity = models.PositiveIntegerField()
    actual_unit_cost_afn = models.DecimalField(max_digits=20, decimal_places=4)
    temporary_unit_cost_afn = models.DecimalField(max_digits=20, decimal_places=4)
    difference = models.DecimalField(max_digits=20, decimal_places=2)
    journal_entry = models.OneToOneField("accounting.JournalEntry", on_delete=models.PROTECT, related_name="cogs_adjustment")
    created_at = models.DateTimeField(auto_now_add=True)


class NegativeCOGSReceiptAllocationQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise PostedImmutabilityError("Negative-COGS receipt allocations are immutable")

    def bulk_update(self, objs, fields, batch_size=None):
        raise PostedImmutabilityError("Negative-COGS receipt allocations are immutable")

    def bulk_create(self, objs, **kwargs):
        raise PostedImmutabilityError("Create negative-COGS receipt allocations through the receipt service")

    def delete(self):
        raise PostedImmutabilityError("Negative-COGS receipt allocations cannot be deleted")


class NegativeCOGSReceiptAllocation(models.Model):
    """Immutable quantity link between a receipt and the negative-stock obligation it resolves.

    Kept separately from COGSAdjustment because a receipt may exactly match the
    temporary cost and therefore need no financial adjustment journal, while a
    later landed-cost invoice still must trace that consumed quantity.
    """

    obligation = models.ForeignKey(
        NegativeCOGSObligation, on_delete=models.PROTECT,
        related_name="receipt_allocations",
    )
    receipt_movement = models.ForeignKey(
        "inventory.StockMovement", on_delete=models.PROTECT,
        related_name="negative_cogs_receipt_allocations",
    )
    quantity = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    objects = NegativeCOGSReceiptAllocationQuerySet.as_manager()

    class Meta:
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gt=0),
                name="negative_cogs_receipt_alloc_qty_gt0",
            ),
            models.UniqueConstraint(
                fields=["obligation", "receipt_movement"],
                name="uniq_negative_cogs_receipt_alloc",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PostedImmutabilityError("Negative-COGS receipt allocations are immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PostedImmutabilityError("Negative-COGS receipt allocations cannot be deleted")


# Phase 11 models live in a separate module to keep the existing Sales models readable.
from .returns_models import CrossCurrencyRefund, CrossCurrencyRefundStatus, Refund, RefundStatus, SalesReturn, SalesReturnReversal, SalesReturnStatus



_ALLOCATION_COMPLETION_FIELDS = {
    "unit_cost_afn", "inventory_account", "stock_movement", "cogs_journal",
}


class SaleLineWarehouseAllocationQuerySet(models.QuerySet):
    """Close queryset bypasses around allocation immutability.

    The single legitimate queryset write is finalize_sale completing an
    as-yet-unissued allocation intent (stock_movement still NULL) with the
    completion fields. Everything else is rejected.
    """

    def update(self, **kwargs):
        # The sole legitimate queryset write is finalize_sale's atomic
        # completion: all four completion fields together, exactly once.
        # A partial update (e.g. attaching a movement without its COGS
        # journal) could corrupt the stock/journal linkage and is rejected.
        if set(kwargs) != _ALLOCATION_COMPLETION_FIELDS:
            raise PostedImmutabilityError(
                "SaleLine warehouse allocations are immutable; only the "
                "one-time finalized completion may write allocation results"
            )
        if self.filter(stock_movement__isnull=False).exists():
            raise PostedImmutabilityError("A completed SaleLine warehouse allocation cannot be changed")
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        raise PostedImmutabilityError("SaleLine warehouse allocations are immutable")

    def bulk_create(self, objs, **kwargs):
        raise PostedImmutabilityError("Create SaleLine warehouse allocations through the Sales service")

    def delete(self):
        raise PostedImmutabilityError("SaleLine warehouse allocations cannot be deleted")


class SaleLineWarehouseAllocation(models.Model):
    """Immutable warehouse allocation of a finalized ordinary SaleLine.

    Created only by ``finalize_sale``: one row per (line, warehouse) slice,
    linking the stock issue movement and the COGS journal posted at invoice
    finalization. Warehouse Check later releases custody only.
    """

    sale_line = models.ForeignKey(SaleLine, on_delete=models.PROTECT, related_name="warehouse_allocations")
    warehouse = models.ForeignKey("warehouses.Warehouse", on_delete=models.PROTECT, related_name="sale_line_allocations")
    quantity = models.PositiveIntegerField()
    # Allocation intent is recorded at Sale creation; cost/account/movement/
    # journal are completed exactly once by finalize_sale (queryset update,
    # never through save(), so rows stay immutable to normal writes).
    unit_cost_afn = models.DecimalField(max_digits=20, decimal_places=4, default=Decimal("0.0000"))
    inventory_account = models.ForeignKey("accounting.Account", null=True, blank=True, on_delete=models.PROTECT, related_name="sale_line_allocations")
    stock_movement = models.OneToOneField("inventory.StockMovement", null=True, blank=True, on_delete=models.PROTECT, related_name="sale_line_allocation")
    cogs_journal = models.OneToOneField("accounting.JournalEntry", null=True, blank=True, on_delete=models.PROTECT, related_name="sale_line_allocation")
    idempotency_key = models.CharField(max_length=128, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = SaleLineWarehouseAllocationQuerySet.as_manager()

    class Meta:
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(condition=models.Q(quantity__gt=0), name="sale_line_alloc_qty_gt0"),
            models.CheckConstraint(condition=models.Q(unit_cost_afn__gte=0), name="sale_line_alloc_cost_gte0"),
            models.UniqueConstraint(fields=["sale_line", "warehouse"], name="uniq_sale_line_warehouse_alloc"),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PostedImmutabilityError("SaleLine warehouse allocations are immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PostedImmutabilityError("SaleLine warehouse allocations cannot be deleted")


class TransitSaleAllocation(models.Model):
    """Immutable ownership/cost allocation of a finalized SaleLine from Transit."""

    sale_line = models.OneToOneField(SaleLine, on_delete=models.PROTECT, related_name="transit_allocation")
    transit_lot = models.ForeignKey("goods_in_transit.GoodsInTransitLot", on_delete=models.PROTECT, related_name="sale_allocations")
    quantity = models.PositiveIntegerField()
    unit_cost = models.DecimalField(max_digits=20, decimal_places=4)
    cogs_journal = models.OneToOneField("accounting.JournalEntry", on_delete=models.PROTECT, related_name="transit_sale_allocation")
    idempotency_key = models.CharField(max_length=128, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(condition=models.Q(quantity__gt=0), name="transit_sale_alloc_qty_gt0"),
            models.CheckConstraint(condition=models.Q(unit_cost__gte=0), name="transit_sale_alloc_cost_gte0"),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise PostedImmutabilityError("Transit sale allocations are immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PostedImmutabilityError("Transit sale allocations cannot be deleted")
