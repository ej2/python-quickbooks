"""End-to-end coverage for issue #397, over HTTP.

`test_token_refresh.py` pins the client's logic with a fake auth client. This
covers the part that cannot reach: the real `intuitlib` `AuthClient` and a real
`OAuth2Session`, driven through a connect flow and a day of API calls past both
boundaries that end connections in production -- the access token expiring after
an hour and the refresh token being replaced after a day.

The token service below answers the way Intuit's does: a refresh token is stable
for 24 hours after it is issued, the first refresh after that replaces it, and
the previous value is rejected from that moment on. It listens on localhost, so
no credentials and no outside network are involved.
"""

import base64
import http.client as httplib
import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import TestCase
from urllib.parse import parse_qs, urlencode, urlparse

# The token service speaks plain HTTP.
os.environ.setdefault('OAUTHLIB_INSECURE_TRANSPORT', '1')

import urllib.error  # noqa: E402
import urllib.request  # noqa: E402

from intuitlib.client import AuthClient  # noqa: E402
from intuitlib.exceptions import AuthClientError  # noqa: E402

from quickbooks import QuickBooks  # noqa: E402

CLIENT_ID = 'CLIENT_ID'
CLIENT_SECRET = 'CLIENT_SECRET'
REALM_ID = '9130344291180042'
REDIRECT_URI = 'http://localhost:8484/callback'

HOUR = 60 * 60
ACCESS_TOKEN_LIFETIME = HOUR
ROTATION_INTERVAL = 24 * HOUR


class IntuitTokenService(object):
    """Intuit's token service, plus the sliver of the Accounting API a client
    needs in order to notice that its access token went stale."""

    def __init__(self):
        self.clock_offset = 0
        self.refresh_token = None
        self.refresh_issued_at = 0
        self.access_tokens = {}
        self.codes = {}
        self.rotations = 0
        self.lock = threading.Lock()

        service = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):  # keep the test output readable
                pass

            def do_GET(self):
                service.handle(self)

            do_POST = do_GET

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.base_url = 'http://{0}:{1}'.format(*self.server.server_address[:2])
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    # -- test controls -----------------------------------------------------

    @property
    def discovery_url(self):
        return self.base_url + '/.well-known/openid_configuration'

    @property
    def api_base_url(self):
        return self.base_url + '/v3'

    def now(self):
        return int(time.time()) + self.clock_offset

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    # -- routing -----------------------------------------------------------

    def handle(self, handler):
        parsed = urlparse(handler.path)
        length = int(handler.headers.get('Content-Length') or 0)
        body = handler.rfile.read(length).decode('utf-8') if length else ''

        if parsed.path == '/.well-known/openid_configuration':
            return self.send(handler, 200, {
                'issuer': self.base_url,
                'authorization_endpoint': self.base_url + '/oauth2/authorize',
                'token_endpoint': self.base_url + '/oauth2/v1/tokens/bearer',
                'revocation_endpoint': self.base_url + '/oauth2/v1/tokens/revoke',
                'userinfo_endpoint': self.base_url + '/openid_connect/userinfo',
                'jwks_uri': self.base_url + '/v1/openid_connect/jwks',
            })
        if parsed.path == '/oauth2/authorize':
            return self.authorize(handler, parse_qs(parsed.query))
        if parsed.path == '/oauth2/v1/tokens/bearer':
            return self.token(handler, parse_qs(body))
        return self.api(handler)

    def authorize(self, handler, query):
        code = secrets.token_hex(16)
        self.codes[code] = True
        handler.send_response(302)
        handler.send_header('Location', '{0}?{1}'.format(
            query['redirect_uri'][0], urlencode({
                'code': code,
                'state': query.get('state', [''])[0],
                'realmId': REALM_ID,
            })))
        handler.send_header('Content-Length', '0')
        handler.end_headers()

    def token(self, handler, form):
        credentials = base64.b64decode(
            handler.headers.get('Authorization', 'Basic ')[6:] or b'').decode('utf-8')
        if credentials != '{0}:{1}'.format(CLIENT_ID, CLIENT_SECRET):
            return self.send(handler, 401, {'error': 'invalid_client'})

        with self.lock:
            if form.get('grant_type', [''])[0] == 'authorization_code':
                if not self.codes.pop(form.get('code', [''])[0], None):
                    return self.send(handler, 400, {'error': 'invalid_grant'})
                self.refresh_token = secrets.token_hex(32)
                self.refresh_issued_at = self.now()
                return self.send(handler, 200, self.issue_access_token())

            presented = form.get('refresh_token', [''])[0]
            if presented != self.refresh_token:
                # Replaced, revoked, or never issued -- all answer alike.
                return self.send(handler, 400, {
                    'error': 'invalid_grant',
                    'error_description': 'Incorrect or invalid refresh token'})

            # Rotation is anchored to when the value was issued, not to when it
            # was last used: it survives any number of refreshes inside the
            # window and is replaced on the first one after it.
            if self.now() - self.refresh_issued_at >= ROTATION_INTERVAL:
                self.refresh_token = secrets.token_hex(32)
                self.refresh_issued_at = self.now()
                self.rotations += 1

            return self.send(handler, 200, self.issue_access_token())

    def issue_access_token(self):
        access_token = secrets.token_hex(32)
        self.access_tokens[access_token] = self.now() + ACCESS_TOKEN_LIFETIME
        return {
            'access_token': access_token,
            'token_type': 'bearer',
            'expires_in': ACCESS_TOKEN_LIFETIME,
            'refresh_token': self.refresh_token,
            'x_refresh_token_expires_in': 100 * 24 * HOUR,
        }

    def api(self, handler):
        presented = handler.headers.get('Authorization', '')[7:]
        if self.access_tokens.get(presented, 0) > self.now():
            return self.send(handler, 200, {
                'CompanyInfo': {'Id': '1', 'CompanyName': 'Lakeshore Outfitters'}})
        return self.send(handler, 401, {'fault': {
            'error': [{'message': 'message=AuthenticationFailed', 'code': '3200'}],
            'type': 'AUTHENTICATION'}})

    def send(self, handler, status, payload):
        body = json.dumps(payload).encode('utf-8')
        handler.send_response(status)
        handler.send_header('Content-Type', 'application/json')
        handler.send_header('Content-Length', str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)


class TokenRotationTestCase(TestCase):
    def setUp(self):
        self.service = IntuitTokenService()
        self.addCleanup(self.service.stop)

        auth_client = self.connect()
        self.original_refresh_token = auth_client.refresh_token
        self.stored = {'refresh_token': auth_client.refresh_token,
                       'access_token': auth_client.access_token}

    def auth_client(self, **kwargs):
        return AuthClient(client_id=CLIENT_ID, client_secret=CLIENT_SECRET,
                          environment=self.service.discovery_url,
                          redirect_uri=REDIRECT_URI, **kwargs)

    def connect(self):
        """Run the connect flow the way an application's callback view does."""
        auth_client = self.auth_client()
        url = auth_client.get_authorization_url([])

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                return None

        try:
            location = urllib.request.build_opener(NoRedirect).open(url).headers['Location']
        except urllib.error.HTTPError as error:
            location = error.headers['Location']

        query = dict(part.split('=', 1) for part in location.split('?', 1)[1].split('&'))
        auth_client.get_bearer_token(query['code'], realm_id=REALM_ID)
        return auth_client

    def app_request(self):
        """One request from an application written the way the README shows."""
        auth_client = self.auth_client(access_token=self.stored['access_token'])
        qb_client = QuickBooks(
            auth_client=auth_client,
            refresh_token=self.stored['refresh_token'],
            company_id=REALM_ID,
            minorversion=75,
            refresh_token_callback=self.save,
        )
        qb_client.api_url_v3 = qb_client.sandbox_api_url_v3 = self.service.api_base_url

        result = qb_client.get('{0}/company/{1}/companyinfo/1'.format(
            self.service.api_base_url, REALM_ID))

        # Store what the client reports, which is all an application can see.
        if qb_client.refresh_token:
            self.stored['refresh_token'] = qb_client.refresh_token
        self.stored['access_token'] = auth_client.access_token
        return result

    def save(self, token):
        self.stored['refresh_token'] = token['refresh_token']
        self.stored['access_token'] = token['access_token']

    def test_the_connection_survives_the_day(self):
        for hour in [0, 1, 2, 3, 12, 24, 25, 26]:
            self.service.clock_offset = hour * HOUR
            self.assertIn('CompanyInfo', self.app_request(),
                          'the connection died at t+{0}h'.format(hour))

        self.assertEqual(self.service.rotations, 1)
        self.assertNotEqual(self.stored['refresh_token'], self.original_refresh_token)
        self.assertEqual(self.stored['refresh_token'], self.service.refresh_token,
                         'the application is holding a token the service replaced')

    def test_a_replaced_refresh_token_is_rejected(self):
        """The premise of the bug, through intuitlib: replacement is final."""
        self.service.clock_offset = 25 * HOUR
        self.app_request()

        with self.assertRaises(AuthClientError) as caught:
            self.auth_client().refresh(refresh_token=self.original_refresh_token)

        self.assertEqual(caught.exception.status_code, httplib.BAD_REQUEST)
        self.assertIn('Incorrect or invalid refresh token', str(caught.exception))
