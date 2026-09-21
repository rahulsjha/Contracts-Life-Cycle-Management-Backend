import logging
import uuid

from django.db import IntegrityError, transaction
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from .models import TenantModel
from .serializers import TenantSerializer
from .settings_schema import (
    ADMIN_ONLY_SECTIONS,
    COLUMN_BACKED_FIELDS,
    METADATA_ROOT_KEY,
    SECTION_KEYS,
    SettingsValidationError,
    coerce_section,
    read_settings,
)

logger = logging.getLogger(__name__)


class TenantViewSet(viewsets.ModelViewSet):
    """Full CRUD over *every* tenant row.

    NOT ROUTED, deliberately. `queryset = TenantModel.objects.all()` combined
    with a `'__all__'` serializer and a bare `IsAuthenticated` would let any
    authenticated member of any tenant list every tenant on the platform,
    create new ones, rewrite another tenant's `status`/`subscription_plan`/
    `domain`, and `DELETE /tenants/<id>/` someone else's organization. There is
    no object-level check anywhere in it.

    Mounting this to give the settings screen somewhere to POST would have
    traded "settings do not save" for a cross-tenant authorization hole. The
    settings screen is served by `TenantSettingsView` below instead, which is a
    singleton over the caller's own tenant and can only ever touch that row.

    This class is kept (unrouted) because the admin site and internal tooling
    reference the tenant serializer, and deleting it is out of scope for this
    change. If it is ever routed it needs, at minimum: a tenant-scoped
    `get_queryset`, `IsSuperAdminUser` on write methods, and an explicit field
    allow-list on the serializer.
    """

    queryset = TenantModel.objects.all()
    serializer_class = TenantSerializer
    permission_classes = [IsAuthenticated]
    lookup_field = 'id'

    @action(detail=True, methods=['get', 'post'])
    def users(self, request, id=None):
        if request.method == 'POST':
            return Response({'message': 'User added to tenant'}, status=status.HTTP_201_CREATED)
        return Response({'users': []})

    @action(detail=True, methods=['get'])
    def stats(self, request, id=None):
        tenant = self.get_object()
        return Response({'tenant_id': str(tenant.id), 'status': tenant.status})


def _is_admin_like(user) -> bool:
    """True for tenant admins / superadmins / Django staff.

    Same predicate as `contracts.views._is_admin_like_user`; duplicated rather
    than imported so the tenants app does not depend on the contracts app.
    """
    if not user:
        return False
    return bool(
        getattr(user, 'is_superuser', False)
        or getattr(user, 'is_staff', False)
        or getattr(user, 'is_superadmin', False)
        or getattr(user, 'is_admin', False)
    )


class TenantSettingsView(APIView):
    """GET/PATCH `/api/v1/tenants/me/settings/` - the caller's own workspace settings.

    Singleton by construction. The tenant is resolved *only* from
    `request.user.tenant_id`, which comes from the verified JWT claim
    (`authentication.jwt_auth.StatelessJWTAuthentication`). There is no tenant
    id in the URL and none is read from the request body, so there is no
    parameter a client could tamper with to reach another tenant's row - a
    caller from tenant A simply cannot address tenant B's settings, and a
    missing claim resolves to nothing rather than to "all tenants".

    Reads are open to every authenticated member of the tenant: the settings
    screen renders the whole configuration model and a Viewer needs to see it.
    Writes are open to every member too, except the sections in
    `ADMIN_ONLY_SECTIONS` - `user_access` holds the role permission matrix, so
    letting a Viewer write it would be a privilege-escalation path. The screen
    already renders that matrix read-only for non-admins; this enforces the
    same rule server-side, where it counts.
    """

    permission_classes = [IsAuthenticated]

    # ---- tenant resolution --------------------------------------------------

    def _resolve_tenant(self, request):
        """Return `(tenant, error_response)`; exactly one is non-None."""
        raw = getattr(request.user, 'tenant_id', None)
        if not raw:
            return None, Response(
                {'error': 'Tenant ID is required'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            tenant_uuid = uuid.UUID(str(raw))
        except (TypeError, ValueError):
            # A malformed claim must not reach the ORM as a 500.
            return None, Response(
                {'error': 'Tenant ID is not a valid identifier'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        tenant = TenantModel.objects.filter(id=tenant_uuid).first()
        if tenant is None:
            # `User.tenant_id` defaults to a fresh uuid4, so a user can carry a
            # tenant id with no `TenantModel` row behind it. `/api/auth/me/`
            # already tolerates this by returning null company fields; say so
            # plainly here rather than inventing a tenant on a GET.
            return None, Response(
                {
                    'error': 'No organization record exists for this tenant.',
                    'tenant_id': str(tenant_uuid),
                },
                status=status.HTTP_404_NOT_FOUND,
            )
        return tenant, None

    # ---- response shaping ---------------------------------------------------

    def _document(self, tenant, request, updated_sections=None):
        return {
            'tenant_id': str(tenant.id),
            'tenant_name': tenant.name,
            'domain': tenant.domain,
            'updated_at': tenant.updated_at.isoformat() if tenant.updated_at else None,
            'sections': read_settings(tenant),
            'section_keys': list(SECTION_KEYS),
            # So the client can disable a control instead of discovering the
            # 403 only when the user presses Save.
            'admin_only_sections': sorted(ADMIN_ONLY_SECTIONS),
            'can_write_admin_sections': _is_admin_like(request.user),
            'updated_sections': list(updated_sections or []),
        }

    # ---- handlers -----------------------------------------------------------

    def get(self, request):
        tenant, error = self._resolve_tenant(request)
        if error is not None:
            return error
        return Response(self._document(tenant, request))

    def patch(self, request):
        return self._write(request)

    def put(self, request):
        # PUT is accepted as an alias for PATCH. These are *merge* semantics in
        # both cases: a section payload replaces only the keys it names. There
        # is deliberately no "replace the whole settings document" verb, since
        # that is exactly how one browser tab wipes another tab's section.
        return self._write(request)

    def _write(self, request):
        tenant, error = self._resolve_tenant(request)
        if error is not None:
            return error

        try:
            incoming = self._parse_sections(request.data)
        except SettingsValidationError as exc:
            return Response({'errors': exc.errors}, status=status.HTTP_400_BAD_REQUEST)

        if not incoming:
            return Response(
                {'error': 'Provide a "section" with "values", or a "sections" object.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not _is_admin_like(request.user):
            forbidden = sorted(set(incoming) & ADMIN_ONLY_SECTIONS)
            if forbidden:
                return Response(
                    {
                        'error': (
                            'Only an administrator can change '
                            f'{", ".join(forbidden)} settings.'
                        ),
                        'sections': forbidden,
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )

        # Validate everything before writing anything, so a bad second section
        # cannot leave a half-applied first section behind.
        cleaned = {}
        try:
            for section, values in incoming.items():
                cleaned[section] = coerce_section(section, values)
        except SettingsValidationError as exc:
            return Response({'errors': exc.errors}, status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                # Re-read under a row lock so two concurrent section saves
                # cannot read-modify-write over each other's metadata. SQLite
                # ignores `select_for_update`; Postgres (production) honours it.
                locked = (
                    TenantModel.objects.select_for_update()
                    .filter(id=tenant.id)
                    .first()
                )
                if locked is None:
                    return Response(
                        {'error': 'No organization record exists for this tenant.'},
                        status=status.HTTP_404_NOT_FOUND,
                    )

                metadata = locked.metadata if isinstance(locked.metadata, dict) else {}
                root = metadata.get(METADATA_ROOT_KEY)
                root = dict(root) if isinstance(root, dict) else {}

                update_fields = {'metadata', 'updated_at'}

                for section, values in cleaned.items():
                    existing = root.get(section)
                    merged = dict(existing) if isinstance(existing, dict) else {}

                    if section == 'organization':
                        # Promote the four legal-identity fields to their real
                        # columns; `/api/auth/me/` reads those, and a second
                        # copy in metadata would drift out of sync.
                        for field, column in COLUMN_BACKED_FIELDS.items():
                            if field in values:
                                setattr(locked, column, values[field] or None)
                                update_fields.add(column)
                            merged.pop(field, None)
                        values = {
                            k: v for k, v in values.items()
                            if k not in COLUMN_BACKED_FIELDS
                        }

                    merged.update(values)
                    root[section] = merged

                metadata[METADATA_ROOT_KEY] = root
                locked.metadata = metadata
                locked.save(update_fields=sorted(update_fields))
                tenant = locked
        except IntegrityError:
            # `TenantModel.name` is unique across the platform.
            return Response(
                {
                    'errors': {
                        'organization': {
                            'company_name': (
                                'Another organization is already registered under '
                                'this name. Choose a different company name.'
                            )
                        }
                    }
                },
                status=status.HTTP_409_CONFLICT,
            )

        logger.info(
            'Tenant settings updated: tenant=%s sections=%s by user=%s',
            tenant.id, sorted(cleaned), getattr(request.user, 'user_id', None),
        )
        return Response(self._document(tenant, request, updated_sections=sorted(cleaned)))

    # ---- request parsing ----------------------------------------------------

    @staticmethod
    def _parse_sections(data) -> dict:
        """Normalise both accepted body shapes into `{section: values}`.

            {"section": "organization", "values": {...}}
            {"sections": {"organization": {...}, "notifications": {...}}}
        """
        if not isinstance(data, dict):
            raise SettingsValidationError({'body': 'Expected a JSON object.'})

        if 'sections' in data:
            sections = data.get('sections')
            if not isinstance(sections, dict):
                raise SettingsValidationError(
                    {'sections': 'Expected an object keyed by section name.'}
                )
            return dict(sections)

        if 'section' in data:
            section = data.get('section')
            if not isinstance(section, str) or not section.strip():
                raise SettingsValidationError({'section': 'Expected a section name.'})
            if 'values' not in data:
                raise SettingsValidationError(
                    {'values': 'Provide the section values to save.'}
                )
            return {section.strip(): data.get('values')}

        return {}
