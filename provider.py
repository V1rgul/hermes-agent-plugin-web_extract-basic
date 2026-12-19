"""No-key web extraction via httpx and html-to-markdown."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import urlparse

from agent.web_search_provider import WebSearchProvider
from tools.url_safety import create_ssrf_safe_async_client, is_safe_url  # ty: ignore[missing-module-member]  # Hermes forwards this public API to utils.url_safety.

if __package__:
	from .dependencies import load_dependencies
else:
	from dependencies import load_dependencies

# Hermes budgets converted text, not the downloaded page. Leave room for markup but bound each concurrent fetch.
_MAX_PAGE_BYTES = 16 * 1024 * 1024
_PDF_ERROR = "Basic Web Extract cannot convert PDF files. Download the file and use read_file."
# Reject known binary formats before decoding can destroy their signatures. SVG is text.
_RASTER_TYPES = {
	"image/avif", "image/bmp", "image/gif", "image/jpeg", "image/png", "image/tiff", "image/webp", "image/x-icon",
}
_CHROME_USER_AGENT = (
	"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
	"(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)


class _HeadComplete(Exception):
	"""Stop before scanning the document body and its SVG titles."""


class _TitleParser(HTMLParser):
	def __init__(self) -> None:
		super().__init__()
		self._in_title = False
		self._parts: list[str] = []

	def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
		if tag in {"body", "svg"}:
			raise _HeadComplete
		if tag == "title":
			self._in_title = True

	def handle_endtag(self, tag: str) -> None:
		if tag in {"title", "head"}:
			raise _HeadComplete

	def handle_data(self, data: str) -> None:
		if self._in_title:
			self._parts.append(data)

	@property
	def title(self) -> str:
		return " ".join("".join(self._parts).split())


def _page_title(html: str) -> str:
	parser = _TitleParser()
	try:
		parser.feed(html)
	except _HeadComplete:
		pass
	except Exception:
		return ""
	return parser.title


def _convert_page(body: bytearray, encoding: str, content_type: str, convert: Callable[[str], Any]) -> tuple[str, str]:
	text = body.decode(encoding, errors="replace")
	if "html" in content_type or "<html" in text[:1000].lower():
		return _page_title(text), convert(text).content.strip()
	return "", text.strip()


def _refusal(url: str, rule: str, message: str) -> dict[str, Any]:
	# Identify local limits separately from user blocklist rules. Neither should trigger external rescue.
	return {
		"error": message,
		"blocked_by_policy": {"host": urlparse(url).hostname, "rule": rule, "source": "basic"},
	}


def _redirect_refusal(url: str) -> dict[str, Any] | None:
	# Hermes checks the initial and reported final URL, but only the provider sees intermediate hops.
	from tools.website_policy import check_website_access

	if blocked := check_website_access(url):
		return {
			"error": blocked["message"],
			"blocked_by_policy": {key: blocked[key] for key in ("host", "rule", "source")},
		}
	if not is_safe_url(url):
		return _refusal(url, "url_safety", "Blocked unsafe redirect target")
	return None


class BasicExtractProvider(WebSearchProvider):
	"""Fetch HTML directly and convert it to Markdown locally."""

	@property
	def name(self) -> str:
		return "basic"

	@property
	def display_name(self) -> str:
		return "Basic Web Extract"

	def is_available(self) -> bool:
		# No credentials required. Dependency errors belong to extraction, not the login picker.
		return True

	def supports_search(self) -> bool:
		return False

	def supports_extract(self) -> bool:
		return True

	def _base_result(self, url: str) -> dict[str, Any]:
		return {
			"url": url,
			"title": "",
			"content": "",
			"raw_content": "",
			"metadata": {"sourceURL": url, "provider": self.name},
		}

	async def extract(self, urls: list[str], **kwargs: Any) -> list[dict[str, Any]]:
		if not urls:
			return []

		try:
			httpx, convert = await asyncio.to_thread(load_dependencies)
		except Exception as exc:
			return [
				{
					**self._base_result(url),
					"error": f"Basic extraction dependency setup failed: {exc}",
				}
				for url in urls
			]

		timeout = httpx.Timeout(30.0, connect=10.0)
		limits = httpx.Limits(max_connections=min(max(len(urls), 1), 10))
		headers = {
			"User-Agent": _CHROME_USER_AGENT,
			"Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.1",
		}

		async with create_ssrf_safe_async_client(
			follow_redirects=False,
			headers=headers,
			limits=limits,
			timeout=timeout,
		) as client:
			return await asyncio.gather(
				*(self._extract_one(client, convert, url) for url in urls)
			)

	async def _extract_one(
		self,
		client: Any,
		convert: Callable[[str], Any],
		url: str,
	) -> dict[str, Any]:
		base = self._base_result(url)
		try:
			if urlparse(url).scheme.lower() not in {"http", "https"}:
				return {**base, "error": "Only http:// and https:// URLs are supported"}

			request = client.build_request("GET", url)
			for hop in range(client.max_redirects + 1):
				if hop and (refusal := await asyncio.to_thread(_redirect_refusal, str(request.url))):
					return {**base, **refusal}
				try:
					response = await client.send(request, stream=True)
				except ValueError:
					# Hermes's guarded transport raises ValueError on a connection-time address refusal.
					return {**base, **_refusal(str(request.url), "url_safety", "Blocked invalid or unsafe request")}
				async with aclosing(response):
					# Follow HTTPX's resolved request without buffering intermediate responses.
					if response.next_request is not None:
						request = response.next_request
						continue
					return await self._page_result(response, convert, base)
			return {**base, **_refusal(url, "max_redirects", "Basic extraction failed: exceeded maximum allowed redirects")}
		except Exception as exc:
			return {**base, "error": f"Basic extraction failed: {exc}"}

	async def _page_result(self, response: Any, convert: Callable[[str], Any], base: dict[str, Any]) -> dict[str, Any]:
		# We never request a range. A partial page or a terminal redirect is an origin response, not a cacheable document or a backend outage.
		if not response.is_success or response.status_code == 206:
			return {**base, "error": f"HTTP {response.status_code} from origin: {response.reason_phrase}"}
		final_url = str(response.url)
		content_type = response.headers.get("content-type", "").lower()
		media_type = content_type.partition(";")[0].strip()
		if media_type == "application/pdf":
			return {**base, **_refusal(final_url, "unsupported_pdf", _PDF_ERROR)}
		if media_type in _RASTER_TYPES:
			return {**base, **_refusal(final_url, "unsupported_image", f"URL returned an image ({media_type}), not a text page.")}
		body = bytearray()
		async for chunk in response.aiter_bytes():
			if len(body) + len(chunk) > _MAX_PAGE_BYTES:
				message = f"Page too large for Basic Web Extract (limit {_MAX_PAGE_BYTES:,} bytes)"
				return {**base, **_refusal(final_url, "max_page_bytes", message)}
			body.extend(chunk)
			if body.startswith(b"%PDF-"):
				return {**base, **_refusal(final_url, "unsupported_pdf", _PDF_ERROR)}

		title, markdown = await asyncio.to_thread(_convert_page, body, response.encoding or "utf-8", content_type, convert)
		return {
			"url": final_url,
			"title": title,
			"content": markdown,
			"raw_content": markdown,
			"metadata": {
				**base["metadata"],
				"title": title,
				"contentType": content_type,
				"statusCode": response.status_code,
			},
		}

	def get_setup_schema(self) -> dict[str, Any]:
		return {
			"name": self.display_name,
			"badge": "free",
			"tag": "Direct HTTP fetch + local HTML-to-Markdown conversion; no API key.",
			"env_vars": [],
		}
