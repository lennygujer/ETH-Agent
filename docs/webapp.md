# Web-App: Unterlagen lesen und Ausschnitte erklären lassen

Die Web-App läuft im selben Dienst wie die Schnittstelle für Open WebUI (`eth-agent serve`, Port 8100) unter `/app`.

- **Links:** Fächer und PDFs aus `material/<Semester>/<Fach>/`. Leere OneDrive-Platzhalter werden ausgeblendet.
- **Mitte:** Die PDF wird im Browser angezeigt (PDF.js). Mit gedrückter Maus (oder dem Finger) einen **Rahmen** um die
  Stelle ziehen. Danach wählen: *Versteh ich nicht*, *Schritt für Schritt*, *Intuition*, *Beispiel* oder eine eigene
  Frage.
- **Rechts:** Die Erklärung mit Formeln (KaTeX) und klickbaren Quellen. Darunter kann man zum selben Ausschnitt
  nachfragen.

Taste `R` schaltet den Rahmen-Modus ein oder aus. Auf dem Handy muss er zum Scrollen kurz aus sein. Die zuletzt
geöffnete Datei und Seite merkt sich der Browser.

## Was im Hintergrund passiert

`POST /api/ui/explain` bekommt nur Fach, Datei, Seite und Rahmen (relativ 0–1). Der Server:

1. schneidet den Bereich mit PyMuPDF als PNG aus (200 dpi, Cache in `data/cache/regions/`). Die Formeln kommen also
   als Bild beim Modell an und nicht als verstümmelter Text;
2. liest den Text im Rahmen und nimmt die Index-Abschnitte **derselben Seite** als Kontext (`UNTERLAGE`);
3. sucht bis zu 3 verwandte Abschnitte im Fach;
4. ruft Codex auf (kann Bilder lesen). Fällt Codex aus, übernimmt Claude ohne Bild, nur mit Text.
   *Schritt für Schritt* nutzt `codex_effort_hard`, alles andere `codex_effort_default`.

Liegt der Rahmen in einer **Serie oder Prüfung** (und `solution_mode: hints`), erklärt der Agent die Aufgabe, gibt
aber keine ganze Lösung. Die Aufrufe erscheinen in `/verbrauch` als `/explain`.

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

## Grenzen des Prototyps

- PDF.js, KaTeX und marked kommen von `cdn.jsdelivr.net`. Der Browser braucht also Internet. Die Kursdateien gehen
  nie über das CDN.
- Nur PDFs. Word und PowerPoint werden in der App noch nicht angezeigt.
- Ein Gespräch pro Rahmen. Ein neuer Rahmen beginnt ein neues Gespräch, das alte wird nicht gespeichert.
- Noch keine Knöpfe für „Karteikarte daraus“ oder „in den Lernplan“. Die Schnittstelle ist dafür vorbereitet
  (`action`).
