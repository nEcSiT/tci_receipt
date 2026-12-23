from decimal import Decimal
from django.db import models
from django.core.exceptions import ValidationError
from django.conf import settings
from django.utils import timezone
from apps.core.models import UUIDBaseModel, TimeStampedModel
from apps.core.services.id_generator import IdGenerator
from apps.members.models import Member, TemporaryContributor


class PaymentTransactionStatus(models.TextChoices):
    PENDING = "PENDING", "Pending"
    SUCCESSFUL = "SUCCESSFUL", "Successful"
    FAILED = "FAILED", "Failed"
    CANCELLED = "CANCELLED", "Cancelled"
    DUPLICATE = "DUPLICATE", "Duplicate"


class PaymentMode(models.TextChoices):
    CASH = "CASH", "Cash"
    MOBILE_MONEY = "MOBILE_MONEY", "Mobile Money"
    CHEQUE = "CHEQUE", "Cheque"
    BANK_TRANSACTION = "BANK_TRANSACTION", "Bank Transaction"
    OTHER = "OTHER", "Other"


class EntryMethod(models.TextChoices):
    AUTOMATIC = "AUTOMATIC", "Automatic"
    MANUAL = "MANUAL", "Manual"


class ContributionStatus(models.TextChoices):
    CONFIRMED = "CONFIRMED", "Confirmed"
    PENDING = "PENDING", "Pending"
    CANCELLED = "CANCELLED", "Cancelled"
    FLAGGED = "FLAGGED", "Flagged for Review"


class ContributionBatchStatus(models.TextChoices):
    PENDING = "PENDING", "Pending Confirmation"
    PROCESSING = "PROCESSING", "Processing"
    COMPLETED = "COMPLETED", "Completed"
    FAILED = "FAILED", "Failed"


class ContributionType(UUIDBaseModel):
    """
    Church contribution categories (Tithe, Thanksgiving, Higher Life Partners, etc.)
    Table: contribution_types
    """
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "contribution_types"
        verbose_name = "Contribution Type"
        verbose_name_plural = "Contribution Types"
        ordering = ["name"]

    @classmethod
    def get_recording_categories(cls):
        """
        Returns active contribution types for recording forms with 'Other' positioned strictly last,
        preserving the established order of all other categories without altering identifiers or names.
        """
        active_types = list(cls.objects.filter(is_active=True).order_by("name"))
        other = [t for t in active_types if t.name.strip().lower() == "other"]
        non_other = [t for t in active_types if t.name.strip().lower() != "other"]
        return non_other + other

    def __str__(self):
        return self.name


class PaymentTransaction(UUIDBaseModel):
    """
    Inbound gateway payment record.
    Table: payment_transactions
    """
    provider = models.CharField(max_length=50)  # MTN_MOMO, PAYSTACK, etc.
    provider_reference = models.CharField(max_length=200, db_index=True)
    transaction_phone = models.CharField(max_length=30, db_index=True)
    provider_name = models.CharField(max_length=200, null=True, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3, default="GHS")
    status = models.CharField(
        max_length=30,
        choices=PaymentTransactionStatus.choices,
        default=PaymentTransactionStatus.PENDING,
        db_index=True
    )
    failure_code = models.CharField(max_length=100, null=True, blank=True)
    failure_reason = models.TextField(null=True, blank=True)
    provider_data = models.JSONField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "payment_transactions"
        verbose_name = "Payment Transaction"
        verbose_name_plural = "Payment Transactions"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.provider} [{self.provider_reference}] {self.amount} {self.currency} ({self.status})"


class ContributionQuerySet(models.QuerySet):
    """QuerySet that protects financial records from bulk physical deletion."""

    def delete(self):
        raise ValidationError("Financial contribution records cannot be physically deleted to preserve financial audit trail.")


class Contribution(UUIDBaseModel):
    """
    Core contribution ledger record.
    Table: contributions
    """
    contribution_number = models.CharField(max_length=50, unique=True, db_index=True)
    member = models.ForeignKey(
        Member,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="contributions"
    )
    temporary_contributor = models.ForeignKey(
        TemporaryContributor,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="contributions"
    )
    payment_transaction = models.ForeignKey(
        PaymentTransaction,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="contributions"
    )
    contribution_type = models.ForeignKey(
        ContributionType,
        on_delete=models.PROTECT,
        related_name="contributions"
    )
    custom_type_description = models.TextField(null=True, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3, default="GHS")
    payment_mode = models.CharField(max_length=40, choices=PaymentMode.choices)
    entry_method = models.CharField(max_length=20, choices=EntryMethod.choices)
    reference_number = models.CharField(max_length=200, null=True, blank=True, db_index=True)
    contribution_date = models.DateField(default=timezone.localdate, db_index=True)
    status = models.CharField(
        max_length=30,
        choices=ContributionStatus.choices,
        default=ContributionStatus.CONFIRMED,
        db_index=True
    )
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contributions_recorded"
    )

    objects = ContributionQuerySet.as_manager()

    class Meta:
        db_table = "contributions"
        verbose_name = "Contribution"
        verbose_name_plural = "Contributions"
        ordering = ["-contribution_date", "-created_at"]
        constraints = [
            # Exactly one contributor identity: member XOR temporary_contributor
            models.CheckConstraint(
                condition=(
                    (models.Q(member__isnull=False) & models.Q(temporary_contributor__isnull=True)) |
                    (models.Q(member__isnull=True) & models.Q(temporary_contributor__isnull=False))
                ),
                name="contribution_contributor_xor"
            ),
            # Automatic contribution requires a payment transaction
            models.CheckConstraint(
                condition=(
                    models.Q(entry_method=EntryMethod.MANUAL) |
                    models.Q(payment_transaction__isnull=False)
                ),
                name="automatic_contribution_requires_transaction"
            ),
            # Duplicate protection rule: Provider Reference Number + Contribution Type for automatic giving
            models.UniqueConstraint(
                fields=["reference_number", "contribution_type"],
                condition=models.Q(entry_method=EntryMethod.AUTOMATIC, reference_number__isnull=False),
                name="unique_auto_contribution_ref_and_type",
            ),
        ]

    def clean(self):
        # Enforce XOR contributor
        has_member = self.member_id is not None
        has_temp = self.temporary_contributor_id is not None
        if not (has_member ^ has_temp):
            raise ValidationError("A contribution must reference exactly one contributor identity (member OR temporary contributor).")

        # Automatic requires payment transaction
        if self.entry_method == EntryMethod.AUTOMATIC and not self.payment_transaction_id:
            raise ValidationError("Automatic contributions require an associated payment transaction.")

        # Amount must be strictly positive
        if self.amount is not None and self.amount <= Decimal("0.00"):
            raise ValidationError("Contribution amount must be greater than zero.")

        # When contribution type is "Other", custom_type_description is required
        if self.contribution_type_id:
            try:
                c_type = self.contribution_type
            except Exception:
                c_type = None

            if c_type and c_type.name.strip().lower() == "other":
                if not self.custom_type_description or not self.custom_type_description.strip():
                    raise ValidationError("Description is required when contribution type is 'Other'.")
            elif c_type:
                self.custom_type_description = None

    @property
    def welfare_coverage_display(self) -> str:
        """
        Returns human-readable summary of welfare covered months, e.g.:
        'Jan – Dec 2026' or 'Jan, Feb, Mar 2026'.
        """
        coverages = sorted(
            self.welfare_coverages.all(),
            key=lambda c: (c.year, c.month),
        )
        if not coverages:
            return ""

        by_year = {}
        for c in coverages:
            by_year.setdefault(c.year, []).append(c.month)

        month_names = {
            1: "Jan", 2: "Feb", 3: "Mar", 4: "Apr",
            5: "May", 6: "Jun", 7: "Jul", 8: "Aug",
            9: "Sep", 10: "Oct", 11: "Nov", 12: "Dec",
        }

        parts = []
        for yr, months in sorted(by_year.items()):
            months_sorted = sorted(set(months))
            if len(months_sorted) == 12:
                parts.append(f"Whole Year {yr} (Jan – Dec)")
            else:
                m_str = ", ".join(month_names[m] for m in months_sorted)
                parts.append(f"{m_str} {yr}")
        return "; ".join(parts)

    def save(self, *args, **kwargs):
        if not self.contribution_number:
            self.contribution_number = IdGenerator.generate_contribution_number()
        if not self.contribution_date:
            self.contribution_date = timezone.localdate()
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Financial contribution records cannot be physically deleted to preserve financial audit trail.")

    def __str__(self):
        contributor = self.member.full_name if self.member else str(self.temporary_contributor)
        return f"{self.contribution_number} - {contributor}: {self.amount} {self.currency}"


class WelfareCoverage(UUIDBaseModel):
    """
    Explicit monthly coverage records for Welfare contributions.
    Table: welfare_coverages
    """
    MONTH_CHOICES = [
        (1, "January"),
        (2, "February"),
        (3, "March"),
        (4, "April"),
        (5, "May"),
        (6, "June"),
        (7, "July"),
        (8, "August"),
        (9, "September"),
        (10, "October"),
        (11, "November"),
        (12, "December"),
    ]

    contribution = models.ForeignKey(
        Contribution,
        on_delete=models.CASCADE,
        related_name="welfare_coverages"
    )
    year = models.IntegerField(db_index=True)
    month = models.PositiveSmallIntegerField(choices=MONTH_CHOICES, db_index=True)

    class Meta:
        db_table = "welfare_coverages"
        verbose_name = "Welfare Coverage"
        verbose_name_plural = "Welfare Coverages"
        ordering = ["year", "month"]
        constraints = [
            models.UniqueConstraint(
                fields=["contribution", "year", "month"],
                name="unique_contribution_welfare_coverage"
            ),
            models.CheckConstraint(
                condition=models.Q(month__gte=1) & models.Q(month__lte=12),
                name="valid_welfare_month_range"
            ),
        ]

    def __str__(self):
        return f"{self.get_month_display()} {self.year} ({self.contribution.contribution_number})"


class ContributionBatch(UUIDBaseModel):
    """
    Persistent batch record binding a bulk contribution submission to a validated preview
    and enforcing database-level concurrency protection and duplicate prevention.
    Table: contribution_batches
    """
    submission_token = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
        help_text="Database-enforced unique submission identifier.",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="bulk_contribution_batches",
        help_text="The authorized staff user who created the preview.",
    )
    status = models.CharField(
        max_length=20,
        choices=ContributionBatchStatus.choices,
        default=ContributionBatchStatus.PENDING,
        db_index=True,
    )
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    row_count = models.PositiveIntegerField(default=0)
    preview_data = models.JSONField(
        default=list,
        help_text="Snapshot of validated rows approved during preview.",
    )
    result_summary = models.JSONField(
        default=dict,
        blank=True,
        help_text="Summary of executed contributions and receipts for idempotent replay.",
    )
    error_message = models.TextField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "contribution_batches"
        verbose_name = "Contribution Batch"
        verbose_name_plural = "Contribution Batches"
        ordering = ["-created_at"]

    def __str__(self):
        return f"Contribution Batch [{self.submission_token[:8]}] - {self.status} ({self.row_count} rows, GHS {self.total_amount})"
