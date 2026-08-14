"""Kolektor SMS dla routera D-Link DWR-961.

Cyklicznie loguje się do routera, pobiera skrzynkę odbiorczą SMS,
deduplikuje wiadomości po polu ``tag`` i:

- dopisuje nowe wiadomości do ``data/messages.ndjson`` (historia),
- wysyła je jako webhook do Home Assistant (persistent notification).

Dodatkowo wystawia endpoint HTTP do wysyłki SMS (POST /send).

Konfiguracja przez zmienne środowiskowe (patrz ``.env.example``).
"""

import html
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("sms-collector")

# ---------------------------------------------------------------------------
# Konfiguracja
# ---------------------------------------------------------------------------
ROUTER_URL = os.getenv("ROUTER_URL", "http://192.168.1.1").rstrip("/")
ROUTER_USERNAME = os.getenv("ROUTER_USERNAME", "admin")
ROUTER_PASSWORD = os.getenv("ROUTER_PASSWORD", "")

HA_WEBHOOK_URL = os.getenv("HA_WEBHOOK_URL", "").strip()

DATA_DIR = os.getenv("DATA_DIR", "/data")
SEEN_PATH = os.path.join(DATA_DIR, "seen_tags.json")
NDJSON_PATH = os.path.join(DATA_DIR, "messages.ndjson")

REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "15"))
WEBHOOK_TIMEOUT = int(os.getenv("WEBHOOK_TIMEOUT", "10"))

SEND_PORT = int(os.getenv("SEND_PORT", "8000"))
SEND_DEFAULT_PHONE = os.getenv("SEND_DEFAULT_PHONE", "").strip()


def _load_send_tokens() -> set:
    """Wczytuje dozwolone tokeny z SEND_TOKENS (przecinki lub nowe linie)."""
    raw = os.getenv("SEND_TOKENS", os.getenv("SEND_TOKEN", "")).strip()
    if not raw:
        return set()
    tokens = set()
    for part in raw.replace(",", "\n").splitlines():
        part = part.strip()
        if part:
            tokens.add(part)
    return tokens


SEND_TOKENS = _load_send_tokens()

try:
    POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "300"))
except ValueError:
    POLL_INTERVAL = 300
POLL_INTERVAL = max(POLL_INTERVAL, 10)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------
# Kodowanie hasła (odtworzenie funkcji ``encode_passwd`` z login.html)
# ---------------------------------------------------------------------------
def encode_passwd(passtext: str) -> str:
    # Odtworzenie funkcji encode_passwd z login.html routera.
    #
    # Dla kazdego znaku bierzemy jego kod dziesietny (np. 'H' -> 72) i
    # ostatnia cyfre tego kodu zastepujemy jej kodem ASCII:
    #   digital.charCodeAt(d) == ord(str(d))
    # Przyklad (komentarz z login.html):
    #   "1250" = "12" + '50' = "122" -> 122 -> 'z'
    encode_str = ""
    for ch in passtext:
        num = str(ord(ch))
        if len(num) == 1:
            encode_str += "00" + str(ord(num[0]))
        elif len(num) == 2:
            encode_str += "0" + num[0] + str(ord(num[1]))
        else:  # len == 3
            encode_str += num[:2] + str(ord(num[2]))
    return encode_str


# ---------------------------------------------------------------------------
# Sesja i logowanie do routera
# ---------------------------------------------------------------------------
def build_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "pl",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"{ROUTER_URL}/",
            "DNT": "1",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        }
    )
    return session


def login(session: requests.Session) -> bool:
    """Loguje do routera i przygotowuje ciasteczka sesji."""
    session.get(f"{ROUTER_URL}/login.html", timeout=REQUEST_TIMEOUT)
    session.post(
        f"{ROUTER_URL}/login.cgi",
        data={"check_attempt_count": "1"},
        timeout=REQUEST_TIMEOUT,
    )

    encoded = encode_passwd(ROUTER_PASSWORD)
    response = session.post(
        f"{ROUTER_URL}/login.cgi",
        data={"uname": ROUTER_USERNAME, "passwd": encoded},
        headers={"X-Date": str(int(time.time()))},
        timeout=REQUEST_TIMEOUT,
    )

    if response.status_code != 200 or "remain" not in response.text:
        log.error("Logowanie nieudane: HTTP %s, body=%r", response.status_code, response.text[:200])
        return False

    qsess = session.cookies.get("qSessId")
    if not qsess:
        log.error("Brak ciasteczka qSessId po logowaniu")
        return False

    # Ciasteczka ustawiane przez stronę po zalogowaniu (wymagane przez /data.ria)
    session.cookies.set("DWRLOGGEDID", qsess)
    session.cookies.set("DWRLOGGEDUSER", ROUTER_USERNAME)
    session.cookies.set("DWRLOGGEDTIMEOUT", "300")

    session.post(
        f"{ROUTER_URL}/login.cgi",
        data={"check_valid": f"qSessId={qsess}"},
        timeout=REQUEST_TIMEOUT,
    )
    return True


def fetch_inbox(session: requests.Session) -> list[dict]:
    """Pobiera listę wiadomości ze skrzynki odbiorczej."""
    response = session.get(
        f"{ROUTER_URL}/data.ria?CfgType=sms_action&cont=inbox&index=0",
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    data = response.json()

    total = int(data.get("total", 0))
    messages = []
    for i in range(1, total + 1):
        msg = data.get(f"M{i}")
        if msg:
            messages.append(msg)
    return messages


# ---------------------------------------------------------------------------
# Wysyłanie SMS
# ---------------------------------------------------------------------------
def get_auth_id(session: requests.Session) -> str:
    """Pobiera jednorazowy token ``authID`` wymagany przez /webpost.cgi."""
    response = session.get(
        f"{ROUTER_URL}/data.ria?token=1",
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return response.text.strip()


def send_sms(session: requests.Session, phone: str, message: str) -> dict:
    """Wysyła SMS przez router (D-Link DWR-961).

    Zwraca odpowiedź JSON z /webpost.cgi.
    """
    auth_id = get_auth_id(session)

    payload = {
        "CfgType": "sms_action",
        "type": "sms_send",
        "msg": message,
        "phone_list": phone,
        "authID": auth_id,
    }

    response = session.post(
        f"{ROUTER_URL}/webpost.cgi",
        data=json.dumps(payload),
        headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return response.json()


# ---------------------------------------------------------------------------
# Wysyłka SMS przez webhook (serwer HTTP)
# ---------------------------------------------------------------------------
def send_sms_via_webhook(phone: str, message: str) -> dict:
    """Wysyła SMS w osobnym zalogowanym połączeniu (dla webhooka)."""
    session = build_session()
    if not login(session):
        raise RuntimeError("Nie udało się zalogować do routera")
    return send_sms(session, phone, message)


class SmsWebhookHandler(BaseHTTPRequestHandler):
    """Prosty endpoint HTTP: POST /send {"phone": "...", "msg": "..."}."""

    def _send_json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        if not SEND_TOKENS:
            return True
        auth = self.headers.get("Authorization", "")
        token = self.headers.get("X-Token", "")
        if token and token in SEND_TOKENS:
            return True
        if auth.startswith("Bearer "):
            return auth[len("Bearer "):] in SEND_TOKENS
        return False

    def do_GET(self) -> None:
        if self.path == "/health":
            self._send_json(200, {"ok": True})
        else:
            self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        if self.path not in ("/send", "/"):
            self._send_json(404, {"ok": False, "error": "not found"})
            return

        if not self._authorized():
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw.decode("utf-8") if raw else "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_json(400, {"ok": False, "error": "invalid json"})
            return

        phone = (
            payload.get("phone")
            or payload.get("number")
            or payload.get("target_number")
            or SEND_DEFAULT_PHONE
        )
        message = (
            payload.get("msg")
            or payload.get("message")
            or payload.get("text")
            or payload.get("content")
        )

        if not phone or not message:
            self._send_json(400, {"ok": False, "error": "phone and msg are required"})
            return

        try:
            result = send_sms_via_webhook(phone, message)
        except Exception as exc:  # noqa: BLE001
            log.exception("Błąd wysyłki SMS z webhooka")
            self._send_json(500, {"ok": False, "error": str(exc)})
            return

        log.info("SMS wysłany przez webhook na %s", phone)
        self._send_json(200, {"ok": True, "router_response": result})

    def log_message(self, format, *args):  # noqa: A002
        log.info("HTTP %s", format % args)


def start_http_server():
    server = ThreadingHTTPServer(("0.0.0.0", SEND_PORT), SmsWebhookHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="sms-webhook")
    thread.start()
    return server, thread


# ---------------------------------------------------------------------------
# Przechowywanie: NDJSON + zbiór widzianych tagów
# ---------------------------------------------------------------------------
def load_seen(path: str) -> set[str]:
    if not os.path.exists(path):
        return set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return set(data) if isinstance(data, list) else set()
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Nie udało się odczytać %s: %s", path, exc)
        return set()


def save_seen(path: str, seen: set[str]) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def append_ndjson(path: str, record: dict) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# Dostawa do Home Assistant
# ---------------------------------------------------------------------------
def send_webhook(url: str, record: dict) -> bool:
    try:
        response = requests.post(
            url,
            json=record,
            timeout=WEBHOOK_TIMEOUT,
            headers={"User-Agent": "sms-collector/1.0"},
        )
        if response.status_code in (200, 201, 202):
            log.info("Webhook wysłany: tag=%s", record.get("tag"))
            return True
        log.warning("Webhook odpowiedział HTTP %s: %s", response.status_code, response.text[:200])
        return False
    except requests.RequestException as exc:
        log.warning("Webhook nie powiódł się: %s", exc)
        return False


# ---------------------------------------------------------------------------
# Główny przebieg
# ---------------------------------------------------------------------------
def process_once() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)

    session = build_session()
    try:
        if not login(session):
            return

        messages = fetch_inbox(session)
    except requests.RequestException as exc:
        log.error("Błąd komunikacji z routerem: %s", exc)
        return
    except json.JSONDecodeError:
        log.error("Router zwrócił niepoprawny JSON dla skrzynki SMS")
        return

    if not messages:
        log.info("Brak wiadomości w skrzynce")
        return

    seen = load_seen(SEEN_PATH)
    new_count = 0

    for msg in messages:
        tag = msg.get("tag")
        if not tag or tag in seen:
            continue

        record = {
            "tag": tag,
            "phone": msg.get("phone", ""),
            "date": msg.get("date", ""),
            "msg": html.unescape(msg.get("msg", "")),
            "read": msg.get("read"),
            "storeInSim": msg.get("storeInSim"),
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }

        # 1) najpierw powiadomienie (jeśli skonfigurowane);
        #    jeśli się nie uda, zostawiamy tag nieoznaczony i ponowimy przy
        #    następnym przebiegu.
        if HA_WEBHOOK_URL and not send_webhook(HA_WEBHOOK_URL, record):
            log.warning("Pomijam oznaczenie tagu (webhook nie powiódł się): %s", tag)
            continue

        # 2) historia + oznaczenie jako widziany
        append_ndjson(NDJSON_PATH, record)
        seen.add(tag)
        new_count += 1

    if new_count:
        log.info("Zapisano %d nowych wiadomości (w sumie widzianych: %d)", new_count, len(seen))
        save_seen(SEEN_PATH, seen)
    else:
        log.info("Brak nowych wiadomości (widzianych: %d)", len(seen))


def main() -> None:
    log.info("Start kolektora SMS (router=%s, interwał=%ds)", ROUTER_URL, POLL_INTERVAL)
    if not ROUTER_PASSWORD:
        log.error("ROUTER_PASSWORD nie jest ustawione")
        return
    if not HA_WEBHOOK_URL:
        log.warning("HA_WEBHOOK_URL nie jest ustawione - powiadomienia będą wyłączone")

    start_http_server()
    auth_info = "bez tokenu (OTWARTY)" if not SEND_TOKENS else f"z {len(SEND_TOKENS)} tokenami"
    log.info("Endpoint wysyłki SMS nasłuchuje na 0.0.0.0:%d (POST /send) %s", SEND_PORT, auth_info)

    while True:
        started = time.time()
        try:
            process_once()
        except Exception:  # noqa: BLE001 - pętla musi przetrwać błędy
            log.exception("Nieoczekiwany błąd w process_once")
        elapsed = time.time() - started
        sleep_for = max(POLL_INTERVAL - elapsed, 1)
        log.info("Następny przebieg za %.0fs", sleep_for)
        time.sleep(sleep_for)


if __name__ == "__main__":
    main()