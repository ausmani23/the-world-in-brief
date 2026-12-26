#!/usr/bin/env python3
"""
Paper links for reader.py.

Many picks are short blog posts that mostly quote a paper's abstract. For those
the reader should get the paper, not the post. resolve_paper(pick, client)
returns the pick pointing at the paper, or the pick unchanged.

The rule is precision-first; any doubt keeps the blog post:
  1. Only posts of at most MAX_POST_WORDS are considered. A longer post is
     treated as commentary in its own right.
  2. Candidate papers are links that appear in the post itself. No URL ever
     comes from the model.
  3. A candidate must be shown to be the right document: the post must share at
     least MIN_SHARED word sequences with it (i.e. it quotes it). Text comes
     from the page or PDF, or, where the publisher blocks us, from the DOI's
     registered abstract (OpenAlex, then Crossref).
  4. Claude judges whether the post is mainly a summary of that document or
     adds a substantial argument of its own, and writes a blurb on the paper.
     The title it reports must occur in the document.
  5. If the paper is a paywalled journal version, a free version is used
     instead when the registries list one with the same title and an author in
     common.
"""

import re
import io
import json
import html
import logging
import unicodedata
from urllib.parse import urlsplit, quote

import requests
import trafilatura
from lxml import html as lxml_html

from briefing import ARTICLE_UA

log = logging.getLogger("papers")

MAX_POST_WORDS = 1000
MAX_LINKS      = 8
SHINGLE        = 6      # words per sequence when comparing post and document
MIN_SHARED     = 25     # shared sequences needed to accept a document
TIMEOUT        = 20
JUDGE_MODEL    = "claude-sonnet-5"

_SKIP_HOSTS = re.compile(
    r"(^|\.)(x\.com|twitter\.com|t\.co|facebook\.com|linkedin\.com|bsky\.app|"
    r"instagram\.com|youtube\.com|youtu\.be|amazon\.[a-z.]+|amzn\.to|wikipedia\.org|"
    r"chatgpt\.com|claude\.ai|spotify\.com|apple\.com)$", re.I)
_DOI = re.compile(r"10\.\d{4,9}/[^\s?#\"<>]+", re.I)

JUDGE_PROMPT = (
    "Below are a blog POST and the opening of a DOCUMENT the post links to and quotes.\n"
    "Decide whether a reader would lose nothing important by being sent to the document "
    "instead of the post.\n\n"
    "is_research_paper: true only if the document is a scholarly paper, working paper or "
    "research report, or a web page presenting that paper with its abstract (not a news "
    "story, book page or blog post).\n"
    "is_mainly_summary: true if the post mostly quotes, summarises or points to the "
    "document, with at most a few sentences of the blogger's own reaction. A quoted "
    "abstract plus a line saying whose paper it is always counts as true. False if the "
    "post makes a substantial argument, criticism or synthesis of its own, or discusses "
    "several papers at comparable length.\n"
    "title: the paper's title exactly as printed in the document.\n"
    "authors: list of the authors' full names as printed there (empty if not shown).\n"
    "reason: one sentence on what the paper argues or finds and what makes it worth "
    "reading. Neutral blurb about the paper itself; do not mention the blog post or the "
    "reader. Use only what the texts say.\n\n"
    "Return ONLY a JSON object with those five keys, no markdown fences."
)

# ── Text comparison ───────────────────────────────────────────────────────────

def _tokens(text):
    text = unicodedata.normalize("NFKC", text or "")
    text = re.sub(r"-\s*\n\s*", "", text)          # PDF line-break hyphens
    return re.findall(r"[a-z0-9]+", text.lower())

def _shingles(text):
    t = _tokens(text)
    return {" ".join(t[i:i + SHINGLE]) for i in range(len(t) - SHINGLE + 1)}

def shared_sequences(a, b):
    return len(_shingles(a) & _shingles(b))

def _same_title(a, b):
    a, b = _tokens(a), _tokens(b)
    if not a or not b:
        return False
    short, long_ = sorted((a, b), key=len)
    # equal, or one is the other minus its subtitle
    return a == b or (len(short) >= 4 and long_[:len(short)] == short)

def _surnames(names):
    return {_tokens(n)[-1] for n in names if _tokens(n)}

# ── Loading documents ─────────────────────────────────────────────────────────

def _get(url, **kw):
    return requests.get(url, headers={"User-Agent": ARTICLE_UA}, timeout=TIMEOUT, **kw)

def _doi_from_url(url):
    m = re.search(r"ssrn\.com/.*abstract(?:_id)?=(\d+)", url, re.I)
    if m:
        return f"10.2139/ssrn.{m.group(1)}"
    m = re.search(r"nber\.org/papers/(w\d+)", url, re.I)
    if m:
        return f"10.3386/{m.group(1)}"
    m = _DOI.search(url)
    if not m:
        return None
    return re.sub(r"/(full|pdf|epdf|abstract|meta)$|\.pdf$", "", m.group(0).rstrip("/.,)"))

def registry_record(doi):
    """What OpenAlex / Crossref hold on a DOI: title, authors, abstract, whether
    it is open access and where a free copy is. None if neither knows it."""
    rec = None
    try:
        r = _get(f"https://api.openalex.org/works/doi:{quote(doi, safe='/')}")
        if r.status_code == 200:
            d = r.json()
            words = [(i, w) for w, pos in (d.get("abstract_inverted_index") or {}).items()
                     for i in pos]
            free = [l.get("landing_page_url") or l.get("pdf_url")
                    for l in (d.get("locations") or []) if l.get("is_oa")]
            rec = {"title": d.get("title") or "",
                   "authors": [a["author"]["display_name"] for a in d.get("authorships", [])],
                   "abstract": " ".join(w for _, w in sorted(words)),
                   "is_oa": bool((d.get("primary_location") or {}).get("is_oa")),
                   "free_urls": [u for u in free if u]}
    except Exception as e:
        log.debug(f"  openalex failed for {doi}: {e}")
    if rec and rec["abstract"]:
        return rec
    try:
        r = _get(f"https://api.crossref.org/works/{quote(doi, safe='/')}")
        if r.status_code == 200:
            d = r.json()["message"]
            abstract = html.unescape(re.sub(r"<[^>]+>", " ", d.get("abstract") or ""))
            if rec:
                rec["abstract"] = abstract
            else:
                rec = {"title": (d.get("title") or [""])[0],
                       "authors": [f"{a.get('given', '')} {a.get('family', '')}".strip()
                                   for a in d.get("author", [])],
                       "abstract": abstract, "is_oa": False, "free_urls": []}
    except Exception as e:
        log.debug(f"  crossref failed for {doi}: {e}")
    return rec

def _pdf_text(data, pages=3):
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((p.extract_text() or "") for p in reader.pages[:pages])

def load_document(url):
    """{url, text, title, authors, is_oa, free_urls} for a link, or None."""
    doc = {"url": url, "text": "", "title": "", "authors": [], "is_oa": True, "free_urls": [],
           "is_paper_page": False}   # a PDF, a DOI, or a page with citation metadata
    fetch_url = url
    m = re.search(r"drive\.google\.com/file/d/([\w-]+)", url)
    if m:
        fetch_url = f"https://drive.google.com/uc?export=download&id={m.group(1)}"
    try:
        r = _get(fetch_url, allow_redirects=True)
        if r.status_code == 200:
            if r.content[:5] == b"%PDF-":
                doc["text"] = _pdf_text(r.content)
                doc["is_paper_page"] = True
            else:
                tree = lxml_html.fromstring(r.content)
                def meta(name):
                    return [v.strip() for v in tree.xpath(
                        f"//meta[@name='{name}']/@content") if v.strip()]
                doc["title"]   = (meta("citation_title") or [""])[0]
                doc["authors"] = meta("citation_author")
                doc["is_paper_page"] = bool(doc["title"])
                body = trafilatura.extract(r.text, include_comments=False) or ""
                doc["text"] = "\n".join([doc["title"], *doc["authors"],
                                         *meta("citation_abstract"), *meta("description"), body])
    except Exception as e:
        log.debug(f"  could not read {url}: {e}")
    doi = _doi_from_url(url)
    rec = registry_record(doi) if doi else None
    if rec:
        doc["is_paper_page"] = True
        doc["title"]   = doc["title"] or rec["title"]
        doc["authors"] = doc["authors"] or rec["authors"]
        doc["text"]    = "\n".join([rec["title"], ", ".join(rec["authors"]),
                                    rec["abstract"], doc["text"]])
        # NBER and SSRN pages are themselves the free-to-read working paper.
        preprint = doi.startswith(("10.3386/", "10.2139/"))
        doc["is_oa"]     = rec["is_oa"] or preprint
        doc["free_urls"] = rec["free_urls"]
    return doc if doc["text"].strip() else None

def find_free_version(title, authors, doc, post):
    """A free copy of a paywalled paper: first the copies OpenAlex lists for the
    same work, then NBER / SSRN / arXiv-type records in Crossref with the same
    title and a shared author. Returns a URL or None."""
    paywalled_host = urlsplit(doc["url"]).netloc
    for u in doc["free_urls"]:
        host = urlsplit(u).netloc
        if host and host != paywalled_host and "doi.org" not in host:
            copy = load_document(u)
            if copy and shared_sequences(post, copy["text"]) >= MIN_SHARED:
                return u
    try:
        r = _get("https://api.crossref.org/works", params={
            "query.bibliographic": f"{title} {' '.join(authors[:2])}",
            "rows": 10, "select": "DOI,title,author,type"})
        items = r.json()["message"]["items"] if r.status_code == 200 else []
    except Exception as e:
        log.debug(f"  crossref search failed: {e}")
        items = []
    for it in items:
        doi = it.get("DOI", "").lower()
        if not doi.startswith(("10.3386/w", "10.2139/ssrn", "10.31235/", "10.48550/")):
            continue
        theirs = {(_tokens(a.get("family", "")) or [""])[-1] for a in it.get("author", [])}
        if _same_title(title, (it.get("title") or [""])[0]) and theirs & _surnames(authors):
            return (f"https://www.nber.org/papers/{doi.split('/')[1]}"
                    if doi.startswith("10.3386/") else f"https://doi.org/{doi}")
    return None

def paper_from_listing(doc, title, post):
    """Posts sometimes link an author's homepage, which quotes the abstract but is
    not the paper. Follow the links on that page whose text is the paper's title,
    or that are PDFs, and return the first that is the paper itself, or None."""
    try:
        r = _get(doc["url"], allow_redirects=True)
        tree = lxml_html.fromstring(r.content)
        tree.make_links_absolute(r.url)
    except Exception as e:
        log.debug(f"  could not read listing {doc['url']}: {e}")
        return None
    titled, pdfs = [], []
    for a in tree.xpath("//a[@href]"):
        href = a.get("href")
        if not href.startswith("http") or href.split("#")[0] == doc["url"].split("#")[0]:
            continue
        if _same_title(title, a.text_content()):
            titled.append(href)
        elif re.search(r"\.pdf($|\?)|drive\.google\.com/file", href, re.I):
            pdfs.append(href)
    for href in list(dict.fromkeys(titled + pdfs))[:MAX_LINKS]:
        found = load_document(href)
        if found and found["is_paper_page"] \
                and shared_sequences(post, found["text"]) >= MIN_SHARED:
            return found
    return None

# ── The post ──────────────────────────────────────────────────────────────────

def read_post(url):
    """(text, outbound links in order) of a blog post, or (None, [])."""
    r = _get(url, allow_redirects=True)
    if r.status_code != 200 or not r.text:
        return None, []
    text = trafilatura.extract(r.text, include_comments=False)
    marked = trafilatura.extract(r.text, include_comments=False, include_links=True) or ""
    own, links = urlsplit(url).netloc.replace("www.", ""), []
    for link in re.findall(r"\]\((https?://[^\s)]+)\)", marked):
        host = urlsplit(link).netloc.replace("www.", "")
        if host == own or _SKIP_HOSTS.search(host) or link in links:
            continue
        links.append(link)
    return text, links

def _judge(client, post, doc):
    msg = client.messages.create(
        model=JUDGE_MODEL, max_tokens=2000, output_config={"effort": "low"},
        system=JUDGE_PROMPT,
        messages=[{"role": "user", "content":
                   f"--- POST ---\n{post}\n--- END POST ---\n\n--- DOCUMENT ---\n"
                   f"{' '.join(doc['text'].split()[:900])}\n--- END DOCUMENT ---"}])
    raw = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        import json_repair
        return json_repair.loads(raw)

def _byline(authors):
    last = [a.split()[-1] for a in authors if a.split()]
    if not last:
        return ""
    if len(last) > 3:
        return f"{last[0]} et al."
    return last[0] if len(last) == 1 else f"{', '.join(last[:-1])} & {last[-1]}"

def resolve_paper(pick, client):
    """Return a copy of `pick` that points at the paper, or `pick` unchanged.
    `source` stays the blog, so the per-source caps are unaffected."""
    try:
        post, links = read_post(pick["url"])
        if not post or len(post.split()) > MAX_POST_WORDS:
            return pick
        best, shared = None, 0
        for link in links[:MAX_LINKS]:
            doc = load_document(link)
            n = shared_sequences(post, doc["text"]) if doc else 0
            if n < MIN_SHARED:
                continue
            # The paper itself beats an author page that quotes its abstract.
            if best is None or (doc["is_paper_page"], n) > (best["is_paper_page"], shared):
                best, shared = doc, n
        if best is None:
            return pick
        verdict = _judge(client, post, best)
        if verdict.get("is_research_paper") is not True \
                or verdict.get("is_mainly_summary") is not True:
            log.info(f"  kept post (not just a paper summary): {pick['title'][:70]}")
            return pick
        title  = str(verdict.get("title") or "").strip()
        reason = str(verdict.get("reason") or "").strip()
        t = " ".join(_tokens(title))
        if not reason or len(t) < 8 or t not in " ".join(_tokens(best["text"])):
            log.info(f"  kept post (paper title not confirmed): {pick['title'][:70]}")
            return pick
        if not best["is_paper_page"]:
            best = paper_from_listing(best, title, post)
            if not best:
                log.info(f"  kept post (only an author page is linked): {pick['title'][:70]}")
                return pick
        doc_words = set(_tokens(best["text"]))
        authors = [a for a in map(str, verdict.get("authors") or [])
                   if _surnames([a]) and _surnames([a]) <= doc_words]
        url = best["url"].split("#")[0]
        if not best["is_oa"]:
            url = find_free_version(title, authors, best, post) or url
        log.info(f"  post -> paper: {pick['title'][:50]} -> {title[:60]} "
                 f"({shared} shared sequences) {url}")
        by = _byline(authors)
        return {**pick, "url": url, "title": title, "reason": reason,
                "post_url": pick["url"], "post_title": pick["title"],
                "byline": f"Paper{': ' + by if by else ''} (via {pick['source']})"}
    except Exception as e:
        log.warning(f"  paper lookup failed for {pick['url']}: {e}")
        return pick
