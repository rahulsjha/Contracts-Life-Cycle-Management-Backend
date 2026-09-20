"""Tests for `GET /api/auth/me/` (`CurrentUserView`).

The project authenticates statelessly from JWT claims
(`authentication.jwt_auth.StatelessJWTAuthentication`) so that requests keep
working when the `clm_users` table is unavailable or incomplete. `/me/`
contradicted that by doing a hard DB lookup and answering 404 for a perfectly
valid token whose row was missing - which the client swallows, so a profile
never refreshed from the server.

Covers:
  * The DB row stays authoritative when it exists.
  * A verified token whose row is missing now gets 200 with the identity the
    token itself carries - and nothing invented on top of it.
  * Authentication is not weakened: wrong-key, tampered, unsigned (`alg=none`)
    and absent tokens are all still 401, never 200 and never 404.
  * A verified token carrying no subject is still 404 - there is no identity
    to echo back.

These go through `APIClient.credentials()` with a real `Authorization: Bearer`
header rather than `force_authenticate`, so every assertion exercises the real
authentication path.
"""

import uuid

import jwt
from django.conf import settings
from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from authentication.models import User

ME_URL = '/api/auth/me/'


def _mint(user_id, email=None, tenant_id=None, **extra):
    """A genuine, correctly signed access token carrying the given claims."""
    token = AccessToken()
    if user_id is not None:
        token['user_id'] = str(user_id)
    if email is not None:
        token['email'] = email
    if tenant_id is not None:
        token['tenant_id'] = str(tenant_id)
    for key, value in extra.items():
        token[key] = value
    return token


def _client(token):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
    return client


class CurrentUserWithDatabaseRowTests(TestCase):
    """When the row exists it is still the source of truth."""

    def setUp(self):
        self.tenant_id = uuid.uuid4()
        self.user = User.objects.create_user(
            email='grace.hopper@example.com',
            password='pass1234',
            first_name='Grace',
            last_name='Hopper',
            tenant_id=self.tenant_id,
        )

    def test_row_backed_identity_is_returned_from_the_database(self):
        token = _mint(self.user.user_id, email=self.user.email, tenant_id=self.tenant_id)

        res = _client(token).get(ME_URL)

        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body['user_id'], str(self.user.user_id))
        self.assertEqual(body['email'], 'grace.hopper@example.com')
        self.assertEqual(body['first_name'], 'Grace')
        self.assertEqual(body['last_name'], 'Hopper')
        self.assertEqual(body['full_name'], 'Grace Hopper')

    def test_server_side_name_change_is_reflected_without_a_new_token(self):
        """The whole point of the endpoint: refresh the profile from the server."""
        token = _mint(self.user.user_id, email=self.user.email, tenant_id=self.tenant_id)

        self.user.first_name = 'Amazing'
        self.user.save(update_fields=['first_name'])

        body = _client(token).get(ME_URL).json()
        self.assertEqual(body['first_name'], 'Amazing')
        self.assertEqual(body['full_name'], 'Amazing Hopper')


class CurrentUserWithoutDatabaseRowTests(TestCase):
    """A valid token whose `clm_users` row is absent must not 404."""

    def setUp(self):
        self.user_id = uuid.uuid4()
        self.tenant_id = uuid.uuid4()
        self.assertFalse(User.objects.filter(user_id=self.user_id).exists())

    def test_returns_200_with_the_identity_the_token_carries(self):
        token = _mint(self.user_id, email='ghost@example.com', tenant_id=self.tenant_id)

        res = _client(token).get(ME_URL)

        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body['user_id'], str(self.user_id))
        self.assertEqual(body['email'], 'ghost@example.com')
        self.assertEqual(body['tenant_id'], str(self.tenant_id))

    def test_nothing_is_invented_for_claims_the_token_does_not_carry(self):
        token = _mint(self.user_id, email='ghost@example.com', tenant_id=self.tenant_id)

        body = _client(token).get(ME_URL).json()

        # No name in the token and no row to read one from: empty, not guessed
        # from the email local-part or anything else.
        self.assertEqual(body['first_name'], '')
        self.assertEqual(body['last_name'], '')
        self.assertEqual(body['full_name'], '')
        # No tenant row for this claim, so no company details are conjured.
        self.assertIsNone(body['company_id'])
        self.assertIsNone(body['company_name'])
        self.assertIsNone(body['avatar_url'])
        self.assertEqual(body['images'], [])
        self.assertIsNone(body['pending_email'])

    def test_privilege_claims_are_not_escalated(self):
        token = _mint(self.user_id, email='ghost@example.com', tenant_id=self.tenant_id)

        body = _client(token).get(ME_URL).json()

        self.assertFalse(body['is_admin'])
        self.assertFalse(body['is_superadmin'])

    def test_response_shape_matches_the_row_backed_response(self):
        """Clients must not have to special-case the fallback payload."""
        existing = User.objects.create_user(
            email='present@example.com', password='pass1234', tenant_id=self.tenant_id,
        )
        row_body = _client(
            _mint(existing.user_id, email=existing.email, tenant_id=self.tenant_id)
        ).get(ME_URL).json()
        claims_body = _client(
            _mint(self.user_id, email='ghost@example.com', tenant_id=self.tenant_id)
        ).get(ME_URL).json()

        self.assertEqual(set(row_body.keys()), set(claims_body.keys()))

    def test_token_without_a_subject_is_still_404(self):
        """An empty `user_id` claim identifies nobody, so there is nothing to echo."""
        token = _mint(None, email='ghost@example.com', tenant_id=self.tenant_id)
        token['user_id'] = ''

        res = _client(token).get(ME_URL)

        self.assertEqual(res.status_code, 404)

    def test_patch_still_requires_a_row(self):
        """A write has nowhere to land without a row; only the read falls back."""
        token = _mint(self.user_id, email='ghost@example.com', tenant_id=self.tenant_id)

        res = _client(token).patch(ME_URL, {'full_name': 'Should Not Persist'}, format='json')

        self.assertEqual(res.status_code, 404)
        self.assertFalse(User.objects.filter(user_id=self.user_id).exists())


class CurrentUserRejectsBadTokensTests(TestCase):
    """The fallback must not have widened what counts as authenticated."""

    def setUp(self):
        self.user_id = uuid.uuid4()
        self.tenant_id = uuid.uuid4()
        self.payload = dict(_mint(self.user_id, email='ghost@example.com',
                                  tenant_id=self.tenant_id).payload)

    def _assert_rejected(self, token):
        res = _client(token).get(ME_URL)
        self.assertEqual(res.status_code, 401, msg=f'expected 401, got {res.status_code}')
        self.assertNotEqual(res.status_code, 404)

    def test_no_credentials_is_401(self):
        res = APIClient().get(ME_URL)
        self.assertEqual(res.status_code, 401)

    def test_token_signed_with_the_wrong_key_is_401(self):
        forged = jwt.encode(self.payload, 'not-the-signing-key', algorithm='HS256')
        self.assertNotEqual('not-the-signing-key', settings.SIMPLE_JWT['SIGNING_KEY'])
        self._assert_rejected(forged)

    def test_token_with_a_tampered_signature_is_401(self):
        good = str(_mint(self.user_id, email='ghost@example.com', tenant_id=self.tenant_id))
        header, payload, signature = good.split('.')
        # Flip one character of the signature segment.
        flipped = ('B' if signature[0] != 'B' else 'C') + signature[1:]
        self._assert_rejected(f'{header}.{payload}.{flipped}')

    def test_token_with_a_tampered_payload_is_401(self):
        good = str(_mint(self.user_id, email='ghost@example.com', tenant_id=self.tenant_id))
        header, payload, signature = good.split('.')
        other = jwt.encode(
            {**self.payload, 'user_id': str(uuid.uuid4()), 'is_superadmin': True},
            'irrelevant', algorithm='HS256',
        ).split('.')[1]
        self._assert_rejected(f'{header}.{other}.{signature}')

    def test_unsigned_alg_none_token_is_401(self):
        unsigned = jwt.encode(self.payload, key='', algorithm='none')
        self._assert_rejected(unsigned)

    def test_garbage_token_is_401(self):
        self._assert_rejected('not-a-jwt-at-all')
