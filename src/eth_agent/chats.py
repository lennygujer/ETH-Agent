"""Gespeicherte Chats der Web-App (data/chats.sqlite).

Ein Chat hat einen Titel und ein Fach (für die Gruppierung links). Jede Nachricht kann einen Rahmen tragen
(Datei, Seite, Ausschnitt) – daraus entstehen die Markierungen in der PDF-Ansicht.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from .agent.core import Turn

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    id TEXT PRIMARY KEY,
    title TEXT,
    title_auto INTEGER NOT NULL DEFAULT 1,     -- 0 = vom Benutzer umbenannt, nie automatisch überschreiben
    course TEXT,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    role TEXT NOT NULL,                       -- user | assistant
    text TEXT NOT NULL,
    frame TEXT,                               -- JSON {course, path, page, rect} oder NULL
    action TEXT,
    sources TEXT,                             -- JSON-Liste
    meta TEXT,                                -- JSON {provider, footer, status, images}
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_chat ON messages(chat_id, id);
"""
# Spalten, die nach der ersten Version dazukamen (ALTER TABLE für bestehende chats.sqlite)
MIGRATIONS = {
    "title_llm": "ALTER TABLE chats ADD COLUMN title_llm INTEGER NOT NULL DEFAULT 0",     # 1 = generierter Titel
    "title_tries": "ALTER TABLE chats ADD COLUMN title_tries INTEGER NOT NULL DEFAULT 0", # fehlgeschlagene Versuche
}
MAX_TITLE_TRIES = 3


def _j(v) -> str | None:
    return json.dumps(v, ensure_ascii=False) if v is not None else None


def _uj(v):
    return json.loads(v) if v else None


class ChatStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)
        have = {r[1] for r in self.db.execute("PRAGMA table_info(chats)")}
        for col, sql in MIGRATIONS.items():
            if col not in have:
                self.db.execute(sql)
        self.db.commit()
        self.lock = threading.Lock()

    # ------------------------------------------------------------------ Chats
    def create(self, course: str | None = None, title: str | None = None) -> str:
        cid = uuid.uuid4().hex[:12]
        now = time.time()
        with self.lock:
            self.db.execute("INSERT INTO chats (id, title, course, created, updated) VALUES (?,?,?,?,?)",
                            (cid, title, course, now, now))
            self.db.commit()
        return cid

    def get(self, chat_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
        return dict(row) if row else None

    def list(self, query: str = "", limit: int = 300) -> list[dict]:
        q = query.strip()
        if q:
            like = f"%{q}%"
            rows = self.db.execute(
                """SELECT DISTINCT c.* FROM chats c LEFT JOIN messages m ON m.chat_id = c.id
                   WHERE c.title LIKE ? OR m.text LIKE ? ORDER BY c.updated DESC LIMIT ?""", (like, like, limit))
        else:
            rows = self.db.execute("SELECT * FROM chats ORDER BY updated DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def set_title(self, chat_id: str, title: str, *, auto: bool, generated: bool = False) -> None:
        title = re.sub(r"\s+", " ", title).strip()[:120]
        with self.lock:
            if auto:   # automatische Titel nie über einen selbst gesetzten schreiben
                self.db.execute("UPDATE chats SET title=?, title_llm=? WHERE id=? AND title_auto=1",
                                (title, int(generated), chat_id))
            else:
                self.db.execute("UPDATE chats SET title=?, title_auto=0 WHERE id=?", (title, chat_id))
            self.db.commit()

    def reset_title(self, chat_id: str) -> None:
        """Für „Titel neu erzeugen“: wieder automatisch, Versuche zurücksetzen."""
        with self.lock:
            self.db.execute("UPDATE chats SET title_auto=1, title_llm=0, title_tries=0 WHERE id=?", (chat_id,))
            self.db.commit()

    def title_failed(self, chat_id: str) -> None:
        with self.lock:
            self.db.execute("UPDATE chats SET title_tries = title_tries + 1 WHERE id=?", (chat_id,))
            self.db.commit()

    def needs_title(self, chat_id: str) -> bool:
        """Noch kein generierter Titel, nicht selbst umbenannt, noch nicht zu oft gescheitert."""
        c = self.get(chat_id)
        return bool(c and c["title_auto"] and not c["title_llm"] and c["title_tries"] < MAX_TITLE_TRIES)

    def untitled(self) -> list[dict]:
        """Chats, die noch einen generierten Titel brauchen (für `eth-agent titel`)."""
        rows = self.db.execute("SELECT * FROM chats WHERE title_auto=1 AND title_llm=0 ORDER BY updated DESC")
        return [dict(r) for r in rows]

    def first_exchange(self, chat_id: str) -> tuple[str, str, dict | None]:
        """Erste Frage, erste Antwort und erster Rahmen – Grundlage für den Titel."""
        q = a = ""
        frame = None
        for m in self.messages(chat_id):
            if m["role"] == "user" and not q:
                q, frame = m["text"], m["frame"]
            elif m["role"] == "assistant" and q and not a:
                a = m["text"]
            if q and a:
                break
        return q, a, frame

    def set_course(self, chat_id: str, course: str | None) -> None:
        with self.lock:
            self.db.execute("UPDATE chats SET course=? WHERE id=?", (course, chat_id))
            self.db.commit()

    def delete(self, chat_id: str) -> bool:
        with self.lock:
            cur = self.db.execute("DELETE FROM chats WHERE id=?", (chat_id,))
            self.db.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------ Nachrichten
    def add_message(self, chat_id: str, role: str, text: str, *, frame: dict | None = None,
                    action: str | None = None, sources: list | None = None, meta: dict | None = None) -> int:
        now = time.time()
        with self.lock:
            cur = self.db.execute(
                "INSERT INTO messages (chat_id, role, text, frame, action, sources, meta, created) VALUES (?,?,?,?,?,?,?,?)",
                (chat_id, role, text, _j(frame), action, _j(sources), _j(meta), now))
            self.db.execute("UPDATE chats SET updated=? WHERE id=?", (now, chat_id))
            self.db.commit()
            return int(cur.lastrowid)

    def messages(self, chat_id: str) -> list[dict]:
        rows = self.db.execute("SELECT * FROM messages WHERE chat_id=? ORDER BY id", (chat_id,))
        out = []
        for r in rows:
            d = dict(r)
            d["frame"], d["sources"], d["meta"] = _uj(d["frame"]), _uj(d["sources"]) or [], _uj(d["meta"]) or {}
            out.append(d)
        return out

    def last_user(self, chat_id: str) -> dict | None:
        """Letzte Nachricht des Benutzers – nur diese lässt sich bearbeiten bzw. neu beantworten."""
        users = [m for m in self.messages(chat_id) if m["role"] == "user"]
        return users[-1] if users else None

    def delete_from(self, chat_id: str, message_id: int) -> int:
        """Diese Nachricht und alle späteren löschen (für Bearbeiten / Neu generieren)."""
        with self.lock:
            cur = self.db.execute("DELETE FROM messages WHERE chat_id=? AND id>=?", (chat_id, message_id))
            self.db.commit()
            return cur.rowcount

    def history(self, chat_id: str, folder: Path | None = None) -> list[Turn]:
        """Verlauf für das Modell. Mit folder (Dateiordner des Chats) samt angehängten Bildern und Dokumenten,
        damit sie im Kontext bleiben."""
        out = []
        for m in self.messages(chat_id):
            if m["role"] not in {"user", "assistant"}:
                continue
            t = Turn(m["role"], m["text"])
            meta = m["meta"] or {}
            if folder is not None and m["role"] == "user":
                t.images = [str(folder / n) for n in meta.get("files") or [] if (folder / n).is_file()]
                for d in meta.get("docs") or []:
                    p = folder / str(d.get("file") or "")
                    if d.get("file") and p.is_file():
                        t.docs.append((str(d.get("name") or "Dokument"), p.read_text(encoding="utf-8", errors="replace")))
            out.append(t)
        return out

    def frames(self, course: str, path: str) -> list[dict]:
        """Alle Rahmen in einer Datei (über alle Chats) – für die Markierungen in der PDF."""
        rows = self.db.execute(
            """SELECT m.chat_id, m.frame, m.text, c.title FROM messages m JOIN chats c ON c.id = m.chat_id
               WHERE m.frame IS NOT NULL ORDER BY m.id""")
        out, seen = [], set()
        for r in rows:
            f = _uj(r["frame"]) or {}
            if f.get("course") != course or f.get("path") != path:
                continue
            key = (r["chat_id"], f.get("page"), tuple(round(v, 3) for v in f.get("rect") or []))
            if key in seen:            # derselbe Rahmen mehrfach im selben Chat (Nachfragen)
                continue
            seen.add(key)
            out.append({"chat_id": r["chat_id"], "title": r["title"], "page": f.get("page"), "rect": f.get("rect")})
        return out


# ---------------------------------------------------------------------- Titel
_PREFIX = re.compile(r"^\s*[/!@][\wäöüÄÖÜ-]+\s*")


def simple_title(text: str, *, file_name: str | None = None, page: int | None = None, action_label: str = "") -> str:
    """Sofortiger Titel ohne Modell; wird danach (wenn möglich) durch einen generierten ersetzt."""
    t = _PREFIX.sub("", text or "").strip()
    t = re.sub(r"\s+", " ", t)
    if file_name:
        stem = Path(file_name).stem.replace("_", " ")
        base = f"{stem}, S. {page}" if page else stem
        return f"{base} – {t[:40]}" if t else (f"{base} – {action_label}" if action_label else base)
    words = t.split()
    return " ".join(words[:7]) + (" …" if len(words) > 7 else "") if words else "Neuer Chat"


TITLE_PROMPT = """Write a title for this study chat (ETH Zürich, electrical engineering).
Rules: German (Swiss spelling, 'ss' instead of 'ß'), at most 6 words, name the concrete topic (e.g. "Tunneleffekt an
der Potentialbarriere", "Serie 3 Aufgabe 2: Fourierreihe"), no quotes, no trailing period, no emoji.
Answer with the title only.

Student: {question}

Assistant (start): {answer}
"""


def clean_title(raw: str) -> str | None:
    """Antwort des Modells -> Titel. Entfernt Markdown, 'Titel:', Anführungszeichen; kürzt zu lange Titel."""
    for line in (raw or "").splitlines():
        t = re.sub(r"[*_`#>]+", "", line).strip()
        t = re.sub(r"^(titel|title|vorschlag)\s*[:：-]\s*", "", t, flags=re.I).strip()
        t = t.strip(" \"'«»„“”‘’.")
        if t:
            break
    else:
        return None
    words = t.split()
    if len(words) > 8 or len(t) > 70:
        t = " ".join(words[:8])[:70].rstrip(" ,;:-")
    return t or None


def llm_title(agent, question: str, answer: str, *, context: str = "",
              timeout: int = 180) -> tuple[str | None, str | None]:
    """Kurzer Titel mit dem günstigsten verfügbaren Modell (Codex, Denkaufwand niedrig).

    Gibt (Titel, None) oder (None, Fehlertext) zurück."""
    from .agent.routing import est_tokens
    prompt = TITLE_PROMPT.replace("{question}", (context + " " + question).strip()[:600]) \
                         .replace("{answer}", (answer or "(no answer)").strip()[:600])
    errors = []
    for name in ("codex", "claude"):
        p = agent.providers.get(name)
        if p is None or not p.available():
            continue
        try:
            res = p.complete(prompt, timeout=timeout, effort="low" if name == "codex" else None)
        except Exception as e:
            errors.append(f"{name}: {type(e).__name__}: {e}")
            continue
        try:
            agent.usage.record(res, skill="titel", rule="TITEL", prompt_tokens_est=est_tokens(prompt))
        except Exception:
            pass
        if res.ok:
            t = clean_title(res.text)
            if t:
                return t, None
            errors.append(f"{name}: unbrauchbare Antwort {res.text[:60]!r}")
        else:
            errors.append(f"{name}: {'Limit erreicht' if res.rate_limited else (res.error or 'Fehler')[:120]}")
    return None, "; ".join(errors) or "kein Modell verfügbar"


def generate_title(agent, chats: ChatStore, chat_id: str) -> tuple[str | None, str | None]:
    """Titel aus der ersten Frage und Antwort des Chats erzeugen und speichern."""
    q, a, frame = chats.first_exchange(chat_id)
    if not q:
        return None, "Chat ist leer"
    ctx = f"[{Path(frame['path']).name}, S. {frame['page']}]" if frame else ""
    title, err = llm_title(agent, q, a, context=ctx)
    if title:
        chats.set_title(chat_id, title, auto=True, generated=True)
    else:
        chats.title_failed(chat_id)
    return title, err
