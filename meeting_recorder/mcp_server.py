"""Optional read-only MCP stdio server with an explicit meeting allowlist."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Annotated

from pydantic import Field

from .library import Library, valid_id
from .paths import data_directory
from .search import Search


class ScopedLibrary:
    def __init__(self, library: Library, meeting_ids: list[str]):
        if not meeting_ids or not all(valid_id(meeting_id) for meeting_id in meeting_ids):
            raise ValueError("Supply one or more authorized meeting identifiers.")
        self.library = library
        self.meeting_ids = frozenset(meeting_ids)

    def meetings(self) -> list[dict]:
        return [
            {key: meeting[key] for key in ("id", "title", "created_at")}
            for meeting in self.library.meetings()
            if meeting["id"] in self.meeting_ids
        ]

    def search(self, query: str, limit: int = 12) -> list[dict]:
        if not 0 < limit <= 25 or not 0 < len(query.strip()) <= 2000:
            raise ValueError("Enter a search query and request up to 25 matches.")
        hits = []
        search = Search(self.library)
        for meeting_id in self.meeting_ids:
            hits.extend(search.search(query, mode="bm25", meeting_id=meeting_id, limit=limit))
        hits.sort(key=lambda hit: (hit["rank_score"], hit["id"]))
        return [
            {
                **{
                    key: hit[key]
                    for key in ("id", "meeting_id", "meeting_title", "revision_id", "start_ms", "end_ms")
                },
                "text": hit["text"][:1500],
            }
            for hit in hits[:limit]
        ]

    def transcript(self, meeting_id: str, revision_id: str = "", offset: int = 0, limit: int = 20) -> dict:
        if meeting_id not in self.meeting_ids:
            raise PermissionError("This meeting is outside the authorized scope.")
        if offset < 0 or not 0 < limit <= 25:
            raise ValueError("Request up to 25 transcript segments.")
        meeting = self.library.get_meeting(meeting_id)
        revisions = self.library.transcripts(meeting_id)
        if not revisions:
            return {"meeting_id": meeting_id, "title": meeting["title"], "segments": [], "next_offset": None}
        revision = (
            next((item for item in revisions if item["id"] == revision_id), None)
            if revision_id
            else next((item for item in revisions if item["kind"] == "original"), revisions[0])
        )
        if revision is None:
            raise ValueError("The revision does not belong to this meeting.")
        segment_list = self.library.segments(revision["id"])
        page = segment_list[offset : offset + limit]
        return {
            "meeting_id": meeting_id,
            "title": meeting["title"],
            "revision_id": revision["id"],
            "segments": [
                {
                    **{key: segment[key] for key in ("id", "start_ms", "end_ms", "track", "language")},
                    "text": segment["text"][:4000],
                }
                for segment in page
            ],
            "next_offset": offset + limit if offset + limit < len(segment_list) else None,
        }


def build_mcp(library: Library, meeting_ids: list[str]):
    from mcp.server import MCPServer

    service = ScopedLibrary(library, meeting_ids)
    server = MCPServer(
        "meeting-recorder",
        title="Meeting Recorder",
        description="Read authorized meeting transcripts over local stdio.",
    )

    @server.tool()
    def list_meetings() -> list[dict]:
        """List the meetings explicitly allowed for this MCP server."""
        return service.meetings()

    @server.tool()
    def search_transcripts(
        query: Annotated[str, Field(min_length=1, max_length=2000)],
        limit: Annotated[int, Field(ge=1, le=25)] = 12,
    ) -> list[dict]:
        """Search authorized transcripts using keyword relevance and return timestamped excerpts."""
        return service.search(query, limit)

    @server.tool()
    def read_transcript(
        meeting_id: str,
        revision_id: str = "",
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=25)] = 20,
    ) -> dict:
        """Read a page of the original transcript or an explicitly selected revision."""
        return service.transcript(meeting_id, revision_id, offset, limit)

    return server


def serve(path: str | Path | None, meeting_ids: list[str]) -> None:
    build_mcp(Library(data_directory(path)), meeting_ids).run(transport="stdio")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Serve selected meetings over local MCP stdio.")
    parser.add_argument("--data-dir")
    parser.add_argument(
        "--meeting", action="append", required=True, help="An explicitly authorized meeting ID."
    )
    options = parser.parse_args(argv)
    serve(options.data_dir, options.meeting)


if __name__ == "__main__":
    main()
