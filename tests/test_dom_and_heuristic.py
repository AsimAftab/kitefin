from __future__ import annotations

from kitefin.dom import distill_html
from kitefin.llm import HeuristicFallbackExtractor, extract_json_object


ECOMMERCE_HTML = """
<!doctype html>
<html>
  <head>
    <title>Oceanic Gear Store</title>
    <meta name="description" content="Direct pricing for marine electronics." />
    <script type="application/ld+json">{"@type": "Store", "name": "Oceanic Gear Store"}</script>
    <script>console.log("ignore");</script>
  </head>
  <body>
    <main>
      <h1>Featured Products</h1>
      <p>Starting at $249.50. Ships before 2026-12-01. Contact sales@oceanic.test.</p>
      <select id="tier"><option value="starter">Starter</option><option value="pro">Pro</option></select>
      <ul>
        <li><a href="/products/sonar-pro">Sonar Pro Product</a></li>
        <li><a href="/products/gps-mini">GPS Mini Product</a></li>
      </ul>
    </main>
  </body>
</html>
"""


def test_distill_html_extracts_structure_links_and_select_options() -> None:
    snap = distill_html(ECOMMERCE_HTML, "https://oceanic.test/catalog")
    assert snap.title == "Oceanic Gear Store"
    assert "Featured Products" in snap.headings
    assert len(snap.json_ld) == 1
    assert "console.log" not in snap.text_content
    select_elems = [e for e in snap.elements if e.tag == "select"]
    assert len(select_elems) == 1
    assert select_elems[0].options == ["starter", "pro"]
    urls = [link["url"] for link in snap.links]
    assert "https://oceanic.test/products/sonar-pro" in urls


def test_heuristic_extractor_is_domain_agnostic_and_schema_driven() -> None:
    snap = distill_html(ECOMMERCE_HTML, "https://oceanic.test/catalog")
    schema = {
        "type": "object",
        "properties": {
            "store_email": {"type": "string", "nullable": True},
            "products": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "url": {"type": "string"},
                        "price": {"type": "number", "nullable": True},
                        "ship_date": {"type": "string", "format": "date", "nullable": True},
                    },
                    "required": ["name", "url"],
                },
            },
        },
        "required": ["products"],
    }
    result = HeuristicFallbackExtractor().extract(
        [snap],
        goal="Extract all products with name, url, price, and ship date",
        output_schema=schema,
    )
    assert result["store_email"] == "sales@oceanic.test"
    assert len(result["products"]) == 2
    assert result["products"][0]["name"] == "Sonar Pro Product"
    assert result["products"][0]["url"] == "https://oceanic.test/products/sonar-pro"
    assert result["products"][0]["price"] == 249.5
    assert result["products"][0]["ship_date"] == "2026-12-01"


def test_extract_json_object_handles_think_tags_and_fences() -> None:
    raw = '<think>reasoning</think>\n```json\n{"action": "finish", "result": {"ok": true}}\n```'
    assert extract_json_object(raw) == {"action": "finish", "result": {"ok": True}}


def test_chrome_stripping_and_messy_table_filtering() -> None:
    messy_html = """
    <html><body>
      <header class="site-header"><nav><a href="/home">Home</a><a href="/about">About</a></nav></header>
      <div class="gsc-control"><table><tr><td>×</td><td>×</td></tr><tr><td>×</td><td>×</td></tr></table></div>
      <div class="content">
        <h1>Real Article Title</h1>
        <p>This is the actual body content of the page.</p>
        <table>
          <tr><th colspan="3">Summary Banner</th></tr>
          <tr><th>Branch</th><th>2024</th><th>2025</th></tr>
          <tr><td></td><td></td><td></td></tr>
          <tr><td>CSE</td><td>97.9</td><td>82.6</td></tr>
          <tr><td>AIML</td><td>93.3</td><td>89.6</td></tr>
        </table>
      </div>
      <footer><p>Copyright 2026 Noise</p></footer>
    </body></html>
    """
    snap = distill_html(messy_html, "https://college.test/")
    # Nav links stay crawlable in links/elements, while text_content excludes header/footer chrome
    assert any(l["url"] == "https://college.test/about" for l in snap.links)
    assert "Real Article Title" in snap.text_content
    assert "Copyright 2026 Noise" not in snap.text_content
    # Only the real data table (2 rows) survives — Google CSE widget & banner/empty rows stripped
    assert len(snap.tables) == 1
    assert snap.tables[0] == [
        {"Branch": "CSE", "2024": "97.9", "2025": "82.6"},
        {"Branch": "AIML", "2024": "93.3", "2025": "89.6"},
    ]

