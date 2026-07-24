from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


_RETRYABLE_DECISIONS = frozenset(
    {
        "vision_confidence_too_low",
        "reply_confidence_too_low",
        "input_box_not_found",
    }
)

UTC = timezone.utc


@dataclass(frozen=True)
class ContextEvent:
    id: int
    event_key: str
    role: str
    sender: str
    content: str
    source: str
    confidence: float
    created_at: str


@dataclass(frozen=True)
class ConversationContext:
    summary: str = ""
    messages: tuple[ContextEvent, ...] = ()


@dataclass(frozen=True)
class ContextCompaction:
    previous_summary: str
    events: tuple[ContextEvent, ...]


def normalize_message_text(message: str) -> str:
    """Normalize OCR-only spacing differences without collapsing English words."""
    normalized = unicodedata.normalize("NFKC", message).strip()
    normalized = re.sub(r"\s+", " ", normalized)
    return re.sub(r"(?<=[@\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", normalized)


def normalize_visual_verification_text(text: str) -> str:
    """Ignore OCR-unstable whitespace, punctuation, and emoji during send verification."""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return "".join(character for character in normalized if character.isalnum())


class WatcherLock:
    """Hold one watcher instance per audit database."""

    def __init__(self, key: Path | str) -> None:
        self._handle: int | None = None
        self._file = None
        identity = str(Path(key).resolve()).casefold()
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
        if os.name == "nt":
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            ctypes.set_last_error(0)
            handle = kernel32.CreateMutexW(None, False, f"Local\\wecom-vision-reply-{digest}")
            if not handle:
                raise RuntimeError("watcher_singleton_lock_failed")
            if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
                kernel32.CloseHandle(handle)
                raise RuntimeError("another_watcher_is_already_running")
            self._handle = int(handle)
            return

        import fcntl

        lock_path = Path(key).with_suffix(Path(key).suffix + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._file = lock_path.open("a+b")
        try:
            fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            self._file.close()
            self._file = None
            raise RuntimeError("another_watcher_is_already_running") from error

    def close(self) -> None:
        if self._handle is not None:
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle(ctypes.c_void_p(self._handle))
            self._handle = None
        if self._file is not None:
            self._file.close()
            self._file = None


class AuditStore:
    def __init__(self, path: Path | str) -> None:
        if path == ":memory:":
            self.connection = sqlite3.connect(":memory:")
        else:
            database_path = Path(path)
            database_path.parent.mkdir(parents=True, exist_ok=True)
            self.connection = sqlite3.connect(database_path)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS messages ("
            "fingerprint TEXT PRIMARY KEY, created_at TEXT NOT NULL, "
            "conversation TEXT NOT NULL, decision TEXT NOT NULL, "
            "sent INTEGER NOT NULL, retry_attempts INTEGER NOT NULL DEFAULT 0)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS context_events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, event_key TEXT NOT NULL UNIQUE, "
            "created_at TEXT NOT NULL, conversation_key TEXT NOT NULL, "
            "conversation TEXT NOT NULL, role TEXT NOT NULL, sender TEXT NOT NULL, "
            "content TEXT NOT NULL, source TEXT NOT NULL, confidence REAL NOT NULL)"
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_context_events_conversation "
            "ON context_events(conversation_key, id)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS context_summaries ("
            "conversation_key TEXT PRIMARY KEY, conversation TEXT NOT NULL, "
            "summary TEXT NOT NULL, summarized_through_id INTEGER NOT NULL, "
            "updated_at TEXT NOT NULL)"
        )
        columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(messages)")
        }
        if "retry_attempts" not in columns:
            self.connection.execute(
                "ALTER TABLE messages ADD COLUMN retry_attempts INTEGER NOT NULL DEFAULT 0"
            )
        # Older versions marked an unverified UI action as sent. It is safe to
        # retry because the outgoing bubble was not confirmed.
        self.connection.execute(
            "UPDATE messages SET sent = 0, retry_attempts = MAX(retry_attempts, 1) "
            "WHERE decision = 'sent_unverified'"
        )
        self.connection.commit()

    @staticmethod
    def fingerprint(conversation: str, message: str) -> str:
        normalized_conversation = unicodedata.normalize("NFKC", conversation).strip().casefold()
        normalized_message = normalize_message_text(message)
        return hashlib.sha256(
            f"{normalized_conversation}\0{normalized_message}".encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _conversation_key(conversation: str) -> str:
        return unicodedata.normalize("NFKC", conversation).strip().casefold()

    @staticmethod
    def _context_event_from_row(row: tuple[object, ...]) -> ContextEvent:
        return ContextEvent(
            id=int(row[0]),
            event_key=str(row[1]),
            role=str(row[2]),
            sender=str(row[3]),
            content=str(row[4]),
            source=str(row[5]),
            confidence=float(row[6]),
            created_at=str(row[7]),
        )

    def _remember_context_event(
        self,
        conversation: str,
        role: str,
        sender: str,
        content: str,
        source: str,
        confidence: float,
        event_key: str,
    ) -> str:
        recognized_content = content.strip()
        if not conversation.strip() or not recognized_content:
            return ""
        self.connection.execute(
            "INSERT OR IGNORE INTO context_events "
            "(event_key, created_at, conversation_key, conversation, role, sender, "
            "content, source, confidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event_key,
                datetime.now(UTC).isoformat(),
                self._conversation_key(conversation),
                conversation.strip(),
                role,
                sender.strip(),
                recognized_content,
                source.strip() or "unknown",
                max(0.0, min(1.0, float(confidence))),
            ),
        )
        self.connection.commit()
        return event_key

    def remember_recognition(
        self,
        conversation: str,
        sender: str,
        content: str,
        source: str,
        confidence: float,
    ) -> str:
        event_key = "incoming:" + self.fingerprint(conversation, content)
        return self._remember_context_event(
            conversation,
            "user",
            sender,
            content,
            source,
            confidence,
            event_key,
        )

    def remember_reply(
        self,
        conversation: str,
        content: str,
        related_incoming_key: str,
        source: str,
    ) -> str:
        related_key = related_incoming_key or self.fingerprint(conversation, content)
        event_key = "assistant:" + related_key.removeprefix("incoming:")
        return self._remember_context_event(
            conversation,
            "assistant",
            "",
            content,
            source,
            1.0,
            event_key,
        )

    def _summary_state(self, conversation: str) -> tuple[str, int]:
        row = self.connection.execute(
            "SELECT summary, summarized_through_id FROM context_summaries "
            "WHERE conversation_key = ?",
            (self._conversation_key(conversation),),
        ).fetchone()
        return (str(row[0]), int(row[1])) if row is not None else ("", 0)

    def context_for(
        self,
        conversation: str,
        max_chars: int,
        exclude_event_key: str = "",
    ) -> ConversationContext:
        summary, through_id = self._summary_state(conversation)
        summary = summary[: max(0, int(max_chars))]
        rows = self.connection.execute(
            "SELECT id, event_key, role, sender, content, source, confidence, created_at "
            "FROM context_events WHERE conversation_key = ? AND id > ? "
            "ORDER BY id ASC",
            (self._conversation_key(conversation), through_id),
        ).fetchall()
        events = [
            self._context_event_from_row(row)
            for row in rows
            if str(row[1]) != exclude_event_key
        ]
        budget = max(0, int(max_chars) - len(summary))
        selected: list[ContextEvent] = []
        used = 0
        for event in reversed(events):
            event_size = len(event.content) + len(event.sender) + 24
            if selected and used + event_size > budget:
                break
            if not selected and event_size > budget and budget > 0:
                event = ContextEvent(
                    event.id,
                    event.event_key,
                    event.role,
                    event.sender,
                    event.content[-max(1, budget - 24) :],
                    event.source,
                    event.confidence,
                    event.created_at,
                )
                event_size = len(event.content) + len(event.sender) + 24
            if budget <= 0:
                break
            selected.append(event)
            used += event_size
        selected.reverse()
        return ConversationContext(summary=summary, messages=tuple(selected))

    def compaction_candidate(
        self,
        conversation: str,
        compact_after_messages: int,
        keep_recent_messages: int,
    ) -> ContextCompaction | None:
        summary, through_id = self._summary_state(conversation)
        rows = self.connection.execute(
            "SELECT id, event_key, role, sender, content, source, confidence, created_at "
            "FROM context_events WHERE conversation_key = ? AND id > ? "
            "ORDER BY id ASC",
            (self._conversation_key(conversation), through_id),
        ).fetchall()
        if len(rows) <= compact_after_messages:
            return None
        compact_count = len(rows) - keep_recent_messages
        if compact_count <= 0:
            return None
        return ContextCompaction(
            previous_summary=summary,
            events=tuple(
                self._context_event_from_row(row) for row in rows[:compact_count]
            ),
        )

    def save_context_summary(
        self,
        conversation: str,
        summary: str,
        summarized_through_id: int,
    ) -> None:
        if not summary.strip() or summarized_through_id <= 0:
            return
        self.connection.execute(
            "INSERT INTO context_summaries "
            "(conversation_key, conversation, summary, summarized_through_id, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(conversation_key) DO UPDATE SET "
            "conversation = excluded.conversation, summary = excluded.summary, "
            "summarized_through_id = excluded.summarized_through_id, "
            "updated_at = excluded.updated_at",
            (
                self._conversation_key(conversation),
                conversation.strip(),
                summary.strip(),
                int(summarized_through_id),
                datetime.now(UTC).isoformat(),
            ),
        )
        self.connection.commit()

    def seen(self, conversation: str, message: str) -> bool:
        row = self.connection.execute(
            "SELECT decision FROM messages WHERE fingerprint = ?",
            (self.fingerprint(conversation, message),),
        ).fetchone()
        return row is not None and row[0] not in _RETRYABLE_DECISIONS

    def retry_attempts(self, conversation: str, message: str) -> int:
        row = self.connection.execute(
            "SELECT retry_attempts FROM messages WHERE fingerprint = ?",
            (self.fingerprint(conversation, message),),
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def record(self, conversation: str, message: str, decision: str, sent: bool) -> None:
        retry_increment = int(decision in _RETRYABLE_DECISIONS)
        self.connection.execute(
            "INSERT INTO messages "
            "(fingerprint, created_at, conversation, decision, sent, retry_attempts) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(fingerprint) DO UPDATE SET "
            "created_at = excluded.created_at, conversation = excluded.conversation, "
            "decision = excluded.decision, sent = excluded.sent, "
            "retry_attempts = messages.retry_attempts + excluded.retry_attempts",
            (
                self.fingerprint(conversation, message),
                datetime.now(UTC).isoformat(),
                conversation,
                decision,
                int(sent),
                retry_increment,
            ),
        )
        self.connection.commit()

    def sent_today(self) -> int:
        today = datetime.now(UTC).date().isoformat()
        return int(self.connection.execute("SELECT COUNT(*) FROM messages WHERE sent = 1 AND created_at >= ?", (today,)).fetchone()[0])

    def close(self) -> None:
        self.connection.close()
