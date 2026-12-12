from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, Tag


NOISE_TAGS = ("script", "style", "noscript", "svg", "iframe", "template", "canvas")
CHROME_TAGS = frozenset({"nav", "header", "footer", "aside"})
CHROME_ROLES = frozenset({"navigation", "banner", "contentinfo", "dialog", "menubar", "menu"})
CHROME_CLASS_RE = re.compile(
    r"(?:^|[\s_-])(navbar|nav-?menu|mega-?menu|dropdown-?menu|site-?header|site-?footer|top-?bar|breadcrumb|gsc-|modal|interlanguage|mw-portlet|vector-menu|sidebar)(?:$|[\s_-])",
    re.IGNORECASE,
)
RANK_CELL_RE = re.compile(r"^\d+\.?$")
ALNUM_RE = re.compile(r"[A-Za-z0-9]")
WHITESPACE_RE = re.compile(r"\s+")
NEXT_LABEL_RE = re.compile(
    r"^(?:next(?:\s+page)?|older(?:\s+posts)?|load\s+more|show\s+more|more\s+results|›|»|→|>)$",
    re.IGNORECASE,
)
LOAD_MORE_RE = re.compile(r"^(?:load\s+more|show\s+more|more\s+results|see\s+more)$", re.IGNORECASE)
PAGE_NUM_IN_URL_RE = re.compile(r"(?:[?&](?:page|p|pg)=|/page/)(\d+)", re.IGNORECASE)


@dataclass(slots=True)
class PaginationControl:
    kind: str  # "url" or "click"
    label: str
    url: str | None = None
    selector: str | None = None
    element_index: int | None = None
    is_load_more: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "label": self.label,
            "url": self.url,
            "selector": self.selector,
            "element_index": self.element_index,
            "is_load_more": self.is_load_more,
        }


@dataclass(slots=True)
class InteractiveElement:
    index: int
    tag: str
    role: str
    text: str
    selector: str
    href: str | None = None
    input_type: str | None = None
    placeholder: str | None = None
    options: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "index": self.index,
            "tag": self.tag,
            "role": self.role,
            "text": self.text,
            "selector": self.selector,
        }
        if self.href:
            payload["href"] = self.href
        if self.input_type:
            payload["input_type"] = self.input_type
        if self.placeholder:
            payload["placeholder"] = self.placeholder
        if self.options:
            payload["options"] = self.options
        return payload


@dataclass(slots=True)
class DOMSnapshot:
    url: str
    title: str
    meta_description: str | None
    text_content: str
    headings: list[str] = field(default_factory=list)
    elements: list[InteractiveElement] = field(default_factory=list)
    json_ld: list[dict[str, Any]] = field(default_factory=list)
    links: list[dict[str, str]] = field(default_factory=list)
    pagination_next: PaginationControl | None = None
    tables: list[list[dict[str, str]]] = field(default_factory=list)
    cards: list[dict[str, Any]] = field(default_factory=list)
    key_values: dict[str, str] = field(default_factory=dict)

    def to_prompt_context(self, *, max_text_chars: int = 12_000, max_elements: int = 80) -> str:
        sections: list[str] = [
            f"URL: {self.url}",
            f"TITLE: {self.title or '(untitled)'}",
        ]
        if self.meta_description:
            sections.append(f"DESCRIPTION: {self.meta_description}")
        if self.pagination_next is not None:
            pg = self.pagination_next
            target = pg.url or pg.selector or f"element [{pg.element_index}]"
            sections.append(f"PAGINATION_NEXT: {pg.label} ({pg.kind}: {target})")
        if self.headings:
            sections.append("HEADINGS:\n" + "\n".join(f"- {h}" for h in self.headings[:30]))
        if self.json_ld:
            encoded_ld = json.dumps(self.json_ld[:5], ensure_ascii=False)[:2500]
            sections.append(f"STRUCTURED_JSON_LD:\n{encoded_ld}")
        if self.elements:
            lines: list[str] = []
            for elem in self.elements[:max_elements]:
                extra = f" -> {elem.href}" if elem.href else ""
                if elem.input_type:
                    extra += f" [type={elem.input_type}]"
                if elem.placeholder:
                    extra += f" [placeholder={elem.placeholder}]"
                if elem.options:
                    extra += f" [options={', '.join(elem.options[:10])}]"
                lines.append(f"[{elem.index}] <{elem.tag}> {elem.text}{extra}")
            sections.append("INTERACTIVE_ELEMENTS:\n" + "\n".join(lines))

        body = self.text_content[:max_text_chars]
        if len(self.text_content) > max_text_chars:
            body += "\n...[truncated]"
        sections.append(f"PAGE_TEXT:\n{body}")
        return "\n\n".join(sections)

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": self.title,
            "meta_description": self.meta_description,
            "headings": self.headings[:25],
            "element_count": len(self.elements),
            "link_count": len(self.links),
            "table_count": len(self.tables),
            "card_count": len(self.cards),
            "pagination_next": self.pagination_next.to_dict() if self.pagination_next else None,
            "text_preview": self.text_content[:1000],
        }


def distill_html(html: str, base_url: str, *, max_elements: int = 120) -> DOMSnapshot:
    """Parse raw HTML into a clean, compact DOMSnapshot suitable for LLM reasoning."""
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")

    title = _clean_text(soup.title.get_text(" ", strip=True)) if soup.title else ""

    meta_description: str | None = None
    meta_tag = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    if isinstance(meta_tag, Tag) and meta_tag.get("content"):
        meta_description = _clean_text(str(meta_tag.get("content")))

    json_ld: list[dict[str, Any]] = []
    for script in soup.find_all("script", attrs={"type": re.compile(r"application/ld\+json", re.I)}):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            json_ld.append(parsed)
        elif isinstance(parsed, list):
            json_ld.extend(item for item in parsed if isinstance(item, dict))

    # Check <link rel="next"> in <head> before stripping tags
    head_next_url: str | None = None
    head_next = soup.find("link", attrs={"rel": lambda r: r and ("next" in r if isinstance(r, list) else "next" in str(r).lower())})
    if isinstance(head_next, Tag) and isinstance(head_next.get("href"), str):
        candidate_next = urljoin(base_url, head_next["href"].strip())
        if urlparse(candidate_next).scheme in {"http", "https"}:
            head_next_url = candidate_next

    for tag_name in NOISE_TAGS:
        for node in soup.find_all(tag_name):
            node.decompose()

    headings: list[str] = []
    for heading in soup.find_all(["h1", "h2", "h3", "h4"]):
        text = _clean_text(heading.get_text(" ", strip=True))
        if text and text not in headings:
            headings.append(text)

    elements: list[InteractiveElement] = []
    links: list[dict[str, str]] = []
    seen_links: set[str] = set()

    interactive_tags = soup.find_all(
        lambda tag: isinstance(tag, Tag)
        and (
            tag.name in {"a", "button", "input", "select", "textarea"}
            or tag.get("data-kf-id") is not None
            or str(tag.get("role") or "").lower() in {"button", "link", "menuitem", "tab"}
        )
    )
    for node in interactive_tags:
        if len(elements) >= max_elements:
            break
        if not isinstance(node, Tag):
            continue
        tag_name = node.name.lower()
        href_abs: str | None = None
        if tag_name == "a":
            raw_href = node.get("href")
            if not raw_href or not isinstance(raw_href, str):
                continue
            cleaned_href = raw_href.strip()
            if not cleaned_href or cleaned_href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            href_abs = urljoin(base_url, cleaned_href)
            parsed_href = urlparse(href_abs)
            if parsed_href.scheme not in {"http", "https"}:
                continue

        label = _extract_element_label(node)
        if tag_name == "a" and not label:
            label = href_abs or ""
        if tag_name == "button" and not label:
            continue
        if tag_name == "input" and str(node.get("type", "")).lower() == "hidden":
            continue

        options: list[str] = []
        if tag_name == "select":
            for opt in node.find_all("option"):
                opt_val = str(opt.get("value") or _clean_text(opt.get_text(" ", strip=True)))
                if opt_val:
                    options.append(opt_val)

        selector = _build_selector(node)
        element = InteractiveElement(
            index=len(elements),
            tag=tag_name,
            role=str(node.get("role") or ("link" if tag_name == "a" else tag_name)),
            text=label[:160],
            selector=selector,
            href=href_abs,
            input_type=str(node.get("type")) if tag_name == "input" and node.get("type") else None,
            placeholder=str(node.get("placeholder")) if node.get("placeholder") else None,
            options=options,
        )
        elements.append(element)

        if href_abs and href_abs not in seen_links:
            seen_links.add(href_abs)
            links.append({"text": label[:160], "url": href_abs})

    articles = soup.find_all("article")
    main_container = soup.find("main") or (articles[0] if len(articles) == 1 else None) or soup.body or soup
    use_chrome_filter = main_container.name not in {"main", "article"}
    text_lines: list[str] = []
    seen_lines: set[str] = set()

    # Extract key-value metadata from <dl><dt><dd> AND vertical infobox/spec tables
    key_values: dict[str, str] = {}
    for dl in main_container.find_all("dl")[:10]:
        if use_chrome_filter and _is_inside_chrome_or_hidden(dl):
            continue
        dts = dl.find_all("dt")
        dds = dl.find_all("dd")
        for dt, dd in zip(dts, dds):
            k = _clean_text(dt.get_text(" ", strip=True)).rstrip(":")
            v = _clean_text(dd.get_text(" ", strip=True))
            if k and v and len(k) <= 80:
                key_values[k] = v

    # Render clean data tables into Markdown rows AND capture structured row dicts / infobox key-values
    table_lines: list[str] = []
    structured_tables: list[list[dict[str, str]]] = []
    for table in main_container.find_all("table")[:15]:
        if _is_hidden_or_widget_table(table):
            continue
        kv_extracted = _parse_key_value_table(table)
        if kv_extracted:
            key_values.update(kv_extracted)
            table_lines.append("\n".join(f"| {k} | {v} |" for k, v in list(kv_extracted.items())[:25]))
            continue
        parsed_rows, rows_md = _parse_data_table(table)
        if rows_md:
            table_lines.append("\n".join(rows_md))
        if parsed_rows:
            structured_tables.append(parsed_rows)

    # Extract repeated card / article blocks for generic list extraction (excluding nav/footer/hidden chrome)
    cards = _extract_cards(main_container, base_url, filter_chrome=use_chrome_filter)

    for block in main_container.find_all(["h1", "h2", "h3", "h4", "p", "li", "dt", "dd"]):
        if block.find_parent("table") is not None:
            continue
        if use_chrome_filter and _is_inside_chrome_or_hidden(block):
            continue
        line = _clean_text(block.get_text(" ", strip=True))
        if len(line) < 3 or not ALNUM_RE.search(line) or line in seen_lines:
            continue
        seen_lines.add(line)
        prefix = "## " if block.name in {"h1", "h2", "h3"} else "- " if block.name == "li" else ""
        text_lines.append(f"{prefix}{line}")

    if table_lines:
        text_lines.append("## Tables\n" + "\n\n".join(table_lines))

    text_content = "\n".join(text_lines)
    if len(text_content) < 200:
        if use_chrome_filter:
            fallback_parts = [
                cleaned
                for s in main_container.strings
                if isinstance(s.parent, Tag)
                and not _is_inside_chrome_or_hidden(s.parent)
                and (cleaned := _clean_text(str(s)))
            ]
            fallback_text = " ".join(fallback_parts)
        else:
            fallback_text = _clean_text(main_container.get_text(" ", strip=True))
        if len(fallback_text) > len(text_content):
            text_content = fallback_text

    pagination_next = _detect_pagination_next(
        soup=soup,
        base_url=base_url,
        elements=elements,
        head_next_url=head_next_url,
    )

    return DOMSnapshot(
        url=base_url,
        title=title,
        meta_description=meta_description,
        text_content=text_content,
        headings=headings,
        elements=elements,
        json_ld=json_ld,
        links=links,
        pagination_next=pagination_next,
        tables=structured_tables,
        cards=cards,
        key_values=key_values,
    )


def _detect_pagination_next(
    *,
    soup: BeautifulSoup,
    base_url: str,
    elements: list[InteractiveElement],
    head_next_url: str | None,
) -> PaginationControl | None:
    # 1. Explicit <a rel="next">
    a_next = soup.find("a", attrs={"rel": lambda r: r and ("next" in r if isinstance(r, list) else "next" in str(r).lower())})
    if isinstance(a_next, Tag) and isinstance(a_next.get("href"), str):
        href = urljoin(base_url, a_next["href"].strip())
        if urlparse(href).scheme in {"http", "https"} and href != base_url:
            return PaginationControl(
                kind="url",
                label=_clean_text(a_next.get_text(" ", strip=True)) or "Next",
                url=href,
                selector=_build_selector(a_next),
            )

    # 2. Explicit <link rel="next"> in <head>
    if head_next_url and head_next_url != base_url:
        return PaginationControl(kind="url", label="Next", url=head_next_url)

    # 3. Interactive element matching "Next", "Next page", "Load more", "›", "»"
    for elem in elements:
        cleaned = elem.text.strip()
        if not cleaned:
            continue
        if NEXT_LABEL_RE.match(cleaned) or cleaned.lower().startswith("next "):
            is_load_more = bool(LOAD_MORE_RE.match(cleaned))
            if elem.href and elem.href != base_url and not is_load_more:
                return PaginationControl(
                    kind="url",
                    label=cleaned,
                    url=elem.href,
                    selector=elem.selector,
                    element_index=elem.index,
                )
            return PaginationControl(
                kind="click",
                label=cleaned,
                selector=elem.selector,
                element_index=elem.index,
                is_load_more=is_load_more,
            )

    # 4. Sequential page number link (e.g. currently on page=1 -> link to page=2)
    current_page_num = 1
    current_match = PAGE_NUM_IN_URL_RE.search(base_url)
    if current_match:
        try:
            current_page_num = int(current_match.group(1))
        except ValueError:
            current_page_num = 1
    target_page_num = current_page_num + 1
    base_host = urlparse(base_url).netloc.lower()
    for elem in elements:
        if not elem.href or urlparse(elem.href).netloc.lower() != base_host:
            continue
        match = PAGE_NUM_IN_URL_RE.search(elem.href)
        if match and int(match.group(1)) == target_page_num:
            return PaginationControl(
                kind="url",
                label=elem.text or f"Page {target_page_num}",
                url=elem.href,
                selector=elem.selector,
                element_index=elem.index,
            )
    return None


def _is_hidden_node(node: Tag) -> bool:
    if node.has_attr("hidden"):
        return True
    if str(node.get("aria-hidden") or "").strip().lower() == "true":
        return True
    style = str(node.get("style") or "").replace(" ", "").lower()
    if "display:none" in style or "visibility:hidden" in style:
        return True
    return False


def _is_inside_chrome_or_hidden(node: Tag) -> bool:
    cur: Any = node
    while isinstance(cur, Tag):
        if _is_hidden_node(cur):
            return True
        if cur.name in CHROME_TAGS:
            return True
        role = str(cur.get("role") or "").strip().lower()
        if role in CHROME_ROLES:
            return True
        classes = " ".join(cur.get("class") or [])
        if classes and CHROME_CLASS_RE.search(classes):
            return True
        cur = cur.parent
    return False


def _is_hidden_or_widget_table(table: Tag) -> bool:
    role = str(table.get("role") or "").strip().lower()
    if role in {"presentation", "none"}:
        return True
    cur: Any = table
    while isinstance(cur, Tag):
        if _is_hidden_node(cur):
            return True
        classes = " ".join(cur.get("class") or [])
        if classes and re.search(r"\bgsc-|search-?box|modal", classes, re.IGNORECASE):
            return True
        cur = cur.parent
    return False


def _parse_key_value_table(table: Tag) -> dict[str, str]:
    """Detect vertical 2-column key-value tables (e.g., Wikipedia infoboxes, product specs) with <th>Key</th><td>Value</td>."""
    kv_rows: dict[str, str] = {}
    total_checked = 0
    th_td_pairs = 0
    for tr in table.find_all("tr")[:60]:
        if _is_hidden_node(tr):
            continue
        cells = tr.find_all(["th", "td"], recursive=False)
        if not cells:
            cells = tr.find_all(["th", "td"])
        if len(cells) != 2:
            continue
        total_checked += 1
        if cells[0].name == "th" and cells[1].name == "td":
            th_td_pairs += 1
            k = _clean_text(cells[0].get_text(" ", strip=True)).rstrip(":")
            v = _clean_text(cells[1].get_text(" ", strip=True))
            if k and v and ALNUM_RE.search(k) and len(k) <= 80:
                kv_rows[k] = v[:300]
    if total_checked >= 2 and th_td_pairs >= 2 and (th_td_pairs / total_checked) >= 0.6:
        return kv_rows
    return {}


def _parse_data_table(table: Tag) -> tuple[list[dict[str, str]], list[str]]:
    """Extract clean header-keyed rows from an HTML data table, skipping spacer/banner/symbol-only rows."""
    raw_rows: list[tuple[list[str], bool]] = []
    for tr in table.find_all("tr")[:80]:
        if _is_hidden_node(tr):
            continue
        cell_tags = tr.find_all(["th", "td"], recursive=False)
        if not cell_tags:
            cell_tags = tr.find_all(["th", "td"])
        cells = [_clean_text(cell.get_text(" ", strip=True)) for cell in cell_tags]
        meaningful_cells = [c for c in cells if ALNUM_RE.search(c)]
        if not meaningful_cells:
            continue
        is_th_row = bool(cell_tags) and all(c.name == "th" for c in cell_tags)
        raw_rows.append((cells, is_th_row))

    if len(raw_rows) < 2:
        return [], []

    # Check if row 0 looks like a ranked data row (e.g. "1." | "..." on Hacker News) rather than column headers
    first_cells, first_is_th = raw_rows[0]
    is_headerless_ranked = (not first_is_th) and bool(first_cells) and bool(RANK_CELL_RE.match(first_cells[0]))

    if is_headerless_ranked:
        max_cols = max(len(r[0]) for r in raw_rows[:10])
        headers = [f"col_{i}" for i in range(max_cols)]
        data_start_idx = 0
        header_cells: list[str] = []
    else:
        # Find the true column header row (supports multi-row thead banners like colspan title + column names)
        header_idx = 0
        best_header_score = -1
        for idx, (cells, is_th_row) in enumerate(raw_rows[:4]):
            alnum_count = sum(1 for c in cells if ALNUM_RE.search(c))
            if alnum_count < 2:
                continue
            score = alnum_count * 2 + (5 if is_th_row else 0)
            if score >= best_header_score:
                best_header_score = score
                header_idx = idx

        header_cells = raw_rows[header_idx][0]
        if sum(1 for c in header_cells if ALNUM_RE.search(c)) < 2:
            return [], []
        headers = [h if ALNUM_RE.search(h) else f"col_{i}" for i, h in enumerate(header_cells)]
        data_start_idx = header_idx + 1

    rows_md = ["| " + " | ".join(headers) + " |"]
    parsed_rows: list[dict[str, str]] = []

    for cells, is_th_row in raw_rows[data_start_idx:]:
        if is_th_row and cells == header_cells:
            continue
        alnum_count = sum(1 for c in cells if ALNUM_RE.search(c))
        if alnum_count < 2:
            continue
        entry = {headers[i]: cells[i] for i in range(min(len(headers), len(cells)))}
        if any(ALNUM_RE.search(v) for v in entry.values()):
            parsed_rows.append(entry)
            rows_md.append("| " + " | ".join(cells[: len(headers)]) + " |")

    if not parsed_rows:
        return [], []
    return parsed_rows, rows_md


def _extract_cards(container: Tag | BeautifulSoup, base_url: str, *, filter_chrome: bool = False) -> list[dict[str, Any]]:
    """Extract repeated content cards (<article>, .card, .item, .quote, etc.) generically."""
    cards: list[dict[str, Any]] = []
    seen_texts: set[str] = set()

    candidates: list[Tag] = list(container.find_all("article")[:40])
    if len(candidates) < 2:
        card_class_re = re.compile(r"\b(card|item|quote|product|listing|post|result|entry|job|offer)\b", re.I)
        candidates = [
            node
            for node in container.find_all(["div", "li", "section"], class_=card_class_re)[:60]
            if isinstance(node, Tag) and node.find_parent(class_=card_class_re) is None
        ]

    for node in candidates:
        if filter_chrome and _is_inside_chrome_or_hidden(node):
            continue
        full_text = _clean_text(node.get_text(" ", strip=True))
        if len(full_text) < 12 or not ALNUM_RE.search(full_text) or full_text in seen_texts:
            continue
        seen_texts.add(full_text)

        heading_tag = node.find(["h1", "h2", "h3", "h4"])
        link_tag = node.find("a", href=True)
        card_url = base_url
        if isinstance(link_tag, Tag) and isinstance(link_tag.get("href"), str):
            resolved = urljoin(base_url, link_tag["href"].strip())
            if urlparse(resolved).scheme in {"http", "https"}:
                card_url = resolved

        title = (
            _clean_text(heading_tag.get_text(" ", strip=True))
            if isinstance(heading_tag, Tag)
            else (_clean_text(link_tag.get_text(" ", strip=True)) if isinstance(link_tag, Tag) else full_text[:120])
        )
        author_tag = node.find(["small", "cite"]) or node.find(class_=re.compile(r"author|byline|company", re.I))
        author = _clean_text(author_tag.get_text(" ", strip=True)) if isinstance(author_tag, Tag) else None
        cards.append(
            {
                "title": title[:160],
                "text": full_text[:800],
                "url": card_url,
                "author": author,
            }
        )
    return cards


def _extract_element_label(node: Tag) -> str:
    text = _clean_text(node.get_text(" ", strip=True))
    if text:
        return text
    for attr in ("aria-label", "title", "placeholder", "name", "id", "value"):
        val = node.get(attr)
        if isinstance(val, str) and val.strip():
            return _clean_text(val)
    return ""


def _build_selector(node: Tag) -> str:
    kf_id = node.get("data-kf-id")
    if isinstance(kf_id, str) and kf_id.strip():
        return f'[data-kf-id="{kf_id.strip()}"]'
    node_id = node.get("id")
    if isinstance(node_id, str) and node_id.strip():
        escaped = node_id.strip().replace('"', '\\"')
        return f"#{escaped}" if re.match(r"^[A-Za-z_][A-Za-z0-9_-]*$", escaped) else f'[id="{escaped}"]'
    if node.name == "a" and isinstance(node.get("href"), str):
        href = node["href"].replace('"', '\\"')
        return f'a[href="{href}"]'
    name_attr = node.get("name")
    if isinstance(name_attr, str) and name_attr.strip():
        escaped_name = name_attr.strip().replace('"', '\\"')
        return f'{node.name}[name="{escaped_name}"]'
    aria_label = node.get("aria-label")
    if isinstance(aria_label, str) and aria_label.strip():
        escaped_aria = aria_label.strip().replace('"', '\\"')
        return f'{node.name}[aria-label="{escaped_aria}"]'
    return node.name


def _clean_text(value: str) -> str:
    return WHITESPACE_RE.sub(" ", value).strip()
