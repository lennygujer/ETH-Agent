"""/check mit Foto, aber ohne Aufgabennummer: Aufgabe auf dem Bild erkennen, sonst nachfragen und mit der
kurzen Antwort ("2a") samt Foto weitermachen. Gilt für die Web-App und für Open WebUI."""

import base64
import json

from fastapi.testclient import TestClient

from eth_agent.agent.core import Agent, Turn
from eth_agent.indexer.build import index_course
from eth_agent.llm.providers import FakeProvider
from eth_agent.llm.usage import UsageLog
from eth_agent.server import create_app
from eth_agent.skills.check import check_continuation

from test_indexer import course_dir, make_cfg  # noqa: F401

KEY = "geheim"
PNG = ("data:image/png;base64," + base64.b64encode(
    bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                  "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")).decode())
GRADE = ('```json\n{"verdict": "partially_correct", "points_awarded": 6, "points_max": 12, '
         '"correct_parts": ["Ansatz"], "first_error": {"location": "Zeile 2", "error_type": "algebra", '
         '"description": "Faktor 2 vergessen"}, "hint": "Prüfe die Normierung.", "reference_agreement": "official"}\n```')


def _setup(course_dir, identify: str):
    cfg = make_cfg(course_dir)
    cfg.web_titles = "simple"

    def reply(prompt: str) -> str:
        if "decide which problem and sub-task" in prompt:
            return identify
        return GRADE
    codex = FakeProvider("codex", reply=reply)
    agent = Agent(cfg, providers={"codex": codex}, usage=UsageLog(cfg.data_dir / "usage.sqlite"))
    index_course(cfg, agent.store, cfg.courses["physik2"], log=lambda *_: None)
    client = TestClient(create_app(cfg, agent, KEY))
    client.post("/app/login", data={"key": KEY}, follow_redirects=False)
    return client, codex


def _send(client, **body):
    r = client.post("/api/ui/send", json=body)
    assert r.status_code == 200, r.text
    return [json.loads(x) for x in r.iter_lines() if x.strip()]


def _answer(ev):
    return next(e for e in ev if e["type"] == "answer")["text"]


def test_continuation_parsing():
    h = [Turn("user", "/p2 /check ex_9"), Turn("assistant", "Welche Aufgabe aus **Ex_9.pdf**? Antworte …")]
    assert check_continuation("1 e", h) == "/check ex_9 Aufgabe 1e"
    assert check_continuation("Aufgabe 2b", h) == "/check ex_9 Aufgabe 2b"
    assert check_continuation("2.3) mein Ansatz: x = 1", h) == "/check ex_9 Aufgabe 2.3\nmein Ansatz: x = 1"
    assert check_continuation("Wie geht das?", h) is None
    assert check_continuation("/kurse", h) is None
    assert check_continuation("1 e", [Turn("user", "Hallo"), Turn("assistant", "Hallo!")]) is None
    h2 = [Turn("user", "/check Serie 3 Aufgabe 7\nx=2 --loesung"),
          Turn("assistant", "In **Serie_3.pdf** gibt es keine Aufgabe 7. Erkannte Aufgaben: 1, 2.")]
    assert check_continuation("2a", h2) == "/check Serie 3 Aufgabe 2a\nx=2 --loesung"


def test_problem_recognized_on_photo(course_dir):  # noqa: F811
    client, codex = _setup(course_dir, '{"problem": "2", "part": "a", "confidence": 0.9}')
    ev = _send(client, text="/physik2 /check PhysII_Exam_2024", images=[PNG])
    status = [e["text"] for e in ev if e["type"] == "status"]
    assert "Erkannt: Aufgabe 2a" in status
    assert "Korrektur" in _answer(ev) and "6 / 12" in _answer(ev)


def test_clarify_then_short_answer_keeps_photo(course_dir):  # noqa: F811
    client, codex = _setup(course_dir, '{"problem": null}')
    ev = _send(client, text="/physik2 /check PhysII_Exam_2024", images=[PNG])
    assert "Welche Aufgabe aus" in _answer(ev)
    cid = next(e for e in ev if e["type"] == "chat")["id"]
    n_img = len([i for i in codex.images if i])
    ev2 = _send(client, chat_id=cid, text="2a")
    status = [e["text"] for e in ev2 if e["type"] == "status"]
    assert any("Fortsetzung von /check" in s for s in status)
    assert "Korrektur" in _answer(ev2)
    assert len([i for i in codex.images if i]) > n_img            # Foto ging wieder mit
    user = client.get(f"/api/ui/chats/{cid}").json()["messages"][2]
    assert user["text"] == "2a" and user["meta"]["context_files"]


def test_context_image_follow_up(course_dir):  # noqa: F811
    client, codex = _setup(course_dir, '{"problem": null}')
    ev = _send(client, text="Was steht auf dem Bild?", images=[PNG])
    cid = next(e for e in ev if e["type"] == "chat")["id"]
    files = client.get(f"/api/ui/chats/{cid}").json()["messages"][0]["meta"]["files"]
    _send(client, chat_id=cid, text="Stimmt es, was ich gemacht habe?", context_files=files)
    assert codex.images[-1] and codex.images[-1][0].endswith(files[0])
    _send(client, chat_id=cid, text="Und allgemein?", context_files=["../../chats.sqlite"])   # ungültig -> ignoriert
    # Frühere Bilder des Chats bleiben im Kontext, der ungültige Pfad wird nie mitgeschickt
    assert all(p.endswith(files[0]) for p in codex.images[-1] or [])


def test_open_webui_continuation_reuses_photo(course_dir):  # noqa: F811
    cfg = make_cfg(course_dir)
    codex = FakeProvider("codex", reply=lambda p: '{"problem": null}' if "decide which problem" in p else GRADE)
    agent = Agent(cfg, providers={"codex": codex}, usage=UsageLog(cfg.data_dir / "usage.sqlite"))
    index_course(cfg, agent.store, cfg.courses["physik2"], log=lambda *_: None)
    client = TestClient(create_app(cfg, agent, KEY))
    msgs = [{"role": "user", "content": [{"type": "text", "text": "/physik2 /check PhysII_Exam_2024"},
                                         {"type": "image_url", "image_url": {"url": PNG}}]},
            {"role": "assistant", "content": "Welche Aufgabe aus **PhysII_Exam_2024.pdf**? Antworte einfach …"},
            {"role": "user", "content": "2a"}]
    r = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {KEY}"},
                    json={"model": "eth-agent", "messages": msgs})
    assert r.status_code == 200
    assert "Korrektur" in r.json()["choices"][0]["message"]["content"]
    assert codex.images[-1]
