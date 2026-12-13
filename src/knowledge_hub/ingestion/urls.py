"""URL detection in messages and URL canonicalization for de-duplication."""

from __future__ import annotations

import contextlib
import re
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

# Query parameters that only track the visitor and never change the content.
TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "gclsrc",
        "dclid",
        "gbraid",
        "wbraid",
        "msclkid",
        "yclid",
        "twclid",
        "ttclid",
        "li_fat_id",
        "igshid",
        "igsh",
        "mc_cid",
        "mc_eid",
        "_hsenc",
        "_hsmi",
        "__hstc",
        "__hssc",
        "__hsfp",
        "hsctatracking",
        "mkt_tok",
        "oly_anon_id",
        "oly_enc_id",
        "vero_id",
        "vero_conv",
        "wickedid",
        "rb_clickid",
        "s_cid",
        "spm",
        "scm",
        "_ga",
        "_gl",
        "ref_src",
        "ref_url",
        "cmpid",
        "sr_share",
        "ncid",
        "trk",
        "trkcampaign",
        "sc_campaign",
        "sc_channel",
        "sc_content",
        "sc_medium",
        "sc_outcome",
        "sc_geo",
        "sc_country",
        "utm",
        "si",
        "share_id",
        "smid",
        "at_medium",
        "at_campaign",
        "xtor",
        "ito",
    }
)
TRACKING_PREFIXES = ("utm_", "pk_", "mtm_", "matomo_", "hsa_", "_bta_")

_URL_RE = re.compile(r"""(?i)\bhttps?://[^\s<>"'`]+""")
_TRAILING_PUNCT = ".,;:!?)]}'\"»…"


def find_urls(text: str) -> list[str]:
    """Return http(s) URLs in a message, in order, without duplicates and trailing punctuation."""
    found: list[str] = []
    for match in _URL_RE.finditer(text or ""):
        url = match.group(0)
        while url and url[-1] in _TRAILING_PUNCT:
            # Keep a closing parenthesis that balances one inside the URL (Wikipedia style).
            if url[-1] == ")" and url.count("(") >= url.count(")"):
                break
            url = url[:-1]
        if url and url not in found:
            found.append(url)
    return found


def strip_urls(text: str, urls: list[str]) -> str:
    """Remove the given URLs from text and return the remaining note (whitespace-normalised)."""
    for url in urls:
        text = text.replace(url, " ")
    return re.sub(r"\s+", " ", text).strip()


def _is_tracking(name: str) -> bool:
    lowered = name.lower()
    return lowered in TRACKING_PARAMS or lowered.startswith(TRACKING_PREFIXES)


def canonicalize_url(url: str) -> str:
    """Normalise a URL so that trivially different forms of the same document compare equal.

    - lower-cases scheme and host, removes default ports, IDNA-encodes the host
    - removes the fragment, except hash-routes (``#!/`` or ``#/``) used by single-page apps
    - removes tracking parameters (``utm_*``, ``fbclid``...) but keeps every other parameter,
      sorted, because parameters such as ``?id=`` or ``?v=`` identify different content
    - normalises percent-encoding and removes a trailing slash (except for the root path)
    """
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").rstrip(".").lower()
    with contextlib.suppress(UnicodeError):
        host = host.encode("idna").decode("ascii")
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    port = parts.port
    netloc = host if port is None or (scheme, port) in (("http", 80), ("https", 443)) else f"{host}:{port}"

    path = quote(unquote(parts.path or "/"), safe="/:@!$&'()*+,;=-._~%")
    path = re.sub(r"/{2,}", "/", path)
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/") or "/"

    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _is_tracking(k)]
    query = urlencode(sorted(params), doseq=True)

    fragment = parts.fragment if parts.fragment.startswith(("!/", "/")) else ""
    return urlunsplit((scheme, netloc, path, query, fragment))


def same_site(a: str, b: str) -> bool:
    """True when two URLs share a host, ignoring a leading ``www.``."""

    def host(u: str) -> str:
        h = (urlsplit(u).hostname or "").lower()
        return h[4:] if h.startswith("www.") else h

    return bool(host(a)) and host(a) == host(b)
