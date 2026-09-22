import json

from rest_framework import serializers
from .models import ReviewContract, ReviewComment


class RiskScoreSummarySerializer(serializers.Serializer):
    """Risk score and analysis summary"""
    risk_score = serializers.IntegerField(help_text="Overall risk score 0-100")
    risk_level = serializers.CharField(help_text="LOW, MEDIUM, or HIGH")
    clauses_count = serializers.IntegerField(help_text="Number of clauses analyzed")
    obligations_count = serializers.IntegerField(help_text="Number of obligations")
    constraints_count = serializers.IntegerField(help_text="Number of constraints")


class ReviewSuggestionSerializer(serializers.Serializer):
    """Review suggestion for acceptance/rejection"""
    title = serializers.CharField()
    text = serializers.CharField()
    type = serializers.CharField(help_text="'accept', 'review', or 'reject'")
    priority = serializers.CharField(help_text="'high', 'medium', or 'low'")


class ClauseRiskSerializer(serializers.Serializer):
    """Individual clause with risk assessment"""
    title = serializers.CharField()
    text = serializers.CharField()
    risk = serializers.CharField(help_text="low, medium, high")
    reason = serializers.CharField(required=False, allow_blank=True)


class ReviewContractListSerializer(serializers.ModelSerializer):
    """Lightweight list view of review contracts"""
    analysis_summary = serializers.SerializerMethodField()
    # The optional link back to a drafted contract. `null` for every review that
    # was not uploaded in the context of one (which is every pre-existing row).
    contract_id = serializers.SerializerMethodField()

    class Meta:
        model = ReviewContract
        fields = [
            'id',
            'title',
            'original_filename',
            'contract_id',
            'contract_type',
            'file_type',
            'size_bytes',
            'status',
            'review_status',
            'analysis_summary',
            'created_at',
            'updated_at',
            'reviewed_at',
        ]

    def get_contract_id(self, obj):
        return str(obj.contract_id) if obj.contract_id else None

    def get_analysis_summary(self, obj):
        summary = self._summary_for(obj)
        if summary:
            return {
                'risk_score': summary.get('risk_score'),
                'risk_level': summary.get('risk_level'),
                'clauses_count': summary.get('clauses_count'),
            }
        return None

    @staticmethod
    def _summary_for(obj) -> dict:
        """The `analysis_summary` sub-document, without loading `analysis`.

        `ReviewContractViewSet.get_queryset` annotates `_analysis_summary` on the
        list action so the database returns just this fragment and leaves the
        (potentially multi-kB) `analysis` blob where it is. The annotation is
        absent on every other path - `update`/`partial_update` re-serialise the
        instance `get_object()` returned - so fall back to the loaded field then.

        `hasattr`, not truthiness: an annotated NULL (no `analysis_summary` key)
        is a real answer and must not send us back to `obj.analysis`, which on a
        deferred instance would cost an extra query per row.
        """
        if hasattr(obj, '_analysis_summary'):
            summary = obj._analysis_summary
        else:
            summary = (obj.analysis or {}).get('analysis_summary', {})

        # Postgres hands the fragment back already decoded; some backends
        # (and older drivers) return it as a JSON string.
        if isinstance(summary, str):
            try:
                summary = json.loads(summary)
            except (ValueError, TypeError):
                return {}

        return summary if isinstance(summary, dict) else {}


class ReviewContractDetailSerializer(serializers.ModelSerializer):
    """Comprehensive review contract with all risk details"""
    contract_id = serializers.SerializerMethodField()
    analysis_summary = serializers.SerializerMethodField()
    high_risk_clauses = serializers.SerializerMethodField()
    medium_risk_clauses = serializers.SerializerMethodField()
    suggestions = serializers.SerializerMethodField()
    insights = serializers.SerializerMethodField()
    obligations = serializers.SerializerMethodField()

    class Meta:
        model = ReviewContract
        fields = [
            'id',
            'title',
            'original_filename',
            'contract_id',
            'contract_type',
            'file_type',
            'size_bytes',
            'r2_key',
            'status',
            'review_status',
            'error_message',
            'analysis_summary',
            'high_risk_clauses',
            'medium_risk_clauses',
            'suggestions',
            'insights',
            'obligations',
            'review_text',
            'review_notes',
            'reviewer_id',
            'created_at',
            'updated_at',
            'reviewed_at',
        ]

    def get_contract_id(self, obj):
        return str(obj.contract_id) if obj.contract_id else None

    def get_analysis_summary(self, obj):
        """Extract and format risk scores"""
        analysis = obj.analysis or {}
        summary = analysis.get('analysis_summary', {})
        return {
            'risk_score': summary.get('risk_score', 0),
            'risk_level': summary.get('risk_level', 'UNKNOWN'),
            'clauses_count': summary.get('clauses_count', 0),
            'obligations_count': summary.get('obligations_count', 0),
            'constraints_count': summary.get('constraints_count', 0),
        }

    def get_high_risk_clauses(self, obj):
        """Get all high-risk clauses"""
        analysis = obj.analysis or {}
        clauses = analysis.get('clauses', [])
        high_risk = [c for c in clauses if isinstance(c, dict) and c.get('risk') == 'high']
        return high_risk[:10]  # Limit to top 10

    def get_medium_risk_clauses(self, obj):
        """Get all medium-risk clauses"""
        analysis = obj.analysis or {}
        clauses = analysis.get('clauses', [])
        medium_risk = [c for c in clauses if isinstance(c, dict) and c.get('risk') == 'medium']
        return medium_risk[:10]  # Limit to top 10

    def get_suggestions(self, obj):
        """Get professional suggestions for review decision"""
        analysis = obj.analysis or {}
        base_suggestions = analysis.get('suggestions', [])
        
        # Add AI-generated review suggestions based on risk level
        summary = analysis.get('analysis_summary', {})
        risk_score = summary.get('risk_score', 0)
        risk_level = summary.get('risk_level', 'UNKNOWN')
        
        suggestions = list(base_suggestions) if isinstance(base_suggestions, list) else []
        
        # Add decision suggestions
        if risk_level == 'HIGH':
            suggestions.append({
                'type': 'reject',
                'priority': 'high',
                'title': 'High Risk Assessment',
                'text': f'This contract has a high risk score ({risk_score}/100). Consider requesting significant modifications before acceptance.'
            })
        elif risk_level == 'MEDIUM':
            suggestions.append({
                'type': 'review',
                'priority': 'medium',
                'title': 'Medium Risk - Review Required',
                'text': f'This contract has a medium risk score ({risk_score}/100). Key clauses should be reviewed with legal counsel.'
            })
        else:
            suggestions.append({
                'type': 'accept',
                'priority': 'low',
                'title': 'Low Risk Profile',
                'text': f'This contract has a low risk score ({risk_score}/100) and appears to be suitable for acceptance.'
            })
        
        return suggestions

    def get_insights(self, obj):
        """Get important insights from analysis"""
        analysis = obj.analysis or {}
        return analysis.get('insights', [])

    def get_obligations(self, obj):
        """Get all obligations from the contract"""
        analysis = obj.analysis or {}
        return analysis.get('obligations', [])


class ReviewContractCreateSerializer(serializers.Serializer):
    title = serializers.CharField(required=False, allow_blank=True)
    analyze = serializers.BooleanField(required=False, default=True)
    # Optional link to the contract this review was uploaded for. Both spellings
    # are accepted so the frontend can send whichever it already has to hand.
    # The id is only validated for shape here; tenant ownership is enforced in
    # ReviewContractViewSet.create, which is the layer that knows the tenant.
    contract = serializers.UUIDField(required=False, allow_null=True)
    contract_id = serializers.UUIDField(required=False, allow_null=True)

    def to_internal_value(self, data):
        # Uploads are multipart, which renders an omitted optional id as the empty
        # string. Drop those so they are treated as "not supplied" rather than
        # failing UUID validation.
        try:
            data = data.dict() if hasattr(data, 'dict') else dict(data)
        except Exception:
            return super().to_internal_value(data)

        for key in ('contract', 'contract_id'):
            if key in data and (data[key] is None or str(data[key]).strip() == ''):
                data.pop(key)
        return super().to_internal_value(data)

    def validated_contract_ref(self):
        """The supplied contract id under either spelling, or None."""
        return self.validated_data.get('contract') or self.validated_data.get('contract_id')


class ReviewAcceptanceSerializer(serializers.Serializer):
    """Accept a reviewed contract"""
    notes = serializers.CharField(required=False, allow_blank=True, help_text="Optional reviewer notes")


class ReviewRejectionSerializer(serializers.Serializer):
    """Reject a reviewed contract"""
    notes = serializers.CharField(required=True, help_text="Reason for rejection")
    suggested_changes = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="List of suggested changes"
    )


def resolve_author_display_name(user_id, fallback_email: str = '') -> str:
    """Resolve a human-readable display name for a user id.

    Order: full name -> email local-part -> 'Reviewer'. Never returns a bare UUID.
    Mirrors `contracts.inhouse_esign_views._owner_display_name`, but falls back to
    the email local-part rather than the full address.
    """
    email = (fallback_email or '').strip()
    try:
        from authentication.models import User

        row = User.objects.filter(user_id=user_id).values('first_name', 'last_name', 'email').first()
        if row:
            full = f"{(row.get('first_name') or '').strip()} {(row.get('last_name') or '').strip()}".strip()
            if full:
                return full[:255]
            email = (row.get('email') or '').strip() or email
    except Exception:
        # User table unavailable (see authentication.jwt_auth) - fall through.
        pass

    if email:
        local_part = email.split('@')[0].strip()
        if local_part:
            return local_part[:255]

    return 'Reviewer'


class ReviewCommentSerializer(serializers.ModelSerializer):
    """Read shape for a review comment (matches the frontend contract exactly)."""

    author_name = serializers.SerializerMethodField()

    class Meta:
        model = ReviewComment
        fields = [
            'id',
            'review_contract',
            'author_id',
            'author_name',
            'body',
            'anchor_text',
            'resolved',
            'created_at',
            'updated_at',
        ]
        read_only_fields = [
            'id',
            'review_contract',
            'author_id',
            'author_name',
            'created_at',
            'updated_at',
        ]

    def get_author_name(self, obj):
        name = (obj.author_name or '').strip()
        if name:
            return name
        return resolve_author_display_name(obj.author_id)


class ReviewCommentCreateSerializer(serializers.Serializer):
    """Create a comment on a review contract"""
    body = serializers.CharField(required=True, allow_blank=False, help_text="Comment text")
    anchor_text = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        # DRF trims whitespace by default; the anchor must stay byte-for-byte
        # identical to the document selection the frontend highlights.
        trim_whitespace=False,
        help_text="Verbatim document text this comment is anchored to",
    )


class ReviewCommentUpdateSerializer(serializers.Serializer):
    """Partially update a comment (resolve / edit body)"""
    body = serializers.CharField(required=False, allow_blank=False, help_text="Updated comment text")
    resolved = serializers.BooleanField(required=False, help_text="Mark the comment resolved/unresolved")
