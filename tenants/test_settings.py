"""Tests for the tenant-scoped workspace settings endpoint.

`GET/PATCH /api/v1/tenants/me/settings/` is the backend the settings screen
had been missing. The properties that matter here are:

* the tenant comes from the token claim and from nowhere else, so a caller can
  only ever read and write their own tenant's settings;
* a section save merges, so two sections cannot clobber each other;
* values round-trip;
* the role permission matrix (`user_access`) is admin-only, because writing it
  is an authorization change.

Everything runs on in-memory SQLite (`USE_REMOTE_DB=false`).
"""

import uuid

from django.test import TestCase
from rest_framework.test import APIClient

from authentication.models import User
from tenants.models import TenantModel


SETTINGS_URL = '/api/v1/tenants/me/settings/'


class TenantSettingsTestCase(TestCase):
    """Two tenants, each with a member and an admin."""

    def setUp(self):
        self.tenant_a = TenantModel.objects.create(
            name='Acme Corp', domain='acme.test', status='active'
        )
        self.tenant_b = TenantModel.objects.create(
            name='Globex Ltd', domain='globex.test', status='active'
        )

        self.member_a = User.objects.create_user(
            email='member-a@acme.test', password='pass1234', tenant_id=self.tenant_a.id
        )
        self.admin_a = User.objects.create_user(
            email='admin-a@acme.test',
            password='pass1234',
            tenant_id=self.tenant_a.id,
            is_staff=True,
        )
        self.member_b = User.objects.create_user(
            email='member-b@globex.test', password='pass1234', tenant_id=self.tenant_b.id
        )
        # A user whose tenant claim has no TenantModel row behind it - the
        # default `User.tenant_id` (uuid4) makes this reachable in production.
        self.orphan = User.objects.create_user(
            email='orphan@nowhere.test', password='pass1234', tenant_id=uuid.uuid4()
        )

        self.client_member_a = self._client(self.member_a)
        self.client_admin_a = self._client(self.admin_a)
        self.client_member_b = self._client(self.member_b)
        self.client_orphan = self._client(self.orphan)

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _patch(self, client, section, values):
        return client.patch(
            SETTINGS_URL,
            {'section': section, 'values': values},
            format='json',
        )


class TenantSettingsReadTests(TenantSettingsTestCase):
    def test_unauthenticated_caller_is_rejected(self):
        response = APIClient().get(SETTINGS_URL)
        self.assertIn(response.status_code, (401, 403))

    def test_member_reads_own_tenant_settings(self):
        response = self.client_member_a.get(SETTINGS_URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['tenant_id'], str(self.tenant_a.id))
        self.assertEqual(response.data['tenant_name'], 'Acme Corp')
        # Every known section is present, even when empty.
        self.assertIn('organization', response.data['sections'])
        self.assertIn('notifications', response.data['sections'])

    def test_column_backed_organization_fields_come_from_the_tenant_row(self):
        self.tenant_a.gst_number = '29AABCT1332L1ZD'
        self.tenant_a.registration_number = 'U74999KA2020PTC123456'
        self.tenant_a.registered_address = '123 MG Road, Bengaluru'
        self.tenant_a.save()

        org = self.client_member_a.get(SETTINGS_URL).data['sections']['organization']
        self.assertEqual(org['company_name'], 'Acme Corp')
        self.assertEqual(org['gst_number'], '29AABCT1332L1ZD')
        self.assertEqual(org['cin'], 'U74999KA2020PTC123456')
        self.assertEqual(org['registered_address'], '123 MG Road, Bengaluru')

    def test_no_tenant_row_answers_404_not_500(self):
        response = self.client_orphan.get(SETTINGS_URL)
        self.assertEqual(response.status_code, 404)
        self.assertIn('organization record', response.data['error'])

    def test_malformed_tenant_claim_is_a_400(self):
        class _Claims:
            is_authenticated = True
            user_id = str(uuid.uuid4())
            tenant_id = 'not-a-uuid'

        client = APIClient()
        client.force_authenticate(user=_Claims())
        response = client.get(SETTINGS_URL)
        self.assertEqual(response.status_code, 400)

    def test_stale_metadata_keys_are_not_echoed_back(self):
        """A field that is no longer in the schema must not leak out."""
        self.tenant_a.metadata = {
            'settings': {'notifications': {'slack_enabled': True, 'legacy_key': 'x'}}
        }
        self.tenant_a.save()

        section = self.client_member_a.get(SETTINGS_URL).data['sections']['notifications']
        self.assertTrue(section['slack_enabled'])
        self.assertNotIn('legacy_key', section)


class TenantSettingsWriteTests(TenantSettingsTestCase):
    def test_settings_round_trip(self):
        payload = {
            'expiry_alert': True,
            'expiry_days_before': 45,
            'digest_frequency': 'weekly',
            'slack_enabled': True,
            'slack_webhook_url': 'https://hooks.slack.test/abc',
        }
        response = self._patch(self.client_member_a, 'notifications', payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['updated_sections'], ['notifications'])

        reloaded = self.client_member_a.get(SETTINGS_URL).data['sections']['notifications']
        self.assertEqual(reloaded, payload)

        # And it really is on the row, not just in the response.
        self.tenant_a.refresh_from_db()
        self.assertEqual(
            self.tenant_a.metadata['settings']['notifications']['expiry_days_before'], 45
        )

    def test_organization_write_updates_the_real_columns(self):
        response = self._patch(self.client_member_a, 'organization', {
            'company_name': 'Acme Corporation Private Limited',
            'gst_number': '29AABCT1332L1ZD',
            'cin': 'U74999KA2020PTC123456',
            'registered_address': '123 MG Road, Bengaluru',
            'business_unit': 'Legal & Compliance',
            'timezone': 'Asia/Kolkata',
            'currency': 'INR',
        })
        self.assertEqual(response.status_code, 200)

        self.tenant_a.refresh_from_db()
        self.assertEqual(self.tenant_a.name, 'Acme Corporation Private Limited')
        self.assertEqual(self.tenant_a.gst_number, '29AABCT1332L1ZD')
        self.assertEqual(self.tenant_a.registration_number, 'U74999KA2020PTC123456')
        self.assertEqual(self.tenant_a.registered_address, '123 MG Road, Bengaluru')
        # The column-backed fields are not duplicated into metadata.
        org_metadata = self.tenant_a.metadata['settings']['organization']
        self.assertNotIn('company_name', org_metadata)
        self.assertEqual(org_metadata['business_unit'], 'Legal & Compliance')

        org = self.client_member_a.get(SETTINGS_URL).data['sections']['organization']
        self.assertEqual(org['company_name'], 'Acme Corporation Private Limited')
        self.assertEqual(org['business_unit'], 'Legal & Compliance')

    def test_sections_do_not_clobber_each_other(self):
        self._patch(self.client_member_a, 'notifications', {'slack_enabled': True})
        self._patch(self.client_member_a, 'esignature', {'expiry_days': 21})
        self._patch(self.client_member_a, 'ai_review', {'ai_model': 'gemini-pro'})

        sections = self.client_member_a.get(SETTINGS_URL).data['sections']
        self.assertTrue(sections['notifications']['slack_enabled'])
        self.assertEqual(sections['esignature']['expiry_days'], 21)
        self.assertEqual(sections['ai_review']['ai_model'], 'gemini-pro')

    def test_a_partial_section_save_merges_rather_than_replaces(self):
        self._patch(self.client_member_a, 'esignature', {
            'expiry_days': 21, 'signing_order': 'sequential'
        })
        self._patch(self.client_member_a, 'esignature', {'expiry_days': 30})

        section = self.client_member_a.get(SETTINGS_URL).data['sections']['esignature']
        self.assertEqual(section['expiry_days'], 30)
        self.assertEqual(section['signing_order'], 'sequential')

    def test_unrelated_metadata_is_preserved(self):
        self.tenant_a.metadata = {'billing': {'plan_code': 'ENT-2024'}}
        self.tenant_a.save()

        self._patch(self.client_member_a, 'notifications', {'slack_enabled': True})

        self.tenant_a.refresh_from_db()
        self.assertEqual(self.tenant_a.metadata['billing'], {'plan_code': 'ENT-2024'})

    def test_multi_section_body_is_accepted(self):
        response = self.client_member_a.patch(SETTINGS_URL, {
            'sections': {
                'esignature': {'expiry_days': 14},
                'audit_compliance': {'audit_retention_days': 730},
            }
        }, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data['updated_sections'], ['audit_compliance', 'esignature']
        )

    def test_unknown_section_is_rejected(self):
        response = self._patch(self.client_member_a, 'nonexistent', {'x': 1})
        self.assertEqual(response.status_code, 400)
        self.assertIn('Unknown settings section', str(response.data))

    def test_unknown_field_is_rejected(self):
        response = self._patch(self.client_member_a, 'esignature', {'not_a_field': 1})
        self.assertEqual(response.status_code, 400)
        self.assertIn('Unknown field', str(response.data))

    def test_wrong_type_is_rejected(self):
        response = self._patch(self.client_member_a, 'esignature', {'expiry_days': 'soon'})
        self.assertEqual(response.status_code, 400)

    def test_out_of_range_int_is_rejected(self):
        response = self._patch(self.client_member_a, 'ai_review', {'review_sensitivity': 500})
        self.assertEqual(response.status_code, 400)

    def test_empty_body_is_rejected(self):
        response = self.client_member_a.patch(SETTINGS_URL, {}, format='json')
        self.assertEqual(response.status_code, 400)

    def test_a_rejected_payload_writes_nothing(self):
        self._patch(self.client_member_a, 'esignature', {'expiry_days': 14})
        response = self.client_member_a.patch(SETTINGS_URL, {
            'sections': {
                'esignature': {'expiry_days': 30},
                'ai_review': {'review_sensitivity': 9999},  # invalid
            }
        }, format='json')
        self.assertEqual(response.status_code, 400)

        section = self.client_member_a.get(SETTINGS_URL).data['sections']['esignature']
        self.assertEqual(section['expiry_days'], 14)

    def test_blank_company_name_is_a_400_not_a_conflict(self):
        """`TenantModel.name` is NOT NULL, so a cleared company name would hit
        the database constraint and be misreported as a uniqueness clash."""
        response = self._patch(
            self.client_member_a, 'organization', {'company_name': '   '}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('Company name is required', str(response.data))
        self.tenant_a.refresh_from_db()
        self.assertEqual(self.tenant_a.name, 'Acme Corp')

    def test_company_name_is_trimmed(self):
        self._patch(self.client_member_a, 'organization', {'company_name': '  Acme  '})
        self.tenant_a.refresh_from_db()
        self.assertEqual(self.tenant_a.name, 'Acme')

    def test_duplicate_company_name_is_a_conflict_not_a_500(self):
        response = self._patch(
            self.client_member_a, 'organization', {'company_name': 'Globex Ltd'}
        )
        self.assertEqual(response.status_code, 409)
        self.tenant_a.refresh_from_db()
        self.assertEqual(self.tenant_a.name, 'Acme Corp')


class TenantSettingsIsolationTests(TenantSettingsTestCase):
    """A caller may only ever reach their own tenant's settings."""

    def test_each_tenant_sees_only_its_own_settings(self):
        self._patch(self.client_member_a, 'esignature', {'expiry_days': 21})
        self._patch(self.client_member_b, 'esignature', {'expiry_days': 7})

        a = self.client_member_a.get(SETTINGS_URL).data
        b = self.client_member_b.get(SETTINGS_URL).data

        self.assertEqual(a['tenant_id'], str(self.tenant_a.id))
        self.assertEqual(b['tenant_id'], str(self.tenant_b.id))
        self.assertEqual(a['sections']['esignature']['expiry_days'], 21)
        self.assertEqual(b['sections']['esignature']['expiry_days'], 7)

    def test_a_tenant_id_in_the_body_is_ignored_not_honoured(self):
        """The only tenant a write can reach is the caller's own.

        The endpoint takes no tenant id anywhere, so a client that smuggles one
        into the body must not move the write to another tenant. `tenant_id` is
        not a declared settings field, so it is rejected outright - and either
        way tenant B's row is untouched.
        """
        response = self.client_member_a.patch(SETTINGS_URL, {
            'tenant_id': str(self.tenant_b.id),
            'section': 'esignature',
            'values': {'expiry_days': 99},
        }, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['tenant_id'], str(self.tenant_a.id))

        self.tenant_b.refresh_from_db()
        self.assertEqual(self.tenant_b.metadata.get('settings', {}), {})
        self.tenant_a.refresh_from_db()
        self.assertEqual(
            self.tenant_a.metadata['settings']['esignature']['expiry_days'], 99
        )

    def test_cross_tenant_field_injection_is_rejected(self):
        response = self._patch(
            self.client_member_a, 'esignature',
            {'expiry_days': 14, 'tenant_id': str(self.tenant_b.id)},
        )
        self.assertEqual(response.status_code, 400)

    def test_the_tenant_collection_is_not_routed(self):
        """No route enumerates, creates or deletes tenants.

        `TenantViewSet` is a `ModelViewSet` over every tenant row with a bare
        `IsAuthenticated`; routing it would have let any member list, mutate
        and destroy other organizations. It stays unrouted.
        """
        for url in ('/api/v1/tenants/', f'/api/v1/tenants/{self.tenant_b.id}/'):
            with self.subTest(url=url):
                self.assertEqual(self.client_member_a.get(url).status_code, 404)
        self.assertEqual(
            self.client_member_a.delete(f'/api/v1/tenants/{self.tenant_b.id}/').status_code,
            404,
        )
        self.assertEqual(
            self.client_member_a.post('/api/v1/tenants/', {'name': 'x'}, format='json').status_code,
            404,
        )


class TenantSettingsAuthorizationTests(TenantSettingsTestCase):
    def test_any_member_may_read_the_role_matrix(self):
        response = self.client_member_a.get(SETTINGS_URL)
        self.assertEqual(response.status_code, 200)
        self.assertIn('user_access', response.data['sections'])
        self.assertFalse(response.data['can_write_admin_sections'])

    def test_non_admin_cannot_write_the_role_matrix(self):
        response = self._patch(self.client_member_a, 'user_access', {
            'permissions': {'Manage users': {'Viewer': True}},
        })
        self.assertEqual(response.status_code, 403)
        self.tenant_a.refresh_from_db()
        self.assertEqual(self.tenant_a.metadata.get('settings', {}), {})

    def test_admin_may_write_the_role_matrix(self):
        response = self._patch(self.client_admin_a, 'user_access', {
            'permissions': {
                'Manage users': {'Admin': True, 'Viewer': False},
            },
            'mfa_enforced': True,
            'session_timeout_minutes': 120,
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['can_write_admin_sections'])

        section = self.client_admin_a.get(SETTINGS_URL).data['sections']['user_access']
        self.assertEqual(section['permissions']['Manage users']['Admin'], True)
        self.assertEqual(section['session_timeout_minutes'], 120)

    def test_a_mixed_body_containing_an_admin_section_is_refused_whole(self):
        response = self.client_member_a.patch(SETTINGS_URL, {
            'sections': {
                'esignature': {'expiry_days': 30},
                'user_access': {'mfa_enforced': False},
            }
        }, format='json')
        self.assertEqual(response.status_code, 403)

        self.tenant_a.refresh_from_db()
        self.assertEqual(self.tenant_a.metadata.get('settings', {}), {})
