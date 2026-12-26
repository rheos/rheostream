"""Attachments: reading the files a client attached to a posting.

A posting's detail read lists its attachments beside the posting itself: for each,
a file name, a size in bytes and a download address that stops working a few
minutes later. So they are read at once, in the same run, straight after the
detail read that listed them. Nothing here makes a detail read of its own.

What is read, and what is only recorded:

- A file is **read** only when its name ends in a plain-text extension
  (:data:`TEXT_EXTENSIONS`: ``.txt``, ``.text``, ``.md``, ``.markdown``), its
  listed size is at most :data:`MAX_FETCH_BYTES` (256 KiB), and its address is
  ``https`` on a host the operator listed in ``leads.jobfeed.attachment_hosts``.
  With no host listed nothing is ever fetched.
- At most :data:`MAX_TEXT_READS` requests are made for one posting, whether they
  succeed or fail, and at most :data:`MAX_LISTED` files are recorded. A run spends
  at most :data:`RUN_SECONDS` downloading files in all.
- **Everything else is recorded, never fetched**: images, PDFs, office documents,
  audio, video, archives and anything unrecognised. PDF and office text needs an
  extractor and is left for later; such a file is kept by name, size and kind, so
  a reader can still say "a 3 MB image is attached, not read".

The request goes through :func:`rheo_core.connectors.egress.bounded_request`:
``https`` only, a public address only, no redirects, a byte cap and a time budget,
with a forced checkpoint before it and an ordinary one after, like every other
network call a run makes. A read that fails for any reason is recorded on that file
as a fixed code (:data:`rheo_leads.storage.jobfeed.ATTACHMENT_STATUSES`) and
tallied for the run history as ``attachment:<code>``. It never fails the run or
the posting's delivery.

**The download address is a credential** (it carries a short-lived signature). It
is held only for the moment of the request: it is not stored, not logged, and left
out of :class:`Listed`'s ``repr``. A failure carries its code alone.

The text is the client's own, so it is untrusted, exactly as a description is
(:mod:`rheo_leads.job_attachments`).
"""

import logging
import threading
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import urlsplit

import httpx
from rheo_core.connectors.egress import (
    Clock,
    EgressFailure,
    EgressResponse,
    Resolver,
    bounded_request,
    open_client,
)

from rheo_leads.job_attachments import Attachment, clean_name, clean_size, clean_text
from rheo_leads.jobfeed.upstream import Checkpoint

MAX_LISTED: Final = 20
MAX_TEXT_READS: Final = 3
MAX_FETCH_BYTES: Final = 262_144
FETCH_BUDGET_SECONDS: Final = 10.0
FETCH_START_SECONDS: Final = 8.0
"""The least time before the run's deadline a read may start with. A request can
outlast its budget by one stalled read (5 s), which this leaves room for."""
RUN_SECONDS: Final = 45.0
"""The most time one run spends downloading files, over all its postings. Once it
is spent the rest are recorded as ``no_time``, so a slow file host cannot use up
the time the run's detail reads need."""
REASON_PREFIX: Final = "attachment:"
"""The run-history reason prefix for a text file that was not read."""

TEXT: Final = "text"
TEXT_EXTENSIONS: Final = frozenset({"txt", "text", "md", "markdown"})
_KINDS: Final[Mapping[str, frozenset[str]]] = {
    TEXT: TEXT_EXTENSIONS,
    "image": frozenset(
        {"jpg", "jpeg", "png", "gif", "webp", "bmp", "tif", "tiff", "heic", "svg"}
    ),
    "pdf": frozenset({"pdf"}),
    "document": frozenset({"doc", "docx", "odt", "rtf", "pages"}),
    "spreadsheet": frozenset({"xls", "xlsx", "csv", "ods", "numbers"}),
    "presentation": frozenset({"ppt", "pptx", "key", "odp"}),
    "audio": frozenset({"mp3", "wav", "m4a", "aac", "flac", "ogg"}),
    "video": frozenset({"mp4", "mov", "avi", "mkv", "webm", "m4v"}),
    "archive": frozenset({"zip", "rar", "7z", "tar", "gz", "tgz"}),
}
_BY_EXTENSION: Final = {
    extension: kind for kind, extensions in _KINDS.items() for extension in extensions
}
# A response that says it is one of these is not text, whatever its name says.
_BINARY_TYPES: Final = ("image/", "audio/", "video/", "font/", "model/")
_BINARY_SUBTYPES: Final = frozenset(
    {
        "application/pdf",
        "application/zip",
        "application/gzip",
        "application/msword",
        "application/rtf",
        "application/x-tar",
        "application/x-7z-compressed",
        "application/vnd.rar",
    }
)
_ALLOWED_CONTROL: Final = frozenset(b"\t\n\r\f")
# The share of control bytes above which a file is taken for binary, not text.
_CONTROL_SHARE: Final = 0.02


def kind_of(name: str) -> str:
    """A file's kind from its name's extension; ``"other"`` when unrecognised."""
    _, dot, extension = name.rpartition(".")
    return _BY_EXTENSION.get(extension.lower(), "other") if dot else "other"


@dataclass(frozen=True)
class Listed:
    """One attachment as a detail read listed it."""

    name: str
    size_bytes: int | None
    kind: str
    link: str | None = field(default=None, repr=False)
    """The short-lived download address: a credential, never stored or logged."""


def listed(detail: Mapping[str, object]) -> tuple[Listed, ...]:
    """The attachments a detail read's answer lists, at most :data:`MAX_LISTED`,
    in its order. An entry that is not an object is skipped; a missing or
    malformed list is no attachments."""
    entries = detail.get("attachments")
    if not isinstance(entries, list):
        return ()
    found: list[Listed] = []
    for entry in entries:
        if len(found) == MAX_LISTED:
            break
        if not isinstance(entry, Mapping):
            continue
        name = clean_name(entry.get("fileName"))
        link = entry.get("link")
        found.append(
            Listed(
                name=name,
                size_bytes=clean_size(entry.get("fileSize")),
                kind=kind_of(name),
                link=link if isinstance(link, str) and link else None,
            )
        )
    return tuple(found)


def _host(link: str) -> str | None:
    """The host of a plain ``https`` address, lower-case; else ``None``.

    Plain means nothing a second parser could read another way: no user part, no
    port but 443, no backslash, space or control character, and the same host by
    the standard library's reading as by the HTTP client's own. The host is what
    the allowlist is checked against, so the request must go where it says."""
    if any(ch <= " " or ch in "\\\x7f" for ch in link):
        return None
    try:
        parts = urlsplit(link)
        port = parts.port
        sent = httpx.URL(link)
    except (ValueError, httpx.InvalidURL):
        return None
    if parts.scheme != "https" or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    if port not in (None, 443):
        return None
    host = parts.hostname.lower()
    return host if sent.host.lower() == host else None


def decode(body: bytes) -> str | None:
    """``body`` as text, or ``None`` when it is not text: UTF-8 (with or without a
    byte-order mark), UTF-16 with one, else Windows-1252 for a file an older editor
    saved. A file with a NUL byte or many control bytes is binary whatever its
    name says."""
    if body.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return body.decode("utf-16")
        except UnicodeDecodeError:
            return None
    if b"\x00" in body:
        return None
    control = sum(1 for byte in body if byte < 32 and byte not in _ALLOWED_CONTROL)
    if body and control / len(body) > _CONTROL_SHARE:
        return None
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return body.decode("cp1252", errors="replace")


def _says_binary(headers: httpx.Headers) -> bool:
    declared = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return declared.startswith(_BINARY_TYPES) or declared in _BINARY_SUBTYPES


Fetch = Callable[[str, float], EgressResponse]
"""One bounded ``GET`` of an address within a budget in seconds; raises
:class:`~rheo_core.connectors.egress.EgressFailure`."""


_CLIENT_LOG = logging.getLogger("httpx")


class _ThisThread(logging.Filter):
    """Drops what the calling thread logs while it is installed."""

    def __init__(self) -> None:
        super().__init__()
        self._thread = threading.get_ident()

    def filter(self, record: logging.LogRecord) -> bool:
        return record.thread != self._thread


@contextmanager
def _unlogged() -> Iterator[None]:
    """The HTTP client logs every request it makes with the whole address, and a
    download address carries a short-lived credential in its query. For the length
    of one fetch this thread's client lines are dropped, so the address reaches no
    log; other threads' lines are untouched."""
    quiet = _ThisThread()
    _CLIENT_LOG.addFilter(quiet)
    try:
        yield
    finally:
        _CLIENT_LOG.removeFilter(quiet)


def egress_fetch(
    transport: httpx.BaseTransport | None, resolver: Resolver, clock: Clock
) -> Fetch:
    """The production :data:`Fetch`: one request per call on a client of its own,
    which sends no credential and no cookie of any earlier call, and whose address
    is kept out of the log (:func:`_unlogged`)."""

    def fetch(link: str, budget: float) -> EgressResponse:
        with _unlogged(), open_client(transport) as client:
            return bounded_request(
                client,
                "GET",
                link,
                budget=budget,
                cap=MAX_FETCH_BYTES,
                resolver=resolver,
                clock=clock,
            )

    return fetch


def _failure_status(failure: EgressFailure) -> str:
    if failure.code == "too_large":
        return "too_large"
    if failure.code == "timeout":
        return "timeout"
    return "unavailable"


@dataclass
class Reader:
    """Reads one run's attachments (module docstring). Call it with a detail read's
    answer; ``reasons`` tallies why text files were not read, as
    ``attachment:<code>``."""

    hosts: Sequence[str]
    fetch: Fetch
    token: Checkpoint
    deadline: float
    clock: Clock
    reasons: Counter[str] = field(default_factory=Counter)

    def __post_init__(self) -> None:
        self._hosts = frozenset(host.strip().lower() for host in self.hosts if host)
        self._requests = 0
        self._spent = 0.0

    def __call__(self, detail: Mapping[str, object]) -> tuple[Attachment, ...]:
        self._requests = 0
        result: list[Attachment] = []
        for ordinal, item in enumerate(listed(detail)):
            status, text = self._status(item)
            truncated = False
            if text is not None:
                text, truncated = clean_text(text)
                if not text:
                    status, text = "empty", None
            if status != "read" and item.kind == TEXT:
                self.reasons[REASON_PREFIX + status] += 1
            result.append(
                Attachment(
                    ordinal=ordinal,
                    name=item.name,
                    size_bytes=item.size_bytes,
                    kind=item.kind,
                    status=status,
                    text=text,
                    truncated=truncated,
                )
            )
        return tuple(result)

    def _status(self, item: Listed) -> tuple[str, str | None]:
        """The file's status and, when it was read, its decoded text."""
        if item.kind != TEXT:
            return "not_text", None
        if item.size_bytes is not None and item.size_bytes > MAX_FETCH_BYTES:
            return "too_large", None
        if self._requests >= MAX_TEXT_READS:
            return "over_limit", None
        host = None if item.link is None else _host(item.link)
        if item.link is None or host is None:
            return "no_link", None
        if host not in self._hosts:
            return "host_not_allowed", None
        started = self.clock()
        remaining = self.deadline - started
        if remaining < FETCH_START_SECONDS or self._spent >= RUN_SECONDS:
            return "no_time", None
        budget = min(
            FETCH_BUDGET_SECONDS,
            RUN_SECONDS - self._spent,
            remaining - (FETCH_START_SECONDS - 3.0),
        )
        # Requests are counted, read or failed, so a file host that is down costs a
        # posting three short waits at most.
        self._requests += 1
        self.token.checkpoint(force=True)
        response: EgressResponse | None = None
        failed: str | None = None
        try:
            response = self.fetch(item.link, budget)
        except EgressFailure as failure:
            failed = _failure_status(failure)
        self._spent += max(self.clock() - started, 0.0)
        # Past the handler, so no upstream text or address rides along.
        self.token.checkpoint()
        if response is None:
            return failed or "unavailable", None
        if response.status in (401, 403):
            return "expired", None
        if response.status != 200:
            return "http_error", None
        if _says_binary(response.headers):
            return "wrong_type", None
        text = decode(response.body)
        if text is None:
            return "undecodable", None
        return "read", text
