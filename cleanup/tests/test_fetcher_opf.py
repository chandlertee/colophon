"""Tests for `fetcher.parse_opf` — especially the richer fields (series,
tags, language, description) that the one-click ISBN apply now writes.

These are pure-function tests over OPF XML strings; no network, no Calibre.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from cleanup.lib import fetcher  # noqa: E402


# A realistic OPF of the shape `fetch-ebook-metadata --opf` emits: namespaced
# Dublin Core plus Calibre <meta> series hints.
FULL_OPF = """<?xml version='1.0' encoding='utf-8'?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"
            xmlns:opf="http://www.idpf.org/2007/opf">
    <dc:title>Foundation and Empire</dc:title>
    <dc:creator opf:role="aut">Isaac Asimov</dc:creator>
    <dc:identifier opf:scheme="ISBN">9780553293371</dc:identifier>
    <dc:date>1952-01-01</dc:date>
    <dc:publisher>Gnome Press</dc:publisher>
    <dc:language>eng</dc:language>
    <dc:description>The second book of the Foundation trilogy.</dc:description>
    <dc:subject>Science Fiction</dc:subject>
    <dc:subject>Space Opera</dc:subject>
    <meta name="calibre:series" content="Foundation"/>
    <meta name="calibre:series_index" content="2"/>
  </metadata>
</package>
"""


def test_parse_opf_extracts_core_fields():
    r = fetcher.parse_opf(FULL_OPF)
    assert r["title"] == "Foundation and Empire"
    assert r["authors"] == ["Isaac Asimov"]
    assert r["isbn"] == "9780553293371"
    assert r["publisher"] == "Gnome Press"
    assert r["pubdate"] == "1952-01-01"


def test_parse_opf_extracts_language():
    assert fetcher.parse_opf(FULL_OPF)["language"] == "eng"


def test_parse_opf_extracts_description():
    assert fetcher.parse_opf(FULL_OPF)["description"].startswith("The second book")


def test_parse_opf_extracts_subject_tags():
    assert fetcher.parse_opf(FULL_OPF)["tags"] == ["Science Fiction", "Space Opera"]


def test_parse_opf_extracts_series_and_index():
    r = fetcher.parse_opf(FULL_OPF)
    assert r["series"] == "Foundation"
    assert r["series_index"] == 2.0


def test_parse_opf_missing_rich_fields_are_neutral():
    """An OPF with only title/author leaves the new fields empty, not crashing."""
    minimal = """<?xml version='1.0'?>
    <package xmlns="http://www.idpf.org/2007/opf">
      <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
        <dc:title>Bare</dc:title>
        <dc:creator>Nobody</dc:creator>
      </metadata>
    </package>"""
    r = fetcher.parse_opf(minimal)
    assert r["title"] == "Bare"
    assert r["language"] is None
    assert r["series"] is None
    assert r["series_index"] is None
    assert r["tags"] == []
    assert r["description"] is None


def test_parse_opf_bad_series_index_does_not_crash():
    opf = """<?xml version='1.0'?>
    <package xmlns="http://www.idpf.org/2007/opf">
      <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
        <dc:title>T</dc:title>
        <meta name="calibre:series" content="S"/>
        <meta name="calibre:series_index" content="not-a-number"/>
      </metadata>
    </package>"""
    r = fetcher.parse_opf(opf)
    assert r["series"] == "S"
    assert r["series_index"] is None
