from __future__ import annotations

from datetime import datetime
from datetime import timedelta

import os

from concurrent.futures import ThreadPoolExecutor

from django.core.cache import cache
from django.db.models import CharField, Count, F, Q, Value
from django.db.models.functions import Cast, Coalesce, TruncDate
from django.db.utils import DatabaseError, OperationalError, ProgrammingError
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from audit_logs.models import AuditLogModel
from ai.models import DraftGenerationTask
from calendar_events.models import CalendarEvent
from contracts.models import Contract, ContractTemplate, ESignatureContract, FirmaSignatureContract, TemplateFile
from reviews.models import ReviewContract


DASHBOARD_CACHE_TTL = int(os.getenv('DASHBOARD_CACHE_TTL', '60'))

# Wall-clock budget for the (external) Cloudflare R2 listings that back the
# `*_upload_count_30d` figures. They run off the request thread; this bounds how
# long the response will wait for them. Exceeding it degrades those counts to 0,
# which is exactly what the pre-existing `except: return 0` already did for any
# other R2 failure.
DASHBOARD_R2_TIMEOUT = float(os.getenv('DASHBOARD_R2_TIMEOUT', '8'))

_TEXT = CharField()


def _text(expr):
    """Render `expr` as non-null text so every UNION branch has the same type."""
    return Coalesce(Cast(expr, _TEXT), Value('', output_field=_TEXT))


def _const_text(value: str = ''):
    return Value(value, output_field=_TEXT)


def _bucket(queryset, bucket: str, key_expr):
    """Shape an aggregate into the common `(bucket, key, count)` triple.

    Every branch of the combined query selects exactly these three columns, in
    this order and with these types, which is what lets otherwise unrelated
    per-table aggregates be UNION ALL-ed into a single round trip.

    `Value` is excluded from GROUP BY by Django, so a constant `key_expr` yields
    an ungrouped aggregate - i.e. exactly one row, even when the filter matches
    nothing. A column `key_expr` groups, and yields no rows when empty.
    """
    return (
        queryset.annotate(bucket=Value(bucket, output_field=_TEXT), key=key_expr)
        .values('bucket', 'key')
        .annotate(count=Count('id'))
        .values_list('bucket', 'key', 'count')
        .order_by()
    )


class DashboardInsightsView(APIView):
    permission_classes = [IsAuthenticated]

    @staticmethod
    def _cache_key(tenant_id, user_id) -> str:
        """Per-user key: these counts are scoped by created_by as well as tenant."""
        return f'dashboard:insights:{tenant_id}:{user_id}'

    # ------------------------------------------------------------------
    # Aggregate collection
    #
    # Every figure on this dashboard is a COUNT over a tenant/user-scoped slice
    # of one table. Each of those used to be its own query: 17 sequential round
    # trips to the Supabase pooler, ~0.3s of pure latency each, for a payload
    # that is under 1.5 kB. None of them were slow on their own - all the tables
    # involved are under 8 MB - so the cost was the number of trips, not the
    # work. They are collected in one statement instead.
    # ------------------------------------------------------------------

    def _bucket_parts(self, tenant_id, user_id, now):
        """The `(name, aggregate)` pairs that make up one dashboard payload.

        Returned as a list so the combined fast path and the per-part fallback
        below are guaranteed to be computing the very same things.
        """
        since_30d = now - timedelta(days=30)
        since_14d = now - timedelta(days=14)
        since_180d = now - timedelta(days=180)
        upcoming_end_30d = now + timedelta(days=30)
        upcoming_end_365d = now + timedelta(days=365)

        reviews_180d = ReviewContract.objects.filter(
            tenant_id=tenant_id, created_by=user_id, created_at__gte=since_180d
        )
        calendar = CalendarEvent.objects.filter(tenant_id=tenant_id, created_by=user_id)

        parts = [
            # Reviews. `reviews_by_status_180d` and `review_ai_tasks_by_status_180d`
            # are two renderings of this one aggregate; it used to be executed
            # twice, identically.
            ('review_status', _bucket(reviews_180d, 'review_status', _text(F('status')))),
            (
                'review_30d',
                _bucket(
                    ReviewContract.objects.filter(
                        tenant_id=tenant_id, created_by=user_id, created_at__gte=since_30d
                    ),
                    'review_30d',
                    _const_text(),
                ),
            ),
            # Audit-log derived feature usage and activity trend.
            (
                'audit_entity',
                _bucket(
                    AuditLogModel.objects.filter(
                        tenant_id=tenant_id, user_id=user_id, created_at__gte=since_30d
                    ),
                    'audit_entity',
                    _text(F('entity_type')),
                ),
            ),
            (
                'audit_day',
                _bucket(
                    AuditLogModel.objects.filter(
                        tenant_id=tenant_id, user_id=user_id, created_at__gte=since_14d
                    ),
                    'audit_day',
                    _text(TruncDate('created_at')),
                ),
            ),
            (
                'contract_type',
                _bucket(
                    Contract.objects.filter(
                        tenant_id=tenant_id, created_by=user_id, created_at__gte=since_180d
                    ),
                    'contract_type',
                    _text(F('contract_type')),
                ),
            ),
            (
                'ai_status',
                _bucket(
                    DraftGenerationTask.objects.filter(
                        tenant_id=tenant_id, user_id=user_id, created_at__gte=since_180d
                    ),
                    'ai_status',
                    _text(F('status')),
                ),
            ),
            (
                'template_files',
                _bucket(
                    TemplateFile.objects.filter(
                        Q(tenant_id=tenant_id) | Q(tenant_id__isnull=True), status='active'
                    ),
                    'template_files',
                    _const_text(),
                ),
            ),
            (
                'contract_templates',
                _bucket(
                    ContractTemplate.objects.filter(tenant_id=tenant_id, status='published'),
                    'contract_templates',
                    _const_text(),
                ),
            ),
            # Calendar. The two "upcoming" figures are overlap filters: the event
            # intersects [now, end).
            (
                'cal_category',
                _bucket(
                    calendar.filter(start_datetime__gte=since_180d), 'cal_category', _text(F('category'))
                ),
            ),
            (
                'cal_30d',
                _bucket(
                    calendar.filter(start_datetime__lt=upcoming_end_30d, end_datetime__gte=now),
                    'cal_30d',
                    _const_text(),
                ),
            ),
            (
                'cal_365d',
                _bucket(
                    calendar.filter(start_datetime__lt=upcoming_end_365d, end_datetime__gte=now),
                    'cal_365d',
                    _const_text(),
                ),
            ),
            # E-sign. These models carry no tenant_id of their own, so both are
            # scoped through the linked contract. The per-provider totals are the
            # sum of their own status rows, so they no longer need a COUNT each.
            (
                'firma_status',
                _bucket(
                    FirmaSignatureContract.objects.filter(
                        contract__tenant_id=tenant_id,
                        contract__created_by=user_id,
                        created_at__gte=since_180d,
                    ),
                    'firma_status',
                    _text(F('status')),
                ),
            ),
            (
                'signnow_status',
                _bucket(
                    ESignatureContract.objects.filter(
                        contract__tenant_id=tenant_id,
                        contract__created_by=user_id,
                        created_at__gte=since_180d,
                    ),
                    'signnow_status',
                    _text(F('status')),
                ),
            ),
        ]

        # `repository` ships as its own app and has historically been treated as
        # optional here; keep it optional rather than letting an ImportError take
        # the whole dashboard down.
        try:
            from repository.models import Document

            parts.append(
                (
                    'repo_uploads',
                    _bucket(
                        Document.objects.filter(
                            tenant_id=tenant_id, uploaded_by_id=user_id, uploaded_at__gte=since_30d
                        ),
                        'repo_uploads',
                        _const_text(),
                    ),
                )
            )
        except Exception:
            pass

        return parts

    def _collect_buckets(self, tenant_id, user_id, now) -> dict[str, list[tuple[str, int]]]:
        """All dashboard aggregates, as `{bucket: [(key, count), ...]}`.

        Fast path: one statement. Fallback: the original one-query-per-metric
        walk, so a single missing or unreadable table still degrades to zero for
        that metric alone instead of blanking the dashboard.
        """
        parts = self._bucket_parts(tenant_id, user_id, now)

        combined = parts[0][1]
        for _name, part in parts[1:]:
            combined = combined.union(part, all=True)

        try:
            rows = list(combined)
        except (OperationalError, ProgrammingError, DatabaseError):
            rows = []
            for _name, part in parts:
                try:
                    rows.extend(list(part))
                except (OperationalError, ProgrammingError, DatabaseError):
                    continue

        out: dict[str, list[tuple[str, int]]] = {}
        for bucket, key, count in rows:
            out.setdefault(str(bucket), []).append((str(key or ''), int(count or 0)))
        return out

    @staticmethod
    def _single(buckets, name) -> int:
        """The count from an ungrouped bucket (one row, or none if it failed)."""
        rows = buckets.get(name) or []
        return int(rows[0][1]) if rows else 0

    @staticmethod
    def _ranked(buckets, name) -> list[tuple[str, int]]:
        """A grouped bucket's rows, highest count first.

        Replaces the per-query `ORDER BY count DESC`, which a UNION branch cannot
        carry. Ties break on the key so the payload is stable between calls,
        where the SQL ordering left them arbitrary.
        """
        rows = buckets.get(name) or []
        return sorted(rows, key=lambda kv: (-kv[1], kv[0]))

    # ------------------------------------------------------------------
    # R2 object counting (external, off the request thread)
    # ------------------------------------------------------------------

    @staticmethod
    def _count_r2_objects_since(r2, *, prefix: str, since_dt, max_keys: int = 2000) -> int:
        try:
            objects = r2.list_objects(prefix=prefix, max_keys=max_keys)
            n = 0
            for obj in objects:
                lm = obj.get('last_modified')
                if not lm:
                    continue
                try:
                    dt = datetime.fromisoformat(str(lm))
                except Exception:
                    continue
                if timezone.is_naive(dt):
                    dt = timezone.make_aware(dt, timezone=timezone.utc)
                if dt >= since_dt:
                    n += 1
            return int(n)
        except Exception:
            return 0

    def get(self, request):
        user = request.user
        tenant_id = getattr(user, 'tenant_id', None)
        user_id = getattr(user, 'user_id', None)

        if not tenant_id or not user_id:
            return Response({'success': False, 'error': 'Invalid user context'}, status=400)

        cache_key = self._cache_key(tenant_id, user_id)
        try:
            cached = cache.get(cache_key)
        except Exception:
            cached = None
        if cached is not None:
            return Response(cached)

        now = timezone.now()
        since_30d = now - timedelta(days=30)

        # -------------------- R2 uploads (external API) --------------------
        # Two `list_objects` calls against Cloudflare R2, which were previously
        # run one after the other, each constructing its own boto3 client, on the
        # request thread. They are started here so they overlap the database
        # work below and each other. These threads touch no database connection.
        private_prefix = f"{str(tenant_id)}/private_uploads/{str(user_id)}/"
        contracts_prefix = f"{str(tenant_id)}/contracts/"

        r2_client = None
        try:
            from authentication.r2_service import R2StorageService

            r2_client = R2StorageService()
        except Exception:
            r2_client = None

        executor = None
        r2_futures: dict[str, object] = {}
        if r2_client is not None:
            executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='dash-r2')
            r2_futures['private'] = executor.submit(
                self._count_r2_objects_since, r2_client, prefix=private_prefix, since_dt=since_30d
            )
            r2_futures['contracts'] = executor.submit(
                self._count_r2_objects_since, r2_client, prefix=contracts_prefix, since_dt=since_30d
            )

        # -------------------- Database aggregates (one round trip) --------------------
        buckets = self._collect_buckets(tenant_id, user_id, now)

        review_count_30d = self._single(buckets, 'review_30d')
        repository_upload_count_30d = self._single(buckets, 'repo_uploads')
        template_files_count = self._single(buckets, 'template_files')
        contract_templates_count = self._single(buckets, 'contract_templates')
        templates_count = int(template_files_count) + int(contract_templates_count)

        # -------------------- Feature usage (Audit logs) --------------------
        usage_map: dict[str, int] = {}
        for key, count in self._ranked(buckets, 'audit_entity'):
            usage_map[key or 'unknown'] = int(count)

        # -------------------- Activity trend (last 14 days) --------------------
        # The key is the truncated day rendered as text by the database; slicing
        # to 10 characters normalises 'YYYY-MM-DD' and 'YYYY-MM-DD 00:00:00+00'
        # to the same ISO date the frontend expects.
        day_map: dict[str, int] = {}
        for key, count in buckets.get('audit_day') or []:
            day = str(key)[:10]
            if day:
                day_map[day] = day_map.get(day, 0) + int(count)
        activity_last_14_days = []
        for i in range(13, -1, -1):
            d = (now - timedelta(days=i)).date().isoformat()
            activity_last_14_days.append({'date': d, 'count': int(day_map.get(d, 0))})

        # -------------------- Contracts by type --------------------
        contract_types = [
            {'type': (key.strip() or 'Unspecified'), 'count': int(count)}
            for key, count in self._ranked(buckets, 'contract_type')
        ]

        # -------------------- AI usage (Contract generation vs Review) --------------------
        # IMPORTANT:
        # The dashboard KPI "AI Generations Used" should represent contract generation
        # usage (Template/AI Builder) backed by DraftGenerationTask. Review uses AI too,
        # but it's reported separately so it doesn't inflate contract-generation metrics.
        ai_by_status = [
            {'status': (key or 'unknown'), 'count': int(count)}
            for key, count in self._ranked(buckets, 'ai_status')
        ]

        # -------------------- Review stats --------------------
        review_status_rows = self._ranked(buckets, 'review_status')
        reviews_by_status = [
            {'status': (key or 'unknown'), 'count': int(count)} for key, count in review_status_rows
        ]

        review_status_map = {
            'uploaded': 'pending',
            'processing': 'processing',
            'ready': 'completed',
            'failed': 'failed',
        }
        review_ai_status_map: dict[str, int] = {}
        for key, count in review_status_rows:
            mapped = review_status_map.get(key or 'unknown', 'unknown')
            review_ai_status_map[mapped] = review_ai_status_map.get(mapped, 0) + int(count)
        review_ai_by_status = [
            {'status': s, 'count': int(c)}
            for s, c in sorted(review_ai_status_map.items(), key=lambda kv: kv[1], reverse=True)
        ]

        # -------------------- Calendar stats --------------------
        upcoming_30d = self._single(buckets, 'cal_30d')
        upcoming_365d = self._single(buckets, 'cal_365d')
        calendar_by_category = [
            {'category': (key or 'unknown'), 'count': int(count)}
            for key, count in self._ranked(buckets, 'cal_category')
        ]

        # -------------------- E-sign usage (Firma vs SignNow) --------------------
        firma_rows = self._ranked(buckets, 'firma_status')
        signnow_rows = self._ranked(buckets, 'signnow_status')
        firma_total = sum(int(c) for _k, c in firma_rows)
        signnow_total = sum(int(c) for _k, c in signnow_rows)
        firma_by_status = [{'status': (k or 'unknown'), 'count': int(c)} for k, c in firma_rows]
        signnow_by_status = [{'status': (k or 'unknown'), 'count': int(c)} for k, c in signnow_rows]

        # -------------------- Join the R2 listings --------------------
        private_upload_count_30d = 0
        contracts_r2_upload_count_30d = 0
        if executor is not None:

            def _joined(name: str) -> int:
                try:
                    # concurrent.futures.TimeoutError subclasses Exception; a
                    # timed-out listing degrades to 0 exactly as any other R2
                    # failure already did.
                    return int(r2_futures[name].result(timeout=DASHBOARD_R2_TIMEOUT) or 0)
                except Exception:
                    return 0

            private_upload_count_30d = _joined('private')
            contracts_r2_upload_count_30d = _joined('contracts')
            executor.shutdown(wait=False)

        upload_count_30d = (
            int(repository_upload_count_30d)
            + int(private_upload_count_30d)
            + int(contracts_r2_upload_count_30d)
        )

        # Ensure canonical keys used by the frontend exist.
        usage_map['review'] = max(int(usage_map.get('review', 0) or 0), int(review_count_30d))
        usage_map['upload'] = max(int(usage_map.get('upload', 0) or 0), int(upload_count_30d))

        feature_usage = [
            {'key': 'review', 'count': int(usage_map.get('review', 0) or 0)},
            {'key': 'upload', 'count': int(usage_map.get('upload', 0) or 0)},
        ]

        # Add remaining audit-derived keys (bounded).
        for key, count in sorted(
            ((k, v) for k, v in usage_map.items() if k not in {'review', 'upload'}),
            key=lambda kv: (-kv[1], kv[0]),
        ):
            feature_usage.append({'key': key, 'count': int(count)})
            if len(feature_usage) >= 12:
                break

        payload = (
            {
                'success': True,
                'window_days': 180,
                'review_count_30d': int(review_count_30d),
                'upload_count_30d': int(upload_count_30d),
                'repository_upload_count_30d': int(repository_upload_count_30d),
                'private_upload_count_30d': int(private_upload_count_30d),
                'contracts_r2_upload_count_30d': int(contracts_r2_upload_count_30d),
                'templates_count': int(templates_count),
                'template_files_count': int(template_files_count),
                'contract_templates_count': int(contract_templates_count),
                'feature_usage_30d': feature_usage,
                'activity_last_14_days': activity_last_14_days,
                'contract_types_180d': contract_types,
                'ai_tasks_by_status_180d': ai_by_status,
                'review_ai_tasks_by_status_180d': review_ai_by_status,
                'reviews_by_status_180d': reviews_by_status,
                'calendar_by_category_180d': calendar_by_category,
                'calendar_upcoming_30d': int(upcoming_30d),
                'calendar_upcoming_365d': int(upcoming_365d),
                'esign_by_provider_180d': [
                    {'provider': 'firma', 'count': int(firma_total)},
                    {'provider': 'signnow', 'count': int(signnow_total)},
                ],
                'firma_by_status_180d': firma_by_status,
                'signnow_by_status_180d': signnow_by_status,
            }
        )
        try:
            cache.set(cache_key, payload, DASHBOARD_CACHE_TTL)
        except Exception:
            pass
        return Response(payload)
