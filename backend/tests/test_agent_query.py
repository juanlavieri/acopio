"""The assistant's run_query tool only reads the caller's own inventory data."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="acopio_agent_query_")
os.environ["DATABASE_URL"] = ""
os.environ.pop("OPENAI_API_KEY", None)
for _var in ("BOOTSTRAP_ADMIN_EMAIL", "BOOTSTRAP_ADMIN_PASSWORD",
             "BOOTSTRAP_SUPERADMIN_EMAIL", "BOOTSTRAP_SUPERADMIN_PASSWORD"):
    os.environ[_var] = ""

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient  # noqa: E402

from app.auth import create_session, hash_password  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Center, Item, Region, SessionToken, Tenant, User  # noqa: E402
from app.services import llm as llm_mod  # noqa: E402
from app.services.agent import _run_query  # noqa: E402

PLATFORM_KEY = "placeholder-platform-key"
OTHER_ORG_KEY = "placeholder-other-org-key"


class _ModelThatRunsSql:
    """OpenAI client stand-in: asks run_query for the SQL in the user's message, then stops."""

    def __init__(self, api_key=None, **_kwargs):
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    @staticmethod
    def _create(**kwargs):
        messages = kwargs["messages"]
        if any(m.get("role") == "tool" for m in messages):
            message = SimpleNamespace(content="done", tool_calls=None)
        else:
            sql = messages[-1]["content"]
            call = SimpleNamespace(id="call_1", type="function", function=SimpleNamespace(
                name="run_query", arguments=json.dumps({"sql": sql})))
            message = SimpleNamespace(content="", tool_calls=[call])
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class RunQueryScopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        settings.openai_api_key = PLATFORM_KEY
        with SessionLocal() as db:
            home_center = db.query(Center).one()
            other = Tenant(name="Other Relief Org", country="Colombia", openai_api_key=OTHER_ORG_KEY)
            db.add(other)
            db.flush()
            other_region = Region(name="Bogotá", tenant_id=other.id)
            db.add(other_region)
            db.flush()
            other_center = Center(name="Bogotá Center", region_id=other_region.id)
            db.add(other_center)
            db.flush()
            db.add_all([
                Item(canonical_name="Rice 1kg", center_id=home_center.id, quantity=40),
                Item(canonical_name="Insulin pens", center_id=other_center.id, quantity=7),
            ])
            volunteer = User(email="volunteer@example.com", name="Volunteer", role="volunteer",
                             password_hash=hash_password("placeholder-password"),
                             tenant_id=home_center.region.tenant_id, center_id=home_center.id)
            admin = User(email="admin@example.com", name="Admin", role="super_admin",
                         password_hash=hash_password("placeholder-password"))
            db.add_all([volunteer, admin])
            db.commit()
            cls.volunteer_id = volunteer.id
            cls.volunteer_token = create_session(db, volunteer)
            cls.admin_hash = admin.password_hash
            cls.admin_token = create_session(db, admin)
        cls.client = TestClient(app)

    def setUp(self):
        self.db = SessionLocal()
        self.volunteer = self.db.get(User, self.volunteer_id)

    def tearDown(self):
        self.db.close()

    def _chat(self, sql: str) -> str:
        llm_mod._cache.clear()
        with mock.patch("openai.OpenAI", _ModelThatRunsSql):
            response = self.client.post("/api/agent/chat", json={"message": sql},
                                        headers={"Authorization": f"Bearer {self.volunteer_token}"})
        llm_mod._cache.clear()
        self.assertEqual(response.status_code, 200, response.text)
        return response.text

    def _assert_no_credentials(self, body: str):
        for secret in (OTHER_ORG_KEY, self.admin_hash, self.admin_token):
            self.assertNotIn(secret, body)

    def test_chat_cannot_read_organization_api_keys(self):
        for sql in ("SELECT name, openai_api_key FROM tenants",
                    "WITH k AS (SELECT name, openai_api_key FROM tenants) SELECT * FROM k"):
            with self.subTest(sql=sql):
                body = self._chat(sql)
                self.assertIn("no such table: tenants", body)
                self._assert_no_credentials(body)

    def test_account_tables_are_not_queryable(self):
        for sql in ("SELECT password_hash FROM users", "SELECT token FROM sessions",
                    'SELECT * FROM "Users"', "SELECT * FROM main.sessions"):
            with self.subTest(sql=sql):
                result = _run_query(self.db, self.volunteer, sql)
                self.assertIn("error", result)
                self._assert_no_credentials(json.dumps(result))

    def test_database_functions_are_not_available(self):
        users_hex = b"users".hex()
        sessions_sql_hex = b"SELECT token FROM sessions".hex()
        for sql in (
            f"SELECT table_to_xml(convert_from(decode('{users_hex}', 'hex'), 'UTF8')::regclass, true, false, '')",
            f"SELECT query_to_xml(convert_from(decode('{sessions_sql_hex}', 'hex'), 'UTF8'), true, false, '')",
            "SELECT database_to_xml(true, false, '')",
            "SELECT * FROM pragma_table_info('users')",
            "SELECT load_extension('x')",
        ):
            with self.subTest(sql=sql):
                result = _run_query(self.db, self.volunteer, sql)
                self.assertIn("error", result)
                self._assert_no_credentials(json.dumps(result))

    def test_only_visible_centers_are_returned(self):
        result = _run_query(self.db, self.volunteer, "SELECT canonical_name, quantity FROM items ORDER BY 1")
        self.assertEqual(result["rows"], [{"canonical_name": "Rice 1kg", "quantity": 40.0}])

    def test_queries_cannot_modify_data(self):
        for sql in ("WITH x AS (SELECT 1) UPDATE items SET quantity = 0",
                    "WITH x AS (SELECT 1) DELETE FROM items",
                    "SELECT 1; DELETE FROM items"):
            with self.subTest(sql=sql):
                self.assertIn("error", _run_query(self.db, self.volunteer, sql))
        self._chat("WITH x AS (SELECT 1) UPDATE items SET quantity = 0")
        with SessionLocal() as db:
            self.assertEqual(db.query(Item).filter(Item.quantity == 0).count(), 0)
            self.assertEqual(db.get(User, self.volunteer_id).role, "volunteer")
            self.assertEqual(db.query(SessionToken).count(), 2)

    def test_runaway_queries_are_interrupted(self):
        with mock.patch("app.services.agent.QUERY_TIME_LIMIT_S", 0.2):
            result = _run_query(self.db, self.volunteer,
                                "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) "
                                "SELECT count(*) FROM n")
        self.assertIn("interrupted", result["error"])


if __name__ == "__main__":
    unittest.main()
