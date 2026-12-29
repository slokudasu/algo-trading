"""Deliver fresh paper entries through Meta, with a session-text fallback for missing templates."""
import json
import os
import re
import threading
from http.client import HTTPSConnection, HTTPException
from pathlib import Path


def recipients(cfg):
    values = cfg["to"]
    if isinstance(values, str):
        values = [values]
    return list(dict.fromkeys(v for v in values if isinstance(v, str) and re.fullmatch(r"[1-9][0-9]{7,14}", v)))


class WhatsAppAlerts:
    def __init__(self, folder=Path(__file__).parent):
        self.folder = folder
        self.lock = threading.Lock()
        self.pending = set()

    def update(self, events):
        for event in events:
            if event.get("kind") != "entry" or not event.get("fresh"):
                continue
            key = event["key"]
            with self.lock:
                if key in self.pending:
                    continue
                self.pending.add(key)
            threading.Thread(target=self._send, args=(key, event.get("whatsapp", event["text"])), daemon=True).start()

    def _send(self, key, text):
        try:
            path = self.folder / "whatsapp.local.json"
            if not path.exists():
                return
            cfg = json.loads(path.read_text(encoding="utf-8-sig"))
            token = os.getenv("WHATSAPP_TOKEN", "").strip()
            secret = self.folder / "whatsapp.token.local"
            if not token and secret.exists():
                token = secret.read_text(encoding="utf-8-sig").strip()
            if not token or not cfg.get("phone_number_id") or not cfg.get("template"):
                return
            sender, version = cfg["phone_number_id"], cfg["version"]
            if not (re.fullmatch(r"[0-9]+", sender) and re.fullmatch(r"v[0-9]+[.]0", version)):
                raise ValueError
            for index, number in enumerate(recipients(cfg)):
                try:
                    self._submit(cfg, number, index == 0, token, key, text)
                except (OSError, HTTPException):
                    print(f"WhatsApp submission to ...{number[-4:]} failed", flush=True)
        except (OSError, HTTPException, ValueError, TypeError, KeyError, AttributeError):
            print("WhatsApp entry submission failed. Check local settings and connection.", flush=True)
        finally:
            with self.lock:
                self.pending.discard(key)

    def _submit(self, cfg, number, primary, token, key, text):
        sender, version = cfg["phone_number_id"], cfg["version"]
        claim = f"{number}:{key}"
        payload = {"messaging_product": "whatsapp", "to": number, "type": "template",
                   "template": {"name": cfg["template"], "language": {"code": cfg["language"]},
                                "components": [{"type": "body", "parameters": [
                                    {"type": "text", "text": text}]}]}}
        # Claim before POST so an ambiguous timeout or restart cannot double-send.
        with self.lock, (self.folder / "whatsapp.sent.local").open("a+", encoding="utf8") as log:
            log.seek(0)
            seen = log.read().splitlines()
            if claim in seen or (primary and key in seen):
                return
            log.write(claim + "\n")
        error = self._post(sender, version, token, payload)
        # Only an explicit template-not-found error is safe to fall back from.
        # Never resubmit a message that was accepted or had an uncertain result.
        if error == 132001:
            plain = dict(messaging_product="whatsapp", to=number, type="text",
                         text={"body": text.replace(" | ", "\n")})
            self._post(sender, version, token, plain)

    @staticmethod
    def _post(sender, version, token, payload):
        conn = HTTPSConnection("graph.facebook.com", timeout=8)
        try:
            conn.request("POST", f"/{version}/{sender}/messages", json.dumps(payload),
                         {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
            response = conn.getresponse()
            error = None
            if response.status >= 400:
                try:
                    error = json.loads(response.read()).get("error", {}).get("code")
                except (ValueError, TypeError, AttributeError):
                    pass
            number = payload["to"]
            detail = f" Meta error {error}" if error else ""
            print(f"WhatsApp {payload['type']} entry to ...{number[-4:]} HTTP {response.status}{detail}", flush=True)
            return error
        finally:
            conn.close()
