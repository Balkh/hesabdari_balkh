from django.conf import settings
from django.db import models


class NumberSequence(models.Model):
    """Backend-owned sequence state for document numbers."""
    document_type = models.CharField(max_length=12)
    jalali_year = models.PositiveIntegerField()
    next_value = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["document_type", "jalali_year"], name="document_sequence_type_year",
            ),
        ]

    def __str__(self):
        return f"{self.document_type}-{self.jalali_year}"


class DraftFormKind(models.TextChoices):
    PURCHASE = "PURCHASE", "Purchase"
    SALE = "SALE", "Sale"


class DraftForm(models.Model):
    """Persisted preparation fields for one commercial draft."""
    kind = models.CharField(max_length=8, choices=DraftFormKind.choices)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    form = models.JSONField(default=dict)
    revision = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    purchase = models.OneToOneField("purchases.Purchase", on_delete=models.SET_NULL, null=True, blank=True)
    sale = models.OneToOneField("sales.Sale", on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["kind", "created_by", "-updated_at"], name="draft_form_owner_updated")]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind__in=DraftFormKind.values),
                name="draft_form_kind_valid",
            ),
            models.CheckConstraint(
                condition=(
                    (models.Q(purchase__isnull=True) | models.Q(kind=DraftFormKind.PURCHASE, completed_at__isnull=False))
                    & (models.Q(sale__isnull=True) | models.Q(kind=DraftFormKind.SALE, completed_at__isnull=False))
                ),
                name="draft_form_complete_link_matches",
            ),
        ]

    @property
    def draft_id(self):
        return self.purchase_id if self.kind == DraftFormKind.PURCHASE else self.sale_id
