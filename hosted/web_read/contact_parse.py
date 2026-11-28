"""Find a website's published contact details: emails, phone numbers and social profiles.

Pure functions over a page's HTML (testable offline). Only what the site itself publishes is
returned, with the page it was found on; nothing is guessed or generated.
"""

from __future__ import annotations

import contextlib
import html as htmllib
import re
from html.parser import HTMLParser
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

EMAIL_RE = re.compile(
    r"(?<![\w.+-])([A-Za-z0-9][A-Za-z0-9._%+-]{0,63})@((?:[A-Za-z0-9-]{1,63}\.)+[A-Za-z]{2,24})\b"
)
OBFUSCATED_RE = re.compile(
    r"(?<![\w.+-])([A-Za-z0-9][A-Za-z0-9._%+-]{0,63})\s*[\[(\{]\s*(?:at|@)\s*[\])\}]\s*"
    r"((?:[A-Za-z0-9-]{1,63}\s*[\[(\{]\s*(?:dot|\.)\s*[\])\}]\s*)+[A-Za-z]{2,24})\b",
    re.IGNORECASE,
)
# Things that look like addresses but aren't contacts (asset names, tracking, placeholders).
NOT_CONTACT = re.compile(
    r"\.(?:png|jpe?g|gif|webp|svg|css|js)$|^(?:[0-9a-f]{16,})@|@(?:\d+x\.|example\.(?:com|org|net)$|"
    r"(?:sentry|sentry-next|wixpress|domain|email|yourdomain|company)\.(?:com|io|net)$)",
    re.IGNORECASE,
)
PHONE_OK = re.compile(r"^\+?[0-9][0-9 ().\-]{6,22}[0-9]$")
SOCIAL = {
    "linkedin": ("linkedin.com",),
    "x": ("twitter.com", "x.com"),
    "facebook": ("facebook.com", "fb.com"),
    "instagram": ("instagram.com",),
    "youtube": ("youtube.com", "youtu.be"),
    "github": ("github.com",),
    "tiktok": ("tiktok.com",),
}
# Paths that usually hold contact details, visited first (several languages).
CONTACT_HINTS = re.compile(
    r"contact|kontakt|contacto|contatti|about|team|impressum|imprint|legal|support|company|"
    r"mentions-legales|chi-siamo|ueber-uns|uber-uns|who-we-are",
    re.IGNORECASE,
)
SKIP_EXT = re.compile(
    r"\.(?:png|jpe?g|gif|webp|svg|ico|css|js|zip|pdf|mp[34]|woff2?)$", re.IGNORECASE
)


class _Anchors(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []
        self.text: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style", "noscript"):
            self._skip += 1
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.hrefs.append(href.strip())

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.text.append(data)


def parse(html: str) -> tuple[list[str], str]:
    p = _Anchors()
    with contextlib.suppress(Exception):  # a malformed page just yields less
        p.feed(html)
    return p.hrefs, " ".join(p.text)


def _email(local: str, domain: str) -> str | None:
    e = f"{local}@{domain}".strip(".").lower()
    return None if NOT_CONTACT.search(e) else e


def emails_in(hrefs: list[str], text: str) -> list[str]:
    found: list[str] = []
    for h in hrefs:
        if h.lower().startswith("mailto:"):
            addr = unquote(h[7:].split("?")[0])
            for part in addr.split(","):
                m = EMAIL_RE.fullmatch(part.strip())
                if m and (e := _email(*m.groups())):
                    found.append(e)
    text = htmllib.unescape(text)
    for m in EMAIL_RE.finditer(text):
        if e := _email(*m.groups()):
            found.append(e)
    for m in OBFUSCATED_RE.finditer(text):
        domain = re.sub(
            r"\s*[\[(\{]\s*(?:dot|\.)\s*[\])\}]\s*",
            ".",
            m.group(2),
            flags=re.IGNORECASE,
        )
        if e := _email(m.group(1), domain):
            found.append(e)
    return list(dict.fromkeys(found))


def phones_in(hrefs: list[str]) -> list[str]:
    """Phone numbers the site links as `tel:` (free-text numbers are too ambiguous to trust)."""
    out = []
    for h in hrefs:
        if h.lower().startswith("tel:"):
            n = unquote(h[4:]).strip()
            if PHONE_OK.match(n):
                out.append(re.sub(r"[^\d+]", "", n))
    return list(dict.fromkeys(out))


def socials_in(hrefs: list[str], base: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for h in hrefs:
        u = urldefrag(urljoin(base, h))[0]
        host = (
            (urlsplit(u).hostname or "").lower().removeprefix("www.").removeprefix("m.")
        )
        path = urlsplit(u).path.strip("/")
        if not path or path.lower() in (
            "share",
            "sharer.php",
            "intent/tweet",
            "sharearticle",
        ):
            continue
        for name, hosts in SOCIAL.items():
            if host in hosts and "share" not in path.lower():
                out.setdefault(name, [])
                if u not in out[name]:
                    out[name].append(u)
    return out


def internal_links(hrefs: list[str], base: str) -> list[str]:
    """Same-host links, contact-like pages first, then the rest in page order."""
    host = (urlsplit(base).hostname or "").lower()
    seen: dict[str, None] = {}
    for h in hrefs:
        u = urldefrag(urljoin(base, h))[0]
        parts = urlsplit(u)
        same_site = (
            parts.scheme in ("http", "https") and (parts.hostname or "").lower() == host
        )
        if same_site and not SKIP_EXT.search(parts.path):
            seen.setdefault(u, None)
    links = list(seen)
    return sorted(
        links, key=lambda u: 0 if CONTACT_HINTS.search(urlsplit(u).path) else 1
    )


def site_url(value: str) -> str:
    """A start URL from a URL or a bare domain."""
    value = value.strip()
    return (
        value if re.match(r"^https?://", value, re.IGNORECASE) else f"https://{value}/"
    )
