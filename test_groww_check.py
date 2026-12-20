import unittest
from unittest.mock import patch
from groww_check import GrowwError, check_access, nifty_quote
from io import BytesIO, StringIO


@patch('groww_check.HTTPSConnection')
class GrowwTest(unittest.TestCase):
    def test_quote(self, https):
        conn = https.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = b'{"status":"SUCCESS","payload":{"last_price":24000.25}}'
        self.assertEqual(nifty_quote('dummy'), 24000.25)
        https.assert_called_once_with('api.groww.in', timeout=12)
        conn.request.assert_called_once_with(
            'GET', '/v1/live-data/quote?exchange=NSE&segment=CASH&trading_symbol=NIFTY',
            headers={'Accept':'application/json','X-API-VERSION':'1.0','Authorization':'Bearer dummy'})
        conn.close.assert_called_once()

    def test_refusal_and_redirect(self, https):
        for status in (302, 401, 403):
            response = https.return_value.getresponse.return_value
            response.status = status
            response.read.return_value = b'Forbidden'
            with self.assertRaisesRegex(GrowwError, str(status)):
                nifty_quote('dummy')
        self.assertEqual(https.return_value.request.call_count, 3)

    def test_invalid_input(self, https):
        with self.assertRaises(ValueError):
            nifty_quote('bad\nvalue')
        https.assert_not_called()

    def test_profile_after_denial(self, https):
        conn = https.return_value
        denial = BytesIO(b'{"error":{"code":"GA005","message":"private"}}')
        denial.status = 403
        profile = BytesIO(b'{"status":"SUCCESS","payload":{"ucc":"private"}}')
        profile.status = 200
        conn.getresponse.side_effect = [denial, profile]
        with patch('sys.stdout', new_callable=StringIO) as output:
            with self.assertRaisesRegex(SystemExit, 'Profile OK') as result:
                check_access('private')
        self.assertIn("GA005", output.getvalue())
        self.assertNotIn("private", output.getvalue() + str(result.exception))
        self.assertEqual(conn.request.call_args.args, ("GET", "/v1/user/detail"))

    def test_both_denied(self, https):
        response = https.return_value.getresponse.return_value
        response.status = 403
        response.read.return_value = b'<html>Forbidden</html>'
        with patch('sys.stdout', new_callable=StringIO):
            with self.assertRaisesRegex(SystemExit, 'Authentication unconfirmed'):
                check_access('dummy')
