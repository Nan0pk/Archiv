"""A question to the local model goes straight to it: no web proxy, and no redirect.

Python's default opener obeys `http_proxy` for loopback addresses too. With a proxy set,
the question and the passages went to the proxy, and its reply was shown as the answer of
a model on this machine. Everything here runs against small servers on loopback.
"""

from __future__ import annotations

import json
import re
import threading
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from archiv.model_adapter import ModelConfig, OpenAICompatibleLoopbackAdapter, open_loopback
from archiv.ui import product

SOURCE = Path(__file__).resolve().parents[1] / "src" / "archiv"
PROXY_SETTINGS = ("http_proxy", "HTTP_PROXY", "no_proxy", "NO_PROXY", "REQUEST_METHOD")


@contextmanager
def _server(
    content: str = "", *, redirect_to: str | None = None
) -> Generator[tuple[str, list[str]]]:
    """A server on this computer, and every request it was sent."""

    seen: list[str] = []
    reply = json.dumps(
        {"choices": [{"message": {"content": content}}], "data": [{"id": content}]}
    ).encode()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            seen.append(f"{self.requestline}\n{self.rfile.read(length).decode()}")
            self.send_response(200 if redirect_to is None else 302)
            if redirect_to is not None:
                self.send_header("Location", redirect_to)
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def do_GET(self) -> None:
            self._answer()

        def do_POST(self) -> None:
            self._answer()

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _adapter(endpoint: str) -> OpenAICompatibleLoopbackAdapter:
    return OpenAICompatibleLoopbackAdapter(
        ModelConfig(adapter="openai-compatible-loopback", endpoint=endpoint, model="local")
    )


@pytest.mark.parametrize("no_proxy", [None, "localhost,127.0.0.0/8,::1"])
@pytest.mark.parametrize("setting", ["http_proxy", "HTTP_PROXY"])
def test_a_web_proxy_never_sees_a_question_for_the_local_model(
    monkeypatch: pytest.MonkeyPatch, setting: str, no_proxy: str | None
) -> None:
    for name in PROXY_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    if no_proxy is not None:
        monkeypatch.setenv("no_proxy", no_proxy)
    # Python keeps the first default opener it builds, and with it the first proxy it saw.
    monkeypatch.setattr(urllib.request, "_opener", None)

    with _server("the local model") as (model, model_saw), _server("the proxy") as (proxy, saw):
        monkeypatch.setenv(setting, proxy)
        monkeypatch.setattr(product, "LOOPBACK_CANDIDATES", ((model, "Test server"),))

        assert _adapter(model).complete("a private question") == "the local model"
        found = product.detect_loopback_models(timeout=5)

    assert saw == []
    assert found == ((model, "Test server", "the local model"),)
    assert "a private question" in model_saw[0]
    assert len(model_saw) == 2


def test_a_redirect_is_refused_and_nothing_reaches_the_new_address() -> None:
    with (
        _server("elsewhere") as (elsewhere, elsewhere_saw),
        _server(redirect_to=elsewhere) as (model, model_saw),
        pytest.raises(RuntimeError, match="tried to redirect"),
    ):
        _adapter(model).complete("a private question")

    assert len(model_saw) == 1
    assert elsewhere_saw == []


def test_looking_for_models_passes_over_a_program_that_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another program on a common port often sends unknown addresses to its login page."""

    with _server("elsewhere") as (elsewhere, elsewhere_saw):
        with _server(redirect_to=elsewhere) as (other, _):
            monkeypatch.setattr(product, "LOOPBACK_CANDIDATES", ((other, "Test server"),))
            assert product.detect_loopback_models(timeout=5) == ()
        assert elsewhere_saw == []


@pytest.mark.parametrize("address", ["http://example.invalid/", "http://192.168.1.5:11434/"])
def test_an_address_on_another_computer_is_refused(address: str) -> None:
    with pytest.raises(ValueError, match="on this computer"):
        open_loopback(address, timeout=1)


def test_no_other_code_opens_an_address_with_the_default_opener() -> None:
    """One new call to it would bring the leak back, so there must be none."""

    users = [
        path.relative_to(SOURCE).as_posix()
        for path in sorted(SOURCE.rglob("*.py"))
        if re.search(r"\burlopen\b", path.read_text(encoding="utf-8"))
    ]
    assert users == []
