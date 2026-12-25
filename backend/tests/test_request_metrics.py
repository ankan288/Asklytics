from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.telemetry import RequestMetrics
import json
import unittest


class TestMetrics(unittest.TestCase):
    def test_private_route_and_percentile(self):
        api = FastAPI()
        api.add_middleware(RequestMetrics)

        @api.get("/items/{item}")
        def item(item: str):
            return {"ok": True}

        with TestClient(api) as client, self.assertLogs("uvicorn.error", "INFO") as logs:
            for key in ("one", "two"):
                result = client.get("/items/" + key + "?token=private")
                self.assertEqual(result.json(), {"ok": True})
        row = json.loads(logs.records[-1].getMessage())
        self.assertEqual(row["route"], "/items/{item}")
        self.assertEqual(row["samples"], 2)
        self.assertGreaterEqual(row["p95_ms"], row["ms"])
        self.assertNotIn("private", str(logs.output))
