import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import update_idealista


class CordobaSearchTests(unittest.TestCase):
    def test_cordoba_search_is_sale_only_and_limited_to_two_days(self):
        cordoba = update_idealista.LOCATIONS["cordoba"]

        self.assertEqual(cordoba["operations"], ("sale",))
        self.assertEqual(cordoba["since_date"], "Y")
        self.assertEqual(cordoba["order"], "publicationDate")
        self.assertEqual(cordoba["sort"], "desc")
        self.assertEqual(cordoba["distance"], "5000")
        self.assertEqual(cordoba["max_pages"], 5)
        self.assertTrue(cordoba["unique_properties"])

    def test_search_urls_use_since_date_for_cordoba_and_preserve_vall(self):
        cordoba = update_idealista.LOCATIONS["cordoba"]
        vall = update_idealista.LOCATIONS["vall"]

        cordoba_url = update_idealista.define_search_url(
            "sale",
            1,
            cordoba["center"],
            cordoba["distance"],
            since_date=cordoba["since_date"],
            order=cordoba["order"],
            sort=cordoba["sort"],
        )
        vall_url = update_idealista.define_search_url(
            "sale",
            1,
            vall["center"],
            vall["distance"],
        )

        self.assertIn("&sinceDate=Y", cordoba_url)
        self.assertNotIn("&since=", cordoba_url)
        self.assertIn("&order=publicationDate", cordoba_url)
        self.assertIn("&sort=desc", cordoba_url)

        self.assertIn("&order=priceDown", vall_url)
        self.assertIn("&sort=desc", vall_url)
        self.assertNotIn("sinceDate", vall_url)
        self.assertNotIn("&since=", vall_url)

    def test_process_location_makes_only_one_bounded_sale_query(self):
        sale_results = pd.DataFrame(
            [{"propertyCode": "sale-1", "operation": "sale", "updateDate": "2026-10-14", "price": 150000.0}]
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            location = {
                **update_idealista.LOCATIONS["cordoba"],
                "csv_path": str(Path(temp_dir) / "cordoba.csv"),
            }
            with (
                patch.object(update_idealista, "get_all_results", return_value=sale_results) as search,
                patch.object(update_idealista, "send_telegram_message") as telegram,
            ):
                update_idealista.process_location(location, "test-token")

        search.assert_called_once_with(
            "sale",
            "test-token",
            location["center"],
            location["distance"],
            session=None,
            max_pages=5,
            since_date="Y",
            order="publicationDate",
            sort="desc",
        )
        self.assertIn("Nuevas propiedades: 1", telegram.call_args.args[0])

    def test_pagination_stops_at_configured_max_pages(self):
        response = {
            "elementList": [{"propertyCode": "sale-1"}],
            "totalPages": 10,
            "actualPage": 1,
        }

        with (
            patch.object(update_idealista, "search_api", return_value=response) as search,
            patch.object(update_idealista.time, "sleep"),
        ):
            update_idealista.get_all_results(
                "sale",
                "test-token",
                "37.892375,-4.780324",
                "5000",
                max_pages=5,
                since_date="Y",
                order="publicationDate",
            )

        self.assertEqual(search.call_count, 5)
        self.assertIn("&sinceDate=Y", search.call_args_list[0].args[0])
        self.assertIn("&order=publicationDate", search.call_args_list[0].args[0])

    def test_update_csv_dedupes_int_and_str_property_codes_keeping_first(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            csv_path = str(Path(temp_dir) / "cordoba.csv")
            # Simulate existing CSV rows with integer propertyCode and a legacy duplicate
            existing = pd.DataFrame(
                [
                    {"propertyCode": 1001, "operation": "sale", "price": 120000.0, "updateDate": "2026-10-15"},
                    {"propertyCode": 1001, "operation": "sale", "price": 115000.0, "updateDate": "2026-10-17"},
                    {"propertyCode": 1002, "operation": "sale", "price": 200000.0, "updateDate": "2026-10-17"},
                ]
            )
            existing.to_csv(csv_path, index=False)

            # Simulate Idealista API JSON payload where propertyCode arrives as strings
            incoming = pd.DataFrame(
                [
                    {"propertyCode": "1001", "operation": "sale", "price": 110000.0, "updateDate": "2026-12-31"},
                    {"propertyCode": "1003", "operation": "sale", "price": 180000.0, "updateDate": "2026-12-31"},
                    {"propertyCode": "1003", "operation": "sale", "price": 175000.0, "updateDate": "2026-12-31"},
                ]
            )

            result = update_idealista.update_csv(
                csv_path,
                incoming,
                operation_filter="sale",
                unique_properties=True,
            )

            self.assertEqual(len(result), 3)
            saved = pd.read_csv(csv_path)
            self.assertEqual(saved["propertyCode"].tolist(), [1001, 1002, 1003])
            # Existing property 1001 must retain its original price and updateDate
            row_1001 = saved[saved["propertyCode"] == 1001].iloc[0]
            self.assertEqual(row_1001["price"], 120000.0)
            self.assertEqual(row_1001["updateDate"], "2026-10-15")
            # Duplicate inside incoming batch keeps the first row
            row_1003 = saved[saved["propertyCode"] == 1003].iloc[0]
            self.assertEqual(row_1003["price"], 180000.0)

    def test_update_csv_skips_rewrite_when_only_existing_properties_arrive(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            csv_path = Path(temp_dir) / "cordoba.csv"
            existing = pd.DataFrame(
                [{"propertyCode": 2001, "operation": "sale", "price": 150000.0, "updateDate": "2026-12-01"}]
            )
            existing.to_csv(csv_path, index=False)
            original_content = csv_path.read_text(encoding="utf-8")

            incoming = pd.DataFrame(
                [{"propertyCode": "2001", "operation": "sale", "price": 140000.0, "updateDate": "2026-12-31"}]
            )

            with patch.object(update_idealista, "get_all_results", return_value=incoming), \
                 patch.object(update_idealista, "send_telegram_message") as telegram:
                location = {
                    **update_idealista.LOCATIONS["cordoba"],
                    "csv_path": str(csv_path),
                }
                update_idealista.process_location(location, "test-token")

            self.assertEqual(csv_path.read_text(encoding="utf-8"), original_content)
            self.assertIn("Nuevas propiedades: 0", telegram.call_args.args[0])

    def test_search_api_fails_fast_with_body_on_http_400(self):
        class FakeResponse:
            status_code = 400
            text = '{"message":"Invalid parameter: order"}'

            def raise_for_status(self):
                raise update_idealista.requests.exceptions.HTTPError("400", response=self)

        class FakeSession:
            def __init__(self):
                self.calls = 0

            def post(self, *args, **kwargs):
                self.calls += 1
                return FakeResponse()

        session = FakeSession()
        with self.assertRaises(update_idealista.requests.exceptions.HTTPError) as ctx:
            update_idealista.search_api("https://api.idealista.com/3.5/es/search", "tok", session=session)

        self.assertEqual(session.calls, 1)
        self.assertIn("Invalid parameter: order", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
