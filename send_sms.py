"""Pomocniczy skrypt do wysyłki SMS przez router (do testów).

Użycie:
    python send_sms.py "NUMER" "TREŚĆ"

Ładuje konfigurację z pliku .env znajdującego się obok skryptu.
"""

import os
import sys

# Wczytaj .env z katalogu skryptu (prosty parser, bez zależności)
HERE = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(HERE, ".env")
if os.path.exists(ENV_PATH):
    with open(ENV_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip())

import collector  # noqa: E402


def main() -> None:
    if len(sys.argv) < 3:
        print("Użycie: python send_sms.py \"NUMER\" \"TREŚĆ\"", file=sys.stderr)
        sys.exit(2)

    phone = sys.argv[1]
    message = sys.argv[2]

    session = collector.build_session()
    if not collector.login(session):
        print("Błąd logowania do routera.", file=sys.stderr)
        sys.exit(1)

    try:
        result = collector.send_sms(session, phone, message)
    except Exception as exc:  # noqa: BLE001
        print(f"Błąd wysyłki: {exc}", file=sys.stderr)
        sys.exit(1)

    print("Odpowiedź routera:", result)


if __name__ == "__main__":
    main()