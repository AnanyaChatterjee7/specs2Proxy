"""Secrets: AWS Secrets Manager in AWS, environment variables locally."""
from __future__ import annotations

import os
import re
from typing import Protocol


class SecretsProvider(Protocol):
    def get(self, secret_id: str) -> str: ...


class AwsSecrets:
    def __init__(self, region: str | None = None):
        import boto3  # lazy

        self.client = boto3.client("secretsmanager", region_name=region)
        self._cache: dict[str, str] = {}

    def get(self, secret_id: str) -> str:
        if secret_id not in self._cache:
            self._cache[secret_id] = self.client.get_secret_value(SecretId=secret_id)["SecretString"]
        return self._cache[secret_id]


class EnvSecrets:
    """`spec2proxy/dev/prupass-test-client` -> env var SPEC2PROXY_DEV_PRUPASS_TEST_CLIENT."""

    def get(self, secret_id: str) -> str:
        name = re.sub(r"[^A-Z0-9]", "_", secret_id.upper())
        value = os.environ.get(name)
        if value is None:
            raise KeyError(f"secret {secret_id} not set (env var {name})")
        return value
