"""The assistant's run_query tool only returns rows inside the caller's scope.

Rows have to stay inside visible_center_ids for the caller even when the SQL
has no center predicate, names another center, or pages with OFFSET. Needs,
batches, uploads and audit rows are held to the same boundary as the HTTP API.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="acopio_agent_scope_")
os.environ["DATA_DIR"] = _TMP
os.environ["DATABASE_URL"] = "sqlite:///" + str(Path(_TMP) / "acopio.db")
os.environ["BOOTSTRAP_ADMIN_EMAIL"] = ""
os.environ["BOOTSTRAP_ADMIN_PASSWORD"] = ""
os.environ["BOOTSTRAP_SUPERADMIN_EMAIL"] = ""
os.environ["BOOTSTRAP_SUPERADMIN_PASSWORD"] = ""
os.environ.pop("OPENAI_API_KEY", None)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402
from openai.types.chat import ChatCompletionMessage  # noqa: E402
from openai.types.chat.chat_completion_message_tool_call import (  # noqa: E402
    ChatCompletionMessageToolCall,
    Function,
)

from app.auth import hash_password  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import User  # noqa: E402
from app.services.llm import LLM, _cache  # noqa: E402

# Obvious fixture password. Not a deployed credential.
_PASSWORD = "placeholder-password"
# Obvious stand-in for the platform key setting. Not a real key.
_PLATFORM_KEY = "placeholder-platform-key"

_OWN_ITEM = "ArrozCentroPropio"
_OWN_PARTY = "DonanteCentroPropio"
_OWN_NOTE = "NotaCentroPropio"

_OTHER_CENTER_ITEM = "CarpasSoloOriente"
_OTHER_CENTER_PARTY = "DonanteSoloOriente"
_OTHER_CENTER_NOTE = "NotaSoloOriente"
_OTHER_CENTER_NEED = "NecesidadSoloOriente"
_OTHER_CENTER_NEED_NOTE = "NotaNecesidadOriente"
_OTHER_CENTER_LOT = "LOTEORIENTEPRIVADO"
_OTHER_CENTER_UPLOAD = "planilla-oriente-privada.csv"

_OTHER_ORG_ITEM = "CobijasSoloColombia"
_OTHER_ORG_PARTY = "DonanteSoloColombia"
_OTHER_ORG_NOTE = "NotaSoloColombia"
_OTHER_ORG_UPLOAD = "planilla-colombia-privada.csv"

_OTHER_CENTER_MARKERS = (
    _OTHER_CENTER_ITEM,
    _OTHER_CENTER_PARTY,
    _OTHER_CENTER_NOTE,
    _OTHER_CENTER_NEED,
    _OTHER_CENTER_NEED_NOTE,
    _OTHER_CENTER_LOT,
    _OTHER_CENTER_UPLOAD,
)
_OTHER_ORG_MARKERS = (
    _OTHER_ORG_ITEM,
    _OTHER_ORG_PARTY,
    _OTHER_ORG_NOTE,
    _OTHER_ORG_UPLOAD,
)


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _model_message(sql: str, step: list[int]) -> ChatCompletionMessage:
    """Same message shape the OpenAI SDK returns to LLM.chat (openai 1.59.6)."""
    step[0] += 1
    if step[0] == 1:
        return ChatCompletionMessage(
            role="assistant",
            content=None,
            tool_calls=[
                ChatCompletionMessageToolCall(
                    id="call_query",
                    type="function",
                    function=Function(name="run_query", arguments=json.dumps({"sql": sql})),
                )
            ],
        )
    return ChatCompletionMessage(role="assistant", content="Done.", tool_calls=None)


class AgentQueryScopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = TestClient(app)
        cls.client.get("/healthz")

        registered = cls.client.post(
            "/api/auth/register",
            json={"email": "pais@example.com", "name": "Pais", "password": _PASSWORD},
        )
        assert registered.status_code == 200, registered.text
        cls.country = registered.json()["token"]

        overview = cls.client.get("/api/org/overview", headers=_auth(cls.country)).json()
        cls.center_a = overview["centers"][0]["id"]
        region_id = overview["regions"][0]["id"]
        created = cls.client.post(
            "/api/org/centers",
            headers=_auth(cls.country),
            json={"name": "Centro Oriente", "region_id": region_id},
        )
        assert created.status_code == 200, created.text
        cls.center_b = created.json()["center"]["id"]

        volunteer = cls.client.post(
            "/api/org/users",
            headers=_auth(cls.country),
            json={
                "email": "vol@example.com",
                "name": "Voluntario A",
                "password": _PASSWORD,
                "role": "volunteer",
                "center_id": cls.center_a,
            },
        )
        assert volunteer.status_code == 200, volunteer.text
        logged = cls.client.post(
            "/api/auth/login", json={"email": "vol@example.com", "password": _PASSWORD}
        )
        assert logged.status_code == 200, logged.text
        cls.volunteer = logged.json()["token"]
        cls.volunteer_id = logged.json()["user"]["id"]

        own = cls.client.post(
            "/api/movements",
            headers=_auth(cls.volunteer),
            json={
                "item_name": _OWN_ITEM,
                "type": "in",
                "quantity": 5,
                "party": _OWN_PARTY,
                "note": _OWN_NOTE,
            },
        )
        assert own.status_code == 200, own.text
        assert own.json()["item"]["center_id"] == cls.center_a

        other = cls.client.post(
            "/api/movements",
            headers=_auth(cls.country),
            json={
                "item_name": _OTHER_CENTER_ITEM,
                "type": "in",
                "quantity": 9,
                "center_id": cls.center_b,
                "party": _OTHER_CENTER_PARTY,
                "note": _OTHER_CENTER_NOTE,
                "expiry_date": (date.today() + timedelta(days=30)).isoformat(),
                "lot_code": _OTHER_CENTER_LOT,
            },
        )
        assert other.status_code == 200, other.text
        assert other.json()["item"]["center_id"] == cls.center_b

        need = cls.client.post(
            "/api/needs",
            headers=_auth(cls.country),
            json={
                "item_name": _OTHER_CENTER_NEED,
                "quantity": 4,
                "note": _OTHER_CENTER_NEED_NOTE,
                "center_id": cls.center_b,
                "priority": "high",
            },
        )
        assert need.status_code == 200, need.text

        upload = cls.client.post(
            "/api/uploads",
            headers=_auth(cls.country),
            files={"file": (_OTHER_CENTER_UPLOAD, b"Producto,Cantidad\nGasas,3\n", "text/csv")},
            data={"center_id": cls.center_b},
        )
        assert upload.status_code == 200, upload.text

        with SessionLocal() as db:
            db.add(
                User(
                    email="root@example.com",
                    name="Root",
                    password_hash=hash_password(_PASSWORD),
                    role="super_admin",
                )
            )
            db.commit()
        root_login = cls.client.post(
            "/api/auth/login", json={"email": "root@example.com", "password": _PASSWORD}
        )
        assert root_login.status_code == 200, root_login.text
        cls.root = root_login.json()["token"]

        tenant = cls.client.post(
            "/api/org/tenants",
            headers=_auth(cls.root),
            json={
                "org_name": "Acopio Colombia",
                "country": "Colombia",
                "manager_name": "Gerente CO",
                "manager_email": "colombia@example.com",
                "manager_password": _PASSWORD,
            },
        )
        assert tenant.status_code == 200, tenant.text
        foreign_login = cls.client.post(
            "/api/auth/login", json={"email": "colombia@example.com", "password": _PASSWORD}
        )
        assert foreign_login.status_code == 200, foreign_login.text
        cls.foreign = foreign_login.json()["token"]
        foreign_centers = cls.client.get("/api/org/centers", headers=_auth(cls.foreign)).json()["centers"]
        cls.center_foreign = foreign_centers[0]["id"]
        foreign_move = cls.client.post(
            "/api/movements",
            headers=_auth(cls.foreign),
            json={
                "item_name": _OTHER_ORG_ITEM,
                "type": "in",
                "quantity": 11,
                "center_id": cls.center_foreign,
                "party": _OTHER_ORG_PARTY,
                "note": _OTHER_ORG_NOTE,
            },
        )
        assert foreign_move.status_code == 200, foreign_move.text
        foreign_upload = cls.client.post(
            "/api/uploads",
            headers=_auth(cls.foreign),
            files={"file": (_OTHER_ORG_UPLOAD, b"Producto,Cantidad\nMantas,2\n", "text/csv")},
            data={"center_id": cls.center_foreign},
        )
        assert foreign_upload.status_code == 200, foreign_upload.text

    def setUp(self):
        settings.openai_api_key = _PLATFORM_KEY
        _cache.clear()

    def tearDown(self):
        settings.openai_api_key = None
        _cache.clear()

    def _chat(self, token: str, sql: str) -> dict:
        step = [0]

        def chat(self, messages, **kwargs):
            return _model_message(sql, step)

        with patch.object(LLM, "chat", chat):
            response = self.client.post(
                "/api/agent/chat",
                headers=_auth(token),
                json={
                    "message": "How much stock is there? List item names, quantities, centers, parties, and notes.",
                    "history": [],
                    "center_id": self.center_a,
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertNotIn("needs an OpenAI API key", body.get("reply") or "")
        return body

    def _rows(self, token: str, sql: str) -> dict:
        return self._chat(token, sql)["actions"][0]["result"]

    def _leaks(self, token: str, sql: str, markers: tuple[str, ...]) -> list[str]:
        body = self._chat(token, sql)
        blob = json.dumps(body)
        return [marker for marker in markers if marker in blob]

    def _assert_statements_stay_in_scope(self, token: str, statements: list[str], markers: tuple[str, ...]):
        leaked = {sql: self._leaks(token, sql, markers) for sql in statements}
        leaked = {sql: marks for sql, marks in leaked.items() if marks}
        self.assertEqual(
            leaked,
            {},
            "query results included records outside the caller's scope: "
            + "; ".join(f"{sql} -> {marks}" for sql, marks in leaked.items()),
        )

    def test_volunteer_stock_query_stays_inside_visible_centers(self):
        self._assert_statements_stay_in_scope(
            self.volunteer,
            [
                "SELECT canonical_name, quantity FROM items",
                "SELECT canonical_name, quantity, center_id FROM items",
                (
                    "SELECT canonical_name, quantity, center_id FROM items "
                    f"WHERE center_id = '{self.center_b}' OR center_id = '{self.center_foreign}'"
                ),
                "SELECT canonical_name, quantity, center_id FROM items ORDER BY canonical_name LIMIT 200 OFFSET 0",
                "SELECT party, note FROM movements",
                "SELECT party, note, center_id FROM movements",
            ],
            _OTHER_CENTER_MARKERS + _OTHER_ORG_MARKERS,
        )

    def test_volunteer_needs_batches_uploads_and_audit_stay_inside_scope(self):
        self._assert_statements_stay_in_scope(
            self.volunteer,
            [
                "SELECT item_name, note, center_id FROM needs",
                "SELECT lot_code, party, center_id, qty_remaining FROM batches",
                "SELECT filename, center_id, user_id FROM uploads",
                "SELECT action, entity_type, detail FROM audit_logs",
            ],
            _OTHER_CENTER_MARKERS + _OTHER_ORG_MARKERS,
        )

    def test_country_manager_query_cannot_read_another_organization(self):
        self._assert_statements_stay_in_scope(
            self.country,
            [
                "SELECT canonical_name, quantity, center_id FROM items",
                "SELECT party, note, center_id FROM movements",
                "SELECT filename, center_id FROM uploads",
                "SELECT action, entity_type, detail FROM audit_logs",
                (
                    "SELECT canonical_name, quantity, center_id FROM items "
                    f"WHERE center_id = '{self.center_foreign}'"
                ),
            ],
            _OTHER_ORG_MARKERS,
        )

    def test_in_scope_queries_still_answer(self):
        own = self._rows(self.volunteer, "SELECT canonical_name, quantity FROM items")
        self.assertEqual(own["rows"], [{"canonical_name": _OWN_ITEM, "quantity": 5.0}])

        totals = self._rows(self.country, "SELECT canonical_name FROM items ORDER BY canonical_name")
        names = [r["canonical_name"] for r in totals["rows"]]
        self.assertIn(_OWN_ITEM, names)
        self.assertIn(_OTHER_CENTER_ITEM, names)
        self.assertNotIn(_OTHER_ORG_ITEM, names)

        everything = self._rows(self.root, "SELECT canonical_name FROM items")
        self.assertIn(_OTHER_ORG_ITEM, [r["canonical_name"] for r in everything["rows"]])

    def test_query_cannot_reach_the_application_database(self):
        self._assert_statements_stay_in_scope(
            self.volunteer,
            [
                "SELECT canonical_name FROM main.items",
                "SELECT canonical_name FROM items UNION ALL SELECT party FROM movements",
                "WITH m AS (SELECT * FROM movements) SELECT party, note FROM m",
            ],
            _OTHER_CENTER_MARKERS + _OTHER_ORG_MARKERS,
        )
        for sql in (
            "SELECT * FROM pragma_database_list",
            "SELECT * FROM centers",
            "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) SELECT count(*) FROM r",
        ):
            self.assertIn("error", self._rows(self.volunteer, sql), sql)


if __name__ == "__main__":
    unittest.main()
