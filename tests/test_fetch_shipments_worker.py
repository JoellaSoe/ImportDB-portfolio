import importlib.util
import logging
import os
import sys
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import requests


ROOT = Path(__file__).resolve().parents[1]
WORKER_PATH = ROOT / "current_app" / "fetch_shipments.py"


def load_worker(log_path):
    worker_logger = logging.getLogger("fetch_shipments")
    for handler in worker_logger.handlers[:]:
        worker_logger.removeHandler(handler)
        handler.close()

    fake_db = types.ModuleType("db")
    fake_db.fetch_all = mock.Mock()
    fake_db.fetch_one = mock.Mock()
    fake_db.execute_query = mock.Mock(return_value=True)
    spec = importlib.util.spec_from_file_location("fetch_shipments_under_test", WORKER_PATH)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"db": fake_db}), mock.patch.dict(
        os.environ, {"FETCH_SHIPMENTS_LOG": str(log_path)}, clear=False
    ):
        spec.loader.exec_module(module)
    return module


class FakePlanAPI:
    def __init__(self, updated_at):
        self.updated_at = updated_at
        self.calls = []

    def get(self, endpoint, params=None):
        self.calls.append((endpoint, dict(params or {})))
        if len(self.calls) == 1:
            return {
                "inboundPlans": [{"inboundPlanId": "plan-1", "lastUpdatedAt": self.updated_at}],
                "pagination": {"nextToken": "page-2"},
            }
        return {
            "inboundPlans": [{"inboundPlanId": "plan-2", "lastUpdatedAt": self.updated_at}],
            "pagination": {},
        }


class FetchShipmentsWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.worker = load_worker(Path(self.tempdir.name) / "fetch_shipments.log")
        self.addCleanup(self._close_handlers)

    def _close_handlers(self):
        for handler in self.worker.logger.handlers:
            handler.close()

    def test_pagination_uses_documented_request_parameter(self):
        updated_at = datetime.now(timezone.utc).isoformat()
        api = FakePlanAPI(updated_at)

        plans = list(self.worker.iter_recent_inbound_plans(api=api, lookback_days=1, max_pages=3))

        self.assertEqual([plan["inboundPlanId"] for plan in plans], ["plan-1", "plan-2"])
        self.assertNotIn("paginationToken", api.calls[0][1])
        self.assertEqual(api.calls[1][1]["paginationToken"], "page-2")
        self.assertNotIn("nextToken", api.calls[1][1])

    def test_bad_shipment_does_not_abort_following_shipments(self):
        api = mock.Mock()
        api.get.return_value = {
            "shipments": [{"shipmentId": "bad"}, {"shipmentId": "good"}]
        }

        def build_record(plan_id, shipment_id, api):
            if shipment_id == "bad":
                raise requests.HTTPError("404")
            return {"planId": plan_id, "shipmentId": shipment_id}

        with mock.patch.object(
            self.worker,
            "iter_recent_inbound_plans",
            return_value=iter([{"inboundPlanId": "plan-1"}]),
        ), mock.patch.object(
            self.worker, "_build_shipment_record", side_effect=build_record
        ), mock.patch.object(self.worker, "save_shipment") as save_shipment:
            stats = self.worker.check_and_insert_new_shipments(api=api)

        self.assertEqual(stats["shipments"], 1)
        self.assertEqual(stats["shipment_errors"], 1)
        save_shipment.assert_called_once_with({"planId": "plan-1", "shipmentId": "good"})

    def test_permanent_404_is_not_retryable(self):
        response_404 = requests.Response()
        response_404.status_code = 404
        error_404 = requests.HTTPError(response=response_404)
        response_429 = requests.Response()
        response_429.status_code = 429
        error_429 = requests.HTTPError(response=response_429)

        self.assertFalse(self.worker.is_retryable_request_error(error_404))
        self.assertTrue(self.worker.is_retryable_request_error(error_429))
        self.assertTrue(self.worker.is_retryable_request_error(requests.Timeout()))


if __name__ == "__main__":
    unittest.main()
