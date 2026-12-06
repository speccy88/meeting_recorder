"""Explicitly authorized outbound publishing and read-only calendars."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx

from .exports import _lines
from .library import dumps
from .providers import KEYRING_SERVICE, _secure_keyring, read_credential

NOTION_VERSION = "2026-12-01"
SERVICE_NAMES = {
    "notion": "Notion",
    "todoist": "Todoist",
    "webhook": "Webhook",
    "google": "Google Calendar",
    "outlook": "Outlook",
}
RESPONSE_LIMIT = 2 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Delivery:
    kind: str
    endpoint: str
    identifier: str
    body: bytes
    preview: str


def save_integration_credential(kind: str, credential: str) -> None:
    if kind not in SERVICE_NAMES or not credential.strip():
        raise ValueError("Select an integration and enter its credential.")
    try:
        _secure_keyring().set_password(KEYRING_SERVICE, "integration:" + kind, credential.strip())
    except Exception:  # noqa: BLE001 - credential backend errors may include sensitive details.
        raise RuntimeError("The operating system credential store could not save the integration.") from None


def integration_credential(kind: str) -> str:
    if kind not in SERVICE_NAMES:
        raise ValueError("Unknown integration.")
    return read_credential("integration:" + kind)


def _notes_markdown(notes: dict | str) -> str:
    prefixes = {"heading": "## ", "bullet": "- ", "body": ""}
    return "\n\n".join(prefixes[kind] + text for kind, text in _lines(notes)).strip()


def _encode(document: dict) -> bytes:
    payload = dumps(document).encode("utf-8")
    if len(payload) > RESPONSE_LIMIT:
        raise ValueError("Choose a smaller set of notes to send.")
    return payload


def prepare_notion(
    parent_id: str,
    title: str,
    notes: dict | str,
    *,
    parent_kind: str = "page_id",
    title_property: str = "title",
) -> Delivery:
    if parent_kind not in {"page_id", "data_source_id"}:
        raise ValueError("Choose a Notion page or data source.")
    parent_id = str(UUID(parent_id.strip()))
    title, markdown = title.strip(), _notes_markdown(notes)
    if not title or len(title) > 2000 or not markdown:
        raise ValueError("Notion requires a title and notes.")
    title_field = title_property.strip() if parent_kind == "data_source_id" else "title"
    if not title_field:
        raise ValueError("Enter the Notion data source's title property name.")
    payload = _encode(
        {
            "parent": {parent_kind: parent_id},
            "properties": {
                title_field: {"type": "title", "title": [{"type": "text", "text": {"content": title}}]}
            },
            "markdown": markdown,
            "markdown_version": "v2",
            "notifications": {"mode": "silent"},
        }
    )
    preview = (
        f"Notion {parent_kind.replace('_id', '').replace('_', ' ')} {parent_id}\n\n{title}\n\n{markdown}"
    )
    return Delivery("notion", "https://api.notion.com/v1/pages", str(uuid4()), payload, preview)


def prepare_todoist(
    content: str, *, project_id: str = "", due_date: str = "", description: str = ""
) -> Delivery:
    content, description, project_id = content.strip(), description.strip(), project_id.strip()
    if not content or len(content) > 500:
        raise ValueError("Enter a task with up to 500 characters.")
    if len(description) > 16000:
        raise ValueError("Enter a shorter task description.")
    if project_id and not re.fullmatch(r"[A-Za-z0-9]+", project_id):
        raise ValueError("Enter a valid Todoist project identifier.")
    due = date.fromisoformat(due_date.strip()).isoformat() if due_date.strip() else ""
    command_id, temporary_id = str(uuid4()), str(uuid4())
    arguments = {"content": content, "auto_parse_labels": False}
    if description:
        arguments["description"] = description
    if project_id:
        arguments["project_id"] = project_id
    if due:
        arguments["due"] = {"date": due}
    payload = _encode(
        {"commands": [{"type": "item_add", "uuid": command_id, "temp_id": temporary_id, "args": arguments}]}
    )
    paragraphs = [f"Todoist {project_id or 'Inbox'}", content]
    if description:
        paragraphs.append(description)
    if due:
        paragraphs.append(f"Due {due}")
    return Delivery(
        "todoist", "https://api.todoist.com/api/v1/sync", command_id, payload, "\n\n".join(paragraphs)
    )


def _https_url(value: str) -> httpx.URL:
    url = httpx.URL(value)
    if url.scheme != "https" or not url.host or url.username or url.password or url.fragment:
        raise ValueError("Use an HTTPS destination without embedded credentials or fragments.")
    return url


def prepare_webhook(url: str, title: str, notes: dict | str) -> Delivery:
    destination = _https_url(url.strip())
    title, markdown = title.strip(), _notes_markdown(notes)
    if not title or not markdown:
        raise ValueError("Choose the meeting notes to send.")
    identifier = str(uuid4())
    payload = _encode(
        {"event": "meeting.notes.exported", "id": identifier, "title": title, "markdown": markdown}
    )
    visible = destination.copy_with(query=None)
    return Delivery(
        "webhook", str(destination), identifier, payload, f"Webhook {visible}\n\n{title}\n\n{markdown}"
    )


def _request(
    client: httpx.Client,
    method: str,
    url: str | httpx.URL,
    *,
    headers: dict,
    content: bytes | None = None,
    params: dict | None = None,
    decode: bool = True,
) -> dict:
    try:
        with client.stream(
            method, url, content=content, headers=headers, params=params, follow_redirects=False
        ) as response:
            if not response.is_success:
                raise RuntimeError(f"The integration returned HTTP {response.status_code}.")
            if not decode:
                return {"status": response.status_code}
            body = bytearray()
            for part in response.iter_bytes():
                if len(body) + len(part) > RESPONSE_LIMIT:
                    raise RuntimeError("The integration response exceeded its size limit.")
                body.extend(part)
        document = json.loads(body)
        if not isinstance(document, dict):
            raise TypeError("Unexpected response type.")
        return document
    except httpx.HTTPError:
        raise RuntimeError("The integration request could not be completed.") from None
    except (TypeError, ValueError):
        raise RuntimeError("The integration returned an unreadable response.") from None


def send(
    delivery: Delivery,
    credential: str,
    *,
    confirmed: bool = False,
    offline: bool = True,
    client: httpx.Client | None = None,
) -> dict:
    """Send exactly the prepared payload after the caller confirms its preview."""
    if offline:
        raise PermissionError("Turn off offline mode before contacting an integration.")
    if not confirmed:
        raise PermissionError("Review and confirm the integration delivery first.")
    if not credential.strip():
        raise ValueError("The integration credential is required.")
    endpoint = _https_url(delivery.endpoint)
    headers = {"Content-Type": "application/json"}
    content = delivery.body
    if delivery.kind == "webhook":
        stamp = str(int(time.time()))
        signed = stamp.encode("ascii") + b"." + content
        signature = hmac.new(credential.encode("utf-8"), signed, hashlib.sha256).hexdigest()
        headers.update(
            {
                "X-Meeting-Recorder-ID": delivery.identifier,
                "X-Meeting-Recorder-Timestamp": stamp,
                "X-Meeting-Recorder-Signature": f"sha256={signature}",
            }
        )
    else:
        expected = {
            "notion": "https://api.notion.com/v1/pages",
            "todoist": "https://api.todoist.com/api/v1/sync",
        }
        if expected.get(delivery.kind) != str(endpoint):
            raise ValueError("Unexpected publishing destination.")
        headers["Authorization"] = f"Bearer {credential.strip()}"
        if delivery.kind == "notion":
            headers["Notion-Version"] = NOTION_VERSION
        else:
            command = json.loads(content)["commands"]
            content = str(httpx.QueryParams({"commands": dumps(command)})).encode("ascii")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
    with nullcontext(client) if client else httpx.Client(timeout=20, trust_env=False) as connection:
        payload = _request(
            connection, "POST", endpoint, headers=headers, content=content, decode=delivery.kind != "webhook"
        )
    if delivery.kind == "todoist":
        if payload.get("sync_status", {}).get(delivery.identifier) != "ok":
            raise RuntimeError("Todoist did not confirm creation of the task.")
        temporary_id = json.loads(delivery.body)["commands"][0]["temp_id"]
        return {"id": payload.get("temp_id_mapping", {}).get(temporary_id, "")}
    if delivery.kind == "notion":
        if not payload.get("id"):
            raise RuntimeError("Notion did not return a created page.")
        return {"id": payload["id"], "url": payload.get("url", "")}
    return payload


def _calendar_time(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Calendar time ranges require a time zone.")
    return value.isoformat()


def read_calendar(
    kind: str,
    credential: str,
    start: datetime,
    end: datetime,
    *,
    calendar_id: str = "",
    offline: bool = True,
    client: httpx.Client | None = None,
) -> list[dict]:
    """Read an explicitly selected time range with a delegated OAuth access token."""
    if offline:
        raise PermissionError("Turn off offline mode before reading a calendar.")
    if not credential.strip():
        raise ValueError("Enter a calendar access token.")
    start_value, end_value = _calendar_time(start), _calendar_time(end)
    if end <= start:
        raise ValueError("The end of the range must follow the start.")
    headers = {"Authorization": f"Bearer {credential.strip()}"}
    if kind == "google":
        calendar = quote(calendar_id.strip() or "primary", safe="")
        url = httpx.URL(f"https://www.googleapis.com/calendar/v3/calendars/{calendar}/events")
        params = {
            "timeMin": start_value,
            "timeMax": end_value,
            "singleEvents": "true",
            "maxResults": "250",
            "orderBy": "startTime",
        }
    elif kind == "outlook":
        graph_scope = "me/calendars/" + quote(calendar_id.strip(), safe="") if calendar_id.strip() else "me"
        url = httpx.URL(f"https://graph.microsoft.com/v1.0/{graph_scope}/calendarView")
        params = {
            "startDateTime": start_value,
            "endDateTime": end_value,
            "$top": "100",
            "$select": "id,subject,start,end,webLink,isCancelled",
        }
        headers["Prefer"] = 'outlook.timezone="UTC"'
    else:
        raise ValueError("Choose Google Calendar or Outlook.")
    events = []
    with nullcontext(client) if client else httpx.Client(timeout=15, trust_env=False) as connection:
        for _ in range(10):
            page = _request(connection, "GET", url, params=params, headers=headers)
            if kind == "google":
                events.extend(_calendar_events(page.get("items", []), google=True))
                token = page.get("nextPageToken")
                if not token:
                    return events
                params["pageToken"] = str(token)
            else:
                events.extend(_calendar_events(page.get("value", []), google=False))
                next_link = page.get("@odata.nextLink")
                if not next_link:
                    return events
                next_url = _https_url(next_link)
                if (next_url.host, next_url.port, next_url.path) != (url.host, url.port, url.path):
                    raise RuntimeError("Outlook returned an unexpected calendar pagination URL.")
                url, params = next_url, None
    raise RuntimeError("Choose a shorter calendar interval to load all events.")


def _calendar_events(records: list, *, google: bool) -> list[dict]:
    events = []
    for item in records:
        if not isinstance(item, dict) or item.get("status") == "cancelled" or item.get("isCancelled"):
            continue
        start = item.get("start") or {}
        end = item.get("end") or {}
        events.append(
            {
                "id": str(item.get("id") or ""),
                "title": str(item.get("summary" if google else "subject") or "Untitled event"),
                "start": str(start.get("dateTime") or start.get("date") or ""),
                "end": str(end.get("dateTime") or end.get("date") or ""),
                "time_zone": str(start.get("timeZone") or ""),
                "url": str(item.get("htmlLink" if google else "webLink") or ""),
            }
        )
    return events
