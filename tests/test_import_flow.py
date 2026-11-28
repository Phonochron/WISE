import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from app import app
from wise_ai.config import MODEL_PATH
from wise_ai.data_store import get_active_import, list_imports, list_prediction_summaries, load_active_analysis
from wise_ai.import_data import read_uploaded_data
from wise_ai.model_monitoring import model_fingerprint
from wise_ai.validation import InputValidationError
from wise_ai.web import batch


class FakeModel:
    def predict_proba(self, features):
        return np.tile([0.2, 0.8], (len(features), 1))


def sample_dataframe(product_name="Apple"):
    return pd.DataFrame([{
        "Product_ID": "P-1",
        "Product_Name": product_name,
        "Branch": "Jakarta",
        "Category": "Fruit",
        "Initial_Stock": 100,
        "Sold_Quantity": 60,
        "Remaining_Stock": 40,
        "Expiry_Days_Left": 2,
        "Price": 25000,
        "Discount_Applied": 10,
        "Temperature_(°C)": 27.5,
        "Historical_Avg_Sales": 50,
        "Waste_Amount": 4,
    }])


class ImportFlowTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database_path = str(Path(self.directory.name) / "wise.db")
        database_patch = patch.dict(app.config, {"DATABASE_PATH": self.database_path})
        database_patch.start()
        self.addCleanup(database_patch.stop)
        self.client = app.test_client()

    def upload_csv(self, frame, name="stock.csv"):
        content = frame.to_csv(index=False).encode("utf-8-sig")
        with patch("wise_ai.prediction_engine.load_model", return_value=FakeModel()):
            return self.client.post(
                "/upload",
                data={"data_file": (BytesIO(content), name)},
                content_type="multipart/form-data",
            )

    def test_upload_switches_dashboard_api_and_export_to_active_data(self):
        self.assertEqual(self.client.get("/upload").status_code, 200)
        self.assertIsNone(get_active_import(self.database_path))

        response = self.upload_csv(sample_dataframe())
        self.assertEqual(response.status_code, 302)
        self.assertEqual(get_active_import(self.database_path)["row_count"], 1)
        self.assertEqual(load_active_analysis(self.database_path)["risk_level"].tolist(), ["High"])
        dashboard = self.client.get("/dashboard")
        self.assertIn(b"Apple", dashboard.data)
        self.assertIn(b"metric-chart-row", dashboard.data)
        self.assertIn(b"Risiko per cabang", dashboard.data)
        self.assertIn(b'href="/products?branch=Jakarta"', dashboard.data)
        self.assertIn(b'href="/products?category=Fruit"', dashboard.data)
        self.assertIn(b"Risiko per kategori", dashboard.data)
        self.assertNotIn(b"cdn.plot.ly", dashboard.data)
        self.assertEqual(self.client.get("/api/data/critical").json[0]["Product_Name"], "Apple")

        exported = self.client.get("/export")
        self.assertEqual(exported.status_code, 200)
        sheet = pd.read_excel(BytesIO(exported.data))
        self.assertEqual(sheet.loc[0, "Product_Name"], "Apple")
        self.assertEqual(sheet.loc[0, "risk_level"], "High")

        self.assertEqual(self.upload_csv(sample_dataframe("Pear"), "next.csv").status_code, 302)
        self.assertEqual([item["filename"] for item in list_imports(self.database_path)], ["next.csv", "stock.csv"])
        self.assertEqual(self.client.get("/api/data/critical").json[0]["Product_Name"], "Pear")

    def test_pages_keep_product_links_on_the_batch_they_loaded(self):
        def import_after_loading(frame):
            self.assertEqual(self.upload_csv(sample_dataframe("New Fruit"), "new.csv").status_code, 302)
            return frame

        for route in ("/products", "/dashboard"):
            with self.subTest(route=route):
                self.assertEqual(self.upload_csv(sample_dataframe("Old Fruit"), "old.csv").status_code, 302)
                old_id = get_active_import(self.database_path)["id"]

                with patch("wise_ai.web.operations.branch_scope", side_effect=import_after_loading):
                    page = self.client.get(route)

                new_id = get_active_import(self.database_path)["id"]
                self.assertGreater(new_id, old_id)
                self.assertEqual(page.status_code, 200)
                self.assertIn(b"Old Fruit", page.data)
                self.assertIn(f'href="/products/{old_id}/0"'.encode(), page.data)
                self.assertNotIn(f'href="/products/{new_id}/0"'.encode(), page.data)
                if route == "/dashboard":
                    self.assertIn(b"old.csv", page.data)
                self.assertIn(b"Old Fruit", self.client.get(f"/products/{old_id}/0").data)
                self.assertIn(b"New Fruit", self.client.get(route).data)

    def test_first_upload_does_not_relabel_sample_product_links(self):
        def load_sample_during_first_import():
            self.assertEqual(self.upload_csv(sample_dataframe("New Fruit")).status_code, 302)
            return sample_dataframe("Sample Fruit")

        with (
            patch("wise_ai.web.batch._sample_cache", None),
            patch("wise_ai.web.batch.load_raw_data", side_effect=load_sample_during_first_import),
            patch("wise_ai.prediction_engine.load_model", return_value=FakeModel()),
        ):
            page = self.client.get("/products")

        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Sample Fruit", page.data)
        self.assertIn(b'href="/products/0/0"', page.data)

    def test_sample_analysis_is_reused_across_routes(self):
        with (
            patch("wise_ai.web.batch._sample_cache", None),
            patch("wise_ai.web.batch.load_raw_data", return_value=sample_dataframe("Sample Fruit")) as load_sample,
            patch("wise_ai.prediction_engine.load_model", return_value=FakeModel()) as load_model,
        ):
            for route in ("/dashboard", "/products", "/products/0/0", "/api/data/alerts", "/export"):
                self.assertEqual(self.client.get(route).status_code, 200)
            load_sample.assert_called_once()
            load_model.assert_called_once()

            self.assertEqual(self.upload_csv(sample_dataframe("Imported Fruit")).status_code, 302)
            self.assertIn(b"Imported Fruit", self.client.get("/products").data)
            self.assertIn(b"Sample Fruit", self.client.get("/products/0/0").data)

    def test_sample_cache_refreshes_on_artifact_changes_and_returns_copies(self):
        raw = Path(self.directory.name) / "sample.xlsx"
        model = Path(self.directory.name) / "sample.ubj"
        raw.write_bytes(b"sample")
        model.write_bytes(b"model")

        with (
            patch.multiple(batch, _sample_cache=None, RAW_DATA_PATH=raw, MODEL_PATH=model),
            patch.object(batch, "load_raw_data", return_value=sample_dataframe()) as load_sample,
            patch("wise_ai.prediction_engine.load_model", return_value=FakeModel()),
        ):
            first = batch.load_sample_analysis()
            first.loc[0, "Product_Name"] = "Changed by caller"
            self.assertEqual(batch.load_sample_analysis().loc[0, "Product_Name"], "Apple")
            load_sample.assert_called_once()

            raw.write_bytes(b"updated sample")
            load_sample.return_value = sample_dataframe("Pear")
            self.assertEqual(batch.load_sample_analysis().loc[0, "Product_Name"], "Pear")
            self.assertEqual(load_sample.call_count, 2)

            model.write_bytes(b"updated model")
            batch.load_sample_analysis()
            self.assertEqual(load_sample.call_count, 3)

    def test_invalid_upload_keeps_previous_import_active(self):
        self.upload_csv(sample_dataframe())
        invalid = sample_dataframe().drop(columns=["Price"])
        response = self.upload_csv(invalid, "broken.csv")
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Missing columns", response.data)
        self.assertEqual(get_active_import(self.database_path)["filename"], "stock.csv")
        self.assertEqual(len(list_imports(self.database_path)), 1)

    def test_xlsx_upload_and_export_escapes_formula_text(self):
        frame = sample_dataframe()
        workbook = BytesIO()
        frame.to_excel(workbook, index=False)
        workbook.seek(0)
        with patch("wise_ai.prediction_engine.load_model", return_value=FakeModel()):
            response = self.client.post(
                "/upload",
                data={"data_file": (workbook, "stock.xlsx")},
                content_type="multipart/form-data",
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.upload_csv(sample_dataframe("=2+2"), "formula.csv").status_code, 302)
        exported = pd.read_excel(BytesIO(self.client.get("/export").data))
        self.assertEqual(exported.loc[0, "Product_Name"], "'=2+2")

    def test_rejects_invalid_format_empty_identity_and_oversize_file(self):
        with self.assertRaisesRegex(InputValidationError, "CSV or XLSX"):
            read_uploaded_data("stock.txt", b"test")
        invalid = sample_dataframe()
        invalid.loc[0, "Branch"] = " "
        with self.assertRaisesRegex(InputValidationError, "Branch"):
            read_uploaded_data("stock.csv", invalid.to_csv(index=False).encode())
        response = self.client.post(
            "/upload",
            data={"data_file": (BytesIO(b"a" * (10 * 1024 * 1024 + 1)), "big.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 413)

    def test_bundled_excel_can_be_imported_with_real_model(self):
        source = Path(__file__).resolve().parents[1] / "data" / "raw" / "dataset_1000.xlsx"
        response = self.client.post(
            "/upload",
            data={"data_file": (BytesIO(source.read_bytes()), "dataset_1000.xlsx")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(get_active_import(self.database_path)["row_count"], 1000)
        self.assertEqual(len(load_active_analysis(self.database_path)), 1000)
        self.assertEqual(list_prediction_summaries(self.database_path)[0]["model_sha256"], model_fingerprint(MODEL_PATH))


if __name__ == "__main__":
    unittest.main()
