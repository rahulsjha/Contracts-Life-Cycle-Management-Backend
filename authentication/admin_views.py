from __future__ import annotations

import os

from django.core.cache import cache
from django.db.models import Q
from django.db.models import (
    Count, Sum, Avg, F, ExpressionWrapper, DurationField, CharField, DateField, Value,
)
from django.db.models.functions import Cast, TruncDay, TruncMonth
from django.db.utils import DatabaseError, OperationalError, ProgrammingError
from django.utils import timezone
from datetime import timedelta
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework import status

from .models import User
from .permissions import IsAdminUser, IsSuperAdminUser

from contracts.models import (
    Contract,
    ContractTemplate,
    Clause,
    FirmaSignatureContract,
    FirmaSigner,
    FirmaSigningAuditLog,
    SigningAuditLog,
    WorkflowLog,
)
from approvals.models import ApprovalModel
from audit_logs.models import AuditLogModel
from ai.models import DraftGenerationTask
from calendar_events.models import CalendarEvent
from reviews.models import ReviewContract


def _current_user_payload(user) -> dict:
    user_id = getattr(user, 'user_id', None) or getattr(user, 'pk', None) or ''
    email = getattr(user, 'email', None)
    tenant_id = getattr(user, 'tenant_id', None)
    is_admin = bool(
        getattr(user, 'is_admin', False)
        or getattr(user, 'is_staff', False)
        or getattr(user, 'is_superuser', False)
    )
    return {
        'user_id': str(user_id),
        'email': email,
        'tenant_id': str(tenant_id) if tenant_id is not None else None,
        'is_admin': is_admin,
    }


ADMIN_CACHE_TTL = int(os.getenv('ADMIN_ANALYTICS_CACHE_TTL', '60'))


# ---------------------------------------------------------------------------
# Single-statement aggregate collection
#
# Same shape as `DashboardInsightsView` in dashboard_views.py: every count is
# reduced to a `(bucket, key, count)` triple so that otherwise unrelated
# per-table aggregates can be UNION ALL-ed into one round trip. The helpers are
# defined here rather than imported because the admin payload needs two things
# the dashboard's do not: `Count('pk')` (the `User` primary key is `user_id`,
# not `id`) and a key expression that leaves NULL alone.
# ---------------------------------------------------------------------------

_TEXT = CharField()


def _key_text(expr):
    """Render a grouped key as text, preserving NULL.

    Deliberately *not* `Coalesce(..., '')`: the payload maps a key through
    `str(key or 'unknown')`, and NULL and '' are separate GROUP BY rows today.
    Collapsing them here would merge two rows into one and change a count.
    """
    return Cast(expr, _TEXT)


def _const_key(value: str = ''):
    """A constant key. Django leaves `Value` out of GROUP BY, so the branch is an
    ungrouped aggregate: exactly one row, even when the filter matches nothing."""
    return Value(value, output_field=_TEXT)


def _date_key(trunc_expr):
    """A truncated date rendered 'YYYY-MM-DD'.

    `DATE_TRUNC(...)::date::varchar` is what the old Python-side
    `row['month'].date().isoformat()` produced. The intermediate `::date` is
    required - casting the timestamptz straight to varchar yields
    '2026-04-01 00:00:00'.
    """
    return Cast(Cast(trunc_expr, DateField()), _TEXT)


def _bucket(queryset, bucket: str, key_expr):
    """Shape one aggregate into the common `(bucket, key, count)` triple."""
    return (
        queryset.annotate(bucket=Value(bucket, output_field=_TEXT), key=key_expr)
        .values('bucket', 'key')
        .annotate(count=Count('pk'))
        .values_list('bucket', 'key', 'count')
        .order_by()
    )


def _run_buckets(parts):
    """Execute every `(name, aggregate)` pair in one statement.

    Falls back to running the parts individually - i.e. the old one-query-per
    -number behaviour - if the combined statement cannot run, so a single
    unreadable table degrades that metric alone rather than 500-ing the page.
    """
    queries = [part for _name, part in parts]
    rows = []
    try:
        rows = list(queries[0].union(*queries[1:], all=True))
    except (OperationalError, ProgrammingError, DatabaseError):
        rows = []
        for part in queries:
            try:
                rows.extend(list(part))
            except (OperationalError, ProgrammingError, DatabaseError):
                continue

    out: dict[str, list] = {}
    for bucket, key, count in rows:
        out.setdefault(str(bucket), []).append((key, int(count or 0)))
    return out


def _scalar(buckets, name: str) -> int:
    """The count from an ungrouped bucket (0 if the branch could not run)."""
    rows = buckets.get(name) or []
    return int(rows[0][1]) if rows else 0


def _status_map(buckets, name: str) -> dict:
    """A grouped bucket as `{key: count}`, with the payload's own NULL handling."""
    return {str(key or 'unknown'): int(count) for key, count in (buckets.get(name) or [])}


def _date_map(buckets, name: str) -> dict:
    """A date-bucketed series as `{'YYYY-MM-DD': count}`."""
    return {str(key): int(count) for key, count in (buckets.get(name) or []) if key}


def _cache_get(key: str):
    """Read a memoised dashboard payload, tolerating any cache backend failure.

    These aggregates run against a database in another region (~300ms per round
    trip). They are now collected in a handful of statements rather than dozens,
    but a cold build still costs a couple of seconds, so a short TTL is what
    makes repeat loads effectively free.
    """
    try:
        return cache.get(key)
    except Exception:
        return None


def _cache_put(key: str, value, ttl: int = None) -> None:
    """Store a dashboard payload. Never let a cache failure break the response."""
    try:
        cache.set(key, value, ADMIN_CACHE_TTL if ttl is None else ttl)
    except Exception:
        pass


def _scope_key(request, tenant_id, name: str) -> str:
    """Cache key that never lets one tenant read another tenant's numbers."""
    scope = 'all' if _wants_all_tenants(request) else str(tenant_id)
    return f'admin:{name}:{scope}'


def _cached_response(request, tenant_id, name: str, payload):
    """Store a freshly computed dashboard payload, then return it."""
    _cache_put(_scope_key(request, tenant_id, name), payload)
    return Response(payload, status=status.HTTP_200_OK)


def _is_superadmin(request) -> bool:
    """Whether the caller is a superadmin, resolved from the database.

    The JWT carries is_superadmin as issued at login, which goes stale in both
    directions: a promoted user keeps seeing a non-admin view until they log in
    again, and a demoted user keeps cross-tenant access until their token
    expires (24h). The database is therefore the authority here, cached briefly
    to keep this off the hot path.

    The token claim is only consulted if the lookup itself fails, so a database
    blip degrades to the old behaviour rather than locking admins out.
    """
    user_id = getattr(request.user, 'user_id', None)
    if not user_id:
        return False

    key = f'admin:issuper:{user_id}'
    cached = _cache_get(key)
    if cached is not None:
        return bool(cached)

    try:
        value = User.objects.filter(pk=user_id, is_superuser=True).exists()
    except Exception:
        return bool(
            getattr(request.user, 'is_superadmin', False)
            or getattr(request.user, 'is_superuser', False)
        )
    _cache_put(key, value, 300)
    return value


def _wants_all_tenants(request) -> bool:
    """Whether this request should aggregate across every tenant.

    Superadmins default to the cross-tenant view: because each user gets their
    own tenant_id, a superadmin's own tenant nearly always holds a single user
    and no templates, which renders as an empty dashboard. An explicit
    all_tenants=0 still scopes back to their own tenant.
    """
    if not _is_superadmin(request):
        return False
    raw = (request.query_params.get('all_tenants') or '').strip().lower()
    if raw in {'0', 'false', 'no', 'off'}:
        return False
    return True


def _tenant_filters(request, tenant_id, field: str = 'tenant_id') -> dict:
    """Filter kwargs scoping a queryset to the caller's tenant.

    Superadmins may pass ?all_tenants=1 to aggregate across every tenant, which
    matches the behaviour AdminUsersView/Promote/Demote already offer. For any
    other caller the own-tenant filter is always enforced, so this cannot widen
    access for a non-superadmin.

    `field` names the lookup path so related models can scope through their
    contract (e.g. 'contract__tenant_id').
    """
    if _wants_all_tenants(request):
        return {}
    return {field: tenant_id}


class AdminMeView(APIView):
    """GET /api/v1/admin/me/ - admin session info"""

    permission_classes = [IsAuthenticated, IsAdminUser]

    def get(self, request):
        return Response(_current_user_payload(request.user), status=status.HTTP_200_OK)


class AdminUsersView(APIView):
    """Admin user management.

    GET /api/v1/admin/users/?q=...  -> list users (tenant-scoped)
    """

    permission_classes = [IsAuthenticated, IsAdminUser]

    def get(self, request):
        tenant_id = getattr(request.user, 'tenant_id', None)
        if not tenant_id:
            return Response({'error': 'tenant_id missing from token; please re-login'}, status=status.HTTP_400_BAD_REQUEST)

        is_superadmin = _is_superadmin(request)
        all_tenants = _wants_all_tenants(request)

        q = (request.query_params.get('q') or '').strip()
        qs = User.objects.all().order_by('email') if (is_superadmin and all_tenants) else User.objects.filter(tenant_id=tenant_id).order_by('email')
        if q:
            qs = qs.filter(
                Q(email__icontains=q)
                | Q(first_name__icontains=q)
                | Q(last_name__icontains=q)
            )

        results = [
            {
                'user_id': str(u.user_id),
                'email': u.email,
                'first_name': u.first_name,
                'last_name': u.last_name,
                'tenant_id': str(u.tenant_id),
                'is_active': u.is_active,
                'is_admin': bool(u.is_staff or u.is_superuser),
                'date_joined': u.date_joined,
                'last_login': u.last_login,
            }
            for u in qs[:500]
        ]

        return Response({'count': len(results), 'results': results}, status=status.HTTP_200_OK)


class AdminPromoteUserView(APIView):
    """POST /api/v1/admin/users/promote/ - promote existing user to admin."""

    permission_classes = [IsAuthenticated, IsSuperAdminUser]

    def post(self, request):
        tenant_id = getattr(request.user, 'tenant_id', None)
        if not tenant_id:
            return Response({'error': 'tenant_id missing from token; please re-login'}, status=status.HTTP_400_BAD_REQUEST)

        user_id = (request.data.get('user_id') or '').strip()
        email = (request.data.get('email') or '').strip().lower()

        if not user_id and not email:
            return Response({'error': 'Provide user_id or email'}, status=status.HTTP_400_BAD_REQUEST)

        is_superadmin = _is_superadmin(request)
        all_tenants = _wants_all_tenants(request)

        qs = User.objects.all() if (is_superadmin and all_tenants) else User.objects.filter(tenant_id=tenant_id)
        if user_id:
            qs = qs.filter(user_id=user_id)
        else:
            qs = qs.filter(email=email)

        user = qs.first()
        if not user:
            return Response({'error': 'User not found'}, status=status.HTTP_404_NOT_FOUND)

        if user.is_staff or user.is_superuser:
            return Response({'message': 'User is already an admin', 'user_id': str(user.user_id)}, status=status.HTTP_200_OK)

        user.is_staff = True
        user.save(update_fields=['is_staff'])

        return Response({
            'message': 'User promoted to admin. They must re-login to get updated admin access in their token.',
            'user': {
                'user_id': str(user.user_id),
                'email': user.email,
                'tenant_id': str(user.tenant_id),
                'is_admin': True,
            }
        }, status=status.HTTP_200_OK)


class AdminDemoteUserView(APIView):
    """POST /api/v1/admin/users/demote/ - remove admin rights (is_staff)."""

    permission_classes = [IsAuthenticated, IsSuperAdminUser]

    def post(self, request):
        tenant_id = getattr(request.user, 'tenant_id', None)
        if not tenant_id:
            return Response({'error': 'tenant_id missing from token; please re-login'}, status=status.HTTP_400_BAD_REQUEST)

        user_id = (request.data.get('user_id') or '').strip()
        email = (request.data.get('email') or '').strip().lower()

        if not user_id and not email:
            return Response({'error': 'Provide user_id or email'}, status=status.HTTP_400_BAD_REQUEST)

        is_superadmin = _is_superadmin(request)
        all_tenants = _wants_all_tenants(request)

        qs = User.objects.all() if (is_superadmin and all_tenants) else User.objects.filter(tenant_id=tenant_id)
        if user_id:
            qs = qs.filter(user_id=user_id)
        else:
            qs = qs.filter(email=email)

        user = qs.first()
        if not user:
            return Response({'error': 'User not found'}, status=status.HTTP_404_NOT_FOUND)

        # Avoid removing superuser via this endpoint.
        if user.is_superuser:
            return Response({'error': 'Cannot demote a superuser via API'}, status=status.HTTP_400_BAD_REQUEST)

        if not user.is_staff:
            return Response({'message': 'User is not an admin', 'user_id': str(user.user_id)}, status=status.HTTP_200_OK)

        user.is_staff = False
        user.save(update_fields=['is_staff'])

        return Response({
            'message': 'User demoted. They must re-login to lose admin access in their token.',
            'user': {
                'user_id': str(user.user_id),
                'email': user.email,
                'tenant_id': str(user.tenant_id),
                'is_admin': False,
            }
        }, status=status.HTTP_200_OK)


class AdminAnalyticsView(APIView):
    """GET /api/v1/admin/analytics/ - high-level analytics for admin dashboard.

    Every figure below except four is a COUNT over a tenant-scoped slice of one
    table. Each of those used to be its own statement: against the Supabase
    pooler a COUNT here executes in ~0.1ms and costs ~330ms of round trip, so
    the endpoint's cold cost was the *number* of statements, not the work. They
    are collected in a single `UNION ALL` instead - the same shape
    `DashboardInsightsView` already uses in `dashboard_views.py`.

    The four that stay on their own statement are called out at their site:
    `Sum/Avg(value)`, `Avg(completed_at - sent_at)`, `by_contract_type` and
    `top_templates` are not `(bucket, key, count)` shaped.
    """

    permission_classes = [IsAuthenticated, IsAdminUser]

    def get(self, request):
        tenant_id = getattr(request.user, 'tenant_id', None)
        if not tenant_id:
            return Response({'error': 'tenant_id missing from token; please re-login'}, status=status.HTTP_400_BAD_REQUEST)

        cache_key = _scope_key(request, tenant_id, 'analytics')
        cached = _cache_get(cache_key)
        if cached is not None:
            return Response(cached, status=status.HTTP_200_OK)

        scope = _tenant_filters(request, tenant_id)
        scope_contract = _tenant_filters(request, tenant_id, 'contract__tenant_id')
        scope_esign = _tenant_filters(request, tenant_id, 'esignature_contract__contract__tenant_id')
        scope_firma = _tenant_filters(request, tenant_id, 'firma_signature_contract__contract__tenant_id')

        now = timezone.now()
        last_7d = now - timedelta(days=7)
        last_30d = now - timedelta(days=30)

        users_qs = User.objects.filter(**scope)
        templates_qs = ContractTemplate.objects.filter(**scope)
        clauses_qs = Clause.objects.filter(**scope)
        contracts_qs = Contract.objects.filter(**scope)
        approvals_qs = ApprovalModel.objects.filter(**scope)
        firma_sc_qs = FirmaSignatureContract.objects.filter(**scope_contract)
        firma_signers_qs = FirmaSigner.objects.filter(**scope_firma)
        reviews_qs = ReviewContract.objects.filter(**scope)
        generations_qs = DraftGenerationTask.objects.filter(**scope)
        events_qs = CalendarEvent.objects.filter(**scope)
        audit_qs = AuditLogModel.objects.filter(**scope)
        workflow_logs_qs = WorkflowLog.objects.filter(**scope_contract)
        signnow_events_qs = SigningAuditLog.objects.filter(**scope_esign)
        firma_events_qs = FirmaSigningAuditLog.objects.filter(**scope_firma)

        def last_month_starts(months: int = 6):
            """Return month-start datetimes for the last N months (inclusive of current month)."""
            if months < 1:
                months = 1
            base = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            starts = []
            for i in range(months - 1, -1, -1):
                y = base.year
                m = base.month - i
                while m <= 0:
                    y -= 1
                    m += 12
                while m > 12:
                    y += 1
                    m -= 12
                starts.append(base.replace(year=y, month=m))
            return starts

        def last_day_starts(days: int = 7):
            """Return day-start datetimes for the last N days (inclusive of today)."""
            if days < 1:
                days = 1
            base = now.replace(hour=0, minute=0, second=0, microsecond=0)
            return [base - timedelta(days=i) for i in range(days - 1, -1, -1)]

        month_starts = last_month_starts(6)
        trend_start = month_starts[0]
        month_starts_12 = last_month_starts(12)
        trend_start_12 = month_starts_12[0]
        day_starts = last_day_starts(7)
        day_trend_start = day_starts[0]

        def month_branch(name, qs, date_field, start_dt):
            """A month-bucketed COUNT keyed 'YYYY-MM-DD'.

            `DATE_TRUNC(...)::date::varchar` renders exactly what the old
            Python-side `r['month'].date().isoformat()` produced.
            """
            return (name, _bucket(
                qs.filter(**{date_field + '__gte': start_dt}).exclude(**{date_field: None}),
                name,
                _date_key(TruncMonth(date_field)),
            ))

        def day_branch(name, qs, date_field, start_dt):
            return (name, _bucket(
                qs.filter(**{date_field + '__gte': start_dt}).exclude(**{date_field: None}),
                name,
                _date_key(TruncDay(date_field)),
            ))

        def group_branch(name, qs, field):
            return (name, _bucket(qs, name, _key_text(F(field))))

        def scalar_branch(name, qs):
            return (name, _bucket(qs, name, _const_key()))

        # --------------------------------------------------------------
        # One statement for every count on this page.
        #
        # The 6-month monthly series are read off the 12-month ones rather
        # than queried again: `<field> >= trend_start` is a strict subset of
        # `<field> >= trend_start_12`, both bucket on the same month
        # boundaries, and the payload only ever does `.get(month_start, 0)` for
        # months inside the window. Same numbers, four fewer branches.
        # --------------------------------------------------------------
        parts = [
            month_branch('m_contracts', contracts_qs, 'created_at', trend_start_12),
            month_branch('m_templates', templates_qs, 'created_at', trend_start_12),
            month_branch('m_firma_sent', firma_sc_qs, 'sent_at', trend_start_12),
            month_branch('m_firma_completed', firma_sc_qs, 'completed_at', trend_start_12),
            month_branch('m_ai_reviews', reviews_qs, 'created_at', trend_start),
            month_branch('m_ai_generations', generations_qs, 'created_at', trend_start),

            day_branch('d_contracts', contracts_qs, 'created_at', day_trend_start),
            day_branch('d_templates', templates_qs, 'created_at', day_trend_start),
            day_branch('d_firma_sent', firma_sc_qs, 'sent_at', day_trend_start),
            day_branch('d_firma_completed', firma_sc_qs, 'completed_at', day_trend_start),
            day_branch('d_audit', audit_qs, 'created_at', day_trend_start),

            group_branch('g_templates_status', templates_qs, 'status'),
            group_branch('g_clauses_status', clauses_qs, 'status'),
            group_branch('g_contracts_status', contracts_qs, 'status'),
            group_branch('g_approvals_status', approvals_qs, 'status'),
            group_branch('g_firma_status', firma_sc_qs, 'status'),
            group_branch('g_firma_signing_order', firma_sc_qs, 'signing_order'),
            group_branch('g_signers_status', firma_signers_qs, 'status'),

            scalar_branch('u_total', users_qs),
            scalar_branch('u_active', users_qs.filter(is_active=True)),
            # staff OR superuser - the same set the two original counts summed to
            scalar_branch('u_admins', users_qs.filter(Q(is_staff=True) | Q(is_superuser=True))),
            scalar_branch('u_superadmins', users_qs.filter(is_superuser=True)),
            scalar_branch('u_joined_7d', users_qs.filter(date_joined__gte=last_7d)),
            scalar_branch('u_joined_30d', users_qs.filter(date_joined__gte=last_30d)),

            scalar_branch('t_total', templates_qs),
            scalar_branch('t_created_7d', templates_qs.filter(created_at__gte=last_7d)),
            scalar_branch('t_created_30d', templates_qs.filter(created_at__gte=last_30d)),

            scalar_branch('cl_total', clauses_qs),
            scalar_branch('cl_created_7d', clauses_qs.filter(created_at__gte=last_7d)),
            scalar_branch('cl_created_30d', clauses_qs.filter(created_at__gte=last_30d)),

            scalar_branch('c_total', contracts_qs),
            scalar_branch('c_created_7d', contracts_qs.filter(created_at__gte=last_7d)),
            scalar_branch('c_created_30d', contracts_qs.filter(created_at__gte=last_30d)),
            scalar_branch('c_expiring_7d', contracts_qs.filter(
                end_date__isnull=False,
                end_date__lte=(now.date() + timedelta(days=7)),
                end_date__gte=now.date(),
            )),
            scalar_branch('c_expiring_30d', contracts_qs.filter(
                end_date__isnull=False,
                end_date__lte=(now.date() + timedelta(days=30)),
                end_date__gte=now.date(),
            )),

            scalar_branch('a_total', approvals_qs),
            scalar_branch('a_pending', approvals_qs.filter(status='pending')),
            scalar_branch('a_created_7d', approvals_qs.filter(created_at__gte=last_7d)),
            scalar_branch('a_created_30d', approvals_qs.filter(created_at__gte=last_30d)),

            scalar_branch('ai_reviews_total', reviews_qs),
            scalar_branch('ai_generations_total', generations_qs),
            scalar_branch('ai_events_total', events_qs),

            scalar_branch('f_total', firma_sc_qs),
            scalar_branch('f_sent_7d', firma_sc_qs.filter(sent_at__gte=last_7d)),
            scalar_branch('f_completed_30d', firma_sc_qs.filter(completed_at__gte=last_30d)),
            scalar_branch('f_signers_total', firma_signers_qs),

            scalar_branch('act_audit_7d', audit_qs.filter(created_at__gte=last_7d)),
            scalar_branch('act_workflow_7d', workflow_logs_qs.filter(timestamp__gte=last_7d)),
            scalar_branch('act_signnow_7d', signnow_events_qs.filter(created_at__gte=last_7d)),
            scalar_branch('act_firma_7d', firma_events_qs.filter(created_at__gte=last_7d)),
        ]
        buckets = _run_buckets(parts)

        contracts_by_month = _date_map(buckets, 'm_contracts')
        templates_by_month = _date_map(buckets, 'm_templates')
        firma_sent_by_month = _date_map(buckets, 'm_firma_sent')
        firma_completed_by_month = _date_map(buckets, 'm_firma_completed')
        ai_reviews_by_month = _date_map(buckets, 'm_ai_reviews')
        ai_generations_by_month = _date_map(buckets, 'm_ai_generations')

        trends = []
        for d in month_starts:
            key = d.date().isoformat()
            trends.append({
                'month_start': d.date().isoformat(),
                'label': d.strftime('%b %Y'),
                'contracts_created': contracts_by_month.get(key, 0),
                'templates_created': templates_by_month.get(key, 0),
                'firma_sent': firma_sent_by_month.get(key, 0),
                'firma_completed': firma_completed_by_month.get(key, 0),
            })

        ai_reviews_trend_6m = []
        ai_generations_trend_6m = []
        for d in month_starts:
            key = d.date().isoformat()
            ai_reviews_trend_6m.append({
                'month_start': d.date().isoformat(),
                'label': d.strftime('%b %Y'),
                'count': ai_reviews_by_month.get(key, 0),
            })
            ai_generations_trend_6m.append({
                'month_start': d.date().isoformat(),
                'label': d.strftime('%b %Y'),
                'count': ai_generations_by_month.get(key, 0),
            })

        # 12-month trends for "Year" filter - the same maps, wider window.
        trends_12 = []
        for d in month_starts_12:
            key = d.date().isoformat()
            trends_12.append({
                'month_start': d.date().isoformat(),
                'label': d.strftime('%b %Y'),
                'contracts_created': contracts_by_month.get(key, 0),
                'templates_created': templates_by_month.get(key, 0),
                'firma_sent': firma_sent_by_month.get(key, 0),
                'firma_completed': firma_completed_by_month.get(key, 0),
            })

        # 7-day trends for "Week" filter
        contracts_by_day = _date_map(buckets, 'd_contracts')
        templates_by_day = _date_map(buckets, 'd_templates')
        firma_sent_by_day = _date_map(buckets, 'd_firma_sent')
        firma_completed_by_day = _date_map(buckets, 'd_firma_completed')
        audit_by_day = _date_map(buckets, 'd_audit')

        trends_7d = []
        for d in day_starts:
            key = d.date().isoformat()
            trends_7d.append({
                'day_start': key,
                'label': d.strftime('%a'),
                'contracts_created': contracts_by_day.get(key, 0),
                'templates_created': templates_by_day.get(key, 0),
                'firma_sent': firma_sent_by_day.get(key, 0),
                'firma_completed': firma_completed_by_day.get(key, 0),
                'audit_logs': audit_by_day.get(key, 0),
            })

        # Own statement: SUM/AVG over a DecimalField. Pushing a numeric through
        # the bigint `count` column of the UNION would need a text or epoch cast,
        # and `str(Decimal)` is scale-sensitive - not worth one round trip.
        contract_value_agg = contracts_qs.aggregate(total_value=Sum('value'), avg_value=Avg('value'))
        total_value = contract_value_agg.get('total_value')
        avg_value = contract_value_agg.get('avg_value')

        expiring_7d = _scalar(buckets, 'c_expiring_7d')
        expiring_30d = _scalar(buckets, 'c_expiring_30d')

        # Own statement: `ORDER BY count DESC` then `[:12]` over 17 groups whose
        # tail is a run of ties. A UNION branch cannot carry its own ORDER BY,
        # and re-sorting in Python would pick a different (if more stable) 12
        # than Postgres does today. Kept verbatim so the slice is unchanged.
        contracts_by_type_rows = (
            contracts_qs.values('contract_type')
            .annotate(count=Count('id'))
            .order_by('-count')
        )
        contracts_by_type = [
            {'contract_type': (r['contract_type'] or 'unknown'), 'count': int(r['count'])}
            for r in contracts_by_type_rows[:12]
        ]

        # Own statement: this returns rows (id/name/type/status), not a count.
        top_templates_rows = (
            templates_qs.annotate(contracts_count=Count('contracts'))
            .order_by('-contracts_count', '-created_at')
            .values('id', 'name', 'contract_type', 'status', 'contracts_count')
        )
        top_templates = [
            {
                'template_id': str(r['id']),
                'name': r.get('name'),
                'contract_type': r.get('contract_type'),
                'status': r.get('status'),
                'contracts_count': int(r.get('contracts_count') or 0),
            }
            for r in top_templates_rows[:8]
        ]

        # Own statement: AVG over an interval, which is neither a count nor a
        # numeric that the UNION's three columns could carry.
        firma_completion_time = firma_sc_qs.filter(sent_at__isnull=False, completed_at__isnull=False).annotate(
            duration=ExpressionWrapper(F('completed_at') - F('sent_at'), output_field=DurationField())
        ).aggregate(avg_duration=Avg('duration'))
        avg_duration = firma_completion_time.get('avg_duration')
        avg_completion_seconds = int(avg_duration.total_seconds()) if avg_duration else None

        payload = {
            'tenant_id': str(tenant_id),
            'generated_at': now,
            'trends_last_6_months': trends,
            'trends_last_12_months': trends_12,
            'trends_last_7_days': trends_7d,
            'users': {
                'total': _scalar(buckets, 'u_total'),
                'active': _scalar(buckets, 'u_active'),
                # staff OR superuser - the same set the two original counts summed to
                'admins': _scalar(buckets, 'u_admins'),
                'superadmins': _scalar(buckets, 'u_superadmins'),
                'joined_last_7d': _scalar(buckets, 'u_joined_7d'),
                'joined_last_30d': _scalar(buckets, 'u_joined_30d'),
            },
            'templates': {
                'total': _scalar(buckets, 't_total'),
                'by_status': _status_map(buckets, 'g_templates_status'),
                'created_last_7d': _scalar(buckets, 't_created_7d'),
                'created_last_30d': _scalar(buckets, 't_created_30d'),
                'top_templates': top_templates,
            },
            'ai': {
                'reviews_total': _scalar(buckets, 'ai_reviews_total'),
                'generations_total': _scalar(buckets, 'ai_generations_total'),
                'events_total': _scalar(buckets, 'ai_events_total'),
                'reviews_last_6_months': ai_reviews_trend_6m,
                'generations_last_6_months': ai_generations_trend_6m,
            },
            'clauses': {
                'total': _scalar(buckets, 'cl_total'),
                'by_status': _status_map(buckets, 'g_clauses_status'),
                'created_last_7d': _scalar(buckets, 'cl_created_7d'),
                'created_last_30d': _scalar(buckets, 'cl_created_30d'),
            },
            'contracts': {
                'total': _scalar(buckets, 'c_total'),
                'by_status': _status_map(buckets, 'g_contracts_status'),
                'created_last_7d': _scalar(buckets, 'c_created_7d'),
                'created_last_30d': _scalar(buckets, 'c_created_30d'),
                'expiring_next_7d': expiring_7d,
                'expiring_next_30d': expiring_30d,
                'total_value': str(total_value) if total_value is not None else None,
                'avg_value': str(avg_value) if avg_value is not None else None,
                'by_contract_type': contracts_by_type,
            },
            'approvals': {
                'total': _scalar(buckets, 'a_total'),
                'by_status': _status_map(buckets, 'g_approvals_status'),
                'pending': _scalar(buckets, 'a_pending'),
                'created_last_7d': _scalar(buckets, 'a_created_7d'),
                'created_last_30d': _scalar(buckets, 'a_created_30d'),
            },
            'signing_requests': {
                'firma': {
                    'total': _scalar(buckets, 'f_total'),
                    'by_status': _status_map(buckets, 'g_firma_status'),
                    'by_signing_order': _status_map(buckets, 'g_firma_signing_order'),
                    'sent_last_7d': _scalar(buckets, 'f_sent_7d'),
                    'completed_last_30d': _scalar(buckets, 'f_completed_30d'),
                    'avg_completion_seconds': avg_completion_seconds,
                    'signers_total': _scalar(buckets, 'f_signers_total'),
                    'signers_by_status': _status_map(buckets, 'g_signers_status'),
                }
            },
            'activity_summary': {
                'audit_logs_last_7d': _scalar(buckets, 'act_audit_7d'),
                'workflow_logs_last_7d': _scalar(buckets, 'act_workflow_7d'),
                'signnow_events_last_7d': _scalar(buckets, 'act_signnow_7d'),
                'firma_events_last_7d': _scalar(buckets, 'act_firma_7d'),
            },
        }

        _cache_put(cache_key, payload)
        return Response(payload, status=status.HTTP_200_OK)


class AdminFeatureUsageView(APIView):
    """GET /api/v1/admin/feature-usage/ - feature usage analytics for last 6 months."""

    permission_classes = [IsAuthenticated, IsAdminUser]

    def get(self, request):
        tenant_id = getattr(request.user, 'tenant_id', None)
        if not tenant_id:
            return Response({'error': 'tenant_id missing from token; please re-login'}, status=status.HTTP_400_BAD_REQUEST)

        cache_key = _scope_key(request, tenant_id, 'feature-usage')
        cached = _cache_get(cache_key)
        if cached is not None:
            return Response(cached, status=status.HTTP_200_OK)

        scope = _tenant_filters(request, tenant_id)

        now = timezone.now()
        last_6_months = now - timedelta(days=180)

        # Feature usage by entity type over time
        feature_data = (
            AuditLogModel.objects.filter(
                **scope,
                created_at__gte=last_6_months
            )
            .annotate(month=TruncMonth('created_at'))
            .values('month', 'entity_type')
            .annotate(count=Count('id'))
            .order_by('month', 'entity_type')
        )

        # Aggregate by month
        month_features = {}
        for item in feature_data:
            month_key = item['month'].date().isoformat() if item['month'] else None
            entity_type = item['entity_type'] or 'unknown'
            if month_key:
                if month_key not in month_features:
                    month_features[month_key] = {}
                month_features[month_key][entity_type] = item['count']

        # Top features by total usage
        top_features_data = (
            AuditLogModel.objects.filter(
                **scope,
                created_at__gte=last_6_months
            )
            .values('entity_type')
            .annotate(total_usage=Count('id'), unique_users=Count('user_id', distinct=True))
            .order_by('-total_usage')
        )

        top_features = [
            {
                'feature': item['entity_type'] or 'unknown',
                'total_usage': item['total_usage'],
                'unique_users': item['unique_users'],
                'avg_per_user': round(item['total_usage'] / item['unique_users'], 2) if item['unique_users'] > 0 else 0
            }
            for item in top_features_data[:10]
        ]

        # User feature preferences (top users by feature usage)
        user_feature_data = (
            AuditLogModel.objects.filter(
                **scope,
                created_at__gte=last_6_months
            )
            .values('user_id', 'entity_type')
            .annotate(count=Count('id'))
            .order_by('-count')[:100]
        )

        users_with_activity = (
            AuditLogModel.objects.filter(
                **scope,
                created_at__gte=last_6_months
            )
            .values('user_id')
            .distinct()
            .count()
        )
        total_active_users = User.objects.filter(**scope, is_active=True).count()
        adoption_rate = round((users_with_activity / total_active_users * 100) if total_active_users > 0 else 0, 2)

        return _cached_response(request, tenant_id, 'feature-usage', {
            'month_features': month_features,
            'top_features': top_features,
            'user_feature_usage': list(user_feature_data),
            'users_with_activity': users_with_activity,
            'total_active_users': total_active_users,
            'adoption_rate': adoption_rate,
        })


class AdminUserRegistrationView(APIView):
    """GET /api/v1/admin/user-registration/ - user registration trends for last 6 months."""

    permission_classes = [IsAuthenticated, IsAdminUser]

    def get(self, request):
        tenant_id = getattr(request.user, 'tenant_id', None)
        if not tenant_id:
            return Response({'error': 'tenant_id missing from token; please re-login'}, status=status.HTTP_400_BAD_REQUEST)

        cache_key = _scope_key(request, tenant_id, 'user-registration')
        cached = _cache_get(cache_key)
        if cached is not None:
            return Response(cached, status=status.HTTP_200_OK)

        scope = _tenant_filters(request, tenant_id)

        now = timezone.now()
        last_6_months = now - timedelta(days=180)

        # User registration by month
        users_by_month = (
            User.objects.filter(
                **scope,
                date_joined__gte=last_6_months
            )
            .annotate(month=TruncMonth('date_joined'))
            .values('month')
            .annotate(count=Count('user_id'), active_count=Count('user_id', filter=Q(is_active=True)))
            .order_by('month')
        )

        registration_data = []
        for item in users_by_month:
            if item['month']:
                registration_data.append({
                    'month': item['month'].date().isoformat(),
                    'label': item['month'].strftime('%b %Y'),
                    'registered': item['count'],
                    'active': item['active_count']
                })

        # Additional stats
        total_registered = User.objects.filter(**scope).count()
        total_active = User.objects.filter(**scope, is_active=True).count()
        registered_last_30d = User.objects.filter(
            **scope,
            date_joined__gte=now - timedelta(days=30)
        ).count()

        return _cached_response(request, tenant_id, 'user-registration', {
            'registration_data': registration_data,
            'total_registered': total_registered,
            'total_active': total_active,
            'registered_last_30d': registered_last_30d,
            'active_percentage': round((total_active / total_registered * 100) if total_registered > 0 else 0, 2)
        })


class AdminUserFeatureUsageView(APIView):
    """GET /api/v1/admin/user-feature-usage/ - individual user feature usage."""

    permission_classes = [IsAuthenticated, IsAdminUser]

    def get(self, request):
        tenant_id = getattr(request.user, 'tenant_id', None)
        if not tenant_id:
            return Response({'error': 'tenant_id missing from token; please re-login'}, status=status.HTTP_400_BAD_REQUEST)

        cache_key = _scope_key(request, tenant_id, 'user-feature-usage')
        cached = _cache_get(cache_key)
        if cached is not None:
            return Response(cached, status=status.HTTP_200_OK)

        scope = _tenant_filters(request, tenant_id)

        now = timezone.now()
        last_6_months = now - timedelta(days=180)

        # Get all users and their feature usage
        users_with_activity = (
            AuditLogModel.objects.filter(
                **scope,
                created_at__gte=last_6_months
            )
            .values('user_id')
            .annotate(total_actions=Count('id'))
            .order_by('-total_actions')
        )

        user_ids = [item['user_id'] for item in users_with_activity[:20]]
        users = User.objects.filter(user_id__in=user_ids)
        user_map = {str(u.user_id): u for u in users}

        users_list = []
        for item in users_with_activity[:20]:
            user_id = item['user_id']
            user_obj = user_map.get(str(user_id))
            if user_obj:
                # Get feature breakdown for this user
                user_features = (
                    AuditLogModel.objects.filter(
                        **scope,
                        user_id=user_id,
                        created_at__gte=last_6_months
                    )
                    .values('entity_type')
                    .annotate(count=Count('id'))
                    .order_by('-count')
                )

                users_list.append({
                    'user_id': str(user_id),
                    'email': user_obj.email,
                    'name': f"{user_obj.first_name} {user_obj.last_name}".strip() or 'Unknown',
                    'total_actions': item['total_actions'],
                    'features_used': list(user_features[:5])
                })

        # Feature usage distribution across all users
        all_user_features = (
            AuditLogModel.objects.filter(
                **scope,
                created_at__gte=last_6_months
            )
            .values('entity_type')
            .annotate(count=Count('id'), unique_users=Count('user_id', distinct=True))
            .order_by('-count')
        )

        total_active = User.objects.filter(**scope, is_active=True).count()

        feature_distribution = [
            {
                'feature': item['entity_type'] or 'unknown',
                'usage_count': item['count'],
                'user_count': item['unique_users'],
                'adoption_rate': round((item['unique_users'] / total_active * 100)) if total_active > 0 else 0
            }
            for item in all_user_features
        ]

        return _cached_response(request, tenant_id, 'user-feature-usage', {
            'top_users': users_list,
            'feature_distribution': feature_distribution,
            'total_users': total_active,
            'period': '6_months'
        })


class AdminActivityView(APIView):
    """GET /api/v1/admin/activity/ - unified recent activity feed (tenant-scoped)."""

    permission_classes = [IsAuthenticated, IsAdminUser]

    def get(self, request):
        tenant_id = getattr(request.user, 'tenant_id', None)
        if not tenant_id:
            return Response({'error': 'tenant_id missing from token; please re-login'}, status=status.HTTP_400_BAD_REQUEST)

        cache_key = _scope_key(request, tenant_id, 'activity')
        cached = _cache_get(cache_key)
        if cached is not None:
            return Response(cached, status=status.HTTP_200_OK)

        scope = _tenant_filters(request, tenant_id)
        scope_contract = _tenant_filters(request, tenant_id, 'contract__tenant_id')
        scope_esign = _tenant_filters(request, tenant_id, 'esignature_contract__contract__tenant_id')
        scope_firma = _tenant_filters(request, tenant_id, 'firma_signature_contract__contract__tenant_id')

        try:
            limit = int(request.query_params.get('limit', '50'))
        except ValueError:
            limit = 50
        limit = max(1, min(limit, 200))

        audit_rows = list(
            AuditLogModel.objects.filter(**scope)
            .order_by('-created_at')[:limit]
        )
        workflow_rows = list(
            WorkflowLog.objects.filter(**scope_contract)
            .select_related('contract')
            .order_by('-timestamp')[:limit]
        )
        signnow_rows = list(
            SigningAuditLog.objects.filter(**scope_esign)
            .select_related('esignature_contract', 'esignature_contract__contract')
            .order_by('-created_at')[:limit]
        )
        firma_rows = list(
            FirmaSigningAuditLog.objects.filter(**scope_firma)
            .select_related('firma_signature_contract', 'firma_signature_contract__contract')
            .order_by('-created_at')[:limit]
        )

        items = []

        for row in audit_rows:
            items.append({
                'source': 'audit',
                'event': row.action,
                'message': f"{row.entity_type} {row.action}",
                'entity_type': row.entity_type,
                'entity_id': str(row.entity_id),
                'user_id': str(row.user_id),
                'created_at': row.created_at,
            })

        for row in workflow_rows:
            items.append({
                'source': 'workflow',
                'event': row.action,
                'message': row.comment or row.action,
                'entity_type': 'contract',
                'entity_id': str(row.contract_id),
                'contract_id': str(row.contract_id),
                'user_id': str(row.performed_by),
                'created_at': row.timestamp,
            })

        for row in signnow_rows:
            contract_id = getattr(getattr(row.esignature_contract, 'contract', None), 'id', None)
            items.append({
                'source': 'signnow',
                'event': row.event,
                'message': row.message,
                'entity_type': 'esignature_contract',
                'entity_id': str(row.esignature_contract_id),
                'contract_id': str(contract_id) if contract_id else None,
                'created_at': row.created_at,
            })

        for row in firma_rows:
            contract_id = getattr(getattr(row.firma_signature_contract, 'contract', None), 'id', None)
            items.append({
                'source': 'firma',
                'event': row.event,
                'message': row.message,
                'entity_type': 'firma_signature_contract',
                'entity_id': str(row.firma_signature_contract_id),
                'contract_id': str(contract_id) if contract_id else None,
                'created_at': row.created_at,
            })

        items.sort(key=lambda x: x.get('created_at') or timezone.now(), reverse=True)
        items = items[:limit]

        return _cached_response(request, tenant_id, 'activity', {'count': len(items), 'results': items})
