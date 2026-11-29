from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints
from typing import Annotated

from ..db import connect, migrate
from .models import ChatResult, Question, ToolActivity
from .quick_prompts import QUICK_PROMPT_MIGRATION

def workflow_key(conversation_id: str, request_id: str) -> str:
    return f"chat:{conversation_id}:{request_id}"


Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
LEASE = timedelta(minutes=3)
RETIRED_TURN = "This unfinished turn used the retired executor. Send a new message to continue."
MIGRATIONS = ((
    """
    CREATE TABLE conversations (
        id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL, custom_title INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE conversation_turns (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        id TEXT NOT NULL, question TEXT NOT NULL, created_at TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','complete','failed','interrupted')),
        attempt_id TEXT, lease_until TEXT, activity TEXT NOT NULL DEFAULT '[]',
        result TEXT, error TEXT, prior_attempts TEXT NOT NULL DEFAULT '[]', UNIQUE(conversation_id, id)
    )
    """,
    """CREATE UNIQUE INDEX one_pending_turn ON conversation_turns(conversation_id)
       WHERE status='pending'""",
    "CREATE INDEX conversation_turn_order ON conversation_turns(conversation_id, sequence)",
), QUICK_PROMPT_MIGRATION, (
    "ALTER TABLE conversation_turns ADD COLUMN workflow_enabled INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE conversation_turns ADD COLUMN approval_required INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE conversation_turns ADD COLUMN pending_approval TEXT",
    "ALTER TABLE conversation_turns ADD COLUMN routing TEXT",
    "CREATE TABLE workflow_deletions (run_id TEXT PRIMARY KEY)",
), ("ALTER TABLE conversation_turns ADD COLUMN normalized TEXT",), (
    f"""UPDATE conversation_turns
        SET status='interrupted', attempt_id=NULL, lease_until=NULL,
            error='{RETIRED_TURN}' || CASE WHEN error IS NULL THEN '' ELSE char(10) || error END
        WHERE workflow_enabled=0 AND status IN ('pending','failed','interrupted')""",
))


class Conversation(BaseModel):
    id: str
    title: str
    created_at: datetime
    updated_at: datetime


class Turn(BaseModel):
    id: str
    question: str
    created_at: datetime
    status: Literal["pending", "complete", "failed", "interrupted"]
    activity: list[ToolActivity]
    result: ChatResult | None = None
    error: str | None = None
    prior_attempts: list[dict] = []
    workflow_enabled: bool = False
    retired: bool = False
    approval_required: bool = False
    pending_approval: str | None = None
    routing: list[list[str]] | None = Field(default=None, exclude=True)
    normalized: list[dict] | None = Field(default=None, exclude=True)


class ConversationDetail(Conversation):
    turns: list[Turn]


class SendMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    question: Question
    approval_required: StrictBool = False
    approval: StrictBool | None = None


class RenameConversation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Title


class ConversationMissing(LookupError):
    pass


class ConversationConflict(ValueError):
    pass


def _now():
    return datetime.now(UTC)


def _title(question: str) -> str:
    text = " ".join(question.split())
    return text if len(text) <= 60 else text[:59].rstrip() + "…"


def _turn(row) -> Turn:
    values = dict(row)
    values["retired"] = not values["workflow_enabled"] and (values["error"] or "").startswith(RETIRED_TURN)
    if values.get("normalized") is not None:
        values["normalized"] = json.loads(values["normalized"])
    if values.get("routing") is not None:
        values["routing"] = json.loads(values["routing"])
    values["activity"] = json.loads(values["activity"])
    values["prior_attempts"] = json.loads(values["prior_attempts"])
    if values["result"]:
        values["result"] = json.loads(values["result"])
    return Turn.model_validate(values)


class ConversationStore:
    def __init__(self, path: Path):
        self.path = path

    def initialize(self):
        migrate(self.path, MIGRATIONS)

    def create(self) -> Conversation:
        now = _now()
        item = Conversation(id=str(uuid4()), title="New chat", created_at=now, updated_at=now)
        with connect(self.path, write=True) as db:
            db.execute(
                "INSERT INTO conversations(id,title,created_at,updated_at) VALUES(:id,:title,:created_at,:updated_at)",
                {**item.model_dump(mode="json"), "created_at": now.isoformat(), "updated_at": now.isoformat()},
            )
        return item

    def list(self) -> list[Conversation]:
        with connect(self.path) as db:
            return [Conversation.model_validate(dict(row)) for row in db.execute(
                "SELECT * FROM conversations ORDER BY updated_at DESC, rowid DESC"
            )]

    def get(self, conversation_id: str) -> ConversationDetail:
        with connect(self.path, write=True) as db:
            self._expire(db, conversation_id)
            row = self._require(db, conversation_id)
            turns = db.execute("SELECT * FROM conversation_turns WHERE conversation_id=? ORDER BY sequence", (conversation_id,))
            return ConversationDetail(**dict(row), turns=[_turn(turn) for turn in turns])

    def rename(self, conversation_id: str, title: str) -> Conversation:
        with connect(self.path, write=True) as db:
            self._require(db, conversation_id)
            db.execute("UPDATE conversations SET title=?, custom_title=1, updated_at=? WHERE id=?",
                       (title, _now().isoformat(), conversation_id))
            return Conversation.model_validate(dict(self._require(db, conversation_id)))

    def delete(self, conversation_id: str) -> None:
        with connect(self.path, write=True) as db:
            self._expire(db, conversation_id)
            self._require(db, conversation_id)
            self._ensure_idle(db, conversation_id)
            keys = [row[0] for row in db.execute(
                "SELECT id FROM conversation_turns WHERE conversation_id=? AND workflow_enabled=1", (conversation_id,),
            )]
            db.executemany("INSERT OR IGNORE INTO workflow_deletions VALUES(?)",
                           [(workflow_key(conversation_id, key),) for key in keys])
            db.execute("DELETE FROM conversations WHERE id=?", (conversation_id,))

    def checkpoint_deletions(self) -> list[str]:
        with connect(self.path) as db:
            return [row[0] for row in db.execute("SELECT run_id FROM workflow_deletions")]

    def checkpoint_deleted(self, run_id: str):
        with connect(self.path, write=True) as db:
            db.execute("DELETE FROM workflow_deletions WHERE run_id=?", (run_id,))

    def find_turn(self, conversation_id: str, turn_id: str) -> Turn | None:
        with connect(self.path) as db:
            self._require(db, conversation_id)
            row = db.execute("SELECT * FROM conversation_turns WHERE conversation_id=? AND id=?",
                             (conversation_id, turn_id)).fetchone()
            return _turn(row) if row else None

    def planning_history(self, conversation_id: str) -> tuple[tuple[str, str], list[Turn]]:
        with connect(self.path) as db:
            self._require(db, conversation_id)
            last = db.execute(
                """SELECT id,status,sequence FROM conversation_turns WHERE conversation_id=?
                   ORDER BY sequence DESC LIMIT 1""", (conversation_id,),
            ).fetchone()
            if last is None:
                return ("", ""), []
            rows = db.execute(
                """SELECT * FROM conversation_turns WHERE conversation_id=? AND status='complete' AND sequence<=?
                   ORDER BY sequence DESC LIMIT 6""", (conversation_id, last["sequence"]),
            ).fetchall()
            return (last["id"], last["status"]), [_turn(row) for row in reversed(rows)]

    def begin(self, conversation_id: str, body: SendMessage, workflow_enabled: bool = False,
              routing: list[list[str]] | None = None, normalized: list[dict] | None = None,
              expected_latest: tuple[str, str] | None = None) -> tuple[Turn, str | None, list[Turn]]:
        turn_id = str(body.id)
        now = _now()
        stamp = now.isoformat()
        attempt = str(uuid4())
        deadline = (now + LEASE).isoformat()
        with connect(self.path, write=True) as db:
            item = self._require(db, conversation_id)
            self._expire(db, conversation_id)
            previous = db.execute("SELECT * FROM conversation_turns WHERE conversation_id=? AND id=?",
                                  (conversation_id, turn_id)).fetchone()
            if previous and previous["question"] != body.question:
                raise ConversationConflict("This message ID already belongs to another question.")
            if previous and body.approval_required and not previous["approval_required"]:
                raise ConversationConflict("Approval policy cannot change for an existing message ID.")
            if previous and previous["status"] == "complete":
                return _turn(previous), None, []
            self._ensure_idle(db, conversation_id)
            if previous and previous["workflow_enabled"] and not workflow_enabled:
                raise ConversationConflict("Enable LangGraph to resume this saved turn.")
            if body.approval is not None and not (previous and previous["pending_approval"]):
                raise ConversationConflict("This workflow is not waiting for approval.")
            if not previous and body.approval_required and not workflow_enabled:
                raise ConversationConflict("Approval requires a supported LangGraph chat route.")
            if previous:
                latest = db.execute("SELECT MAX(sequence) FROM conversation_turns WHERE conversation_id=?",
                                    (conversation_id,)).fetchone()[0]
                if previous["sequence"] != latest:
                    raise ConversationConflict("Only the newest interrupted or failed turn can be retried.")
                if previous["pending_approval"] and body.approval is None:
                    return _turn(previous), None, []
                snapshot = _turn(previous).model_dump(mode="json", exclude={"prior_attempts", "id", "question", "created_at"})
                archive = [*json.loads(previous["prior_attempts"]), snapshot]
                db.execute(
                    """UPDATE conversation_turns SET status='pending', attempt_id=?, lease_until=?,
                       result=NULL, error=NULL, activity='[]', prior_attempts=? WHERE sequence=?""",
                    (attempt, deadline, json.dumps(archive), previous["sequence"]),
                )
            else:
                if expected_latest is not None:
                    latest = db.execute(
                        "SELECT id,status FROM conversation_turns WHERE conversation_id=? ORDER BY sequence DESC LIMIT 1",
                        (conversation_id,),
                    ).fetchone()
                    if (tuple(latest) if latest else ("", "")) != expected_latest:
                        raise ConversationConflict("The conversation changed. Resubmit the request with its current context.")
                last = db.execute(
                    """SELECT pending_approval FROM conversation_turns WHERE conversation_id=?
                       AND workflow_enabled=1 ORDER BY sequence DESC LIMIT 1""", (conversation_id,),
                ).fetchone()
                if last and last["pending_approval"]:
                    raise ConversationConflict("Resolve the pending approval before starting another turn.")
                db.execute(
                    """INSERT INTO conversation_turns(conversation_id,id,question,created_at,status,attempt_id,lease_until,
                       workflow_enabled,approval_required,routing,normalized) VALUES(?,?,?,?,'pending',?,?,?,?,?,?)""",
                    (conversation_id, turn_id, body.question, stamp, attempt, deadline, workflow_enabled, body.approval_required, json.dumps(routing) if routing is not None else None,
                     json.dumps(normalized) if normalized is not None else None),
                )
                if not item["custom_title"] and item["title"] == "New chat":
                    # Only the first submission should generate the title.
                    db.execute("""UPDATE conversations SET title=? WHERE id=? AND
                                  (SELECT COUNT(*) FROM conversation_turns WHERE conversation_id=?)=1""",
                               (_title(body.question), conversation_id, conversation_id))
            db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (stamp, conversation_id))
            row = db.execute("SELECT * FROM conversation_turns WHERE conversation_id=? AND id=?",
                             (conversation_id, turn_id)).fetchone()
            context = db.execute(
                """SELECT * FROM conversation_turns WHERE conversation_id=? AND status='complete'
                   AND sequence<? ORDER BY sequence DESC LIMIT 3""", (conversation_id, row["sequence"]),
            ).fetchall()
            return _turn(row), attempt, [_turn(prior) for prior in reversed(context)]

    def activity(self, attempt: str, events: list[ToolActivity]):
        with connect(self.path, write=True) as db:
            db.execute("UPDATE conversation_turns SET activity=? WHERE attempt_id=? AND status='pending'",
                       (json.dumps([event.model_dump(mode="json") for event in events]), attempt))

    def finish(self, conversation_id: str, attempt: str, status: str, *,
               result: ChatResult | None = None, error: str | None = None, pending_approval: str | None = None):
        with connect(self.path, write=True) as db:
            turn = db.execute(
                "SELECT id,workflow_enabled FROM conversation_turns WHERE conversation_id=? AND attempt_id=?",
                (conversation_id, attempt),
            ).fetchone() if status == "complete" else None
            cursor = db.execute(
                """UPDATE conversation_turns SET status=?, result=?, error=?, pending_approval=?, attempt_id=NULL, lease_until=NULL
                   WHERE conversation_id=? AND attempt_id=? AND status='pending'""",
                (status, result.model_dump_json() if result else None, error, pending_approval, conversation_id, attempt),
            )
            if cursor.rowcount:
                if turn and turn["workflow_enabled"]:
                    db.execute("INSERT OR IGNORE INTO workflow_deletions VALUES(?)",
                               (workflow_key(conversation_id, turn["id"]),))
                db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (_now().isoformat(), conversation_id))

    def pending_approval_count(self) -> int:
        with connect(self.path) as db:
            return db.execute(
                "SELECT COUNT(*) FROM conversation_turns WHERE workflow_enabled=1 AND pending_approval IS NOT NULL"
            ).fetchone()[0]

    def recover_after_restart(self):
        # Called only while holding the workflow process lock.
        with connect(self.path, write=True) as db:
            db.execute(
                """UPDATE conversation_turns SET status='interrupted', attempt_id=NULL, lease_until=NULL,
                   error='Application restarted. Retry this turn to resume the saved workflow.'
                   WHERE status='pending' AND workflow_enabled=1"""
            )

    @staticmethod
    def _require(db, conversation_id):
        row = db.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
        if not row:
            raise ConversationMissing("Conversation not found.")
        return row

    @staticmethod
    def _expire(db, conversation_id):
        db.execute(
            """UPDATE conversation_turns SET status='interrupted', attempt_id=NULL, lease_until=NULL,
               error='Generation was interrupted before a response was saved.'
               WHERE conversation_id=? AND status='pending' AND workflow_enabled=0 AND julianday(lease_until)<=julianday(?)""",
            (conversation_id, _now().isoformat()),
        )

    @staticmethod
    def _ensure_idle(db, conversation_id):
        if db.execute("SELECT 1 FROM conversation_turns WHERE conversation_id=? AND status='pending'",
                      (conversation_id,)).fetchone():
            raise ConversationConflict("This conversation already has a response in progress.")
