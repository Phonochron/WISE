import os
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from uuid import uuid4

import pandas as pd
from psycopg import connect, sql
from psycopg.conninfo import conninfo_to_dict
from werkzeug.security import generate_password_hash

from migrate_database import prepare_database
from test_import_flow import sample_dataframe
from wise_ai import data_store
from wise_ai.config import FEATURE_COLUMNS
from wise_ai.data_store import (
    clear_auth_attempts, create_signup_request, get_active_import, get_product_outcome,
    get_product_reviews, join_team, list_prediction_summaries, list_signup_requests, record_auth_attempt,
    resolve_signup_request, save_model_evaluation, save_product_outcome, save_product_review,
    save_team_invite, save_user,
)
from wise_ai.web import create_app


class VercelTests(unittest.TestCase):
    def test_vercel_requires_persistent_db_and_key_and_serves_static(self):
        settings = {
            "VERCEL": "1", "VERCEL_ENV": "preview",
            "WISE_DATABASE_URL": "", "WISE_SECRET_KEY": "",
        }
        with patch.dict(os.environ, settings):
            with self.assertRaisesRegex(RuntimeError, "WISE_DATABASE_URL"):
                create_app()
            os.environ["WISE_DATABASE_URL"] = "postgresql://example.invalid/wise"
            with self.assertRaisesRegex(RuntimeError, "WISE_SECRET_KEY"):
                create_app()
            os.environ["WISE_SECRET_KEY"] = "x" * 32
            app = create_app()
            client = app.test_client()
            self.assertTrue(app.config["SESSION_COOKIE_SECURE"])
            self.assertEqual(app.config["MAX_CONTENT_LENGTH"], 4_000_000)
            self.assertEqual(client.get("/dashboard").status_code, 302)
            with client.get("/static/css/style.css") as response:
                self.assertEqual(response.status_code, 200)


@unittest.skipUnless(os.getenv("WISE_TEST_POSTGRES_URL"), "Set WISE_TEST_POSTGRES_URL for PostgreSQL integration")
class PostgresParityTests(unittest.TestCase):
    def test_migrate_and_preserve_operational_outputs(self):
        connection_settings = conninfo_to_dict(os.environ["WISE_TEST_POSTGRES_URL"])
        schema = f"wise_test_{uuid4().hex}"
        with connect(**connection_settings) as connection:
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        self.addCleanup(self.drop_test_schema, connection_settings, schema)
        # The application accepts a URL, so scope every connection to the disposable schema.
        parsed = urlsplit(os.environ["WISE_TEST_POSTGRES_URL"])
        parameters = dict(parse_qsl(parsed.query))
        parameters["options"] = f"-c search_path={schema}"
        target = parsed._replace(query=urlencode(parameters, quote_via=quote)).geturl()

        with TemporaryDirectory() as directory:
            source = Path(directory) / "wise.db"
            frame = sample_dataframe("Apel")
            frame.loc[1] = {**frame.iloc[0].to_dict(), "Product_ID": "B-1", "Product_Name": "Roti", "Branch": "Bandung"}
            source_client = create_app({"DATABASE_PATH": source, "AUTH_REQUIRED": False}).test_client()
            response = source_client.post("/upload", data={"data_file": (BytesIO(frame.to_csv(index=False).encode()), "stock.csv")})
            self.assertEqual(response.status_code, 302)
            import_id = get_active_import(source)["id"]
            save_product_review(source, import_id, 0, "discount", "completed", "Tinjau stok")
            save_product_outcome(source, import_id, 0, {
                "outcome_date": "2026-11-01", "sold_units": 5, "donated_units": 0,
                "redistributed_units": 0, "wasted_units": 1, "revenue_value": 15000.25,
                "waste_value": None, "note": "Tercatat",
            })
            save_model_evaluation(source, {"file": "eval.csv", "model_sha256": "example", "evaluation_kind": "test", "metrics": {}})
            save_user(source, "admin", generate_password_hash("admin-password-test"), "admin", None)
            create_signup_request(source, "staff", generate_password_hash("staff-password-test"), "Jakarta")
            prepare_database(target, source)
            with self.assertRaisesRegex(ValueError, "empty"):
                prepare_database(target, source)

            target_client = create_app({"DATABASE_PATH": target, "AUTH_REQUIRED": False}).test_client()
            for endpoint in ("/api/data/critical", "/api/data/branches", "/api/data/alerts"):
                self.assertEqual(target_client.get(endpoint).json, source_client.get(endpoint).json)
            payload = {field: float(frame.iloc[0][field]) for field in FEATURE_COLUMNS}
            expected = source_client.post("/api/predict", json=payload)
            actual = target_client.post("/api/predict", json=payload)
            self.assertEqual(actual.status_code, 200)
            self.assertEqual(actual.json, expected.json)
            pd.testing.assert_frame_equal(
                pd.read_excel(BytesIO(target_client.get("/export").data)),
                pd.read_excel(BytesIO(source_client.get("/export").data)),
            )
            self.assertEqual(list_prediction_summaries(target, "Jakarta"), list_prediction_summaries(source, "Jakarta"))
            self.assertEqual(get_product_reviews(target, import_id, 0), get_product_reviews(source, import_id, 0))
            outcome, _ = get_product_outcome(source, import_id, 0)
            self.assertEqual(get_product_outcome(target, import_id, 0)[0], outcome)
            save_product_outcome(target, import_id, 0, {**outcome, "sold_units": 6})
            self.assertEqual(get_product_outcome(target, import_id, 0)[0]["sold_units"], 6)

            with connect(target) as connection:
                connection.execute("DROP TABLE team_profiles, team_invites")
            save_team_invite(target, "fixture-code", "Jakarta", 200)
            invited_id = join_team(target, "fixture-code", "invited", "Petugas Jakarta", "unused-hash", 100)
            self.assertGreater(invited_id, 1)
            request_id = list_signup_requests(target)[0]["id"]
            self.assertTrue(resolve_signup_request(target, request_id, True))
            client = create_app({"DATABASE_PATH": target, "AUTH_REQUIRED": True}).test_client()
            client.get("/login")
            with client.session_transaction() as session:
                token = session["login_token"]
            self.assertEqual(client.post("/login", data={
                "login_token": token, "username": "staff", "password": "staff-password-test",
            }).status_code, 302)
            products = client.get("/products")
            self.assertEqual(products.status_code, 200)
            self.assertIn(b"Apel", products.data)
            self.assertNotIn(b"Roti", products.data)
            self.assertEqual(client.get("/upload").status_code, 403)
            opened = []
            connect_for_request = data_store._connect

            def track_connection(database):
                connection = connect_for_request(database)
                opened.append(connection)
                return connection

            with patch.object(data_store, "_connect", side_effect=track_connection):
                self.assertEqual(client.get("/model-monitoring").status_code, 200)
            self.assertEqual(len(opened), 1)
            self.assertTrue(opened[0].closed)
            self.assertTrue(all(record_auth_attempt(target, "test-key") for _ in range(10)))
            self.assertFalse(record_auth_attempt(target, "test-key"))
            clear_auth_attempts(target, "test-key")
            self.assertTrue(record_auth_attempt(target, "test-key"))
            target_client.post("/upload", data={"data_file": (BytesIO(frame.to_csv(index=False).encode()), "next.csv")})
            self.assertGreater(get_active_import(target)["id"], import_id)

    @staticmethod
    def drop_test_schema(settings, schema):
        with connect(**settings) as connection:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
