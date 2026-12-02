"""iOS-Kurzbefehl: Seite aus GoodNotes (Bild/PDF) -> neuer Chat, Antwort im Hintergrund."""

import base64
import time

import pymupdf
from fastapi.testclient import TestClient

from eth_agent.agent.core import Agent
from eth_agent.indexer.build import index_course
from eth_agent.llm.providers import FakeProvider
from eth_agent.llm.usage import UsageLog
from eth_agent.server import create_app
from eth_agent.webapp import INBOX_DEFAULT

from test_indexer import course_dir, make_cfg  # noqa: F401

KEY = "geheim"
BEARER = {"Authorization": f"Bearer {KEY}"}
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgAAIAAAUAAarVyFEAAAAASUVORK5CYII=")


def _client(course_dir):
    cfg = make_cfg(course_dir)
    cfg.web_titles = "simple"
    codex = FakeProvider("codex", reply="Dein erster Fehler steckt in Zeile 2.")
    agent = Agent(cfg, providers={"codex": codex}, usage=UsageLog(cfg.data_dir / "usage.sqlite"))
    index_course(cfg, agent.store, cfg.courses["physik2"], log=lambda *_: None)
    return TestClient(create_app(cfg, agent, KEY)), codex


def _wait(client, cid, headers=BEARER):
    for _ in range(100):
        data = client.get(f"/api/ui/chats/{cid}", headers=headers).json()
        if not data["pending"]:
            return data
        time.sleep(0.05)
    raise AssertionError("Auftrag nicht fertig")


def _pdf(pages: int) -> bytes:
    doc = pymupdf.open()
    for i in range(pages):
        doc.new_page().insert_text((72, 72), f"Seite {i + 1}: psi(x) = A sin(kx)")
    return doc.tobytes()


def test_inbox_image_with_text(course_dir):  # noqa: F811
    client, codex = _client(course_dir)
    r = client.post("/api/ui/inbox", headers={**BEARER, "Host": "lambda.tail6f5b9c.ts.net:8443"},
                    data={"text": "Ist mein Ansatz für den Potentialtopf richtig?"}, files={"file": ("seite.png", PNG, "image/png")})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["url"] == f"https://lambda.tail6f5b9c.ts.net:8443/app#chat={out['chat_id']}"
    data = _wait(client, out["chat_id"])
    msgs = data["messages"]
    assert msgs[0]["text"] == "Ist mein Ansatz für den Potentialtopf richtig?" and msgs[0]["meta"]["images"] == 1
    assert msgs[-1]["role"] == "assistant"
    assert codex.images[-1] and len(codex.images[-1]) >= 1
    assert data["chat"]["title"]                                    # Titel gesetzt (neuer Chat)
    assert out["chat_id"] in [c["id"] for c in client.get("/api/ui/chats", headers=BEARER).json()["chats"]]


def test_inbox_pdf_default_text(course_dir):  # noqa: F811
    client, codex = _client(course_dir)
    r = client.post("/api/ui/inbox", headers=BEARER, files={"file": ("notiz.pdf", _pdf(6), "application/pdf")})
    data = _wait(client, r.json()["chat_id"])
    first = data["messages"][0]
    assert first["text"] == INBOX_DEFAULT and first["meta"]["images"] == 4          # höchstens 4 PDF-Seiten
    assert any("ersten 4" in s for s in data["job"]["status"])
    assert "Prüfe meinen Lösungsweg" in codex.prompts[-1]


def test_inbox_auth_and_errors(course_dir):  # noqa: F811
    client, _ = _client(course_dir)
    files = {"file": ("x.png", PNG, "image/png")}
    assert client.post("/api/ui/inbox", files=files).status_code == 401
    assert client.post("/api/ui/inbox", headers={"Authorization": "Bearer falsch"}, files=files).status_code == 401
    heic = b"\x00\x00\x00\x18ftypheic" + b"\x00" * 32
    r = client.post("/api/ui/inbox", headers=BEARER, files={"file": ("foto.heic", heic, "image/heic")})
    assert r.status_code == 415 and "HEIC" in r.json()["detail"]
    assert client.post("/api/ui/inbox", headers=BEARER, data={"text": ""}).status_code == 400
    assert client.get("/api/ui/chats", headers=BEARER).json()["chats"] == []      # nichts angelegt
