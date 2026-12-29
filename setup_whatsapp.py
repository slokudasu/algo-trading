"""Interactive local setup for the existing WhatsApp entry alert sender."""
import getpass
import json
import os
from pathlib import Path
import sys
from whatsapp_alerts import recipients


def main():
    root = Path(__file__).resolve().parent
    path = root / "whatsapp.local.json"
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    if not sys.stdin.isatty() or os.getenv("WHATSAPP_TOKEN", "").strip():
        raise SystemExit("Use an interactive terminal with WHATSAPP_TOKEN unset.")
    print("Paper alert recipients ending in", ", ".join(n[-4:] for n in recipients(config)))
    print("Required approved template:", config["template"], config["language"])
    sender = config.get("phone_number_id", "")
    sender = input(f"Meta Phone Number ID [{sender}] (Enter to keep): ").strip() or sender
    if not sender.isascii() or not sender.isdigit():
        raise SystemExit("Invalid sender ID. Nothing saved.")
    token = getpass.getpass("Paste NEW access token (hidden): ").strip()
    if not token or any(c.isspace() for c in token):
        raise SystemExit("Invalid token. Nothing saved.")
    config["phone_number_id"] = sender
    (root / "whatsapp.token.local").write_text(token, encoding="utf8")
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf8")
    print("Settings saved. Fresh paper entries can now trigger submissions. No test sent.")


if __name__ == "__main__":
    main()
