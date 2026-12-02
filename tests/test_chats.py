"""Gespeicherte Chats der Web-App: Senden, Titel, Fach, Verlauf, Rahmen-Markierungen, Bilder."""

import base64
import json

from fastapi.testclient import TestClient

from eth_agent.agent.core import Agent
from eth_agent.chats import clean_title, simple_title
from eth_agent.indexer.build import index_course
from eth_agent.llm.providers import FakeProvider
from eth_agent.llm.usage import UsageLog
from eth_agent.server import create_app

from test_indexer import course_dir, make_cfg  # noqa: F401

KEY = "geheim"
SCRIPT = "Sheets/script_phys_II.pdf"
PNG = ("data:image/png;base64," + base64.b64encode(
    bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                  "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")).decode())


def _reply(prompt: str) -> str:
    if "Write a title for this study chat" in prompt:
        return "Titel: «Energieniveaus im Potentialtopf»."
    return "Die Energieniveaus wachsen mit $n^2$ [1]."


def _client(course_dir, **kw):
    cfg = make_cfg(course_dir)
    for k, v in kw.items():
        setattr(cfg, k, v)
    codex = FakeProvider("codex", reply=_reply)
    agent = Agent(cfg, providers={"codex": codex}, usage=UsageLog(cfg.data_dir / "usage.sqlite"))
    index_course(cfg, agent.store, cfg.courses["physik2"], log=lambda *_: None)
    client = TestClient(create_app(cfg, agent, KEY))
    client.post("/app/login", data={"key": KEY}, follow_redirects=False)
    return client, codex, agent


def _send(client, **body):
    r = client.post("/api/ui/send", json=body)
    assert r.status_code == 200, r.text
    return [json.loads(line) for line in r.iter_lines() if line.strip()]


def _last_chat(ev):
    return [e for e in ev if e["type"] == "chat"][-1]


def test_title_helpers():
    assert simple_title("/physik Erkläre mir bitte den Tunneleffekt an einer Barriere genau") == \
        "Erkläre mir bitte den Tunneleffekt an einer …"
    assert simple_title("", file_name="script_phys_II.pdf", page=3, action_label="Versteh ich nicht") == \
        "script phys II, S. 3 – Versteh ich nicht"
    assert clean_title("Titel: «Fourierreihe einer Rechteckfunktion».") == "Fourierreihe einer Rechteckfunktion"
    assert clean_title("") is None


def test_text_chat_saved_with_title_and_course(course_dir):  # noqa: F811
    client, codex, agent = _client(course_dir)
    ev = _send(client, text="Wie hängen die energy levels der infinite square well von n ab?")
    kinds = [e["type"] for e in ev]
    assert kinds[:2] == ["user", "chat"] and "answer" in kinds and kinds[-1] == "done"
    chat = _last_chat(ev)
    assert chat["title"] == "Energieniveaus im Potentialtopf"          # vom Modell, bereinigt
    assert chat["course"] == "physik2" and chat["course_name"] == "Physik II"   # einziges Fach
    ans = next(e for e in ev if e["type"] == "answer")
    assert "$n^2$" in ans["text"] and "**Quellen**" not in ans["text"] and ans["sources"]
    assert "Modell: codex" in ans["meta"]["footer"]

    # Liste und Verlauf
    lst = client.get("/api/ui/chats").json()["chats"]
    assert [c["id"] for c in lst] == [chat["id"]]
    data = client.get(f"/api/ui/chats/{chat['id']}").json()
    assert [m["role"] for m in data["messages"]] == ["user", "assistant"]

    # Nachfrage im selben Chat: Verlauf geht mit, kein neuer Titel-Aufruf
    n_prompts = len(codex.prompts)
    ev2 = _send(client, chat_id=chat["id"], text="Und für n=3?")
    assert len(codex.prompts) == n_prompts + 1
    assert "Wie hängen die energy levels" in codex.prompts[-1]
    assert _last_chat(ev2)["title"] == "Energieniveaus im Potentialtopf"
    assert len(client.get(f"/api/ui/chats/{chat['id']}").json()["messages"]) == 4
    assert "Chat-Titel" in agent.usage.report(7)


def test_simple_titles_without_model_call(course_dir):  # noqa: F811
    client, codex, _ = _client(course_dir, web_titles="simple")
    ev = _send(client, text="Was ist Orthogonalität von Eigenzuständen")
    assert _last_chat(ev)["title"] == "Was ist Orthogonalität von Eigenzuständen"
    assert not any("Write a title" in p for p in codex.prompts)


def test_frame_chat_and_markers(course_dir):  # noqa: F811
    client, codex, _ = _client(course_dir)
    frame = {"course": "physik2", "path": SCRIPT, "page": 1, "rect": [0.05, 0.05, 0.9, 0.3]}
    ev = _send(client, frame=frame, action="schritte")
    chat = _last_chat(ev)
    assert chat["course"] == "physik2"
    assert any("UNTERLAGE" in p and "step by step" in p for p in codex.prompts)
    msgs = client.get(f"/api/ui/chats/{chat['id']}").json()["messages"]
    assert msgs[0]["text"] == "Schritt für Schritt" and msgs[0]["frame"]["page"] == 1
    # Nachfrage mit demselben Rahmen -> nur eine Markierung
    _send(client, chat_id=chat["id"], frame=frame, text="Warum sin?")
    marks = client.get("/api/ui/frames/physik2", params={"path": SCRIPT}).json()["frames"]
    assert len(marks) == 1 and marks[0]["chat_id"] == chat["id"] and marks[0]["page"] == 1
    assert client.get("/api/ui/frames/physik2", params={"path": "Exams/PhysII_Exam_2024.pdf"}).json()["frames"] == []
    # Vorschaubild
    r = client.get("/api/ui/crop/physik2", params={"path": SCRIPT, "page": 1, "rect": "0.05,0.05,0.9,0.3"})
    assert r.status_code == 200 and r.content[:4] == b"\x89PNG"
    assert client.get("/api/ui/crop/physik2", params={"path": "../x.pdf", "page": 1,
                                                       "rect": "0,0,1,1"}).status_code == 400


def test_rename_delete_search(course_dir):  # noqa: F811
    client, _, _ = _client(course_dir, web_titles="simple")
    a = _last_chat(_send(client, text="Tunneleffekt erklären"))["id"]
    b = _last_chat(_send(client, text="Spin und Pauli-Matrizen"))["id"]
    assert [c["id"] for c in client.get("/api/ui/chats", params={"q": "pauli"}).json()["chats"]] == [b]
    client.patch(f"/api/ui/chats/{a}", json={"title": "Mein Titel"})
    _send(client, chat_id=a, text="noch eine Frage")
    assert client.get(f"/api/ui/chats/{a}").json()["chat"]["title"] == "Mein Titel"   # nicht überschrieben
    assert client.delete(f"/api/ui/chats/{b}").json()["ok"]
    assert client.get(f"/api/ui/chats/{b}").status_code == 404
    assert [c["id"] for c in client.get("/api/ui/chats").json()["chats"]] == [a]


def test_images_and_errors(course_dir):  # noqa: F811
    client, codex, _ = _client(course_dir, web_titles="simple")
    _send(client, text="Was zeigt das Bild?", images=[PNG, "kein-bild"])
    assert codex.images[-1] and len(codex.images[-1]) == 1
    assert client.post("/api/ui/send", json={"text": ""}).status_code == 400
    assert client.post("/api/ui/send", json={"text": "x", "chat_id": "gibtsnicht"}).status_code == 404
    assert client.post("/api/ui/send", json={"frame": {"course": "physik2", "path": SCRIPT, "page": 0,
                                                       "rect": [0, 0, 1, 1]}}).status_code == 400
    assert TestClient(client.app).get("/api/ui/chats").status_code == 401        # ohne Login


def test_clean_title_robust():
    assert clean_title("**Titel:** Fourierreihe einer Rechteckfunktion") == "Fourierreihe einer Rechteckfunktion"
    assert clean_title("\n\n„Spin-1/2 und Pauli-Matrizen“\n") == "Spin-1/2 und Pauli-Matrizen"
    long = clean_title("Ein sehr langer Titel der viel zu viele Wörter enthält und weitergeht")
    assert long == "Ein sehr langer Titel der viel zu viele"


def test_title_after_skill_answer(course_dir):  # noqa: F811
    """/hilfe u. ä. liefern kein Modell-Ergebnis – der Titel kommt trotzdem."""
    client, codex, _ = _client(course_dir)
    ev = _send(client, text="/help")
    chat = _last_chat(ev)
    assert chat["title"] == "Energieniveaus im Potentialtopf" and chat["title_generated"]
    assert any("Write a title for this study chat" in p for p in codex.prompts)


def test_title_retry_after_failure(course_dir):  # noqa: F811
    client, codex, _ = _client(course_dir)
    calls = {"n": 0}

    def flaky(prompt):
        if "Write a title for this study chat" in prompt:
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("zu langsam")
            return "Tunneleffekt an der Barriere"
        return "Antwort."
    codex.reply = flaky
    ev = _send(client, text="Erkläre den Tunneleffekt")
    chat = _last_chat(ev)
    assert not chat["title_generated"] and chat["title"] == "Erkläre den Tunneleffekt"   # vorläufig
    assert any(e["type"] == "status" and "Titel nicht erzeugt" in e["text"] for e in ev)
    ev2 = _send(client, chat_id=chat["id"], text="Und bei dickerer Barriere?")
    assert _last_chat(ev2)["title"] == "Tunneleffekt an der Barriere"
    # danach kein weiterer Titel-Aufruf
    _send(client, chat_id=chat["id"], text="Danke")
    assert calls["n"] == 2


def test_regenerate_and_cli_backfill(course_dir, capsys):  # noqa: F811
    client, codex, agent = _client(course_dir, web_titles="simple")
    a = _last_chat(_send(client, text="Was ist Spin"))["id"]
    client.patch(f"/api/ui/chats/{a}", json={"title": "Eigener Titel"})
    assert not any("Write a title" in p for p in codex.prompts)
    # ↻ in der Seitenleiste: auch für umbenannte Chats
    r = client.post(f"/api/ui/chats/{a}/title").json()["chat"]
    assert r["title"] == "Energieniveaus im Potentialtopf" and r["title_generated"]
    # Nachholen per Kommandozeile
    b = _last_chat(_send(client, text="Was ist Orthogonalität"))["id"]
    from eth_agent import cli
    from eth_agent.chats import ChatStore
    cfg = agent.cfg
    store = ChatStore(cfg.data_dir / "chats.sqlite")
    assert [c["id"] for c in store.untitled()] == [b]
    import types
    orig = cli._agent
    cli._agent = lambda cfg, keyword_only=False: agent
    try:
        assert cli.cmd_titles(cfg, types.SimpleNamespace(limit=0)) == 0
    finally:
        cli._agent = orig
    assert "1/1 Titel erzeugt" in capsys.readouterr().out
    assert store.get(b)["title"] == "Energieniveaus im Potentialtopf"


def test_regenerate_last_answer(course_dir):  # noqa: F811
    client, codex, _ = _client(course_dir, web_titles="simple")
    answers = iter(["Erste Antwort.", "Zweite Antwort.", "Dritte Antwort.", "Neue Antwort."])
    codex.reply = lambda p: next(answers)
    cid = _last_chat(_send(client, text="Frage eins"))["id"]
    _send(client, chat_id=cid, text="Frage zwei")
    n = len(codex.prompts)
    ev = _send(client, chat_id=cid, mode="regenerate")
    assert len(codex.prompts) == n + 1
    assert "Frage eins" in codex.prompts[-1] and "Zweite Antwort" not in codex.prompts[-1]   # alte Antwort nicht im Verlauf
    msgs = client.get(f"/api/ui/chats/{cid}").json()["messages"]
    assert [m["text"] for m in msgs] == ["Frage eins", "Erste Antwort.", "Frage zwei", "Dritte Antwort."]
    assert next(e for e in ev if e["type"] == "user")["text"] == "Frage zwei"


def test_edit_last_prompt(course_dir):  # noqa: F811
    client, codex, _ = _client(course_dir, web_titles="simple")
    cid = _last_chat(_send(client, text="Frage eins"))["id"]
    _send(client, chat_id=cid, text="Frage zwei mit Tippfeler")
    _send(client, chat_id=cid, mode="edit", text="Frage zwei korrigiert")
    msgs = client.get(f"/api/ui/chats/{cid}").json()["messages"]
    assert [m["text"] for m in msgs if m["role"] == "user"] == ["Frage eins", "Frage zwei korrigiert"]
    assert len(msgs) == 4
    assert "Frage zwei korrigiert" in codex.prompts[-1] and "Tippfeler" not in codex.prompts[-1]
    # Erste Frage bearbeiten -> vorläufiger Titel passt sich an
    cid2 = _last_chat(_send(client, text="Alte erste Frage"))["id"]
    ev = _send(client, chat_id=cid2, mode="edit", text="Neue erste Frage")
    assert _last_chat(ev)["title"] == "Neue erste Frage"
    assert client.post("/api/ui/send", json={"chat_id": cid2, "mode": "edit", "text": ""}).status_code == 400
    assert client.post("/api/ui/send", json={"mode": "regenerate"}).status_code == 400


def test_regenerate_keeps_frame_and_images(course_dir):  # noqa: F811
    client, codex, _ = _client(course_dir, web_titles="simple")
    frame = {"course": "physik2", "path": SCRIPT, "page": 1, "rect": [0.05, 0.05, 0.9, 0.3]}
    cid = _last_chat(_send(client, frame=frame, action="intuition"))["id"]
    _send(client, chat_id=cid, mode="regenerate")
    assert "Explain the intuitive" in codex.prompts[-1] and codex.images[-1]
    msgs = client.get(f"/api/ui/chats/{cid}").json()["messages"]
    assert msgs[0]["frame"]["page"] == 1 and msgs[0]["text"] == "Intuition" and len(msgs) == 2
    # Bild bleibt beim Neu-Generieren dabei und ist abrufbar
    cid2 = _last_chat(_send(client, text="Was zeigt das Bild?", images=[PNG]))["id"]
    m = client.get(f"/api/ui/chats/{cid2}").json()["messages"][0]
    name = m["meta"]["files"][0]
    assert client.get(f"/api/ui/chats/{cid2}/files/{name}").status_code == 200
    assert client.get(f"/api/ui/chats/{cid2}/files/..%2F..%2Fchats.sqlite").status_code == 404
    _send(client, chat_id=cid2, mode="regenerate")
    assert codex.images[-1] and codex.images[-1][0].endswith(name)
    client.delete(f"/api/ui/chats/{cid2}")
    assert not (course_dir / "data" / "chat_files" / cid2).exists()
