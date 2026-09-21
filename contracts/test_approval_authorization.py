"""Tests for the two approval-lifecycle defects fixed alongside them.

Defect 1 - `rejected` was a dead end.
    `POST /contracts/<id>/submit/` only accepted `draft`, and nothing anywhere
    moved a contract from `rejected` back to `draft`. The fix lets `submit/`
    accept `rejected` as a resubmission, which starts a new review round and
    retires the previous round's approval records so a stale approval cannot
    count toward the new one.

Defect 2 - no approver authorisation on `decide/`.
    Any authenticated member of the tenant could approve or reject anything.
    `decide/` now requires the caller to be a designated approver (named in
    `Contract.current_approvers`, or holding a pending `approvals.ApprovalModel`
    row for the contract) or admin-like, and answers 403 otherwise. A contract
    with *no* designated approver stays open to the tenant on purpose - see
    `ContractsWithNoDesignatedApproverTests`. `submit/` designates approvers
    server-side now; that path is covered in
    `contracts/test_submit_designates_approvers.py`.

Everything runs on in-memory SQLite. `ContractViewSet.get_queryset` no longer
needs special handling there - `_approver_scope_q` substitutes an equivalent
membership test on backends without jsonb containment - but these endpoints are
plain `APIView`s using `get_object_or_404` rather than `ContractViewSet`, so
they do not go through that scope at all.
"""

import uuid

from django.test import TestCase
from rest_framework.test import APIClient

from approvals.models import ApprovalModel
from authentication.models import User
from contracts.models import Contract, WorkflowLog


class ApprovalLifecycleTestCase(TestCase):
    """Shared fixtures: one tenant, an author, an approver, a bystander."""

    def setUp(self):
        self.tenant_id = uuid.uuid4()

        self.author = User.objects.create_user(
            email='author@example.com', password='pass1234', tenant_id=self.tenant_id
        )
        self.approver = User.objects.create_user(
            email='approver@example.com', password='pass1234', tenant_id=self.tenant_id
        )
        self.bystander = User.objects.create_user(
            email='bystander@example.com', password='pass1234', tenant_id=self.tenant_id
        )
        self.admin = User.objects.create_user(
            email='admin@example.com',
            password='pass1234',
            tenant_id=self.tenant_id,
            is_staff=True,
        )
        self.outsider = User.objects.create_user(
            email='outsider@example.com', password='pass1234', tenant_id=uuid.uuid4()
        )

        self.author_client = self._client(self.author)
        self.approver_client = self._client(self.approver)
        self.bystander_client = self._client(self.bystander)
        self.admin_client = self._client(self.admin)
        self.outsider_client = self._client(self.outsider)

    def _client(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def _make_contract(self, status_value='draft', approvers=None, **extra):
        return Contract.objects.create(
            tenant_id=self.tenant_id,
            title='Approval lifecycle contract',
            created_by=self.author.user_id,
            status=status_value,
            current_approvers=list(approvers or []),
            **extra,
        )

    def _submit(self, client, contract):
        return client.post(f'/api/v1/contracts/{contract.id}/submit/', {}, format='json')

    def _decide(self, client, contract, decision='approve', **body):
        payload = {'contract_id': str(contract.id), 'decision': decision}
        payload.update(body)
        return client.post(
            f'/api/v1/contracts/{contract.id}/decide/', payload, format='json'
        )


# ===========================================================================
# Defect 1: a rejected contract can re-enter review
# ===========================================================================

class RejectedContractResubmissionTests(ApprovalLifecycleTestCase):

    def test_rejected_contract_can_be_resubmitted(self):
        contract = self._make_contract('rejected')

        res = self._submit(self.author_client, contract)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['status'], 'pending')
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'pending')

    def test_resubmission_is_logged_distinctly_from_a_first_submission(self):
        contract = self._make_contract('draft')

        self._submit(self.author_client, contract)
        contract.refresh_from_db()
        self._decide(self.author_client, contract, 'reject')
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'rejected')

        self._submit(self.author_client, contract)

        self.assertEqual(
            WorkflowLog.objects.filter(contract=contract, action='submitted').count(), 1
        )
        resubmitted = WorkflowLog.objects.filter(
            contract=contract, action='resubmitted'
        )
        self.assertEqual(resubmitted.count(), 1)
        log = resubmitted.first()
        self.assertEqual(log.metadata['previous_status'], 'rejected')
        self.assertEqual(log.metadata['review_round'], 2)

    def test_stale_approval_from_previous_round_does_not_count(self):
        """A round-1 `approved` row must not be counted toward round 2."""
        contract = self._make_contract('rejected')

        stale_approved = ApprovalModel.objects.create(
            tenant_id=self.tenant_id,
            entity_type='contract',
            entity_id=contract.id,
            requester_id=self.author.user_id,
            approver_id=self.approver.user_id,
            status='approved',
        )
        stale_pending = ApprovalModel.objects.create(
            tenant_id=self.tenant_id,
            entity_type='contract',
            entity_id=contract.id,
            requester_id=self.author.user_id,
            approver_id=self.approver.user_id,
            status='pending',
        )

        res = self._submit(self.author_client, contract)
        self.assertEqual(res.status_code, 200)

        stale_approved.refresh_from_db()
        stale_pending.refresh_from_db()
        self.assertEqual(stale_approved.status, 'expired')
        self.assertEqual(stale_pending.status, 'expired')
        self.assertEqual(
            ApprovalModel.objects.filter(
                entity_type='contract', entity_id=contract.id, status='approved'
            ).count(),
            0,
        )

        log = WorkflowLog.objects.get(contract=contract, action='resubmitted')
        self.assertEqual(log.metadata['superseded_approvals'], 2)
        # The two stale rows named the same approver, so exactly one fresh
        # pending row is issued for the new round.
        self.assertEqual(log.metadata['reissued_approvals'], 1)
        fresh = ApprovalModel.objects.filter(
            entity_type='contract', entity_id=contract.id, status='pending'
        )
        self.assertEqual(fresh.count(), 1)
        self.assertEqual(fresh.first().approver_id, self.approver.user_id)

    def test_resubmission_clears_the_stale_is_approved_flag(self):
        """The parallel `is_approved` track must not survive a new round."""
        contract = self._make_contract(
            'rejected',
            is_approved=True,
            approved_by=self.approver.user_id,
        )

        self._submit(self.author_client, contract)

        contract.refresh_from_db()
        self.assertEqual(contract.status, 'pending')
        self.assertFalse(contract.is_approved)
        self.assertIsNone(contract.approved_by)
        self.assertIsNone(contract.approved_at)

    def test_approvals_for_other_contracts_are_untouched(self):
        contract = self._make_contract('rejected')
        other = self._make_contract('pending')

        other_approval = ApprovalModel.objects.create(
            tenant_id=self.tenant_id,
            entity_type='contract',
            entity_id=other.id,
            requester_id=self.author.user_id,
            approver_id=self.approver.user_id,
            status='approved',
        )

        self._submit(self.author_client, contract)

        other_approval.refresh_from_db()
        self.assertEqual(other_approval.status, 'approved')

    def test_a_first_submission_supersedes_nothing(self):
        contract = self._make_contract('draft')

        self._submit(self.author_client, contract)

        log = WorkflowLog.objects.get(contract=contract, action='submitted')
        self.assertEqual(log.metadata['superseded_approvals'], 0)
        self.assertEqual(log.metadata['review_round'], 1)
        self.assertEqual(log.metadata['previous_status'], 'draft')

    def test_full_reject_resubmit_approve_round_trip(self):
        contract = self._make_contract('draft')

        self.assertEqual(self._submit(self.author_client, contract).status_code, 200)
        self.assertEqual(
            self._decide(self.author_client, contract, 'reject').status_code, 200
        )
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'rejected')

        self.assertEqual(self._submit(self.author_client, contract).status_code, 200)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'pending')

        self.assertEqual(
            self._decide(self.author_client, contract, 'approve').status_code, 200
        )
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'approved')

    def test_submit_still_rejects_pending_approved_and_executed(self):
        for status_value in ('pending', 'approved', 'executed'):
            with self.subTest(status=status_value):
                contract = self._make_contract(status_value)
                res = self._submit(self.author_client, contract)
                self.assertEqual(res.status_code, 400)
                contract.refresh_from_db()
                self.assertEqual(contract.status, status_value)

    def test_resubmission_still_refuses_a_cross_tenant_caller(self):
        contract = self._make_contract('rejected')

        res = self._submit(self.outsider_client, contract)

        self.assertEqual(res.status_code, 404)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'rejected')


# ===========================================================================
# Defect 2: only approvers may decide
# ===========================================================================

class DecideAuthorizationViaCurrentApproversTests(ApprovalLifecycleTestCase):
    """`Contract.current_approvers` designates the approver."""

    def test_designated_approver_can_approve(self):
        contract = self._make_contract(
            'pending', approvers=[str(self.approver.user_id)]
        )

        res = self._decide(self.approver_client, contract, 'approve')

        self.assertEqual(res.status_code, 200)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'approved')
        log = WorkflowLog.objects.get(contract=contract, action='approved')
        self.assertEqual(log.metadata['authorization'], 'designated_approver')

    def test_designated_approver_can_reject(self):
        contract = self._make_contract(
            'pending', approvers=[str(self.approver.user_id)]
        )

        res = self._decide(self.approver_client, contract, 'reject')

        self.assertEqual(res.status_code, 200)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'rejected')

    def test_random_tenant_member_gets_403(self):
        contract = self._make_contract(
            'pending', approvers=[str(self.approver.user_id)]
        )

        res = self._decide(self.bystander_client, contract, 'approve')

        self.assertEqual(res.status_code, 403)
        self.assertIn('not an approver', res.json()['error'])
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'pending')
        self.assertFalse(WorkflowLog.objects.filter(contract=contract).exists())

    def test_author_who_is_not_an_approver_gets_403(self):
        """Separation of duties: the author cannot self-approve once someone
        else has been designated."""
        contract = self._make_contract(
            'pending', approvers=[str(self.approver.user_id)]
        )

        res = self._decide(self.author_client, contract, 'approve')

        self.assertEqual(res.status_code, 403)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'pending')

    def test_admin_like_caller_can_always_decide(self):
        contract = self._make_contract(
            'pending', approvers=[str(self.approver.user_id)]
        )

        res = self._decide(self.admin_client, contract, 'approve')

        self.assertEqual(res.status_code, 200)
        log = WorkflowLog.objects.get(contract=contract, action='approved')
        self.assertEqual(log.metadata['authorization'], 'admin')

    def test_cross_tenant_caller_still_gets_404_not_403(self):
        contract = self._make_contract(
            'pending', approvers=[str(self.outsider.user_id)]
        )

        res = self._decide(self.outsider_client, contract, 'approve')

        self.assertEqual(res.status_code, 404)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'pending')

    def test_approver_entries_may_be_dicts(self):
        """`ContractSubmitView` writes bare ids, but the column predates
        that writer, so tolerate the obvious richer shape as well."""
        contract = self._make_contract(
            'pending',
            approvers=[{'user_id': str(self.approver.user_id), 'step': 'legal'}],
        )

        self.assertEqual(
            self._decide(self.approver_client, contract, 'approve').status_code, 200
        )

    def test_denied_decision_is_refused_even_when_status_is_wrong(self):
        """403 is answered before the status check, so a bystander learns
        nothing extra about the contract."""
        contract = self._make_contract(
            'draft', approvers=[str(self.approver.user_id)]
        )

        res = self._decide(self.bystander_client, contract, 'approve')

        self.assertEqual(res.status_code, 403)


class DecideAuthorizationViaApprovalRowsTests(ApprovalLifecycleTestCase):
    """A pending `approvals.ApprovalModel` row also designates an approver."""

    def _approval(self, contract, approver_id, status_value='pending'):
        return ApprovalModel.objects.create(
            tenant_id=self.tenant_id,
            entity_type='contract',
            entity_id=contract.id,
            requester_id=self.author.user_id,
            approver_id=approver_id,
            status=status_value,
        )

    def test_holder_of_a_pending_approval_row_can_decide(self):
        contract = self._make_contract('pending')
        self._approval(contract, self.approver.user_id)

        res = self._decide(self.approver_client, contract, 'approve')

        self.assertEqual(res.status_code, 200)
        log = WorkflowLog.objects.get(contract=contract, action='approved')
        self.assertEqual(log.metadata['authorization'], 'designated_approver')

    def test_other_tenant_member_gets_403_when_a_row_designates_someone_else(self):
        contract = self._make_contract('pending')
        self._approval(contract, self.approver.user_id)

        res = self._decide(self.bystander_client, contract, 'approve')

        self.assertEqual(res.status_code, 403)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'pending')

    def test_unassigned_approval_slot_is_open_to_the_tenant(self):
        """`WorkflowEngine.approve` treats a NULL `approver_id` as unassigned
        and lets anyone action it; `decide/` matches that."""
        contract = self._make_contract('pending')
        self._approval(contract, None)

        res = self._decide(self.bystander_client, contract, 'approve')

        self.assertEqual(res.status_code, 200)
        log = WorkflowLog.objects.get(contract=contract, action='approved')
        self.assertEqual(log.metadata['authorization'], 'unassigned_approval_slot')

    def test_resubmission_reissues_the_designation_for_the_new_round(self):
        """Expiring the old row must not silently un-designate the approver."""
        contract = self._make_contract('rejected')
        old_row = self._approval(contract, self.approver.user_id, 'approved')

        self._submit(self.author_client, contract)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'pending')

        old_row.refresh_from_db()
        self.assertEqual(old_row.status, 'expired')
        new_rows = ApprovalModel.objects.filter(
            entity_type='contract', entity_id=contract.id, status='pending'
        )
        self.assertEqual(new_rows.count(), 1)
        self.assertEqual(new_rows.first().approver_id, self.approver.user_id)

        # The designation survived, so the bystander is still refused...
        self.assertEqual(
            self._decide(self.bystander_client, contract, 'approve').status_code, 403
        )
        # ...and the approver can decide the new round.
        res = self._decide(self.approver_client, contract, 'approve')
        self.assertEqual(res.status_code, 200)
        log = WorkflowLog.objects.get(contract=contract, action='approved')
        self.assertEqual(log.metadata['authorization'], 'designated_approver')

    def test_resubmission_preserves_an_unassigned_slot_as_unassigned(self):
        contract = self._make_contract('rejected')
        self._approval(contract, None)

        self._submit(self.author_client, contract)

        new_rows = ApprovalModel.objects.filter(
            entity_type='contract', entity_id=contract.id, status='pending'
        )
        self.assertEqual(new_rows.count(), 1)
        self.assertIsNone(new_rows.first().approver_id)

        res = self._decide(self.bystander_client, contract, 'approve')
        self.assertEqual(res.status_code, 200)
        log = WorkflowLog.objects.get(contract=contract, action='approved')
        self.assertEqual(log.metadata['authorization'], 'unassigned_approval_slot')

    def test_approval_rows_for_other_entities_do_not_designate(self):
        contract = self._make_contract('pending')
        ApprovalModel.objects.create(
            tenant_id=self.tenant_id,
            entity_type='contract',
            entity_id=uuid.uuid4(),
            requester_id=self.author.user_id,
            approver_id=self.approver.user_id,
            status='pending',
        )

        # Nothing designates an approver for *this* contract.
        res = self._decide(self.bystander_client, contract, 'approve')
        self.assertEqual(res.status_code, 200)
        log = WorkflowLog.objects.get(contract=contract, action='approved')
        self.assertEqual(log.metadata['authorization'], 'no_designated_approvers')


class ContractsWithNoDesignatedApproverTests(ApprovalLifecycleTestCase):
    """The deliberate fallback.

    `ContractSubmitView` designates approvers only when the submit request
    names them or the tenant has configured `contract_config.default_approver_ids`,
    so a contract submitted before that endpoint learned to do so - or submitted
    with neither source available - still has an empty approver set. Refusing
    those would make them permanently undecidable, which is worse than the
    permissiveness being fixed. They stay open to the tenant, and the
    WorkflowLog records why. See
    `contracts/test_submit_designates_approvers.py` for the designated path.
    """

    def test_any_tenant_member_can_decide_an_undesignated_contract(self):
        contract = self._make_contract('pending')

        res = self._decide(self.bystander_client, contract, 'approve')

        self.assertEqual(res.status_code, 200)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'approved')

    def test_fallback_is_recorded_on_the_workflow_log(self):
        contract = self._make_contract('pending')

        self._decide(self.author_client, contract, 'reject')

        log = WorkflowLog.objects.get(contract=contract, action='rejected')
        self.assertEqual(log.metadata['authorization'], 'no_designated_approvers')

    def test_fallback_does_not_cross_tenants(self):
        contract = self._make_contract('pending')

        res = self._decide(self.outsider_client, contract, 'approve')

        self.assertEqual(res.status_code, 404)

    def test_empty_and_falsy_approver_sets_are_treated_as_undesignated(self):
        from contracts.views import _normalize_approver_ids

        for value in ([], None, '', {}, [None], ['', '  ']):
            with self.subTest(current_approvers=value):
                self.assertEqual(_normalize_approver_ids(value), set())


class DecideCommentTests(ApprovalLifecycleTestCase):
    """The reviewer's note is `comments` on the serializer; it used to be read
    as `comment` and silently dropped."""

    def test_reviewer_comment_is_persisted(self):
        contract = self._make_contract('pending')

        self._decide(
            self.author_client, contract, 'reject', comments='Please fix clause 4.'
        )

        log = WorkflowLog.objects.get(contract=contract, action='rejected')
        self.assertEqual(log.comment, 'Please fix clause 4.')

    def test_missing_comment_falls_back_to_the_default(self):
        contract = self._make_contract('pending')

        self._decide(self.author_client, contract, 'approve')

        log = WorkflowLog.objects.get(contract=contract, action='approved')
        self.assertEqual(log.comment, 'Contract approved')
