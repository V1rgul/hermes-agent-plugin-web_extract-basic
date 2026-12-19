from __future__ import annotations

import asyncio
import socket
import threading

import httpx
import pytest

import provider


def test_extract_reports_dependency_install_failure_for_each_url(monkeypatch):
	def fail_dependencies():
		raise RuntimeError("installer offline; run pip install")

	monkeypatch.setattr(provider, "load_dependencies", fail_dependencies)
	urls = ["https://example.com", "https://example.org"]
	results = asyncio.run(provider.BasicExtractProvider().extract(urls))

	assert [result["url"] for result in results] == urls
	assert all("dependency setup failed" in result["error"] for result in results)
	assert all("installer offline" in result["error"] for result in results)


@pytest.fixture
def requests(monkeypatch):
	seen = []
	redirects = {"/start": "/page", "/blocked": "https://denied.test/page", "/private": "https://internal.test/page", "/loop": "/loop"}

	async def respond(self, request):
		seen.append(request)
		path = request.url.path
		if path in redirects:
			return httpx.Response(302, headers={"Location": redirects[path]})
		if path == "/missing":
			return httpx.Response(404)
		if path == "/partial":
			return httpx.Response(206, headers={"Content-Range": "bytes 0-3/10"}, text="Part")
		if path == "/no-location":
			return httpx.Response(302)
		if path == "/text":
			return httpx.Response(200, text="  plain text  ")
		return httpx.Response(200, headers={"Content-Type": "text/html"}, text=(
			"<html><head><title> Tea   &amp; Coffee </title></head>"
			"<body><h1>Menu</h1><svg><title>Icon</title></svg></body></html>"
		))

	def resolve(host, port, *args, **kwargs):
		ip = "127.0.0.1" if host == "internal.test" else "93.184.216.34"
		return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]

	monkeypatch.setattr(socket, "getaddrinfo", resolve)
	monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
	return seen


def test_extract_uses_chrome_user_agent(requests):
	result, = asyncio.run(provider.BasicExtractProvider().extract(["https://example.test/text"]))
	assert result["content"] == "plain text"
	assert requests[0].headers["User-Agent"] == (
		"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
		"(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
	)
	assert requests[0].headers["Accept"].startswith("text/html")


def test_redirect_retains_cache_key_and_document_title(requests):
	url = "https://example.test/start"
	result, = asyncio.run(provider.BasicExtractProvider().extract([url]))
	assert result["url"] == "https://example.test/page"
	assert result["metadata"]["sourceURL"] == url
	assert result["title"] == "Tea & Coffee"
	assert "# Menu" in result["content"] == result["raw_content"]


@pytest.mark.parametrize("path, status", [("missing", "404"), ("partial", "206"), ("no-location", "302")])
def test_incomplete_or_failed_origin_response_is_not_a_page_or_outage(requests, path, status):
	from tools.web_tools_extract import _backend_failed_whole_batch

	results = asyncio.run(provider.BasicExtractProvider().extract([f"https://example.test/{path}"]))
	assert not results[0]["content"] and not results[0]["raw_content"]
	assert status in results[0]["error"]
	assert not _backend_failed_whole_batch(results)


def test_redirect_limit_is_not_retried_externally(requests):
	from tools.web_tools_rescue import _policy_blocked_result

	result, = asyncio.run(provider.BasicExtractProvider().extract(["https://example.test/loop"]))
	assert "redirects" in result["error"] and _policy_blocked_result(result)


def test_blocked_redirects_are_not_fetched_or_retried(requests, monkeypatch):
	from tools import url_safety, website_policy
	from tools.web_tools_rescue import _policy_blocked_result

	monkeypatch.setattr(url_safety, "_global_allow_private_urls", lambda: False)
	monkeypatch.setattr(website_policy, "load_website_blocklist", lambda path: {
		"enabled": True, "rules": [{"pattern": "denied.test", "source": "config"}],
	})
	monkeypatch.setattr(website_policy, "_fresh_cached_policy", lambda *args: None)
	urls = ["https://example.test/blocked", "https://example.test/private", "https://example.test/text"]
	blocked, private, ok = asyncio.run(provider.BasicExtractProvider().extract(urls))
	assert sorted(str(request.url) for request in requests) == sorted(urls)
	assert blocked["blocked_by_policy"]["rule"] == "denied.test"
	assert _policy_blocked_result(blocked) and _policy_blocked_result(private)
	assert ok["content"] == "plain text"


def test_malformed_url_does_not_abort_siblings(requests):
	bad, ok = asyncio.run(provider.BasicExtractProvider().extract(["https://[", "https://example.test/text"]))
	assert bad["error"] and bad["url"] == "https://["
	assert ok["content"] == "plain text"


def test_connection_policy_refusal_is_not_a_backend_outage(monkeypatch):
	from tools import url_safety
	from tools.web_tools_rescue import _policy_blocked_result

	for key in ("http_proxy", "https_proxy", "all_proxy"):
		monkeypatch.delenv(key, raising=False)
		monkeypatch.delenv(key.upper(), raising=False)
	monkeypatch.setattr(url_safety, "_global_allow_private_urls", lambda: False)
	monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))])
	monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("must refuse before connecting"))
	result, = asyncio.run(provider.BasicExtractProvider().extract(["https://internal.test/page"]))
	assert _policy_blocked_result(result) and "unsafe" in result["error"]


def test_html_conversion_does_not_run_on_event_loop(requests, monkeypatch):
	from html_to_markdown import convert

	loop_thread = threading.get_ident()

	def checked_convert(text):
		assert threading.get_ident() != loop_thread
		return convert(text)

	monkeypatch.setattr(provider, "load_dependencies", lambda: (httpx, checked_convert))
	result, = asyncio.run(provider.BasicExtractProvider().extract(["https://example.test/page"]))
	assert "# Menu" in result["content"], result


def test_stream_stops_at_limit_without_caching_partial_text(monkeypatch):
	from tools.web_tools_rescue import _policy_blocked_result

	class Body(httpx.AsyncByteStream):
		closed = False

		async def __aiter__(self):
			yield b"1234"
			yield b"5"
			pytest.fail("must not buffer the rest of an oversized response")

		async def aclose(self):
			self.closed = True

	body = Body()

	async def respond(self, request):
		return httpx.Response(200, stream=body)

	monkeypatch.setattr(provider, "_MAX_PAGE_BYTES", 4, raising=False)
	monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
	result, = asyncio.run(provider.BasicExtractProvider().extract(["https://example.test/large"]))
	assert body.closed and "too large" in result["error"]
	assert not result["content"] and not result["raw_content"]
	assert _policy_blocked_result(result)


@pytest.mark.parametrize("content_type, hint", [("application/pdf; version=1.7", "PDF"), ("Image/PNG", "image/png")])
def test_declared_binary_is_refused_before_reading_the_body(monkeypatch, content_type, hint):
	from tools.web_tools_rescue import _policy_blocked_result

	class Unreadable(httpx.AsyncByteStream):
		def __aiter__(self):
			pytest.fail("a declared binary requires no body read")

	async def respond(self, request):
		return httpx.Response(200, stream=Unreadable(), headers={"Content-Type": content_type})

	monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
	result, = asyncio.run(provider.BasicExtractProvider().extract(["https://example.test/document"]))
	assert hint in result["error"] and _policy_blocked_result(result)


def test_mislabeled_pdf_is_not_returned_as_garbled_success(monkeypatch):
	from tools.web_tools_rescue import _policy_blocked_result

	async def respond(self, request):
		return httpx.Response(200, content=b"%PDF-1.7\n\x00\x80", headers={"Content-Type": "application/octet-stream"})

	monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
	result, = asyncio.run(provider.BasicExtractProvider().extract(["https://example.test/document"]))
	assert "PDF" in result["error"] and not result["content"]
	assert _policy_blocked_result(result)
