import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from test_import_flow import sample_dataframe
from wise_ai.data_store import get_user_by_name, save_analysis, save_user
from wise_ai.web import create_app
from werkzeug.security import generate_password_hash


class TeamOnboardingTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "wise.db"
        self.app = create_app({"DATABASE_PATH": self.database, "AUTH_REQUIRED": True, "SECRET_KEY": "test"})

    def test_demo_only_shows_sample_data(self):
        import_id = save_analysis(self.database, "private-stock.csv", sample_dataframe("Private inventory"))
        client = self.app.test_client()
        home = client.get("/")
        self.assertIn(b'href="/demo"', home.data)
        self.assertIn(b'Masuk Tim', home.data)
        for endpoint in ("/demo", "/demo/products?risk=High", "/demo/products/0"):
            page = client.get(endpoint)
            self.assertEqual(page.status_code, 200)
            self.assertIn(b"Dataset contoh", page.data)
            self.assertNotIn(b"Private inventory", page.data)
            self.assertNotIn(b'href="/upload"', page.data)
        self.assertIn(b'href="/demo/products?risk=High"', client.get("/demo").data)
        self.assertEqual(client.get(f"/products/{import_id}/0?demo=True").status_code, 302)
        self.assertEqual(client.get("/api/data/critical?demo=True").status_code, 401)

    def test_invite_activates_one_branch_account(self):
        save_user(self.database, "admin", generate_password_hash("admin-password"), "admin", None)
        admin = self.app.test_client()
        admin.get("/login")
        with admin.session_transaction() as session:
            token = session["login_token"]
        self.assertEqual(admin.post("/login", data={
            "login_token": token, "username": "admin", "password": "admin-password",
        }).status_code, 302)
        admin.get("/admin")
        with admin.session_transaction() as session:
            token = session["review_token"]
        result = admin.post("/admin/invites", data={"review_token": token, "branch": "Jakarta"})
        self.assertEqual(result.status_code, 200)
        code = re.search(rb'id="new-invite-code">([^<]+)', result.data)[1].decode()
        self.assertNotIn(code.encode(), admin.get("/admin").data)
        client = self.app.test_client()
        form = {"code": code, "username": "andrew.wijaya", "full_name": "Andrew Wijaya",
                "password": "staff-password", "branch": "Bandung"}
        client.get("/join")
        with client.session_transaction() as session:
            token = session["join_token"]
        result = client.post("/join", data={**form, "join_token": token})
        self.assertEqual(result.status_code, 303)
        self.assertEqual(result.location, "/dashboard")
        self.assertEqual(client.get(result.location).status_code, 200)
        self.assertEqual(client.get("/admin").status_code, 403)
        self.assertEqual(get_user_by_name(self.database, form["username"])["branch"], "Jakarta")
        self.assertIn(b"Andrew Wijaya", admin.get("/admin").data)
        other = self.app.test_client()
        other.get("/join")
        with other.session_transaction() as session:
            token = session["join_token"]
        result = other.post("/join", data={**form, "join_token": token, "username": "second-user"})
        self.assertEqual(result.status_code, 400)
        self.assertIsNone(get_user_by_name(self.database, "second-user"))
        other.get("/login")
        with other.session_transaction() as session:
            token = session["login_token"]
        response = other.post("/login", data={
            "login_token": token, "username": form["username"], "password": form["password"],
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.location.endswith("/dashboard"))
