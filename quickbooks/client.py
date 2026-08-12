import http.client as httplib
import textwrap
import json
import base64
import hashlib
import hmac
import decimal
import warnings

from . import exceptions
from requests_oauthlib import OAuth2Session

def to_bytes(value, *args, **kwargs):
    return bytes(value, "utf-8", *args, **kwargs)


class Environments(object):
    SANDBOX = 'sandbox'
    PRODUCTION = 'production'


class QuickBooks(object):
    MINIMUM_MINOR_VERSION = 75
    company_id = 0
    session = None
    auth_client = None
    sandbox = False
    minorversion = None
    verifier_token = None
    invoice_link = False
    use_decimal = False

    # The refresh token currently issued for this connection. Intuit rotates
    # this value roughly every 24 hours and the previous value stops working
    # the moment it does, so it is kept up to date after every token response
    # rather than treated as static configuration.
    refresh_token = None
    access_token = None

    # Called with the token payload after every token response so the caller
    # can persist the current refresh token. See README, "Storing tokens".
    refresh_token_callback = None

    # Refresh the access token and retry once when the API answers 401.
    auto_refresh = True

    sandbox_api_url_v3 = "https://sandbox-quickbooks.api.intuit.com/v3"
    api_url_v3 = "https://quickbooks.api.intuit.com/v3"
    current_user_url = "https://appcenter.intuit.com/api/v1/user/current"

    _BUSINESS_OBJECTS = [
        "Account", "Attachable", "Bill", "BillPayment",
        "Class", "CreditMemo", "Customer", "CustomerType", "CompanyCurrency",
        "Department", "Deposit", "Employee", "Estimate", "ExchangeRate", "Invoice",
        "Item", "JournalEntry", "Payment", "PaymentMethod", "Preferences",
        "Purchase", "PurchaseOrder", "RefundReceipt",
        "SalesReceipt", "TaxAgency", "TaxCode", "TaxService/Taxcode", "TaxRate", "Term",
        "TimeActivity", "Transfer", "Vendor", "VendorCredit", "CreditCardPayment",
        "RecurringTransaction"
    ]

    __instance = None
    __use_global = False

    def __new__(cls, **kwargs):
        """
        If global is disabled, don't set global client instance.
        """
        if QuickBooks.__use_global:
            if QuickBooks.__instance is None:
                QuickBooks.__instance = object.__new__(cls)
            instance = QuickBooks.__instance
        else:
            instance = object.__new__(cls)

        if 'refresh_token' in kwargs:
            instance.refresh_token = kwargs['refresh_token']

        if 'refresh_token_callback' in kwargs:
            instance.refresh_token_callback = kwargs['refresh_token_callback']

        if 'auto_refresh' in kwargs:
            instance.auto_refresh = kwargs['auto_refresh']

        if 'auth_client' in kwargs:
            instance.auth_client = kwargs['auth_client']

            if instance.auth_client.environment == Environments.SANDBOX:
                instance.sandbox = True
            else:
                instance.sandbox = False

            instance._start_session()

        if 'company_id' in kwargs:
            instance.company_id = kwargs['company_id']

        # Handle minorversion with default
        instance.minorversion = kwargs.get('minorversion', instance.MINIMUM_MINOR_VERSION)
        if 'minorversion' not in kwargs:
            warnings.warn(
                'No minor version specified. Defaulting to minimum supported version (75). '
                'Please specify minorversion explicitly when initializing QuickBooks. '
                'See: https://blogs.intuit.com/2025/01/21/changes-to-our-accounting-api-that-may-impact-your-application/',
                DeprecationWarning)
        elif instance.minorversion < instance.MINIMUM_MINOR_VERSION:
            warnings.warn(
                f'Minor Version {instance.minorversion} is no longer supported. Minimum supported version is {instance.MINIMUM_MINOR_VERSION}. '
                'See: https://blogs.intuit.com/2025/01/21/changes-to-our-accounting-api-that-may-impact-your-application/',
                DeprecationWarning)

        instance.invoice_link = kwargs.get('invoice_link', False)

        if 'verifier_token' in kwargs:
            instance.verifier_token = kwargs.get('verifier_token')

        if 'use_decimal' in kwargs:
            instance.use_decimal = kwargs.get('use_decimal')

        return instance

    def _start_session(self):
        """Prepare the HTTP session, getting an access token if there isn't one.

        Returns the refresh token this client will use from here on: the most
        recent one the token service issued, or the caller's if no token call
        was needed. Never None, and never an older value than either.
        """
        if self.auth_client.access_token is None:
            self.refresh_access_token()
        else:
            # An access token was supplied, so no token call is needed. Read
            # whatever the auth client holds without discarding what we were
            # given: it may have no refresh token at all.
            self._store_tokens(notify=False)

        self.session = OAuth2Session(self.auth_client.client_id, token=self._session_token())

        return self.refresh_token

    def refresh_access_token(self):
        """Get a new access token, keeping the refresh token current.

        Intuit hands back a refresh token with every token response. Most of the
        time it is the value that was sent; roughly 24 hours after a value is
        issued the service rotates it, and from that moment the previous value
        is rejected with "Incorrect or invalid refresh token". The replacement
        appears in that one response and nowhere else, so it is captured here
        and passed to ``refresh_token_callback`` for the caller to persist.
        """
        presented = self.refresh_token or getattr(self.auth_client, 'refresh_token', None)

        if not presented:
            raise exceptions.QuickbooksException(
                'No refresh token available. Pass refresh_token to QuickBooks() '
                '(or to AuthClient()) with the value stored for this company.',
                10000)

        self.auth_client.refresh(refresh_token=presented)
        self._store_tokens(presented=presented)

        if self.session is not None:
            self.session.token = self._session_token()

        return self.refresh_token

    def _store_tokens(self, presented=None, notify=True):
        """Take the tokens off the auth client and tell the caller about them."""
        issued = getattr(self.auth_client, 'refresh_token', None)

        # Only ever move forward: a token response always carries a refresh
        # token, but an auth client that has not made one yet carries None.
        if issued:
            self.refresh_token = issued

        if self.auth_client.access_token:
            self.access_token = self.auth_client.access_token

        if notify and self.refresh_token_callback is not None:
            self.refresh_token_callback({
                'refresh_token': self.refresh_token,
                'access_token': self.access_token,
                'expires_in': getattr(self.auth_client, 'expires_in', None),
                'x_refresh_token_expires_in': getattr(
                    self.auth_client, 'x_refresh_token_expires_in', None),
                'realm_id': getattr(self.auth_client, 'realm_id', None),
                'rotated': bool(presented and issued and issued != presented),
            })

    def _session_token(self):
        return {
            'access_token': self.access_token,
            'refresh_token': self.refresh_token,
        }

    def _refresh_and_retry(self, request_type, url, headers, params, data):
        """Answer to a 401: get a new access token and send the request again.

        Returns None when refreshing is not possible or did not help.
        """
        if self.auth_client is None or not self.auto_refresh:
            return None

        try:
            self.refresh_access_token()
        except exceptions.QuickbooksException:
            return None
        except Exception as error:
            # The refresh token is gone as far as the service is concerned --
            # the connection has to be authorized again.
            raise exceptions.AuthorizationException(
                'Failed to refresh the access token. The connection must be '
                'authorized again.', error_code=httplib.UNAUTHORIZED,
                detail=str(error))

        return self.process_request(
            request_type, url, headers=headers, params=params, data=data)

    def _drop(self):
        QuickBooks.__instance = None

    @property
    def api_url(self):
        if self.sandbox:
            return self.sandbox_api_url_v3
        else:
            return self.api_url_v3

    def validate_webhook_signature(self, request_body, signature, verifier_token=None):
        hmac_verifier_token_hash = hmac.new(
            to_bytes(verifier_token or self.verifier_token),
            request_body.encode('utf-8'),
            hashlib.sha256
        ).digest()
        decoded_hex_signature = base64.b64decode(signature)
        return hmac_verifier_token_hash == decoded_hex_signature

    def get_current_user(self):
        """Get data from the current user endpoint"""
        url = self.current_user_url
        result = self.get(url)
        return result

    def get_report(self, report_type, qs=None):
        """Get data from the report endpoint"""
        if qs is None:
            qs = {}

        url = self.api_url + "/company/{0}/reports/{1}".format(self.company_id, report_type)
        result = self.get(url, params=qs)
        return result

    def change_data_capture(self, entity_string, changed_since):
        url = "{0}/company/{1}/cdc".format(self.api_url, self.company_id)

        params = {"entities": entity_string, "changedSince": changed_since}

        result = self.get(url, params=params)
        return result

    def make_request(self, request_type, url, request_body=None, content_type='application/json',
                     params=None, file_path=None, file_bytes=None, request_id=None):

        if not params:
            params = {}

        params['minorversion'] = self.minorversion
        
        if request_id:
            params['requestid'] = request_id

        if not request_body:
            request_body = {}

        headers = {
            'Content-Type': content_type,
            'Accept': 'application/json',
            'User-Agent': 'python-quickbooks V3 library'
        }

        if file_path or file_bytes:
            url = url.replace('attachable', 'upload')
            boundary = '-------------PythonMultipartPost'
            headers.update({
                'Content-Type': 'multipart/form-data; boundary=%s' % boundary,
                'Accept-Encoding': 'gzip;q=1.0,deflate;q=0.6,identity;q=0.3',
                'User-Agent': 'python-quickbooks V3 library',
                'Accept': 'application/json',
                'Connection': 'close'
            })

            if file_path:
                with open(file_path, 'rb') as attachment:
                    binary_data = str(base64.b64encode(attachment.read()).decode('ascii'))
            else:
                binary_data = str(base64.b64encode(file_bytes).decode('ascii'))

            content_type = json.loads(request_body)['ContentType']

            request_body = textwrap.dedent(
                """
                --%s
                Content-Disposition: form-data; name="file_metadata_01"
                Content-Type: application/json

                %s

                --%s
                Content-Disposition: form-data; name="file_content_01"
                Content-Type: %s
                Content-Transfer-Encoding: base64

                %s

                --%s--
                """
            ) % (boundary, request_body, boundary, content_type, binary_data, boundary)

            # make sure request_body is not unicode (python 2 case)
            request_body = str(request_body)

        req = self.process_request(request_type, url, headers=headers, params=params, data=request_body)

        if req.status_code == httplib.UNAUTHORIZED:
            # Access tokens last an hour. Get a fresh one and send the request
            # once more before giving up on the connection.
            retried = self._refresh_and_retry(
                request_type, url, headers, params, request_body)
            if retried is not None:
                req = retried

        if req.status_code == httplib.UNAUTHORIZED:
            raise exceptions.AuthorizationException(
                "Application authentication failed", error_code=req.status_code, detail=req.text)

        try:
            if (self.use_decimal):
                result = json.loads(req.text, parse_float=decimal.Decimal)
            else:
                result = json.loads(req.text)
        except:
            raise exceptions.QuickbooksException("Error reading json response: {0}".format(req.text), 10000)

        if "Fault" in result:
            self.handle_exceptions(result["Fault"])
        elif not req.status_code == httplib.OK:
            raise exceptions.QuickbooksException("Error returned with status code '{0}': {1}".format(
                req.status_code, req.text), 10000)
        else:
            return result

    def get(self, *args, **kwargs):
        if 'params' not in kwargs:
            kwargs['params'] = {}

        return self.make_request('GET', *args, **kwargs)

    def post(self, *args, **kwargs):
        if 'params' not in kwargs:
            kwargs['params'] = {}

        return self.make_request('POST', *args, **kwargs)

    def process_request(self, request_type, url, headers="", params="", data=""):
        if self.session is None:
            raise exceptions.QuickbooksException('No session manager')

        headers.update({'Authorization': 'Bearer ' + self.session.access_token})

        return self.session.request(
            request_type, url, headers=headers, params=params, data=data)

    def get_single_object(self, qbbo, pk, params=None):
        url = "{0}/company/{1}/{2}/{3}".format(self.api_url, self.company_id, qbbo.lower(), pk)
        if params is None:
            params = {}

        return self.get(url, {}, params=params)

    @staticmethod
    def handle_exceptions(results):
        """
        Error codes with description in documentation:
        https://developer.intuit.com/app/developer/qbo/docs/develop/troubleshooting/error-codes#id1
        """
        # Needs to handle multiple errors
        for error in results["Error"]:

            message = error["Message"]

            detail = ""
            if "Detail" in error:
                detail = error["Detail"]

            code = ""
            if "code" in error:
                code = int(error["code"])

            if 0 < code <= 499:
                raise exceptions.AuthorizationException(message, code, detail)
            elif 500 <= code <= 599:
                raise exceptions.UnsupportedException(message, code, detail)
            elif 600 <= code <= 1999:
                if code == 610:
                    raise exceptions.ObjectNotFoundException(message, code, detail)
                raise exceptions.GeneralException(message, code, detail)
            elif 2000 <= code <= 4999:
                raise exceptions.ValidationException(message, code, detail)
            elif 10000 <= code:
                raise exceptions.SevereException(message, code, detail)
            else:
                raise exceptions.QuickbooksException(message, code, detail)

    def create_object(self, qbbo, request_body, _file_path=None, _file_bytes=None, request_id=None, params=None):
        self.isvalid_object_name(qbbo)

        url = "{0}/company/{1}/{2}".format(self.api_url, self.company_id, qbbo.lower())
        results = self.post(url, request_body, file_path=_file_path, file_bytes=_file_bytes, request_id=request_id, params=params)

        return results

    def query(self, select, params=None):
        url = "{0}/company/{1}/query".format(self.api_url, self.company_id)
        result = self.post(url, select, content_type='application/text', params=params)

        return result

    def isvalid_object_name(self, object_name):
        if object_name not in self._BUSINESS_OBJECTS:
            raise Exception("{0} is not a valid QBO Business Object.".format(object_name))

        return True

    def update_object(self, qbbo, request_body, _file_path=None, _file_bytes=None, request_id=None, params=None):
        url = "{0}/company/{1}/{2}".format(self.api_url, self.company_id,  qbbo.lower())
        if params is None:
            params = {}

        result = self.post(url, request_body, file_path=_file_path, file_bytes=_file_bytes, request_id=request_id, params=params)

        return result

    def delete_object(self, qbbo, request_body, _file_path=None, request_id=None):
        url = "{0}/company/{1}/{2}".format(self.api_url, self.company_id, qbbo.lower())
        result = self.post(url, request_body, params={'operation': 'delete'}, file_path=_file_path, request_id=request_id)

        return result

    def batch_operation(self, request_body):
        url = "{0}/company/{1}/batch".format(self.api_url, self.company_id)
        results = self.post(url, request_body)

        return results

    def misc_operation(self, end_point, request_body, content_type='application/json'):
        url = "{0}/company/{1}/{2}".format(self.api_url, self.company_id, end_point)
        results = self.post(url, request_body, content_type)

        return results

    def download_pdf(self, qbbo, item_id):
        if self.session is None:
            raise exceptions.QuickbooksException('No session')

        url = "{0}/company/{1}/{2}/{3}/pdf".format(
            self.api_url, self.company_id, qbbo.lower(), item_id)

        headers = {
            'Content-Type': 'application/pdf',
            'Accept': 'application/pdf, application/json',
            'User-Agent': 'python-quickbooks V3 library'
        }

        response = self.process_request("GET", url, headers=headers)

        if response.status_code == httplib.UNAUTHORIZED:
            retried = self._refresh_and_retry("GET", url, headers, "", "")
            if retried is not None:
                response = retried

        if response.status_code != httplib.OK:

            if response.status_code == httplib.UNAUTHORIZED:
                # Note that auth errors have different result structure which can't be parsed by handle_exceptions()
                raise exceptions.AuthorizationException(
                    "Application authentication failed", error_code=response.status_code, detail=response.text)

            try:
                result = response.json()
            except:
                raise exceptions.QuickbooksException("Error reading json response: {0}".format(response.text), 10000)

            self.handle_exceptions(result["Fault"])
        else:
            return response.content
