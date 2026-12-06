"""Portable exports for transcript revisions and generated meeting notes."""

from __future__ import annotations

import html
import json
from pathlib import Path
from tempfile import NamedTemporaryFile


def timecode(milliseconds: int, separator: str = ".") -> str:
    seconds, fraction = divmod(max(0, int(milliseconds)), 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}{separator}{fraction:03}"


def _caption_text(segment: dict) -> str:
    speaker = segment.get("speaker") or segment.get("track")
    text = str(segment.get("text", "")).strip()
    return f"{speaker}: {text}" if speaker else text


def _captions(segments: list[dict], suffix: str) -> str:
    blocks = []
    separator = "," if suffix == ".srt" else "."
    ordered_segments = sorted(segments, key=lambda segment: (segment["start_ms"], segment["end_ms"]))
    for index, segment in enumerate(ordered_segments, start=1):
        start = timecode(segment["start_ms"], separator)
        end = timecode(segment["end_ms"], separator)
        text = _caption_text(segment).replace("-->", "→")
        blocks.append(f"{index}\n{start} --> {end}\n{text}\n")
    header = "WEBVTT\n\n" if suffix == ".vtt" else ""
    return header + "\n".join(blocks)


def export_transcript(path: Path, title: str, segments: list[dict]) -> None:
    suffix = path.suffix.lower()
    if suffix == ".json":
        body = json.dumps({"title": title, "segments": segments}, ensure_ascii=False, indent=2)
    elif suffix in (".srt", ".vtt"):
        body = _captions(segments, suffix)
    elif suffix in (".txt", ".md"):
        body = f"# {title}\n\n" if suffix == ".md" else f"{title}\n\n"
        body += "\n".join(f"[{timecode(segment['start_ms'])}] {_caption_text(segment)}" for segment in segments)
    else:
        raise ValueError("Choose TXT, Markdown, JSON, SRT, or VTT.")
    _write_text(path, body.rstrip() + "\n")


def _write_text(path: Path, body: str) -> None:
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        output.write(body)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _lines(result: dict | str) -> list[tuple[str, str]]:
    if isinstance(result, str):
        return [("body", result)]
    lines: list[tuple[str, str]] = []
    overview = result.get("summary") or result.get("answer")
    if overview:
        lines.append(("body", str(overview)))
    for section in result.get("sections", []):
        if not isinstance(section, dict):
            continue
        heading = section.get("heading") or section.get("title")
        if heading:
            lines.append(("heading", str(heading)))
        body = section.get("markdown") or section.get("body") or section.get("text") or section.get("content")
        if body:
            lines.append(("body", str(body)))
        sources = [timecode(source["start_ms"]) for source in section.get("sources", []) if "start_ms" in source]
        if sources:
            lines.append(("body", " · ".join(f"[{source}]" for source in sources)))
        for item in section.get("items") or []:
            item_text = item.get("text") if isinstance(item, dict) else item
            if item_text:
                lines.append(("bullet", str(item_text)))
    for item in result.get("citations") or []:
        if isinstance(item, dict):
            label = timecode(item["start_ms"]) if "start_ms" in item else item.get("segment_id", "")
            quote = item.get("quote") or item.get("text") or ""
            lines.append(("body", f"[{label}] {quote}".strip()))
    if not lines:
        lines.append(("body", json.dumps(result, ensure_ascii=False, indent=2)))
    return lines


def plain_notes(result: dict | str) -> str:
    return "\n\n".join(f"• {value}" if kind == "bullet" else value for kind, value in _lines(result))


def export_notes(path: Path, title: str, result: dict | str) -> None:
    suffix = path.suffix.lower()
    if suffix == ".json":
        _write_text(path, json.dumps({"title": title, "notes": result}, ensure_ascii=False, indent=2) + "\n")
        return
    lines = _lines(result)
    if suffix == ".md":
        prefixes = {"heading": "## ", "bullet": "- ", "body": ""}
        _write_text(path, f"# {title}\n\n" + "\n\n".join(prefixes[kind] + value for kind, value in lines) + "\n")
    elif suffix == ".html":
        tags = {"heading": "h2", "bullet": "li", "body": "p"}
        body = "\n".join(f"<{tags[kind]}>{html.escape(value)}</{tags[kind]}>" for kind, value in lines)
        _write_text(
            path, f"<!doctype html><meta charset=utf-8><title>{html.escape(title)}</title>"
            f"<main><h1>{html.escape(title)}</h1>{body}</main>",
        )
    elif suffix == ".docx":
        from docx import Document

        document = Document()
        document.add_heading(title, 0)
        for kind, value in lines:
            if kind == "heading":
                document.add_heading(value, level=1)
            else:
                document.add_paragraph(value, style="List Bullet" if kind == "bullet" else None)
        document.save(path)
    elif suffix == ".pdf":
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

        styles = getSampleStyleSheet()
        flow = [Paragraph(html.escape(title), styles["Title"])]
        for kind, value in lines:
            text = html.escape(value).replace("\n", "<br/>")
            flow.append(Paragraph(text, styles["Heading2" if kind == "heading" else "BodyText"]))
            flow.append(Spacer(1, 8))
        SimpleDocTemplate(str(path), title=title).build(flow)
    else:
        raise ValueError("Choose Markdown, HTML, JSON, Word, or PDF.")
