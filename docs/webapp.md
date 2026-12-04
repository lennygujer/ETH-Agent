# Web-App: Chats wie in Open WebUI, plus Ausschnitte aus den Unterlagen

Die Web-App läuft im selben Dienst wie die Schnittstelle für Open WebUI (`eth-agent serve`, Port 8100) unter `/app`.

- **Links:** alle Chats, nach **Fach** gruppiert (neueste zuerst), mit Suche über Titel und Inhalt. Das Menü
  „…“ neben einem Chat: *Titel neu erzeugen*, *Umbenennen*, *Löschen*. Gruppen lassen sich zuklappen.
- **Mitte:** der Chat. Hier funktioniert alles wie in Open WebUI: Fragen, `/physik`, `/check` (mit Foto), `/learn`,
  `/diagnose`, `/lernkarte` (Mindmap wird gezeichnet) …
- **Plus-Knopf links in der Eingabe:**
  - *Ausschnitt aus Dokument*: Fach und PDF wählen → das Dokument öffnet sich rechts im Rahmen-Modus → Rahmen ziehen
    → der Ausschnitt hängt als Vorschaubild an der Eingabe. Dann *Versteh ich nicht*, *Schritt für Schritt*,
    *Intuition*, *Beispiel* klicken oder selbst etwas fragen.
  - *Neuer Rahmen im offenen Dokument*, wenn schon eines offen ist.
  - *Bild anhängen*, z. B. das Foto deines Lösungswegs für `/check` (wird im Browser auf 2000 px verkleinert).
- **Rechts (bei Bedarf):** das Dokument. Stellen, zu denen du schon gefragt hast, sind **markiert** (gestrichelt; der
  aktuelle Chat orange). Klick auf eine Markierung öffnet den zugehörigen Chat. Quellen in Antworten öffnen das
  Dokument an der richtigen Seite.

Bilder bleiben genauso angehängt: Nach einer Nachricht mit Foto steht in der Eingabe „bezieht sich auf: dein Bild“.
Folgefragen wie „Stimmt es, was ich gemacht habe?“ schicken das Foto wieder mit (X entfernt es).

**`/check` mit Foto:** `/check Ex_9` plus Foto genügt – der Agent erkennt die (Teil-)Aufgabe auf dem Bild (kurzer
Codex-Aufruf). Ist das nicht eindeutig, fragt er nach; die Antwort „1e“ setzt die Korrektur mit demselben Foto fort.
Das gilt auch in Open WebUI.

Nach einer Frage zu einem Ausschnitt bleibt er als „bezieht sich auf“ angehängt: Nachfragen gehen weiter an diese
Stelle. Mit dem X am Vorschaubild wird daraus wieder ein normaler Chat.

**Letzte Frage bearbeiten / neu generieren:** Unter der letzten Frage eines Chats steht *Bearbeiten*, unter der
letzten Antwort *Neu generieren*. Beides ersetzt nur das letzte Paar aus Frage und Antwort; frühere Nachrichten
bleiben unverändert (und lassen sich nicht bearbeiten). Rahmen und angehängte Bilder bleiben dabei erhalten. Wird die
erste Frage eines Chats bearbeitet, wird auch der Titel neu erzeugt.
Hinweis: Bei `/check`, `/learn` und `/diagnose` trägt jede neue Antwort wieder Belege in die Lernkarte ein.

**Titel:** Jeder neue Chat bekommt sofort einen vorläufigen Titel (erste Worte bzw. Datei und Seite). Nach der
ersten Antwort erzeugt ein kurzer Codex-Aufruf (Denkaufwand niedrig, bis 180 s) einen passenden Titel – auch nach
Befehlen wie `/learn` oder `/check`. Klappt das nicht (Limit, Zeitüberschreitung), steht der Grund in den
Arbeitsschritten, und es wird bei den nächsten Nachrichten erneut versucht (höchstens 3-mal). In `/verbrauch`
erscheinen diese Aufrufe als „Chat-Titel (Web-App)“.

- *Titel neu erzeugen* im Menü „…“ neben einem Chat (auch für selbst umbenannte Chats).
- Für alle bestehenden Chats auf einmal: `~/eth-agent/app/.venv/bin/eth-agent titel`
- `web_titles: simple` in `config.yaml` schaltet die generierten Titel ab (nur die kostenlosen).
- Selbst umbenannte Chats werden nie automatisch überschrieben.

**Fach eines Chats:** beim Ausschnitt das Fach der Datei, sonst das Fach, in dem der Agent geantwortet hat (`/physik …`
oder automatisch). Chats ohne erkennbares Fach stehen unter „Ohne Fach“.

**Gespeichert** wird alles auf dem Server in `data/chats.sqlite` – also auf allen Geräten gleich. Angehängte Bilder
liegen in `data/chat_files/<chat>/` (verkleinert auf 2000 px) und werden mit dem Chat gelöscht. Ausschnitte werden bei
Bedarf aus der PDF neu erzeugt (Cache in `data/cache/regions/`).

Taste `R` schaltet den Rahmen-Modus ein oder aus. Auf dem Handy öffnet sich das Dokument im Vollbild und schliesst nach
dem Rahmen-Ziehen von selbst.

## Aus GoodNotes senden

Mit dem iOS-Kurzbefehl „An ETH-Agent“ geht eine Seite direkt aus dem Teilen-Menü an den Agenten; der neue Chat öffnet
sich in der Web-App und zeigt den Fortschritt, bis die Antwort da ist. Einrichtung: [kurzbefehl.md](kurzbefehl.md).

## Design

- Farben: nur `#207bff` (Hauptfarbe: Knöpfe, Links, aktiver Chat, Rahmen), `#4ea5ff` (Hover, Linien, Markierungen)
  und `#f5f7fa` (Hintergrund). Flächen und Linien sind dieselben Farben halbtransparent. Einzige Ausnahme ist der
  Fliesstext in einem sehr dunklen Blau (`#0b2b5e`): `#207bff` auf `#f5f7fa` ist für längeren Text zu
  kontrastarm. Alle Werte stehen als Variablen oben in `web/index.html` (`--c1`, `--c2`, `--c3`, `--ink`).
- Schrift: **Satoshi** (variable, `web/fonts/`), selbst gehostet unter `/app/fonts/`. Lizenz: ITF Free Font
  License (`web/fonts/Satoshi-LICENSE-FFL.txt`) – erlaubt Selbst-Hosting für eigene Websites/Apps, aber **keine
  Weitergabe**. Das Repo deshalb nicht öffentlich machen (oder die Schriftdateien vorher entfernen).
- Ausnahmen bei der Schrift: Formeln (KaTeX-Mathe-Schrift) und Code-Blöcke (Festbreitenschrift, damit Einrückungen
  stimmen). PDFs werden so angezeigt, wie sie sind.

## Was im Hintergrund passiert

`POST /api/ui/send` bekommt Text, Chat-ID und optional Rahmen (Fach, Datei, Seite, relativ 0–1) oder Bilder.
Ohne Rahmen geht die Nachricht mit dem gespeicherten Verlauf an denselben Agenten wie in Open WebUI. Mit Rahmen:

1. schneidet den Bereich mit PyMuPDF als PNG aus (200 dpi, Cache in `data/cache/regions/`). Die Formeln kommen also
   als Bild beim Modell an und nicht als verstümmelter Text;
2. liest den Text im Rahmen und nimmt die Index-Abschnitte **derselben Seite** als Kontext (`UNTERLAGE`);
3. sucht bis zu 3 verwandte Abschnitte im Fach;
4. ruft Codex auf (kann Bilder lesen). Fällt Codex aus, übernimmt Claude ohne Bild, nur mit Text.
   *Schritt für Schritt* nutzt `codex_effort_hard`, alles andere `codex_effort_default`.

Liegt der Rahmen in einer **Serie oder Prüfung** (und `solution_mode: hints`), erklärt der Agent die Aufgabe, gibt
aber keine ganze Lösung. Die Aufrufe erscheinen in `/verbrauch` als „Ausschnitt (Web-App)“.

## Zugriff (nur du)

Der Dienst hört weiterhin nur auf `127.0.0.1`. Erreichbar wird die App ausschliesslich über Tailscale:

```bash
# Open WebUI belegt https:443 – die App bekommt einen eigenen Port im Tailnet
sudo tailscale serve --bg --https=8443 http://127.0.0.1:8100   # einmalig, bleibt auch nach Neustart
tailscale serve status            # -> https://<server>.<tailnet>.ts.net:8443
```

„Access denied: serve config denied“ heisst: Tailscale-Einstellungen brauchen Root. Entweder mit `sudo` wie oben,
oder einmal `sudo tailscale set --operator=$USER`, danach geht `tailscale serve` ohne `sudo`.

Dann `https://<server>.<tailnet>.ts.net:8443/app` öffnen. **Nie `tailscale funnel` verwenden**: Funnel macht die
Adresse öffentlich.

Die App prüft zusätzlich selbst, wer zugreift (beides reicht):

- **Tailscale-Login** in `config.yaml`:
  ```yaml
  web_users: ["dein.name@github"]   # so, wie es `tailscale status` / die Admin-Konsole anzeigt
  ```
  `tailscale serve` schickt bei jeder Anfrage den Header `Tailscale-User-Login` mit. Steht dein Login in der Liste,
  geht die App ohne Passwort auf.
- **Login mit dem `ETH_AGENT_API_KEY`** (aus `.env`): einmal pro Gerät eingeben. Danach bleibt ein Cookie 30 Tage
  gültig (HttpOnly, SameSite=strict). Es enthält nicht den Schlüssel selbst, sondern einen davon abgeleiteten Wert.

Ohne API-Schlüssel **und** ohne `web_users` ist die App offen. Das ist nur für lokale Tests gedacht; der Dienst
warnt beim Start, wenn kein Schlüssel gesetzt ist.

Empfohlen: In den Tailscale-ACLs nur deine eigenen Geräte auf den Server lassen und das Tailscale-Konto mit 2FA
schützen.

## Prüfen

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8100/api/ui/courses   # 401 = Schutz aktiv
```

Auf dem Handy mit ausgeschaltetem Tailscale (mobile Daten) darf die Adresse gar nicht laden.

## Grenzen

- PDF.js, KaTeX, marked und Mermaid kommen von `cdn.jsdelivr.net`. Der Browser braucht also Internet. Die
  Kursdateien gehen nie über das CDN.
- Nur PDFs im Dokument-Menü. Word und PowerPoint werden noch nicht angezeigt (der Agent kennt sie aber aus dem Index).
- Chats aus Open WebUI erscheinen hier nicht (und umgekehrt) – Open WebUI speichert in seiner eigenen Datenbank.
- Noch keine Knöpfe für „Karteikarte daraus“ oder „in den Lernplan“.
