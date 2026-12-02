# iOS-Kurzbefehl „An ETH-Agent“ (GoodNotes → Agent)

In GoodNotes eine Seite teilen → **An ETH-Agent** → kurz schreiben, was der Agent tun soll → die Web-App öffnet sich
mit dem neuen Chat. Die Antwort erscheint dort, sobald sie fertig ist (die Arbeitsschritte laufen live mit). Der
Kurzbefehl wartet nicht auf die Antwort; er ist nach ein, zwei Sekunden fertig.

Voraussetzungen: Tailscale ist auf dem iPad eingeschaltet, und du warst in Safari schon einmal in der Web-App
angemeldet (`https://lambda.tail6f5b9c.ts.net:8443/app`).

## 1. Schlüssel holen (auf dem Server)

```bash
grep ETH_AGENT_API_KEY ~/eth-agent/app/.env
```

Den Teil nach `=` brauchst du gleich. Der Kurzbefehl enthält damit deinen Schlüssel: **nicht teilen**.

## 2. Kurzbefehl anlegen (App „Kurzbefehle“ auf dem iPad)

1. **+** (neuer Kurzbefehl), Name: `An ETH-Agent`.
2. Oben auf den Namen bzw. **(i) Details** tippen → **Im Share-Sheet anzeigen** einschalten.
   Ganz oben im Kurzbefehl steht dann „Empfängt … aus Share-Sheet“. Auf die Typen tippen und nur **Bilder** und
   **PDFs** auswählen.
3. Aktion **Nach Eingabe fragen** hinzufügen:
   - Typ: Text
   - Frage: `Was soll der Agent tun?`
   - Standardantwort leer lassen. Leer abschicken heisst: „Lösungsweg prüfen, ersten Fehler zeigen, Tipp geben“.
4. Aktion **Inhalte von URL abrufen** hinzufügen:
   - URL: `https://lambda.tail6f5b9c.ts.net:8443/api/ui/inbox`
   - Auf **Mehr anzeigen** tippen:
     - Methode: **POST**
     - Header → **Neuer Header**: Schlüssel `Authorization`, Text `Bearer DEIN_SCHLÜSSEL`
       (das Wort `Bearer`, ein Leerzeichen, dann der Schlüssel aus Schritt 1)
     - Anfragetext: **Formular**
       - **Neues Feld → Text**: Schlüssel `text`, Wert: die Variable **Angegebene Eingabe**
       - **Neues Feld → Datei**: Schlüssel `file`, Wert: die Variable **Kurzbefehleingabe**
5. Aktion **Wörterbuchwert abrufen**: „Wert für `url` in **Inhalte von URL** abrufen“.
6. Aktion **URLs öffnen** (öffnet den Wert aus Schritt 5).

Fertig. Der Kurzbefehl hat sechs Zeilen: Eingabe empfangen → Nach Eingabe fragen → Inhalte von URL abrufen →
Wörterbuchwert abrufen → URLs öffnen.

## 3. Benutzen

In GoodNotes: Seite öffnen → **Teilen/Exportieren** → **Diese Seite** → Format **PDF** (oder Bild) → im Share-Sheet
**An ETH-Agent**. Mehrere Seiten: als ein PDF exportieren (der Agent nimmt die ersten 4 Seiten).

Was du eintippen kannst – alles, was auch im Chat geht:

| Eingabe | Was passiert |
|---|---|
| *(leer)* | Lösungsweg prüfen, ersten Fehler zeigen, Tipp |
| `/check Serie 3 Aufgabe 2` | Korrektur mit Musterlösung, Punkteschätzung, Lernkarte |
| `/check Ex_9` | wie oben; die Teilaufgabe wird auf dem Foto erkannt (sonst Rückfrage, Antwort z. B. `1e`) |
| `/physik Erkläre, was ich hier hergeleitet habe` | Erklärung im Fach Physik |
| `Mach daraus 5 Karteikarten` | beliebige Frage zur Seite |
| `--loesung` am Ende | ganze Lösung statt Tipps |

Der Chat erscheint links in der Web-App wie jeder andere (Titel, Fach, Bearbeiten, Neu generieren).

Am bequemsten mit **Split View**: GoodNotes links, Safari mit der Web-App rechts. Der Kurzbefehl öffnet den neuen Chat
dann direkt im rechten Fenster.

## Wenn etwas nicht geht

| Meldung im Kurzbefehl | Ursache |
|---|---|
| „Nicht angemeldet“ / 401 | Schlüssel falsch oder `Bearer ` fehlt im Header |
| Server nicht erreichbar | Tailscale auf dem iPad aus, oder der Dienst läuft nicht (`systemctl --user status eth-agent`) |
| „HEIC-Fotos werden nicht unterstützt“ | Foto aus der Fotos-App: vor „Inhalte von URL abrufen“ die Aktion **Bild konvertieren** → JPEG einfügen |
| „Unbekanntes Dateiformat“ | nur PDF, PNG, JPEG (GoodNotes-Export als PDF oder Bild wählen) |
| Web-App zeigt Anmeldeseite | in Safari einmal anmelden (Cookie gilt 30 Tage) |

Technik: `POST /api/ui/inbox` (multipart: `text`, `file`), Anmeldung mit `Authorization: Bearer <ETH_AGENT_API_KEY>`.
PDF-Seiten werden auf dem Server mit 150 dpi gerendert; die Bilder werden mit dem Chat gespeichert.
