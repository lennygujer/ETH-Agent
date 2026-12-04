"""Eigene Web-App (/app): Chats wie in Open WebUI, gespeichert nach Fach, plus Rahmen in Unterlagen.

Läuft im selben Prozess wie der Open-WebUI-Server (gleicher Agent, gleiche Sperre).

Seiten
- GET  /app                         -> Oberfläche (web/index.html)
- GET  /app/login, POST /app/login  -> Anmeldung mit dem ETH_AGENT_API_KEY (Cookie)

Daten
- GET    /api/ui/courses               -> Fächer mit ihren PDFs
- GET    /api/ui/pdf/{kurs}?path=      -> PDF ausliefern (nur aus dem Fachordner)
- GET    /api/ui/crop/{kurs}?path=&page=&rect=x0,y0,x1,y1 -> Ausschnitt als PNG (Vorschaubild)
- GET    /api/ui/frames/{kurs}?path=   -> Rahmen aus allen Chats in dieser Datei (Markierungen)
- GET    /api/ui/chats?q=              -> Chats (neueste zuerst), optional Suche in Titel und Text
- GET    /api/ui/chats/{id}            -> Chat mit Nachrichten
- PATCH  /api/ui/chats/{id}            -> umbenennen {title}
- DELETE /api/ui/chats/{id}            -> löschen
- POST   /api/ui/send                  -> Nachricht senden, Antwort als NDJSON-Stream
                                          (user / chat / status / answer / error / done);
                                          mode=edit|regenerate ersetzt die LETZTE Nachricht des Chats
- GET    /api/ui/chats/{id}/files/{n}  -> angehängtes Bild
- POST   /api/ui/inbox                 -> iOS-Kurzbefehl: Bild/PDF + Text, Antwort im Hintergrund
- POST   /api/ui/explain               -> Ausschnitt erklären ohne Speichern (erster Prototyp)

Zugriff: Tailscale-Login aus `web_users` (Header von `tailscale serve`) ODER gültiges Login-Cookie
ODER "Authorization: Bearer <ETH_AGENT_API_KEY>" (iOS-Kurzbefehl).
Ohne API-Schlüssel und ohne web_users ist die App offen – nur für lokale Tests.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import queue
import re
import secrets
import shutil
import threading
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse

from .agent.core import _COURSE_PREFIX, Turn
from .agent.routing import SKILLS
from .config import Config, semester_key

WEB_DIR = Path(__file__).parent / "web"
FONTS = {"Satoshi-Variable.woff2", "Satoshi-VariableItalic.woff2"}
COOKIE = "eth_agent_web"
COOKIE_DAYS = 30
TS_HEADER = "tailscale-user-login"
MAX_IMAGES = 6
MAX_IMAGE_BYTES = 12 * 1024 * 1024
_DATA_URL = re.compile(r"^data:image/(png|jpe?g|webp|gif);base64,(.+)$", re.S)


def _cookie_value(api_key: str) -> str:
    # Nicht den Schlüssel selbst ins Cookie legen, sondern einen davon abgeleiteten Wert.
    return hmac.new(api_key.encode(), b"eth-agent-web", hashlib.sha256).hexdigest()


def list_course_files(cfg: Config, course, n_pages: dict[str, int] | None = None) -> list[dict]:
    base = cfg.material_root / course.folder
    if not base.is_dir():
        return []
    out = []
    for p in sorted(base.rglob("*")):
        if p.suffix.lower() != ".pdf" or not p.is_file():
            continue
        rel = p.relative_to(base)
        if any(cfg.is_ignored(part) for part in rel.parts):
            continue
        try:
            if p.stat().st_size == 0:          # OneDrive-Platzhalter
                continue
        except OSError:
            continue
        out.append({"path": rel.as_posix(), "name": p.name,
                    "group": rel.parts[0] if len(rel.parts) > 1 else "",
                    "pages": (n_pages or {}).get(rel.as_posix())})
    return out


def split_answer(ans) -> tuple[str, str]:
    """Antwort -> (Text für Anzeige und Verlauf, Fusszeile 'Geprüft … · Modell …'). Quellen kommen getrennt."""
    if ans.prerendered:
        return ans.text.strip(), ""
    last = ans.render().rsplit("\n\n", 1)[-1]
    footer = last if last.startswith(("Geprüft:", "Modell:")) else ""
    return ans.text.strip(), footer


def course_switched_in(history: list[Turn]) -> bool:
    """Hat der Chat schon mit /physik, /analysis … das Fach gewechselt? Dann gilt das, nicht das Chat-Fach."""
    for t in history:
        if t.role != "user":
            continue
        m = _COURSE_PREFIX.match(t.text)
        if m and m.group(1).lower() not in SKILLS:
            return True
    return False


_FILE_NAME = re.compile(r"^[0-9a-f]{32}\.(png|jpg|webp|gif|txt)$")
MAX_DOCS = 5                 # angehängte Dokumente pro Nachricht
MAX_DOC_CHARS = 200_000      # Text pro Dokument


def save_images(urls: list, folder: Path) -> list[str]:
    """Angehängte Bilder (data:-URLs) im Ordner des Chats speichern; gibt die Dateinamen zurück.
    Gespeichert, damit „Neu generieren“ und „Bearbeiten“ (z. B. bei /check) das Foto wieder mitschicken."""
    import uuid
    out = []
    for url in (urls or [])[:MAX_IMAGES]:
        m = _DATA_URL.match(str(url))
        if not m:
            continue
        try:
            data = base64.b64decode(m.group(2), validate=False)
        except (binascii.Error, ValueError):
            continue
        if not data or len(data) > MAX_IMAGE_BYTES:
            continue
        ext = "jpg" if m.group(1) in {"jpg", "jpeg"} else m.group(1)
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{uuid.uuid4().hex}.{ext}"
        (folder / name).write_bytes(data)
        out.append(name)
    return out


def save_docs(docs: list, folder: Path) -> list[dict]:
    """Angehängte Dokumente (Name + Text, z. B. aus PDF oder Textdatei) im Ordner des Chats speichern,
    damit sie in späteren Nachrichten im Kontext bleiben. Gibt [{file, name, chars}] zurück."""
    import uuid
    out = []
    for d in (docs or [])[:MAX_DOCS]:
        if not isinstance(d, dict):
            continue
        text = str(d.get("text") or "")[:MAX_DOC_CHARS]
        if not text.strip():
            continue
        name = re.sub(r"[\x00-\x1f]", "", str(d.get("name") or "Dokument"))[:120] or "Dokument"
        folder.mkdir(parents=True, exist_ok=True)
        fname = f"{uuid.uuid4().hex}.txt"
        (folder / fname).write_text(text, encoding="utf-8")
        out.append({"file": fname, "name": name, "chars": len(text)})
    return out


def pdf_document(data: bytes, name: str) -> tuple[dict | None, list[str], list[str]]:
    """PDF -> (Dokument mit Text aller Seiten, Seitenbilder, Hinweise). Hat das PDF kaum Text (Scan,
    Handschrift), werden stattdessen die ersten Seiten als Bilder gerendert."""
    import pymupdf
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        n = doc.page_count
        pages = [doc[i].get_text().strip() for i in range(n)]
        chars = sum(len(t) for t in pages)
        if n and chars / n >= 200:
            text = "\n\n".join(f"--- Seite {i} ---\n{t}" for i, t in enumerate(pages, 1) if t)
            notes = [f"{name}: Text gekürzt (sehr langes Dokument)"] if len(text) > MAX_DOC_CHARS else []
            return {"name": name, "text": text[:MAX_DOC_CHARS], "pages": n}, [], notes
    urls, notes = inbox_images([data])
    return None, urls, notes


ATTACH_ONLY = ("Ich habe Dateien angehängt. Schau sie dir an und sag mir kurz, worum es geht und wobei du mir "
               "damit helfen kannst.")
INBOX_DEFAULT = ("Das ist eine Seite aus meinen Notizen (GoodNotes). Prüfe meinen Lösungsweg: Stimmt er? Wenn nicht, "
                 "zeig mir den ersten Fehler und gib mir einen Tipp, ohne gleich die ganze Lösung zu verraten.")
MAX_PDF_PAGES = 4


def inbox_images(blobs: list[bytes]) -> tuple[list[str], list[str]]:
    """Dateien vom Kurzbefehl -> data:-URLs (Bilder direkt, PDF-Seiten gerendert) und Hinweise für den Status."""
    import pymupdf
    urls, notes = [], []
    for data in blobs:
        head = data[:16]
        if head.startswith(b"%PDF"):
            with pymupdf.open(stream=data, filetype="pdf") as doc:
                n = doc.page_count
                for i in range(min(n, MAX_PDF_PAGES)):
                    pix = doc[i].get_pixmap(dpi=150)
                    urls.append("data:image/png;base64," + base64.b64encode(pix.tobytes("png")).decode())
                if n > MAX_PDF_PAGES:
                    notes.append(f"PDF hat {n} Seiten – die ersten {MAX_PDF_PAGES} wurden übernommen")
        elif head.startswith(b"\x89PNG"):
            urls.append("data:image/png;base64," + base64.b64encode(data).decode())
        elif head.startswith(b"\xff\xd8"):
            urls.append("data:image/jpeg;base64," + base64.b64encode(data).decode())
        elif head[:4] == b"RIFF" and data[8:12] == b"WEBP":
            urls.append("data:image/webp;base64," + base64.b64encode(data).decode())
        elif head[4:8] == b"ftyp" and head[8:12] in {b"heic", b"heix", b"mif1", b"msf1", b"hevc"}:
            raise ValueError("HEIC-Fotos werden nicht unterstützt – im Kurzbefehl vorher 'Bild konvertieren' "
                             "(JPEG) einfügen")
        else:
            raise ValueError("Unbekanntes Dateiformat (erwartet: PDF, PNG oder JPEG)")
        if len(urls) >= MAX_IMAGES:
            notes.append(f"Höchstens {MAX_IMAGES} Bilder pro Nachricht – der Rest wurde weggelassen")
            urls = urls[:MAX_IMAGES]
            break
    return urls, notes


def _stream(work: Callable[[Callable[[str, object], None]], None]) -> StreamingResponse:
    """work(emit) läuft in einem Thread; jedes emit(kind, value) wird eine NDJSON-Zeile."""
    q: queue.Queue = queue.Queue()

    def run() -> None:
        try:
            work(lambda kind, val: q.put((kind, val)))
        except ValueError as e:
            q.put(("error", str(e)))
        except Exception as e:  # Fehler anzeigen statt Verbindung abzubrechen
            q.put(("error", f"Interner Fehler: {type(e).__name__}: {e}"))
        finally:
            q.put(("done", None))

    threading.Thread(target=run, daemon=True).start()

    def events() -> Iterator[str]:
        while True:
            try:
                kind, val = q.get(timeout=15)
            except queue.Empty:
                yield json.dumps({"type": "keepalive"}) + "\n"
                continue
            if isinstance(val, dict):
                yield json.dumps({"type": kind, **val}, ensure_ascii=False) + "\n"
            elif val is None:
                yield json.dumps({"type": kind}) + "\n"
            else:
                yield json.dumps({"type": kind, "text": val}, ensure_ascii=False) + "\n"
            if kind == "done":
                return

    return StreamingResponse(events(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _parse_frame(cfg: Config, raw) -> dict | None:
    if not raw:
        return None
    if not isinstance(raw, dict):
        raise HTTPException(400, "Rahmen ungültig")
    course = cfg.courses.get(str(raw.get("course") or ""))
    if course is None:
        raise HTTPException(404, "Unbekanntes Fach")
    try:
        page = int(raw.get("page") or 0)
        rect = [round(float(v), 5) for v in raw.get("rect") or []]
    except (TypeError, ValueError):
        raise HTTPException(400, "Seite oder Rahmen ungültig")
    if len(rect) != 4 or page < 1:
        raise HTTPException(400, "Rahmen fehlt")
    return {"course": course.id, "path": str(raw.get("path") or ""), "page": page, "rect": rect}


def mount_webapp(app: FastAPI, cfg: Config, agent, api_key: str | None, busy: threading.Lock) -> None:
    from .chats import ChatStore, generate_title, simple_title
    from .skills.explain import ACTIONS, crop_region, explain_region, material_path

    chats = ChatStore(cfg.data_dir / "chats.sqlite")
    app.state.chats = chats
    pending: dict[str, dict] = {}      # Chat-ID -> {"status": [...], "error": str|None, "done": bool}
    app.state.pending = pending
    web_users = {u.lower() for u in (cfg.web_users or [])}
    open_access = not api_key and not web_users

    def authorized(request: Request) -> bool:
        if open_access:
            return True
        login = (request.headers.get(TS_HEADER) or "").lower()
        if login and login in web_users:
            return True
        cookie = request.cookies.get(COOKIE) or ""
        if api_key and secrets.compare_digest(cookie, _cookie_value(api_key)):
            return True
        # iOS-Kurzbefehl: derselbe Schlüssel wie für Open WebUI, als "Authorization: Bearer …"
        bearer = (request.headers.get("authorization") or "").removeprefix("Bearer ").strip()
        return bool(api_key and bearer) and secrets.compare_digest(bearer, api_key)

    def require(request: Request) -> None:
        if not authorized(request):
            raise HTTPException(status_code=401, detail="Nicht angemeldet")

    def course_or_404(course_id: str):
        c = cfg.courses.get(course_id)
        if c is None:
            raise HTTPException(404, "Unbekanntes Fach")
        return c

    def files_dir(chat_id: str) -> Path:
        return cfg.data_dir / "chat_files" / chat_id

    def chat_json(c: dict) -> dict:
        course = cfg.courses.get(c["course"] or "")
        return {"id": c["id"], "title": c["title"] or "Neuer Chat", "course": c["course"],
                "course_name": course.name if course else None, "semester": course.semester if course else None,
                "updated": c["updated"], "created": c["created"], "title_generated": bool(c.get("title_llm"))}

    # ------------------------------------------------------------------ Seiten
    @app.get("/app", response_class=HTMLResponse)
    def index(request: Request):
        if not authorized(request):
            return RedirectResponse("/app/login", status_code=303)
        return HTMLResponse((WEB_DIR / "index.html").read_text(encoding="utf-8"),
                            headers={"Cache-Control": "no-store"})

    @app.get("/app/fonts/{name}")
    def font(name: str):
        # Schrift Satoshi (ITF Free Font License, selbst gehostet). Ohne Login, die Anmeldeseite braucht sie auch.
        if name not in FONTS:
            raise HTTPException(404, "Nicht gefunden")
        return FileResponse(WEB_DIR / "fonts" / name, media_type="font/woff2",
                            headers={"Cache-Control": "public, max-age=31536000, immutable"})

    @app.get("/app/logo.svg")
    def logo():
        # Logo (Σ, Π, ∯ = ETH). Ohne Login, die Anmeldeseite und das Favicon brauchen es auch.
        return FileResponse(WEB_DIR / "logo.svg", media_type="image/svg+xml",
                            headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/app/login", response_class=HTMLResponse)
    def login_page(error: str = ""):
        msg = '<p class="err">Schlüssel falsch.</p>' if error else ""
        return HTMLResponse((WEB_DIR / "login.html").read_text(encoding="utf-8").replace("{{error}}", msg))

    @app.post("/app/login")
    async def login(request: Request):
        # Formular von Hand lesen: spart die Abhängigkeit python-multipart
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        key = (form.get("key") or [""])[0]
        if not api_key or not secrets.compare_digest(key.strip(), api_key):
            return RedirectResponse("/app/login?error=1", status_code=303)
        resp = RedirectResponse("/app", status_code=303)
        secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        resp.set_cookie(COOKIE, _cookie_value(api_key), max_age=COOKIE_DAYS * 86400, httponly=True,
                        samesite="strict", secure=secure)
        return resp

    @app.get("/app/logout")
    def logout():
        resp = RedirectResponse("/app/login", status_code=303)
        resp.delete_cookie(COOKIE)
        return resp

    # ------------------------------------------------------------------ Unterlagen
    @app.get("/api/ui/courses", dependencies=[Depends(require)])
    def courses() -> dict:
        pages: dict[str, dict[str, int]] = {}
        try:
            for row in agent.store.files():
                if row["n_pages"]:
                    pages.setdefault(row["course"], {})[row["rel_path"]] = row["n_pages"]
        except Exception:
            pass
        items = []
        for c in sorted(cfg.courses.values(), key=lambda c: (semester_key(c.semester), c.name), reverse=True):
            items.append({"id": c.id, "name": c.name, "semester": c.semester, "label": c.label,
                          "files": list_course_files(cfg, c, pages.get(c.id))})
        return {"courses": items}

    @app.get("/api/ui/pdf/{course_id}", dependencies=[Depends(require)])
    def pdf(course_id: str, path: str):
        course = course_or_404(course_id)
        try:
            p = material_path(cfg, course, path)
        except ValueError:
            raise HTTPException(400, "Ungültiger Pfad")
        if p.suffix.lower() != ".pdf" or not p.is_file():
            raise HTTPException(404, "Datei nicht gefunden")
        return FileResponse(p, media_type="application/pdf", headers={"Cache-Control": "private, max-age=300"})

    @app.get("/api/ui/crop/{course_id}", dependencies=[Depends(require)])
    def crop(course_id: str, path: str, page: int, rect: str):
        course = course_or_404(course_id)
        try:
            r = [float(v) for v in rect.split(",")]
            if len(r) != 4:
                raise ValueError("Rahmen braucht 4 Werte")
            reg = crop_region(cfg, course, path, page, r)
        except (ValueError, FileNotFoundError) as e:
            raise HTTPException(400, str(e))
        return FileResponse(reg.image, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/api/ui/frames/{course_id}", dependencies=[Depends(require)])
    def frames(course_id: str, path: str) -> dict:
        course_or_404(course_id)
        return {"frames": chats.frames(course_id, path)}

    # ------------------------------------------------------------------ Chats
    @app.get("/api/ui/chats", dependencies=[Depends(require)])
    def list_chats(q: str = "") -> dict:
        return {"chats": [chat_json(c) for c in chats.list(q)]}

    @app.get("/api/ui/chats/{chat_id}", dependencies=[Depends(require)])
    def get_chat(chat_id: str) -> dict:
        c = chats.get(chat_id)
        if c is None:
            raise HTTPException(404, "Chat nicht gefunden")
        job = pending.get(chat_id)
        out = {"chat": chat_json(c), "messages": chats.messages(chat_id),
               "pending": bool(job and not job["done"])}
        if job:
            out["job"] = {"status": job["status"][-20:], "error": job["error"]}
        return out

    @app.patch("/api/ui/chats/{chat_id}", dependencies=[Depends(require)])
    def rename_chat(chat_id: str, body: dict) -> dict:
        if chats.get(chat_id) is None:
            raise HTTPException(404, "Chat nicht gefunden")
        title = str(body.get("title") or "").strip()
        if not title:
            raise HTTPException(400, "Titel fehlt")
        chats.set_title(chat_id, title, auto=False)
        return {"chat": chat_json(chats.get(chat_id))}

    @app.post("/api/ui/chats/{chat_id}/title", dependencies=[Depends(require)])
    def regenerate_title(chat_id: str) -> dict:
        """Titel neu erzeugen (Knopf ↻ in der Seitenleiste). Gilt auch für umbenannte Chats."""
        if chats.get(chat_id) is None:
            raise HTTPException(404, "Chat nicht gefunden")
        with busy:
            chats.reset_title(chat_id)
            with agent.usage.request("Titel") as rid:
                title, err = generate_title(agent, chats, chat_id)
            try:
                agent.usage.finish_request(rid, fallback="Titel")
            except Exception:
                pass
        if not title:
            raise HTTPException(502, f"Titel nicht erzeugt: {err}")
        return {"chat": chat_json(chats.get(chat_id))}

    @app.delete("/api/ui/chats/{chat_id}", dependencies=[Depends(require)])
    def delete_chat(chat_id: str) -> dict:
        if not chats.delete(chat_id):
            raise HTTPException(404, "Chat nicht gefunden")
        shutil.rmtree(files_dir(chat_id), ignore_errors=True)
        return {"ok": True}

    @app.get("/api/ui/chats/{chat_id}/files/{name}", dependencies=[Depends(require)])
    def chat_file(chat_id: str, name: str):
        if chats.get(chat_id) is None or not _FILE_NAME.match(name):
            raise HTTPException(404, "Datei nicht gefunden")
        p = files_dir(chat_id) / name
        if not p.is_file():
            raise HTTPException(404, "Datei nicht gefunden")
        return FileResponse(p, headers={"Cache-Control": "private, max-age=86400"})

    @app.post("/api/ui/send", dependencies=[Depends(require)])
    def send(body: dict):
        """Neue Nachricht – oder mit mode="edit" / "regenerate" die letzte Nachricht des Chats ersetzen bzw.
        neu beantworten. Nur die letzte: alles danach wird gelöscht und neu erzeugt."""
        return _stream(make_work(body))

    def make_work(body: dict, *, fresh: bool = False):
        """Prüft die Anfrage (HTTPException bei Fehlern) und gibt work(emit) zurück, das sie ausführt.
        fresh=True: der Chat wurde eben leer angelegt (Kurzbefehl) und wird wie ein neuer behandelt."""
        mode = str(body.get("mode") or "")
        if mode not in {"", "edit", "regenerate"}:
            raise HTTPException(400, "Unbekannter Modus")
        text = str(body.get("text") or "").strip()[:20000]
        chat_id = str(body.get("chat_id") or "")
        if chat_id and chats.get(chat_id) is None:
            raise HTTPException(404, "Chat nicht gefunden")
        image_urls = body.get("images") or []
        doc_items = body.get("docs") or []
        # Bilder einer früheren Nachricht dieses Chats, die als Kontext angehängt bleiben ("bezieht sich auf")
        context_files = [str(n) for n in (body.get("context_files") or []) if _FILE_NAME.match(str(n))][:MAX_IMAGES]
        reuse_files: list[str] = []
        reuse_docs: list[dict] = []
        last = None
        if mode:
            if not chat_id:
                raise HTTPException(400, "Chat fehlt")
            last = chats.last_user(chat_id)
            if last is None:
                raise HTTPException(400, "Keine Nachricht zum Bearbeiten")
            lmeta = last["meta"] or {}
            frame = last["frame"]
            reuse_files = list(lmeta.get("files") or [])
            reuse_docs = list(lmeta.get("docs") or [])
            context_files = list(lmeta.get("context_files") or [])
            image_urls, doc_items = [], []
            old_q = lmeta.get("question")
            if old_q is None:   # ältere Nachrichten: Aktion ohne eigene Frage steht als Beschriftung im Text
                old_q = "" if frame and last["action"] in ACTIONS and last["text"] == ACTIONS[last["action"]][0] \
                    else last["text"]
            if mode == "regenerate":
                text, action = old_q, last["action"] or "erklaeren"
            else:
                if not text and not frame and not reuse_files and not reuse_docs:
                    raise HTTPException(400, "Leere Nachricht")
                action = "frage" if text else (last["action"] or "erklaeren")
        else:
            frame = _parse_frame(cfg, body.get("frame"))
            action = str(body.get("action") or ("frage" if text else "erklaeren"))
            if not text and not frame and not image_urls and not doc_items:
                raise HTTPException(400, "Leere Nachricht")
        if action not in ACTIONS:
            action = "erklaeren"

        def work(emit) -> None:
            if not busy.acquire(blocking=False):
                emit("status", "Warte auf die vorherige Anfrage …")
                busy.acquire()
            try:
                _turn(emit)
            finally:
                busy.release()

        def _turn(emit) -> None:
            nonlocal chat_id
            new = not chat_id or fresh
            if not chat_id:
                chat_id = chats.create(course=frame["course"] if frame else None)
            if last is not None:
                first_user = next((m for m in chats.messages(chat_id) if m["role"] == "user"), None)
                first = bool(first_user) and first_user["id"] == last["id"]
                chats.delete_from(chat_id, last["id"])
                if mode == "edit" and first and (chats.get(chat_id) or {}).get("title_auto"):
                    chats.reset_title(chat_id)     # erste Frage geändert -> Titel passt nicht mehr
            folder = files_dir(chat_id)
            names = reuse_files or save_images(image_urls, folder)
            images = [str(folder / n) for n in names if (folder / n).is_file()]
            saved_docs = reuse_docs if mode else save_docs(doc_items, folder)
            docs = [(d["name"], (folder / d["file"]).read_text(encoding="utf-8", errors="replace"))
                    for d in saved_docs if (folder / str(d.get("file"))).is_file()]
            prior = chats.history(chat_id, folder)   # mit Anhängen früherer Nachrichten
            ctx = [n for n in context_files if (folder / n).is_file()] if not names else []
            if not names and not ctx and not frame:
                # Antwort auf die /check-Rückfrage ("1 e"): Foto der /check-Nachricht automatisch wieder mitschicken
                from .skills.check import check_continuation
                if check_continuation(text, prior) is not None:
                    ctx = next((list(m["meta"].get("files") or []) for m in reversed(chats.messages(chat_id))
                                if m["role"] == "user" and (m["meta"] or {}).get("files")), [])
            if ctx:
                images = [str(folder / n) for n in ctx if (folder / n).is_file()]
            shown = text or (ACTIONS[action][0] if frame else "")
            meta = {"question": text}
            if names:
                meta.update(images=len(names), files=names)
            if saved_docs:
                meta["docs"] = saved_docs
            if ctx:
                meta["context_files"] = ctx
            umid = chats.add_message(chat_id, "user", shown, frame=frame, action=action if frame else None, meta=meta)
            emit("user", {"id": umid, "text": shown, "frame": frame, "meta": meta})
            if new or (mode == "edit" and (chats.get(chat_id) or {}).get("title_auto") and
                       not (chats.get(chat_id) or {}).get("title_llm")):
                fname = Path(frame["path"]).name if frame else None
                chats.set_title(chat_id, simple_title(text, file_name=fname, page=frame["page"] if frame else None,
                                                      action_label=ACTIONS[action][0] if frame else ""), auto=True)
            emit("chat", chat_json(chats.get(chat_id)))
            history = prior                             # ohne die eben gespeicherte Nachricht
            if mode and names and not images:
                emit("status", "Angehängte Bilder sind nicht mehr vorhanden – ohne Bild")

            status: list[str] = []

            def on_status(s: str) -> None:
                status.append(s)
                emit("status", s)

            if frame:
                course = cfg.courses[frame["course"]]
                with agent.usage.request("/explain") as rid:
                    ans = explain_region(agent, course, frame["path"], frame["page"], frame["rect"], action=action,
                                         question=text, history=history, on_status=on_status)
                try:
                    agent.usage.finish_request(rid, fallback="/explain", course=course.id)
                except Exception:
                    pass
            else:
                cur = chats.get(chat_id)
                course_id = cur["course"] if cur and cur["course"] and not course_switched_in(history) else None
                ask = text or (ATTACH_ONLY if (images or docs) else "")
                ans = agent.handle(ask, course_id=course_id, history=history, images=images or None,
                                   docs=docs or None, on_status=on_status)

            display, footer = split_answer(ans)
            sources = [{"n": i, "citation": c.citation(agent.names.get(c.course)), "path": c.rel_path,
                        "page": c.page_start, "course": c.course} for i, c in enumerate(ans.sources, 1)]
            meta = {"provider": ans.provider, "footer": footer, "status": status}
            mid = chats.add_message(chat_id, "assistant", display, sources=sources, meta=meta)
            emit("answer", {"id": mid, "text": display, "sources": sources, "meta": meta})

            cur = chats.get(chat_id)
            if cur and not cur["course"]:
                cid = frame["course"] if frame else (ans.course.id if ans.course and ans.course.id else None)
                if cid:
                    chats.set_course(chat_id, cid)
                    emit("chat", chat_json(chats.get(chat_id)))

            # Generierter Titel: bei jedem Chat ohne solchen (auch nach /learn, /check …), bis zu 3 Versuche.
            # Scheitert der erste Versuch, klappt es bei einer der nächsten Nachrichten.
            if cfg.web_titles == "llm" and chats.needs_title(chat_id):
                emit("status", "Titel wird erzeugt …")
                _make_title(chat_id, emit)

        def _make_title(cid: str, emit) -> None:
            with agent.usage.request("Titel") as rid:
                title, err = generate_title(agent, chats, cid)
            try:
                agent.usage.finish_request(rid, fallback="Titel")
            except Exception:
                pass
            if title:
                emit("chat", chat_json(chats.get(cid)))
            else:
                emit("status", f"Titel nicht erzeugt ({err}) – nächster Versuch bei der nächsten Nachricht")

        return work

    # ------------------------------------------------------------------ Einfügen (Ctrl+V, Hineinziehen)
    @app.post("/api/ui/convert", dependencies=[Depends(require)])
    async def convert(request: Request) -> dict:
        """Eingefügte Datei (v. a. PDF) -> data:-URLs der Seiten, die die Oberfläche als Bild-Anhänge zeigt."""
        form = await request.form()
        items = [(getattr(v, "filename", None) or "Datei", await v.read())
                 for k, v in form.multi_items() if k.startswith("file") and hasattr(v, "read")]
        items = [(n, b) for n, b in items if b]
        if not items:
            raise HTTPException(400, "Keine Datei erhalten")
        if sum(len(b) for _, b in items) > 3 * MAX_IMAGE_BYTES:
            raise HTTPException(413, "Datei zu gross")
        urls, notes, docs = [], [], []
        try:
            for name, data in items:
                if data[:4] == b"%PDF":
                    doc, u, n = pdf_document(data, name)
                    if doc:
                        docs.append(doc)
                else:
                    u, n = inbox_images([data])
                urls += u
                notes += n
        except ValueError as e:
            raise HTTPException(415, str(e))
        except Exception:
            raise HTTPException(415, "Datei konnte nicht gelesen werden")
        return {"images": urls[:MAX_IMAGES], "docs": docs, "notes": notes}

    # ------------------------------------------------------------------ iOS-Kurzbefehl
    @app.post("/api/ui/inbox", dependencies=[Depends(require)])
    async def inbox(request: Request) -> dict:
        """Seite aus GoodNotes (Bild oder PDF) + optional Text -> neuer Chat, Antwort im Hintergrund.

        Formular (multipart): text = was der Agent tun soll (leer = Lösungsweg prüfen), file = eine oder mehrere
        Dateien. Antwortet sofort mit {chat_id, url}; der Kurzbefehl öffnet url, die Web-App zeigt den Fortschritt."""
        form = await request.form()
        text = str(form.get("text") or "").strip()
        blobs: list[bytes] = []
        for key, val in form.multi_items():
            if key.startswith("file") and hasattr(val, "read"):
                data = await val.read()
                if data:
                    blobs.append(data)
        if not blobs and not text:
            raise HTTPException(400, "Keine Datei und kein Text erhalten")
        try:
            urls, notes = inbox_images(blobs)
        except ValueError as e:
            raise HTTPException(415, str(e))
        if not text:
            text = INBOX_DEFAULT
        chat_id = chats.create()
        job = {"status": list(notes), "error": None, "done": False}
        pending[chat_id] = job
        try:
            work = make_work({"text": text, "images": urls, "chat_id": chat_id}, fresh=True)
        except HTTPException:
            pending.pop(chat_id, None)
            chats.delete(chat_id)
            raise

        def emit(kind, val) -> None:
            if kind == "status":
                job["status"].append(str(val))
            elif kind == "error":
                job["error"] = str(val)

        def run() -> None:
            try:
                work(emit)
            except Exception as e:      # Fehler in der Web-App anzeigen
                job["error"] = f"{type(e).__name__}: {e}"
            finally:
                job["done"] = True

        threading.Thread(target=run, daemon=True).start()
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "localhost"
        scheme = request.headers.get("x-forwarded-proto") or ("https" if ".ts.net" in host else request.url.scheme)
        return {"chat_id": chat_id, "url": f"{scheme}://{host}/app#chat={chat_id}",
                "title": (chats.get(chat_id) or {}).get("title")}

    # ------------------------------------------------------------------ Prototyp (ohne Speichern)
    @app.post("/api/ui/explain", dependencies=[Depends(require)])
    def explain(body: dict):
        course = course_or_404(str(body.get("course") or ""))
        f = _parse_frame(cfg, {"course": course.id, "path": body.get("path"), "page": body.get("page"),
                               "rect": body.get("rect")})
        history = [Turn(t.get("role"), str(t.get("text") or "")) for t in body.get("history") or []
                   if isinstance(t, dict) and t.get("role") in {"user", "assistant"}]
        action = str(body.get("action") or "erklaeren")
        question = str(body.get("question") or "")[:4000]

        def work(emit) -> None:
            if not busy.acquire(blocking=False):
                emit("status", "Warte auf die vorherige Anfrage …")
                busy.acquire()
            try:
                with agent.usage.request("/explain") as rid:
                    ans = explain_region(agent, course, f["path"], f["page"], f["rect"], action=action,
                                         question=question, history=history, on_status=lambda s: emit("status", s))
                try:
                    agent.usage.finish_request(rid, fallback="/explain", course=course.id)
                except Exception:
                    pass
            finally:
                busy.release()
            sources = [{"n": i, "citation": c.citation(course.name), "path": c.rel_path, "page": c.page_start,
                        "course": c.course} for i, c in enumerate(ans.sources, 1)]
            emit("answer", {"text": ans.text.strip(), "provider": ans.provider, "sources": sources})

        return _stream(work)
