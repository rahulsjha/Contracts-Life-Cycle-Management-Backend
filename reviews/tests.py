"""Tests for tenant-wide review visibility, review comments and the contract link.

Covers:
  * `ReviewContractViewSet.get_queryset` scoped by tenant only - a same-tenant
    colleague can now open a review they did not upload, a user from another
    tenant still gets nothing, and a caller with no tenant claim gets nothing.
  * The ownership guards kept on the write/destroy paths while reads widened.
  * `ReviewComment` create / list ordering / cross-tenant 404 / non-author delete.
  * The new nullable `ReviewContract.contract` FK, exposed as `contract_id`.
"""

import uuid
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from authentication.jwt_auth import JWTClaimsUser
from authentication.models import User
from contracts.models import Contract
from reviews.models import ReviewComment, ReviewContract


def _make_review(tenant_id, created_by, **kwargs):
    defaults = dict(
        title='Vendor MSA',
        original_filename='vendor_msa.pdf',
        file_type='pdf',
        size_bytes=1024,
        r2_key=f'reviews/{uuid.uuid4()}/vendor_msa.pdf',
        status='ready',
    )
    defaults.update(kwargs)
    return ReviewContract.objects.create(
        tenant_id=tenant_id,
        created_by=created_by,
        **defaults,
    )


class ReviewTenantVisibilityTests(TestCase):
    """Reads are tenant-wide; tenancy is still enforced on every path."""

    def setUp(self):
        self.tenant_id = uuid.uuid4()
        self.uploader = User.objects.create_user(
            email='uploader@example.com', password='pass1234',
            first_name='Uma', last_name='Ploader', tenant_id=self.tenant_id,
        )
        self.colleague = User.objects.create_user(
            email='colleague@example.com', password='pass1234',
            first_name='Carl', last_name='League', tenant_id=self.tenant_id,
        )
        self.outsider = User.objects.create_user(
            email='outsider@example.com', password='pass1234',
            tenant_id=uuid.uuid4(),
        )

        self.review = _make_review(self.tenant_id, self.uploader.user_id)

        self.uploader_client = APIClient()
        self.uploader_client.force_authenticate(user=self.uploader)
        self.colleague_client = APIClient()
        self.colleague_client.force_authenticate(user=self.colleague)
        self.outsider_client = APIClient()
        self.outsider_client.force_authenticate(user=self.outsider)

    def test_colleague_can_list_a_review_they_did_not_upload(self):
        res = self.colleague_client.get('/api/v1/review-contracts/')
        self.assertEqual(res.status_code, 200)
        ids = [row['id'] for row in res.json()['results']]
        self.assertEqual(ids, [str(self.review.id)])

    def test_colleague_can_retrieve_a_review_they_did_not_upload(self):
        res = self.colleague_client.get(f'/api/v1/review-contracts/{self.review.id}/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['id'], str(self.review.id))

    def test_user_from_another_tenant_sees_nothing(self):
        res = self.outsider_client.get('/api/v1/review-contracts/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['results'], [])

        res = self.outsider_client.get(f'/api/v1/review-contracts/{self.review.id}/')
        self.assertEqual(res.status_code, 404)

    def test_missing_tenant_claim_yields_nothing(self):
        tenantless = JWTClaimsUser(
            user_id=str(self.uploader.user_id),
            email='uploader@example.com',
            tenant_id=None,
        )
        client = APIClient()
        client.force_authenticate(user=tenantless)

        res = client.get('/api/v1/review-contracts/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['results'], [])

        res = client.get(f'/api/v1/review-contracts/{self.review.id}/')
        self.assertEqual(res.status_code, 404)

    def test_unauthenticated_gets_no_access(self):
        res = APIClient().get('/api/v1/review-contracts/')
        self.assertIn(res.status_code, (401, 403))


class ReviewWriteGuardTests(TestCase):
    """Widening reads must not widen destructive writes."""

    def setUp(self):
        self.tenant_id = uuid.uuid4()
        self.uploader = User.objects.create_user(
            email='uploader2@example.com', password='pass1234', tenant_id=self.tenant_id,
        )
        self.colleague = User.objects.create_user(
            email='colleague2@example.com', password='pass1234', tenant_id=self.tenant_id,
        )
        self.review = _make_review(self.tenant_id, self.uploader.user_id)

        self.uploader_client = APIClient()
        self.uploader_client.force_authenticate(user=self.uploader)
        self.colleague_client = APIClient()
        self.colleague_client.force_authenticate(user=self.colleague)

    def test_colleague_cannot_delete_someone_elses_review(self):
        res = self.colleague_client.delete(f'/api/v1/review-contracts/{self.review.id}/')
        self.assertEqual(res.status_code, 403)
        self.assertTrue(ReviewContract.objects.filter(pk=self.review.pk).exists())

    def test_uploader_can_delete_own_review(self):
        with patch('reviews.views.R2StorageService'):
            res = self.uploader_client.delete(f'/api/v1/review-contracts/{self.review.id}/')
        self.assertEqual(res.status_code, 204)
        self.assertFalse(ReviewContract.objects.filter(pk=self.review.pk).exists())

    def test_colleague_cannot_patch_someone_elses_review(self):
        res = self.colleague_client.patch(
            f'/api/v1/review-contracts/{self.review.id}/',
            {'title': 'Hijacked'},
            format='multipart',
        )
        self.assertEqual(res.status_code, 403)
        self.review.refresh_from_db()
        self.assertEqual(self.review.title, 'Vendor MSA')

    def test_colleague_cannot_reanalyze_someone_elses_review(self):
        res = self.colleague_client.post(f'/api/v1/review-contracts/{self.review.id}/analyze/')
        self.assertEqual(res.status_code, 403)

    def test_colleague_can_still_accept_a_review(self):
        """Reviewing a colleague's upload is the point of the widening."""
        res = self.colleague_client.post(
            f'/api/v1/review-contracts/{self.review.id}/accept/',
            {'notes': 'Looks fine'},
            format='multipart',
        )
        self.assertEqual(res.status_code, 200)
        self.review.refresh_from_db()
        self.assertEqual(self.review.review_status, 'accepted')
        self.assertEqual(str(self.review.reviewer_id), str(self.colleague.user_id))


class ReviewCommentTests(TestCase):
    def setUp(self):
        self.tenant_id = uuid.uuid4()
        self.uploader = User.objects.create_user(
            email='author@example.com', password='pass1234',
            first_name='Alice', last_name='Author', tenant_id=self.tenant_id,
        )
        self.colleague = User.objects.create_user(
            email='bob.builder@example.com', password='pass1234', tenant_id=self.tenant_id,
        )
        self.outsider = User.objects.create_user(
            email='outsider2@example.com', password='pass1234', tenant_id=uuid.uuid4(),
        )
        self.review = _make_review(self.tenant_id, self.uploader.user_id)

        self.author_client = APIClient()
        self.author_client.force_authenticate(user=self.uploader)
        self.colleague_client = APIClient()
        self.colleague_client.force_authenticate(user=self.colleague)
        self.outsider_client = APIClient()
        self.outsider_client.force_authenticate(user=self.outsider)

        self.url = f'/api/v1/review-contracts/{self.review.id}/comments/'

    def test_create_comment(self):
        res = self.author_client.post(
            self.url,
            {'body': 'Clause 7 needs a cap.', 'anchor_text': '  Clause 7  '},
            format='json',
        )
        self.assertEqual(res.status_code, 201)
        payload = res.json()['comment']
        self.assertEqual(payload['body'], 'Clause 7 needs a cap.')
        # anchor_text is kept verbatim (not trimmed) so the frontend can match it.
        self.assertEqual(payload['anchor_text'], '  Clause 7  ')
        self.assertEqual(payload['author_name'], 'Alice Author')
        self.assertEqual(ReviewComment.objects.count(), 1)

    def test_create_comment_rejects_empty_body(self):
        res = self.author_client.post(self.url, {'body': '   '}, format='json')
        self.assertEqual(res.status_code, 400)

    def test_colleague_can_comment_on_a_review_they_did_not_upload(self):
        res = self.colleague_client.post(
            self.url, {'body': 'Agreed.'}, format='json'
        )
        self.assertEqual(res.status_code, 201)
        # The thread now has two participants - impossible before the widening.
        self.author_client.post(self.url, {'body': 'Thanks.'}, format='json')
        authors = set(ReviewComment.objects.values_list('author_id', flat=True))
        self.assertEqual(
            {str(a) for a in authors},
            {str(self.uploader.user_id), str(self.colleague.user_id)},
        )

    def test_list_comments_is_ordered_oldest_first(self):
        for body in ('first', 'second', 'third'):
            res = self.author_client.post(self.url, {'body': body}, format='json')
            self.assertEqual(res.status_code, 201)

        res = self.colleague_client.get(self.url)
        self.assertEqual(res.status_code, 200)
        bodies = [c['body'] for c in res.json()['comments']]
        self.assertEqual(bodies, ['first', 'second', 'third'])

        created = [c['created_at'] for c in res.json()['comments']]
        self.assertEqual(created, sorted(created))

    def test_cross_tenant_comment_access_is_404(self):
        self.author_client.post(self.url, {'body': 'private'}, format='json')

        self.assertEqual(self.outsider_client.get(self.url).status_code, 404)
        self.assertEqual(
            self.outsider_client.post(self.url, {'body': 'sneaky'}, format='json').status_code,
            404,
        )
        self.assertEqual(ReviewComment.objects.count(), 1)

    def test_non_author_cannot_delete_a_comment(self):
        res = self.author_client.post(self.url, {'body': 'mine'}, format='json')
        comment_id = res.json()['comment']['id']

        res = self.colleague_client.delete(f'{self.url}{comment_id}/')
        self.assertEqual(res.status_code, 403)
        self.assertTrue(ReviewComment.objects.filter(pk=comment_id).exists())

    def test_author_can_delete_own_comment(self):
        res = self.author_client.post(self.url, {'body': 'mine'}, format='json')
        comment_id = res.json()['comment']['id']

        res = self.author_client.delete(f'{self.url}{comment_id}/')
        self.assertEqual(res.status_code, 200)
        self.assertFalse(ReviewComment.objects.filter(pk=comment_id).exists())

    def test_non_author_cannot_edit_a_comment_body(self):
        res = self.author_client.post(self.url, {'body': 'original'}, format='json')
        comment_id = res.json()['comment']['id']

        res = self.colleague_client.patch(
            f'{self.url}{comment_id}/', {'body': 'rewritten'}, format='json'
        )
        self.assertEqual(res.status_code, 403)
        self.assertEqual(ReviewComment.objects.get(pk=comment_id).body, 'original')

    def test_colleague_can_resolve_a_comment(self):
        res = self.author_client.post(self.url, {'body': 'needs action'}, format='json')
        comment_id = res.json()['comment']['id']

        res = self.colleague_client.patch(
            f'{self.url}{comment_id}/', {'resolved': True}, format='json'
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(ReviewComment.objects.get(pk=comment_id).resolved)


class ReviewContractLinkTests(TestCase):
    """The nullable `contract` FK and its `contract_id` representation."""

    def setUp(self):
        self.tenant_id = uuid.uuid4()
        self.user = User.objects.create_user(
            email='linker@example.com', password='pass1234', tenant_id=self.tenant_id,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        self.contract = Contract.objects.create(
            tenant_id=self.tenant_id, title='Linked contract', created_by=self.user.user_id,
        )
        self.foreign_contract = Contract.objects.create(
            tenant_id=uuid.uuid4(), title='Other tenant contract', created_by=uuid.uuid4(),
        )

    def _upload(self, extra=None):
        payload = {
            'file': SimpleUploadedFile('review.txt', b'Some contract text.', content_type='text/plain'),
            'analyze': 'false',
        }
        payload.update(extra or {})
        with patch('reviews.views.R2StorageService') as r2:
            r2.return_value.upload_review_contract_file.return_value = {'key': 'reviews/test/review.txt'}
            return self.client.post('/api/v1/review-contracts/', payload, format='multipart')

    def test_contract_id_is_null_by_default(self):
        review = _make_review(self.tenant_id, self.user.user_id)
        self.assertIsNone(review.contract_id)

        res = self.client.get(f'/api/v1/review-contracts/{review.id}/')
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.json()['contract_id'])

        res = self.client.get('/api/v1/review-contracts/')
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.json()['results'][0]['contract_id'])

    def test_contract_id_round_trips_on_create(self):
        res = self._upload({'contract': str(self.contract.id)})
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()['review_contract']['contract_id'], str(self.contract.id))

        review = ReviewContract.objects.get(pk=res.json()['review_contract']['id'])
        self.assertEqual(review.contract_id, self.contract.id)

        listed = self.client.get('/api/v1/review-contracts/').json()['results'][0]
        self.assertEqual(listed['contract_id'], str(self.contract.id))

    def test_contract_id_alias_is_accepted_on_create(self):
        res = self._upload({'contract_id': str(self.contract.id)})
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()['review_contract']['contract_id'], str(self.contract.id))

    def test_blank_contract_is_treated_as_not_supplied(self):
        res = self._upload({'contract': ''})
        self.assertEqual(res.status_code, 201, res.content)
        self.assertIsNone(res.json()['review_contract']['contract_id'])

    def test_contract_from_another_tenant_is_rejected(self):
        res = self._upload({'contract': str(self.foreign_contract.id)})
        self.assertEqual(res.status_code, 400)
        self.assertIn('Contract not found', res.json()['error'])
        self.assertEqual(ReviewContract.objects.count(), 0)

    def test_unknown_contract_is_rejected(self):
        res = self._upload({'contract': str(uuid.uuid4())})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(ReviewContract.objects.count(), 0)

    def test_deleting_the_contract_keeps_the_review(self):
        review = _make_review(self.tenant_id, self.user.user_id, contract=self.contract)
        self.contract.delete()
        review.refresh_from_db()
        self.assertIsNone(review.contract_id)
        self.assertTrue(ReviewContract.objects.filter(pk=review.pk).exists())
