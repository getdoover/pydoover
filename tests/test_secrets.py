from unittest.mock import AsyncMock

import pytest
from jsonschema import validate

from pydoover import config
from pydoover.processor.application import Application

REF = {"$secret": {"agent": "123", "name": "api_key"}}


class SecretConfig(config.Schema):
    api_key = config.Secret("API Key")


@pytest.fixture(autouse=True)
def no_fetcher():
    yield
    config.set_secret_fetcher(None)


@pytest.mark.asyncio
async def test_fetch_returns_plain_string():
    c = SecretConfig()
    c._inject_deployment_config({"api_key": "hunter2"})
    assert await c.api_key.fetch() == "hunter2"


@pytest.mark.asyncio
async def test_fetch_reads_reference():
    fetcher = AsyncMock(return_value="hunter2")
    config.set_secret_fetcher(fetcher)
    c = SecretConfig()
    c._inject_deployment_config({"api_key": REF})
    assert await c.api_key.fetch() == "hunter2"
    fetcher.assert_awaited_once_with(123, "api_key")


def test_value_points_to_fetch():
    c = SecretConfig()
    c._inject_deployment_config({"api_key": REF})
    with pytest.raises(ValueError, match=r"await config.api_key.fetch\(\)"):
        _ = c.api_key.value


def test_secret_schema_accepts_reference():
    schema = SecretConfig().to_schema()
    assert schema["properties"]["api_key"]["format"] == "doover-secret"
    validate({"api_key": REF}, schema)


@pytest.mark.asyncio
async def test_processor_reads_each_secret_once_per_invocation():
    app = Application()
    app.api.get_secret = AsyncMock(return_value={"value": "hunter2"})
    fetch = app._secret_fetcher()
    assert await fetch(123, "api_key") == "hunter2"
    assert await fetch(123, "api_key") == "hunter2"
    app.api.get_secret.assert_awaited_once_with(123, "api_key")
    await app._secret_fetcher()(123, "api_key")
    assert app.api.get_secret.await_count == 2


def test_data_client_secret_calls():
    from unittest.mock import MagicMock

    from pydoover.api import DataClient

    client = DataClient.__new__(DataClient)
    client._request = MagicMock()
    client.list_secrets(1, inherited=True)
    client.get_secret_metadata(1, "pw")
    client.create_secret(1, "pw", "x")
    client.update_secret(1, "pw", "desc")
    client.set_secret_value(1, "pw", "y")
    client.delete_secret(1, "pw")
    client.get_secret(1, "pw")
    calls = [(c.args, c.kwargs) for c in client._request.call_args_list]
    assert calls == [
        (("GET", "/agents/1/secrets"), {"params": {"inherited": "true"}}),
        (("GET", "/agents/1/secrets/pw"), {}),
        (("POST", "/agents/1/secrets"), {"data": {"name": "pw", "value": "x"}}),
        (("PATCH", "/agents/1/secrets/pw"), {"data": {"description": "desc"}}),
        (("PUT", "/agents/1/secrets/pw/value"), {"data": {"value": "y"}}),
        (("DELETE", "/agents/1/secrets/pw"), {}),
        (("GET", "/agents/1/secrets/pw/value"), {}),
    ]
