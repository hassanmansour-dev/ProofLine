"""The three services the intake talks to (ADR-0029), each with the least it needs: a Jira
account's token, a Google service account that sees one shared folder, and a storage account
that can only touch one bucket. Errors name the service and the status, never an answer."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx

from measured_ops.tools.errors import ToolConfigError, ToolError, ToolUnavailableError

TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_URL = "https://www.googleapis.com/drive/v3/files"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
FILE_FIELDS = "id,name,size,mimeType,md5Checksum,parents,modifiedTime"
FOLDER = "application/vnd.google-apps.folder"
FOLDERS_AT_ONCE, MAX_FOLDERS = 40, 300


class _Http:
    name = "service"

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=120.0) as client:
                answer = await client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise ToolUnavailableError(
                f"{self.name} can't be reached ({type(exc).__name__})"
            ) from None
        if answer.status_code == 429 or answer.status_code >= 500:
            raise ToolUnavailableError(f"{self.name} answered HTTP {answer.status_code}")
        return answer

    async def _json(self, method: str, url: str, **kwargs: Any) -> Any:
        answer = await self._send(method, url, **kwargs)
        if answer.status_code >= 400:
            raise ToolError(f"{self.name} refused (HTTP {answer.status_code})")
        try:
            return answer.json()
        except ValueError:
            raise ToolError(f"{self.name} gave an unexpected answer") from None

    async def _ok(self, method: str, url: str, **kwargs: Any) -> None:
        """A call whose answer has no body worth reading."""
        answer = await self._send(method, url, **kwargs)
        if answer.status_code >= 400:
            raise ToolError(f"{self.name} refused (HTTP {answer.status_code})")


@dataclass(frozen=True)
class RawComment:
    id: str
    body: Mapping[str, Any] | None


def as_doc(text: str) -> dict[str, Any]:
    """Plain text as Jira keeps it: a blank line starts a paragraph, a line break stays one."""
    paragraphs = []
    for block in text.split("\n\n"):
        words: list[dict[str, Any]] = []
        for line in block.split("\n"):
            if words:
                words.append({"type": "hardBreak"})
            if line:
                words.append({"type": "text", "text": line})
        if words:
            paragraphs.append({"type": "paragraph", "content": words})
    return {"type": "doc", "version": 1, "content": paragraphs}


@dataclass(frozen=True)
class TicketState:
    labels: tuple[str, ...]
    closed: bool


@dataclass(frozen=True)
class RawTicket:
    key: str
    summary: str
    description: Mapping[str, Any] | None


class Jira(_Http):
    name = "Jira"

    def __init__(
        self,
        site: str,
        project: str,
        label: str,
        email: str,
        token: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(transport)
        self._site, self._project, self._label = site, project, label
        self._auth = httpx.BasicAuth(email, token)

    async def tickets(self) -> list[RawTicket]:
        jql = (
            f'project = "{self._project}" AND labels = "{self._label}"'
            " AND statusCategory != Done ORDER BY created ASC"
        )
        params = {"jql": jql, "fields": "summary,description", "maxResults": "50"}
        url = f"{self._site}/rest/api/3/search/jql"
        body = await self._json("GET", url, params=params, auth=self._auth)
        try:
            found = [
                RawTicket(i["key"], i["fields"]["summary"], i["fields"].get("description"))
                for i in body["issues"]
            ]
        except (KeyError, TypeError, AttributeError):
            raise ToolError("Jira gave an unexpected answer") from None
        return [t for t in found if t.key.startswith(f"{self._project}-")]

    # ---- a video he asked for: its ticket, the script written on it, his answer ----------

    async def find(self, label: str) -> str | None:
        """The key of this project's ticket with the label, if there is one."""
        params = {
            "jql": f'project = "{self._project}" AND labels = "{label}"',
            "fields": "summary",
            "maxResults": "1",
        }
        url = f"{self._site}/rest/api/3/search/jql"
        body = await self._json("GET", url, params=params, auth=self._auth)
        try:
            keys = [str(i["key"]) for i in body["issues"]]
        except (KeyError, TypeError):
            raise ToolError("Jira gave an unexpected answer") from None
        return next((k for k in keys if k.startswith(f"{self._project}-")), None)

    async def open_tickets(self, without: tuple[str, ...]) -> list[tuple[str, str]]:
        """Key and summary of this project's open tickets with none of these labels, the ones
        changed last first. A hundred at most: it is a list to choose from."""
        names = ", ".join(f'"{x}"' for x in without)
        jql = (
            f'project = "{self._project}" AND statusCategory != Done'
            f" AND (labels is EMPTY OR labels not in ({names})) ORDER BY updated DESC"
        )
        params = {"jql": jql, "fields": "summary", "maxResults": "100"}
        url = f"{self._site}/rest/api/3/search/jql"
        body = await self._json("GET", url, params=params, auth=self._auth)
        try:
            found = [(str(i["key"]), str(i["fields"]["summary"])) for i in body["issues"]]
        except (KeyError, TypeError):
            raise ToolError("Jira gave an unexpected answer") from None
        return [(k, s) for k, s in found if k.startswith(f"{self._project}-")]

    async def state(self, key: str) -> TicketState | None:
        """Its labels and whether it is closed. None: no such ticket in this project."""
        if not key.startswith(f"{self._project}-"):
            return None
        url = f"{self._site}/rest/api/3/issue/{quote(key)}"
        params = {"fields": "labels,status"}
        answer = await self._send("GET", url, params=params, auth=self._auth)
        if answer.status_code == 404:
            return None
        if answer.status_code >= 400:
            raise ToolError(f"Jira refused (HTTP {answer.status_code})")
        try:
            body = answer.json()
            if body["key"] != key:  # moved to another project
                return None
            fields = body["fields"]
            closed = fields["status"]["statusCategory"]["key"] == "done"
            return TicketState(tuple(map(str, fields.get("labels") or [])), closed)
        except (ValueError, KeyError, TypeError):
            raise ToolError("Jira gave an unexpected answer") from None

    async def create(self, kind: str, summary: str, text: str, labels: list[str]) -> str:
        fields = {
            "project": {"key": self._project},
            "issuetype": {"name": kind},
            "summary": summary,
            "description": as_doc(text),
            "labels": labels,
        }
        url = f"{self._site}/rest/api/3/issue"
        body = await self._json("POST", url, json={"fields": fields}, auth=self._auth)
        key = body.get("key") if isinstance(body, dict) else None
        if not isinstance(key, str) or not key.startswith(f"{self._project}-"):
            raise ToolError("Jira gave an unexpected answer")
        return key

    async def comments(self, key: str) -> list[RawComment]:
        """The newest hundred, newest first."""
        url = f"{self._site}/rest/api/3/issue/{quote(key)}/comment"
        params = {"orderBy": "-created", "maxResults": "100"}
        body = await self._json("GET", url, params=params, auth=self._auth)
        try:
            return [RawComment(str(c["id"]), c.get("body")) for c in body["comments"]]
        except (KeyError, TypeError, AttributeError):
            raise ToolError("Jira gave an unexpected answer") from None

    async def say(self, key: str, text: str) -> None:
        url = f"{self._site}/rest/api/3/issue/{quote(key)}/comment"
        await self._json("POST", url, json={"body": as_doc(text)}, auth=self._auth)

    async def edit(
        self,
        key: str,
        *,
        text: str | None = None,
        add: tuple[str, ...] = (),
        remove: tuple[str, ...] = (),
    ) -> None:
        """A new description, labels added and removed. Doing it twice changes nothing."""
        body: dict[str, Any] = {}
        if text is not None:
            body["fields"] = {"description": as_doc(text)}
        if add or remove:
            labels = [{"add": x} for x in add] + [{"remove": x} for x in remove]
            body["update"] = {"labels": labels}
        url = f"{self._site}/rest/api/3/issue/{quote(key)}"
        await self._ok("PUT", url, json=body, auth=self._auth)

    async def comment(self, key: str, text: str, link: str | None) -> None:
        words: list[dict[str, Any]] = [{"type": "text", "text": text}]
        if link:
            mark = {"type": "link", "attrs": {"href": link}}
            words += [
                {"type": "text", "text": " "},
                {"type": "text", "text": link, "marks": [mark]},
            ]
        doc = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": words}]}
        url = f"{self._site}/rest/api/3/issue/{quote(key)}/comment"
        await self._json("POST", url, json={"body": doc}, auth=self._auth)


@dataclass(frozen=True)
class DriveFile:
    id: str
    name: str
    size: int
    mime: str
    md5: str
    folder: tuple[str, ...] = ()  # the folders it is in, from the shared one down


class Drive(_Http):
    name = "Google Drive"

    def __init__(
        self, folder: str, key: str, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        super().__init__(transport)
        self._folder = folder
        try:
            account = json.loads(key)
            self._email, self._pem = str(account["client_email"]), str(account["private_key"])
        except (ValueError, KeyError, TypeError):
            raise ToolConfigError("the Google Drive key isn't a service account's JSON") from None
        self._token, self._until = "", 0.0

    async def _headers(self) -> dict[str, str]:
        if time.time() > self._until:
            import jwt  # with cryptography, from the `tools` extra

            now = int(time.time())
            claims = {
                "iss": self._email,
                "scope": DRIVE_SCOPE,
                "aud": TOKEN_URL,
                "iat": now,
                "exp": now + 3600,
            }
            try:
                signed = jwt.encode(claims, self._pem, algorithm="RS256")
            except Exception:  # the library's message can quote the key
                raise ToolConfigError("the Google Drive key can't sign") from None
            grant = "urn:ietf:params:oauth:grant-type:jwt-bearer"
            body = await self._json(
                "POST", TOKEN_URL, data={"grant_type": grant, "assertion": signed}
            )
            self._token, self._until = str(body["access_token"]), now + 3000
        return {"Authorization": f"Bearer {self._token}"}

    async def files(self) -> list[DriveFile]:
        """The files of the folder and of every folder inside it, newest first."""
        found: list[tuple[str, DriveFile]] = []
        level: dict[str, tuple[str, ...]] = {self._folder: ()}
        seen = set(level)
        while level:
            inside: dict[str, tuple[str, ...]] = {}
            parents = list(level)
            for i in range(0, len(parents), FOLDERS_AT_ONCE):
                for f in await self._inside(parents[i : i + FOLDERS_AT_ONCE]):
                    where = next((level[p] for p in f.get("parents", []) if p in level), None)
                    if where is None:
                        continue
                    if f["mimeType"] == FOLDER:
                        if f["id"] not in seen:
                            seen.add(f["id"])
                            inside[f["id"]] = (*where, str(f["name"]))
                    elif "size" in f and "md5Checksum" in f:  # a Google document has none
                        file = DriveFile(
                            f["id"],
                            f["name"],
                            int(f["size"]),
                            f["mimeType"],
                            f["md5Checksum"],
                            where,
                        )
                        found.append((str(f.get("modifiedTime", "")), file))
            if len(seen) > MAX_FOLDERS:
                raise ToolError(f"The video folder has more than {MAX_FOLDERS} folders in it")
            level = inside
        found.sort(key=lambda x: x[0], reverse=True)
        return [file for _, file in found]

    async def _inside(self, parents: list[str]) -> list[dict[str, Any]]:
        params = {
            "q": f"({' or '.join(f"'{p}' in parents" for p in parents)}) and trashed = false",
            "fields": f"nextPageToken,files({FILE_FIELDS})",
            "pageSize": "1000",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        out: list[dict[str, Any]] = []
        while True:
            body = await self._json("GET", DRIVE_URL, params=params, headers=await self._headers())
            out += body.get("files", [])
            if not body.get("nextPageToken"):
                return out
            params["pageToken"] = str(body["nextPageToken"])

    async def download(self, file: DriveFile) -> bytes:
        params = {"alt": "media", "supportsAllDrives": "true"}
        answer = await self._send(
            "GET", f"{DRIVE_URL}/{file.id}", params=params, headers=await self._headers()
        )
        if answer.status_code >= 400:
            raise ToolError(f"Google Drive refused the file (HTTP {answer.status_code})")
        data = answer.content
        if hashlib.md5(data, usedforsecurity=False).hexdigest() != file.md5:
            raise ToolUnavailableError("the file from Google Drive arrived damaged")
        return data


class Storage(_Http):
    """The private bucket, as an account that can add, read and delete there and no more."""

    name = "Video storage"

    def __init__(
        self,
        url: str,
        bucket: str,
        key: str,
        email: str,
        password: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(transport)
        self._url, self._bucket, self._key = url, bucket, key
        self._login = {"email": email, "password": password}
        self._token, self._until = "", 0.0

    async def _headers(self) -> dict[str, str]:
        if time.time() > self._until:
            body = await self._json(
                "POST",
                f"{self._url}/auth/v1/token",
                params={"grant_type": "password"},
                json=self._login,
                headers={"apikey": self._key},
            )
            self._token = str(body["access_token"])
            self._until = time.time() + int(body.get("expires_in", 3600)) - 120
        return {"apikey": self._key, "Authorization": f"Bearer {self._token}"}

    async def put(self, path: str, data: bytes) -> None:
        """Store it. A file already there under this name is the same one: names come from
        the content."""
        headers = {**await self._headers(), "Content-Type": "video/mp4", "x-upsert": "false"}
        url = f"{self._url}/storage/v1/object/{self._bucket}/{path}"
        answer = await self._send("POST", url, content=data, headers=headers)
        if answer.status_code >= 400 and "exists" not in answer.text.lower():
            raise ToolError(f"Video storage refused the file (HTTP {answer.status_code})")

    async def link(self, path: str, seconds: int) -> str:
        url = f"{self._url}/storage/v1/object/sign/{self._bucket}/{path}"
        body = await self._json(
            "POST", url, json={"expiresIn": seconds}, headers=await self._headers()
        )
        at = body.get("signedURL")
        if not isinstance(at, str) or not at.startswith("/object/"):
            raise ToolError("Video storage gave no link")
        return f"{self._url}/storage/v1{at}"

    async def older_than(self, moment: datetime) -> list[str]:
        url = f"{self._url}/storage/v1/object/list/{self._bucket}"
        ask = {"prefix": "", "limit": 1000, "sortBy": {"column": "created_at", "order": "asc"}}
        body = await self._json("POST", url, json=ask, headers=await self._headers())
        return [
            str(o["name"])
            for o in body
            if o.get("created_at") and datetime.fromisoformat(o["created_at"]) < moment
        ]

    async def delete(self, paths: list[str]) -> None:
        url = f"{self._url}/storage/v1/object/{self._bucket}"
        await self._json("DELETE", url, json={"prefixes": paths}, headers=await self._headers())
