"""handle(): eine Nachricht -> Routing -> Material -> Prompt -> Modell -> Prüfcode -> Antwort.

Terminal-Chat und (später) der FastAPI-Server rufen dieselbe Funktion auf.
"""

from __future__ import annotations

import re
from dataclasses import replace, dataclass, field
from pathlib import Path
from typing import Callable

from ..checks.sandbox import CheckResult, check_answer
from ..config import ALL_COURSES, REPO_ROOT, Config, Course
from ..llm.providers import ClaudeProvider, CodexProvider, LLMResult, Provider
from ..llm.usage import UsageLog
from ..retrieval.search import search
from ..retrieval.store import ChunkRow, Store
from ..indexer.figures import figure_note, page_images
from .references import file_hint, resolve
from .routing import SKILLS, Route, est_tokens, route

PROMPTS = REPO_ROOT / "prompts"
_COURSE_PREFIX = re.compile(r"^\s*[/!]([\wäöüÄÖÜ-]+)\b[ \t]*")


_STOP = re.compile(r"^[/!](stop|abbrechen|ende)\b", re.I)
_SKIP = re.compile(r"^[/!](weiter|skip)\b", re.I)
_PLAN = re.compile(r"^[/!]plan\b", re.I)
_FULL_FLAG = re.compile(r"\s*--\s*(l(ö|oe)sung|solution|full)\b", re.I)
_FULL_PREFIX = re.compile(r"^\s*[/!]l(ö|oe)sung\b\s*", re.I)
_FULL_WORDS = re.compile(r"\b(ganze|vollst(ä|ae)ndige|komplette|ganzen|vollst(ä|ae)ndigen|kompletten)\s+"
                         r"(l(ö|oe)sung|l(ö|oe)sungsweg|rechnung|herleitung)|\bmusterl(ö|oe)sung\s+zeigen|"
                         r"\bfull solution\b", re.I)


def wants_full_solution(message: str) -> tuple[str, bool]:
    """'--loesung', '/loesung ...' oder 'zeig mir die ganze Lösung' -> (Nachricht ohne Schalter, True)."""
    full = False
    if _FULL_PREFIX.match(message):
        message, full = _FULL_PREFIX.sub("", message, count=1), True
    if _FULL_FLAG.search(message):
        message, full = _FULL_FLAG.sub("", message), True
    if _FULL_WORDS.search(message):
        full = True
    return message.strip(), full


class _Status(list):
    """Statuszeilen sammeln und sofort weiterreichen (Streaming)."""

    def __init__(self, callback=None):
        super().__init__()
        self.callback = callback

    def append(self, s):
        super().append(s)
        if self.callback:
            self.callback(s)


def slug_token(t: str) -> str:
    from ..config import slug
    return slug(t)
LANG_NAMES = {"de": "German (Swiss conventions: 'ss' instead of 'ß')", "en": "English"}
CONTEXT_BUDGET = 12_000   # Tokens Kursmaterial pro Cloud-Aufruf (v4)


@dataclass
class Turn:
    role: str      # "user" | "assistant"
    text: str
    images: list[str] = field(default_factory=list)              # Pfade angehängter Bilder (nur Web-App)
    docs: list[tuple[str, str]] = field(default_factory=list)   # angehängte Dokumente: (Name, Text)


MAX_CONTEXT_IMAGES = 6      # Bilder pro Aufruf: aktuelle Nachricht + frühere aus dem Chat
DOC_CONTEXT_CHARS = 60_000  # Text angehängter Dokumente pro Aufruf (neueste zuerst)


def _attach_label(t: Turn) -> str:
    parts = []
    if t.images:
        parts.append(f"{len(t.images)} image(s)")
    parts += [f"document '{n}'" for n, _ in t.docs]
    return f" [attached: {', '.join(parts)}]" if parts else ""


def chat_attachments(history: list[Turn], images: list[str] | None, docs: list[tuple[str, str]] | None
                     ) -> tuple[list[str], list[str], list[tuple[str, str]]]:
    """Anhänge, die im Kontext bleiben: (aktuelle Bilder, frühere Bilder, alle Dokumente).
    Frühere Bilder: die neuesten zuerst, bis MAX_CONTEXT_IMAGES erreicht ist."""
    cur = list(images or [])[:MAX_CONTEXT_IMAGES]
    earlier: list[str] = []
    for t in reversed(history):
        if t.role != "user":
            continue
        for p in reversed(t.images):
            if len(cur) + len(earlier) >= MAX_CONTEXT_IMAGES:
                break
            if p not in cur and p not in earlier and Path(p).is_file():
                earlier.append(p)
    earlier.reverse()
    all_docs = [d for t in history if t.role == "user" for d in t.docs] + list(docs or [])
    return cur, earlier, all_docs


def docs_section(docs: list[tuple[str, str]], budget: int = DOC_CONTEXT_CHARS) -> str:
    """Angehängte Dokumente als Prompt-Abschnitt; die neuesten zuerst ins Budget, gekürzt mit Hinweis."""
    if not docs:
        return ""
    kept: list[tuple[str, str, bool]] = []
    left = budget
    for name, text in reversed(docs):
        if left <= 500:
            kept.append((name, "", True))
            continue
        cut = len(text) > left
        kept.append((name, text[:left], cut))
        left -= min(len(text), left)
    parts = []
    for name, text, cut in reversed(kept):
        body = text if text else "(not included – too long for this request)"
        parts.append(f"### Document: {name}\n\n{body}" + ("\n\n[… truncated]" if cut and text else ""))
    return ("\n\n## Documents the student attached in this chat\n\nThe student attached these files earlier in "
            "this chat or with this message. Their extracted text is below: read it and use it to answer. Do not "
            "say you cannot open attachments.\n\n" + "\n\n".join(parts))


@dataclass
class Answer:
    text: str
    route: Route
    provider: str | None = None
    sources: list[ChunkRow] = field(default_factory=list)
    check: CheckResult = field(default_factory=lambda: CheckResult("none", ""))
    reference: str | None = None
    llm: LLMResult | None = None
    prompt: str | None = None
    status: list[str] = field(default_factory=list)
    prerendered: bool = False     # Skills liefern fertig formatierten Text
    names: dict[str, str] = field(default_factory=dict)   # Kurs-ID -> Name für Zitate
    course: Course | None = None  # Fach, in dem geantwortet wurde
    labels: list = field(default_factory=list)   # Material-Labels (AUFGABE, UNTERLAGE …) je Quelle

    def render(self, course_name: str | None = None) -> str:
        if self.prerendered:
            return self.text.strip()
        parts = [self.text.strip()]
        if self.sources:
            parts.append("---\n**Quellen**\n" + "\n".join(
                f"[{i}] {c.citation(self.names.get(c.course) or course_name)}"
                for i, c in enumerate(self.sources, 1)))
        footer = []
        if self.check.status != "none":
            footer.append(f"Geprüft: {self.check.badge}")
            if self.check.status == "pass":
                footer[0] += " (Prüfcode vom selben Modell)"
        elif not any(lab in {"UNTERLAGE", "DOKUMENT"} for lab in self.labels):
            footer.append("Geprüft: ungeprüft")
        if self.provider:
            footer.append(f"Modell: {self.provider}")
        if footer:
            parts.append(" · ".join(footer))
        return "\n\n".join(parts)


def _template(name: str) -> str:
    return (PROMPTS / name).read_text(encoding="utf-8")


def _fill(template: str, **values: str) -> str:
    # Kein str.format: LaTeX-Klammern im Material dürfen nicht stören.
    for k, v in values.items():
        template = template.replace("{" + k + "}", v)
    return template


def _format_chunk(n: int, c: ChunkRow, course_name: str | dict, label: str | None = None) -> str:
    name = course_name.get(c.course, c.course) if isinstance(course_name, dict) else course_name
    head = f"[{n}] " + (f"{label} " if label else "") + c.citation(name)
    if c.section:
        head += f"\n({c.section})"
    return f"### {head}\n{c.text.strip()}"


class Agent:
    def __init__(self, cfg: Config, *, providers: dict[str, Provider] | None = None,
                 encode: Callable | None = None, embedding_model: str | None = None,
                 store: Store | None = None, usage: UsageLog | None = None):
        self.cfg = cfg
        self.store = store or Store(cfg.db_path)
        self.usage = usage or UsageLog(cfg.data_dir / "usage.sqlite")
        self.providers: dict[str, Provider] = providers or {
            "codex": CodexProvider(model=cfg.models.codex_model),
            "claude": ClaudeProvider(model=cfg.models.claude_model)}
        self.encode = encode
        self.embedding_model = embedding_model
        from ..learner.model import LearnerStore
        self.learner = LearnerStore(cfg.data_dir / "learner.sqlite")

    @property
    def names(self) -> dict[str, str]:
        return {cid: c.name for cid, c in self.cfg.courses.items()}

    # ------------------------------------------------------------------ Material
    def _gather(self, course: Course, question: str, history: list[Turn],
                status: list[str]) -> tuple[list[tuple[ChunkRow, str | None]], str | None]:
        """Gibt [(Chunk, Label)] und eine Beschreibung des aufgelösten Verweises zurück."""
        picked: list[tuple[ChunkRow, str | None]] = []
        ref_desc = None
        plan_lookup = (lambda n: self.learner.plan_item(course.id, n)) if course.id else None
        ref = resolve(self.store, course.id, question, plan_lookup) if course.id else None
        hint = file_hint(question)
        if course.id and hint and (ref is None or not ref.chunks):
            # Datei beim Namen genannt, aber nicht im Index: nicht still auf eine frühere Aufgabe ausweichen
            status.append(f"Datei «{hint}» nicht im Index dieses Fachs gefunden")
            ref_desc = f"Datei '{hint}' nicht im Index"
        elif course.id and (ref is None or not ref.chunks) and history:
            # Folgefrage ("noch ein Tipp", "zeig die ganze Lösung"): Aufgabe aus dem Verlauf übernehmen
            for t in reversed(history):
                if t.role == "user":
                    prev = resolve(self.store, course.id, t.text, plan_lookup)
                    if prev and prev.chunks:
                        ref = prev
                        break
        if ref and ref.chunks and ref.kind in {"uebungsstunde", "datei"}:
            # Unterlage oder ganzes Dokument: erklären/beantworten, keine Tipp-Leiter, keine Musterlösung
            whole = ref.kind == "datei"
            lab = "DOKUMENT" if whole else "UNTERLAGE"
            name = ref.chunks[0].file_name
            secs = (f" (Aufgabe {ref.problem_no} dort nicht gefunden – ganzes Dokument)" if whole and ref.problem_no
                    else f", Abschnitte {ref.problem_no}" if ref.problem_no else " (ganz)")
            ref_desc = f"{'Datei' if whole else 'Übungsstunde'} '{name}'{secs}"
            used = 0
            for c in ref.chunks:
                if used + est_tokens(c.text) > CONTEXT_BUDGET - 2_000 and picked:
                    status.append(f"{name} gekürzt – für Details nach einzelnen Aufgaben fragen")
                    break
                picked.append((c, lab))
                used += est_tokens(c.text)
            status.append(f"{'Datei' if whole else 'Übungsstunde'} gefunden: {name}"
                          + (f" (Abschnitte {ref.problem_no})" if ref.problem_no else f", {len(picked)} Abschnitte"))
        elif ref and ref.chunks:
            ref_desc = f"{ref.kind} '{ref.file_pair_key}', Aufgabe {ref.problem_no}"
            status.append(f"Aufgabe gefunden: {ref.chunks[0].citation(course.name)}")
            picked += [(c, "AUFGABE") for c in ref.chunks]
            sols = self.store.solution_for(ref.chunks[0])
            if sols:
                status.append(f"Musterlösung gefunden: {sols[0].citation(course.name)}")
                picked += [(s, "MUSTERLÖSUNG") for s in sols]

        query = question
        if ref and ref.chunks and ref.kind in {"uebungsstunde", "datei"}:
            query = f"{question} " + " ".join((c.title or "") for c in ref.chunks[:4])
        elif ref and ref.chunks:
            # Mit dem Aufgabentext suchen, nicht mit "Serie 3 Aufgabe 1".
            first = ref.chunks[0]
            query = f"{first.title or ''} {first.text[:600]}"
        elif history and len(question.split()) < 8:
            prev = [t.text for t in history if t.role == "user"][-1:]
            query = " ".join(prev + [question])
        status.append("Suche im Kursmaterial …")
        hits = search(self.store, query, course=course.id or None, top_k=self.cfg.retrieval.top_k,
                      final_k=self.cfg.retrieval.final_k + 3, embedding_model=self.embedding_model,
                      encode=self.encode, semantic_weight=self.cfg.retrieval.semantic_weight,
                      keyword_weight=self.cfg.retrieval.keyword_weight)
        have = {c.id for c, _ in picked}
        used = sum(est_tokens(c.text) for c, _ in picked)
        for h in hits:
            if h.chunk.id in have:
                continue
            if used + est_tokens(h.chunk.text) > CONTEXT_BUDGET:
                break
            picked.append((h.chunk, None))
            have.add(h.chunk.id)
            used += est_tokens(h.chunk.text)
            if sum(1 for _, lab in picked if lab is None) >= self.cfg.retrieval.final_k:
                break
        return picked, ref_desc

    # ------------------------------------------------------------------ Prompt
    def hints_mode(self, course: Course, r: Route, picked, full: bool) -> bool:
        """Tipps statt Lösung: bei Aufgaben (Verweis oder Rechen-/Beweisauftrag), ausser ganze Lösung gewünscht."""
        if full or course.solution_mode == "full":
            return False
        if any(lab in {"UNTERLAGE", "DOKUMENT"} for _, lab in picked):
            return False                 # Unterlagen/ganze Dokumente: Frage beantworten, keine Tipp-Leiter
        is_problem = any(lab == "AUFGABE" for _, lab in picked) or r.rule == "R4"
        return is_problem

    def build_prompt(self, course: Course, r: Route, picked, history: list[Turn], hints: bool = False) -> str:
        has_solution = any(lab == "MUSTERLÖSUNG" for _, lab in picked)
        if hints:
            policy = _template("hints.md") + ("\nThe official solution (marked MUSTERLÖSUNG) is included only so that "
                                              "your hints are correct. Never reveal it." if has_solution else "")
        elif has_solution:
            policy = ("Solution policy: an official solution is included (marked MUSTERLÖSUNG). Treat it as the "
                      "reference for correctness, but explain in your own words with all steps, so the student "
                      "understands why each step holds. If you believe the official solution contains an error, "
                      "say so explicitly and explain why.")
        else:
            policy = ("Solution policy: no official solution is available for this question. Work carefully, "
                      "check limits, units and signs yourself.")
        if any(lab == "DOKUMENT" for _, lab in picked):
            policy += ("\n\nThe student asks about a whole document by name (marked DOKUMENT; its content is "
                       "included as far as it fits). Answer their question about this document directly – e.g. give "
                       "an overview, priorities or an assessment of each problem as asked. Do not solve the "
                       "problems unless asked. Do not claim the document is missing when DOKUMENT excerpts are "
                       "present.")
        if any(lab == "UNTERLAGE" for _, lab in picked):
            policy += ("\n\nThe student asks about specific sections of a tutorial-session handout (marked UNTERLAGE; "
                       "all requested sections are included). Explain exactly those sections in their order: what "
                       "each one sets out to show, the key idea and each formula with what its symbols mean, and how "
                       "it connects to the previous section. Do not claim that parts are missing when they are "
                       "marked UNTERLAGE.")
        verify = r.tool_verify and not hints and not any(lab in {"UNTERLAGE", "DOKUMENT"} for _, lab in picked)
        check = _template("check_block.md") if verify else ""
        hist = ""
        if history:
            lines = [f"**{'Student' if t.role == 'user' else 'Assistant'}:** {t.text[:1500]}{_attach_label(t)}"
                     for t in history[-6:]]
            hist = "## Conversation so far (for context)\n\n" + "\n\n".join(lines)
        context = "\n\n".join(_format_chunk(i, c, self.names, lab) for i, (c, lab) in enumerate(picked, 1)) \
            or "(no matching course material found)"
        cname = course.name if course.id else "several ETH courses (D-ITET); the excerpts show which course they come from"
        return _fill(_template("answer.md"), course_name=cname,
                     output_language_name=LANG_NAMES.get(course.output_language, course.output_language),
                     solution_policy=policy, check_instructions=check, question=r.question,
                     history_section=hist, context=context)

    # ------------------------------------------------------------------ Fach
    def course_list(self, current: Course | None = None) -> str:
        files = {}
        for row in self.store.files():
            files[row["course"]] = files.get(row["course"], 0) + 1
        lines = ["**Fächer** (wechseln mit `/<kürzel>`, alle Fächer: `/alle`)", "",
                 "| Fach | Semester | Kürzel | Dateien im Index |", "|---|---|---|---|"]
        from ..config import auto_aliases, semester_key
        for c in sorted(self.cfg.courses.values(), key=lambda c: (semester_key(c.semester), c.name), reverse=True):
            al = sorted(set(c.aliases) | {a for a in auto_aliases(c.name) if self.cfg.resolve_course(a) is c},
                        key=len)[:3]
            mark = " ← aktiv" if current is not None and current.id == c.id else ""
            lines.append(f"| {c.name}{mark} | {c.semester or '–'} | {', '.join('/' + a for a in al)} | "
                         f"{files.get(c.id, 0)} |")
        return "\n".join(lines)

    def _course_from_token(self, token: str) -> Course | None:
        if slug_token(token) in {"alle", "all"}:
            return ALL_COURSES
        return self.cfg.resolve_course(token)

    def select_course(self, message: str, history: list[Turn], course_id: str | None
                      ) -> tuple[Course, str, Answer | None]:
        """Fach bestimmen: '/physik ...' in dieser Nachricht, sonst letzter Wechsel im Verlauf,
        sonst --course / default_course, sonst alle Fächer."""
        r0 = Route("FACH", "fach", message)
        m = _COURSE_PREFIX.match(message)
        if m and m.group(1).lower() in {"kurse", "faecher", "fächer", "fach", "courses"}:
            current, _, _ = self.select_course("", history, course_id)
            return current, "", Answer(self.course_list(current), r0, prerendered=True)
        if m and m.group(1).lower() not in SKILLS:
            c = self._course_from_token(m.group(1))
            if c is None:
                return ALL_COURSES, "", Answer(
                    f"Unbekanntes Fach oder Befehl `/{m.group(1)}`.\n\n" + self.course_list(), r0, prerendered=True)
            rest = message[m.end():].strip()
            if not rest:
                txt = (f"Fach gewechselt: **{c.label}**. Frag los." if c.id
                       else "Suche jetzt wieder in **allen Fächern**.")
                if c.id:
                    from ..skills.termine import countdown_line
                    cd = countdown_line(self, c.id)
                    if cd:
                        txt += "\n\n" + cd + " · `/lernplan` zeigt, was du bis dahin lösen solltest."
                return c, "", Answer(txt, r0, prerendered=True)
            return c, rest, None
        if course_id:
            return self.cfg.courses[course_id], message, None
        for t in reversed(history):
            if t.role != "user":
                continue
            hm = _COURSE_PREFIX.match(t.text)
            if hm and hm.group(1).lower() not in SKILLS:
                c = self._course_from_token(hm.group(1))
                if c is not None:
                    return c, message, None
        if self.cfg.default_course and self.cfg.default_course in self.cfg.courses:
            return self.cfg.courses[self.cfg.default_course], message, None
        if len(self.cfg.courses) == 1:
            return next(iter(self.cfg.courses.values())), message, None
        return ALL_COURSES, message, None

    # ------------------------------------------------------------------ Ablauf
    def _call(self, name: str, prompt: str, r: Route, status: list[str],
              images: list[str] | None = None) -> LLMResult:
        p = self.providers[name]
        effort = None
        if name == "codex":
            effort = (self.cfg.models.codex_effort_hard if r.rule in {"R4", "R6"}
                      else self.cfg.models.codex_effort_default)
        status.append(f"{name} arbeitet …" + (f" (Denkaufwand: {effort})" if effort else ""))
        imgs = images if (images and getattr(p, "supports_images", False)) else None
        res = p.complete(prompt, timeout=self.cfg.models.timeout_s, effort=effort, images=imgs)
        self.usage.record(res, skill=r.skill or "answer", rule=r.rule, prompt_tokens_est=est_tokens(prompt))
        return res

    def handle(self, message: str, *, course_id: str | None = None, history: list[Turn] | None = None,
               on_status: Callable[[str], None] | None = None, images: list[str] | None = None,
               docs: list[tuple[str, str]] | None = None) -> Answer:
        holder: dict = {}
        m = _COURSE_PREFIX.match(message)
        start = f"/{m.group(1).lower()}" if m and m.group(1).lower() in SKILLS else "Frage"
        with self.usage.request(start) as rid:
            ans = self._handle(message, course_id=course_id, history=history, on_status=on_status, images=images,
                               docs=docs, holder=holder)
        ans.names = self.names
        ans.course = holder.get("course")
        try:
            r = ans.route
            fallback = (f"/{r.skill}" if r.skill else "Fachwechsel" if r.rule == "FACH" else start)
            self.usage.finish_request(rid, fallback=fallback, course=ans.course.id if ans.course else None)
        except Exception:        # Protokoll darf nie eine Antwort verhindern
            pass
        return ans

    def _handle(self, message: str, *, course_id: str | None, history: list[Turn] | None,
                on_status: Callable[[str], None] | None, images: list[str] | None, holder: dict,
                docs: list[tuple[str, str]] | None = None) -> Answer:
        history = history or []
        images, earlier_images, all_docs = chat_attachments(history, images, docs)
        status = _Status(on_status)

        # Laufende Lektion? (letzte Agenten-Antwort enthielt "Lernen #l · Schritt n")
        from ..skills import diagnose as dg
        from ..skills import learn as ln
        pend = ln.pending_lesson(history)
        if pend is not None and message.strip():
            lid, step = pend
            low = message.lstrip()
            text = cid = None
            if _STOP.match(low):
                text, cid = ln.stop(self, lid)
            elif _PLAN.match(low):
                lesson = self.learner.get_lesson(lid)
                text, cid = ln.plan_view(self, lid), (lesson["course"] if lesson else None)
            elif _SKIP.match(low):
                text, cid = ln.answer(self, lid, step, "", status.append, skip=True)
            elif not low.startswith(("/", "!", "@")):
                text, cid = ln.answer(self, lid, step, message, status.append)
            if text is not None:
                holder["course"] = self.cfg.courses.get(cid) if cid else None
                return Answer(text, Route("LEARN", "skill", message, skill="learn"), status=list(status),
                              prerendered=True)

        # Laufende Diagnose? (letzte Agenten-Antwort enthielt "Diagnose #d · Frage n")
        pend = dg.pending_diagnosis(history)
        if pend is not None and message.strip():
            did, qn = pend
            low = message.lstrip()
            text = cid = None
            if _STOP.match(low):
                text, cid = dg.stop(self, did)
            elif _SKIP.match(low):
                text, cid = dg.answer(self, did, qn, "", status.append, skip=True)
            elif not low.startswith(("/", "!", "@")):
                text, cid = dg.answer(self, did, qn, message, status.append)
            if text is not None:
                holder["course"] = self.cfg.courses.get(cid) if cid else None
                return Answer(text, Route("DIAGNOSE", "skill", message, skill="diagnose"), status=list(status),
                              prerendered=True)

        # Antwort auf eine Rückfrage? (letzte Agenten-Antwort enthielt "Rückfrage #n", keine neue /Anweisung)
        from ..skills.probe import pending_probe, run_probe_answer
        pid = pending_probe(history)
        if pid is not None and message.strip() and not message.lstrip().startswith(("/", "!", "@")):
            status = _Status(on_status)
            text, cid = run_probe_answer(self, pid, message, status.append)
            holder["course"] = self.cfg.courses.get(cid) if cid else None
            return Answer(text, Route("PROBE", "probe", message), status=list(status), prerendered=True)

        # Antwort auf die /check-Rückfrage "Welche Aufgabe?" ("1 e") -> vollständiger /check-Befehl
        from ..skills.check import check_continuation
        cont = check_continuation(message, history)
        if cont is not None:
            status.append("Fortsetzung von /check: " + cont.splitlines()[0])
            message = cont

        course, message, early = self.select_course(message, history, course_id)
        holder["course"] = course
        if early is not None:
            return early
        from ..skills import termine as tm
        if not message.lstrip().startswith(("/", "!", "@")) and tm.looks_like_exam(message):
            text = tm.add_from_text(self, course, message, status.append)
            return Answer(text, Route("TERMIN", "skill", message, skill="termin"), status=list(status),
                          prerendered=True)
        message, full = wants_full_solution(message)
        r = route(message)
        if r.skill == "check" and full:
            r.question += " --loesung"     # /check wertet den Schalter selbst aus
        if r.provider == "skill":
            if r.skill == "help":
                return Answer(HELP, r)
            if r.skill in {"verbrauch", "usage", "kosten"}:
                from ..llm.usage import parse_days
                return Answer(self.usage.report(parse_days(r.question)), r, prerendered=True)
            if r.skill in {"lernkarte", "mindmap", "karte"}:
                if not course.id:
                    return Answer("Für die Lernkarte bitte zuerst ein Fach wählen, z. B. `/physik`. Alle Fächer: "
                                  "`/kurse`.", r)
                from ..learner.render import render_map
                from ..skills.check import ensure_skeleton
                ensure_skeleton(self, course.id)
                return Answer(render_map(self.learner, course.id, course.name, r.question), r, prerendered=True)
            if r.skill == "diagnose":
                if not course.id:
                    return Answer("Für `/diagnose` bitte zuerst ein Fach wählen, z. B. `/physik`. Alle Fächer: "
                                  "`/kurse`.", r)
                text = dg.start(self, course, r.question, status.append)
                return Answer(text, r, status=list(status), prerendered=True)
            if r.skill == "termine":
                return Answer(tm.command(self, course, r.question, status.append), r, status=list(status),
                              prerendered=True)
            if r.skill == "termin":
                text = tm.add_from_text(self, course, r.question, status.append) if r.question else \
                    "Beispiel: `/termin Midterm am 12.12.2026, Stoff: Faltung, LTI-Systeme`"
                return Answer(text, r, status=list(status), prerendered=True)
            if r.skill in {"lernplan", "uebungsplan", "übungsplan"}:
                if not course.id:
                    return Answer("Für den Lernplan bitte zuerst ein Fach wählen, z. B. `/sst`.", r)
                from ..skills import lernplan as lp
                return Answer(lp.command(self, course, r.question, status.append), r, status=list(status),
                              prerendered=True)
            if r.skill in {"learn", "lernen"}:
                if not course.id:
                    return Answer("Für `/learn` bitte zuerst ein Fach wählen, z. B. `/physik`. Alle Fächer: "
                                  "`/kurse`.", r)
                text = ln.start(self, course, r.question, status.append)
                return Answer(text, r, status=list(status), prerendered=True)
            if r.skill in {"stop", "abbrechen", "ende"}:
                lid = self.learner.open_lesson_for(course.id) if course.id else None
                if lid is not None:
                    return Answer(ln.stop(self, lid)[0], r, prerendered=True)
                did = self.learner.open_diagnosis_for(course.id) if course.id else None
                if did is None:
                    return Answer("Gerade läuft keine Diagnose oder Lektion.", r, prerendered=True)
                return Answer(dg.stop(self, did)[0], r, prerendered=True)
            if r.skill == "plan":
                lid = self.learner.open_lesson_for(course.id) if course.id else None
                if lid is None:
                    return Answer("Gerade läuft keine Lektion. Starten mit `/learn <thema>`.", r, prerendered=True)
                return Answer(ln.plan_view(self, lid), r, prerendered=True)   # setzt die Lektion fort
            if r.skill == "weiter":
                return Answer("Rückfrage übersprungen.", r, prerendered=True)
            if r.skill == "check":
                if not course.id:
                    return Answer("Für `/check` bitte zuerst ein Fach wählen, z. B. `/physik`. Alle Fächer: `/kurse`.",
                                  r)
                from ..skills.check import run_check
                rep = run_check(self, r.question, course_id=course.id, images=images or earlier_images,
                                on_status=status.append)
                return Answer(rep.render(course.name), r, provider=rep.grader, sources=rep.sources,
                              status=list(status), prerendered=True)
            return Answer(f"`/{r.skill}` ist noch nicht gebaut (kommt in Phase 3–6).", r)
        if not r.question:
            return Answer("Bitte eine Frage eingeben.", r)

        if course.id:
            status.append(f"Fach: {course.label}")
        picked, ref_desc = self._gather(course, r.question, history, status)
        if ref_desc and ref_desc.endswith("nicht im Index"):
            r = replace(r, question=r.question + (
                f"\n\n(Note from the agent: the file {ref_desc.split(chr(39))[1]!r} named by the student is NOT in "
                "the index of this course. Say so in one sentence, suggest checking the OneDrive sync with "
                "`eth-agent files`, and answer only what the excerpts below allow.)"))
        hints = self.hints_mode(course, r, picked, full)
        if hints:
            status.append("Tipp-Modus (ganze Lösung: --loesung)")
        prompt = self.build_prompt(course, r, picked, history, hints=hints)
        main = [c for c, lab in picked if lab in {"AUFGABE", "UNTERLAGE", "DOKUMENT"}]
        figs = page_images(self.cfg, course, main, max_pages=3) if (main and course.id) else []
        if figs:
            prompt += figure_note(len(figs))
            status.append(f"{len(figs)} Seite(n) mit Abbildung angehängt")
            images = figs + list(images or [])
        if all_docs:
            prompt += docs_section(all_docs)
            status.append(f"{len(all_docs)} Dokument(e) im Kontext")
        if earlier_images:
            prompt += (f"\n\n(Also attached to this request: {len(earlier_images)} image(s) the student attached "
                       "earlier in this chat, after the images of this message. Use them when the question refers to "
                       "them.)")
            status.append(f"{len(earlier_images)} frühere(s) Bild(er) aus dem Chat")
            images = list(images or []) + earlier_images
        n_now = len(images or []) - len(figs) - len(earlier_images)
        if n_now > 0:
            prompt += (f"\n\n(The student attached {n_now} image(s) to this message – usually their own "
                       "handwritten work or the problem sheet. The images are attached to this request: read them "
                       "carefully and refer to what they show.)")
            status.append(f"{n_now} Bild(er) angehängt")

        order = [r.provider] + [p for p in ("codex", "claude") if p != r.provider]
        if images and r.rule != "R1":      # nur Codex kann Bilder lesen
            order = sorted(order, key=lambda n: not getattr(self.providers.get(n), "supports_images", False))
        missing = [p for p in order if p not in self.providers or not self.providers[p].available()]
        for p in missing:
            status.append(f"{p} nicht installiert – übersprungen")
        order = [p for p in order if p not in missing]
        if not order:
            return Answer("Weder `codex` noch `claude` ist installiert/angemeldet.", r, prompt=prompt,
                          status=list(status))
        res = None
        for name in order:
            res = self._call(name, prompt, r, status, images=images)
            if res.ok:
                break
            why = "Limit erreicht" if res.rate_limited else f"Fehler: {(res.error or '')[:200]}"
            status.append(f"{name} fehlgeschlagen ({why})")
            if r.rule == "R1":   # ausdrücklich gewähltes Modell: nicht stillschweigend wechseln
                break
        assert res is not None
        if not res.ok:
            return Answer(f"Keine Antwort erhalten. {res.error or ''}".strip(), r, provider=res.provider,
                          sources=[c for c, _ in picked], llm=res, prompt=prompt, status=list(status))

        text, chk = res.text, CheckResult("none", "")
        if r.tool_verify and not hints and not any(lab in {"UNTERLAGE", "DOKUMENT"} for _, lab in picked):
            text, chk = check_answer(res.text)
            if chk.status != "none":
                status.append(f"Prüfcode: {chk.badge}")
        return Answer(text, r, provider=res.provider, sources=[c for c, _ in picked], check=chk,
                      reference=ref_desc, llm=res, prompt=prompt, status=list(status),
                      labels=[lab for _, lab in picked])


HELP = """**ETH-Agent – Befehle**

- Einfach fragen, z. B. *Erkläre den Tunneleffekt* oder *Löse Serie 3 Aufgabe 1*.
- `@codex …` / `@claude …` – Modell erzwingen.
- Verweise wie *Serie 4 Aufgabe 3*, *Prüfung Aug 2025 Aufgabe 4*, *Prüfung HS2022 Aufgabe 2* holen die Aufgabe
  und (falls vorhanden) die Musterlösung direkt aus dem Material.
- `/check Serie 3 Aufgabe 1` und darunter dein Lösungsweg: Korrektur mit Punkteschätzung, erstem Fehler und
  Hinweis. Eigene Aufgabe: Aufgabentext, dann eine Zeile `---`, dann dein Versuch. `--loesung` zeigt die Lösung.
- **Aufgaben:** Standardmässig gibt es zuerst **Tipps** (Ansatz, erster Schritt, typische Falle). *noch ein Tipp*
  geht eine Stufe weiter. Die ganze Lösung mit `--loesung` am Ende oder `/loesung Serie 3 Aufgabe 1`.
- **Fach wählen:** `/physik`, `/analysis`, `/sst` … (gilt für den ganzen Chat). `/kurse` zeigt alle Fächer und
  Kürzel, `/alle` sucht wieder in allen Fächern. Auch kombinierbar: `/physik Erkläre den Tunneleffekt`.
- **Lernkarte:** `/lernkarte` zeigt pro Fach, welche Themen sitzen, wackeln oder fehlen (wird mit jedem `/check`
  genauer). `/lernkarte voll` oder `/lernkarte <thema>` für Details. Stellt der Agent eine **Rückfrage** zu
  deinem Gedankengang, antworte einfach in der nächsten Nachricht (`/weiter` überspringt).
- **Diagnose:** `/diagnose` stellt bis zu 8 kurze, gezielte Fragen über das Fach (`/diagnose tunneling` nur zu
  einem Thema, `/diagnose 5` mit 5 Fragen). Antworte mit Buchstabe oder eigenen Worten plus kurzem Warum;
  «weiss nicht» ist erlaubt und hilfreich. `/weiter` überspringt eine Frage, `/stop` beendet mit Fazit.
- **Lernen:** `/learn <thema>` schliesst eine Lücke Schritt für Schritt (ohne Thema: die dringendste Schwäche der
  Lernkarte). Zuerst ein Plan mit Prüfungsziel, dann pro Nachricht ein Denkschritt mit Vorhersage oder
  Kontrollfrage. Zwischendurch eigene Fragen stellen ist erlaubt. `/plan` zeigt den Plan, `/weiter` überspringt,
  `/stop` beendet.
- Tipp für `/check`, `/diagnose` und `/learn`: Gedankengang mitschreiben und `Sicherheit: 70%` angeben – beides
  macht die Karte genauer.
- **Termine:** Schreib einfach «Ich habe am 12.12. den Midterm, Stoff: Faltung, LTI-Systeme» (oder `/termin …`).
  `/termine` zeigt alle mit Countdown, `/termine löschen <nr>` entfernt einen. `/diagnose`, `/learn` und
  `/lernplan` richten sich dann nach dem Stoff des nächsten Termins.
- **Lernplan:** `/lernplan` erstellt eine priorisierte Liste mit Aufgaben aus deinen Serien, Übungsskripten und
  alten Prüfungen bis zum Termin (P1, P2 …). `/check P3` korrigiert und hakt ab, `P3 Tipp` gibt Tipps,
  `/lernplan neu` plant neu.
- **Verbrauch:** `/verbrauch` zeigt Cloud-Aufrufe und Tokens der letzten 7 Tage pro Modell, Befehl und Tag
  (`/verbrauch heute`, `/verbrauch 30`).
- Geplant: `/practice`.
"""
