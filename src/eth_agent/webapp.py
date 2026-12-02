"""Eigene Web-App: Unterlagen lesen, Rahmen über einen Ausschnitt ziehen, Erklärung daneben.

Läuft im selben Prozess wie der Open-WebUI-Server (gleicher Agent, gleiche Sperre).

- GET  /app                      -> Oberfläche (web/index.html)
- GET  /app/login, POST /app/login -> Anmeldung mit dem ETH_AGENT_API_KEY (Cookie)
- GET  /api/ui/courses           -> Fächer mit ihren PDFs
- GET  /api/ui/pdf/{kurs}?path=  -> PDF ausliefern (nur aus dem Fachordner)
- POST /api/ui/explain           -> Erklärung zum Ausschnitt, gestreamt als NDJSON (status / answer / done)

Zugriff: Tailscale-Login aus `web_users` (Header von `tailscale serve`) ODER gültiges Login-Cookie.
Ohne API-Schlüssel und ohne web_users ist die App offen – nur für lokale Tests.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import queue
import secrets
import threading
from urllib.parse import parse_qs
from pathlib import Path
from typing import Iterator

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse

from .agent.core import Turn
from .config import Config, semester_key

WEB_DIR = Path(__file__).parent / "web"
COOKIE = "eth_agent_web"
COOKIE_DAYS = 30
TS_HEADER = "tailscale-user-login"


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


def mount_webapp(app: FastAPI, cfg: Config, agent, api_key: str | None, busy: threading.Lock) -> None:
    web_users = {u.lower() for u in (cfg.web_users or [])}
    open_access = not api_key and not web_users

    def authorized(request: Request) -> bool:
        if open_access:
            return True
        login = (request.headers.get(TS_HEADER) or "").lower()
        if login and login in web_users:
            return True
        cookie = request.cookies.get(COOKIE) or ""
        return bool(api_key) and secrets.compare_digest(cookie, _cookie_value(api_key))

    def require(request: Request) -> None:
        if not authorized(request):
            raise HTTPException(status_code=401, detail="Nicht angemeldet")

    # ------------------------------------------------------------------ Seiten
    @app.get("/app", response_class=HTMLResponse)
    def index(request: Request):
        if not authorized(request):
            return RedirectResponse("/app/login", status_code=303)
        return HTMLResponse((WEB_DIR / "index.html").read_text(encoding="utf-8"),
                            headers={"Cache-Control": "no-store"})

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

    # ------------------------------------------------------------------ Daten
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
            files = list_course_files(cfg, c, pages.get(c.id))
            if files:
                items.append({"id": c.id, "name": c.name, "semester": c.semester, "label": c.label,
                              "files": files})
        return {"courses": items}

    @app.get("/api/ui/pdf/{course_id}", dependencies=[Depends(require)])
    def pdf(course_id: str, path: str):
        from .skills.explain import material_path
        course = cfg.courses.get(course_id)
        if course is None:
            raise HTTPException(404, "Unbekanntes Fach")
        try:
            p = material_path(cfg, course, path)
        except ValueError:
            raise HTTPException(400, "Ungültiger Pfad")
        if p.suffix.lower() != ".pdf" or not p.is_file():
            raise HTTPException(404, "Datei nicht gefunden")
        return FileResponse(p, media_type="application/pdf", headers={"Cache-Control": "private, max-age=300"})

    @app.post("/api/ui/explain", dependencies=[Depends(require)])
    def explain(body: dict):
        from .skills.explain import explain_region
        course = cfg.courses.get(str(body.get("course") or ""))
        if course is None:
            raise HTTPException(404, "Unbekanntes Fach")
        rel = str(body.get("path") or "")
        try:
            page = int(body.get("page") or 0)
            rect = [float(v) for v in body.get("rect") or []]
        except (TypeError, ValueError):
            raise HTTPException(400, "Seite oder Rahmen ungültig")
        if len(rect) != 4:
            raise HTTPException(400, "Rahmen fehlt")
        history = [Turn(t.get("role"), str(t.get("text") or "")) for t in body.get("history") or []
                   if isinstance(t, dict) and t.get("role") in {"user", "assistant"}]
        action = str(body.get("action") or "erklaeren")
        question = str(body.get("question") or "")[:4000]

        q: queue.Queue = queue.Queue()

        def work() -> None:
            try:
                if not busy.acquire(blocking=False):
                    q.put(("status", "Warte auf die vorherige Anfrage …"))
                    busy.acquire()
                try:
                    with agent.usage.request("/explain") as rid:
                        ans = explain_region(agent, course, rel, page, rect, action=action, question=question,
                                             history=history, on_status=lambda s: q.put(("status", s)))
                    try:
                        agent.usage.finish_request(rid, fallback="/explain", course=course.id)
                    except Exception:
                        pass
                finally:
                    busy.release()
                sources = [{"n": i, "citation": c.citation(course.name), "path": c.rel_path,
                            "page": c.page_start, "course": c.course}
                           for i, c in enumerate(ans.sources, 1)]
                q.put(("answer", {"text": ans.text.strip(), "provider": ans.provider, "sources": sources}))
            except ValueError as e:
                q.put(("error", str(e)))
            except Exception as e:
                q.put(("error", f"Interner Fehler: {type(e).__name__}: {e}"))
            finally:
                q.put(("done", None))

        threading.Thread(target=work, daemon=True).start()

        def events() -> Iterator[str]:
            while True:
                try:
                    kind, val = q.get(timeout=15)
                except queue.Empty:
                    yield json.dumps({"type": "keepalive"}) + "\n"
                    continue
                if kind == "status":
                    yield json.dumps({"type": "status", "text": val}, ensure_ascii=False) + "\n"
                elif kind == "answer":
                    yield json.dumps({"type": "answer", **val}, ensure_ascii=False) + "\n"
                elif kind == "error":
                    yield json.dumps({"type": "error", "text": val}, ensure_ascii=False) + "\n"
                else:
                    yield json.dumps({"type": "done"}) + "\n"
                    return

        return StreamingResponse(events(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
