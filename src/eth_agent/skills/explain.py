"""Ausschnitt erklären: In der Web-App zieht man einen Rahmen über einen Teil einer PDF-Seite.

Der Server schneidet genau diesen Bereich als Bild aus (Formeln bleiben lesbar), liest den Text darin,
nimmt die Abschnitte derselben Seite als Kontext dazu und sucht verwandtes Material im Index.
Kein Tipp-Modus für Skripte; bei Serien/Prüfungen wird die Aufgabe erklärt, aber nicht gelöst.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..agent.core import CONTEXT_BUDGET, LANG_NAMES, Answer, Turn, _fill, _format_chunk, _Status, _template
from ..agent.routing import Route, est_tokens
from ..config import Course
from ..retrieval.search import search
from ..retrieval.store import ChunkRow

CROP_DPI = 200
MAX_CROP_PX = 2000          # längste Seite des Ausschnitts
PAGE_TEXT_CHARS = 3000      # Text der ganzen Seite als Rückfall, falls der Index die Seite nicht kennt
PROBLEM_TYPES = {"serie", "pruefung"}

ACTIONS: dict[str, tuple[str, str]] = {
    # Schlüssel: (Beschriftung, Auftrag ans Modell)
    "erklaeren": ("Versteh ich nicht",
                  "Explain the marked passage so that the student understands it: what it says, why it holds, what "
                  "every symbol means, and how it follows from what comes before on this page. Close with one short "
                  "check question the student can answer in a sentence."),
    "schritte": ("Schritt für Schritt",
                 "Go through the marked formula or derivation step by step. For every step name the rule, identity or "
                 "earlier result that is used, and fill in every step the material skips. Mark the final result."),
    "intuition": ("Intuition",
                  "Explain the intuitive / physical meaning of the marked content with as little formalism as "
                  "possible (a picture in words, limiting cases, what happens if a parameter changes). End with a "
                  "one-line formal summary."),
    "beispiel": ("Beispiel",
                 "Give one concrete worked example (with numbers where sensible) that illustrates the marked content, "
                 "then state in two sentences how the example connects back to the general statement."),
    "frage": ("Eigene Frage", "Answer the student's question about the marked passage."),
}


@dataclass
class Region:
    image: str | None          # PNG-Pfad des Ausschnitts
    text: str                  # Text im Rahmen (kann bei Formeln verstümmelt sein)
    page_text: str             # Text der ganzen Seite (gekürzt)
    n_pages: int


def material_path(cfg, course: Course, rel_path: str) -> Path:
    """Pfad im Fachordner; wirft ValueError bei Pfaden ausserhalb (../, absolute Pfade)."""
    base = (cfg.material_root / course.folder).resolve()
    p = (base / rel_path).resolve()
    if not p.is_relative_to(base) or p == base:
        raise ValueError("Pfad ausserhalb des Fachordners")
    return p


def crop_region(cfg, course: Course, rel_path: str, page: int, rect: list[float]) -> Region:
    """rect = [x0, y0, x1, y1] relativ zur angezeigten Seite (0..1, oben links = 0,0)."""
    import pymupdf

    src = material_path(cfg, course, rel_path)
    x0, y0, x1, y1 = (min(max(float(v), 0.0), 1.0) for v in rect)
    x0, x1 = sorted((x0, x1))
    y0, y1 = sorted((y0, y1))
    if x1 - x0 < 0.005 or y1 - y0 < 0.005:
        raise ValueError("Rahmen zu klein")
    with pymupdf.open(src) as doc:
        if not 1 <= page <= doc.page_count:
            raise ValueError(f"Seite {page} gibt es nicht (Datei hat {doc.page_count} Seiten)")
        pg = doc[page - 1]
        shown = pg.rect                       # so wie PDF.js die Seite zeigt (Drehung eingerechnet)
        clip_shown = pymupdf.Rect(shown.x0 + x0 * shown.width, shown.y0 + y0 * shown.height,
                                  shown.x0 + x1 * shown.width, shown.y0 + y1 * shown.height)
        clip = clip_shown * pg.derotation_matrix   # zurück in Koordinaten der ungedrehten Seite
        clip.normalize()
        text = pg.get_text("text", clip=clip).strip()
        page_text = pg.get_text("text").strip()[:PAGE_TEXT_CHARS]

        cache = cfg.data_dir / "cache" / "regions"
        cache.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha1(f"{src}|{src.stat().st_mtime_ns}|{page}|{x0:.4f},{y0:.4f},{x1:.4f},{y1:.4f}"
                           .encode()).hexdigest()[:16]
        png = cache / f"{key}.png"
        if not png.exists():
            longest_pt = max(clip.width, clip.height) or 1
            dpi = min(CROP_DPI, int(MAX_CROP_PX * 72 / longest_pt))
            pix = pg.get_pixmap(clip=clip, dpi=max(dpi, 72))
            pix.save(png)
        return Region(str(png), text, page_text, doc.page_count)


def _page_chunks(agent, course: Course, rel_path: str, page: int) -> list[ChunkRow]:
    return [c for c in agent.store.chunks_of_file(course.id, rel_path)
            if c.page_start and c.page_start <= page <= (c.page_end or c.page_start)]


def _doc_type(agent, course: Course, rel_path: str) -> str | None:
    for row in agent.store.files(course.id):
        if row["rel_path"] == rel_path:
            return row["doc_type"]
    return None


def build_explain_prompt(agent, course: Course, rel_path: str, page: int, region: Region, action: str,
                         question: str, history: list[Turn], picked: list[tuple[ChunkRow, str | None]],
                         doc_type: str | None, image_attached: bool) -> str:
    label, task = ACTIONS.get(action, ACTIONS["erklaeren"])
    asked = question.strip() or label
    is_problem = doc_type in PROBLEM_TYPES and course.solution_mode != "full"
    policy = [
        f"The student is reading the file '{Path(rel_path).name}', page {page}, and drew a frame around a region "
        "of that page because they do not understand it. Focus your answer on exactly this region; use the rest "
        "of the page and the other excerpts only to explain where it comes from and what it builds on.",
        ("The marked region is attached as an image. The image is authoritative – read formulas, indices and "
         "figures from it. " if image_attached else
         "The image of the region could not be attached; rely on the extracted text and the page context. "),
        "Text extracted from the marked region (formulas may be garbled):\n```\n" + (region.text or "(no text layer)")
        + "\n```",
        f"Task: {task}",
    ]
    if is_problem:
        policy.append("The region is part of an exercise or exam problem. Explain what is being asked, which "
                      "concepts and formulas are needed and what a good first step is – do NOT give the full "
                      "solution unless the student explicitly asks for it.")
    if not any(lab == "UNTERLAGE" for _, lab in picked) and region.page_text:
        policy.append("Full text of the page (the index has no excerpt for it):\n```\n" + region.page_text + "\n```")
    hist = ""
    if history:
        lines = [f"**{'Student' if t.role == 'user' else 'Assistant'}:** {t.text[:1500]}" for t in history[-6:]]
        hist = "## Conversation about this region so far\n\n" + "\n\n".join(lines)
    context = "\n\n".join(_format_chunk(i, c, agent.names, lab) for i, (c, lab) in enumerate(picked, 1)) \
        or "(no matching course material found)"
    return _fill(_template("answer.md"), course_name=course.name,
                 output_language_name=LANG_NAMES.get(course.output_language, course.output_language),
                 solution_policy="\n\n".join(policy), check_instructions="", question=asked,
                 history_section=hist, context=context)


def explain_region(agent, course: Course, rel_path: str, page: int, rect: list[float], *, action: str = "erklaeren",
                   question: str = "", history: list[Turn] | None = None,
                   on_status: Callable[[str], None] | None = None) -> Answer:
    history = history or []
    status = _Status(on_status)
    action = action if action in ACTIONS else "erklaeren"
    r = Route("R4" if action == "schritte" else "R8", "codex", question or ACTIONS[action][0],
              skill="explain", tool_verify=False)

    status.append(f"Ausschnitt aus {Path(rel_path).name}, Seite {page}")
    region = crop_region(agent.cfg, course, rel_path, page, rect)

    picked: list[tuple[ChunkRow, str | None]] = []
    used = 0
    for c in _page_chunks(agent, course, rel_path, page):
        if used + est_tokens(c.text) > CONTEXT_BUDGET // 2 and picked:
            break
        picked.append((c, "UNTERLAGE"))
        used += est_tokens(c.text)
    status.append(f"{len(picked)} Abschnitt(e) dieser Seite aus dem Index" if picked
                  else "Seite nicht im Index – nehme den Seitentext")

    query = " ".join(x for x in (question, region.text[:600]) if x).strip() \
        or " ".join((c.title or "") for c, _ in picked)
    if query:
        status.append("Suche verwandtes Material …")
        have = {c.id for c, _ in picked}
        hits = search(agent.store, query, course=course.id, top_k=agent.cfg.retrieval.top_k,
                      final_k=agent.cfg.retrieval.final_k, embedding_model=agent.embedding_model,
                      encode=agent.encode, semantic_weight=agent.cfg.retrieval.semantic_weight,
                      keyword_weight=agent.cfg.retrieval.keyword_weight)
        extra = 0
        for h in hits:
            if h.chunk.id in have or used + est_tokens(h.chunk.text) > CONTEXT_BUDGET or extra >= 3:
                continue
            picked.append((h.chunk, None))
            have.add(h.chunk.id)
            used += est_tokens(h.chunk.text)
            extra += 1

    doc_type = _doc_type(agent, course, rel_path)
    order = [p for p in ("codex", "claude") if p in agent.providers and agent.providers[p].available()]
    if not order:
        return Answer("Weder `codex` noch `claude` ist installiert/angemeldet.", r, status=list(status))
    res = None
    for name in order:
        with_image = bool(region.image) and getattr(agent.providers[name], "supports_images", False)
        prompt = build_explain_prompt(agent, course, rel_path, page, region, action, question, history, picked,
                                      doc_type, with_image)
        res = agent._call(name, prompt, r, status, images=[region.image] if with_image else None)
        if res.ok:
            break
        why = "Limit erreicht" if res.rate_limited else f"Fehler: {(res.error or '')[:200]}"
        status.append(f"{name} fehlgeschlagen ({why})")
    assert res is not None
    if not res.ok:
        return Answer(f"Keine Antwort erhalten. {res.error or ''}".strip(), r, provider=res.provider,
                      sources=[c for c, _ in picked], llm=res, status=list(status))
    return Answer(res.text, r, provider=res.provider, sources=[c for c, _ in picked], llm=res, prompt=prompt,
                  status=list(status), labels=[lab for _, lab in picked], course=course, names=agent.names)
