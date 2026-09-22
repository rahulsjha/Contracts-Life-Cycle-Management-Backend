"""Regression tests for the contract editor content endpoint and /contracts/recent/.

Covers four defects:

  1. `PATCH /api/v1/contracts/{id}/content/` raised `UnboundLocalError` (HTTP 500)
     whenever the `client_updated_at_ms` staleness guard tripped, because the
     guard's return statement referenced a name only bound on the GET branch.
  2. `GET  /api/v1/contracts/{id}/content/` rewrote the row (truncating
     `rendered_text` to 20k and dropping `rendered_html`) when `editor_r2_key`
     was absent. A read must not mutate the document.
  3. `GET  /api/v1/contracts/recent/` serialized every field including
     `metadata` and the `signed_pdf` binary column, and accepted an
     unvalidated `limit`.
  4. `GET  /api/v1/contracts/{id}/` spent one round trip per serializer method
     field (`latest_version`, `owner_name`) on top of the row fetch.
"""

import json
import uuid
from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from authentication.models import User
from contracts.models import Contract, ContractVersion


def _writes(captured_queries):
    """The INSERT/UPDATE/DELETE statements in a CaptureQueriesContext."""
    out = []
    for q in captured_queries:
        head = q['sql'].strip().lstrip('(').upper()
        if head.startswith(('INSERT', 'UPDATE', 'DELETE')):
            out.append(q['sql'])
    return out


class EditorContentTestBase(TestCase):
    def setUp(self):
        self.tenant_id = uuid.uuid4()
        self.user = User.objects.create_user(
            email='editor@example.com',
            password='pass1234',
            first_name='Edith',
            last_name='Editor',
            tenant_id=self.tenant_id,
            is_staff=True,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _contract(self, **metadata):
        return Contract.objects.create(
            tenant_id=self.tenant_id,
            title='Editable contract',
            created_by=self.user.user_id,
            metadata=metadata,
        )


class StaleAutosaveTests(EditorContentTestBase):
    """Defect 1: a stale autosave must not be a 500."""

    def test_stale_patch_does_not_500(self):
        contract = self._contract(
            rendered_text='server side text',
            editor_client_updated_at_ms=2_000_000_000_000,
            editor_server_updated_at_ms=2_000_000_000_000,
        )

        with mock.patch('contracts.views.R2StorageService'):
            res = self.client.patch(
                f'/api/v1/contracts/{contract.id}/content/',
                data=json.dumps({
                    'rendered_text': 'a stale tab is trying to save this',
                    'rendered_html': '<p>a stale tab is trying to save this</p>',
                    # Older than what the server already has -> staleness guard.
                    'client_updated_at_ms': 1_000_000_000_000,
                }),
                content_type='application/json',
            )

        self.assertNotEqual(
            res.status_code, 500,
            msg='stale autosave raised UnboundLocalError instead of returning a response',
        )
        self.assertLess(res.status_code, 500)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(str(body['id']), str(contract.id))

    def test_stale_patch_does_not_overwrite_server_content(self):
        contract = self._contract(
            rendered_text='server side text',
            editor_client_updated_at_ms=2_000_000_000_000,
        )

        with mock.patch('contracts.views.R2StorageService'):
            self.client.patch(
                f'/api/v1/contracts/{contract.id}/content/',
                data=json.dumps({
                    'rendered_text': 'stale',
                    'client_updated_at_ms': 1_000_000_000_000,
                }),
                content_type='application/json',
            )

        contract.refresh_from_db()
        self.assertEqual(contract.metadata.get('rendered_text'), 'server side text')
        self.assertEqual(
            contract.metadata.get('editor_client_updated_at_ms'), 2_000_000_000_000
        )


class ContentGetIsReadOnlyTests(EditorContentTestBase):
    """Defect 2: opening a legacy contract must not rewrite it."""

    HTML = '<h1>Master Services Agreement</h1><p><b>1.</b> Scope of work.</p>'

    def test_get_content_issues_no_writes(self):
        contract = self._contract(
            rendered_text='Master Services Agreement\n1. Scope of work.',
            rendered_html=self.HTML,
        )
        self.assertNotIn('editor_r2_key', contract.metadata)

        with mock.patch('contracts.views.R2StorageService') as r2:
            with CaptureQueriesContext(connection) as ctx:
                res = self.client.get(f'/api/v1/contracts/{contract.id}/content/')
            put_calls = r2.return_value.put_text.call_args_list

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            _writes(ctx.captured_queries), [],
            msg='GET /content/ wrote to the database',
        )
        self.assertEqual(
            list(put_calls), [],
            msg='GET /content/ uploaded a snapshot to R2 on the read path',
        )

    def test_get_content_preserves_rendered_html(self):
        long_text = 'x' * 25_000
        contract = self._contract(rendered_text=long_text, rendered_html=self.HTML)

        with mock.patch('contracts.views.R2StorageService'):
            res = self.client.get(f'/api/v1/contracts/{contract.id}/content/')

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['rendered_html'], self.HTML)
        self.assertEqual(len(res.json()['rendered_text']), 25_000)

        contract.refresh_from_db()
        self.assertEqual(
            contract.metadata.get('rendered_html'), self.HTML,
            msg='GET /content/ dropped rendered_html from the row',
        )
        self.assertEqual(
            len(contract.metadata.get('rendered_text') or ''), 25_000,
            msg='GET /content/ truncated rendered_text on the row',
        )
        self.assertNotIn('editor_r2_key', contract.metadata)


class RecentEndpointTests(EditorContentTestBase):
    """Defect 3: payload size and `limit` validation."""

    def _bulky_contract(self, title='Recent contract'):
        return self._contract_with_title(title)

    def _contract_with_title(self, title):
        return Contract.objects.create(
            tenant_id=self.tenant_id,
            title=title,
            created_by=self.user.user_id,
            metadata={
                'rendered_text': 'y' * 4000,
                'rendered_html': '<p>' + ('z' * 4000) + '</p>',
                'editor_preview_text': 'w' * 900,
                'editor_content_sha256': 'a' * 64,
            },
        )

    def test_dashboard_fields_present(self):
        self._bulky_contract()
        res = self.client.get('/api/v1/contracts/recent/')
        self.assertEqual(res.status_code, 200)
        rows = res.json()
        self.assertEqual(len(rows), 1)
        for field in ('id', 'title', 'status', 'created_at', 'created_by_name'):
            self.assertIn(field, rows[0], msg=f'dashboard field {field!r} disappeared')
        self.assertEqual(rows[0]['created_by_name'], 'Edith Editor')

    def test_recent_payload_size(self):
        for i in range(5):
            self._bulky_contract(f'Recent {i}')
        res = self.client.get('/api/v1/contracts/recent/')
        self.assertEqual(res.status_code, 200)
        size = len(json.dumps(res.json()).encode('utf-8'))
        print(f'\n[measure] /contracts/recent/ 5 rows -> {size} bytes')

    def test_recent_query_count(self):
        for i in range(5):
            self._bulky_contract(f'Recent {i}')
        with CaptureQueriesContext(connection) as ctx:
            res = self.client.get('/api/v1/contracts/recent/')
        self.assertEqual(res.status_code, 200)
        print(f'\n[measure] /contracts/recent/ queries -> {len(ctx.captured_queries)}')

    def test_limit_garbage_is_400(self):
        self._bulky_contract()
        res = self.client.get('/api/v1/contracts/recent/?limit=abc')
        self.assertEqual(res.status_code, 400, msg=f'got {res.status_code}')

    def test_limit_negative_is_400(self):
        self._bulky_contract()
        res = self.client.get('/api/v1/contracts/recent/?limit=-1')
        self.assertEqual(res.status_code, 400, msg=f'got {res.status_code}')

    def test_limit_zero_is_400(self):
        self._bulky_contract()
        res = self.client.get('/api/v1/contracts/recent/?limit=0')
        self.assertEqual(res.status_code, 400, msg=f'got {res.status_code}')

    def test_limit_huge_is_clamped(self):
        for i in range(3):
            self._bulky_contract(f'Recent {i}')
        with CaptureQueriesContext(connection) as ctx:
            res = self.client.get('/api/v1/contracts/recent/?limit=100000')
        self.assertEqual(res.status_code, 200)
        self.assertLessEqual(len(res.json()), 100)
        # Assert the clamp reached the database, not just that nothing crashed:
        # with only 3 rows present, a row count alone proves nothing.
        contract_sql = [q['sql'] for q in ctx.captured_queries if 'FROM "contracts"' in q['sql']]
        self.assertTrue(contract_sql)
        self.assertIn('LIMIT 100', contract_sql[0])
        self.assertNotIn('LIMIT 100000', contract_sql[0])

    def test_limit_valid_is_honoured(self):
        for i in range(5):
            self._bulky_contract(f'Recent {i}')
        res = self.client.get('/api/v1/contracts/recent/?limit=2')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.json()), 2)


class ContractDetailQueryCountTests(EditorContentTestBase):
    """Defect 4: `/contracts/{id}/` must not pay a round trip per method field."""

    def _detail_contract(self, with_version=True):
        contract = self._contract(note='small')
        if with_version:
            for n in (1, 2):
                ContractVersion.objects.create(
                    contract=contract,
                    version_number=n,
                    r2_key=f'{self.tenant_id}/contracts/{contract.id}/v{n}.docx',
                    template_id=uuid.uuid4(),
                    template_version=1,
                    change_summary=f'version {n}',
                    created_by=self.user.user_id,
                    file_size=1234,
                    file_hash='b' * 64,
                )
        return contract

    def test_detail_query_count(self):
        contract = self._detail_contract()
        with CaptureQueriesContext(connection) as ctx:
            res = self.client.get(f'/api/v1/contracts/{contract.id}/')
        self.assertEqual(res.status_code, 200)
        size = len(json.dumps(res.json()).encode('utf-8'))
        print(f'\n[measure] /contracts/{{id}}/ queries -> {len(ctx.captured_queries)}, '
              f'bytes -> {size}')
        for q in ctx.captured_queries:
            print('   ', q['sql'][:160])

    def test_detail_latest_version_and_owner_are_correct(self):
        contract = self._detail_contract()
        res = self.client.get(f'/api/v1/contracts/{contract.id}/')
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body['owner_name'], 'Edith Editor')
        self.assertIsNotNone(body['latest_version'])
        self.assertEqual(body['latest_version']['version_number'], 2)
        self.assertEqual(body['latest_version']['change_summary'], 'version 2')
        self.assertEqual(str(body['latest_version']['contract']), str(contract.id))
        self.assertEqual(body['latest_version']['file_size'], 1234)
        self.assertEqual(body['latest_version']['file_hash'], 'b' * 64)
        self.assertIn('created_at', body['latest_version'])
        self.assertIn('r2_key', body['latest_version'])
        self.assertIn('template_id', body['latest_version'])
        self.assertIn('template_version', body['latest_version'])
        self.assertIn('id', body['latest_version'])

    def test_detail_without_versions_returns_null(self):
        contract = self._detail_contract(with_version=False)
        res = self.client.get(f'/api/v1/contracts/{contract.id}/')
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.json()['latest_version'])
