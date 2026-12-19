# Basic Web Extract for Hermes Agent

A free, local [`web_extract`](https://hermes-agent.nousresearch.com/docs/developer-guide/web-search-provider-plugin) backend for [Hermes Agent](https://github.com/NousResearch/hermes-agent).

It fetches pages directly with [`httpx`](https://www.python-httpx.org/) and converts HTML to Markdown with [`html-to-markdown`](https://pypi.org/project/html-to-markdown/). It requires no API key or external extraction service.

## Features

- Direct HTTP/HTTPS fetching
- Concurrent extraction of multiple URLs
- Local HTML-to-Markdown conversion
- Redirect handling
- HTML title and response metadata extraction
- Per-URL error handling
- Plain-text response support

## Installation

Install, enable, and select the plugin with one command:

```bash
hermes plugins install V1rgul/hermes-agent-plugin-web_extract-basic --enable && hermes config set web.extract_backend basic
```

Hermes prepares the dependencies declared in `pyproject.toml` when enabling the plugin. If an enabled plugin reports missing packages, run `hermes pm repair` and restart Hermes. The plugin never runs pip against the managed interpreter.

Only older Hermes releases without a package manager need the first-use installer. It respects `security.allow_lazy_installs` and `HERMES_DISABLE_LAZY_INSTALLS`.

Then start a new Hermes session. If you use the messaging gateway, restart it:

```bash
hermes gateway restart
```

## Alternative pip installation

Only for an externally managed Python environment: use the same interpreter that runs Hermes. The Python entry point registers the same provider as the directory installation.

```bash
python -m pip install --upgrade 'git+https://github.com/V1rgul/hermes-agent-plugin-web_extract-basic.git' && hermes plugins enable web-basic-web_extract && hermes config set web.extract_backend basic
```

## Requirements

- Hermes Agent with web-search provider plugin support
- Python 3.10+
- `httpx>=0.28,<1`
- `html-to-markdown>=3.8,<4`

## Limitations

- Supports extraction only, not web search.
- Fetches static HTTP responses; it does not execute JavaScript.
- Supports `http://` and `https://` URLs only.
- Pages are limited to 16 MiB after decompression, before conversion. Oversized responses, HTTP 206 partial responses, PDFs and declared common raster images return an error instead of caching partial or binary text. For PDF documents, download the file and use `read_file`.
- Hermes can retry a backend outage through an external service. Set `web.keyless_rescue` to `false` if you want to avoid that fallback. Origin HTTP errors, redirects without a destination, blocked redirects and redirect limits are not backend outages.

## Integration notes

- The provider uses Hermes's guarded HTTP client and checks each redirect before following it. The public URL safety API checks addresses, not domain rules, so the redirect check also uses the same internal `tools.website_policy.check_website_access` helper as `web_extract`. Manual redirects let the plugin check both policies off the event loop and skip redirect bodies.
- `url` reports the final page. `metadata.sourceURL` keeps the original request so Hermes can cache it and recheck the final destination. Hermes owns truncation and storage.
- The title parser stops at the end of the title or head. This keeps HTML entity decoding and fragment support without scanning the body or including SVG titles.
