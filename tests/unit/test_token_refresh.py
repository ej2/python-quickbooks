"""Regression coverage for refresh-token handling (issue #397).

Intuit rotates the refresh token roughly every 24 hours. The rotated value
arrives in a single token response and the previous value is rejected from that
moment on, so the client has to keep its own copy current and hand the new one
to the caller for storage.
"""

import http.client as httplib
from unittest import TestCase
from unittest.mock import patch

from quickbooks import client
from quickbooks.exceptions import AuthorizationException, QuickbooksException


class FakeAuthClient(object):
    """Stands in for ``intuitlib.client.AuthClient``.

    ``responses`` scripts what the token service returns, in order. The default
    is the vendor's usual answer: the same refresh token that was presented.
    """

    def __init__(self, access_token=None, refresh_token=None, responses=None,
                 environment='sandbox', error=None, service=None):
        self.client_id = 'CLIENT_ID'
        self.environment = environment
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.expires_in = None
        self.x_refresh_token_expires_in = None
        self.realm_id = 'REALM'
        self.responses = list(responses or [])
        self.error = error
        self.service = service
        self.presented = []

    def refresh(self, refresh_token=None):
        token = refresh_token or self.refresh_token
        if token is None:
            raise ValueError('Refresh token not specified')

        self.presented.append(token)

        if self.error is not None:
            raise self.error

        if self.service is not None:
            response = self.service.refresh(token)
        elif self.responses:
            response = self.responses.pop(0)
        else:
            response = {'access_token': 'ACCESS_{0}'.format(len(self.presented)),
                        'refresh_token': token}

        self.access_token = response['access_token']
        self.refresh_token = response['refresh_token']
        self.expires_in = 3600
        self.x_refresh_token_expires_in = 8726400


class InvalidGrant(Exception):
    """What intuitlib raises when the token service rejects a refresh token."""


class FakeTokenService(object):
    """Intuit's token service, as measured against the vendor.

    A refresh token is stable for 24 hours after it is issued: every refresh
    returns the same value. The first refresh after that replaces it, and the
    previous value is rejected from that moment on -- there is no grace period,
    and the replacement is only in that one response.
    """

    ROTATION_INTERVAL = 24 * 60 * 60
    ACCESS_TOKEN_LIFETIME = 60 * 60

    def __init__(self, refresh_token='RT0'):
        self.clock = 0
        self.refresh_token = refresh_token
        self.issued_at = 0
        self.superseded = set()
        self.rotations = 0
        self.access_tokens = {}

    def issue_access_token(self):
        access_token = 'AT{0}'.format(len(self.access_tokens))
        self.access_tokens[access_token] = self.clock + self.ACCESS_TOKEN_LIFETIME
        return access_token

    def access_token_is_valid(self, access_token):
        return self.access_tokens.get(access_token, 0) > self.clock

    def refresh(self, presented):
        if presented != self.refresh_token:
            raise InvalidGrant(
                'HTTP status 400, error message: {"error":"invalid_grant",'
                '"error_description":"Incorrect or invalid refresh token"}')

        if self.clock - self.issued_at >= self.ROTATION_INTERVAL:
            self.superseded.add(self.refresh_token)
            self.rotations += 1
            self.refresh_token = 'RT{0}'.format(self.rotations)
            self.issued_at = self.clock

        return {'access_token': self.issue_access_token(),
                'refresh_token': self.refresh_token}


class MockResponse(object):
    def __init__(self, status_code=httplib.OK, text='{"QueryResponse": {}}'):
        self.status_code = status_code
        self.text = text
        self.content = b'pdf'


class RefreshTokenTestCase(TestCase):
    def build(self, auth_client, **kwargs):
        kwargs.setdefault('company_id', 'COMPANY_ID')
        kwargs.setdefault('minorversion', 75)
        return client.QuickBooks(auth_client=auth_client, **kwargs)

    # -- the caller's refresh token ---------------------------------------

    def test_supplied_refresh_token_survives_a_supplied_access_token(self):
        # The README's example passes an access token, so no token call is
        # made. The client used to report the auth client's empty refresh
        # token, destroying the credential the caller had just stored.
        auth_client = FakeAuthClient(access_token='ACCESS_TOKEN')

        qb_client = self.build(auth_client, refresh_token='REFRESH_TOKEN')

        self.assertEqual(qb_client.refresh_token, 'REFRESH_TOKEN')
        self.assertEqual(auth_client.presented, [])

    def test_refresh_token_is_read_from_the_auth_client_when_not_supplied(self):
        auth_client = FakeAuthClient(access_token='ACCESS_TOKEN',
                                     refresh_token='REFRESH_TOKEN')

        qb_client = self.build(auth_client)

        self.assertEqual(qb_client.refresh_token, 'REFRESH_TOKEN')

    def test_missing_refresh_token_raises_a_readable_error(self):
        auth_client = FakeAuthClient()

        with self.assertRaises(QuickbooksException) as caught:
            self.build(auth_client)

        self.assertIn('No refresh token available', str(caught.exception.message))

    # -- rotation ----------------------------------------------------------

    def test_rotated_refresh_token_replaces_the_one_that_was_presented(self):
        auth_client = FakeAuthClient(responses=[
            {'access_token': 'ACCESS_1', 'refresh_token': 'ROTATED'}])

        qb_client = self.build(auth_client, refresh_token='ORIGINAL')

        self.assertEqual(auth_client.presented, ['ORIGINAL'])
        self.assertEqual(qb_client.refresh_token, 'ROTATED')
        self.assertEqual(qb_client.access_token, 'ACCESS_1')

    def test_superseded_refresh_token_is_never_presented_again(self):
        auth_client = FakeAuthClient(responses=[
            {'access_token': 'ACCESS_1', 'refresh_token': 'ROTATED'},
            {'access_token': 'ACCESS_2', 'refresh_token': 'ROTATED'}])

        qb_client = self.build(auth_client, refresh_token='ORIGINAL')
        qb_client.refresh_access_token()

        self.assertEqual(auth_client.presented, ['ORIGINAL', 'ROTATED'])

    def test_callback_receives_every_token_response(self):
        stored = []
        auth_client = FakeAuthClient(responses=[
            {'access_token': 'ACCESS_1', 'refresh_token': 'ORIGINAL'},
            {'access_token': 'ACCESS_2', 'refresh_token': 'ROTATED'}])

        qb_client = self.build(auth_client, refresh_token='ORIGINAL',
                               refresh_token_callback=stored.append)
        qb_client.refresh_access_token()

        self.assertEqual([token['refresh_token'] for token in stored],
                         ['ORIGINAL', 'ROTATED'])
        self.assertEqual([token['rotated'] for token in stored], [False, True])
        self.assertEqual(stored[-1]['access_token'], 'ACCESS_2')
        self.assertEqual(stored[-1]['x_refresh_token_expires_in'], 8726400)
        self.assertEqual(stored[-1]['realm_id'], 'REALM')

    def test_callback_is_not_called_when_no_token_call_is_made(self):
        stored = []
        auth_client = FakeAuthClient(access_token='ACCESS_TOKEN')

        self.build(auth_client, refresh_token='REFRESH_TOKEN',
                   refresh_token_callback=stored.append)

        self.assertEqual(stored, [])

    def test_refreshing_updates_the_session_access_token(self):
        auth_client = FakeAuthClient(responses=[
            {'access_token': 'ACCESS_1', 'refresh_token': 'ORIGINAL'},
            {'access_token': 'ACCESS_2', 'refresh_token': 'ROTATED'}])

        qb_client = self.build(auth_client, refresh_token='ORIGINAL')
        self.assertEqual(qb_client.session.access_token, 'ACCESS_1')

        qb_client.refresh_access_token()

        self.assertEqual(qb_client.session.access_token, 'ACCESS_2')
        self.assertEqual(qb_client.session.token['refresh_token'], 'ROTATED')

    # -- expired access tokens --------------------------------------------

    @patch('quickbooks.client.QuickBooks.process_request')
    def test_expired_access_token_is_refreshed_and_the_request_retried(self, process_request):
        process_request.side_effect = [
            MockResponse(status_code=httplib.UNAUTHORIZED, text='UNAUTHORIZED'),
            MockResponse(),
        ]
        auth_client = FakeAuthClient(access_token='EXPIRED')
        qb_client = self.build(auth_client, refresh_token='REFRESH_TOKEN')

        result = qb_client.get('https://example.com/v3/company/1/companyinfo/1')

        self.assertEqual(result, {'QueryResponse': {}})
        self.assertEqual(auth_client.presented, ['REFRESH_TOKEN'])
        self.assertEqual(process_request.call_count, 2)

    @patch('quickbooks.client.QuickBooks.process_request')
    def test_a_second_401_still_raises(self, process_request):
        process_request.side_effect = [
            MockResponse(status_code=httplib.UNAUTHORIZED, text='UNAUTHORIZED'),
            MockResponse(status_code=httplib.UNAUTHORIZED, text='UNAUTHORIZED'),
        ]
        auth_client = FakeAuthClient(access_token='EXPIRED')
        qb_client = self.build(auth_client, refresh_token='REFRESH_TOKEN')

        self.assertRaises(AuthorizationException, qb_client.get, 'https://example.com/')

    @patch('quickbooks.client.QuickBooks.process_request')
    def test_auto_refresh_can_be_turned_off(self, process_request):
        process_request.return_value = MockResponse(
            status_code=httplib.UNAUTHORIZED, text='UNAUTHORIZED')
        auth_client = FakeAuthClient(access_token='EXPIRED')
        qb_client = self.build(auth_client, refresh_token='REFRESH_TOKEN',
                               auto_refresh=False)

        self.assertRaises(AuthorizationException, qb_client.get, 'https://example.com/')
        self.assertEqual(auth_client.presented, [])
        self.assertEqual(process_request.call_count, 1)

    @patch('quickbooks.client.QuickBooks.process_request')
    def test_a_rejected_refresh_token_reports_that_reauthorization_is_needed(self, process_request):
        process_request.return_value = MockResponse(
            status_code=httplib.UNAUTHORIZED, text='UNAUTHORIZED')
        auth_client = FakeAuthClient(
            access_token='EXPIRED',
            error=Exception('HTTP status 400, error message: '
                            '{"error":"invalid_grant","error_description":'
                            '"Incorrect or invalid refresh token"}'))
        qb_client = self.build(auth_client, refresh_token='SUPERSEDED')

        with self.assertRaises(AuthorizationException) as caught:
            qb_client.get('https://example.com/')

        self.assertIn('authorized again', str(caught.exception.message))
        self.assertIn('invalid_grant', str(caught.exception.detail))

    @patch('quickbooks.client.QuickBooks.process_request')
    def test_download_pdf_refreshes_on_401(self, process_request):
        process_request.side_effect = [
            MockResponse(status_code=httplib.UNAUTHORIZED, text='UNAUTHORIZED'),
            MockResponse(),
        ]
        auth_client = FakeAuthClient(access_token='EXPIRED')
        qb_client = self.build(auth_client, refresh_token='REFRESH_TOKEN')

        self.assertEqual(qb_client.download_pdf('SalesReceipt', 1), b'pdf')
        self.assertEqual(auth_client.presented, ['REFRESH_TOKEN'])


class Issue397CycleTestCase(TestCase):
    """The sequence from issue #397, start to finish.

    An application connects, then works through the day rebuilding its client
    whenever the hour-old access token has expired, storing the refresh token
    the client reports. Somewhere past the 24 hour mark the service replaces
    the value; if the application never hears about it, the next refresh is
    rejected and the connection is over until someone authorizes it again.
    """

    HOUR = 60 * 60
    URL = 'https://sandbox-quickbooks.api.intuit.com/v3/company/1/companyinfo/1'

    def setUp(self):
        self.service = FakeTokenService()
        self.original_refresh_token = self.service.refresh_token
        self.stored = {'refresh_token': self.service.refresh_token,
                       'access_token': self.service.issue_access_token()}

        # The API answers 401 once the access token the session carries has
        # expired, which it has by the time each hourly request comes around.
        patcher = patch.object(client.QuickBooks, 'process_request', autospec=True)
        self.addCleanup(patcher.stop)
        patcher.start().side_effect = self.api_call

    def api_call(self, qb_client, request_type, url, headers="", params="", data=""):
        if self.service.access_token_is_valid(qb_client.session.access_token):
            return MockResponse()
        return MockResponse(status_code=httplib.UNAUTHORIZED, text='UNAUTHORIZED')

    def save(self, token):
        self.stored['refresh_token'] = token['refresh_token']
        self.stored['access_token'] = token['access_token']

    def app_request(self):
        """One request from an application written the way the README shows."""
        auth_client = FakeAuthClient(access_token=self.stored['access_token'],
                                     service=self.service)
        qb_client = client.QuickBooks(
            auth_client=auth_client,
            refresh_token=self.stored['refresh_token'],
            company_id='COMPANY_ID',
            minorversion=75,
            refresh_token_callback=self.save,
        )

        try:
            qb_client.get(self.URL)
        except AuthorizationException:
            # The workaround applications reach for, and the call in #397's
            # traceback: refresh by hand with the token that was stored.
            auth_client.refresh(refresh_token=self.stored['refresh_token'])

        # Store what the client reports, which is all an application can see.
        if qb_client.refresh_token:
            self.stored['refresh_token'] = qb_client.refresh_token
        self.stored['access_token'] = auth_client.access_token

    def test_the_connection_survives_the_rotation(self):
        for hour in [0, 1, 2, 3, 12, 24, 25, 26]:
            self.service.clock = hour * self.HOUR
            self.app_request()

        self.assertEqual(self.service.rotations, 1)
        self.assertNotEqual(self.stored['refresh_token'], self.original_refresh_token)
        self.assertEqual(self.stored['refresh_token'], self.service.refresh_token,
                         'the application is holding a token the service replaced')
        self.assertNotIn(self.stored['refresh_token'], self.service.superseded)

    def test_the_replaced_token_is_rejected_from_then_on(self):
        """The premise of the bug: rotation is immediate and final."""
        self.service.clock = 25 * self.HOUR
        self.app_request()

        self.assertIn(self.original_refresh_token, self.service.superseded)
        with self.assertRaises(InvalidGrant) as caught:
            self.service.refresh(self.original_refresh_token)

        self.assertIn('Incorrect or invalid refresh token', str(caught.exception))
