import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from pool_prices.logsafe import describe_error

SECRET = "s3cr3t-api-key"
SECRET_URL = URL(f"https://eth-mainnet.example/v2/{SECRET}?apikey={SECRET}")


def http_error(status: int, url: URL = SECRET_URL) -> aiohttp.ClientResponseError:
    info = aiohttp.RequestInfo(url, "POST", CIMultiDictProxy(CIMultiDict()), url)
    return aiohttp.ClientResponseError(info, (), status=status, message="Unauthorized")


def test_http_error_is_described_by_type_and_status_only() -> None:
    error = http_error(401)
    assert SECRET in repr(error)  # precondition: the raw error does leak the key

    assert describe_error(error) == "ClientResponseError (status 401)"


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError(f"cannot connect to {SECRET_URL}"),
        TimeoutError(),
        RuntimeError(SECRET),
        ValueError(),
    ],
    ids=["connection", "timeout", "runtime", "value"],
)
def test_error_message_is_never_included(error: BaseException) -> None:
    described = describe_error(error)

    assert described == type(error).__name__
    assert SECRET not in described


def test_non_integer_status_is_ignored() -> None:
    error = RuntimeError(SECRET)
    error.status = "401 " + SECRET  # type: ignore[attr-defined]

    assert describe_error(error) == "RuntimeError"


def test_subclass_name_is_used() -> None:
    class RpcDown(ConnectionError):
        pass

    assert describe_error(RpcDown(SECRET)) == "RpcDown"
