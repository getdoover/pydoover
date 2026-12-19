from unittest.mock import AsyncMock

import pytest
from jsonschema import validate

from pydoover import config
from pydoover.processor.application import Application

REF = {"$secret": {"agent": "123", "name": "api_key"}}


class SecretConfig(config.Schema):
    api_key = config.Secret("API Key")


def test_secret_loads_plain_string():
    c = SecretConfig()
    c._inject_deployment_config({"api_key": "hunter2"})
    assert c.api_key.value == "hunter2"


def test_secret_unresolved_reference_raises():
    c = SecretConfig()
    c._inject_deployment_config({"api_key": REF})
    with pytest.raises(ValueError, match="not been resolved"):
        _ = c.api_key.value


def test_secret_schema_accepts_reference():
    schema = SecretConfig().to_schema()
    assert schema["properties"]["api_key"]["format"] == "doover-secret"
    validate({"api_key": REF}, schema)


@pytest.mark.asyncio
async def test_processor_resolves_secrets():
    app = Application()
    app.api.get_secret = AsyncMock(
        return_value={
            "agent_id": "123",
            "name": "api_key",
            "version": 2,
            "value": "hunter2",
        }
    )
    data = {
        "api_key": REF,
        "other": [{"$secret": {"agent": "1", "name": "x", "version": 2}}],
        "n": 1,
    }
    resolved = await app._resolve_secrets(data)
    assert resolved == {"api_key": "hunter2", "other": ["hunter2"], "n": 1}
    app.api.get_secret.assert_any_await("1", "x", 2)
    assert data["api_key"] == REF
