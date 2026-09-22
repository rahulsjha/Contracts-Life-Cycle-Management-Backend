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
    """Comprehensive review contract with all risk details.

    The key-data half of `analysis` (parties, summary, dates, values,
    jurisdiction, constraints) is published twice on purpose, because the three
    review-client copies in this workspace read it from two different places
    (which of them is deployed is not visible from here, so both paths are fed):

    * `ReviewDetailClient` resolves each panel as `analysis.X -> X -> metadata.X`
      (the "nested -> root -> meta" chain), so either placement reaches it;
    * the older detail screens start from `const analysis = item?.analysis || {}`
      and never look at the root, so they need the nested copy;
    * `app/review/page.tsx::normalizeReviewMetadata` reads `analysis.parties` /
      `analysis.values` with a `metadata.*` fallback and no root fallback at all,
      so the party/amount list filters need the nested copy or `metadata`.

    `analysis` is therefore emitted as the *key-data subset* of the stored blob,
    never the blob itself: `clauses`, `obligations`, `insights`, `suggestions`
    and `review_text` are already on the payload at the root and re-sending them
    nested would roughly double it. `extracted_text` and `embedding` are never
    serialised anywhere - they are the reason `list` defers columns at all.
    """
    contract_id = serializers.SerializerMethodField()
    analysis = serializers.SerializerMethodField()
    analysis_summary = serializers.SerializerMethodField()
    high_risk_clauses = serializers.SerializerMethodField()
    medium_risk_clauses = serializers.SerializerMethodField()
    suggestions = serializers.SerializerMethodField()
    insights = serializers.SerializerMethodField()
    obligations = serializers.SerializerMethodField()
    parties = serializers.SerializerMethodField()
    summary = serializers.SerializerMethodField()
    dates = serializers.SerializerMethodField()
    values = serializers.SerializerMethodField()
    jurisdiction = serializers.SerializerMethodField()
    constraints = serializers.SerializerMethodField()
    metadata = serializers.SerializerMethodField()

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
            'analysis',
            'analysis_summary',
            'high_risk_clauses',
            'medium_risk_clauses',
            'suggestions',
            'insights',
            'obligations',
            'parties',
            'summary',
            'dates',
            'values',
            'jurisdiction',
            'constraints',
            'metadata',
            'review_text',
            'review_notes',
            'reviewer_id',
            'created_at',
            'updated_at',
            'reviewed_at',
        ]

    # ------------------------------------------------------------------
    # Reading `analysis`
    #
    # Every getter below goes through `_analysis`, which is the one place that
    # copes with what the column can actually hold. `analysis` is
    # `JSONField(default=dict)`, but rows exist with `{}`, rows exist without a
    # given key, and a non-Postgres backend (or an older driver) can hand the
    # document back as a JSON *string*. None of that may raise: a review detail
    # page that 500s is worse than one with an empty panel.
    #
    # `_analysis` reads the already-loaded attribute, so it costs no query. The
    # detail path never defers columns - see `ReviewContractViewSet.LIST_FIELDS`,
    # where deferring is applied to `list` alone precisely because this
    # serializer reads `analysis` and `review_text`.
    # ------------------------------------------------------------------

    @staticmethod
    def _analysis(obj) -> dict:
        """`obj.analysis` as a dict - `{}` for null, blank, string-junk or scalars."""
        raw = getattr(obj, 'analysis', None)
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (ValueError, TypeError):
                return {}
        return raw if isinstance(raw, dict) else {}

    @staticmethod
    def _as_list(value) -> list:
        return value if isinstance(value, list) else []

    @staticmethod
    def _text(value) -> str:
        """A trimmed string for anything the analyzer may have put in a text slot."""
        if value is None or isinstance(value, bool):
            return ''
        if isinstance(value, dict):
            for key in ('name', 'value', 'text', 'label'):
                inner = value.get(key)
                if isinstance(inner, (str, int, float)) and str(inner).strip():
                    return str(inner).strip()
            return ''
        if isinstance(value, list):
            return ''
        return str(value).strip()

    def get_contract_id(self, obj):
        return str(obj.contract_id) if obj.contract_id else None

    def get_analysis_summary(self, obj):
        """Extract and format risk scores"""
        analysis = self._analysis(obj)
        summary = analysis.get('analysis_summary')
        summary = summary if isinstance(summary, dict) else {}
        return {
            'risk_score': summary.get('risk_score', 0),
            'risk_level': summary.get('risk_level', 'UNKNOWN'),
            'clauses_count': summary.get('clauses_count', 0),
            'obligations_count': summary.get('obligations_count', 0),
            'constraints_count': summary.get('constraints_count', 0),
        }

    def get_high_risk_clauses(self, obj):
        """Get all high-risk clauses"""
        analysis = self._analysis(obj)
        clauses = self._as_list(analysis.get('clauses'))
        high_risk = [c for c in clauses if isinstance(c, dict) and c.get('risk') == 'high']
        return high_risk[:10]  # Limit to top 10

    def get_medium_risk_clauses(self, obj):
        """Get all medium-risk clauses"""
        analysis = self._analysis(obj)
        clauses = self._as_list(analysis.get('clauses'))
        medium_risk = [c for c in clauses if isinstance(c, dict) and c.get('risk') == 'medium']
        return medium_risk[:10]  # Limit to top 10

    def get_suggestions(self, obj):
        """Get professional suggestions for review decision"""
        analysis = self._analysis(obj)
        base_suggestions = analysis.get('suggestions', [])

        # Add AI-generated review suggestions based on risk level
        summary = analysis.get('analysis_summary')
        summary = summary if isinstance(summary, dict) else {}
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
        return self._as_list(self._analysis(obj).get('insights'))

    def get_obligations(self, obj):
        """Get all obligations from the contract"""
        return self._as_list(self._analysis(obj).get('obligations'))

    # ------------------------------------------------------------------
    # Key data
    #
    # The shapes below are the ones the review clients destructure, not the
    # ones the analyzer happens to emit; where the two disagree the difference
    # is reconciled here, because the client is a fixed contract:
    #
    #   parties      [{name, role?}]           `partyName()` reads `name`
    #   dates        [{label, value, type}]    `toLabelValue()` / `dateValue()`
    #   values       [{label, amount, currency}] `formatMoney()` reads `amount`
    #   constraints  [{text, type?}]
    #   summary      str
    #   jurisdiction str
    #
    # Two stored variants force real adaptation rather than pass-through:
    #   * older rows keep `dates` as an object keyed by type
    #     (`{"effective_date": "2026-02-01", ...}`). The clients run every
    #     collection through `asArray()`, which turns an object into `[]` - so
    #     those rows would render an empty Dates panel even once the field
    #     exists. It is expanded here the same way `normalize_analysis_shape`
    #     expands it at write time.
    #   * no stored analysis has ever carried `metadata`, `contract_metadata`
    #     or `extracted_data`, so the clients' `meta` fallback can only fire if
    #     this serializer derives it. `get_metadata` projects the flat aliases
    #     they look for out of the collections above.
    # ------------------------------------------------------------------

    def get_summary(self, obj):
        """The plain-language summary of the contract, or ''."""
        return self._text(self._analysis(obj).get('summary'))

    def get_jurisdiction(self, obj):
        """Governing law / jurisdiction as stored, or ''.

        NB this is a full sentence for most rows ("This Agreement shall be
        governed by ... courts of Bengaluru, Karnataka, India"), because
        `normalize_analysis_shape` back-fills it from a governing-law clause
        snippet. The clients render it in a chip that expects a short label.
        Trimming it here would mean inventing a place name the analysis does
        not state, so it is passed through whole.
        """
        return self._text(self._analysis(obj).get('jurisdiction'))

    def get_parties(self, obj):
        return self._parties(self._analysis(obj))

    def get_dates(self, obj):
        return self._dates(self._analysis(obj))

    def get_values(self, obj):
        return self._values(self._analysis(obj))

    def get_constraints(self, obj):
        return self._constraints(self._analysis(obj))

    def get_metadata(self, obj):
        return self._metadata(self._analysis(obj))

    def get_analysis(self, obj):
        """The key-data subset of the stored analysis, under the key the older
        review screens read (`item.analysis`). See the class docstring for why
        this is a subset and not the stored document."""
        analysis = self._analysis(obj)
        return {
            'summary': self._text(analysis.get('summary')),
            'parties': self._parties(analysis),
            'dates': self._dates(analysis),
            'values': self._values(analysis),
            'jurisdiction': self._text(analysis.get('jurisdiction')),
            'constraints': self._constraints(analysis),
            # `analysis_summary` is nested as well as root because the older
            # detail screens read it as `item.analysis.analysis_summary` and
            # would otherwise score every document UNKNOWN.
            #
            # `metadata` is NOT nested: it exists only as a fallback for
            # consumers that find the collections empty, and the one consumer
            # that reads it through `analysis` (`normalizeReviewMetadata`) falls
            # through to the root copy. A second copy would be 421 dead bytes.
            'analysis_summary': self.get_analysis_summary(obj),
        }

    @classmethod
    def _parties(cls, analysis: dict) -> list:
        """`[{name, role?}]`. Bare strings are accepted; unnamed parties dropped."""
        out = []
        for party in cls._as_list(analysis.get('parties')):
            if isinstance(party, dict):
                name = cls._text(party.get('name') or party.get('party') or party.get('value'))
                role = cls._text(party.get('role') or party.get('type'))
            elif isinstance(party, str):
                name, role = party.strip(), ''
            else:
                # A number or a nested list is not a party name; dropping it
                # beats rendering "42" in the Parties panel.
                continue
            if not name:
                continue
            row = {'name': name}
            if role:
                row['role'] = role
            out.append(row)
        return out

    @classmethod
    def _dates(cls, analysis: dict) -> list:
        """`[{label, value, type}]`, expanding the keyed-object variant."""
        raw = analysis.get('dates')
        if isinstance(raw, dict):
            items = [
                {'type': key, 'label': str(key).replace('_', ' ').title(), 'value': value}
                for key, value in raw.items()
                if value
            ]
        else:
            items = cls._as_list(raw)

        out = []
        for date in items:
            if isinstance(date, dict):
                value = cls._text(date.get('value') or date.get('date') or date.get('text'))
                label = cls._text(date.get('label') or date.get('name')) or 'Date'
                kind = cls._text(date.get('type') or date.get('kind')).lower()
            else:
                value, label, kind = cls._text(date), 'Date', ''
            if not value:
                continue
            out.append({'label': label, 'value': value, 'type': kind})
        return out

    @classmethod
    def _values(cls, analysis: dict) -> list:
        """`[{label, amount, currency}]`. `amount` keeps its stored type: the
        clients stringify it themselves and a numeric 137500 must not become
        '137500.0'."""
        out = []
        for value in cls._as_list(analysis.get('values')):
            if isinstance(value, dict):
                amount = value.get('amount')
                if amount is None:
                    amount = value.get('value')
                if amount is None:
                    amount = value.get('text')
                label = cls._text(value.get('label') or value.get('name')) or 'Value'
                currency = cls._text(value.get('currency')).upper()
            else:
                amount, label, currency = value, 'Value', ''
            if amount is None or isinstance(amount, (dict, list, bool)):
                continue
            if isinstance(amount, str):
                amount = amount.strip()
                if not amount:
                    continue
            out.append({'label': label, 'amount': amount, 'currency': currency})
        return out

    @classmethod
    def _constraints(cls, analysis: dict) -> list:
        """`[{text, type?}]`. Bare strings are accepted; empty entries dropped."""
        out = []
        for constraint in cls._as_list(analysis.get('constraints')):
            if isinstance(constraint, dict):
                text = cls._text(constraint.get('text') or constraint.get('value') or constraint.get('label'))
                kind = cls._text(constraint.get('type') or constraint.get('kind'))
            elif isinstance(constraint, str):
                text, kind = constraint.strip(), ''
            else:
                continue
            if not text:
                continue
            row = {'text': text}
            if kind:
                row['type'] = kind
            out.append(row)
        return out

    @classmethod
    def _metadata(cls, analysis: dict) -> dict:
        """The flat aliases the clients fall back to when a collection is empty.

        Derived, never stored: no row in the table carries a `metadata` or
        `contract_metadata` sub-document. Keys are omitted rather than set to
        null so that a consumer can test presence. `contract_type` is
        deliberately absent - the model's column defaults to the literal
        'unknown', and `detectedContractType` would render that string in place
        of its own heuristic.
        """
        parties = cls._parties(analysis)
        dates = cls._dates(analysis)
        values = cls._values(analysis)

        meta = {}
        if len(parties) > 0:
            meta['party_a_name'] = parties[0]['name']
        if len(parties) > 1:
            meta['party_b_name'] = parties[1]['name']

        for date in dates:
            kind = date['type']
            if 'effective' in kind:
                meta.setdefault('effective_date', date['value'])
            elif 'start' in kind:
                meta.setdefault('start_date', date['value'])
            elif 'expir' in kind:
                meta.setdefault('expiration_date', date['value'])
            elif 'end' in kind:
                meta.setdefault('end_date', date['value'])

        if values:
            meta['contract_value'] = values[0]['amount']
            if values[0]['currency']:
                meta['currency'] = values[0]['currency']

        jurisdiction = cls._text(analysis.get('jurisdiction'))
        if jurisdiction:
            meta['governing_law'] = jurisdiction

        return meta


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
