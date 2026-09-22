import uuid

from rest_framework import viewsets
from rest_framework.permissions import IsAuthenticated
from .models import ApprovalModel
from .serializers import ApprovalSerializer


class ApprovalViewSet(viewsets.ModelViewSet):
    queryset = ApprovalModel.objects.all()
    serializer_class = ApprovalSerializer
    permission_classes = [IsAuthenticated]
    lookup_field = 'id'

    def get_queryset(self):
        # The tenant filter is the security boundary and is claim-driven from the
        # JWT (authentication.jwt_auth.JWTClaimsUser.tenant_id). Everything below
        # only ever narrows it further -- nothing here may widen it.
        queryset = ApprovalModel.objects.filter(tenant_id=self.request.user.tenant_id)

        # `entity_type`/`entity_id` are honoured here rather than through a filter
        # backend: django_filters is not installed, DRF therefore never looks at the
        # query string on its own, and both parameters used to be discarded in
        # silence. The contract editor sends them on every load
        # (ContractEditorPageV2.loadApprovalsForContract) and, past one page of
        # approvals in a tenant, an unfiltered page 1 made it miss existing rows and
        # re-create approvals that were already there.
        entity_type = (self.request.query_params.get('entity_type') or '').strip()
        if entity_type:
            queryset = queryset.filter(entity_type=entity_type)

        entity_id = (self.request.query_params.get('entity_id') or '').strip()
        if entity_id:
            try:
                # entity_id is a UUIDField: handing the ORM a non-UUID string raises
                # ValidationError at query-compile time and surfaces as a 500. An
                # unparseable id matches no row, so answer with an empty set. Note
                # the parse happens before the ORM sees the value, so `.none()` here
                # short-circuits in Python -- it issues no query at all.
                queryset = queryset.filter(entity_id=uuid.UUID(entity_id))
            except (ValueError, AttributeError, TypeError):
                queryset = queryset.none()

        # ApprovalModel.Meta declares no ordering, so an unordered LIMIT/OFFSET page
        # was a nondeterministic slice: Postgres is free to return rows in a
        # different order for two identical requests. `-created_at` is newest-first,
        # which is the order both approval screens present. `id` is only a
        # tiebreaker so rows sharing a timestamp cannot swap places between pages.
        return queryset.order_by('-created_at', 'id')

    def perform_create(self, serializer):
        serializer.save(tenant_id=self.request.user.tenant_id)
