import json
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from current_app import rotate_lwa_secret as rotation


class TestLwaRotation(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.env = Path(directory.name) / ".env"
        self.env.write_text(
            "AMAZON_CLIENT_ID=test-app\nAMAZON_CLIENT_SECRET=old-secret\n"
            "AMAZON_REFRESH_TOKEN=test-refresh\nOTHER_SETTING=keep-me\n"
            "SPAPI_ROTATION_REGION=eu-west-1\n"
            "SPAPI_ROTATION_SQS_URL=https://sqs.eu-west-1.amazonaws.com/000000000000/example-queue\n",
            encoding="utf-8",
        )
        now = datetime.fromisoformat("2026-12-01T10:00:00+00:00").timestamp()
        self.clock = self.enterContext(patch.object(rotation.time, "time", return_value=now))
        self.http = Mock()
        self.worker = rotation.RotationWorker(self.env, self.http)

    def expiry_notice(self, date="2026-12-15T10:00:00Z"):
        return json.dumps({"notificationType": rotation.EXPIRY_NOTICE, "payload": {
            "applicationOAuthClientSecretExpiry": {"clientId": "test-app", "clientSecretExpiryTime": date},
        }})

    def new_secret_notice(self, client_id="test-app"):
        return json.dumps({"notificationType": rotation.NEW_SECRET_NOTICE, "payload": {
            "applicationOAuthClientNewSecret": {
                "clientId": client_id, "newClientSecret": "replacement-test-secret",
                "newClientSecretExpiryTime": "2027-05-30T10:00:00Z",
            },
        }})

    def test_expiry_notice_schedules_one_authenticated_rotation(self):
        token = Mock(status_code=200)
        token.json.return_value = {"access_token": "test-token"}
        self.http.post.side_effect = [token, Mock(status_code=204)]
        self.worker.process_message(self.expiry_notice())
        self.worker.rotate_if_due()
        self.assertEqual(self.http.post.call_count, 2)
        token_call, api_call = self.http.post.call_args_list
        self.assertEqual(token_call.kwargs["data"]["scope"], rotation.ROTATION_SCOPE)
        self.assertEqual(api_call.kwargs["headers"]["x-amz-access-token"], "test-token")
        restarted = rotation.RotationWorker(self.env, self.http)
        restarted.process_message(self.expiry_notice())
        restarted.rotate_if_due()
        self.assertEqual(self.http.post.call_count, 2)

    def test_expiry_notice_is_preserved_until_within_rotation_window(self):
        self.worker.process_message(self.expiry_notice("2027-03-01T10:00:00Z"))
        restarted = rotation.RotationWorker(self.env, self.http)
        restarted.rotate_if_due()
        self.http.post.assert_not_called()
        self.assertGreater(restarted.state["expires_at"], self.clock.return_value)

    def test_timeout_does_not_repeat_a_possibly_accepted_rotation(self):
        token = Mock(status_code=200)
        token.json.return_value = {"access_token": "test-token"}
        self.http.post.side_effect = [token, requests.Timeout()]
        self.worker.process_message(self.expiry_notice())
        with self.assertRaises(requests.Timeout):
            self.worker.rotate_if_due()
        rotation.RotationWorker(self.env, self.http).rotate_if_due()
        self.assertEqual(self.http.post.call_count, 2)

    def test_new_secret_is_verified_and_applied_only_once(self):
        self.http.post.return_value.status_code = 200
        self.http.post.return_value.json.return_value = {"access_token": "test-token"}
        notice = self.new_secret_notice()
        with patch.object(rotation.subprocess, "run") as service:
            self.worker.process_message(notice)
            self.worker.process_message(notice)
        self.assertEqual(service.call_count, 2)
        self.assertEqual(self.http.post.call_count, 1)
        self.assertEqual(rotation.read_settings(self.env)["AMAZON_CLIENT_SECRET"], "replacement-test-secret")
        self.assertEqual(rotation.read_settings(self.env)["OTHER_SETTING"], "keep-me")
        self.assertNotIn("replacement-test-secret", self.worker.state_path.read_text(encoding="utf-8"))

    def test_sqs_keeps_message_when_restart_fails_then_retries(self):
        self.http.post.return_value.status_code = 200
        self.http.post.return_value.json.return_value = {"access_token": "test-token"}
        message = {"Body": self.new_secret_notice(), "ReceiptHandle": "test-receipt"}
        sqs = Mock()
        sqs.receive_message.side_effect = [{"Messages": [message]}, {"Messages": [message]}, KeyboardInterrupt()]
        failure = subprocess.CalledProcessError(1, "systemctl")
        with patch.object(rotation.subprocess, "run", side_effect=[failure, None, None]), self.assertLogs(rotation.LOG):
            with self.assertRaises(KeyboardInterrupt):
                self.worker.run(lambda: sqs)
        sqs.delete_message.assert_called_once_with(QueueUrl=self.worker.queue_url, ReceiptHandle="test-receipt")
        self.assertEqual(self.http.post.call_count, 2)
        self.assertIn("applied_expiry", self.worker.state)

    def test_different_application_is_ignored(self):
        self.worker.process_message(self.new_secret_notice("another-app"))
        self.http.post.assert_not_called()
        self.assertEqual(rotation.read_settings(self.env)["AMAZON_CLIENT_SECRET"], "old-secret")
