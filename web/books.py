# Author: joelsnl and Anthropic Claude
"""Task bodies for server mode: Single, Multi, Library updates and Resume.

Each body runs on the task thread and calls ``core.tasks`` (the same code the
desktop workers run), so a book built from a phone lands in the same books
folder and Library as one built at the PC.
"""

from __future__ import annotations

import dataclasses
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from core import tasks as core_tasks
from core.atomic_io import atomic_write_json
from core.download_job import (
    book_job,
    clear_job,
    entries_from_job,
    job_chapter_urls,
    job_display_title,
    library_update_all_job,
    load_job,
    multi_job,
    novels_from_job,
    save_job,
    single_from_job,
)
from core.download_runner import (
    completion_has_warnings,
    downloads_folder,
    epub_path,
    format_completion_notes,
    library_epub_path,
)
from web.options import job_options
from web.preview import Preview, PreviewError, build_preview, translate_preview
from web.tasks import Busy, TaskContext, TaskManager

MAX_MULTI = 50


def shelved_note(store, url: str, title: str):
    """What the Add pages show when a looked-up book was shelved before, else None.

    Matches the link, or the original title (the same novel on another site).
    """
    entry = store.find_shelved(url, title)
    if entry is None:
        return None
    return {
        "title": entry.translated_title or entry.title or entry.source_url,
        "at": float(entry.shelved_at or 0),
        "same_link": entry.source_url == (url or "").strip(),
    }


def shelved_line(note: dict) -> str:
    when = time.strftime("%d %b %Y", time.localtime(note["at"])) if note.get("at") else ""
    where = "" if note.get("same_link") else " (same title, another site)"
    return f"You shelved “{note['title']}”{' on ' + when if when else ''}{where}."


def _flagged(chapters, titles) -> List[int]:
    wanted = set(titles or [])
    return [pos for pos, ch in enumerate(chapters) if ch.title in wanted]


def _single_result(ctx: TaskContext, result, chapters) -> Dict[str, Any]:
    notes = format_completion_notes(
        result.failed, result.warnings, result.polish_cancelled, result.heuristic,
    )
    flagged_titles = list(result.failed) + [t for t, _n in result.warnings] + list(result.heuristic)
    file = ctx.offer_file(result.path)
    return {
        "files": [file] if file else [],
        "notes": notes,
        "warnings": completion_has_warnings(notes),
        "flagged": _flagged(chapters, flagged_titles),
        "translated": bool(ctx.task.result.get("translated")),
    }


# ----------------------------------------------------------------------
# Single
# ----------------------------------------------------------------------


def start_single(manager: TaskManager, preview: Preview, chapter_from: int, chapter_to: int):
    session = manager.session
    options = job_options(session.settings)
    chapters = [dataclasses.replace(ch) for ch in preview.chapters[chapter_from - 1:chapter_to]]
    info = dataclasses.replace(preview.info)
    translated_title = (preview.title_en or None) if options["translate"] else None
    out = library_epub_path(session.library_store, translated_title or info.title,
                            info.source_url, options.get("output_dir", ""))
    job = book_job("single", info, chapters, out, options, translated_title=translated_title or "")
    label = translated_title or info.title or "Novel"
    return _start_single_job(manager, preview.parser, info, chapters, out, translated_title, job,
                             label=label)


def _start_single_job(manager, parser, info, chapters, out, translated_title, job, *, label):
    session = manager.session
    options = job.get("options") or job_options(session.settings)

    def body(ctx: TaskContext) -> Dict[str, Any]:
        ctx.task.update(result={"translated": bool(options.get("translate"))})
        session.control.active_job = job
        save_job(job, session.data_dir)
        result = core_tasks.run_single(
            session, parser, info, chapters, out, translated_title, options,
            emit=ctx.emit, detail=ctx.detail,
        )
        return _single_result(ctx, result, chapters)

    return manager.start("single", label, body, chapters=len(chapters))


# ----------------------------------------------------------------------
# Multi
# ----------------------------------------------------------------------


def start_lookup(manager: TaskManager, urls: List[str], store, *, preview_builder=build_preview,
                 preview_translator=translate_preview):
    rows = [{"url": u, "status": "Waiting", "preview_id": "", "title": "", "title_en": "",
             "chapters": 0, "error": "", "shelved": None} for u in urls]
    session = manager.session
    store_lib = session.library_store

    def body(ctx: TaskContext) -> Dict[str, Any]:
        total = len(urls)
        for i, url in enumerate(urls):
            if session.control.cancel_requested:
                return {"cancelled": True}
            ctx.task.update(phase="looking", novel=i, novels=total,
                            message=f"Reading {i + 1}/{total}: {url[:60]}",
                            fraction=i / max(total, 1))
            ctx.task.set_row(i, status="Reading…")
            try:
                item = preview_builder(url)
            except PreviewError as exc:
                ctx.task.set_row(i, status="Failed", error=exc.detail or exc.code)
                continue
            except Exception as exc:
                ctx.task.set_row(i, status="Failed", error=" ".join(str(exc).split())[:160])
                continue
            if job_options(session.settings)["translate"]:
                preview_translator(item, cache=session.cache)
            store.put(item)
            shelved = shelved_note(store_lib, item.info.source_url or item.url, item.info.title)
            # A shelved book is not built with the rest; Add a book can still build it.
            ctx.task.set_row(
                i, status="Shelved" if shelved else "Ready", preview_id=item.id,
                title=item.info.title, title_en=item.title_en, chapters=len(item.chapters),
                shelved=shelved, error=shelved_line(shelved) if shelved else "",
            )
        ready = sum(1 for r in ctx.task.rows if r.get("status") == "Ready")
        return {"ready": ready, "total": total}

    return manager.start("lookup", f"Reading {len(urls)} links", body, rows=rows, novels=len(urls))


def start_multi(manager: TaskManager, previews: List[Preview]):
    session = manager.session
    options = job_options(session.settings)
    novels = []
    for p in previews:
        translated = (p.title_en or "") if options["translate"] else ""
        novels.append({
            "url": p.url,
            "parser": p.parser,
            "info": dataclasses.replace(p.info),
            "chapters": [dataclasses.replace(ch) for ch in p.chapters],
            "status": "fetched",
            "translated_title": translated,
        })
    return _start_multi_job(manager, novels, multi_job(novels, options))


def _start_multi_job(manager, novels, job):
    session = manager.session
    options = job.get("options") or job_options(session.settings)
    rows = [
        {"title": n.get("translated_title") or n["info"].title, "chapters": len(n["chapters"]),
         "status": "Queued", "url": n["url"]}
        for n in novels
    ]

    def body(ctx: TaskContext) -> Dict[str, Any]:
        ctx.task.update(result={"translated": bool(options.get("translate"))})
        session.control.active_job = job
        save_job(job, session.data_dir)
        result = core_tasks.run_multi(
            session, novels, options,
            emit=ctx.emit,
            on_novel_status=lambda i, text, _c: ctx.task.set_row(i, status=text),
            detail=ctx.detail,
        )
        files = [f for f in (ctx.offer_file(p["path"]) for p in result.previews) if f]
        return {
            "files": files,
            "notes": result.summary,
            "warnings": completion_has_warnings(result.summary),
            "translated": bool(options.get("translate")),
        }

    return manager.start("multi", f"Multi-download ({len(novels)} novels)", body,
                         rows=rows, novels=len(novels))


# ----------------------------------------------------------------------
# Library updates
# ----------------------------------------------------------------------


def start_library_update(manager: TaskManager, entry):
    session = manager.session
    options = job_options(session.settings)
    display = entry.translated_title or entry.title or "Novel"

    def body(ctx: TaskContext) -> Dict[str, Any]:
        ctx.task.update(phase="checking", result={"translated": bool(options.get("translate"))})
        result = core_tasks.run_library_update(
            session, entry, options, emit=ctx.emit, detail=ctx.detail,
        )
        if result.up_to_date:
            return {"notes": f"No new chapters for {result.display}.", "up_to_date": True,
                    "files": []}
        file = ctx.offer_file(result.path)
        return {
            "notes": result.message,
            "warnings": completion_has_warnings(result.message),
            "files": [file] if file else [],
            "translated": bool(options.get("translate")),
        }

    return manager.start("library_update", f"Update — {display}", body)


def start_library_update_many(manager: TaskManager, entries: list, *, label: str = "Update All",
                              job: Optional[dict] = None):
    session = manager.session
    options = (job or {}).get("options") or job_options(session.settings)
    job = job or library_update_all_job(entries, options)
    rows = [{"title": e.translated_title or e.title or e.source_url, "status": "Queued",
             "url": e.source_url} for e in entries]

    def body(ctx: TaskContext) -> Dict[str, Any]:
        ctx.task.update(result={"translated": bool(options.get("translate"))})
        session.control.active_job = job
        save_job(job, session.data_dir)

        def detail(info):
            ctx.detail(info)
            idx = int(info.get("novel", 0))
            for i in range(len(ctx.task.rows)):
                if i < idx and ctx.task.rows[i].get("status") in ("Queued", "Updating"):
                    ctx.task.set_row(i, status="Finished")
            ctx.task.set_row(idx, status="Updating")

        summary = core_tasks.run_library_update_all(
            session, entries, options, emit=ctx.emit, label=label, detail=detail,
        )
        if summary.endswith("cancelled"):
            return {"cancelled": True, "notes": summary}
        for i in range(len(ctx.task.rows)):
            if ctx.task.rows[i].get("status") in ("Queued", "Updating"):
                ctx.task.set_row(i, status="Finished")
        files = []
        for e in entries:
            fresh = session.library_store.get_library_entry(e.source_url)
            if fresh and fresh.output_path:
                f = ctx.offer_file(fresh.output_path)
                if f:
                    files.append(f)
        return {"notes": summary, "warnings": completion_has_warnings(summary), "files": files,
                "translated": bool(options.get("translate"))}

    return manager.start("library_update_all", label, body, rows=rows, novels=len(entries))


# ----------------------------------------------------------------------
# Resume
# ----------------------------------------------------------------------


def resume_payload(data_dir) -> Optional[Dict[str, Any]]:
    job = load_job(data_dir)
    if not job:
        return None
    return {"kind": job.get("kind") or "", "title": job_display_title(job),
            "status": job.get("status") or ""}


class ResumeError(Exception):
    pass


def start_resume(manager: TaskManager):
    session = manager.session
    job = load_job(session.data_dir)
    if not job:
        raise ResumeError("There is no unfinished download.")
    kind = job.get("kind")
    if kind == "single":
        resumed = single_from_job(job)
        if resumed is None:
            raise ResumeError("Saved download incomplete")
        _url, parser, info, chapters = resumed
        translated = job.get("translated_title") or None
        out = job.get("output_path") or epub_path(
            downloads_folder((job.get("options") or {}).get("output_dir", "")),
            translated or info.title,
        )
        return _start_single_job(manager, parser, info, chapters, out, translated, job,
                                 label=translated or info.title)
    if kind == "multi":
        novels = novels_from_job(job)
        if not novels:
            clear_job(session.data_dir)
            raise ResumeError("No unfinished novels left")
        return _start_multi_job(manager, novels, job)
    if kind == "library_update":
        entry = session.library_store.get_library_entry(job.get("source_url") or "")
        if not entry:
            raise ResumeError("Library entry missing. Try Update from Library.")
        return start_library_update(manager, entry)
    if kind == "library_update_all":
        entries = entries_from_job(job, session.library_store)
        if not entries:
            clear_job(session.data_dir)
            raise ResumeError("No unfinished library novels")
        return start_library_update_many(manager, entries, job=job)
    clear_job(session.data_dir)
    raise ResumeError(f"Unknown job type: {kind}")


AUTO_RESUME_TRIES = 3
AUTO_RESUME_FILE = "auto_resume.json"


def _auto_resume_path(data_dir) -> Path:
    return Path(data_dir) / AUTO_RESUME_FILE


def forget_auto_resume(data_dir) -> None:
    """Start the no-progress count over (the job ended, or a person resumed it)."""
    try:
        _auto_resume_path(data_dir).unlink()
    except OSError:
        pass


def _job_progress(job: Dict[str, Any], cache) -> List[int]:
    units = job.get("novels") or job.get("entries") or []
    done = sum(1 for u in units if u.get("done"))
    urls = job_chapter_urls(job)
    cached = cache.count_cached_urls(urls) if cache is not None and urls else 0
    return [done, int(cached)]


def auto_resume_on_start(manager: TaskManager, log=print):
    """Headless start: pick a download that a restart interrupted back up, with nobody at a
    browser to press Resume (a RAM watchdog reboot, a crash, an app update, a power cut).

    A download the person paused stays paused. A job that hangs or crashes the server would
    otherwise come back on every restart, so after AUTO_RESUME_TRIES automatic starts in a
    row with no new cached chapter or finished book it is left for the Resume banner.
    """
    session = manager.session
    job = load_job(session.data_dir)
    if not job:
        forget_auto_resume(session.data_dir)
        return None
    title = job_display_title(job)
    if job.get("user_paused"):
        log(f"Saved download is paused: {title}. Resume it from the app.")
        return None
    path = _auto_resume_path(session.data_dir)
    progress = _job_progress(job, session.cache)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    tries = int(state.get("tries") or 0) if state.get("progress") == progress else 0
    if tries >= AUTO_RESUME_TRIES:
        log(f"Not resuming {title} again: {tries} automatic resumes made no progress. "
            "Resume or discard it from the app.")
        return None
    try:
        atomic_write_json(path, {"tries": tries + 1, "progress": progress}, fsync=True)
    except OSError as exc:
        log(f"Not resuming {title} automatically: {exc}")
        return None
    try:
        task = start_resume(manager)
    except (ResumeError, Busy) as exc:
        log(f"Could not resume {title}: {exc}")
        return None
    log(f"Resumed the interrupted download: {title}")
    return task


def start_install(manager, what: str):
    """Download a model onto the machine that is serving. Does not install Ollama itself."""
    kind = (what or "").strip()
    labels = {
        "nmt": "Download Offline NMT",
        "polish": "Download Polish",
        "ollama": "Download Ollama model",
    }
    if kind not in labels:
        raise ValueError(kind)

    def body(ctx: TaskContext) -> Dict[str, Any]:
        ctrl = ctx.session.control

        def cancelled() -> bool:
            return bool(ctrl.cancel_requested)

        def log(msg: str) -> None:
            ctx.status(str(msg))

        try:
            if kind == "nmt":
                from core.translation.nmt import ensure_nmt_model

                if cancelled():
                    return {"cancelled": True}
                ensure_nmt_model(log=log, cancelled=cancelled)
            elif kind == "polish":
                from core.polish.hardware import detect_device, local_polish_ram_problem
                from core.polish.serve import install_llama_server, resolve_gguf

                profile = detect_device()
                too_small = local_polish_ram_problem(profile)
                if too_small:
                    raise RuntimeError(f"{too_small} Nothing was downloaded.")
                if cancelled():
                    return {"cancelled": True}
                install_llama_server(profile, download=True, log=log)
                if cancelled():
                    return {"cancelled": True}
                resolve_gguf(profile, download=True, log=log)
            else:
                from core.ollama_setup import ollama_is_installed, pull_ollama_model

                if not ollama_is_installed():
                    raise RuntimeError(
                        "Ollama is not installed on this computer. Install it, then download the model."
                    )
                model = ctx.session.settings.get("ollama_model") or "qwen2.5:3b"
                url = ctx.session.settings.get("ollama_url") or "http://127.0.0.1:11434"
                pull_ollama_model(
                    model, ollama_url=url,
                    progress_callback=lambda _pct, text: log(text),
                    cancel_check=cancelled,
                )
        except (RuntimeError, ValueError) as exc:
            if "cancel" in str(exc).lower():
                return {"cancelled": True}
            raise
        return {"notes": "Installed."}

    return manager.start("install", labels[kind], body)
