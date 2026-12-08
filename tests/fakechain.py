import asyncio
from collections.abc import Callable
from typing import Any

from aiohttp import web
from eth_abi.abi import decode, encode

from pool_prices.chain.multicall import MULTICALL3_ADDRESS, selector

FAIL = object()

WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
DAI = "0x6B175474E89094C44Da98b954EedeAC495271d0F"

Responder = bytes | object | Callable[[bytes], bytes | object]


def addr(i: int) -> str:
    return f"0x{i:040x}"


def reserves_data(reserve0: int, reserve1: int) -> bytes:
    return encode(["uint112", "uint112", "uint32"], [reserve0, reserve1, 1_700_000_000])


class FakeChain:
    def __init__(self) -> None:
        self.url = ""
        self.contracts: dict[str, Any] = {}
        self.chunk_sizes: list[int] = []
        self.seen_call_data: set[bytes] = set()
        self.eth_call_blocks: list[Any] = []
        self.block_number = 100
        self.delay = 0.0
        self.fail_requests = False
        self.http_failures: list[int] = []
        self.active = 0
        self.max_active = 0
        self.chain_id = 1
        self.chain_id_delay = 0.0
        self.methods: list[str] = []

    @property
    def rpc_calls(self) -> int:
        return len(self.chunk_sizes)

    async def handle(self, request: web.Request) -> web.Response:
        if self.http_failures:
            return web.Response(status=self.http_failures.pop(0))
        body = await request.json()
        method = body["method"]
        self.methods.append(method)
        if method == "eth_chainId":
            await asyncio.sleep(self.chain_id_delay)
            return self._ok(body, hex(self.chain_id))
        if method == "eth_blockNumber":
            return self._ok(body, hex(self.block_number))
        if method != "eth_call":
            return self._error(body, f"unsupported method {method}")
        if self.fail_requests:
            return self._error(body, "rpc is down")

        call = body["params"][0]
        assert call["to"].lower() == MULTICALL3_ADDRESS.lower()
        self.eth_call_blocks.append(body["params"][1] if len(body["params"]) > 1 else None)
        data = bytes.fromhex(call.get("data", call.get("input"))[2:])
        assert data[:4] == selector("aggregate3((address,bool,bytes)[])")
        (calls,) = decode(["(address,bool,bytes)[]"], data[4:])

        self.chunk_sizes.append(len(calls))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.delay)
            results = []
            for target, _allow_failure, call_data in calls:
                self.seen_call_data.add(call_data)
                response = self.contracts.get(target.lower(), b"")
                if callable(response):
                    response = response(call_data)
                results.append((False, b"") if response is FAIL else (True, response))
        finally:
            self.active -= 1
        return self._ok(body, "0x" + encode(["(bool,bytes)[]"], [results]).hex())

    @staticmethod
    def _ok(body: dict[str, Any], result: Any) -> web.Response:
        return web.json_response({"jsonrpc": "2.0", "id": body["id"], "result": result})

    @staticmethod
    def _error(body: dict[str, Any], message: str) -> web.Response:
        return web.json_response(
            {"jsonrpc": "2.0", "id": body["id"], "error": {"code": -32000, "message": message}}
        )
