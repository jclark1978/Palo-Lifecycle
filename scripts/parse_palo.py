#!/usr/bin/env python3
"""Fetch Palo Alto Networks' End-of-Life pages and write clean lifecycle datasets.

Sources (static HTML tables):
  hardware  https://www.paloaltonetworks.com/services/support/end-of-life-announcements/hardware-end-of-life-dates
  software  https://www.paloaltonetworks.com/services/support/end-of-life-announcements/end-of-life-summary

Output (in --out-dir, default ./data):
  index.json                          entry point: what each dataset holds and where
  hardware/index.json                 families, files, model lookup, filed_elsewhere
  hardware/by-family/<Family>.json    one file per family (large ones split by model tier)
  software/index.json                 products, milestone names, aliases, files
  software/by-product/<Product>.json  every version of one product (PAN-OS & Panorama, GlobalProtect App, ...)
  <dataset>/all.json, all.csv         full dataset, for searching

Standard library only, so it runs anywhere Python 3.9+ is installed.

Usage:
  python scripts/parse_palo.py                         # fetch both pages
  python scripts/parse_palo.py --input-dir saved/      # parse hardware.html and software.html from a folder
  python scripts/parse_palo.py --changes changes.md    # also write a change summary
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import re
import shutil
import sys
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

BASE = "https://www.paloaltonetworks.com/services/support/end-of-life-announcements/"
SOURCES = {
    "hardware": BASE + "hardware-end-of-life-dates",
    "software": BASE + "end-of-life-summary",
}
RAW_BASE = "https://raw.githubusercontent.com/jclark1978/Palo-Lifecycle/main/data/"
USER_AGENT = "palo-lifecycle-parser/1.0 (+https://github.com/jclark1978/Palo-Lifecycle)"

# Guards: a source that parses to fewer records than this fails the run and nothing is written.
MIN_RECORDS = {"hardware": 25, "software": 300}
MIN_PANOS_VERSIONS = 20
REQUIRED_PRODUCTS = ["PAN-OS & Panorama", "GlobalProtect App", "Cortex XDR agent"]

# Files bigger than this get split into model tiers so an agent can read one in a single fetch.
SPLIT_THRESHOLD_CHARS = 40_000

HW_FIELDS = ["family", "item", "models", "part_numbers", "end_of_sale", "end_of_life",
             "last_supported_os", "lso_standard_support_end", "lso_extended_support_end",
             "replacement", "notes", "source_page"]
SW_FIELDS = ["section", "product", "version", "qualifier", "release", "end_of_engineering",
             "end_of_standard_support", "end_of_extended_support", "end_of_hotfixes", "end_of_support",
             "end_of_life", "status_text", "notes"]

# Shorthand an agent may see -> product name as stored.
SW_ALIASES = {
    "PAN-OS": "PAN-OS & Panorama",
    "PANOS": "PAN-OS & Panorama",
    "Panorama": "PAN-OS & Panorama",
    "GlobalProtect": "GlobalProtect App",
    "GP": "GlobalProtect App",
    "Cortex XDR": "Cortex XDR agent",
    "XDR agent": "Cortex XDR agent",
    "Traps": "Traps / ESM",
    "ESM": "Traps / ESM",
    "XSOAR": "Cortex XSOAR (on-prem)",
    "Cortex XSOAR": "Cortex XSOAR (on-prem)",
    "Demisto": "Cortex XSOAR (on-prem)",
    "Prisma SD-WAN": "Prisma SD-WAN (ION software)",
    "ION software": "Prisma SD-WAN (ION software)",
    "CloudGenix": "Prisma SD-WAN (ION software)",
    "Twistlock": "Prisma Cloud Compute Edition",
    "Cloud Services plugin": "Prisma Access Cloud Services Plugin",
    "Prisma Access plugin": "Prisma Access Cloud Services Plugin",
}

# Product names for sections whose rows are versions of one product.
SECTION_PRODUCT = {
    "Prisma Browser": "Prisma Browser",
    "Prisma Access Panorama Cloud Services Plugins": "Prisma Access Cloud Services Plugin",
    "PAN-OS & Panorama": "PAN-OS & Panorama",
    "GlobalProtect": "GlobalProtect App",
    "Cortex XSOAR": "Cortex XSOAR (on-prem)",
    "Prisma Cloud Compute Edition": "Prisma Cloud Compute Edition",
    "Prisma SD-WAN": "Prisma SD-WAN (ION software)",
}
# Sections that use hardware-style columns go to the hardware dataset under this family.
SECTION_HW_FAMILY = {
    "LightCyber Magna Virtual Appliances": "LightCyber",
    "VM-Series Models": "VM-Series (fixed models)",
}

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
MON_RE = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
DATE_PATTERNS = [
    (re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b"), "ymd"),
    (re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b"), "mdy_num"),
    (re.compile(MON_RE + r"\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", re.I), "mdy"),
    (re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+" + MON_RE + r",?\s+(\d{4})\b", re.I), "dmy"),
]
MARKER_RE = re.compile(r"(\*{1,3}|\^|\+)(?=\s|$|\)|,)")
NON_DATE_TEXT = {"latest", "tbd", "active - no eol", "n/a", "na", "-", "until hardware eol"}


# ---------------------------------------------------------------- dates

def find_dates(text: str | None) -> list[tuple[int, str]]:
    """All full dates in text as (position, YYYY-MM-DD), in order. Month-only dates are ignored."""
    if not text:
        return []
    found = []
    for rx, kind in DATE_PATTERNS:
        for m in rx.finditer(text):
            g = m.groups()
            try:
                if kind == "ymd":
                    y, mo, d = int(g[0]), int(g[1]), int(g[2])
                elif kind == "mdy_num":
                    mo, d, y = int(g[0]), int(g[1]), int(g[2])
                elif kind == "mdy":
                    mo, d, y = MONTHS[g[0][:3].lower()], int(g[1]), int(g[2])
                else:
                    d, mo, y = int(g[0]), MONTHS[g[1][:3].lower()], int(g[2])
                found.append((m.start(), dt.date(y, mo, d).isoformat()))
            except (ValueError, KeyError):
                continue
    return sorted(set(found))


def main_date(text: str | None) -> str | None:
    """The cell's date, ignoring parenthetical extras like '(Hotfixes end ...)'."""
    if not text:
        return None
    outside = re.sub(r"\([^)]*\)", " ", text)
    dates = find_dates(outside) or find_dates(text)
    return dates[0][1] if dates else None


def is_plain_date(text: str) -> bool:
    """True when the cell is just one date (plus '(EOL)' or a footnote marker)."""
    t = re.sub(r"\(EOL\)", "", text, flags=re.I)
    t = MARKER_RE.sub("", t).strip(" |")
    dates = find_dates(t)
    if len(dates) != 1:
        return t.lower() in NON_DATE_TEXT or t == ""
    rest = t
    for rx, _ in DATE_PATTERNS:
        rest = rx.sub("", rest)
    return rest.strip(" ,|.") == ""


def clean(text: str | None) -> str:
    text = re.sub(r"\s*\|\s*", " | ", text or "")
    text = re.sub(r"\s+", " ", text).strip(" |")
    return text


def markers_in(text: str) -> set[str]:
    return set(MARKER_RE.findall(text or ""))


def strip_markers(text: str) -> str:
    return clean(MARKER_RE.sub("", text or ""))


# ---------------------------------------------------------------- HTML -> blocks

class Blocks(HTMLParser):
    """Turns the page into an ordered list of blocks: ('nav', [names]), ('bold', text),
    ('text', text) and ('table', rows). Each row is a list of (text, colspan)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks: list = []
        self.skip = 0          # inside <script>/<style>
        self.table_depth = 0
        self.rows: list = []
        self.row = None
        self.cell = None
        self.bold = None
        self.text: list[str] = []
        self.nav: list[str] = []
        self.anchor = None

    def _flush_text(self):
        t = clean(" ".join(self.text))
        if t:
            self.blocks.append(("text", t))
        self.text = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style", "noscript"):
            self.skip += 1
            return
        if self.skip:
            return
        if tag == "table":
            if self.table_depth == 0:
                self._flush_text()
                self.rows = []
            self.table_depth += 1
        elif self.table_depth:
            if tag == "tr":
                self.row = []
            elif tag in ("td", "th") and self.row is not None:
                self.cell = {"parts": [], "colspan": int(a.get("colspan") or 1)}
            elif tag == "br" and self.cell is not None:
                self.cell["parts"].append(" | ")
            elif tag == "sup" and self.cell is not None:
                self.cell["parts"].append("")
        else:
            if tag in ("b", "strong", "h1", "h2", "h3", "h4"):
                self.bold = []
            elif tag == "a" and (a.get("href") or "").startswith("#"):
                self.anchor = []
            elif tag in ("p", "div", "li", "br", "hr"):
                self.text.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag == "table" and self.table_depth:
            self.table_depth -= 1
            if self.table_depth == 0:
                self.blocks.append(("table", self.rows))
        elif self.table_depth:
            if tag == "tr" and self.row is not None:
                self.rows.append(self.row)
                self.row = None
            elif tag in ("td", "th") and self.cell is not None:
                self.row.append((clean("".join(self.cell["parts"])), self.cell["colspan"]))
                self.cell = None
        else:
            if tag in ("b", "strong", "h1", "h2", "h3", "h4") and self.bold is not None:
                t = clean(" ".join(self.bold))
                if t:
                    self._flush_text()
                    self.blocks.append(("bold", t))
                self.bold = None
            elif tag == "a" and self.anchor is not None:
                t = clean(" ".join(self.anchor))
                if t and not any(b[0] == "table" for b in self.blocks):
                    self.nav.append(t)
                self.anchor = None

    def handle_data(self, data):
        if self.skip:
            return
        if self.cell is not None:
            self.cell["parts"].append(data)
        elif not self.table_depth:
            if self.anchor is not None:
                self.anchor.append(data)
            if self.bold is not None:
                self.bold.append(data)
            else:
                self.text.append(data)

    def close(self):
        super().close()
        self._flush_text()


def page_blocks(raw: str) -> tuple[list, list[str]]:
    p = Blocks()
    p.feed(raw)
    p.close()
    return p.blocks, p.nav


HEADER_WORDS = re.compile(r"(date|version|support|product|platform|resources|\bos\b|replacement|nutanix|launch)", re.I)
YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")


def row_kind(row: list) -> str:
    texts = [t for t, _ in row]
    nonempty = [t for t in texts if t]
    if not nonempty:
        return "blank"
    if len(row) == 1 or (len(nonempty) == 1 and row[0][1] > 1):
        return "title"
    if all(HEADER_WORDS.search(t) and not YEAR_RE.search(t) for t in nonempty):
        return "header"
    return "data"


def expand(row: list) -> list[str]:
    """Expand colspans so header positions line up with data cells."""
    out = []
    for text, span in row:
        out.append(text)
        out.extend([""] * (span - 1))
    return out


def column_map(headers: list[list[str]]) -> dict[int, tuple[str, str]]:
    """Header rows -> {column index: (field, Palo's label)}. Later header rows refine earlier ones."""
    cols: dict[int, tuple[str, str]] = {}
    for h in headers:
        for i, label in enumerate(h):
            if not label:
                continue
            lab = strip_markers(label).replace(" | ", " ")
            low = lab.lower()
            if i == 0:
                field = "key"
            elif "end-of-engineering" in low:
                field = "end_of_engineering"
            elif "end-of-support" in low:
                field = "end_of_support"
            elif "standard support" in low:
                field, lab = "end_of_standard_support", "End of Standard Support"
            elif "extended support" in low:
                field, lab = "end_of_extended_support", "End of Extended Support"
            elif "end-of-life" in low or "end of life" in low:
                field = "end_of_life"
            elif "end-of-sale" in low:
                field = "end_of_sale"
            elif "release date" in low or "launch date" in low:
                field = "release"
            elif "last supported os" in low:
                field = "last_supported_os"
            elif "replacement" in low:
                field = "replacement"
            else:
                continue
            cols[i] = (field, lab)
    return cols


def footnotes(text: str) -> dict[str, str]:
    """'* foo ** bar ^ baz' -> {'*': 'foo', '**': 'bar', '^': 'baz'}"""
    text = re.split(r"Recommended Resources", text)[0]
    parts = re.split(r"(?:(?<=\s)|^)(\*{1,3}|\^|\+)\s*(?=[A-Z0-9\"“])", text)
    out = {}
    for i in range(1, len(parts) - 1, 2):
        note = clean(parts[i + 1])
        if note:
            out[parts[i]] = note
    return out


# ---------------------------------------------------------------- hardware rows

PART_RE = re.compile(r"\bPAN-[A-Z0-9][A-Z0-9.]*(?:-[A-Z0-9.]+)*", re.I)
MODEL_RE = re.compile(
    r"\b(?:(?:PA|M|WF|GP|VM|D|P)-\d[0-9A-Z]*(?:-[0-9A-Z]+)*|K2-Series|ION \d{4}(?:-[0-9A-Z]+)*)",
)


def natural_family(token: str) -> str:
    """The family a model or part number's name points to."""
    t = token.upper()
    if t.startswith("PAN-PA-") or t.startswith("PA-") or t.startswith("K2"):
        return "PA-Series"
    if t.startswith("PAN-"):
        return "Accessories"
    if t.startswith("M-"):
        return "Panorama M-Series"
    if t.startswith("WF-"):
        return "WildFire"
    if t.startswith("GP-"):
        return "GlobalProtect"
    if t.startswith("ION"):
        return "Prisma SD-WAN ION"
    if t.startswith("VM-"):
        return "VM-Series (fixed models)"
    if t.startswith(("D-", "P-")):
        return "LightCyber"
    return "Other"


def hw_family(item: str, section_family: str | None) -> str:
    if section_family:
        return section_family
    low = item.lower()
    if low.startswith("lightcyber"):
        return "LightCyber"
    if low.startswith("ion"):
        return "Prisma SD-WAN ION"
    if re.match(r"m-\d", low):
        return "Panorama M-Series"
    if low.startswith("wf-"):
        return "WildFire"
    if low.startswith("gp-"):
        return "GlobalProtect"
    if low.startswith("pan-") and not low.startswith("pan-pa-"):
        return "Accessories"
    return "PA-Series"


def parse_lso(cell: str, hw_eol: str | None, notes: list[str], fn: dict) -> tuple:
    """Last Supported OS cell -> (os, standard support end, extended support end)."""
    for mk in markers_in(cell):
        if mk in fn and mk != "^":
            notes.append(f"{mk} {fn[mk]}")
    note = re.search(r"Note:\s*(.+)$", cell)
    if note:
        notes.append("Note: " + strip_markers(note.group(1)))
        cell = cell[: note.start()]
    if "Standard Support" not in cell:
        txt = strip_markers(re.sub(r"\(EOL\)", "", cell, flags=re.I)).replace(" | ", "; ").strip("; ")
        return (None if txt.upper() in ("TBD", "") else txt), None, None
    os_part, rest = cell.split("Standard Support", 1)
    os_name = strip_markers(os_part).strip(" |")
    std_part, _, ext_part = rest.partition("Extended Support")
    std = main_date(std_part)
    ext = main_date(ext_part)
    if ext is None and "until hardware eol" in ext_part.lower():
        ext = hw_eol
    return os_name or None, std, ext


def hw_record(cells: dict, section_family: str | None, fn: dict, source_page: str) -> dict:
    product = cells.get("key", "")
    lines = [l.strip(" ,") for l in product.split(" | ") if l.strip(" ,")]
    first = lines[0] if lines else product
    if re.search(r"series|and|lightcyber", first, re.I) or len(lines) == 1:
        item = clean(re.sub(r"\(.*$", "", first)) or first
    else:
        item = ", ".join(lines)
    full = " ".join(lines)
    parts = sorted({p.rstrip(".,").upper() for p in PART_RE.findall(full)})
    model_src = re.sub(r"\bPAN-PA-", "PA-", full)
    models = sorted({m for m in MODEL_RE.findall(model_src) if not m.upper().startswith("PAN-")})
    notes: list[str] = []
    eol = main_date(cells.get("end_of_life"))
    eos = main_date(cells.get("end_of_sale"))
    for col in ("end_of_sale", "end_of_life"):
        raw = cells.get(col, "")
        if raw and not is_plain_date(raw):
            notes.append(f"{col} as published: {raw}")
    lso, std, ext = parse_lso(cells.get("last_supported_os", ""), eol, notes, fn)
    repl = clean(cells.get("replacement", "")).replace(" | ", ", ").replace(",,", ",").strip(", ")
    return {
        "family": hw_family(item, section_family),
        "item": item,
        "models": models,
        "part_numbers": parts,
        "end_of_sale": eos,
        "end_of_life": eol,
        "last_supported_os": lso,
        "lso_standard_support_end": std,
        "lso_extended_support_end": ext,
        "replacement": repl or None,
        "notes": notes,
        "source_page": source_page,
    }


# ---------------------------------------------------------------- software rows

VERSION_RE = re.compile(r"^(\d[0-9A-Za-z.]*(?:-[A-Za-z]+)?)\s*(.*)$")


def sw_record(section: str, sub: str | None, cells: dict, fn: dict, labels: dict) -> dict:
    key = strip_markers(cells.get("key", ""))
    notes: list[str] = []
    for mk in set().union(*(markers_in(v) for v in cells.values())) if cells else set():
        if mk in fn:
            notes.append(f"{mk} {fn[mk]}")
    product, version, qualifier = SECTION_PRODUCT.get(section, section), None, None

    m = VERSION_RE.match(key)
    if section == "Panorama Plugins":
        product = "Panorama Plugin: " + sub
    if section.startswith("Threat Management"):
        product, version = "QRadar SaaS products (acquired from IBM)", key
    elif m and section not in ("Evident.io", "BRIGHTCLOUD Subscription"):
        version, rest = m.group(1), m.group(2).strip()
        qual = clean(re.sub(r"[()]", " ", rest))
        if section.startswith("Traps"):
            if re.search(r"cortex xdr agent", qual, re.I):
                product = "Cortex XDR agent"
                qual = clean(re.sub(r"cortex xdr agent", "", qual, flags=re.I))
            else:
                product = "Traps / ESM"
        qualifier = qual.replace("incl.hotfixes", "incl. hotfixes") or None
    elif section in ("Evident.io", "BRIGHTCLOUD Subscription"):
        product = key

    rec = {f: None for f in SW_FIELDS}
    rec.update({"section": section, "product": product, "version": version, "qualifier": qualifier})
    for field, raw in cells.items():
        if field == "key" or field not in SW_FIELDS:
            continue
        if field == "end_of_life" and "on-prem" in raw.lower():
            m2 = re.search(r"on-prem.*", raw, re.I)
            rec[field] = main_date(m2.group(0))
        elif field in ("end_of_engineering", "end_of_life") and len(find_dates(raw)) > 1 and " | " in raw:
            rec[field] = min(d for _, d in find_dates(raw))   # per-platform dates: keep the earliest
        else:
            rec[field] = main_date(raw)
        hot = re.search(r"Hotfixes end ([^)]+)", raw)
        if hot:
            rec["end_of_hotfixes"] = main_date(hot.group(1))
        stripped = strip_markers(raw).strip()
        if rec[field] is None and stripped and stripped.lower() not in ("",):
            if stripped.lower() in NON_DATE_TEXT or not find_dates(stripped):
                if field == "end_of_life" or field == "end_of_standard_support":
                    rec["status_text"] = stripped
                else:
                    notes.append(f"{labels.get(field, field)} as published: {stripped}")
        elif raw and not is_plain_date(raw):
            notes.append(f"{labels.get(field, field)} as published: {stripped}")
    rec["notes"] = notes
    return rec


# ---------------------------------------------------------------- page parsing

def parse_page(raw: str, page: str) -> tuple[list[dict], list[dict], dict, dict]:
    """Returns (hardware rows, software rows, product notes, product milestone labels)."""
    blocks, nav = page_blocks(raw)
    nav_names = [n for n in nav if n and n not in ("Close search modal",)]
    hw, sw = [], []
    product_notes: dict[str, list[str]] = {}
    product_labels: dict[str, dict] = {}
    section = "Hardware End-of-Life Dates" if page == "hardware" else None
    sub = None

    def match_section(title: str) -> str | None:
        t = title.replace("™", "").strip()
        for n in nav_names:
            n2 = n.replace("™", "").strip()
            if t.lower().startswith(n2.lower()):
                return n2
        return None

    pending: list[tuple[int, list]] = []   # (block index, table) waiting for footnotes
    for bi, (kind, val) in enumerate(blocks):
        if kind == "bold" and page == "software":
            sec = match_section(val)
            if sec:
                section, sub = sec, None
            elif section == "Panorama Plugins":
                sub = re.sub(r"\s+Plugin$", "", val)
            continue
        if kind != "table":
            continue

        # footnotes: text blocks after this table until the next table
        tail = []
        for k2, v2 in blocks[bi + 1:]:
            if k2 == "table":
                break
            if k2 in ("text", "bold"):
                tail.append(v2)
        fn = footnotes(" ".join(tail))

        headers, cols = [], {}
        table_notes = []
        for row in val:
            rk = row_kind(row)
            if rk == "blank":
                continue
            if rk == "title":
                title = next(t for t, _ in row if t)
                if page == "software":
                    sec = match_section(title.split(" | ")[0])
                    if sec:
                        section, sub = sec, None
                        extra = clean(title.split(" | ", 1)[1]) if " | " in title else ""
                        if extra:
                            table_notes.append(extra)
                continue
            if rk == "header":
                headers.append(expand(row))
                cols = column_map(headers)
                if section == "Panorama Plugins":
                    h0 = strip_markers(headers[-1][0])
                    if h0 and h0.lower() != "version":
                        sub = re.sub(r"\s+Version$", "", h0)
                continue
            if not cols:
                continue
            cells_list = expand(row)
            cells = {}
            for i, (field, _) in cols.items():
                if i < len(cells_list):
                    cells[field] = cells_list[i]
            if not cells.get("key"):
                continue
            labels = {f: lab for f, lab in cols.values()}
            if page == "hardware" or section in SECTION_HW_FAMILY:
                hw.append(hw_record(cells, SECTION_HW_FAMILY.get(section), fn,
                                    "Hardware End-of-Life Dates" if page == "hardware" else "End-of-Life Summary"))
            else:
                rec = sw_record(section, sub, cells, fn, labels)
                sw.append(rec)
                lab = product_labels.setdefault(rec["product"], {})
                for f, l in labels.items():
                    if f != "key":
                        lab[f] = l
                if table_notes:
                    product_notes.setdefault(rec["product"], [])
                    for n in table_notes:
                        if n not in product_notes[rec["product"]]:
                            product_notes[rec["product"]].append(n)
        # header-level footnotes ('+' on Extended Support, '^' on Last Supported OS) apply to the whole table
        header_marks = set().union(*(markers_in(" ".join(h)) for h in headers)) if headers else set()
        prod = None
        if page == "software" and sw and section not in SECTION_HW_FAMILY:
            prod = sw[-1]["product"]
        for mk in header_marks:
            if mk in fn:
                product_notes.setdefault(prod or "_hardware", []).append(f"{mk} {fn[mk]}")
        # '^' on a PAN-OS date cell: date-level footnote already attached to the row
    return hw, sw, product_notes, product_labels


def version_key(v: str | None) -> tuple:
    return tuple(int(x) if x.isdigit() else -1 for x in re.split(r"[.\-x ]+", v or "0") if x != "")


def completeness(r: dict) -> int:
    return sum(1 for v in r.values() if v not in (None, [], ""))


def dedupe(rows: list[dict], key_fields: list[str], log: list[str], dataset: str) -> list[dict]:
    """Same item listed twice: keep the most complete record, then the one with the later dates."""
    out: dict[tuple, dict] = {}
    order = []
    for r in rows:
        k = tuple(str(r.get(f)) for f in key_fields)
        prev = out.get(k)
        if prev is None:
            out[k] = r
            order.append(k)
            continue
        date_fields = [f for f in r if f.startswith("end_of") or f == "release"]
        newer = max((r.get(f) or "") for f in date_fields) > max((prev.get(f) or "") for f in date_fields)
        keep = r if (completeness(r), newer) > (completeness(prev), False) else prev
        log.append(f"{dataset}: merged duplicate {' / '.join(x for x in k if x != 'None')}, kept "
                   f"{'later' if keep is r else 'earlier'} listing")
        out[k] = keep
    return [out[k] for k in order]


# ---------------------------------------------------------------- writing

def slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-") or "Other"


def dump(path: Path, payload) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=1, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8")
    return len(text)


def csv_value(v):
    if v is None:
        return ""
    if isinstance(v, list):
        return "; ".join(v)
    return v


def write_all(ds_dir: Path, fields: list[str], meta: dict, rows: list[dict]) -> None:
    dump(ds_dir / "all.json", {"meta": {**meta, "record_count": len(rows)}, "records": rows})
    with (ds_dir / "all.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow({k: csv_value(r.get(k)) for k in fields})


def pa_tier(rec: dict) -> str:
    """PA-3220 -> 'PA-3000 range', PA-440 -> 'PA-100 to PA-999 range'."""
    for m in rec["models"] + [rec["item"]]:
        g = re.match(r"PA-(\d+)", m)
        if g:
            n = g.group(1)
            return f"PA-{n[0]}000 range" if len(n) >= 4 else "PA-100 to PA-999 range"
    return "other"


def write_hardware(ds_dir: Path, meta: dict, rows: list[dict], notes: list[str]) -> dict:
    by_fam: dict[str, list[dict]] = {}
    for r in rows:
        by_fam.setdefault(r["family"], []).append(r)
    families, file_of = {}, {}
    for fam, recs in sorted(by_fam.items()):
        base = {"family": fam, "source": meta["source"]}
        if len(json.dumps({**base, "records": recs}, indent=1, ensure_ascii=False)) <= SPLIT_THRESHOLD_CHARS:
            path = f"hardware/by-family/{slug(fam)}.json"
            dump(ds_dir.parent / path, {**base, "records": recs})
            families[fam] = {"count": len(recs), "files": {"all": path}}
            for r in recs:
                file_of[id(r)] = path
            continue
        tiers: dict[str, list[dict]] = {}
        for r in recs:
            tiers.setdefault(pa_tier(r), []).append(r)
        files = {}
        for t in sorted(tiers):
            path = f"hardware/by-family/{slug(fam)}/{slug(t)}.json"
            dump(ds_dir.parent / path, {**base, "tier": t, "records": tiers[t]})
            files[t] = path
            for r in tiers[t]:
                file_of[id(r)] = path
        families[fam] = {"count": len(recs), "files": files}

    lookup: dict[str, list[dict]] = {}
    filed_elsewhere: dict[str, str] = {}
    for r in rows:
        for tok in r["models"] + r["part_numbers"]:
            entry = {"family": r["family"], "item": r["item"], "file": file_of[id(r)]}
            if entry not in lookup.setdefault(tok, []):
                lookup[tok].append(entry)
            if natural_family(tok) != r["family"]:
                filed_elsewhere[tok] = file_of[id(r)]
    return {
        "how_to_use": (
            "Look the model or part number up in 'lookup' (PA-3220, PAN-PA-440, M-200, ION 3000): it gives the "
            "family, the item as Palo Alto lists it, and the one file to read. Several entries for one name "
            "(M-100 is both a Panorama appliance and a LightCyber appliance) means ask which one. 'filed_elsewhere' "
            "lists names filed under a family their prefix doesn't suggest (power supplies and drives inside a "
            "PA-Series row). Palo Alto groups models in one row ('PA-3200 Series (PA-3220, PA-3250, PA-3260)'); "
            "every model in the row shares its dates. last_supported_os is the final PAN-OS (or ION, GlobalProtect "
            "MSM, Magna) release for the hardware; it stays supported until the hardware End-of-Life date. If not "
            "found, search hardware/all.csv. Paths are relative to " + RAW_BASE
        ),
        "source": meta["source"],
        "data_updated": meta["data_updated"],
        "record_count": len(rows),
        "milestones": {"end_of_sale": "End-of-Sale Date", "end_of_life": "End-of-Life Date",
                       "lso_standard_support_end": "Last Supported OS: Standard Support end",
                       "lso_extended_support_end": "Last Supported OS: Extended Support end"},
        "notes": notes,
        "families": families,
        "filed_elsewhere": dict(sorted(filed_elsewhere.items())),
        "lookup": dict(sorted(lookup.items())),
    }


def write_software(ds_dir: Path, meta: dict, rows: list[dict], pnotes: dict, plabels: dict) -> dict:
    by_prod: dict[str, list[dict]] = {}
    for r in rows:
        by_prod.setdefault(r["product"], []).append(r)
    products = {}
    for prod, recs in sorted(by_prod.items(), key=lambda kv: kv[0].lower()):
        path = f"software/by-product/{slug(prod)}.json"
        payload = {"product": prod, "section": recs[0]["section"], "source": meta["source"],
                   "milestones": plabels.get(prod, {}), "notes": pnotes.get(prod, []), "records": recs}
        size = dump(ds_dir.parent / path, payload)
        if size > SPLIT_THRESHOLD_CHARS:
            # Too big for one fetch: pack whole major versions (newest first) into files under the threshold.
            (ds_dir.parent / path).unlink()
            majors: dict[str, list[dict]] = {}
            for r in recs:
                majors.setdefault((r["version"] or "other").split(".")[0], []).append(r)
            ordered = sorted(majors.items(), key=lambda kv: version_key(kv[0]), reverse=True)
            budget = SPLIT_THRESHOLD_CHARS * 3 // 4
            groups, cur = [], []
            for mj, part in ordered:
                trial = cur + [(mj, part)]
                body = [r for _, p2 in trial for r in p2]
                if cur and len(json.dumps({**payload, "records": body}, indent=1, ensure_ascii=False)) > budget:
                    groups.append(cur)
                    cur = [(mj, part)]
                else:
                    cur = trial
            if cur:
                groups.append(cur)
            files = {}
            for g in groups:
                hi, lo = g[0][0], g[-1][0]
                label = hi if hi == lo else f"{lo}-{hi}"
                p = f"software/by-product/{slug(prod)}/{slug(label)}.json"
                dump(ds_dir.parent / p, {**payload, "major_versions": label,
                                         "records": [r for _, p2 in g for r in p2]})
                files[label] = p
            entry = {"files": files, "split_note": "Split by major version: pick the file whose range "
                                                   "holds the version's first number."}
        else:
            entry = {"file": path}
        versions = [r["version"] for r in recs if r["version"] and r["version"][0].isdigit()]
        products[prod] = {
            "section": recs[0]["section"],
            "count": len(recs),
            "latest_version_listed": max(versions, key=version_key) if versions else None,
            "milestones": plabels.get(prod, {}),
            **entry,
        }
    return {
        "how_to_use": (
            "Find the product (use 'aliases' for shorthand: PAN-OS and Panorama share 'PAN-OS & Panorama'), read "
            "its file, then match the version. Granularity follows Palo Alto's page: PAN-OS, GlobalProtect, Cortex "
            "XDR agent, XSOAR and Prisma SD-WAN are per major.minor (PAN-OS 10.2.x follows 10.2); Panorama plugins "
            "are per x.y.z; Prisma Browser is per build. 'milestones' gives Palo Alto's own name for each date "
            "field. 'qualifier' separates variants (CE, 'VM-Series only', 'Panorama only', 'support 10.1'). "
            "status_text holds Palo Alto's non-date text ('Latest', 'Active - No EoL'). If not found, search "
            "software/all.csv. Paths are relative to " + RAW_BASE
        ),
        "source": meta["source"],
        "data_updated": meta["data_updated"],
        "record_count": len(rows),
        "aliases": SW_ALIASES,
        "products": products,
    }


# ---------------------------------------------------------------- change summary

def rec_key(name: str, r: dict) -> str:
    if name == "hardware":
        return f"{r['family']}: {r['item']}"
    return " ".join(x for x in (r["product"], r["version"], r["qualifier"] and f"({r['qualifier']})") if x)


def diff_summary(name: str, old_rows: list[dict], new_rows: list[dict], merges: list[str]) -> str:
    old = {rec_key(name, r): r for r in old_rows}
    new = {rec_key(name, r): r for r in new_rows}
    added = [k for k in new if k not in old]
    removed = [k for k in old if k not in new]
    changed = []
    for k in new:
        if k in old and old[k] != new[k]:
            diffs = [f for f in new[k] if old[k].get(f) != new[k].get(f)]
            changed.append((k, diffs, old[k], new[k]))
    if not (added or removed or changed or merges):
        return ""
    lines = [f"### {name.title()}: {len(added)} new, {len(changed)} changed, {len(removed)} removed", ""]
    if added:
        lines += ["New:"] + [f"- {k}" for k in added] + [""]
    if changed:
        lines += ["Changed:"] + [
            f"- {k}: " + "; ".join(f"{f} {o.get(f)} -> {n.get(f)}" for f in diffs
                                   if f != "notes") + (" (notes changed)" if "notes" in diffs else "")
            for k, diffs, o, n in changed] + [""]
    if removed:
        lines += ["Removed from page:"] + [f"- {k}" for k in removed] + [""]
    if merges:
        lines += ["Duplicates merged:"] + [f"- {m}" for m in merges] + [""]
    return "\n".join(lines)


# ---------------------------------------------------------------- main

def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read().decode("utf-8", errors="replace")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input-dir", help="folder holding hardware.html and software.html")
    ap.add_argument("--out-dir", default="data")
    ap.add_argument("--changes", help="write a markdown summary of changes vs. the existing data to this path")
    ap.add_argument("--today", help=argparse.SUPPRESS)   # testing: override today's date
    args = ap.parse_args()

    pages = {}
    for name, url in SOURCES.items():
        pages[name] = (Path(args.input_dir) / f"{name}.html").read_text(encoding="utf-8") \
            if args.input_dir else fetch(url)

    hw1, sw1, n1, _ = parse_page(pages["hardware"], "hardware")
    hw2, sw2, n2, labels = parse_page(pages["software"], "software")
    merges: list[str] = []
    hw_rows = dedupe(hw1 + hw2, ["family", "item"], merges, "hardware")
    sw_rows = dedupe(sw2 + sw1, ["product", "version", "qualifier"], merges, "software")
    hw_rows.sort(key=lambda r: (r["family"].lower(), r["item"].lower()))
    sw_rows.sort(key=lambda r: (r["product"].lower(), tuple(-x for x in version_key(r["version"])),
                                r["qualifier"] or "", r["version"] or ""))
    for m in merges:
        print("MERGE", m, file=sys.stderr)

    counts = {"hardware": len(hw_rows), "software": len(sw_rows)}
    for name, n in counts.items():
        if n < MIN_RECORDS[name]:
            print(f"ERROR {name}: only {n} records (expected >= {MIN_RECORDS[name]}). Nothing written.", file=sys.stderr)
            return 1
    panos = [r for r in sw_rows if r["product"] == "PAN-OS & Panorama"]
    if len(panos) < MIN_PANOS_VERSIONS:
        print(f"ERROR software: only {len(panos)} PAN-OS versions (expected >= {MIN_PANOS_VERSIONS}). Nothing written.",
              file=sys.stderr)
        return 1
    missing = [p for p in REQUIRED_PRODUCTS if not any(r["product"] == p for r in sw_rows)]
    if missing:
        print(f"ERROR software: products missing: {missing}. Nothing written.", file=sys.stderr)
        return 1

    out_dir = Path(args.out_dir)
    today = args.today or dt.date.today().isoformat()
    datasets = {
        "hardware": (HW_FIELDS, hw_rows),
        "software": (SW_FIELDS, sw_rows),
    }
    hw_notes = n1.get("_hardware", [])
    changes, top = [], {}
    for name, (fields, rows) in datasets.items():
        ds_dir = out_dir / name
        old_file = ds_dir / "all.json"
        old = json.loads(old_file.read_text(encoding="utf-8")) if old_file.exists() else None
        old_rows = old["records"] if old else []
        unchanged = old is not None and old_rows == rows
        data_updated = old["meta"]["data_updated"] if unchanged else today
        meta = {"source": SOURCES[name], "data_updated": data_updated}
        ds_merges = [m for m in merges if m.startswith(name)]
        if ds_dir.exists():
            shutil.rmtree(ds_dir)   # files can appear or disappear; rebuild each run
        ds_dir.mkdir(parents=True)
        write_all(ds_dir, fields, meta, rows)
        if name == "hardware":
            index = write_hardware(ds_dir, meta, rows, hw_notes)
        else:
            index = write_software(ds_dir, meta, rows, n2, labels)
        dump(ds_dir / "index.json", index)
        top[name] = {"index": f"{name}/index.json", "record_count": len(rows),
                     "data_updated": data_updated, "source": SOURCES[name]}
        summary = diff_summary(name, old_rows, rows, ds_merges) if old else \
            f"### {name.title()}: initial load, {len(rows)} records\n"
        if summary:
            changes.append(summary)
        print(f"{name}: {len(rows)} records")

    dump(out_dir / "index.json", {
        "how_to_use": (
            "Pick the dataset, read its index.json, then read only the file it points to. "
            "hardware = appliances, chassis cards, drives, optics and fixed-license VM-Series models "
            "(End-of-Sale Date, End-of-Life Date, Last Supported OS). software = PAN-OS & Panorama, plugins, "
            "GlobalProtect, Cortex XDR agent, XSOAR, Prisma SD-WAN, Prisma Browser and others, by version "
            "(Release Date, End-of-Life or Standard/Extended Support). data_updated is the date the data last "
            "changed. Paths are relative to " + RAW_BASE
        ),
        "data_updated": max(v["data_updated"] for v in top.values()),
        "datasets": top,
    })
    if args.changes:
        Path(args.changes).write_text("\n".join(changes), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
