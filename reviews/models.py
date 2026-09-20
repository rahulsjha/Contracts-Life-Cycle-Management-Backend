import uuid
from django.db import models


class ClauseLibraryItem(models.Model):
    """Tenant-scoped clause library for the Review feature.

    This is separate from `contracts.Clause` to avoid polluting the drafting clause catalog.
    Embeddings are cached for faster match scoring.
    """

    RISK_CHOICES = [
        ('low', 'Low'),
        ('medium', 'Medium'),
        ('high', 'High'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant_id = models.UUIDField(db_index=True)
    key = models.CharField(max_length=200)
    category = models.CharField(max_length=120, db_index=True)
    title = models.CharField(max_length=255)
    content = models.TextField()
    default_risk = models.CharField(max_length=10, choices=RISK_CHOICES, default='medium')
    embedding = models.JSONField(default=list, blank=True)
    created_by = models.UUIDField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'review_clause_library'
        unique_together = [('tenant_id', 'key')]
        indexes = [
            models.Index(fields=['tenant_id', 'category']),
        ]

    def __str__(self):
        return f"{self.category}: {self.title}"


class ReviewContract(models.Model):
    STATUS_CHOICES = [
        ('uploaded', 'Uploaded'),
        ('processing', 'Processing'),
        ('ready', 'Ready'),
        ('failed', 'Failed'),
    ]

    REVIEW_STATUS_CHOICES = [
        ('pending_review', 'Pending Review'),
        ('accepted', 'Accepted'),
        ('rejected', 'Rejected'),
        ('flags_raised', 'Flags Raised'),
    ]

    CONTRACT_TYPE_CHOICES = [
        ('nda', 'Non-Disclosure Agreement'),
        ('service_agreement', 'Service Agreement'),
        ('employment', 'Employment Agreement'),
        ('purchase', 'Purchase Agreement'),
        ('license', 'License Agreement'),
        ('lease', 'Lease Agreement'),
        ('partnership', 'Partnership Agreement'),
        ('loan', 'Loan Agreement'),
        ('vendor', 'Vendor Agreement'),
        ('unknown', 'Unknown'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    tenant_id = models.UUIDField(db_index=True)
    created_by = models.UUIDField(db_index=True)

    # Optional link back to the drafted contract this review was uploaded for.
    # Nullable because reviews are independently uploaded files: historically
    # there was no link at all, and there is no data to derive one from, so every
    # pre-existing row stays NULL. SET_NULL keeps the review (and its comment
    # thread) alive if the contract is later deleted.
    contract = models.ForeignKey(
        'contracts.Contract',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reviews',
    )

    title = models.CharField(max_length=255, blank=True, default='')
    original_filename = models.CharField(max_length=255)
    file_type = models.CharField(max_length=24, blank=True, default='')
    size_bytes = models.IntegerField(default=0)

    r2_key = models.CharField(max_length=1024, db_index=True)

    status = models.CharField(max_length=32, choices=STATUS_CHOICES, default='uploaded')
    review_status = models.CharField(max_length=32, choices=REVIEW_STATUS_CHOICES, default='pending_review', db_index=True)
    contract_type = models.CharField(max_length=50, choices=CONTRACT_TYPE_CHOICES, default='unknown', db_index=True)
    error_message = models.TextField(blank=True, default='')

    extracted_text = models.TextField(blank=True, default='')
    embedding = models.JSONField(null=True, blank=True)  # list[float]

    analysis = models.JSONField(default=dict, blank=True)
    review_text = models.TextField(blank=True, default='')
    review_notes = models.TextField(blank=True, default='')  # Reviewer's notes
    reviewer_id = models.UUIDField(null=True, blank=True)  # Person who reviewed/accepted/rejected

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'review_contracts'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.title or self.original_filename} ({self.id})"


class ReviewComment(models.Model):
    """A reviewer comment on a `ReviewContract`, optionally anchored to document text.

    Unlike `ReviewContract.review_notes` (which is overwritten wholesale by the
    accept/reject/flag-issues actions), comments are durable, individually
    addressable rows.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    review_contract = models.ForeignKey(
        ReviewContract,
        on_delete=models.CASCADE,
        related_name='comments',
    )

    # Denormalised from the parent review so the row can never be read
    # cross-tenant even if queried outside the nested route.
    tenant_id = models.UUIDField(db_index=True)

    author_id = models.UUIDField(db_index=True)
    # Display name resolved server-side at creation time. Stored so that list
    # reads do not need an extra user lookup per row and keep working when the
    # user table is unavailable (see authentication.jwt_auth).
    author_name = models.CharField(max_length=255, blank=True, default='')

    body = models.TextField()
    # Verbatim document text this comment is anchored to. Blank for general comments.
    anchor_text = models.TextField(blank=True, default='')
    resolved = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'review_comments'
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['review_contract', 'created_at']),
        ]

    def __str__(self):
        return f"Comment {self.id} on {self.review_contract_id}"
