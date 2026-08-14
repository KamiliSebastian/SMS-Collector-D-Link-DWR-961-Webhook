# SMS Collector (D-Link DWR-961 → Home Assistant)

Kolektor cyklicznie loguje się do routera D-Link DWR-961, pobiera skrzynkę
odbiorczą SMS, deduplikuje wiadomości po polu `tag` i:

- dopisuje nowe wiadomości do `data/messages.ndjson` (historia),
- wysyła nowe wiadomości jako webhook do Home Assistant.

Dane są trzymane lokalnie w plikach — bez bazy danych i bez MQTT.

## Pliki

| Plik | Rola |
| --- | --- |
| `collector.py` | główna logika (logowanie, pobieranie, dedup, webhook) |
| `requirements.txt` | zależności Pythona (`requests`) |
| `Dockerfile` | obraz kontenera |
| `docker-compose.yml` | uruchomienie usługi |
| `.env` | Twoja konfiguracja (skopiuj z `.env.example`) |
| `data/` | historia: `seen_tags.json` + `messages.ndjson` |

## Uruchomienie

1. Skopiuj konfigurację i uzupełnij:
   ```bash
   cp .env.example .env
   ```
2. W `.env` ustaw:
   - `ROUTER_URL`, `ROUTER_USERNAME`, `ROUTER_PASSWORD`,
   - `HA_WEBHOOK_URL` (patrz niżej).
3. Uruchom:
   ```bash
   docker compose up -d --build
   ```
4. Logi:
   ```bash
   docker compose logs -f
   ```

## Konfiguracja webhooka w Home Assistant

1. W HA: **Ustawienia → Automatyzacje i sceny → Utwórz automatyzację**.
2. Dodaj wyzwalacz **Webhook** (HA wygeneruje `webhook_id`).
3. W akcji dodaj **Wywołanie usługi** `Persistent notification: Create`
   (zobacz też `automations/webhook_sms.yaml` w tym repozytorium).
4. Skopiuj `webhook_id` i wstaw do `HA_WEBHOOK_URL`:
   ```
   HA_WEBHOOK_URL=http://ADRES_HA:8123/api/webhook/TWOJ_WEBHOOK_ID
   ```

## Wysyłka SMS

### 1. Przez CLI (testy)

```bash
python send_sms.py "+48123456789" "Treść wiadomości"
```

Skrypt ładuje dane z `.env`, loguje się do routera i wywołuje `/webpost.cgi`
(`CfgType=sms_action`, `type=sms_send`). Odpowiedź `cmd_status: Done` oznacza,
że router przyjął wiadomość.

### 2. Przez webhook (endpoint HTTP)

Kolektor uruchamia też prosty serwer HTTP. Nową wiadomość wysyłasz POST-em:

```bash
curl -X POST http://ADRES_KOLEKTORA:8000/send \
  -H "Content-Type: application/json" \
  -d '{"phone":"+48123456789","msg":"Treść wiadomości"}'
```

Endpoint przyjmuje JSON z polami:

| Pole | Wymagane | Opis |
| --- | --- | --- |
| `phone` | tak* | numer odbiorcy (`phone`, `number` lub `target_number`) |
| `msg` | tak* | treść (`msg`, `message`, `text` lub `content`) |

\* Jeżeli w `.env` ustawisz `SEND_DEFAULT_PHONE`, to `phone` może zostać pominięte.
Odpowiedź 200 zwraca `{"ok": true, "router_response": {...}}`.

Dodatkowe endpointy:

- `GET /health` → `{"ok": true}` (kontrola żywotności).

Zabezpieczenie: ustaw `SEND_TOKENS` w `.env` (lista, oddzielana przecinkami
lub nowymi liniami). Wtedy wymagany jest nagłówek
`Authorization: Bearer <token>` lub `X-Token: <token>`. Przykład wywołania:

```bash
curl -X POST http://ADRES_KOLEKTORA:8000/send \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer TWOJ_TOKEN" \
  -d '{"msg":"Treść wiadomości"}'
```

## Format danych wysyłanych do HA

Webhook otrzymuje JSON:

```json
{
  "tag": "inbox.26/08/12 23:57:09.local.2",
  "phone": "2580",
  "date": "26/08/12 23:57:09",
  "msg": "Treść wiadomości",
  "read": 1,
  "storeInSim": 0,
  "fetched_at": "2026-08-13T18:00:00+0200"
}
```

## Historia (NDJSON)

Każda nowa wiadomość to jeden wiersz JSON w `data/messages.ndjson`.
Deduplikację zapewnia `data/seen_tags.json` — lista widzianych `tag`.

## Zmienne środowiskowe

| Zmienna | Domyślnie | Opis |
| --- | --- | --- |
| `ROUTER_URL` | `http://192.168.1.1` | adres routera |
| `ROUTER_USERNAME` | `admin` | użytkownik panelu |
| `ROUTER_PASSWORD` | — | hasło (plaintext) |
| `HA_WEBHOOK_URL` | — | pełny URL webhooka HA |
| `POLL_INTERVAL` | `300` | interwał odpytywania w sekundach |
| `DATA_DIR` | `/data` | katalog historii |
| `REQUEST_TIMEOUT` | `15` | timeout zapytań do routera |
| `WEBHOOK_TIMEOUT` | `10` | timeout webhooka |
| `SEND_PORT` | `8000` | port endpointu POST `/send` |
| `SEND_TOKENS` | — | lista dozwolonych tokenów API |
| `SEND_DEFAULT_PHONE` | — | numer domyślny, gdy brak `phone` |
