import math
from zipfile import ZipFile

import pytest

from meeting_recorder.archive import export_library, merge_library, preview_merge, restore_library
from meeting_recorder.library import Library
from meeting_recorder.search import EmbeddingSpace, Search


def add_transcript(library, meeting, text, **options):
    return library.add_transcript(
        meeting,
        [{"start_ms": 200, "end_ms": 1100, "text": text, "track": "system", "language": "fr"}],
        model="fixture",
        **options,
    )


def add_audio(library, meeting, name="mic.wav", payload=b"synthetic audio fixture"):
    directory = library.media_dir(meeting)
    directory.mkdir(exist_ok=True)
    (directory / name).write_bytes(payload)


def test_transcript_revisions_and_prompt_snapshots(tmp_path):
    library = Library(tmp_path)
    meeting = library.create_meeting("Energy committee")
    original = add_transcript(library, meeting, "Vérifier EQ-170")
    edited = add_transcript(library, meeting, "Vérifier EQ-170 demain", kind="edited", parent_id=original)
    assert library.segments(original)[0]["text"] == "Vérifier EQ-170"
    assert library.segments(edited)[0]["text"] == "Vérifier EQ-170 demain"

    saved = library.save_prompt("Energy", "Summarize decisions", headings=["Decisions"], language="fr")
    identifier = library.save_result(
        meeting,
        original,
        library.get_prompt(saved),
        "fixture",
        {"sections": [{"text": "Vérifier EQ-170"}]},
    )
    library.save_prompt("Energy", "Add measured values", prompt_id=saved)
    library.delete_prompt(saved)
    output = library.results(meeting)[0]
    assert output["id"] == identifier
    assert output["prompt"]["headings"] == ["Decisions"]
    assert output["prompt"]["instructions"] == "Summarize decisions"
    assert all(prompt["id"] != saved for prompt in library.prompts())


def test_retrieval_scopes_and_reuses_vectors(tmp_path):
    library = Library(tmp_path)
    first = library.create_meeting("Committee 1")
    second = library.create_meeting("Committee 2")
    rev1 = add_transcript(library, first, "La pompe EQ-170 consomme 17 kilowatts")
    rev2 = add_transcript(library, second, "Remplacer la courroie EQ-170")
    search = Search(library)
    space = EmbeddingSpace("local", "multilingual-fixture", "1", 2)

    assert search.search("EQ-170", meeting_id=first)[0]["revision_id"] == rev1
    assert search.coverage(space) == (0, 2)
    assert search.index_pending(space, lambda _: [[1, 0]], meeting_ids=[first]) == 1
    assert search.coverage(space) == (1, 2)
    assert search.index_pending(space, lambda _: [[0, 1]], meeting_ids=[second]) == 1
    assert search.coverage(space) == (2, 2)
    assert search.search("pump energy", "vector", embedding=[1, 0], space=space)[0]["revision_id"] == rev1
    assert (
        search.search(
            "pump energy",
            "vector",
            embedding=[1, 0],
            space=space,
            meeting_id=second,
        )[0]["revision_id"]
        == rev2
    )

    third = library.create_meeting("Committee 3")
    add_transcript(library, third, "La pompe EQ-170 consomme 17 kilowatts")

    def no_call(_):
        pytest.fail("Identical text in the same model space should reuse embeddings")

    assert search.index_pending(space, no_call) == 1
    assert search.index_pending(space, no_call) == 0
    other_space = EmbeddingSpace("local", "multilingual-fixture", "2", 2)
    assert search.coverage(other_space) == (0, 3)

    hybrid = search.search("EQ-170", "hybrid", embedding=[1, 0], space=space)
    reranked = search.search(
        "EQ-170",
        "reranked",
        embedding=[1, 0],
        space=space,
        rerank=lambda _, candidates: {item["id"]: item["meeting_id"] == second for item in candidates},
    )
    assert reranked[0]["meeting_id"] == second
    assert (
        search.search(
            "EQ-170",
            "reranked",
            embedding=[1, 0],
            space=space,
            rerank=lambda *_: {"unknown": math.nan},
        )
        == hybrid
    )


def test_complete_encrypted_archive_with_audio_tombstone(tmp_path):
    source = Library(tmp_path / "source")
    meeting = source.create_meeting("Original meeting")
    revision = add_transcript(source, meeting, "Conserver la transcription")
    add_audio(source, meeting)
    source.slides_dir(meeting).mkdir()
    (source.slides_dir(meeting) / "slide.png").write_bytes(b"synthetic slide fixture")
    search = Search(source)
    space = EmbeddingSpace("local", "multilingual-fixture", "1", 2)
    search.index_pending(space, lambda _: [[1, 0]])

    archive = tmp_path / "complete.mrl"
    export_library(source, archive, password="fixture archive passphrase")
    target = Library(tmp_path / "target")
    with pytest.raises(RuntimeError):
        preview_merge(target, archive, password="wrong")
    assert preview_merge(target, archive, password="fixture archive passphrase")["additions"] == 1
    restore_library(target, archive, password="fixture archive passphrase")
    assert (target.media_dir(meeting) / "mic.wav").read_bytes() == b"synthetic audio fixture"
    assert (target.slides_dir(meeting) / "slide.png").is_file()
    assert Search(target).coverage(space) == (1, 1)

    target.delete_audio(meeting)
    merge_library(target, archive, password="fixture archive passphrase")
    assert target.get_meeting(meeting)["audio_deleted"]
    assert not target.media_dir(meeting).exists()
    assert (target.slides_dir(meeting) / "slide.png").is_file()
    assert target.segments(revision)[0]["text"] == "Conserver la transcription"
    assert len(target.transcripts(meeting)) == 1
    target.delete_meeting(meeting)
    merge_library(target, archive, password="fixture archive passphrase")
    assert not target.meetings()
    assert not target.slides_dir(meeting).exists()
    assert search.search("transcription")


def test_three_source_merge_preserves_divergent_revisions(tmp_path):
    master = Library(tmp_path / "master")
    meeting = master.create_meeting("Shared meeting")
    parent = add_transcript(master, meeting, "Draft")
    shared = tmp_path / "shared.mrl"
    export_library(master, shared)

    for number in range(3):
        branch = Library(tmp_path / f"workstation{number}")
        restore_library(branch, shared)
        add_transcript(branch, meeting, f"Workstation revision {number}", parent_id=parent, kind="edited")
        bundle = tmp_path / f"branch{number}.mrl"
        export_library(branch, bundle)
        preview = preview_merge(master, bundle)
        assert preview["new_transcripts"] == 1
        assert bool(preview["conflicts"]) == (number > 0)
        merge_library(master, bundle)
        merge_library(master, bundle)
    assert len(master.transcripts(meeting)) == 4


def test_corrupt_archive_does_not_change_destination(tmp_path):
    source = Library(tmp_path / "source")
    meeting = source.create_meeting("Incoming meeting")
    add_audio(source, meeting)
    complete = tmp_path / "complete.mrl"
    export_library(source, complete)

    corrupt = tmp_path / "corrupt.mrl"
    with ZipFile(complete) as original, ZipFile(corrupt, "w") as rewritten:
        for name in original.namelist():
            payload = original.read(name)
            if name.startswith("media/"):
                payload = bytes(len(payload))
            rewritten.writestr(name, payload)
    destination = Library(tmp_path / "destination")
    retained = destination.create_meeting("Retained meeting")
    with pytest.raises(ValueError, match="checksum"):
        merge_library(destination, corrupt)
    assert [row["id"] for row in destination.meetings()] == [retained]
    assert not destination.media_dir(meeting).exists()
