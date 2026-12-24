import asyncio
import importlib.util
from pathlib import Path
import socket
import pytest
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

spec = importlib.util.spec_from_file_location("trusted_proxy_ips", Path(__file__).resolve().parents[3] / "docker" / "trusted_proxy_ips.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)

def test_exact_proxy_addresses_only():
    assert bootstrap.trusted_addresses("172.18.0.7,172.18.0.7") == "172.18.0.7"
    for bad in ("*", "172.18.0.0/16", "example.com"):
        with pytest.raises(ValueError):
            bootstrap.trusted_addresses(bad)

def test_dns_scope_and_fail_closed():
    def resolver(*args):
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("172.18.0.7", 0))]
    assert bootstrap.trusted_addresses(resolver=resolver) == "172.18.0.7"
    def missing(*args):
        raise socket.gaierror()
    assert bootstrap.trusted_addresses(resolver=missing) == "127.0.0.1,::1"

def test_forwarded_ip_chain_rejects_untrusted_spoof():
    seen = []
    async def app(scope, receive, send):
        seen.append(scope["client"][0])
    mw = ProxyHeadersMiddleware(app, trusted_hosts="172.18.0.7")
    headers=[(b"x-forwarded-for",b"198.51.100.99, 203.0.113.10")]
    async def invoke(peer):
        await mw({"type":"http", "client":(peer,1234), "scheme":"http", "headers":headers}, None, None)
    asyncio.run(invoke("172.18.0.7"))
    asyncio.run(invoke("172.18.0.9"))
    assert seen == ["203.0.113.10", "172.18.0.9"]
