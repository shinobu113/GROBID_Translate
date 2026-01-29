import argparse
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import requests
from lxml import etree
from tqdm import tqdm
from jinja2 import Template


# -----------------------------
# Defaults
# -----------------------------
DEFAULT_GROBID_URL = "http://localhost:8070/api/processFulltextDocument"
DEFAULT_LT_URL = "http://localhost:5000"  # LibreTranslate base URL


# -----------------------------
# Utilities
# -----------------------------
def sha1_text(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def normalize_ws(s: str) -> str:
    s = s.replace("\u00a0", " ")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def split_into_chunks(text: str, max_chars: int = 900) -> List[str]:
    """
    HTTP翻訳API向けに、長すぎる段落を小さめに割る（簡易）。
    """
    text = normalize_ws(text)
    if not text:
        return []

    # 論文英語を想定した雑な文分割
    parts = re.split(r"(?<=[\.\?\!])\s+(?=[A-Z0-9\(\[])|(?<=\;)\s+", text)
    parts = [p.strip() for p in parts if p.strip()]

    chunks = []
    buf = ""
    for p in parts:
        if not buf:
            buf = p
        elif len(buf) + 1 + len(p) <= max_chars:
            buf += " " + p
        else:
            chunks.append(buf)
            buf = p
    if buf:
        chunks.append(buf)
    return chunks


# -----------------------------
# TEI structures
# -----------------------------
@dataclass
class Section:
    heading: Optional[str] = None
    paragraphs: List[str] = field(default_factory=list)


@dataclass
class Paper:
    title: Optional[str] = None
    abstract: List[str] = field(default_factory=list)
    sections: List[Section] = field(default_factory=list)


# -----------------------------
# GROBID call
# -----------------------------
def grobid_process(pdf_path: Path, grobid_url: str, timeout: int = 180) -> str:
    if not pdf_path.exists():
        raise FileNotFoundError(pdf_path)

    with pdf_path.open("rb") as f:
        files = {"input": (pdf_path.name, f, "application/pdf")}
        # まずは無難な最小寄り設定
        data = {
            "consolidateHeader": "1",
            "consolidateCitations": "0",
            "segmentSentences": "1",
        }
        r = requests.post(grobid_url, files=files, data=data, timeout=timeout)
        if r.status_code >= 400:
            print("GROBID error status:", r.status_code, file=sys.stderr)
            print(r.text[:2000], file=sys.stderr)
        r.raise_for_status()
        return r.text


# -----------------------------
# TEI parsing
# -----------------------------
def first_text(elem: Optional[etree._Element]) -> Optional[str]:
    if elem is None:
        return None
    t = "".join(elem.itertext())
    t = normalize_ws(t)
    return t or None


def parse_tei(tei_xml: str) -> Paper:
    parser = etree.XMLParser(recover=True, huge_tree=True)
    root = etree.fromstring(tei_xml.encode("utf-8"), parser=parser)

    ns = {"tei": "http://www.tei-c.org/ns/1.0"}
    paper = Paper()

    # Title
    title_el = root.find(".//tei:teiHeader//tei:fileDesc//tei:titleStmt//tei:title", namespaces=ns)
    paper.title = first_text(title_el)

    # Abstract
    abs_paras = root.findall(".//tei:profileDesc//tei:abstract//tei:p", namespaces=ns)
    paper.abstract = [normalize_ws("".join(p.itertext())) for p in abs_paras if normalize_ws("".join(p.itertext()))]

    # Body sections
    body = root.find(".//tei:text/tei:body", namespaces=ns)
    if body is None:
        return paper

    divs = body.findall(".//tei:div", namespaces=ns)
    if not divs:
        # fallback: grab paragraphs in body
        ps = body.findall(".//tei:p", namespaces=ns)
        sec = Section(heading=None, paragraphs=[])
        for p in ps:
            txt = normalize_ws("".join(p.itertext()))
            if txt:
                sec.paragraphs.append(txt)
        if sec.paragraphs:
            paper.sections.append(sec)
        return paper

    for div in divs:
        head_el = div.find("tei:head", namespaces=ns)
        heading = first_text(head_el)

        ps = div.findall(".//tei:p", namespaces=ns)
        paras = []
        for p in ps:
            txt = normalize_ws("".join(p.itertext()))
            if txt:
                paras.append(txt)

        if not heading and not paras:
            continue

        paper.sections.append(Section(heading=heading, paragraphs=paras))

    # merge consecutive heading-less sections
    merged: List[Section] = []
    for sec in paper.sections:
        if sec.heading is None and merged and merged[-1].heading is None:
            merged[-1].paragraphs.extend(sec.paragraphs)
        else:
            merged.append(sec)
    paper.sections = merged
    return paper


# -----------------------------
# Translation: LibreTranslate
# -----------------------------
class LibreTranslateTranslator:
    """
    LibreTranslate API:
      POST {base_url}/translate
        q=...
        source=en
        target=ja
        format=text
        api_key=... (optional)
    Returns JSON: {"translatedText": "..."} :contentReference[oaicite:3]{index=3}
    """

    def __init__(self, base_url: str, api_key: Optional[str] = None, timeout: int = 60, max_retries: int = 5):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.max_retries = max_retries

    def _post_translate(self, text: str, source: str, target: str) -> str:
        url = f"{self.base_url}/translate"
        data = {
            "q": text,
            "source": source,
            "target": target,
            "format": "text",
        }
        if self.api_key:
            data["api_key"] = self.api_key

        last_err = None
        for i in range(self.max_retries):
            try:
                r = requests.post(url, data=data, timeout=self.timeout)
                # LibreTranslateはエラー時JSONで {"error": "..."} を返すことが多い
                if r.status_code >= 400:
                    try:
                        j = r.json()
                        msg = j.get("error") or r.text
                    except Exception:
                        msg = r.text
                    raise RuntimeError(f"LibreTranslate HTTP {r.status_code}: {msg}")

                j = r.json()
                out = j.get("translatedText", "")
                return normalize_ws(out)

            except Exception as e:
                last_err = e
                # 軽い指数バックオフ
                time.sleep(min(2 ** i, 10))

        raise RuntimeError(f"LibreTranslate failed after retries: {last_err}")

    def translate_text(self, text: str, source: str = "en", target: str = "ja") -> str:
        text = normalize_ws(text)
        if not text:
            return ""

        # 長文を小分けに投げる
        chunks = split_into_chunks(text, max_chars=900)
        outs = []
        for c in chunks:
            outs.append(self._post_translate(c, source=source, target=target))
        return normalize_ws("\n".join(outs))


# -----------------------------
# Caching
# -----------------------------
def load_cache(cache_path: Path) -> Dict[str, str]:
    if cache_path.exists():
        try:
            return json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_cache(cache_path: Path, cache: Dict[str, str]) -> None:
    cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")


# -----------------------------
# HTML output
# -----------------------------
HTML_TEMPLATE = r"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>{{ title or "Translated Paper" }}</title>
<style>
  body { font-family: system-ui, -apple-system, Segoe UI, Roboto, "Noto Sans JP", sans-serif; line-height: 1.75; margin: 2rem auto; max-width: 920px; padding: 0 1rem; }
  h1 { font-size: 1.8rem; margin-bottom: 0.5rem; }
  h2 { margin-top: 2.2rem; border-bottom: 1px solid #ddd; padding-bottom: 0.3rem; }
  .meta { color: #555; margin-bottom: 1.5rem; }
  .abstract { background: #f7f7f7; padding: 1rem; border-radius: 8px; }
  .p { margin: 0.9rem 0; white-space: pre-wrap; }
  details { margin-top: 0.5rem; }
  summary { cursor: pointer; color: #1a73e8; }
  .orig { color: #444; background: #fcfcfc; border: 1px solid #eee; padding: 0.8rem; border-radius: 8px; margin-top: 0.6rem; }
</style>
</head>
<body>
  <h1>{{ title or "（タイトル抽出失敗）" }}</h1>
  <div class="meta">Generated by: GROBID → TEI → LibreTranslate → HTML</div>

  {% if abstract_ja %}
  <h2>要旨（日本語）</h2>
  <div class="abstract">
    {% for p in abstract_ja %}
      <div class="p">{{ p }}</div>
    {% endfor %}
  </div>
  {% endif %}

  {% if abstract_en %}
  <details>
    <summary>要旨（原文）を表示</summary>
    <div class="orig">
      {% for p in abstract_en %}
        <div class="p">{{ p }}</div>
      {% endfor %}
    </div>
  </details>
  {% endif %}

  {% for sec in sections %}
    <h2>{{ sec.heading or "（見出しなし）" }}</h2>
    {% for p in sec.paras_ja %}
      <div class="p">{{ p }}</div>
    {% endfor %}
    <details>
      <summary>このセクションの原文を表示</summary>
      <div class="orig">
        {% for p in sec.paras_en %}
          <div class="p">{{ p }}</div>
        {% endfor %}
      </div>
    </details>
  {% endfor %}
</body>
</html>
"""


def render_html(paper_en: Paper, paper_ja: Paper, out_path: Path) -> None:
    sections = []
    for s_en, s_ja in zip(paper_en.sections, paper_ja.sections):
        sections.append({
            "heading": s_ja.heading or s_en.heading,
            "paras_ja": s_ja.paragraphs,
            "paras_en": s_en.paragraphs,
        })

    tpl = Template(HTML_TEMPLATE)
    html = tpl.render(
        title=paper_ja.title or paper_en.title,
        abstract_ja=paper_ja.abstract,
        abstract_en=paper_en.abstract,
        sections=sections,
    )
    out_path.write_text(html, encoding="utf-8")


# -----------------------------
# Main translation pipeline
# -----------------------------
def translate_paper_structure(
    paper: Paper,
    translator: Optional[LibreTranslateTranslator],
    cache: Dict[str, str],
    source_lang: str = "en",
    target_lang: str = "ja",
) -> Paper:
    """
    translator が None の場合は翻訳せずにそのまま出す（デバッグ用）。
    """
    out = Paper(title=None, abstract=[], sections=[])

    def tr(s: Optional[str]) -> Optional[str]:
        if s is None:
            return None
        if translator is None:
            return s
        key = sha1_text(f"{source_lang}->{target_lang}::{s}")
        if key in cache:
            return cache[key]
        ja = translator.translate_text(s, source=source_lang, target=target_lang)
        cache[key] = ja
        return ja

    out.title = tr(paper.title)

    for p in tqdm(paper.abstract, desc="Translating abstract"):
        if translator is None:
            out.abstract.append(p)
            continue
        key = sha1_text(f"{source_lang}->{target_lang}::{p}")
        if key in cache:
            out.abstract.append(cache[key])
        else:
            ja = translator.translate_text(p, source=source_lang, target=target_lang)
            cache[key] = ja
            out.abstract.append(ja)

    for sec in tqdm(paper.sections, desc="Translating sections"):
        sec_ja = Section(heading=tr(sec.heading), paragraphs=[])
        for p in sec.paragraphs:
            if translator is None:
                sec_ja.paragraphs.append(p)
                continue
            key = sha1_text(f"{source_lang}->{target_lang}::{p}")
            if key in cache:
                sec_ja.paragraphs.append(cache[key])
            else:
                ja = translator.translate_text(p, source=source_lang, target=target_lang)
                cache[key] = ja
                sec_ja.paragraphs.append(ja)
        out.sections.append(sec_ja)

    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf", type=str, help="Input PDF path")
    ap.add_argument("--out", type=str, default="translated.html", help="Output HTML path")

    ap.add_argument("--grobid-url", type=str, default=os.getenv("GROBID_URL", DEFAULT_GROBID_URL))
    ap.add_argument("--timeout", type=int, default=180)

    # Translation options
    ap.add_argument("--translate", choices=["libretranslate", "none"], default="libretranslate")
    ap.add_argument("--lt-url", type=str, default=os.getenv("LT_URL", DEFAULT_LT_URL), help="LibreTranslate base URL")
    ap.add_argument("--lt-api-key", type=str, default=os.getenv("LT_API_KEY", ""), help="LibreTranslate api_key (optional)")
    ap.add_argument("--source-lang", type=str, default="en")
    ap.add_argument("--target-lang", type=str, default="ja")

    ap.add_argument("--cache", type=str, default="cache_translations.json", help="Translation cache file")
    args = ap.parse_args()

    pdf_path = Path(args.pdf)
    out_path = Path(args.out)
    cache_path = Path(args.cache)

    print(f"[1/4] Calling GROBID: {args.grobid_url}")
    tei_xml = grobid_process(pdf_path, args.grobid_url, timeout=args.timeout)

    print("[2/4] Parsing TEI(XML)")
    paper_en = parse_tei(tei_xml)
    if not paper_en.sections and not paper_en.abstract and not paper_en.title:
        print("Failed to extract content. The PDF might be scanned-only or unsupported.", file=sys.stderr)
        sys.exit(2)

    cache = load_cache(cache_path)

    if args.translate == "none":
        translator = None
        print("[3/4] Translation: none (English structure only)")
    else:
        print(f"[3/4] Translation: LibreTranslate ({args.lt_url})")
        translator = LibreTranslateTranslator(
            base_url=args.lt_url,
            api_key=(args.lt_api_key or None),
            timeout=60,
            max_retries=5,
        )

    paper_ja = translate_paper_structure(
        paper_en,
        translator=translator,
        cache=cache,
        source_lang=args.source_lang,
        target_lang=args.target_lang,
    )
    save_cache(cache_path, cache)

    print("[4/4] Writing HTML")
    render_html(paper_en, paper_ja, out_path)

    print(f"Done: {out_path.resolve()}")
    print(f"Cache: {cache_path.resolve()}")


if __name__ == "__main__":
    main()