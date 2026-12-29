import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from whatsapp_alerts import WhatsAppAlerts, recipients


class WhatsAppTests(unittest.TestCase):
    def test_legacy(self):
        self.assertEqual(recipients({"to":"12345678900"}), ["12345678900"])

    @patch("whatsapp_alerts.HTTPSConnection")
    def test_independent_claims(self, connection):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            cfg = dict(to=["12345678900","12345678901","12345678901"], template="entry",
                       phone_number_id="1", language="en_US", version="v23.0")
            (root/"whatsapp.local.json").write_text(json.dumps(cfg))
            (root/"whatsapp.token.local").write_text("fake")
            conn = connection.return_value
            conn.request.side_effect = [OSError(), None]
            conn.getresponse.return_value.status = 200
            for _ in range(2):
                WhatsAppAlerts(root)._send("entry-1","sample")
            self.assertEqual([json.loads(c.args[2])["to"] for c in conn.request.call_args_list],cfg["to"][:2])

    @patch("whatsapp_alerts.HTTPSConnection")
    def test_fresh_entry_template_fallback_once_per_recipient(self, connection):
        from datetime import datetime
        from types import SimpleNamespace
        from nifty import IST, MINUTE, Session
        from signal_alerts import live_alerts
        now = datetime(2026,12,29,10,15,tzinfo=IST)
        trade = dict(entry_bar=now, strike=25300, side="PE", entry=102.5, stop=90,
                     target=127.5, signal_no=2, pattern_support=["5m Bearish Harami"])
        sessions = {"NIFTY": Session(trades=[trade])}
        with TemporaryDirectory() as folder:
            root = Path(folder)
            numbers = ["12345678900","12345678901"]
            cfg = dict(to=numbers, template="entry", phone_number_id="1", language="en_US", version="v23.0")
            (root/"whatsapp.local.json").write_text(json.dumps(cfg))
            (root/"whatsapp.token.local").write_text("fake")
            conn = connection.return_value
            missing = SimpleNamespace(status=404,read=lambda:b'{"error":{"code":132001}}')
            accepted = SimpleNamespace(status=200)
            conn.getresponse.side_effect = [missing, accepted, missing, accepted]
            alerts = WhatsAppAlerts(root)
            with patch("whatsapp_alerts.threading.Thread") as thread:
                thread.side_effect = lambda target,args,daemon: SimpleNamespace(start=lambda:target(*args))
                alerts.update(live_alerts(sessions,now+MINUTE))
                alerts.update([dict(kind="watch", fresh=True)])
                thread.assert_not_called()
                for _ in range(2):
                    alerts.update(live_alerts(sessions,now))
            payloads = [json.loads(call.args[2]) for call in conn.request.call_args_list]
            self.assertEqual([p["type"] for p in payloads],["template","text"]*2)
            self.assertEqual([p["to"] for p in payloads[1::2]],numbers)
            for msg in payloads[1::2]:
                for field in ("PAPER ENTRY #2","25,300 PE","102.50","90.00","127.50","5m Bearish Harami"):
                    self.assertIn(field,msg["text"]["body"])
