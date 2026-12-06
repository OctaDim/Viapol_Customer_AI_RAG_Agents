"""Read a public comparison page without sending traveler context or credentials."""
import http.client
import ipaddress
import re
import socket
from urllib.parse import urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from .pricing import money


def public_address(host, port):
    try:
        addresses = list(dict.fromkeys(
            info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        ))
    except OSError:
        return None
    if not addresses or not all(ipaddress.ip_address(address).is_global for address in addresses):
        return None
    return addresses[0]


def read(raw, cfg):
    settings = cfg["comparison"]
    timeout = cfg["timeouts"]["viapol_website_seconds"]
    for _ in range(settings["redirect_limit"] + 1):
        try:
            url = urlsplit(raw)
            scheme = url.scheme
            if (scheme not in {"http", "https"} or not url.hostname or url.username or url.password
                    or url.port not in (None, 443 if scheme == "https" else 80)):
                return None
            port = url.port or (443 if scheme == "https" else 80)
            address = public_address(url.hostname, port)
            if not address:
                return None
            cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
            client = cls(url.hostname, port, timeout=timeout)
            # Connect to the IP just checked above. HTTPS still verifies the original hostname.
            client._create_connection = lambda _address, *_args, **_kwargs: socket.create_connection(
                (address, port), timeout=timeout
            )
            try:
                path = urlunsplit(("", "", url.path or "/", url.query, ""))
                client.request("GET", path, headers={"Accept": "text/html", "Accept-Encoding": "identity"})
                response = client.getresponse()
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.getheader("Location")
                    if not location:
                        return None
                    raw = urljoin(raw, location)
                    continue
                if response.status != 200 or "text/html" not in response.getheader("Content-Type", ""):
                    return None
                limit = settings["page_limit_bytes"]
                content = response.read(limit + 1)
                if len(content) <= limit:
                    return extract(content)
                return None
            finally:
                client.close()
        except (OSError, ValueError, http.client.HTTPException):
            return None
    return None


def extract(content):
    soup = BeautifulSoup(content, "html.parser")
    for node in soup.select("script, style, header, nav, footer"):
        node.decompose()
    surface = soup.select_one("main") or soup.body or soup
    body = " ".join(surface.stripped_strings).replace("\xad", "")
    match = re.search(r'(?:цена|стоимость|price)\s*[:—-]?\s*([^.!?\n]{1,60})', body, re.I)
    reference = money(match[1]) if match else []
    quote = {"amount": str(reference[0][0]), "currency": reference[0][1]} if len(reference) == 1 else None
    if quote and not re.search(r'с\s+человека|за\s+человека|на\s+человека|per\s+person', body, re.I):
        quote = None
    return {"text": body, "reference": quote}
