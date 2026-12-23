import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

try:
    from fastapi.testclient import TestClient

    import dashboard
    import main

    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False


@unittest.skipUnless(HAS_FASTAPI, "fastapi is not installed")
class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(dashboard.app)

    def test_vercel_entrypoint_exposes_app(self):
        self.assertIs(main.app, dashboard.app)

    def test_health(self):
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")

    def test_config_has_no_secrets(self):
        response = self.client.get("/api/config")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertNotIn("api_key", payload)
        self.assertNotIn("secret_key", payload)
        self.assertEqual(payload["margin_coin"], "USDT")

    def test_engine_without_url(self):
        response = self.client.get("/api/engine")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["connected"])

    def test_index_renders(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Bitunix Futures Agent", response.text)
        self.assertIn("dashboard-only", response.text)


if __name__ == "__main__":
    unittest.main()
