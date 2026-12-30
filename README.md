# hermes-bridge

Nimmt gesprochene Aufträge aus der Android-App [WhisperLoom](https://github.com/CTreitges/whisperloom-android)
entgegen und gibt sie an deinen eigenen [Hermes](https://github.com/NousResearch/hermes)-Agenten weiter.
Die Antwort kommt dort an, wo du dem Agenten sonst schreibst.

> **In English:** a small self-hosted FastAPI service. WhisperLoom's home screen widget records
> your voice, transcribes it on the phone's chosen engine and POSTs the text here; this service
> hands it to your Hermes agent and delivers the answer to your messenger. One endpoint, one
> bearer token, no accounts anywhere. Code and comments are in German.

Warum das existiert: Telegram transkribiert Sprachnachrichten selbst, und zwar schlechter als
WhisperLoom. Also spricht man ins Widget, und WhisperLoom erkennt den Text mit dem Zugang, den
du ohnehin eingerichtet hast.

## Was du brauchst

- Einen Rechner, der dauerhaft läuft und aus dem Internet erreichbar ist (VPS, Heimserver mit
  Portfreigabe oder Tailscale), 64-Bit-Linux. **Python 3.11 bis 3.14** (entwickelt und getestet mit 3.12).
- Einen eingerichteten Hermes-Agenten auf demselben Rechner, mit laufendem Gateway und einem
  Messenger-Ziel (getestet mit Telegram). `hermes send --list telegram` muss ein Ziel zeigen, und
  `hermes chat --help` muss `--query-file` kennen (sonst Hermes aktualisieren).
- TLS davor. Ohne HTTPS geht das Token im Klartext über die Leitung. Ein Reverse-Proxy genügt,
  Beispiele unten.
- WhisperLoom **3.4.0 oder neuer** auf dem Telefon.

Der Dienst bindet ausschließlich auf `127.0.0.1` — nach außen führt einzig der Reverse-Proxy.

## Ablauf eines Auftrags

1. `POST /v1/task` mit Bearer-Token. Antwort **202**, sofort.
2. Das Transkript wird als `sprachauftrag-<datum>.md` geschrieben und per
   `hermes send --to telegram:<chat> "[[as_document]] MEDIA:<pfad>"` in den Chat gelegt.
   Das passiert noch während der Anfrage: scheitert es, bekommt die App **503** und kann es
   erneut versuchen. Ohne `[[as_document]]` käme die Datei als normale Nachricht an.
3. Danach, im Hintergrund: `hermes chat --query-file - -Q` lässt den Agenten arbeiten, und die
   Antwort geht per `hermes send` in denselben Chat. Auftrag und Antwort gehen über stdin, stehen
   also nicht in der Prozessliste.

Gemessen liegt ein einfacher Auftrag bei rund 16 Sekunden vom Abschicken bis zur Antwort.

<details>
<summary>Warum nicht über einen Cron-Job (wie in v1)?</summary>

Die erste Fassung legte einen Cron-Einmaljob an. Das brachte `attach_to_session` mit — die
Antwort landete auch in der Chat-Sitzung, der Agent erinnerte sich dort daran. Es kostete aber
60 bis 120 Sekunden: Hermes' kleinste Zeiteinheit ist die Minute, und der eingebaute Ticker
läuft im 60-Sekunden-Takt. Der Agentenlauf selbst dauert rund sieben Sekunden. Der Direktaufruf
gibt `attach_to_session` auf und ist dafür fünfmal schneller.

Dabei fiel auch ein stiller Fehler auf: Hermes stellt jedem Cron-Prompt den Hinweis voran, bei
„nichts Neues zu berichten" mit `[SILENT]` zu antworten. Für einen Überwachungsjob ist das
richtig, für einen Sprachauftrag genau verkehrt — der Agent schwieg, und im Protokoll stand
„completed successfully". Siehe PR #2.
</details>

## Schnittstelle

```
POST /v1/task
Authorization: Bearer <token>
Content-Type: application/json

{"transcript": "…", "request_id": "<uuid>", "recorded_at": "<ISO-8601>",
 "duration_ms": 12345, "source": "widget"}
```

| Code | Wann |
|---|---|
| 202 | angenommen (`duplicate: true`, wenn die `request_id` schon da war) |
| 400 | Transkript leer |
| 401 | Token fehlt, stimmt nicht oder taugt nicht (Beispielwert, unter 32 Zeichen) |
| 413 | Anfrage größer als 256 KB |
| 422 | Transkript länger als 20 000 Zeichen, `request_id` mit anderen Zeichen als Buchstaben, Ziffern, `_` und `-`, ungültiger Text oder `Content-Type: application/json` fehlt |
| 429 | mehr als 30 Aufträge pro Minute oder schon zwei in Arbeit; die App versucht es rund 150 s lang selbst erneut |
| 503 | Übergabe gescheitert, Grund im Protokoll — die `request_id` wird wieder freigegeben. Oder derselbe Auftrag wird gerade noch angenommen; die App versucht es selbst erneut |

`GET /health` verrät nichts Geheimes: `{"status": "ok", "configured": true}`.

Die `request_id` bleibt über alle Wiederholungen der App gleich; dieselbe Id wird nur einmal
ausgeführt (eine Stunde lang gemerkt). Scheitert die Übergabe, wird sie wieder freigegeben —
sonst wäre der Auftrag eine Stunde gesperrt, obwohl nichts passiert ist. `duplicate: true` gibt
es erst, wenn die Übergabe geglückt ist: vorher könnte der erste Versuch noch scheitern.

Ist Hermes fertig, geht die Antwort sofort hinaus, auch wenn ein von ihm gestarteter Befehl noch
weiterläuft. Der Dienst beendet diesen Befehl nicht, liest seine Ausgabe aber nicht mehr: schreibt er
noch etwas dorthin, bricht er meist ab. Nach dem Zeitlimit beendet der Dienst den Agenten samt allem, was in dessen Prozessgruppe läuft.
Dasselbe passiert, sobald der Agent und die von ihm gestarteten Befehle zusammen mehr als 4 MB ausgeben; eine halbe Antwort kommt dann nicht in den Chat.
Wird ein Lauf nicht fertig (Zeitlimit, zu viel Ausgabe, Abbruch, leere Antwort), sagt die Meldung im Chat, dass ein
Teil schon erledigt sein kann und dass vom Agenten gestartete Befehle noch laufen können. In den
Meldungen des Dienstes stehen keine Fehlertexte und Pfade von Hermes, die gibt es im Protokoll.

Ein leeres Transkript beantwortet der Dienst mit 400, **nachdem** er das Token geprüft hat.
Genau darauf baut „Verbindung prüfen" in der App: 400 heißt „erreichbar und Token stimmt",
401 heißt „Token falsch" — und es entsteht weder ein Auftrag noch Rate-Limit-Verbrauch.

## Einrichten

```bash
git clone https://github.com/CTreitges/hermes-bridge.git ~/hermes-bridge
cd ~/hermes-bridge
python3 -m venv .venv && .venv/bin/pip install --require-hashes --only-binary :all: -r requirements.lock

cp .env.example .env && chmod 600 .env
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # Token erzeugen, in .env eintragen
```

Die `.env` gehört **nicht** ins Repo (steht in `.gitignore`). Die Chat-ID kann leer bleiben —
dann holt der Dienst sie beim ersten Auftrag über `hermes send --list telegram`, und sie steht
in keiner Datei.

Dienst als systemd-User-Unit (läuft ohne root, überlebt den Neustart mit `loginctl enable-linger`):

```bash
mkdir -p ~/.config/systemd/user
sed "s|/home/chris|$HOME|g" deploy/hermes-bridge.service > ~/.config/systemd/user/hermes-bridge.service
systemctl --user daemon-reload && systemctl --user enable --now hermes-bridge
curl -s localhost:8093/health
```

`requirements.lock` nennt jedes Paket mit Version und Prüfsumme; pip lehnt eine Datei ab, die nicht
dazu passt. Nach einem Update des Repos denselben `pip install`-Befehl noch einmal ausführen und den
Dienst neu starten.

Läuft der Dienst schon, bevor das Token da ist, ist das in Ordnung: ohne brauchbares `BRIDGE_TOKEN`
beantwortet er jeden Auftrag mit 401, meldet `"configured": false` und nennt den Grund im Protokoll.

### TLS davor

Caddy (kümmert sich selbst um das Zertifikat):

```caddyfile
hermes-bridge.example.de {
	encode zstd gzip
	header X-Robots-Tag "noindex, nofollow, noarchive"
	request_body {
		max_size 256KB
	}
	reverse_proxy 127.0.0.1:8093
}
```

nginx, falls schon vorhanden:

```nginx
location / {
    client_max_body_size 256k;
    proxy_pass http://127.0.0.1:8093;
    proxy_set_header Host $host;
}
```

Die Größengrenze hält zu große Anfragen schon am Proxy ab. Der Dienst hat dieselbe Grenze noch
einmal selbst (`MAX_BODY_BYTES`). Ein Transkript mit 20 000 Zeichen passt gut hinein.

### In der App eintragen

Einstellungen → **Erweiterte Optionen**: Schalter an, **Server-Adresse**
(`https://hermes-bridge.example.de`, ohne Pfad — `/v1/task` hängt die App selbst an), **Token**,
dann **Verbindung prüfen**. Es muss „Verbunden · x,x s" erscheinen. Danach das Widget
„Sprachauftrag" auf den Startbildschirm legen.

## Konfiguration

Alles Geheime steht in `.env`, nichts davon im Repo:

| Schlüssel | Pflicht | Bedeutung |
|---|---|---|
| `BRIDGE_TOKEN` | ja | Was die App im `Authorization`-Header mitschickt. Zufällig, mindestens 32 Zeichen. |
| `HERMES_CHAT_ID` | nein | Ziel-Chat. Leer = zur Laufzeit von Hermes erfragen (steht dann in keiner Datei). |

Pfade und Grenzwerte stehen in `app/config.py`: Hermes-Verzeichnis, Zeitlimits
(`AGENT_TIMEOUT_S` = 600 s für den Agentenlauf, 30 s für die kurzen Aufrufe), gleichzeitige Läufe,
Idempotenz-Dauer, Rate-Limit, Höchstlänge des Transkripts, größte Ausgabe von Hermes (`MAX_AUSGABE_BYTES`).

## Wenn etwas nicht klappt

```bash
systemctl --user status hermes-bridge
journalctl --user -u hermes-bridge -n 50 --no-pager
```

Der Dienst protokolliert jeden Schritt sichtbar:

```
INFO hermes-bridge: Auftrag abc-123 angenommen, Agent laeuft
INFO hermes-bridge: Agent fertig (412 Zeichen), stelle zu
INFO hermes-bridge: Antwort zugestellt
INFO hermes-bridge: Auftrag abc-123 beantwortet
```

- **„Verbindung prüfen" meldet 401** — Token in `.env` und App stimmen nicht überein. Nach jeder
  Änderung an `.env`: `systemctl --user restart hermes-bridge`.
- **503 „Hermes nicht erreichbar"** — läuft das Gateway (`systemctl --user status hermes-gateway`)?
  Zeigt `hermes send --list telegram` ein Ziel? Dieselbe Meldung kommt, wenn die Platte voll ist
  oder das Verzeichnis für temporäre Dateien nicht beschreibbar ist. Der Grund steht im Protokoll.
- **429 „Es laufen schon genug Auftraege"** — zwei Läufe sind noch in Arbeit. Die App versucht es rund
  150 s lang selbst erneut, ein Lauf darf aber bis zu zehn Minuten dauern. Sind beide Plätze so
  lange belegt, zeigt das Widget einen Fehler. Der Text bleibt erhalten, ein Tipp sendet ihn neu.
- **Dokument kommt an, Antwort nicht** — dann wurde der Agentenlauf nicht fertig, oder die Antwort
  ließ sich nicht zustellen. Der Auftraggeber bekommt eine Meldung im Chat, die das unterscheidet:
  „nicht fertig" heißt, ein Teil kann erledigt sein; „ausgeführt, aber nicht zugestellt" heißt,
  nicht wiederholen; „konnte nicht bearbeitet werden" heißt, der Agent ist gar nicht gestartet,
  Wiederholen ist richtig. Einzelheiten stehen in `~/.hermes/logs/agent.log`. Kam auch die Meldung nicht
  durch, steht der Grund mit der Auftragsnummer im Protokoll des Dienstes.
- **Der Agent antwortet mit anderem Modell oder anderen Einstellungen** — vielleicht ist
  `~/.hermes/config.yaml` kaputt. Hermes bricht dann nicht ab, sondern arbeitet mit der letzten
  guten Sicherung oder mit Vorgabewerten weiter.
- **Nichts kommt an, das Widget bleibt auf „Wird gesendet …"** — meist fehlt dem Telefon das Netz.
  Ein Tipp auf die Fläche sieht nach, ob der Auftrag noch eingeplant ist, und reiht ihn nötigenfalls
  neu ein.

## Was dieser Dienst nie tut

`hermes gateway run`, `cron tick`, `systemctl restart hermes-gateway`, und Schreiben an
`~/.hermes/config.yaml` (lebende Datei, nur über `hermes config set`). Ein Test hält das fest.

## Tests

```bash
.venv/bin/pip install --require-hashes --only-binary :all: -r requirements-dev.txt
.venv/bin/python -m pytest tests/ -q
```

Hermes ist in allen Tests ersetzt — es wird nie echt zugestellt und nie ein echter Agent gestartet.

### Pakete anheben

Version in `requirements.txt` ändern, dann beide Dateien mit [uv](https://docs.astral.sh/uv/) neu erzeugen:

```bash
./lock.sh
```

## Lizenz

MIT.
