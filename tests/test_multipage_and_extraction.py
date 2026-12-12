from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any

import pytest

from kitefin import (
    AgentConfig,
    CallableLLM,
    KitefinEngine,
    RunRequest,
    RunStatus,
)


class _MultiPageSiteHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        # 5-page paginated directory (/list?page=1..5)
        if self.path.startswith("/list"):
            page = 1
            if "page=" in self.path:
                try:
                    page = int(self.path.split("page=")[1].split("&")[0])
                except ValueError:
                    page = 1
            next_link = f'<a rel="next" href="/list?page={page + 1}">Next</a>' if page < 5 else ""
            item_a = (page - 1) * 2 + 1
            item_b = item_a + 1
            self._send_html(
                f"""<!doctype html><html><head><title>Catalog Page {page}</title></head><body>
                <main>
                  <h1>Catalog Page {page}</h1>
                  <article class="card"><h2>Widget {item_a}</h2><p>Price: ${item_a * 10}.00</p><a href="/item/{item_a}">View Widget {item_a}</a></article>
                  <article class="card"><h2>Widget {item_b}</h2><p>Price: ${item_b * 10}.00</p><a href="/item/{item_b}">View Widget {item_b}</a></article>
                  <nav>{next_link}</nav>
                </main></body></html>"""
            )
            return

        # 8-page paginated feed for LLM incremental save_items (/llm-pages/1..8)
        if self.path.startswith("/llm-pages/"):
            page = int(self.path.rsplit("/", 1)[1])
            next_link = f'<a href="/llm-pages/{page + 1}">Next page</a>' if page < 8 else ""
            self._send_html(
                f"""<!doctype html><html><head><title>Feed {page}</title></head><body>
                <main>
                  <h1>Feed Page {page}</h1>
                  <article><h2>Record-{page}</h2><p>Value {page * 100}</p></article>
                  {next_link}
                </main></body></html>"""
            )
            return

        # Infinite scroll feed
        if self.path == "/infinite":
            self._send_html(
                """<!doctype html><html><head><title>Infinite Feed</title></head>
                <body style="min-height:1400px;">
                <main>
                  <h1>Infinite Feed</h1>
                  <div id="feed">
                    <article class="card"><h2>Post 1</h2><p>Batch 1</p></article>
                    <article class="card"><h2>Post 2</h2><p>Batch 1</p></article>
                  </div>
                </main>
                <script>
                  let loaded = 1;
                  window.addEventListener('scroll', () => {
                    if (loaded < 3 && (window.innerHeight + window.scrollY) >= document.body.scrollHeight - 50) {
                      loaded += 1;
                      const feed = document.getElementById('feed');
                      for (let i = 1; i <= 2; i++) {
                        const n = (loaded - 1) * 2 + i;
                        const art = document.createElement('article');
                        art.className = 'card';
                        art.innerHTML = '<h2>Post ' + n + '</h2><p>Batch ' + loaded + '</p>';
                        feed.appendChild(art);
                      }
                      document.body.style.minHeight = (1400 + loaded * 600) + 'px';
                    }
                  });
                </script></body></html>"""
            )
            return

        # 2-hop directory -> categories -> detail pages
        if self.path == "/dir":
            self._send_html(
                """<!doctype html><html><head><title>Root Directory</title></head><body>
                <main>
                  <h1>Categories</h1>
                  <a href="/cat/cloud">Cloud Category</a>
                  <a href="/cat/ai">AI Category</a>
                  <a href="/admin/private">Skip Admin</a>
                </main></body></html>"""
            )
            return
        if self.path == "/cat/cloud":
            self._send_html(
                """<!doctype html><html><head><title>Cloud Category</title></head><body>
                <main><h1>Cloud</h1><a href="/detail/k8s">Kubernetes Guide</a><a href="/detail/dns">DNS Guide</a></main></body></html>"""
            )
            return
        if self.path == "/cat/ai":
            self._send_html(
                """<!doctype html><html><head><title>AI Category</title></head><body>
                <main><h1>AI</h1><a href="/detail/rag">RAG Guide</a></main></body></html>"""
            )
            return
        if self.path.startswith("/detail/"):
            slug = self.path.rsplit("/", 1)[1]
            self._send_html(
                f"""<!doctype html><html><head><title>Detail: {slug}</title></head><body>
                <main><h1>Guide {slug.upper()}</h1><p>Deep detail content for {slug}.</p></main></body></html>"""
            )
            return

        # Arbitrary pricing table + key-value <dl> page
        if self.path == "/pricing-table":
            self._send_html(
                """<!doctype html><html><head><title>SaaS Pricing</title></head><body>
                <main>
                  <h1>Plans</h1>
                  <dl><dt>Support Email</dt><dd>help@saas.test</dd></dl>
                  <table>
                    <tr><th>Name</th><th>Price</th><th>SSO</th></tr>
                    <tr><td>Starter</td><td>$29</td><td>No</td></tr>
                    <tr><td>Growth</td><td>$99</td><td>Yes</td></tr>
                    <tr><td>Enterprise</td><td>$499</td><td>Yes</td></tr>
                  </table>
                </main></body></html>"""
            )
            return

        self.send_response(404)
        self.end_headers()

    def _send_html(self, html: str, status: int = 200) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def multipage_site() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MultiPageSiteHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_real_chrome_auto_pagination_walks_all_5_pages(multipage_site: str) -> None:
    schema = {
        "type": "object",
        "properties": {
            "widgets": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "price": {"type": "number", "nullable": True},
                        "url": {"type": "string"},
                    },
                    "required": ["name"],
                },
            }
        },
        "required": ["widgets"],
    }
    engine = KitefinEngine(llm=None, use_browser=True, headless=True)
    record = await engine.run(
        RunRequest(
            url=f"{multipage_site}/list?page=1",
            goal="Extract all widgets across every page",
            output_schema=schema,
            agent_config=AgentConfig(paginate=True, max_pages=10, max_steps=15, follow_links=False),
        )
    )
    assert record.status == RunStatus.COMPLETED
    assert record.num_of_steps == 5  # pages 1..5
    widgets = (record.result or {}).get("widgets", [])
    assert len(widgets) == 10
    names = {w["name"] for w in widgets}
    assert "Widget 1" in names and "Widget 10" in names
    assert widgets[-1]["price"] == 100.0


@pytest.mark.asyncio
async def test_real_chrome_infinite_scroll_loads_all_batches(multipage_site: str) -> None:
    schema = {
        "type": "object",
        "properties": {
            "posts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"title": {"type": "string"}},
                    "required": ["title"],
                },
            }
        },
        "required": ["posts"],
    }
    engine = KitefinEngine(llm=None, use_browser=True, headless=True)
    record = await engine.run(
        RunRequest(
            url=f"{multipage_site}/infinite",
            goal="Extract all posts from infinite feed",
            output_schema=schema,
            agent_config=AgentConfig(infinite_scroll=True, max_scrolls=6, follow_links=False),
        )
    )
    assert record.status == RunStatus.COMPLETED
    titles = [p["title"] for p in (record.result or {}).get("posts", [])]
    assert len(titles) == 6
    assert "Post 1" in titles and "Post 6" in titles


@pytest.mark.asyncio
async def test_real_chrome_multihop_bfs_crawl_depth_2(multipage_site: str) -> None:
    engine = KitefinEngine(llm=None, use_browser=True, headless=True)
    record = await engine.run(
        RunRequest(
            url=f"{multipage_site}/dir",
            goal="Crawl all categories and guides",
            agent_config=AgentConfig(
                follow_links=True,
                crawl_depth=2,
                max_pages=10,
                max_steps=15,
                exclude_url_patterns=[r"/admin/"],
            ),
        )
    )
    assert record.status == RunStatus.COMPLETED
    visited = (record.result or {}).get("pages_visited", [])
    assert any("/cat/cloud" in u for u in visited)
    assert any("/cat/ai" in u for u in visited)
    assert any("/detail/k8s" in u for u in visited)
    assert any("/detail/dns" in u for u in visited)
    assert any("/detail/rag" in u for u in visited)
    assert not any("/admin/" in u for u in visited)


@pytest.mark.asyncio
async def test_llm_incremental_save_items_and_next_page_across_8_pages(multipage_site: str) -> None:
    """Proves LLM banks items incrementally across 8 pages with next_page and zero data loss."""
    import re

    def llm(sys_p: str, user_p: str, temp: float, as_json: bool) -> str:
        match = re.search(r"Feed Page (\d+)", user_p)
        page_num = int(match.group(1)) if match else 1
        item = {"name": f"Record-{page_num}", "value": page_num * 100}
        if "PAGINATION_NEXT:" in user_p:
            return json.dumps(
                {
                    "action": "next_page",
                    "purpose": f"Bank page {page_num} and advance",
                    "extracted_items": [item],
                }
            )
        return json.dumps(
            {
                "action": "finish",
                "purpose": "Bank final page and finish",
                "extracted_items": [item],
            }
        )

    schema = {
        "type": "object",
        "properties": {
            "records": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "value": {"type": "integer"},
                    },
                    "required": ["name", "value"],
                },
            }
        },
        "required": ["records"],
    }
    engine = KitefinEngine(llm=CallableLLM(llm, provider_name="8page-llm"), use_browser=True, headless=True)
    record = await engine.run(
        RunRequest(
            url=f"{multipage_site}/llm-pages/1",
            goal="Extract all records across every page",
            output_schema=schema,
            agent_config=AgentConfig(max_steps=15),
        )
    )
    assert record.status == RunStatus.COMPLETED
    records = (record.result or {}).get("records", [])
    assert len(records) == 8
    assert [r["name"] for r in records] == [f"Record-{i}" for i in range(1, 9)]


@pytest.mark.asyncio
async def test_arbitrary_page_table_and_key_value_extraction(multipage_site: str) -> None:
    schema = {
        "type": "object",
        "properties": {
            "support_email": {"type": "string", "nullable": True},
            "plans": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "price": {"type": "number"},
                        "sso": {"type": "boolean"},
                    },
                    "required": ["name", "price", "sso"],
                },
            },
        },
        "required": ["plans"],
    }
    engine = KitefinEngine(llm=None, use_browser=True, headless=True)
    record = await engine.run(
        RunRequest(
            url=f"{multipage_site}/pricing-table",
            goal="Extract pricing plans and support email",
            output_schema=schema,
            agent_config=AgentConfig(follow_links=False),
        )
    )
    assert record.status == RunStatus.COMPLETED
    assert record.result == {
        "support_email": "help@saas.test",
        "plans": [
            {"name": "Starter", "price": 29.0, "sso": False},
            {"name": "Growth", "price": 99.0, "sso": True},
            {"name": "Enterprise", "price": 499.0, "sso": True},
        ],
    }
