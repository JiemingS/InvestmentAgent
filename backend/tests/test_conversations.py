from uuid import uuid4

from fastapi.testclient import TestClient

from app.db import connect
from app.main import create_app

BASE = "/api/agent/conversations"


def create(client):
    response = client.post(BASE)
    assert response.status_code == 201
    return BASE + "/" + response.json()["id"]


def send(client, path, question, identifier=None):
    return client.post(path + "/messages", json={"id": identifier or str(uuid4()), "question": question})


def test_existing_history_and_retired_pending_turn_are_preserved(tmp_path):
    from app.agent.conversations import MIGRATIONS, RETIRED_TURN
    from app.db import migrate
    from datetime import datetime, UTC
    import json

    app = create_app(tmp_path / "portfolio.sqlite3")
    store = app.state.conversations
    migrate(store.path, MIGRATIONS[:-1])
    conversation = store.create()
    completed, unfinished = str(uuid4()), str(uuid4())
    now = datetime.now(UTC).isoformat()
    answer = dict(model="old-model", started_at=now, completed_at=now, mode="direct", status="complete",
                  direct_answer="Saved answer", sections=[], sources=[], warnings=[], activity=[])
    with connect(store.path, write=True) as db:
        db.execute("""INSERT INTO conversation_turns(conversation_id,id,question,created_at,status,result)
                    VALUES(?,?,?,?,'complete',?)""", (conversation.id, completed, "Previous question", now, json.dumps(answer)))
        db.execute("""INSERT INTO conversation_turns(conversation_id,id,question,created_at,status)
                    VALUES(?,?,?,?,'pending')""", (conversation.id, unfinished, "Half finished", now))
    path = BASE + "/" + conversation.id
    with TestClient(app) as client:
        old, pending = client.get(path).json()["turns"]
        assert old["result"]["direct_answer"] == "Saved answer"
        assert send(client, path, "Previous question", completed).json() == old["result"]
        assert pending["error"] == RETIRED_TURN
        assert pending["status"] == "interrupted"
        assert pending["retired"] is True
        assert send(client, path, "Half finished", unfinished).status_code == 409
