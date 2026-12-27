"""LangChain tools over the Inferrail client. Each tool returns text a model can read and keeps
the full JSON response as the tool message's artifact."""

from __future__ import annotations

import json
from typing import Any, Literal

from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field, PrivateAttr

from .client import InferrailClient, InferrailError

Ecosystem = Literal["npm", "PyPI", "Go", "crates.io", "Maven", "NuGet", "RubyGems", "Packagist"]


class _InferrailTool(BaseTool):
    response_format: Literal["content", "content_and_artifact"] = "content_and_artifact"
    api_key: str | None = Field(default=None, exclude=True, repr=False)
    base_url: str | None = None
    _client: InferrailClient = PrivateAttr()

    def model_post_init(self, __context: Any) -> None:
        super().model_post_init(__context)
        self._client = InferrailClient(api_key=self.api_key, base_url=self.base_url)

    @staticmethod
    def _refused(exc: InferrailError) -> tuple[str, dict[str, Any]]:
        return (f"Not served ({exc.cost_note}): {exc}",
                {"error": exc.code, "detail": exc.detail, "charged": exc.charged})


class _ReadInput(BaseModel):
    url: str = Field(description="Public http(s) URL of the page or PDF to read")


class InferrailWebRead(_InferrailTool):
    """Read any public web page or PDF as clean markdown with its metadata."""

    name: str = "inferrail_read_page"
    description: str = (
        "Read a public web page or PDF and return its content as clean markdown with title, "
        "description, canonical URL, authors, dates and language. Use for the text of an "
        "article, docs page, changelog or product page. Costs 2 credits only when delivered."
    )
    args_schema: type[BaseModel] = _ReadInput
    max_chars: int = 20_000

    def _format(self, row: dict[str, Any]) -> str:
        meta = row.get("metadata") or {}
        head = [f"# {row.get('title') or row.get('final_url')}", f"URL: {row.get('final_url')}"]
        if meta.get("published_at"):
            head.append(f"Published: {meta['published_at']}")
        body = str(row.get("content_markdown") or "")
        if len(body) > self.max_chars:
            body = body[: self.max_chars] + f"\n\n[truncated at {self.max_chars} characters]"
        return "\n".join(head) + "\n\n" + body

    def _run(self, url: str, **_: Any) -> tuple[str, dict[str, Any]]:
        try:
            row = self._client.read_page(url)
        except InferrailError as exc:
            return self._refused(exc)
        return self._format(row), row

    async def _arun(self, url: str, **_: Any) -> tuple[str, dict[str, Any]]:
        try:
            row = await self._client.aread_page(url)
        except InferrailError as exc:
            return self._refused(exc)
        return self._format(row), row


class _Package(BaseModel):
    ecosystem: Ecosystem
    name: str
    version: str


class _PackagesInput(BaseModel):
    packages: list[_Package] = Field(min_length=1, max_length=20,
                                     description="Exact package versions to check (1-20)")


class InferrailPackageCheck(_InferrailTool):
    """Check package versions for known vulnerabilities (OSV.dev)."""

    name: str = "inferrail_check_packages"
    description: str = (
        "Check up to 20 exact package versions (npm, PyPI, Go, crates.io, Maven, NuGet, "
        "RubyGems, Packagist) for known vulnerabilities before adding, upgrading or shipping a "
        "dependency. Returns advisory ids, CVEs, severity and fixed versions. Costs 2 credits "
        "per check, only when delivered."
    )
    args_schema: type[BaseModel] = _PackagesInput

    @staticmethod
    def _format(row: dict[str, Any]) -> str:
        return json.dumps({k: v for k, v in row.items() if k != "receipt"}, ensure_ascii=False)

    def _run(self, packages: list[Any], **_: Any) -> tuple[str, dict[str, Any]]:
        body = [p.model_dump() if isinstance(p, BaseModel) else dict(p) for p in packages]
        try:
            row = self._client.check_packages(body)
        except InferrailError as exc:
            return self._refused(exc)
        return self._format(row), row

    async def _arun(self, packages: list[Any], **_: Any) -> tuple[str, dict[str, Any]]:
        body = [p.model_dump() if isinstance(p, BaseModel) else dict(p) for p in packages]
        try:
            row = await self._client.acheck_packages(body)
        except InferrailError as exc:
            return self._refused(exc)
        return self._format(row), row


class _DomainInput(BaseModel):
    domain: str = Field(description="A domain name, e.g. example.com")
    registration: bool = Field(True, description="Include RDAP registration data")


class InferrailDomainLookup(_InferrailTool):
    """DNS records, SPF/DMARC policy and registration for one domain."""

    name: str = "inferrail_lookup_domain"
    description: str = (
        "Look up a domain's DNS records (A, AAAA, CNAME, MX, NS, TXT, SOA, CAA), SPF and DMARC "
        "email policy, and registration (registrar, created and expiry dates, status) before "
        "trusting a link, sender or counterparty. Costs 2 credits only when delivered."
    )
    args_schema: type[BaseModel] = _DomainInput

    @staticmethod
    def _format(row: dict[str, Any]) -> str:
        return json.dumps({k: v for k, v in row.items() if k != "receipt"}, ensure_ascii=False)

    def _run(self, domain: str, registration: bool = True, **_: Any) -> tuple[str, dict[str, Any]]:
        try:
            row = self._client.lookup_domain(domain, registration)
        except InferrailError as exc:
            return self._refused(exc)
        return self._format(row), row

    async def _arun(self, domain: str, registration: bool = True, **_: Any
                    ) -> tuple[str, dict[str, Any]]:  # fmt: skip
        try:
            row = await self._client.alookup_domain(domain, registration)
        except InferrailError as exc:
            return self._refused(exc)
        return self._format(row), row


def inferrail_tools(api_key: str | None = None, base_url: str | None = None) -> list[BaseTool]:
    """All three tools, sharing one API key (default: INFERRAIL_API_KEY)."""
    return [cls(api_key=api_key, base_url=base_url)
            for cls in (InferrailWebRead, InferrailPackageCheck, InferrailDomainLookup)]
