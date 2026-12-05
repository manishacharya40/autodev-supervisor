"""Persist project-scoped reviews and serialize access to an interactive adapter."""

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import IntEnum, StrEnum
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Protocol
from uuid import UUID, uuid4

CONVERSATION = re.compile(r"https://chatgpt\.com(?P<project>/g/g-p-[A-Za-z0-9-]+)?/c/(?P<id>[0-9a-f-]{36})")
CHATGPT_PROJECT = re.compile(r"https://chatgpt\.com(?P<project>/g/g-p-[A-Za-z0-9-]+)/project")
REPOSITORY = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+")
COMMIT = re.compile(r"[0-9a-f]{40}")
TASK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
REVIEW_REQUEST_PREFIX = "ar2-"


class ProjectMode(IntEnum):
    RUNNING = 0
    PAUSED = 1
    STOPPED = 2


CONTROL_TRANSITIONS = {
    "start": (ProjectMode.STOPPED, ProjectMode.RUNNING),
    "pause": (ProjectMode.RUNNING, ProjectMode.PAUSED),
    "resume": (ProjectMode.PAUSED, ProjectMode.RUNNING),
    "stop": (None, ProjectMode.STOPPED),
}


class Delivery(StrEnum):
    SUBMITTED = "submitted"
    BLOCKED_BEFORE_SEND = "blocked"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class Review:
    request_id: str
    project_id: str
    task_id: str
    repository: str
    evidence_commit: str
    conversation_url: str
    generation: int
    receipt_source: str
    failure: str | None = None

    @property
    def uses_legacy_receipt(self) -> bool:
        return not self.request_id.startswith(REVIEW_REQUEST_PREFIX)


@dataclass(frozen=True)
class Receipt:
    """An observation from an authenticated receipt reader, with provenance."""

    review: Review
    source: str
    receipt_id: str
    verdict: str
    correction: str | None = None


@dataclass(frozen=True)
class Handover:
    project_id: str
    next_generation: int
    conversation_url: str
    snapshot_digest: str
    challenge: str
    receipt_source: str


class ReviewTransport(Protocol):
    def submit(self, review: Review) -> Delivery:
        """Verify the exact active conversation immediately before any send."""


@contextmanager
def desktop_lock(path: Path) -> Iterator[None]:
    """An OS-owned lock releases even when the adapter process crashes."""
    with path.open("a+b") as stream:
        if os.fstat(stream.fileno()).st_size == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def conversation_identity(url: str) -> tuple[str | None, str]:
    match = CONVERSATION.fullmatch(url)
    if match is None:
        raise ValueError("A private ChatGPT conversation URL is required")
    identifier = match["id"]
    if str(UUID(identifier)) != identifier:
        raise ValueError("Conversation identifier must be a canonical UUID")
    return match["project"], identifier


def chatgpt_project_identity(url: str) -> str:
    match = CHATGPT_PROJECT.fullmatch(url)
    if match is None:
        raise ValueError("Enter the ChatGPT Project URL ending in /project")
    return match["project"]


SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    repository TEXT NOT NULL,
    conversation_url TEXT NOT NULL,
    conversation_id TEXT NOT NULL UNIQUE,
    receipt_source TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1,
    paused INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS stop_requests (
    project_id TEXT PRIMARY KEY REFERENCES projects(project_id),
    generation INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS supervisor_briefings (
    project_id TEXT PRIMARY KEY REFERENCES projects(project_id),
    state TEXT NOT NULL CHECK (state IN ('pending', 'blocked', 'uncertain')),
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS standing_plans (
    project_id TEXT PRIMARY KEY REFERENCES projects(project_id),
    digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reviews (
    sequence INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    task_id TEXT NOT NULL,
    repository TEXT NOT NULL,
    evidence_commit TEXT NOT NULL,
    conversation_url TEXT NOT NULL,
    generation INTEGER NOT NULL,
    receipt_source TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('queued', 'sending', 'submitted', 'blocked', 'uncertain', 'reviewed')),
    receipt_id TEXT,
    verdict TEXT,
    UNIQUE(project_id, task_id),
    UNIQUE(receipt_source, receipt_id)
);
CREATE TABLE IF NOT EXISTS handovers (
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    generation INTEGER NOT NULL,
    outgoing_id TEXT NOT NULL,
    conversation_url TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    snapshot_digest TEXT NOT NULL,
    challenge TEXT NOT NULL UNIQUE,
    receipt_source TEXT NOT NULL,
    activated_at TEXT,
    PRIMARY KEY(project_id, generation)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_handover_per_project
    ON handovers(project_id) WHERE activated_at IS NULL;
CREATE TABLE IF NOT EXISTS handover_deliveries (
    project_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    state TEXT NOT NULL,
    PRIMARY KEY(project_id, generation),
    FOREIGN KEY(project_id, generation) REFERENCES handovers(project_id, generation)
);
CREATE TABLE IF NOT EXISTS handover_delivery_times (
    project_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(project_id, generation),
    FOREIGN KEY(project_id, generation) REFERENCES handovers(project_id, generation)
);
CREATE TABLE IF NOT EXISTS events (
    sequence INTEGER PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    request_id TEXT NOT NULL REFERENCES reviews(request_id),
    state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS retired_review_requests (
    request_id TEXT PRIMARY KEY,
    replacement_request_id TEXT NOT NULL UNIQUE,
    review_json TEXT NOT NULL,
    events_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_creation_attempts (
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    generation INTEGER NOT NULL,
    conversation_url TEXT,
    PRIMARY KEY(project_id, generation)
);
CREATE TABLE IF NOT EXISTS backup_chat_pools (
    project_id TEXT PRIMARY KEY REFERENCES projects(project_id),
    chats TEXT NOT NULL,
    full_generation INTEGER
);
CREATE TABLE IF NOT EXISTS dispatch_events (
    sequence INTEGER PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    task_id TEXT,
    state TEXT NOT NULL,
    reason TEXT,
    retry_at REAL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS dispatch_events_by_project ON dispatch_events(project_id, sequence);
CREATE INDEX IF NOT EXISTS dispatch_events_by_time ON dispatch_events(project_id, recorded_at, sequence);
"""


class ReviewRouter:
    def __init__(self, database: Path):
        self.database = Path(database).resolve()
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.database.with_suffix(".desktop.lock")
        with closing(sqlite3.connect(self.database, timeout=1)) as db:
            self._acquire(db, "PRAGMA journal_mode = WAL")
            self._acquire(db, SCHEMA, script=True)
        with self.transaction() as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(reviews)")}
            for name, definition in (("failure", "TEXT"), ("correction", "TEXT"),
                                     ("send_attempts", "INTEGER NOT NULL DEFAULT 0"),
                                     ("send_after", "REAL NOT NULL DEFAULT 0")):
                if name not in columns:
                    db.execute(f"ALTER TABLE reviews ADD COLUMN {name} {definition}")

    @staticmethod
    def _acquire(db: sqlite3.Connection, statement: str, *, script: bool = False) -> None:
        for attempt in range(4):
            try:
                (db.executescript if script else db.execute)(statement)
                return
            except sqlite3.OperationalError as exc:
                if (getattr(exc, "sqlite_errorcode", 0) & 255 not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                        or attempt == 3):
                    raise
                time.sleep(0.05 * 2 ** attempt)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.database, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                self._acquire(db, "BEGIN IMMEDIATE")
                yield db

    def register(self, project_id: str, name: str, repository: str, conversation_url: str,
                 receipt_source: str, *, brief_before_start: bool = False) -> None:
        if not TASK.fullmatch(project_id) or not name.strip() or not receipt_source.strip():
            raise ValueError("Project identity, name and trusted receipt source are required")
        if not REPOSITORY.fullmatch(repository) or repository.split("/")[1] in {".", ".."}:
            raise ValueError("GitHub repository must have owner/name format")
        _, conversation_id = conversation_identity(conversation_url)
        with self.transaction() as db:
            self._check_unused_conversation(db, conversation_id)
            db.execute(
                "INSERT INTO projects (project_id,name,repository,conversation_url,conversation_id,receipt_source,paused) "
                "VALUES (?,?,?,?,?,?,?)",
                (project_id, name, repository.lower(), conversation_url, conversation_id, receipt_source,
                 ProjectMode.STOPPED if brief_before_start else ProjectMode.RUNNING),
            )
            if brief_before_start:
                db.execute("INSERT INTO supervisor_briefings VALUES (?, 'pending', ?)",
                           (project_id, datetime.now(UTC).isoformat()))

    def start_with_briefing(self, project_id: str, send: Callable[[str], Delivery], *,
                            confirmed: bool = False, checked_unsent: bool = False,
                            already_delivered: bool = False) -> Delivery:
        """Release a new project only after delivering its initial supervisor instructions."""
        with desktop_lock(self.lock_path):
            with self.transaction() as db:
                row = db.execute("""
                    SELECT conversation_url, paused, state
                    FROM projects JOIN supervisor_briefings USING(project_id) WHERE project_id=?
                """, (project_id,)).fetchone()
                expected = {"uncertain"} if confirmed or checked_unsent else {"pending", "blocked"}
                if already_delivered:
                    expected = {"pending", "blocked", "uncertain"}
                if row is None or row["paused"] != ProjectMode.STOPPED or row["state"] not in expected:
                    raise ValueError("This supervisor briefing is no longer waiting for that action.")
                if not (confirmed or already_delivered):
                    db.execute("UPDATE supervisor_briefings SET state='uncertain',updated_at=? WHERE project_id=?",
                               (datetime.now(UTC).isoformat(), project_id))
            # A crash during delivery leaves the project stopped and prevents an automatic resend.
            outcome = Delivery.SUBMITTED if confirmed or already_delivered else send(row["conversation_url"])
            with self.transaction() as db:
                if outcome == Delivery.SUBMITTED:
                    db.execute("DELETE FROM supervisor_briefings WHERE project_id=?", (project_id,))
                    db.execute("UPDATE projects SET paused=? WHERE project_id=?", (ProjectMode.RUNNING, project_id))
                    self._insert_dispatch(db, project_id, (None, "operator_start", None, None))
                elif outcome == Delivery.BLOCKED_BEFORE_SEND:
                    db.execute("UPDATE supervisor_briefings SET state='blocked',updated_at=? WHERE project_id=?",
                               (datetime.now(UTC).isoformat(), project_id))
            return outcome

    def enqueue(self, project_id: str, task_id: str, repository: str, evidence_commit: str, *,
                failure: str | None = None) -> Review:
        if (not TASK.fullmatch(task_id) or
                (not COMMIT.fullmatch(evidence_commit) if failure is None else bool(evidence_commit))):
            raise ValueError("A task ID and full immutable evidence commit are required")
        with self.transaction() as db:
            project = db.execute("SELECT * FROM projects WHERE project_id=?", (project_id,)).fetchone()
            if project is None or project["repository"] != repository.lower():
                raise ValueError("Evidence repository does not match the registered project")
            prior = db.execute("SELECT * FROM reviews WHERE project_id=? AND task_id=?",
                               (project_id, task_id)).fetchone()
            if prior is not None:
                if (prior["evidence_commit"], prior["failure"]) != (evidence_commit, failure):
                    raise ValueError("A different evidence commit already owns this task ID")
                return self._review(prior)
            review = Review(REVIEW_REQUEST_PREFIX + uuid4().hex, project_id, task_id,
                            project["repository"], evidence_commit,
                            project["conversation_url"], project["generation"], project["receipt_source"], failure)
            db.execute(
                "INSERT INTO reviews (request_id,project_id,task_id,repository,evidence_commit,conversation_url,"
                "generation,receipt_source,failure,state) VALUES (?,?,?,?,?,?,?,?,?,'queued')",
                (review.request_id, review.project_id, review.task_id, review.repository, review.evidence_commit,
                 review.conversation_url, review.generation, review.receipt_source, failure),
            )
            self._event(db, review.request_id, "queued")
            return review

    def set_paused(self, project_id: str, paused: bool) -> None:
        self.control("pause" if paused else "resume", [project_id])

    def control(self, action: str, project_ids: list[str]) -> None:
        if action not in CONTROL_TRANSITIONS or len(set(project_ids)) != len(project_ids):
            raise ValueError("Invalid project control")
        required, target = CONTROL_TRANSITIONS[action]
        with desktop_lock(self.lock_path), self.transaction() as db:
            for project_id in project_ids:
                row = db.execute("SELECT paused FROM projects WHERE project_id=?", (project_id,)).fetchone()
                if row is None:
                    raise ValueError("Unknown project")
                if target == ProjectMode.RUNNING and db.execute(
                        "SELECT 1 FROM supervisor_briefings WHERE project_id=?", (project_id,)).fetchone():
                    continue
                if required is None or row["paused"] == required:
                    db.execute("UPDATE projects SET paused=? WHERE project_id=?", (target, project_id))
                    if row["paused"] != target:
                        self._insert_dispatch(db, project_id, (None, f"operator_{action}", None, None))
                    if target == ProjectMode.STOPPED and row["paused"] != target:
                        db.execute("""
                            INSERT INTO stop_requests(project_id,generation) VALUES (?,1)
                            ON CONFLICT(project_id) DO UPDATE SET generation=generation+1
                        """, (project_id,))

    def stop_generation(self, project_id: str) -> int:
        with closing(sqlite3.connect(self.database, timeout=3)) as db:
            row = db.execute("SELECT generation FROM stop_requests WHERE project_id=?", (project_id,)).fetchone()
        return row[0] if row else 0

    def project_mode(self, project_id: str) -> ProjectMode:
        with closing(sqlite3.connect(self.database, timeout=3)) as db:
            row = db.execute("SELECT paused FROM projects WHERE project_id=?", (project_id,)).fetchone()
        return ProjectMode(row[0]) if row is not None else ProjectMode.STOPPED

    def pump_one(self, transport: ReviewTransport) -> Review | None:
        with desktop_lock(self.lock_path):
            with self.transaction() as db:
                interrupted = db.execute("SELECT request_id FROM reviews WHERE state='sending'").fetchall()
                for row in interrupted:
                    self._transition(db, row["request_id"], "uncertain")
                row = db.execute("""
                    SELECT r.* FROM reviews r JOIN projects p USING(project_id)
                    WHERE (r.state='queued' OR (r.state='blocked' AND r.send_attempts BETWEEN 1 AND 3))
                    AND r.send_after<=? AND p.paused=0 AND r.generation=p.generation
                    AND NOT EXISTS (
                        SELECT 1 FROM backup_chat_pools b WHERE b.project_id=r.project_id
                            AND b.full_generation=r.generation
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM handovers h WHERE h.project_id=r.project_id AND h.activated_at IS NULL
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM reviews other WHERE other.project_id=r.project_id
                        AND other.request_id!=r.request_id
                        AND other.state IN ('submitted','blocked','uncertain')
                    )
                    ORDER BY r.sequence LIMIT 1
                """, (time.time(),)).fetchone()
                if row is None:
                    return None
                review = self._review(row)
                db.execute("UPDATE reviews SET send_attempts=send_attempts+1 WHERE request_id=?",
                           (review.request_id,))
                self._transition(db, review.request_id, "sending")

            try:
                outcome = transport.submit(review)
                if not isinstance(outcome, Delivery):
                    raise ValueError("Unknown transport outcome")
            except Exception:
                self._finish_send(review.request_id, Delivery.UNCERTAIN)
                raise
            self._finish_send(review.request_id, outcome)
            return review

    def _finish_send(self, request_id: str, outcome: Delivery) -> None:
        with self.transaction() as db:
            row = db.execute("SELECT state,send_attempts FROM reviews WHERE request_id=?", (request_id,)).fetchone()
            if row["state"] == "sending":
                self._transition(db, request_id, outcome.value)
                if outcome == Delivery.BLOCKED_BEFORE_SEND and row["send_attempts"] < 4:
                    db.execute("UPDATE reviews SET send_after=? WHERE request_id=?",
                               (time.time() + 5 * 2 ** (row["send_attempts"] - 1), request_id))
            # Authenticated receipts can arrive before the adapter returns.

    def record_receipt(self, receipt: Receipt) -> bool:
        if not receipt.receipt_id.strip() or receipt.verdict not in {"pass", "reject", "withhold"}:
            raise ValueError("Receipt must carry an external ID and recognized verdict")
        if receipt.review.failure is not None and receipt.verdict == "pass":
            raise ValueError("A failure notice cannot approve the work")
        if receipt.correction is not None and (
                receipt.verdict != "reject" or type(receipt.correction) is not str
                or not receipt.correction.strip() or len(receipt.correction) > 2000):
            raise ValueError("A correction must be a bounded objective on a rejection")
        with self.transaction() as db:
            row = db.execute("""
                SELECT r.*, p.generation AS active_generation, p.conversation_url AS active_conversation
                FROM reviews r JOIN projects p USING(project_id) WHERE r.request_id=?
            """, (receipt.review.request_id,)).fetchone()
            if (row is None or self._review(row) != receipt.review
                    or row["active_generation"] != receipt.review.generation
                    or row["active_conversation"] != receipt.review.conversation_url
                    or row["receipt_source"] != receipt.source):
                raise ValueError("Receipt does not match the active review binding")
            if row["state"] == "reviewed":
                if (row["receipt_id"], row["verdict"], row["correction"]) != (
                        receipt.receipt_id, receipt.verdict, receipt.correction):
                    raise ValueError("A conflicting receipt already closed this review")
                return False
            if row["state"] not in {"sending", "submitted", "uncertain"}:
                raise ValueError("Review has no recorded send attempt")
            db.execute("UPDATE reviews SET receipt_id=?, verdict=?, correction=? WHERE request_id=?",
                       (receipt.receipt_id, receipt.verdict, receipt.correction, receipt.review.request_id))
            self._transition(db, receipt.review.request_id, "reviewed")
            return True

    def retry_known_block(self, request_id: str, *, project_id: str | None = None) -> None:
        with self.transaction() as db:
            row = db.execute("SELECT state,project_id FROM reviews WHERE request_id=?", (request_id,)).fetchone()
            if row is None or row["state"] != "blocked" or (project_id is not None and row["project_id"] != project_id):
                raise ValueError("Only a verified pre-send block can be retried")
            db.execute("UPDATE reviews SET send_attempts=0,send_after=0 WHERE request_id=?", (request_id,))
            self._transition(db, request_id, "queued")

    def prepare_handover(self, project_id: str, conversation_url: str, snapshot_digest: str, *,
                         overdue_only: bool = False, from_chat_pool: bool = False) -> Handover | None:
        next_project, next_id = conversation_identity(conversation_url)
        if not re.fullmatch(r"[0-9a-f]{64}", snapshot_digest):
            raise ValueError("A SHA-256 handover snapshot is required")
        with desktop_lock(self.lock_path), self.transaction() as db:
            row = db.execute("SELECT * FROM projects WHERE project_id=?", (project_id,)).fetchone()
            if row is None:
                raise ValueError("Unknown project")
            if db.execute("SELECT 1 FROM supervisor_briefings WHERE project_id=?", (project_id,)).fetchone():
                raise ValueError("Start the primary supervisor before changing the active chat.")
            if overdue_only or from_chat_pool:
                pending_handover = db.execute("""
                    SELECT 1 FROM handovers WHERE project_id=? AND activated_at IS NULL
                """, (project_id,)).fetchone()
                if row["paused"] or pending_handover:
                    return None
                if from_chat_pool:
                    pool = self.chat_pool(db, project_id, row["generation"])
                    if not pool or not pool["full"] or not pool["available"]:
                        return None
                    if pool["available"][0]["url"] != conversation_url:
                        return None
                elif not self._overdue_reviews(db, project_id):
                    return None
            current_project, _ = conversation_identity(row["conversation_url"])
            if next_project is None or next_project != current_project:
                raise ValueError("Handover requires a new conversation in the same verified project")
            pending = db.execute("""
                SELECT 1 FROM reviews r WHERE r.project_id=? AND r.state!='reviewed'
                AND (NOT ? OR r.state NOT IN ('queued','blocked'))
                AND NOT (r.state='uncertain' AND EXISTS (
                    SELECT 1 FROM events e WHERE e.request_id=r.request_id AND e.state='receipt_deadline_exceeded'
                ))
            """, (project_id, from_chat_pool)).fetchone()
            if pending is not None:
                if from_chat_pool:
                    return None
                raise ValueError("Finish pending reviews or wait for the receipt deadline before handover")
            self._check_unused_conversation(db, next_id)
            handover = Handover(project_id, row["generation"] + 1, conversation_url, snapshot_digest,
                                uuid4().hex, row["receipt_source"])
            db.execute(
                "INSERT INTO handovers (project_id,generation,outgoing_id,conversation_url,conversation_id,"
                "snapshot_digest,challenge,receipt_source) VALUES (?,?,?,?,?,?,?,?)",
                (project_id, handover.next_generation, row["conversation_id"], conversation_url, next_id,
                 snapshot_digest, handover.challenge, handover.receipt_source),
            )
            return handover

    @staticmethod
    def _overdue_reviews(db: sqlite3.Connection, project_id: str) -> list[sqlite3.Row]:
        return db.execute("""
            SELECT r.* FROM reviews r WHERE r.project_id=? AND r.state='uncertain'
            AND EXISTS (SELECT 1 FROM events e WHERE e.request_id=r.request_id
                        AND e.state='receipt_deadline_exceeded')
        """, (project_id,)).fetchall()

    def needs_backup_handover(self, project_id: str) -> bool:
        with closing(sqlite3.connect(self.database, timeout=3)) as db:
            running = db.execute("""
                SELECT 1 FROM projects p WHERE p.project_id=? AND p.paused=0 AND NOT EXISTS (
                    SELECT 1 FROM handovers h WHERE h.project_id=p.project_id AND h.activated_at IS NULL
                )
            """, (project_id,)).fetchone()
            return running is not None and bool(self._overdue_reviews(db, project_id))

    @staticmethod
    def chat_pool(db: sqlite3.Connection, project_id: str, generation: int) -> dict | None:
        row = db.execute("SELECT chats,full_generation FROM backup_chat_pools WHERE project_id=?",
                         (project_id,)).fetchone()
        if row is None:
            return None
        used = {item[0] for item in db.execute(
            "SELECT conversation_id FROM handovers WHERE project_id=?", (project_id,))}
        chats = json.loads(row[0])
        available = [chat for chat in chats if conversation_identity(chat["url"])[1] not in used]
        return {"full": row[1] == generation, "available": available, "used_count": len(chats) - len(available)}

    def set_backup_chats(self, project_id: str, chats: list[dict]) -> None:
        if not isinstance(chats, list) or len(chats) > 5:
            raise ValueError("Select up to five backup chats.")
        with self.transaction() as db:
            row = db.execute("SELECT conversation_url FROM projects WHERE project_id=?", (project_id,)).fetchone()
            if row is None:
                raise ValueError("Project is not registered.")
            project, _ = conversation_identity(row["conversation_url"])
            if project is None:
                raise ValueError("The primary chat must belong to a ChatGPT Project.")
            pool = db.execute("SELECT chats FROM backup_chat_pools WHERE project_id=?", (project_id,)).fetchone()
            used = {item[0] for item in db.execute(
                "SELECT conversation_id FROM handovers WHERE project_id=?", (project_id,))}
            retained = [chat for chat in json.loads(pool[0]) if conversation_identity(chat["url"])[1] in used] if pool else []
            reserved = {conversation_identity(chat["url"])[1]
                        for row in db.execute("SELECT chats FROM backup_chat_pools WHERE project_id!=?", (project_id,))
                        for chat in json.loads(row[0])}
            selected = []
            seen = set()
            names = {chat["name"].casefold() for chat in retained}
            for chat in chats:
                if (not isinstance(chat, dict) or set(chat) != {"name", "url"}
                        or not isinstance(chat["name"], str) or not 1 <= len(chat["name"].strip()) <= 120
                        or not isinstance(chat["url"], str)):
                    raise ValueError("Each backup needs a chat name and conversation URL.")
                target, identifier = conversation_identity(chat["url"])
                if target != project:
                    raise ValueError("Each backup must belong to the same ChatGPT Project.")
                if identifier in seen or identifier in reserved:
                    raise ValueError("Each backup chat must be selected once.")
                self._check_unused_conversation(db, identifier)
                name = chat["name"].strip()
                if name.casefold() in names:
                    raise ValueError("Give each backup chat a different name.")
                seen.add(identifier)
                names.add(name.casefold())
                selected.append({"name": name, "url": chat["url"]})
            db.execute("""
                INSERT INTO backup_chat_pools(project_id,chats) VALUES (?,?)
                ON CONFLICT(project_id) DO UPDATE SET chats=excluded.chats
            """, (project_id, json.dumps(retained + selected)))

    def backup_chat_name(self, project_id: str, url: str) -> str:
        with closing(sqlite3.connect(self.database, timeout=3)) as db:
            return self.read_backup_chat_name(db, project_id, url)

    @staticmethod
    def read_backup_chat_name(db: sqlite3.Connection, project_id: str, url: str) -> str:
        row = db.execute("SELECT chats FROM backup_chat_pools WHERE project_id=?", (project_id,)).fetchone()
        return next((chat["name"] for chat in json.loads(row[0]) if chat["url"] == url), "") if row else ""

    def backup_chat_candidates(self) -> list[dict]:
        with closing(sqlite3.connect(self.database, timeout=3)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""
                SELECT p.project_id,p.conversation_url,p.generation,b.full_generation
                FROM projects p JOIN backup_chat_pools b USING(project_id)
                WHERE p.paused=0
                AND NOT EXISTS (SELECT 1 FROM handovers h WHERE h.project_id=p.project_id AND h.activated_at IS NULL)
                AND (b.full_generation=p.generation OR EXISTS (
                    SELECT 1 FROM reviews r WHERE r.project_id=p.project_id
                    AND r.state IN ('queued','blocked','submitted','uncertain')
                ))
            """).fetchall()
            return [{**dict(row), "pool": self.chat_pool(db, row["project_id"], row["generation"])} for row in rows]

    def mark_chat_full(self, project_id: str, generation: int) -> bool:
        with self.transaction() as db:
            return db.execute("""
                UPDATE backup_chat_pools SET full_generation=? WHERE project_id=?
                AND EXISTS (SELECT 1 FROM projects p WHERE p.project_id=? AND p.generation=? AND p.paused=0)
            """, (generation, project_id, project_id, generation)).rowcount == 1

    def reserve_chat_creation(self, project_id: str, generation: int) -> bool:
        with self.transaction() as db:
            if not self._overdue_reviews(db, project_id):
                return False
            return db.execute("""
                INSERT OR IGNORE INTO chat_creation_attempts(project_id, generation)
                SELECT project_id, generation FROM projects
                WHERE project_id=? AND generation=? AND paused=0
            """, (project_id, generation)).rowcount == 1

    def remember_created_chat(self, project_id: str, generation: int, conversation: str) -> None:
        with self.transaction() as db:
            db.execute("""
                UPDATE chat_creation_attempts SET conversation_url=?
                WHERE project_id=? AND generation=? AND conversation_url IS NULL
            """, (conversation, project_id, generation))

    def created_chat(self, project_id: str, generation: int) -> str | None:
        with closing(sqlite3.connect(self.database, timeout=3)) as db:
            row = db.execute("""
                SELECT conversation_url FROM chat_creation_attempts WHERE project_id=? AND generation=?
            """, (project_id, generation)).fetchone()
            return row[0] if row is not None else None

    def activate_handover(self, acknowledgment: Handover, source: str) -> None:
        with desktop_lock(self.lock_path), self.transaction() as db:
            row = db.execute("SELECT * FROM handovers WHERE project_id=? AND generation=? AND activated_at IS NULL",
                             (acknowledgment.project_id, acknowledgment.next_generation)).fetchone()
            if (row is None or row["receipt_source"] != source
                    or (row["conversation_url"], row["snapshot_digest"], row["challenge"], row["receipt_source"])
                    != (acknowledgment.conversation_url, acknowledgment.snapshot_digest,
                        acknowledgment.challenge, acknowledgment.receipt_source)):
                raise ValueError("Handover acknowledgment does not match the pending binding")
            # A late receipt may already have closed the old review. Only
            # unresolved, overdue reviews still need a replacement request.
            for review in self._overdue_reviews(db, row["project_id"]):
                previous = review["request_id"]
                replacement = REVIEW_REQUEST_PREFIX + uuid4().hex
                history = [dict(event) for event in db.execute("""
                    SELECT recorded_at, state FROM events WHERE request_id=? ORDER BY sequence
                """, (previous,))]
                db.execute("INSERT INTO retired_review_requests VALUES (?, ?, ?, ?)", (
                    previous, replacement, json.dumps(dict(review)), json.dumps(history),
                ))
                db.execute("DELETE FROM events WHERE request_id=?", (previous,))
                db.execute("""
                    UPDATE reviews SET request_id=?, state='queued', send_attempts=0, send_after=0
                    WHERE request_id=?
                """, (replacement, previous))
                self._event(db, replacement, "handover_requeued")
            db.execute("UPDATE projects SET conversation_url=?, conversation_id=?, generation=? WHERE project_id=?",
                       (row["conversation_url"], row["conversation_id"], row["generation"], row["project_id"]))
            db.execute("UPDATE handovers SET activated_at=? WHERE project_id=? AND generation=?",
                       (datetime.now(UTC).isoformat(timespec="milliseconds"), row["project_id"], row["generation"]))
            pool = self.chat_pool(db, row["project_id"], row["generation"] - 1)
            if pool and pool["full"]:
                for review in db.execute("SELECT request_id FROM reviews WHERE project_id=? AND state='blocked'",
                                         (row["project_id"],)).fetchall():
                    db.execute("UPDATE reviews SET send_attempts=0,send_after=0 WHERE request_id=?", (review[0],))
                    self._transition(db, review[0], "queued")
            # Move unsent and replacement requests onto the acknowledged route.
            db.execute("UPDATE reviews SET conversation_url=?, generation=? WHERE project_id=? AND state='queued'",
                       (row["conversation_url"], row["generation"], row["project_id"]))

    @staticmethod
    def _handover(row: sqlite3.Row) -> Handover:
        return Handover(*(row[key] for key in ("project_id", "generation", "conversation_url",
                                               "snapshot_digest", "challenge", "receipt_source")))

    def claim_handover(self, *, backup_ready: Callable[[str], bool] | None = None) -> Handover | None:
        """Called with the desktop lock held."""
        with self.transaction() as db:
            db.execute("UPDATE handover_deliveries SET state='uncertain' WHERE state='sending'")
            rows = db.execute("""
                SELECT h.* FROM handovers h LEFT JOIN handover_deliveries d USING(project_id, generation)
                JOIN projects p USING(project_id)
                WHERE h.activated_at IS NULL AND d.state IS NULL
                AND (p.paused=0 OR NOT EXISTS (
                    SELECT 1 FROM backup_chat_pools b WHERE b.project_id=h.project_id
                    AND b.full_generation=p.generation
                ))
                ORDER BY h.project_id
            """).fetchall()
        for row in rows:
            handover = self._handover(row)
            if (backup_ready and self.backup_chat_name(handover.project_id, handover.conversation_url)
                    and not backup_ready(handover.conversation_url)):
                continue
            with self.transaction() as db:
                db.execute("INSERT INTO handover_deliveries VALUES (?, ?, 'sending')",
                           (row["project_id"], row["generation"]))
                db.execute("""
                    INSERT INTO handover_delivery_times VALUES (?, ?, ?)
                    ON CONFLICT(project_id,generation) DO UPDATE SET updated_at=excluded.updated_at
                """, (row["project_id"], row["generation"], datetime.now(UTC).isoformat()))
            return handover
        return None

    def finish_handover_send(self, handover: Handover, outcome: Delivery) -> None:
        with self.transaction() as db:
            db.execute("UPDATE handover_deliveries SET state=? WHERE project_id=? AND generation=? AND state='sending'",
                       (outcome.value, handover.project_id, handover.next_generation))

    def retry_handover(self, project: str) -> None:
        with self.transaction() as db:
            changed = db.execute("""
                DELETE FROM handover_deliveries
                WHERE project_id=? AND state='blocked' AND generation IN (
                    SELECT generation FROM handovers WHERE project_id=? AND activated_at IS NULL
                )
            """, (project, project)).rowcount
            if not changed:
                raise ValueError("Only a verified pre-send handover block can be retried")

    def awaiting_handovers(self) -> list[Handover]:
        with closing(sqlite3.connect(self.database)) as db:
            db.row_factory = sqlite3.Row
            return [self._handover(row) for row in db.execute("""
                SELECT h.* FROM handovers h JOIN handover_deliveries d USING(project_id,generation)
                WHERE h.activated_at IS NULL AND d.state IN ('submitted','uncertain')
            """)]

    def has_conversation_binding(self, project: str, url: str) -> bool:
        _, identifier = conversation_identity(url)
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("""
                SELECT 1 FROM projects WHERE project_id=? AND conversation_url=?
                UNION ALL
                SELECT 1 FROM handovers WHERE project_id=? AND outgoing_id=? AND activated_at IS NOT NULL
            """, (project, url, project, identifier)).fetchone() is not None

    def require_unbound_chat(self, url: str) -> None:
        _, identifier = conversation_identity(url)
        with closing(sqlite3.connect(self.database)) as db:
            self._check_unused_conversation(db, identifier)
            if any(conversation_identity(chat["url"])[1] == identifier
                   for row in db.execute("SELECT chats FROM backup_chat_pools") for chat in json.loads(row[0])):
                raise ValueError("Choose a support chat outside your saved backup pool.")

    @staticmethod
    def _check_unused_conversation(db: sqlite3.Connection, identifier: str) -> None:
        exists = db.execute("""
            SELECT conversation_id FROM projects WHERE conversation_id=?
            UNION ALL SELECT conversation_id FROM handovers WHERE conversation_id=? OR outgoing_id=?
        """, (identifier, identifier, identifier)).fetchone()
        if exists is not None:
            raise ValueError("Conversation is already bound or reserved")

    def awaiting_receipts(self) -> list[Review]:
        with closing(sqlite3.connect(self.database)) as db:
            db.row_factory = sqlite3.Row
            return [self._review(row) for row in db.execute("""
                SELECT r.* FROM reviews r JOIN projects p USING(project_id)
                WHERE r.state IN ('sending','submitted','uncertain') AND r.generation=p.generation
                ORDER BY r.sequence
            """)]

    def reserve_receipt_binding_repair(self, review: Review) -> bool:
        """Reserve one edit request while this exact review is still active."""
        with self.transaction() as db:
            row = db.execute("""
                SELECT r.* FROM reviews r JOIN projects p USING(project_id)
                WHERE r.request_id=? AND r.state IN ('submitted','uncertain')
                  AND p.paused=0 AND r.generation=p.generation AND r.conversation_url=p.conversation_url
                  AND NOT EXISTS (SELECT 1 FROM handovers h WHERE h.project_id=r.project_id AND h.activated_at IS NULL)
                  AND NOT EXISTS (SELECT 1 FROM events e WHERE e.request_id=r.request_id
                                  AND e.state='receipt_binding_repair_requested')
            """, (review.request_id,)).fetchone()
            if row is None or self._review(row) != review:
                return False
            self._event(db, review.request_id, "receipt_binding_repair_requested")
            return True

    def review_state(self, request_id: str) -> str:
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute("SELECT state FROM reviews WHERE request_id=?", (request_id,)).fetchone()
            if row is None:
                raise ValueError("Unknown review request")
            return row[0]

    def flag_expired_receipt(self, request_id: str, timeout: int) -> bool:
        """Escalate a late delivery for reconciliation while still accepting its receipt."""
        with self.transaction() as db:
            row = db.execute("""
                SELECT state,
                  (SELECT recorded_at FROM events WHERE request_id=r.request_id AND state='sending'
                   ORDER BY sequence DESC LIMIT 1) AS sent_at
                FROM reviews r WHERE request_id=? AND state IN ('submitted','uncertain')
                  AND NOT EXISTS (
                    SELECT 1 FROM events WHERE request_id=r.request_id AND state='receipt_deadline_exceeded'
                  )
            """, (request_id,)).fetchone()
            if (row is None or row["sent_at"] is None
                    or time.time() - datetime.fromisoformat(row["sent_at"]).timestamp() < timeout):
                return False
            if row["state"] == "submitted":
                self._transition(db, request_id, "uncertain")
            self._event(db, request_id, "receipt_deadline_exceeded")
            return True

    def register_standing_plan(self, project_id: str, digest: str) -> None:
        with self.transaction() as db:
            db.execute("INSERT OR IGNORE INTO standing_plans VALUES (?, ?)", (project_id, digest))
            row = db.execute("SELECT digest FROM standing_plans WHERE project_id=?", (project_id,)).fetchone()
            if row["digest"] != digest:
                raise ValueError("The standing plan changed after it was approved")

    def can_load_initial_plan(self, project_id: str) -> bool:
        with closing(sqlite3.connect(self.database, timeout=3)) as db:
            return db.execute("""
                SELECT 1 FROM projects p JOIN supervisor_briefings b USING(project_id)
                WHERE p.project_id=? AND p.paused=? AND b.state IN ('pending', 'blocked')
                AND NOT EXISTS (SELECT 1 FROM standing_plans s WHERE s.project_id=p.project_id)
                AND NOT EXISTS (SELECT 1 FROM reviews r WHERE r.project_id=p.project_id)
            """, (project_id, ProjectMode.STOPPED)).fetchone() is not None

    def record_dispatch(self, project_id: str, state: str, *, task_id: str | None = None,
                        reason: str | None = None, retry_at: float | None = None,
                        observed_at: str | None = None, event_id: str | None = None) -> None:
        """Remember observed worker and scheduling transitions across restarts."""
        fields = (task_id, state, reason, retry_at)
        with self.transaction() as db:
            last = db.execute(
                "SELECT task_id,state,reason,retry_at FROM dispatch_events "
                "WHERE project_id=? ORDER BY sequence DESC LIMIT 1", (project_id,),
            ).fetchone()
            if last is not None and tuple(last) == fields:
                return
            self._insert_dispatch(db, project_id, fields, observed_at, event_id)

    @staticmethod
    def _insert_dispatch(db, project_id, fields, observed_at=None, event_id=None):
        db.execute(
            "INSERT INTO dispatch_events (event_id,project_id,task_id,state,reason,retry_at,recorded_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(event_id) DO NOTHING",
            (event_id or uuid4().hex, project_id, *fields,
             observed_at or datetime.now(UTC).isoformat(timespec="milliseconds")),
        )

    def dispatch_snapshot(self, project_id: str) -> tuple[ProjectMode, bool, dict]:
        with closing(sqlite3.connect(self.database)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            enabled = db.execute(
                """SELECT p.paused, EXISTS (SELECT 1 FROM handovers h WHERE h.project_id=p.project_id
                           AND h.activated_at IS NULL) AS handover FROM projects p WHERE p.project_id=?""",
                (project_id,),
            ).fetchone()
            if enabled is None:
                raise ValueError("Unknown standing-plan project")
            reviews = {row["task_id"]: row for row in db.execute(
                """SELECT task_id, state, verdict, evidence_commit, receipt_id, generation, failure, correction
                   FROM reviews WHERE project_id=? ORDER BY sequence""", (project_id,),
            )}
        return ProjectMode(enabled["paused"]), bool(enabled["handover"]), reviews

    def status(self) -> list[dict]:
        with closing(sqlite3.connect(self.database)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("""
                SELECT p.project_id,p.name,p.repository,p.conversation_url,p.generation,p.paused,p.receipt_source,
                       r.task_id,r.state,r.verdict
                FROM projects p LEFT JOIN reviews r ON r.sequence=(
                    SELECT sequence FROM reviews WHERE project_id=p.project_id
                    ORDER BY (state != 'reviewed') DESC,
                        CASE WHEN state != 'reviewed' THEN sequence ELSE -sequence END LIMIT 1
                )
                ORDER BY p.project_id
            """)]

    def activity(self) -> list[dict[str, str]]:
        with closing(sqlite3.connect(self.database)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("""
                SELECT e.recorded_at, r.project_id, r.task_id, e.state FROM events e
                JOIN reviews r USING(request_id) ORDER BY e.sequence
            """)]

    @staticmethod
    def _review(row: sqlite3.Row) -> Review:
        return Review(*(row[field] for field in (
            "request_id", "project_id", "task_id", "repository", "evidence_commit",
            "conversation_url", "generation", "receipt_source", "failure"
        )))

    @classmethod
    def _transition(cls, db: sqlite3.Connection, request_id: str, state: str) -> None:
        db.execute("UPDATE reviews SET state=? WHERE request_id=?", (state, request_id))
        cls._event(db, request_id, state)

    @staticmethod
    def _event(db: sqlite3.Connection, request_id: str, state: str) -> None:
        db.execute("INSERT INTO events (recorded_at,request_id,state) VALUES (?,?,?)",
                   (datetime.now(UTC).isoformat(timespec="milliseconds"), request_id, state))
