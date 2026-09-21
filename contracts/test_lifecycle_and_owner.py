"""Tests for the contract owner name and the routed lifecycle transitions.

Covers:
  * `owner_name` on the contract list/detail serializers - resolves to a name,
    falls back to the email local-part, and is never a bare UUID.
  * The batched owner lookup: one user query per response, not one per row.
  * `POST /api/v1/contracts/<uuid>/submit/` and `.../decide/`, which are the only
    code paths that write Contract.status to pending/approved/rejected.
"""

import uuid

from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection
from rest_framework.test import APIClient

from authentication.models import User
from contracts.models import Contract, WorkflowLog
from contracts.serializers import ContractDetailSerializer, ContractListSerializer


UUID_CHARS = set('0123456789abcdefABCDEF-')


def _looks_like_uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, AttributeError, TypeError):
        return False


class ContractOwnerNameTests(TestCase):
    """`owner_name` must always be human-readable, and must never cost N queries."""

    def setUp(self):
        self.tenant_id = uuid.uuid4()
        # is_staff so ContractViewSet._is_admin_like() short-circuits the
        # per-user ownership scope entirely and these tests stay about
        # owner_name / lifecycle rather than visibility.
        self.user = User.objects.create_user(
            email='ada.lovelace@example.com',
            password='pass1234',
            first_name='Ada',
            last_name='Lovelace',
            tenant_id=self.tenant_id,
            is_staff=True,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _make_contract(self, created_by, title='Contract'):
        return Contract.objects.create(
            tenant_id=self.tenant_id,
            title=title,
            created_by=created_by,
        )

    def test_owner_name_is_full_name(self):
        self._make_contract(self.user.user_id, title='Has a named owner')

        res = self.client.get('/api/v1/contracts/')
        self.assertEqual(res.status_code, 200)

        rows = res.json()['results']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['owner_name'], 'Ada Lovelace')

    def test_owner_name_falls_back_to_email_local_part(self):
        nameless = User.objects.create_user(
            email='grace.hopper@example.com',
            password='pass1234',
            tenant_id=self.tenant_id,
        )
        self._make_contract(nameless.user_id, title='Owner has no name set')

        res = self.client.get('/api/v1/contracts/')
        self.assertEqual(res.status_code, 200)

        rows = res.json()['results']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['owner_name'], 'grace.hopper')

    def test_owner_name_is_never_a_uuid(self):
        # created_by points at a user row that does not exist.
        self._make_contract(uuid.uuid4(), title='Orphaned owner')

        res = self.client.get('/api/v1/contracts/')
        self.assertEqual(res.status_code, 200)

        rows = res.json()['results']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['owner_name'], '')
        self.assertFalse(_looks_like_uuid(rows[0]['owner_name']))

    def test_no_row_ever_serializes_a_uuid_as_owner_name(self):
        self._make_contract(self.user.user_id, title='A')
        self._make_contract(uuid.uuid4(), title='B')
        nameless = User.objects.create_user(
            email='alan@example.com', password='pass1234', tenant_id=self.tenant_id
        )
        self._make_contract(nameless.user_id, title='C')

        rows = ContractListSerializer(Contract.objects.all(), many=True).data
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertFalse(
                _looks_like_uuid(row['owner_name']),
                msg=f"owner_name leaked a UUID: {row['owner_name']!r}",
            )
        self.assertEqual(
            sorted(r['owner_name'] for r in rows),
            ['', 'Ada Lovelace', 'alan'],
        )

    def test_owner_lookup_is_batched_to_one_query(self):
        """N contracts by N distinct owners must still be a single user query."""
        owners = [
            User.objects.create_user(
                email=f'owner{i}@example.com',
                password='pass1234',
                first_name=f'Owner{i}',
                last_name='Person',
                tenant_id=self.tenant_id,
            )
            for i in range(5)
        ]
        for i, owner in enumerate(owners):
            self._make_contract(owner.user_id, title=f'Contract {i}')

        with CaptureQueriesContext(connection) as ctx:
            rows = ContractListSerializer(Contract.objects.all(), many=True).data

        self.assertEqual(len(rows), 5)
        user_queries = [q for q in ctx.captured_queries if 'clm_users' in q['sql']]
        self.assertEqual(
            len(user_queries),
            1,
            msg=f'expected 1 batched user query, got {len(user_queries)}: '
                + '\n'.join(q['sql'] for q in user_queries),
        )

    def test_detail_serializer_exposes_owner_name(self):
        contract = self._make_contract(self.user.user_id, title='Detail')
        data = ContractDetailSerializer(contract).data
        self.assertEqual(data['owner_name'], 'Ada Lovelace')
        self.assertFalse(_looks_like_uuid(data['owner_name']))

    def test_detail_endpoint_exposes_owner_name(self):
        contract = self._make_contract(self.user.user_id, title='Detail endpoint')
        res = self.client.get(f'/api/v1/contracts/{contract.id}/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['owner_name'], 'Ada Lovelace')


class ContractLifecycleRouteTests(TestCase):
    """The submit/decide transitions are reachable and actually move `status`."""

    def setUp(self):
        self.tenant_id = uuid.uuid4()
        self.user = User.objects.create_user(
            email='owner@example.com',
            password='pass1234',
            first_name='Owner',
            last_name='One',
            tenant_id=self.tenant_id,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        self.other_tenant_user = User.objects.create_user(
            email='intruder@example.com',
            password='pass1234',
            tenant_id=uuid.uuid4(),
        )
        self.other_client = APIClient()
        self.other_client.force_authenticate(user=self.other_tenant_user)

    def _make_contract(self, status_value='draft'):
        return Contract.objects.create(
            tenant_id=self.tenant_id,
            title='Lifecycle contract',
            created_by=self.user.user_id,
            status=status_value,
        )

    # ---- submit -----------------------------------------------------------

    def test_submit_moves_draft_to_pending(self):
        contract = self._make_contract('draft')

        res = self.client.post(f'/api/v1/contracts/{contract.id}/submit/', {}, format='json')

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['status'], 'pending')
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'pending')
        self.assertTrue(
            WorkflowLog.objects.filter(contract=contract, action='submitted').exists()
        )

    def test_submit_rejects_non_draft(self):
        contract = self._make_contract('pending')
        res = self.client.post(f'/api/v1/contracts/{contract.id}/submit/', {}, format='json')
        self.assertEqual(res.status_code, 400)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'pending')

    def test_submit_rejects_caller_from_another_tenant(self):
        contract = self._make_contract('draft')

        res = self.other_client.post(
            f'/api/v1/contracts/{contract.id}/submit/', {}, format='json'
        )

        self.assertEqual(res.status_code, 404)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'draft')

    def test_submit_requires_authentication(self):
        contract = self._make_contract('draft')
        res = APIClient().post(f'/api/v1/contracts/{contract.id}/submit/', {}, format='json')
        self.assertIn(res.status_code, (401, 403))

    # ---- decide -----------------------------------------------------------

    def test_decide_approve_moves_pending_to_approved(self):
        contract = self._make_contract('pending')

        res = self.client.post(
            f'/api/v1/contracts/{contract.id}/decide/',
            {'contract_id': str(contract.id), 'decision': 'approve'},
            format='json',
        )

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['status'], 'approved')
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'approved')
        self.assertTrue(
            WorkflowLog.objects.filter(contract=contract, action='approved').exists()
        )

    def test_decide_reject_moves_pending_to_rejected(self):
        contract = self._make_contract('pending')

        res = self.client.post(
            f'/api/v1/contracts/{contract.id}/decide/',
            {'contract_id': str(contract.id), 'decision': 'reject'},
            format='json',
        )

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['status'], 'rejected')
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'rejected')
        self.assertTrue(
            WorkflowLog.objects.filter(contract=contract, action='rejected').exists()
        )

    def test_decide_accepts_a_body_without_contract_id(self):
        """Documents the view's contract: `contract_id` in the body is optional.

        It used to be *required* and then never compared against the URL, so
        the URL silently won. Both halves of that are now fixed: the body id
        may be omitted (the URL already carries it), and when it is sent it
        must agree - see `test_decide_rejects_a_mismatched_contract_id`.
        """
        contract = self._make_contract('pending')
        res = self.client.post(
            f'/api/v1/contracts/{contract.id}/decide/',
            {'decision': 'approve'},
            format='json',
        )
        self.assertEqual(res.status_code, 200)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'approved')

    def test_decide_rejects_a_mismatched_contract_id(self):
        contract = self._make_contract('pending')
        other = self._make_contract('pending')

        res = self.client.post(
            f'/api/v1/contracts/{contract.id}/decide/',
            {'contract_id': str(other.id), 'decision': 'approve'},
            format='json',
        )

        self.assertEqual(res.status_code, 400)
        self.assertIn('does not match the URL', res.json()['error'])
        contract.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(contract.status, 'pending')
        self.assertEqual(other.status, 'pending')

    def test_decide_rejects_non_pending(self):
        contract = self._make_contract('draft')
        res = self.client.post(
            f'/api/v1/contracts/{contract.id}/decide/',
            {'contract_id': str(contract.id), 'decision': 'approve'},
            format='json',
        )
        self.assertEqual(res.status_code, 400)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'draft')

    def test_decide_rejects_caller_from_another_tenant(self):
        contract = self._make_contract('pending')

        res = self.other_client.post(
            f'/api/v1/contracts/{contract.id}/decide/',
            {'contract_id': str(contract.id), 'decision': 'approve'},
            format='json',
        )

        self.assertEqual(res.status_code, 404)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'pending')

    def test_full_draft_pending_approved_round_trip(self):
        contract = self._make_contract('draft')

        self.assertEqual(
            self.client.post(f'/api/v1/contracts/{contract.id}/submit/', {}, format='json').status_code,
            200,
        )
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'pending')

        self.assertEqual(
            self.client.post(
                f'/api/v1/contracts/{contract.id}/decide/',
                {'contract_id': str(contract.id), 'decision': 'approve'},
                format='json',
            ).status_code,
            200,
        )
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'approved')
