"""Fetch complete IVP articles without Yandex Disk; reuse the indexing version protocol."""

import hashlib
import re
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlsplit

from .chunking import chunks
from .parsers import Block
from .repository import file_data, utcnow
from .vectors import HTTP, batches

ARTICLE_SECTIONS = {
    "4010": "Часто задаваемые вопросы",
    "4020": "База знаний",
    "402010": "База знаний - Управление каталогом",
    "402020": "База знаний - Улучшение поиска карточек в iPRO 3",
    "402030": "База знаний - Интеграция",
    "402031": "База знаний - Заявка EDI",
    "402040": "База знаний - Маркетинг",
    "402050": "База знаний - Коммуникации",
    "402060": "База знаний - Вебинары",
    "402070": "База знаний - Аналитика",
    "402080": "База знаний - Начало работы в iPRO OneTeam",
    "402090": "База знаний - Проекты",
}


def article_sections(class_codes):
    """Use observed list-query classes, prefer specific classes over the 4020 parent."""
    codes = sorted(set(class_codes))
    sections = [
        ARTICLE_SECTIONS[code]
        for code in codes
        if code in ARTICLE_SECTIONS
        and not (
            code == "4020"
            and any(c.startswith("4020") and c != "4020" and c in ARTICLE_SECTIONS for c in codes)
        )
    ]
    return codes, sections


class TextExtractor(HTMLParser):
    def __init__(self, base_url=""):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0
        self.base_url = base_url
        self.anchor = None
        self.links = []

    def finish_anchor(self):
        if self.anchor is None:
            return
        index, href = self.anchor
        raw_label = "".join(self.parts[index:])
        label = " ".join(raw_label.split())
        if label and href:
            # A relative URL requires an explicitly configured browser/UI base.
            try:
                target = urljoin(self.base_url, href) if self.base_url else href
                parsed = urlsplit(target)
            except ValueError:
                self.anchor = None
                return
            if parsed.scheme.lower() in {"http", "https", "mailto"} and (
                parsed.scheme.lower() == "mailto" or parsed.netloc
            ):
                escaped_label = label.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
                escaped_url = quote(target, safe=":/?#[]@!$&'()*+,;=%-._~")
                leading = raw_label[: len(raw_label) - len(raw_label.lstrip())]
                trailing = raw_label[len(raw_label.rstrip()) :]
                self.parts[index:] = [f"{leading}[{escaped_label}](<{escaped_url}>){trailing}"]
                self.links.append({"text": label, "url": target})
            elif not parsed.scheme:
                self.links.append({"text": label, "url": href, "unresolved": True})
        self.anchor = None

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        elif tag == "a" and not self.hidden:
            self.finish_anchor()
            self.anchor = (len(self.parts), (dict(attrs).get("href") or "").strip())
        elif tag in {"br", "p", "li", "tr", "h1", "h2", "h3"} and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.hidden:
            self.hidden -= 1
        elif tag == "a" and not self.hidden:
            self.finish_anchor()
        elif tag in {"p", "li", "tr", "h1", "h2", "h3"} and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def extract_article(value, base_url=""):
    parser = TextExtractor(base_url)
    parser.feed(value)
    parser.close()
    parser.finish_anchor()
    return re.sub(r"\n{3,}", "\n\n", "".join(parser.parts)).strip(), parser.links


def extract_text(value):
    return extract_article(value)[0]


def article_chunks(text, size, overlap, links):
    """Keep fitting Markdown links intact at chunk boundaries; preserve overlap when possible."""
    if not links:
        yield from chunks([Block(text)], size, overlap)
        return
    spans = []
    for match in re.finditer(r"\[(?:\\.|[^\]\\])*\]\(<[^>\n]*>\)", text):
        if match.end() - match.start() <= size:
            spans.append((match.start(), match.end()))
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            for sep in ("\n\n", "\n", ". ", "; ", " "):
                pos = text.rfind(sep, start + max(overlap + 1, size // 2), end)
                if pos >= 0:
                    end = pos + len(sep)
                    break
            for left, right in spans:
                if left < end < right:
                    end = left if left > start else right
                    break
        yield Block(text[start:end])
        if end >= len(text):
            break
        next_start = max(start + 1, end - overlap)
        for left, right in spans:
            if left < next_start < right:
                next_start = left if left > start else right
                break
        start = next_start


@dataclass
class ArticleFile:
    name: str
    path: str
    size: int
    modified: object
    key: str


class Articles(HTTP):
    def listing(self):
        s = self.settings
        classes = [x.strip() for x in s.ivp_class120.split(",") if x.strip()]
        if not classes or any(not x.isdecimal() for x in classes):
            raise ValueError("IVP_CLASS120 must contain comma-separated numeric values")
        seen = {}
        for category in dict.fromkeys(classes):
            page, previous = 1, None
            while page <= s.ivp_max_pages:
                response = self.request(
                    "GET",
                    s.ivp_api_url,
                    params={
                        "code": s.ivp_api_code,
                        "class120": category,
                        "page": page,
                        "rows": s.ivp_page_size,
                    },
                    headers={"Accept": "application/json"},
                )
                data = response.get("data", response.get("body", {}).get("data"))
                if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
                    raise ValueError("IVP list response is missing data.rows")
                rows = data["rows"]
                if not rows:
                    break
                ids = tuple(str(row.get("id", "")) for row in rows if isinstance(row, dict))
                if len(ids) != len(rows) or any(not re.fullmatch(r"[A-Za-z0-9_-]+", i) for i in ids):
                    raise ValueError("IVP list contains missing or unsafe article ID")
                if ids == previous:
                    raise ValueError("IVP API returned the same page twice")
                previous = ids
                for record in rows:
                    key = str(record["id"]).lower()
                    if key not in seen:
                        seen[key] = {**record, "_ivp_query_classes": set()}
                    seen[key]["_ivp_query_classes"].add(category)
                if len(rows) < s.ivp_page_size:
                    break
                page += 1
            else:
                raise ValueError("IVP pagination exceeded IVP_MAX_PAGES")
        # Gather memberships first: a parent category can return the same article as a child.
        for record in seen.values():
            record["_ivp_query_classes"] = sorted(record["_ivp_query_classes"])
            yield record

    def detail(self, record):
        url = self.settings.ivp_api_url.rstrip("/") + "/" + quote(str(record["id"]), safe="")
        response = self.request(
            "GET", url, params={"preview": "false"}, headers={"Accept": "application/json"}
        )
        data = response.get("data", response.get("body", {}).get("data"))
        if not isinstance(data, dict) or not data:
            raise ValueError("IVP detail response is missing data")
        if data.get("id") is not None and str(data["id"]) != str(record["id"]):
            raise ValueError("IVP detail ID mismatch")
        # Preserve query provenance even if the detail response contains the same key.
        return {**record, **data, "_ivp_query_classes": record.get("_ivp_query_classes", [])}


def index_article(sync, record, options):
    from .sync import digest_json

    s = sync.settings
    article_id = str(record["id"])
    filename = f"IVP_{article_id}.md"
    key = "ivp_article:" + filename.lower()
    if "desc" not in record and "short" not in record:
        raise ValueError("IVP article response has no text fields")
    body, links = extract_article(
        str(record.get("desc") or record.get("short") or ""), s.ivp_article_base_url
    )
    if not body:
        return {
            "file_name": filename,
            "source_key": key,
            "status": "SKIPPED",
            "reason": "empty_article",
            "chunks_created": 0,
        }
    title = str(record.get("name") or record.get("name_en") or article_id)
    kind = str(record.get("TypeDocName") or "Справка iPRO")
    codes, sections = article_sections(record.get("_ivp_query_classes") or [])
    url = s.ivp_api_url.rstrip("/") + "/" + quote(article_id, safe="")
    text = f"# Метаданные справки iPRO\nНазвание: {title}\nID: {article_id}\nТип: {kind}\nДата: {record.get('date') or ''}\n\n# Содержимое\n{body}"
    meta = {
        "source_type": "ivp_article",
        "file_name": filename,
        "extension": "md",
        "document_title": title,
        "document_type": kind,
        "source_description": title,
        "cabinet_path": kind,
        "download_url": "",
        "yandex_path": "",
        "ivp_id": article_id,
        "ivp_date": str(record.get("date") or ""),
        "document_type_name": kind,
        "source_url": s.ivp_api_url,
        "sheet_names": "",
        "excel_rows": "",
        "source_text_length": len(text),
        "class120": str(record.get("class120") or ""),
        "article_class_codes": codes,
        "article_sections": sections,
        "article_section": sections[0] if sections else "",
    }
    if links:
        meta["article_links"] = links
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    meta_hash = digest_json(meta)
    state = sync.files.get(key)
    status = "NEW" if not state or not state.get("indexed_at") else "UPDATED"
    if (
        state
        and state.get("indexed_at")
        and state.get("status") != "ERROR"
        and state.get("content_sha256") == sha
        and state.get("metadata_sha256") == meta_hash
        and not options.get("force")
    ):
        status = "UNCHANGED"
    result = {"file_name": filename, "source_key": key, "status": status, "chunks_created": 0}
    if options.get("dry_run") or status == "UNCHANGED":
        return result
    file = ArticleFile(filename, url, len(text.encode("utf-8")), utcnow(), key)
    sync.files.ensure(file)
    version = digest_json(
        {
            "sha": sha,
            "meta": meta_hash,
            "model": s.embedding_model,
            "size": s.chunk_size,
            "overlap": s.chunk_overlap,
        }
    )
    if state and state.get("active_version") == version:
        version = digest_json({"version": version, "attempt": str(time.time_ns())})
    sync.files.pending(key, version, "staging")
    meta["indexed_at"] = utcnow().isoformat()
    meta["content_sha256"] = sha
    count = 0
    for batch in batches(
        article_chunks(text, s.chunk_size, s.chunk_overlap, links),
        min(s.embedding_batch_size, s.qdrant_batch_size),
    ):
        sync.guard(check_database=True)
        vectors = sync.embeddings.embed([chunk.text for chunk in batch])
        sync.guard(check_database=True)
        sync.qdrant.upload(key, version, batch, vectors, meta, count)
        count += len(batch)
    sync.qdrant.verify(key, version, count)
    data = {
        "file": file_data(file),
        "metadata": meta,
        "sha256": sha,
        "metadata_sha256": meta_hash,
        "chunks": count,
    }
    sync.files.pending(key, version, "verified", data)
    sync.finalize(key, version, data)
    result["chunks_created"] = count
    return result
