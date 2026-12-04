"""Web-App: Zugriffsschutz, Dateiliste, PDF ausliefern, Ausschnitt erklären (mit Fake-Modellen)."""

import json

import pymupdf
from fastapi.testclient import TestClient

from eth_agent.agent.core import Agent
from eth_agent.indexer.build import index_course
from eth_agent.llm.providers import FakeProvider
from eth_agent.llm.usage import UsageLog
from eth_agent.server import create_app
from eth_agent.skills.explain import crop_region, material_path

from test_indexer import course_dir, make_cfg  # noqa: F401

KEY = "geheim"
SCRIPT = "Sheets/script_phys_II.pdf"


def _client(cfg, key=KEY, **providers):
    agent = Agent(cfg, providers=providers or {"codex": FakeProvider("codex")},
                  usage=UsageLog(cfg.data_dir / "usage.sqlite"))
    index_course(cfg, agent.store, cfg.courses["physik2"], log=lambda *_: None)
    return TestClient(create_app(cfg, agent, key)), agent


def _login(client):
    r = client.post("/app/login", data={"key": KEY}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/app"
    return client


def _events(resp):
    return [json.loads(line) for line in resp.iter_lines() if line.strip()]


def test_requires_login(course_dir):  # noqa: F811
    client, _ = _client(make_cfg(course_dir))
    assert client.get("/api/ui/courses").status_code == 401
    r = client.get("/app", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/app/login"
    bad = client.post("/app/login", data={"key": "falsch"}, follow_redirects=False)
    assert bad.headers["location"].startswith("/app/login?error")
    # Bearer-Schlüssel (iOS-Kurzbefehl) gilt als Login, ein falscher nicht
    assert client.get("/api/ui/courses", headers={"Authorization": f"Bearer {KEY}"}).status_code == 200
    assert client.get("/api/ui/courses", headers={"Authorization": "Bearer falsch"}).status_code == 401
    _login(client)
    assert client.get("/api/ui/courses").status_code == 200
    assert "Rahmen" in client.get("/app").text


def test_tailscale_user(course_dir):  # noqa: F811
    cfg = make_cfg(course_dir)
    cfg.web_users = ["lenny@github"]
    client, _ = _client(cfg)
    assert client.get("/api/ui/courses", headers={"Tailscale-User-Login": "Lenny@github"}).status_code == 200
    assert client.get("/api/ui/courses", headers={"Tailscale-User-Login": "fremd@github"}).status_code == 401


def test_courses_and_pdf(course_dir):  # noqa: F811
    client, _ = _login(_client(make_cfg(course_dir))[0]), None
    data = client.get("/api/ui/courses").json()["courses"]
    assert [c["id"] for c in data] == ["physik2"]
    paths = {f["path"]: f for f in data[0]["files"]}
    assert SCRIPT in paths and paths[SCRIPT]["group"] == "Sheets" and paths[SCRIPT]["pages"] == 2
    assert "Exercises/Ex_7.pdf" not in paths          # leerer OneDrive-Platzhalter
    r = client.get("/api/ui/pdf/physik2", params={"path": SCRIPT})
    assert r.status_code == 200 and r.content.startswith(b"%PDF")
    assert client.get("/api/ui/pdf/physik2", params={"path": "../../data/index.sqlite"}).status_code == 400
    assert client.get("/api/ui/pdf/physik2", params={"path": "/etc/passwd"}).status_code == 400
    assert client.get("/api/ui/pdf/nix", params={"path": SCRIPT}).status_code == 404


def test_crop_region(course_dir):  # noqa: F811
    cfg = make_cfg(course_dir)
    course = cfg.courses["physik2"]
    reg = crop_region(cfg, course, SCRIPT, 1, [0, 0, 1, 0.3])
    assert "Infinite Quantum Well" in reg.text and reg.n_pages == 2
    pix = pymupdf.Pixmap(reg.image)
    assert pix.width > 500                             # scharf genug für Formeln
    lower = crop_region(cfg, course, SCRIPT, 2, [0, 0, 1, 0.12])
    assert "Orthogonality" in lower.text and "Infinite" not in lower.text
    for bad in ([0, 0, 0.001, 0.001], ):
        try:
            crop_region(cfg, course, SCRIPT, 1, bad)
            raise AssertionError("zu kleiner Rahmen")
        except ValueError:
            pass
    try:
        material_path(cfg, course, "../Physik 2x/a.pdf")
        raise AssertionError("Pfad ausserhalb")
    except ValueError:
        pass


def test_explain_stream(course_dir):  # noqa: F811
    codex = FakeProvider("codex", reply="Die Energieniveaus $E_n \\propto n^2$ [1].")
    client, agent = _client(make_cfg(course_dir), codex=codex)
    _login(client)
    r = client.post("/api/ui/explain", json={"course": "physik2", "path": SCRIPT, "page": 1,
                                             "rect": [0, 0.05, 1, 0.4], "action": "schritte"})
    ev = _events(r)
    kinds = [e["type"] for e in ev]
    assert kinds[-1] == "done" and "answer" in kinds and "status" in kinds
    ans = next(e for e in ev if e["type"] == "answer")
    assert "E_n" in ans["text"] and ans["provider"] == "codex"
    assert any(s["path"] == SCRIPT and s["page"] == 1 for s in ans["sources"])
    prompt = codex.prompts[-1]
    assert "page 1" in prompt and "step by step" in prompt and "UNTERLAGE" in prompt
    assert "The marked region is attached as an image" in prompt
    assert codex.images[-1] and codex.images[-1][0].endswith(".png")
    assert codex.efforts[-1] == "medium"               # Schritt für Schritt = gründlicher
    # Nachfrage mit Verlauf
    r = client.post("/api/ui/explain", json={"course": "physik2", "path": SCRIPT, "page": 1, "rect": [0, 0.05, 1, 0.4],
                                             "action": "frage", "question": "Warum n^2?",
                                             "history": [{"role": "user", "text": "Schritt für Schritt"},
                                                         {"role": "assistant", "text": "Die Energieniveaus …"}]})
    assert _events(r)[-1]["type"] == "done"
    assert "## Question (verbatim)\n\nWarum n^2?" in codex.prompts[-1]
    assert "Conversation about this region so far" in codex.prompts[-1]
    assert codex.efforts[-1] == "low"
    assert "Ausschnitt (Web-App)" in agent.usage.report(7)


def test_explain_exam_no_solution_and_claude_fallback(course_dir):  # noqa: F811
    codex = FakeProvider("codex", fail=True, rate_limited=True)
    claude = FakeProvider("claude", reply="Gefragt ist der Erwartungswert.")
    claude.supports_images = False
    client, _ = _client(make_cfg(course_dir), codex=codex, claude=claude)
    _login(client)
    r = client.post("/api/ui/explain", json={"course": "physik2", "path": "Exams/PhysII_Exam_2024.pdf", "page": 3,
                                             "rect": [0, 0, 1, 0.3]})
    ev = _events(r)
    ans = next(e for e in ev if e["type"] == "answer")
    assert ans["provider"] == "claude"
    p = claude.prompts[-1]
    assert "do NOT give the full solution" in p and "could not be attached" in p
    assert claude.images[-1] is None
    assert any("codex fehlgeschlagen" in e.get("text", "") for e in ev if e["type"] == "status")


def test_explain_errors(course_dir):  # noqa: F811
    client, _ = _client(make_cfg(course_dir))
    _login(client)
    assert client.post("/api/ui/explain", json={"course": "nix", "path": SCRIPT, "page": 1,
                                                "rect": [0, 0, 1, 1]}).status_code == 404
    assert client.post("/api/ui/explain", json={"course": "physik2", "path": SCRIPT, "page": 1,
                                                "rect": [0, 0]}).status_code == 400
    ev = _events(client.post("/api/ui/explain", json={"course": "physik2", "path": SCRIPT, "page": 9,
                                                      "rect": [0, 0, 1, 1]}))
    assert any(e["type"] == "error" and "Seite 9" in e["text"] for e in ev)


def test_fonts_served_without_login(course_dir):  # noqa: F811
    client, _ = _client(make_cfg(course_dir))
    r = client.get("/app/fonts/Satoshi-Variable.woff2")
    assert r.status_code == 200 and r.headers["content-type"] == "font/woff2" and r.content[:4] == b"wOF2"
    assert client.get("/app/fonts/Satoshi-LICENSE-FFL.txt").status_code == 404
    assert client.get("/app/fonts/..%2F..%2Fwebapp.py").status_code == 404
    assert "Satoshi" in client.get("/app/login").text


def test_logo_served_without_login(course_dir):  # noqa: F811
    client, _ = _client(make_cfg(course_dir))
    r = client.get("/app/logo.svg")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
    assert r.text.lstrip().startswith("<svg") and r.text.count("<path") == 3
    assert "/app/logo.svg" in client.get("/app/login").text
    _login(client)
    page = client.get("/app").text
    assert 'id="splash"' in page and 'rel="icon" href="/app/logo.svg"' in page


def test_convert_pasted_pdf(course_dir):  # noqa: F811
    client, _ = _client(make_cfg(course_dir))
    doc = pymupdf.open()
    for i in range(2):
        doc.new_page().insert_text((72, 72), f"Seite {i + 1}")
    pdf = doc.tobytes()
    files = {"file": ("blatt.pdf", pdf, "application/pdf")}
    assert client.post("/api/ui/convert", files=files).status_code == 401
    _login(client)
    r = client.post("/api/ui/convert", files=files)
    assert r.status_code == 200
    data = r.json()
    assert len(data["images"]) == 2 and all(u.startswith("data:image/png;base64,") for u in data["images"])
    r = client.post("/api/ui/convert", files={"file": ("x.docx", b"PK\x03\x04nope", "application/octet-stream")})
    assert r.status_code == 415
    assert client.post("/api/ui/convert", files={}).status_code in (400, 422)
    page = client.get("/app").text
    assert 'addEventListener("paste"' in page and "/api/ui/convert" in page


def _png_data_url() -> str:
    import base64
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 8, 8), False)
    return "data:image/png;base64," + base64.b64encode(pix.tobytes("png")).decode()


def test_text_pdf_becomes_document(course_dir):  # noqa: F811
    client, _ = _client(make_cfg(course_dir))
    _login(client)
    doc = pymupdf.open()
    for i in range(3):
        doc.new_page().insert_textbox(pymupdf.Rect(50, 50, 550, 800),
                                      f"Aufgabe {i + 1}: Berechne die Energie im Potentialtopf. " * 8)
    r = client.post("/api/ui/convert", files={"file": ("serie3.pdf", doc.tobytes(), "application/pdf")})
    data = r.json()
    assert r.status_code == 200 and data["images"] == []
    assert data["docs"][0]["name"] == "serie3.pdf" and data["docs"][0]["pages"] == 3
    assert "--- Seite 2 ---" in data["docs"][0]["text"]


def test_attachments_stay_in_chat_context(course_dir):  # noqa: F811
    codex = FakeProvider("codex", reply="Verstanden.")
    client, _ = _client(make_cfg(course_dir), codex=codex)
    _login(client)

    def last_answer_call():       # der Titel-Aufruf zählt nicht
        i = max(k for k, p in enumerate(codex.prompts) if "Write a title" not in p)
        return codex.prompts[i], codex.images[i]

    r = client.post("/api/ui/send", json={"text": "Hier mein Blatt und mein Lösungsweg",
                                          "images": [_png_data_url()],
                                          "docs": [{"name": "serie3.pdf", "text": "Aufgabe 7: Zeige, dass E_n = n^2 gilt."}]})
    ev = _events(r)
    chat = next(e for e in ev if e["type"] == "chat")
    chat_id = (chat.get("chat") or chat)["id"]
    user = next(e for e in ev if e["type"] == "user")
    assert user["meta"]["docs"][0]["name"] == "serie3.pdf" and len(user["meta"]["files"]) == 1
    prompt, imgs = last_answer_call()
    assert "Aufgabe 7: Zeige" in prompt and imgs
    first_img = imgs[-1]
    # Folgenachricht ohne Anhang: Dokument und Bild sind weiterhin im Kontext
    r = client.post("/api/ui/send", json={"chat_id": chat_id, "text": "Was verlangt Aufgabe 7 genau?"})
    assert _events(r)[-1]["type"] == "done"
    prompt, imgs = last_answer_call()
    assert "Documents the student attached in this chat" in prompt and "Aufgabe 7: Zeige" in prompt
    assert "[attached: 1 image(s), document 'serie3.pdf']" in prompt
    assert imgs and first_img in imgs
    # Nur Anhang, kein Text: wird trotzdem beantwortet
    r = client.post("/api/ui/send", json={"chat_id": chat_id, "docs": [{"name": "notiz.txt", "text": "Kurze Notiz"}]})
    assert _events(r)[-1]["type"] == "done"
    assert "Kurze Notiz" in last_answer_call()[0]
