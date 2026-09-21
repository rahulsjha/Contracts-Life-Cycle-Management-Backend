"""Tests for server-side approver designation on `POST /contracts/<id>/submit/`.

Before this change nothing anywhere wrote `Contract.current_approvers` and
`WorkflowEngine.create_approvals` had no caller, with two consequences:

  * `ContractViewSet.get_queryset` scopes a non-admin to
    `created_by OR current_approvers ∋ me`, so the person asked to approve a
    contract could not open it - `GET /contracts/<id>/` answered 404.
  * `decide/` fell back to "any tenant member may decide", recorded as
    `authorization: no_designated_approvers`.

`submit/` now records the approvers and creates their `ApprovalModel` rows in
the *same transaction* as the status change, so submission is one atomic
operation rather than the client's old two-call (submit, then create the
approval row) sequence that could strand a contract half-submitted.

Everything runs on in-memory SQLite (`USE_REMOTE_DB=false`).
"""

import uuid
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient

from approvals.models import ApprovalModel
from authentication.models import User
from contracts.models import Contract, WorkflowLog
from tenants.models import TenantModel


class SubmitDesignationTestCase(TestCase):
    """One tenant with an author, two approvers, a bystander and an outsider."""

    def setUp(self):
        self.tenant = TenantModel.objects.create(
            name='Acme Corp', domain='acme.test', status='active'
        )
        self.tenant_id = self.tenant.id

        self.author = User.objects.create_user(
            email='author@acme.test', password='pass1234', tenant_id=self.tenant_id
        )
        self.approver = User.objects.create_user(
            email='approver@acme.test', password='pass1234', tenant_id=self.tenant_id
        )
        self.approver2 = User.objects.create_user(
            email='approver2@acme.test', password='pass1234', tenant_id=self.tenant_id
        )
        self.bystander = User.objects.create_user(
            email='bystander@acme.test', password='pass1234', tenant_id=self.tenant_id
        )
        self.outsider = User.objects.create_user(
            email='outsider@globex.test', password='pass1234', tenant_id=uuid.uuid4()
        )

        self.author_client = self._client(self.author)
        self.approver_client = self._client(self.approver)
        self.bystander_client = self._client(self.bystander)

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _make_contract(self, status_value='draft', **extra):
        return Contract.objects.create(
            tenant_id=self.tenant_id,
            title='Designation contract',
            created_by=self.author.user_id,
            status=status_value,
            **extra,
        )

    def _submit(self, client, contract, body=None):
        return client.post(
            f'/api/v1/contracts/{contract.id}/submit/',
            {} if body is None else body,
            format='json',
        )

    def _pending_rows(self, contract):
        return ApprovalModel.objects.filter(
            tenant_id=self.tenant_id,
            entity_type='contract',
            entity_id=contract.id,
            status='pending',
        )

    def _set_tenant_default_approvers(self, ids):
        self.tenant.metadata = {
            'settings': {'contract_config': {'default_approver_ids': [str(i) for i in ids]}}
        }
        self.tenant.save(update_fields=['metadata'])


class SubmitWithRequestedApproversTests(SubmitDesignationTestCase):

    def test_submit_designates_the_requested_approvers(self):
        contract = self._make_contract('draft')

        res = self._submit(self.author_client, contract, {
            'approver_ids': [str(self.approver.user_id), str(self.approver2.user_id)]
        })

        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body['status'], 'pending')
        self.assertEqual(body['approver_source'], 'request')
        self.assertEqual(body['approvals_created'], 2)
        self.assertEqual(
            body['current_approvers'],
            [str(self.approver.user_id), str(self.approver2.user_id)],
        )

        contract.refresh_from_db()
        self.assertEqual(
            contract.current_approvers,
            [str(self.approver.user_id), str(self.approver2.user_id)],
        )
        self.assertEqual(self._pending_rows(contract).count(), 2)

    def test_current_approvers_are_bare_strings(self):
        """`_approver_scope_q` mirrors Postgres jsonb `@>`, which matches only
        top-level strings; a dict entry would not widen the approver's
        queryset in production."""
        contract = self._make_contract('draft')

        self._submit(self.author_client, contract, {
            'approver_ids': [str(self.approver.user_id)]
        })

        contract.refresh_from_db()
        self.assertTrue(
            all(isinstance(entry, str) for entry in contract.current_approvers)
        )

    def test_approval_rows_record_requester_and_approver(self):
        contract = self._make_contract('draft')

        self._submit(self.author_client, contract, {
            'approver_ids': [str(self.approver.user_id)]
        })

        row = self._pending_rows(contract).get()
        self.assertEqual(str(row.approver_id), str(self.approver.user_id))
        self.assertEqual(str(row.requester_id), str(self.author.user_id))
        self.assertEqual(str(row.tenant_id), str(self.tenant_id))
        self.assertEqual(row.entity_type, 'contract')

    def test_duplicate_ids_are_collapsed(self):
        contract = self._make_contract('draft')

        res = self._submit(self.author_client, contract, {
            'approver_ids': [str(self.approver.user_id), str(self.approver.user_id)]
        })

        self.assertEqual(res.json()['approvals_created'], 1)
        self.assertEqual(self._pending_rows(contract).count(), 1)

    def test_cross_tenant_approver_is_rejected(self):
        contract = self._make_contract('draft')

        res = self._submit(self.author_client, contract, {
            'approver_ids': [str(self.outsider.user_id)]
        })

        self.assertEqual(res.status_code, 400)
        self.assertIn(str(self.outsider.user_id), res.json()['invalid_approver_ids'])
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'draft')
        self.assertEqual(self._pending_rows(contract).count(), 0)

    def test_unknown_user_id_is_rejected(self):
        contract = self._make_contract('draft')

        res = self._submit(self.author_client, contract, {
            'approver_ids': [str(uuid.uuid4())]
        })

        self.assertEqual(res.status_code, 400)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'draft')

    def test_malformed_id_is_rejected(self):
        contract = self._make_contract('draft')

        res = self._submit(self.author_client, contract, {'approver_ids': ['nope']})

        self.assertEqual(res.status_code, 400)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'draft')

    def test_explicit_empty_list_clears_the_designation(self):
        """`[]` is an instruction, not an omission: it must not fall back to
        the tenant default."""
        self._set_tenant_default_approvers([self.approver2.user_id])
        contract = self._make_contract(
            'draft', current_approvers=[str(self.approver.user_id)]
        )

        res = self._submit(self.author_client, contract, {'approver_ids': []})

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['approver_source'], 'request')
        self.assertEqual(res.json()['approvals_created'], 0)
        contract.refresh_from_db()
        self.assertEqual(contract.current_approvers, [])


class SubmitBackwardCompatibilityTests(SubmitDesignationTestCase):
    """The existing client posts `{}`; that must keep working."""

    def test_empty_body_still_submits(self):
        contract = self._make_contract('draft')

        res = self._submit(self.author_client, contract)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['status'], 'pending')
        self.assertEqual(res.json()['approver_source'], 'none')
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'pending')

    def test_empty_body_with_no_tenant_default_designates_nobody(self):
        contract = self._make_contract('draft')

        self._submit(self.author_client, contract)

        contract.refresh_from_db()
        self.assertEqual(contract.current_approvers, [])
        self.assertEqual(self._pending_rows(contract).count(), 0)

    def test_response_is_a_superset_of_the_old_body(self):
        contract = self._make_contract('draft')

        body = self._submit(self.author_client, contract).json()

        for key in ('id', 'title', 'status', 'tenant_id'):
            self.assertIn(key, body)

    def test_tenant_default_is_used_when_the_request_is_silent(self):
        self._set_tenant_default_approvers([self.approver.user_id])
        contract = self._make_contract('draft')

        res = self._submit(self.author_client, contract)

        self.assertEqual(res.json()['approver_source'], 'tenant_default')
        contract.refresh_from_db()
        self.assertEqual(contract.current_approvers, [str(self.approver.user_id)])
        self.assertEqual(self._pending_rows(contract).count(), 1)

    def test_request_approvers_win_over_the_tenant_default(self):
        self._set_tenant_default_approvers([self.approver.user_id])
        contract = self._make_contract('draft')

        self._submit(self.author_client, contract, {
            'approver_ids': [str(self.approver2.user_id)]
        })

        contract.refresh_from_db()
        self.assertEqual(contract.current_approvers, [str(self.approver2.user_id)])

    def test_a_malformed_tenant_default_does_not_break_submission(self):
        self.tenant.metadata = {
            'settings': {'contract_config': {'default_approver_ids': 'not-a-list'}}
        }
        self.tenant.save(update_fields=['metadata'])
        contract = self._make_contract('draft')

        res = self._submit(self.author_client, contract)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['approver_source'], 'none')

    def test_a_tenant_default_naming_a_departed_user_is_skipped(self):
        """Stale configuration must not brick every `{}` submit in the tenant.

        The default approver list is configuration, and it goes stale on its own
        the moment a named approver leaves. Refusing the submit then would stop
        the existing client - which sends `{}` - from submitting anything at
        all until an administrator edited the setting. Unresolvable ids are
        skipped and the survivors are used; ids sent in the *request* are still
        validated strictly, because those are input, not configuration.
        """
        self._set_tenant_default_approvers([uuid.uuid4(), self.approver.user_id])
        contract = self._make_contract('draft')

        res = self._submit(self.author_client, contract)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['approver_source'], 'tenant_default')
        contract.refresh_from_db()
        self.assertEqual(contract.current_approvers, [str(self.approver.user_id)])
        self.assertEqual(self._pending_rows(contract).count(), 1)

    def test_a_wholly_stale_tenant_default_falls_back_to_no_designation(self):
        self._set_tenant_default_approvers([uuid.uuid4()])
        contract = self._make_contract('draft')

        res = self._submit(self.author_client, contract)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['approver_source'], 'none')
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'pending')
        self.assertEqual(contract.current_approvers, [])
        self.assertEqual(self._pending_rows(contract).count(), 0)

    def test_a_cross_tenant_id_in_the_tenant_default_is_skipped(self):
        self._set_tenant_default_approvers(
            [self.outsider.user_id, self.approver.user_id]
        )
        contract = self._make_contract('draft')

        self._submit(self.author_client, contract)

        contract.refresh_from_db()
        self.assertEqual(contract.current_approvers, [str(self.approver.user_id)])


class SubmitAtomicityTests(SubmitDesignationTestCase):
    """Status change and approver designation land together or not at all."""

    def test_a_failure_creating_approval_rows_rolls_back_the_status_change(self):
        contract = self._make_contract('draft')

        with patch(
            'contracts.views.ApprovalModel.objects.bulk_create',
            side_effect=RuntimeError('approval store unavailable'),
        ):
            res = self._submit(self.author_client, contract, {
                'approver_ids': [str(self.approver.user_id)]
            })

        self.assertEqual(res.status_code, 500)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'draft')
        self.assertEqual(contract.current_approvers, [])
        self.assertEqual(
            ApprovalModel.objects.filter(entity_id=contract.id).count(), 0
        )
        self.assertFalse(WorkflowLog.objects.filter(contract=contract).exists())

    def test_a_failure_writing_the_workflow_log_rolls_back_the_approvals(self):
        contract = self._make_contract('draft')

        with patch(
            'contracts.views.WorkflowLog.objects.create',
            side_effect=RuntimeError('log store unavailable'),
        ):
            res = self._submit(self.author_client, contract, {
                'approver_ids': [str(self.approver.user_id)]
            })

        self.assertEqual(res.status_code, 500)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'draft')
        self.assertEqual(contract.current_approvers, [])
        self.assertEqual(
            ApprovalModel.objects.filter(entity_id=contract.id).count(), 0
        )


class SubmitResubmissionDesignationTests(SubmitDesignationTestCase):

    def test_resubmission_with_new_approvers_replaces_the_old_round(self):
        contract = self._make_contract('draft')
        self._submit(self.author_client, contract, {
            'approver_ids': [str(self.approver.user_id)]
        })
        contract.refresh_from_db()
        self.approver_client.post(
            f'/api/v1/contracts/{contract.id}/decide/',
            {'decision': 'reject'},
            format='json',
        )
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'rejected')

        res = self._submit(self.author_client, contract, {
            'approver_ids': [str(self.approver2.user_id)]
        })

        self.assertEqual(res.status_code, 200)
        contract.refresh_from_db()
        self.assertEqual(contract.current_approvers, [str(self.approver2.user_id)])
        # Exactly one live row, for the new approver - no re-issued duplicate
        # for the approver who was replaced.
        rows = list(self._pending_rows(contract))
        self.assertEqual(len(rows), 1)
        self.assertEqual(str(rows[0].approver_id), str(self.approver2.user_id))

    def test_resubmission_without_approvers_keeps_the_existing_round_behaviour(self):
        contract = self._make_contract('rejected')
        ApprovalModel.objects.create(
            tenant_id=self.tenant_id,
            entity_type='contract',
            entity_id=contract.id,
            requester_id=self.author.user_id,
            approver_id=self.approver.user_id,
            status='approved',
        )

        res = self._submit(self.author_client, contract)

        self.assertEqual(res.status_code, 200)
        rows = list(self._pending_rows(contract))
        self.assertEqual(len(rows), 1)
        self.assertEqual(str(rows[0].approver_id), str(self.approver.user_id))


class DesignatedApproverCanOpenTheContractTests(SubmitDesignationTestCase):
    """The headline consequence: the approver can now read what they approve."""

    def test_approver_gets_404_before_submission_and_200_after(self):
        contract = self._make_contract('draft')
        url = f'/api/v1/contracts/{contract.id}/'

        self.assertEqual(self.approver_client.get(url).status_code, 404)

        self._submit(self.author_client, contract, {
            'approver_ids': [str(self.approver.user_id)]
        })

        res = self.approver_client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['id'], str(contract.id))

    def test_the_contract_appears_in_the_approvers_list(self):
        contract = self._make_contract('draft')

        self.assertNotIn(
            str(contract.id),
            str(self.approver_client.get('/api/v1/contracts/').json()),
        )

        self._submit(self.author_client, contract, {
            'approver_ids': [str(self.approver.user_id)]
        })

        self.assertIn(
            str(contract.id),
            str(self.approver_client.get('/api/v1/contracts/').json()),
        )

    def test_a_non_approver_still_cannot_open_it(self):
        contract = self._make_contract('draft')
        self._submit(self.author_client, contract, {
            'approver_ids': [str(self.approver.user_id)]
        })

        self.assertEqual(
            self.bystander_client.get(f'/api/v1/contracts/{contract.id}/').status_code,
            404,
        )

    def test_the_designated_approver_decides_on_that_basis(self):
        contract = self._make_contract('draft')
        self._submit(self.author_client, contract, {
            'approver_ids': [str(self.approver.user_id)]
        })

        res = self.approver_client.post(
            f'/api/v1/contracts/{contract.id}/decide/',
            {'decision': 'approve'},
            format='json',
        )

        self.assertEqual(res.status_code, 200)
        log = WorkflowLog.objects.get(contract=contract, action='approved')
        self.assertEqual(log.metadata['authorization'], 'designated_approver')

    def test_a_bystander_can_no_longer_decide_a_designated_contract(self):
        """The `no_designated_approvers` fallback stops applying the moment
        submission designates someone."""
        contract = self._make_contract('draft')
        self._submit(self.author_client, contract, {
            'approver_ids': [str(self.approver.user_id)]
        })

        res = self.bystander_client.post(
            f'/api/v1/contracts/{contract.id}/decide/',
            {'decision': 'approve'},
            format='json',
        )

        self.assertEqual(res.status_code, 403)


class DecideContractIdMismatchTests(SubmitDesignationTestCase):
    """`contract_id` in the body used to be required and then ignored."""

    def _decide(self, client, contract, body):
        return client.post(
            f'/api/v1/contracts/{contract.id}/decide/', body, format='json'
        )

    def test_a_mismatched_contract_id_is_rejected(self):
        contract = self._make_contract('pending')
        other = self._make_contract('pending')

        res = self._decide(self.author_client, contract, {
            'contract_id': str(other.id), 'decision': 'approve'
        })

        self.assertEqual(res.status_code, 400)
        self.assertIn('does not match the URL', res.json()['error'])

    def test_neither_contract_is_touched_by_a_mismatch(self):
        contract = self._make_contract('pending')
        other = self._make_contract('pending')

        self._decide(self.author_client, contract, {
            'contract_id': str(other.id), 'decision': 'approve'
        })

        contract.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(contract.status, 'pending')
        self.assertEqual(other.status, 'pending')
        self.assertFalse(WorkflowLog.objects.exists())

    def test_a_matching_contract_id_is_accepted(self):
        contract = self._make_contract('pending')

        res = self._decide(self.author_client, contract, {
            'contract_id': str(contract.id), 'decision': 'approve'
        })

        self.assertEqual(res.status_code, 200)

    def test_an_omitted_contract_id_is_accepted(self):
        contract = self._make_contract('pending')

        res = self._decide(self.author_client, contract, {'decision': 'approve'})

        self.assertEqual(res.status_code, 200)

    def test_a_mismatch_is_refused_before_authorization_is_considered(self):
        """A caller who would be refused anyway still gets the clearer error."""
        contract = self._make_contract(
            'pending', current_approvers=[str(self.approver.user_id)]
        )

        res = self._decide(self.bystander_client, contract, {
            'contract_id': str(uuid.uuid4()), 'decision': 'approve'
        })

        self.assertEqual(res.status_code, 400)
        self.assertIn('does not match the URL', res.json()['error'])
