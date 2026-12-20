import io
import unittest
from unittest.mock import patch
from kite_check import profile


class KiteTest(unittest.TestCase):
    @patch("kite_check.urlopen")
    def test_profile_only(self, fetch):
        fetch.side_effect = [io.BytesIO(b'{"data":{"access_token":"demo"}}'),
                             io.BytesIO(b'{"data":{"user_id":"ABC123"}}')]
        self.assertEqual(profile("key", "secret", "request"), "ABC123")
        session, account = [call.args[0] for call in fetch.call_args_list]
        self.assertEqual(session.get_method(), "POST")
        self.assertEqual(session.full_url, "https://api.kite.trade/session/token")
        self.assertEqual(account.get_method(), "GET")
        self.assertEqual(account.full_url, "https://api.kite.trade/user/profile")
        self.assertEqual(account.get_header("Authorization"), "token key:demo")
