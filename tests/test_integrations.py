import hashlib
import hmac
import json
from datetime import UTC, datetime
from urllib.parse import parse_qs

import httpx
import pytest

from meeting_recorder.integrations import (
    prepare_notion,
    prepare_todoist,
    prepare_webhook,
    read_calendar,
    send,
)


def test_notion_requires_confirmation_and_online_mode():
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"id": "created", "url": "https://www.notion.so/example"})

    delivery = prepare_notion(
        "d0cf693b-d28e-41d4-b56f-ca6be6f3ce60", "Energy committee", {"summary": "Review EQ-12."}
    )
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PermissionError):
            send(delivery, "fixture", confirmed=True, client=client)
        with pytest.raises(PermissionError):
            send(delivery, "fixture", offline=False, client=client)
        assert not requests

        result = send(delivery, "fixture", confirmed=True, offline=False, client=client)

    assert result["id"] == "created"
    assert len(requests) == 1
    assert requests[0].headers["Notion-Version"] == "2026-12-01"
    page = json.loads(requests[0].content)
    assert page["parent"]["page_id"] == "d0cf693b-d28e-41d4-b56f-ca6be6f3ce60"
    assert page["markdown"] == "Review EQ-12."
    assert page["notifications"] == {"mode": "silent"}


def test_todoist_sends_same_command_id_when_user_retries():
    seen = []

    def handle(request):
        command = json.loads(parse_qs(request.content.decode())["commands"][0])[0]
        seen.append(command)
        return httpx.Response(
            200,
            json={
                "sync_status": {command["uuid"]: "ok"},
                "temp_id_mapping": {command["temp_id"]: "task-42"},
            },
        )

    delivery = prepare_todoist("Inspect EQ-12", project_id="ABC667", due_date="2026-12-10")
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert send(delivery, "fixture", confirmed=True, offline=False, client=client) == {"id": "task-42"}
        assert send(delivery, "fixture", confirmed=True, offline=False, client=client) == {"id": "task-42"}
    assert seen[0] == seen[1]
    assert seen[0]["type"] == "item_add"
    assert seen[0]["args"]["due"] == {"date": "2026-12-10"}
    assert seen[0]["args"]["auto_parse_labels"] is False


def test_webhook_is_signed_and_does_not_follow_redirects():
    requests = []

    def handle(request):
        requests.append(request)
        timestamp = request.headers["X-Meeting-Recorder-Timestamp"].encode("ascii")
        expected = hmac.new(
            b"test-signing-key", timestamp + b"." + request.content, hashlib.sha256
        ).hexdigest()
        assert request.headers["X-Meeting-Recorder-Signature"] == f"sha256={expected}"
        assert "Authorization" not in request.headers
        return httpx.Response(307, headers={"location": "https://example.invalid/different"})

    with pytest.raises(ValueError):
        prepare_webhook("http://example.invalid/meetings", "Notes", "Meeting notes")
    delivery = prepare_webhook("https://example.invalid/meetings?fixture=private", "Notes", "Meeting notes")
    assert "private" not in delivery.preview
    with (
        httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True) as client,
        pytest.raises(RuntimeError, match="HTTP 307"),
    ):
        send(delivery, "test-signing-key", confirmed=True, offline=False, client=client)
    assert len(requests) == 1


def test_calendar_reads_google_occurrences_and_rejects_wrong_graph_origin():
    start = datetime(2026, 12, 6, tzinfo=UTC)
    end = datetime(2026, 12, 7, tzinfo=UTC)
    requested = []

    def handle(request):
        requested.append(request)
        if request.url.host == "www.googleapis.com":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "event-1",
                            "summary": "Energy committee",
                            "start": {"dateTime": "2026-12-06T13:00:00Z"},
                        },
                        {"id": "event-2", "status": "cancelled"},
                    ]
                },
            )
        return httpx.Response(
            200, json={"value": [], "@odata.nextLink": "https://example.invalid/nextevents"}
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(PermissionError):
            read_calendar("google", "fixture", start, end, client=client)
        events = read_calendar("google", "fixture", start, end, offline=False, client=client)
        assert [event["title"] for event in events] == ["Energy committee"]
        with pytest.raises(RuntimeError, match="pagination URL"):
            read_calendar("outlook", "fixture", start, end, offline=False, client=client)
    assert len(requested) == 2
    assert requested[0].url.params["singleEvents"] == "true"
    assert requested[1].url.host == "graph.microsoft.com"
