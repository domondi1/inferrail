"""Web Read reads PDFs: the text layer becomes the content, the document info becomes metadata.

Proves: a PDF with text is delivered (and so charged) with title, author and dates; a scan with
no text layer, a broken PDF and a PDF over the size cap are refused for free; a long PDF is read
up to MAX_PAGES with a note; READ_PDF=0 restores the old refusal; HTML reading is unchanged.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import time
import tracemalloc
from pathlib import Path
from typing import Any

import httpx
import pytest

pytest.importorskip("pypdf")

ROOT = Path(__file__).resolve().parents[3]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


svc = sys.modules.get("web_read_service") or _load(
    "web_read_service", ROOT / "hosted" / "web_read" / "service.py"
)
fetch = sys.modules["web_read_fetch"]
pdf = sys.modules.get("web_read_pdf") or _load(
    "web_read_pdf", ROOT / "hosted" / "web_read" / "pdf.py"
)


def make_pdf(pages: list[str], title: str = "", author: str = "", created: str = "") -> bytes:
    """A minimal, valid PDF with one line of Helvetica text per page (empty = no text layer)."""
    objs: list[bytes] = []
    kids = []
    n_pages = len(pages)
    font_id = 3 + 2 * n_pages
    info_id = font_id + 1
    for i, text in enumerate(pages):
        page_id, content_id = 3 + 2 * i, 4 + 2 * i
        kids.append(f"{page_id} 0 R")
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode() if text else b""
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {content_id} 0 R "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> >>".encode()
        )
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    body = [b"<< /Type /Catalog /Pages 2 0 R >>",
            f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {n_pages} >>".encode(), *objs,
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            f"<< /Title ({title}) /Author ({author}) "
            f"/CreationDate ({created}) >>".encode()]  # fmt: skip
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(body, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(body) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    trailer = f"<< /Size {len(body) + 1} /Root 1 0 R /Info {info_id} 0 R >>"
    out += f"trailer\n{trailer}\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


PDF = {"content-type": "application/pdf"}
ARTICLE = "<html><head><title>T</title></head><body><main><p>Hello world.</p></main></body></html>"


def _reader(routes: dict[str, httpx.Response], pdf_on: bool = True) -> Any:
    routes = {
        "docs.test/robots.txt": httpx.Response(200, text="User-agent: *\nAllow: /\n"),
        **routes,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        r = routes.get(f"{request.url.host}{request.url.path}")
        return (
            httpx.Response(404)
            if r is None
            else httpx.Response(r.status_code, headers=r.headers, content=r.content)
        )

    async def dns(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    return fetch.Fetcher("test", transport=httpx.MockTransport(handler), resolve=dns, pdf=pdf_on)


def _doc(name: str, body: bytes, pdf_on: bool = True) -> tuple[int, dict[str, Any]]:
    """Read https://docs.test/<name>, served as a PDF."""
    served = {f"docs.test/{name}": httpx.Response(200, content=body, headers=PDF)}
    return _read(_reader(served, pdf_on=pdf_on), f"https://docs.test/{name}")


def _read(reader: Any, url: str) -> tuple[int, dict[str, Any]]:
    events: list[tuple[str, str]] = []
    return asyncio.run(svc.read_page(reader, url, lambda *e: events.append(e)))


def test_pdf_text_and_document_info_are_delivered():
    body = make_pdf(["Attention is all you need", "Second page text"], title="A Paper",
                    author="Ada Lovelace", created="D:20260101120000Z")  # fmt: skip
    status, row = _doc("p.pdf", body)
    assert status == 200, row
    assert (
        "Attention is all you need" in row["content_markdown"]
        and "Second page" in row["content_markdown"]
    )
    assert row["title"] == "A Paper"
    assert row["metadata"]["authors"] == ["Ada Lovelace"] and row["metadata"]["type"] == "PDF"
    assert row["metadata"]["published_at"].startswith("2026-01-01")
    assert len(row["content_sha256"]) == 64 and row["word_count"] > 0


def test_scanned_pdf_without_text_is_free():
    body = make_pdf(["", ""])
    status, row = _doc("s.pdf", body)
    assert (status, row["error"], row["charged"]) == (422, "no_readable_content", False)


def test_broken_pdf_is_free():
    status, row = _doc("b.pdf", b"%PDF-1.4 garbage")
    assert (status, row["charged"]) == (422, False) and row["error"] in (
        "unreadable_pdf",
        "no_readable_content",
    )


def test_pdf_over_the_cap_is_refused_free():
    big = b"%PDF-1.4\n" + b"0" * (fetch.MAX_PDF_BYTES + 10)
    status, row = _doc("big.pdf", big)
    assert row["error"] == "too_large" and row["charged"] is False and status != 200


def test_long_pdf_is_read_up_to_the_page_cap_with_a_note(monkeypatch):
    monkeypatch.setattr(pdf, "MAX_PAGES", 3)
    title, content, _ = pdf.parse(make_pdf([f"page {i}" for i in range(6)]), max_pages=3)
    assert "page 2" in content and "page 3" not in content
    assert "[Only the first 3 of 6 pages were read.]" in content


def test_pdf_off_keeps_the_old_refusal():
    body = make_pdf(["hello"])
    status, row = _doc("p.pdf", body, pdf_on=False)
    assert (row["error"], row["charged"]) == ("unsupported_content_type", False)


def test_settings_pdf_flag_defaults_on_and_can_be_turned_off(tmp_path):
    env = {
        "READ_PAY_TO": "0x" + "7" * 40,
        "READ_RESOURCE_URL": "http://t/v1/page",
        "READ_DATA_DIR": str(tmp_path),
    }
    assert svc.Settings.from_env(env).pdf is True
    assert svc.Settings.from_env({**env, "READ_PDF": "0"}).pdf is False


def test_html_is_unchanged_with_pdf_on():
    html = {"content-type": "text/html; charset=utf-8"}
    status, row = _read(
        _reader({"docs.test/a": httpx.Response(200, text=ARTICLE, headers=html)}),
        "https://docs.test/a",
    )
    assert (
        status == 200
        and "Hello world." in row["content_markdown"]
        and row["metadata"]["type"] != "PDF"
    )


def test_decompression_is_capped():
    import pypdf

    config = pypdf.get_configuration()
    assert config.zlib_maximum_output_length <= pdf.DECOMPRESS_MAX
    assert config.maximum_declared_stream_length <= pdf.DECOMPRESS_MAX


def test_a_parse_past_its_deadline_stops_between_pages():
    doc = make_pdf([f"page {i}" for i in range(6)])
    with pytest.raises(pdf.Unreadable, match="timeout"):
        pdf.parse(doc, deadline=time.monotonic() - 1)
    _, content, _ = pdf.parse(doc, deadline=time.monotonic() + 60)
    assert "page 5" in content  # inside its deadline nothing changes


def test_an_abandoned_parse_is_killed_and_frees_its_slot(monkeypatch, tmp_path):
    """At the time limit the process reading the document is gone, and the next one can start."""
    pid = tmp_path / "pid"
    sleeper = f"import os, time; open({str(pid)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    monkeypatch.setattr(pdf, "_WORKER", [sys.executable, "-c", sleeper])
    monkeypatch.setattr(pdf, "PARSE_TIMEOUT_S", 0.5)
    started = time.monotonic()
    with pytest.raises(pdf.Unreadable, match="timeout"):
        asyncio.run(pdf.parse_async(b""))
    assert time.monotonic() - started < 10
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)
    assert pdf._slots.acquire(timeout=1)
    pdf._slots.release()


def test_a_document_reads_the_same_in_its_own_process():
    doc = make_pdf(["First page", "Second page"])
    assert asyncio.run(pdf.parse_async(doc)) == pdf.parse(doc)
    with pytest.raises(pdf.Unreadable, match="PdfStreamError|EmptyFileError|PdfReadError"):
        asyncio.run(pdf.parse_async(b"not a PDF"))


@pytest.mark.skipif(sys.platform != "linux", reason="the memory limit is enforced on Linux")
def test_the_process_cannot_use_more_memory_than_its_limit(monkeypatch):
    """The same limit the real process sets on itself: under it there is an answer, over it none."""
    script = ("import importlib.util as u, json; s = u.spec_from_file_location('p', {path!r});"
              " m = u.module_from_spec(s); s.loader.exec_module(m); m._limit();"
              " bytearray({size}); print(json.dumps({{'unreadable': 'had room'}}))")  # fmt: skip
    for size, answer in ((5_000_000, "had room"), (pdf.PARSE_MEMORY, "over a limit")):
        code = script.format(path=pdf.__file__, size=size)
        monkeypatch.setattr(pdf, "_WORKER", [sys.executable, "-c", code])
        with pytest.raises(pdf.Unreadable, match=answer):
            asyncio.run(pdf.parse_async(b""))


def test_what_the_process_logs_is_not_kept(monkeypatch):
    noisy = "import sys; sys.stderr.write('x' * 50_000_000); print('{\"unreadable\": \"broken\"}')"
    monkeypatch.setattr(pdf, "_WORKER", [sys.executable, "-c", noisy])
    tracemalloc.start()
    with pytest.raises(pdf.Unreadable, match="broken"):
        asyncio.run(pdf.parse_async(b""))
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 5_000_000


def test_a_document_with_too_much_text_is_refused(monkeypatch):
    monkeypatch.setattr(pdf, "TEXT_MAX", 20)
    assert pdf.parse(make_pdf(["short"]))[1] == "short"
    with pytest.raises(pdf.Unreadable, match="too much text"):
        pdf.parse(make_pdf(["a page with more text than that"]))


def test_a_process_that_cannot_start_is_a_free_refusal(monkeypatch):
    monkeypatch.setattr(pdf, "_WORKER", ["/no/such/program"])
    with pytest.raises(pdf.Unreadable, match="busy"):
        asyncio.run(pdf.parse_async(b""))


def test_the_process_gets_no_environment(monkeypatch):
    monkeypatch.setenv("SOME_SECRET", "x")
    show = "import json, os; print(json.dumps({'unreadable': str('SOME_SECRET' in os.environ)}))"
    monkeypatch.setattr(pdf, "_WORKER", [sys.executable, "-c", show])
    with pytest.raises(pdf.Unreadable, match="False"):
        asyncio.run(pdf.parse_async(b""))


def _drawing_pdf(page: bytes, form: bytes | None = None, self_drawing: bool = False) -> bytes:
    """One page whose content is `page`, optionally with a form XObject /X0 holding `form`."""
    font = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    res = (
        b"<< /Font << /F1 3 0 R >>"
        + (b" /XObject << /X0 5 0 R >>" if form is not None else b"")
        + b" >>"
    )
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>", font,
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 6 0 R /Resources "
            + res + b" >>"]  # fmt: skip
    form_res = (
        b"<< /Font << /F1 3 0 R >> /XObject << /X0 5 0 R >> >>"
        if self_drawing
        else b"<< /Font << /F1 3 0 R >> >>"
    )
    form = form or b""
    objs.append(b"<< /Type /XObject /Subtype /Form /BBox [0 0 612 792] /Resources " + form_res
                + b" /Length %d >>\nstream\n" % len(form) + form + b"\nendstream")  # fmt: skip
    objs.append(b"<< /Length %d >>\nstream\n" % len(page) + page + b"\nendstream")
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer << /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, xref)
    return bytes(out)


def test_a_page_with_too_much_drawing_content_is_skipped_with_a_note(monkeypatch):
    monkeypatch.setattr(pdf, "PAGE_WORK_MAX", 2000)
    doc = make_pdf(["first page", "x" * 3000, "last page"])
    _, content, _ = pdf.parse(doc)
    assert "first page" in content and "last page" in content and "xxxx" not in content
    assert content.endswith("[1 page(s) with too much drawing content were not read.]")


def test_every_page_over_the_limit_leaves_nothing_to_read(monkeypatch):
    monkeypatch.setattr(pdf, "PAGE_WORK_MAX", 2000)
    _, content, _ = pdf.parse(make_pdf(["x" * 3000]))
    assert content == ""  # the service refuses it as no_readable_content, free


def test_a_drawing_counts_every_time_it_is_drawn(monkeypatch):
    form = b"BT /F1 12 Tf 72 720 Td (" + b"y" * 300 + b") Tj ET"
    once = _drawing_pdf(b"q /X0 Do Q", form)
    many = _drawing_pdf(b"q /X0 Do Q\n" * 20, form)
    monkeypatch.setattr(pdf, "PAGE_WORK_MAX", 2000)
    assert "yyyy" in pdf.parse(once)[1]  # about 330 bytes walked
    assert pdf.parse(many)[1] == ""  # about 6,600 bytes walked: skipped


def test_a_drawing_that_draws_itself_is_skipped_not_followed():
    loop = _drawing_pdf(b"q /X0 Do Q", b"q /X0 Do Q BT /F1 12 Tf (z) Tj ET", self_drawing=True)
    _, content, _ = pdf.parse(loop)
    assert content == ""


def test_ordinary_pages_are_far_below_the_limit():
    doc = make_pdf([f"page {i} " + "word " * 400 for i in range(5)])
    _, content, _ = pdf.parse(doc)
    assert "page 4" in content and "not read" not in content
