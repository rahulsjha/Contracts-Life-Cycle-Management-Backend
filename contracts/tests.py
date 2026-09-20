"""
Tests for contracts app
"""
from django.test import TestCase
from rest_framework.test import APIClient

from authentication.models import User
from contracts.models import Contract


class TemplateBasedDraftingFlowTests(TestCase):
	def setUp(self):
		self.client = APIClient()
		self.user = User.objects.create_user(email='test@example.com', password='pass1234')
		self.client.force_authenticate(user=self.user)

	def test_template_schema_endpoint(self):
		res = self.client.get('/api/v1/templates/files/schema/Mutual_NDA.txt/')
		self.assertEqual(res.status_code, 200)
		payload = res.json()
		self.assertTrue(payload.get('success'))
		self.assertEqual(payload.get('template_type'), 'NDA')
		self.assertIsInstance(payload.get('sections'), list)

	def test_preview_from_file_renders_and_includes_additions(self):
		res = self.client.post(
			'/api/v1/contracts/preview-from-file/',
			{
				'filename': 'Mutual_NDA.txt',
				'structured_inputs': {
					'effective_date': '2026-01-25',
					'disclosing_party_name': 'Acme Corp Inc.',
					'receiving_party_name': 'Stark Industries',
					'jurisdiction_state': 'Delaware',
					'confidentiality_duration_years': '3',
					'breach_penalty_amount': '50000',
				},
				'selected_clauses': [],
				'constraints': [{'name': 'Data Residency', 'value': 'US only'}],
				'custom_clauses': [{'title': 'Non-Solicit', 'content': 'Neither party will solicit employees for 12 months.'}],
			},
			format='json',
		)
		self.assertEqual(res.status_code, 200)
		payload = res.json()
		self.assertTrue(payload.get('success'))
		rendered = payload.get('rendered_text') or ''
		self.assertIn('Acme Corp Inc.', rendered)
		self.assertIn('Stark Industries', rendered)
		self.assertIn('ADDITIONAL CLAUSES & CONSTRAINTS', rendered)
		self.assertIn('Data Residency', rendered)
		self.assertIn('Non-Solicit', rendered)

	def test_generate_from_file_creates_contract(self):
		Contract.objects.all().delete()
		res = self.client.post(
			'/api/v1/contracts/generate-from-file/',
			{
				'filename': 'Mutual_NDA.txt',
				'title': 'Mutual NDA - Acme',
				'structured_inputs': {
					'effective_date': '2026-01-25',
					'disclosing_party_name': 'Acme Corp Inc.',
					'receiving_party_name': 'Stark Industries',
					'jurisdiction_state': 'Delaware',
					'confidentiality_duration_years': '3',
					'breach_penalty_amount': '50000',
				},
				'selected_clauses': [],
				'constraints': [{'name': 'Venue', 'value': 'New Castle County'}],
				'custom_clauses': [{'title': 'Security', 'content': 'Recipient will use reasonable security measures.'}],
			},
			format='json',
		)
		self.assertEqual(res.status_code, 201)
		payload = res.json()
		contract_id = ((payload.get('contract') or {}).get('id'))
		self.assertIsNotNone(contract_id)
		self.assertEqual(Contract.objects.count(), 1)
		contract = Contract.objects.first()
		self.assertEqual(str(contract.tenant_id), str(self.user.tenant_id))
		self.assertEqual(contract.contract_type, 'NDA')
		self.assertIn('rendered_text', contract.metadata or {})


class ContractOwnershipIsolationTests(TestCase):
	def setUp(self):
		self.client = APIClient()
		self.tenant_id = self._new_tenant_id()
		self.user1 = User.objects.create_user(email='u1@example.com', password='pass1234', tenant_id=self.tenant_id)
		self.user2 = User.objects.create_user(email='u2@example.com', password='pass1234', tenant_id=self.tenant_id)

		Contract.objects.all().delete()
		self.contract1 = Contract.objects.create(
			tenant_id=self.tenant_id,
			title='User1 Contract',
			status='draft',
			created_by=self.user1.user_id,
		)
		self.contract2 = Contract.objects.create(
			tenant_id=self.tenant_id,
			title='User2 Contract',
			status='draft',
			created_by=self.user2.user_id,
		)

	def _new_tenant_id(self):
		import uuid
		return uuid.uuid4()

	def test_list_only_returns_my_contracts(self):
		self.client.force_authenticate(user=self.user1)
		res = self.client.get('/api/v1/contracts/')
		self.assertEqual(res.status_code, 200)
		payload = res.json()
		rows = payload
		if isinstance(payload, dict) and isinstance(payload.get('results'), list):
			rows = payload.get('results')
		if isinstance(rows, list) and rows and isinstance(rows[0], str):
			ids = set(rows)
		else:
			ids = {row.get('id') for row in (rows or []) if isinstance(row, dict)}
		self.assertIn(str(self.contract1.id), ids)
		self.assertNotIn(str(self.contract2.id), ids)

	def test_cannot_delete_other_users_contract(self):
		self.client.force_authenticate(user=self.user2)
		res = self.client.delete(f'/api/v1/contracts/{self.contract1.id}/')
		# Should not reveal existence of other users' contracts.
		self.assertIn(res.status_code, (403, 404))
		self.assertTrue(Contract.objects.filter(id=self.contract1.id).exists())

	def test_can_delete_own_contract(self):
		self.client.force_authenticate(user=self.user1)
		res = self.client.delete(f'/api/v1/contracts/{self.contract1.id}/')
		self.assertEqual(res.status_code, 204)
		self.assertFalse(Contract.objects.filter(id=self.contract1.id).exists())


class ContractApproverScopeTests(TestCase):
	"""`ContractViewSet.get_queryset` also shows contracts you are assigned to approve.

	This is the branch that used to be untestable: it compiles to the jsonb
	containment operator `@>` on Postgres, which SQLite cannot execute.
	`contracts.views._approver_scope_q` now substitutes an equivalent
	resolved-in-Python membership test on backends without JSON containment, so
	these assertions run everywhere and mean the same thing on both.
	"""

	def setUp(self):
		import uuid

		self.tenant_id = uuid.uuid4()
		self.author = User.objects.create_user(
			email='author@example.com', password='pass1234', tenant_id=self.tenant_id,
		)
		self.approver = User.objects.create_user(
			email='approver@example.com', password='pass1234', tenant_id=self.tenant_id,
		)
		self.bystander = User.objects.create_user(
			email='bystander@example.com', password='pass1234', tenant_id=self.tenant_id,
		)
		self.client = APIClient()

	def _contract(self, title, approvers):
		return Contract.objects.create(
			tenant_id=self.tenant_id,
			title=title,
			status='pending',
			created_by=self.author.user_id,
			current_approvers=approvers,
		)

	def _listed_ids(self, user):
		self.client.force_authenticate(user=user)
		res = self.client.get('/api/v1/contracts/')
		self.assertEqual(res.status_code, 200)
		payload = res.json()
		rows = payload.get('results') if isinstance(payload, dict) else payload
		return {row['id'] for row in (rows or [])}

	def test_assigned_approver_sees_a_contract_they_did_not_create(self):
		assigned = self._contract('Assigned', [str(self.approver.user_id)])

		self.assertIn(str(assigned.id), self._listed_ids(self.approver))

	def test_bystander_does_not_see_someone_elses_assignment(self):
		assigned = self._contract('Assigned', [str(self.approver.user_id)])

		self.assertNotIn(str(assigned.id), self._listed_ids(self.bystander))

	def test_author_still_sees_their_own_contract_with_no_approvers(self):
		mine = self._contract('Mine', [])

		self.assertIn(str(mine.id), self._listed_ids(self.author))
		self.assertNotIn(str(mine.id), self._listed_ids(self.bystander))

	def test_one_of_several_approvers_matches(self):
		assigned = self._contract(
			'Panel',
			[str(self.bystander.user_id), str(self.approver.user_id)],
		)

		self.assertIn(str(assigned.id), self._listed_ids(self.approver))
		self.assertIn(str(assigned.id), self._listed_ids(self.bystander))

	def test_dict_shaped_entries_do_not_match_on_either_backend(self):
		"""Pins the fallback to `@>` semantics.

		Postgres `current_approvers @> '["<id>"]'` does not match an element of
		the form `{"user_id": "<id>"}`, so the SQLite fallback must not either -
		otherwise the test backend would be more permissive than production.
		"""
		dictish = self._contract('Dict shaped', [{'user_id': str(self.approver.user_id)}])

		self.assertNotIn(str(dictish.id), self._listed_ids(self.approver))

	def test_admin_like_user_sees_the_whole_tenant(self):
		assigned = self._contract('Assigned', [str(self.approver.user_id)])
		admin = User.objects.create_user(
			email='admin@example.com', password='pass1234',
			tenant_id=self.tenant_id, is_staff=True,
		)

		self.assertIn(str(assigned.id), self._listed_ids(admin))

	def test_approver_from_another_tenant_sees_nothing(self):
		import uuid

		assigned = self._contract('Assigned', [str(self.approver.user_id)])
		outsider = User.objects.create_user(
			email='outsider@example.com', password='pass1234', tenant_id=uuid.uuid4(),
		)

		self.assertNotIn(str(assigned.id), self._listed_ids(outsider))
