"""Routed tenant endpoints.

Only the singleton settings endpoint is exposed. `TenantViewSet` is *not*
registered on a router: as a `ModelViewSet` over `TenantModel.objects.all()`
with a `'__all__'` serializer it would give any authenticated user list,
create, cross-tenant update and destroy over every tenant on the platform. See
the docstring on `tenants.views.TenantViewSet`.

`tenants/me/settings/` takes no tenant identifier at all - the tenant comes
from the caller's verified JWT claim - so there is no id for a client to swap.
"""

from django.urls import path

from .views import TenantSettingsView

urlpatterns = [
    path('tenants/me/settings/', TenantSettingsView.as_view(), name='tenant-settings'),
]
