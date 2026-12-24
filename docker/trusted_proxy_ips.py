"""Resolve only explicit trusted reverse-proxy peer addresses for the web process."""
import ipaddress
import os
import socket

def exact_addresses(raw):
    return ",".join(sorted({str(ipaddress.ip_address(value.strip()))
                            for value in raw.split(",") if value.strip()}))

def trusted_addresses(explicit=None, host="rasiko-nginx-1", resolver=socket.getaddrinfo):
    if explicit is not None and explicit.strip():
        result = exact_addresses(explicit)
        if not result:
            raise ValueError("Trusted proxy addresses must be exact IP addresses")
        return result
    try:
        peers = {ipaddress.ip_address(item[4][0])
                 for item in resolver(host, None, 0, socket.SOCK_STREAM)}
        private_peers = {peer for peer in peers if peer.is_private and not peer.is_unspecified}
        if not private_peers or private_peers != peers:
            raise ValueError("Proxy DNS must resolve exclusively to local/private peers")
        return ",".join(sorted(map(str, private_peers)))
    except socket.gaierror:
        # In a stand-alone local run there is no reverse proxy; never trust arbitrary headers.
        return "127.0.0.1,::1"

if __name__ == "__main__":
    print(trusted_addresses(os.environ.get("UVICORN_FORWARDED_ALLOW_IPS"),
                            os.environ.get("RASIKO_TRUSTED_PROXY_HOST", "rasiko-nginx-1")))
