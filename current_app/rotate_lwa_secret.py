#!/usr/bin/env python3
"""Rotate the SP-API application secret from Amazon's SQS notifications."""

import io
import json
import logging
import os
import re
import stat
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import boto3
import requests
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import dotenv_values

ROOT_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
TOKEN_URL = "https://api.amazon.com/auth/o2/token"
ROTATION_PATH = "/applications/2023-11-30/clientSecret"
ROTATION_SCOPE = "sellingpartnerapi::client_credential:rotation"
EXPIRY_NOTICE = "APPLICATION_OAUTH_CLIENT_SECRET_EXPIRY"
NEW_SECRET_NOTICE = "APPLICATION_OAUTH_CLIENT_NEW_SECRET"
SECRET_SETTING = re.compile(r"(?m)^[ \t]*(?:export[ \t]+)?AMAZON_CLIENT_SECRET[ \t]*=[^\r\n]*")
ROTATE_WITHIN_SECONDS = 30 * 24 * 60 * 60
LOG = logging.getLogger(__name__)


class RotationError(Exception):
    """An error message that can safely be written to the service journal."""


def write_atomic(path, content):
    previous = path.stat() if path.exists() else None
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            if previous:
                if hasattr(os, "fchown"):
                    current = os.fstat(handle.fileno())
                    if (current.st_uid, current.st_gid) != (previous.st_uid, previous.st_gid):
                        os.fchown(handle.fileno(), previous.st_uid, previous.st_gid)
                os.chmod(temp_name, stat.S_IMODE(previous.st_mode))
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        Path(temp_name).unlink(missing_ok=True)


def notice_time(value):
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("An Amazon expiry timestamp must specify its time zone")
    return timestamp.timestamp()


def read_settings(path):
    return dotenv_values(path, interpolate=False)


class RotationWorker:
    def __init__(self, env_path, http):
        self.env_path = env_path.resolve(strict=True)
        self.state_path = self.env_path.with_name(f"{self.env_path.name}.lwa-rotation.json")
        self.http = http
        config = read_settings(self.env_path)
        self.client_id = config.get("AMAZON_CLIENT_ID")
        if not self.client_id or not config.get("AMAZON_CLIENT_SECRET"):
            raise RotationError("Configure AMAZON_CLIENT_ID and AMAZON_CLIENT_SECRET in ENV_FILE_PATH")
        self.queue_url = os.getenv("SPAPI_ROTATION_SQS_URL") or config.get("SPAPI_ROTATION_SQS_URL", "")
        self.region = os.getenv("SPAPI_ROTATION_REGION") or config.get("SPAPI_ROTATION_REGION") or "us-east-1"
        queue = urlsplit(self.queue_url)
        if queue.scheme != "https" or queue.netloc != f"sqs.{self.region}.amazonaws.com" or not queue.path.strip("/"):
            raise RotationError("Set SPAPI_ROTATION_SQS_URL to the HTTPS queue URL in SPAPI_ROTATION_REGION")
        self.host = os.getenv("SPAPI_ROTATION_HOST") or config.get("SPAPI_ROTATION_HOST") or "sellingpartnerapi-na.amazon.com"
        if self.host not in {f"sellingpartnerapi-{region}.amazon.com" for region in ("na", "eu", "fe")}:
            raise RotationError("SPAPI_ROTATION_HOST must be an Amazon Selling Partner API host")
        self.service = os.getenv("SYSTEMD_SERVICE") or config.get("SYSTEMD_SERVICE") or "gunicorn"
        self.systemctl = ["sudo", "-n", "systemctl"] if os.getenv("SPAPI_ROTATION_SUDO") == "1" else ["systemctl"]
        self.role_arn = config.get("AWS_ROLE_ARN") or os.getenv("AWS_ROLE_ARN")
        self.external_id = config.get("AWS_EXTERNAL_ID") or os.getenv("AWS_EXTERNAL_ID")
        self.state = json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.exists() else {}
        if self.state.get("client_id", self.client_id) != self.client_id:
            raise RotationError("The rotation state belongs to another LWA application")

    def save_state(self, **changes):
        state = {**self.state, **changes, "client_id": self.client_id}
        write_atomic(self.state_path, json.dumps(state) + "\n")
        self.state = state

    def access_token(self, secret, **grant):
        response = self.http.post(
            TOKEN_URL, data={"client_id": self.client_id, "client_secret": secret, **grant},
            timeout=30, allow_redirects=False,
        )
        if response.status_code != 200:
            raise RotationError(f"LWA rejected the token request (HTTP {response.status_code})")
        token = response.json().get("access_token")
        if not isinstance(token, str) or not token:
            raise RotationError("LWA returned no access token")
        return token

    def rotate_if_due(self):
        expires_at = self.state.get("expires_at", 0)
        if not expires_at or expires_at - time.time() > ROTATE_WITHIN_SECONDS:
            return
        if self.state.get("requested_at"):
            if time.time() - self.state["requested_at"] > 900:
                LOG.error("Waiting for the new LWA secret after a rotation request. Check SQS and Solution Provider Portal.")
            return
        config = read_settings(self.env_path)
        token = self.access_token(config["AMAZON_CLIENT_SECRET"], grant_type="client_credentials", scope=ROTATION_SCOPE)

        # A timeout can occur after Amazon accepts the request. Record intent before submission.
        self.save_state(requested_at=time.time())
        response = self.http.post(
            f"https://{self.host}{ROTATION_PATH}",
            headers={"x-amz-access-token": token, "user-agent": "ImportToysDB/1.0 (Language=Python)"},
            timeout=30, allow_redirects=False,
        )
        if response.status_code == 204:
            LOG.info("Amazon accepted LWA rotation. Waiting for the new secret notification.")
            return
        if response.status_code in {400, 401, 403, 404, 413, 415, 429}:
            self.save_state(requested_at=None)
        raise RotationError(f"SP-API rotation returned HTTP {response.status_code}")

    def apply_new_secret(self, payload):
        expiry = notice_time(payload["newClientSecretExpiryTime"])
        if expiry <= self.state.get("applied_expiry", 0) or expiry <= time.time():
            return
        secret = payload["newClientSecret"]
        if not isinstance(secret, str) or not secret or any(char in secret for char in "\r\n\0"):
            raise RotationError("Amazon's rotation message contains an invalid secret value")
        config = read_settings(self.env_path)
        refresh_token = config.get("AMAZON_REFRESH_TOKEN") or config.get("AMAZON_REFRESH_TOKEN_NA")
        if not refresh_token:
            raise RotationError("A configured Amazon refresh token is required to verify the new secret")
        self.access_token(secret, grant_type="refresh_token", refresh_token=refresh_token)

        if config.get("AMAZON_CLIENT_SECRET") != secret:
            original = self.env_path.read_bytes().decode("utf-8")
            quoted_secret = secret.replace("\\", "\\\\").replace("'", "\\'")
            updated, matches = SECRET_SETTING.subn(lambda _: f"AMAZON_CLIENT_SECRET='{quoted_secret}'", original)
            if matches != 1 or dotenv_values(stream=io.StringIO(updated), interpolate=False).get("AMAZON_CLIENT_SECRET") != secret:
                raise RotationError("ENV_FILE_PATH must contain exactly one AMAZON_CLIENT_SECRET assignment")
            write_atomic(self.env_path, updated)
        subprocess.run([*self.systemctl, "restart", "--", self.service], check=True, timeout=60)
        subprocess.run([*self.systemctl, "is-active", "--quiet", "--", self.service], check=True, timeout=10)
        self.save_state(expires_at=expiry, applied_expiry=expiry, requested_at=None)
        LOG.info("Applied the verified LWA secret and restarted %s", self.service)

    def process_message(self, body):
        notice = json.loads(body)
        if not isinstance(notice, dict):
            raise RotationError("Expected an Amazon notification object")
        if isinstance(notice.get("Message"), str):
            notice = json.loads(notice["Message"])
            if not isinstance(notice, dict):
                raise RotationError("Expected an Amazon notification object in the message")
        notice_type = notice.get("notificationType")
        if notice_type == EXPIRY_NOTICE:
            payload = notice["payload"]["applicationOAuthClientSecretExpiry"]
            if payload["clientId"] == self.client_id and not self.state.get("requested_at"):
                expiry = notice_time(payload["clientSecretExpiryTime"])
                if expiry > self.state.get("expires_at", 0):
                    self.save_state(expires_at=expiry)
                    LOG.info("Recorded Amazon's LWA expiry date")
        elif notice_type == NEW_SECRET_NOTICE:
            payload = notice["payload"]["applicationOAuthClientNewSecret"]
            if payload["clientId"] == self.client_id:
                self.apply_new_secret(payload)

    def run(self, sqs_provider):
        while True:
            try:
                sqs = sqs_provider()
                messages = sqs.receive_message(
                    QueueUrl=self.queue_url, WaitTimeSeconds=20, VisibilityTimeout=180,
                ).get("Messages", [])
                for message in messages:
                    try:
                        self.process_message(message["Body"])
                        sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=message["ReceiptHandle"])
                    except (RotationError, BotoCoreError, ClientError, requests.RequestException,
                            subprocess.SubprocessError, OSError, ValueError, TypeError, KeyError) as error:
                        LOG.error("SQS notice retained after processing failed: %s", safe_error(error))
                self.rotate_if_due()
            except (RotationError, BotoCoreError, ClientError, requests.RequestException, OSError, ValueError) as error:
                LOG.error("LWA rotation check failed: %s", safe_error(error))
                time.sleep(60)


def safe_error(error):
    return str(error) if isinstance(error, RotationError) else type(error).__name__


def sqs_client_provider(worker):
    config = read_settings(worker.env_path)
    access_key = config.get("AWS_ACCESS_KEY_ID") or config.get("AWS_ACCESS_KEY")
    secret_key = config.get("AWS_SECRET_ACCESS_KEY") or config.get("AWS_SECRET_KEY")
    if bool(access_key) != bool(secret_key):
        raise RotationError("AWS access key and secret key must be configured together")
    session = boto3.Session(
        region_name=worker.region, aws_access_key_id=access_key, aws_secret_access_key=secret_key,
        aws_session_token=config.get("AWS_SESSION_TOKEN") if access_key else None,
    )
    if not worker.role_arn:
        sqs = session.client("sqs")
        return lambda: sqs
    sts = session.client("sts")
    role = {"RoleArn": worker.role_arn, "RoleSessionName": "lwa-rotate"}
    if worker.external_id:
        role["ExternalId"] = worker.external_id
    sqs = None
    refresh_at = 0

    def get_client():
        nonlocal sqs, refresh_at
        if time.time() >= refresh_at:
            credentials = sts.assume_role(**role)["Credentials"]
            sqs = session.client(
                "sqs", aws_access_key_id=credentials["AccessKeyId"],
                aws_secret_access_key=credentials["SecretAccessKey"], aws_session_token=credentials["SessionToken"],
            )
            refresh_at = credentials["Expiration"].timestamp() - 300
        return sqs

    return get_client


def main():
    import fcntl

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    env_path = Path(os.environ.get("ENV_FILE_PATH", str(ROOT_ENV_FILE))).resolve(strict=True)
    with env_path.with_name(f"{env_path.name}.lwa-rotation.lock").open("a") as lock, requests.Session() as http:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        worker = RotationWorker(env_path, http)
        LOG.info("Listening for Amazon LWA rotation notifications in %s", worker.region)
        worker.run(sqs_client_provider(worker))


if __name__ == "__main__":
    main()
