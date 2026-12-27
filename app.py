#!/usr/bin/env python3
"""Shoebox — a personal receipt-reconciliation agent for Fly.io Sprites.

Runs anywhere Python 3.10+ runs (stdlib only). On a Sprite it discovers the
Box connector through the Sprites gateway (no API key ever touches the
machine), reads receipt/invoice exports from a Box folder, reconciles them,
and writes the report back to Box. Off-Sprite it runs the same pipeline on
local sample data so the demo works with zero setup.
"""
from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import os
import re
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SAMPLE_DIR = ROOT / "sample-data"
PORT = int(os.environ.get("PORT", "8080"))

# Sprites 2 gateway is sprite.internal; Sprites 1 used api.sprites.dev.
GATEWAY_LIST_URLS = [
    os.environ.get("SPRITES_GATEWAY_LIST", ""),
    "http://sprite.internal/v1/gateway/list",
    "https://api.sprites.dev/v1/gateway/list",
]

AMOUNT_KEYS = ("amount", "total", "price", "cost", "value", "sum", "charge")
DATE_KEYS = ("date", "day", "purchased", "transaction_date", "created")
VENDOR_KEYS = ("vendor", "merchant", "store", "seller", "payee", "name", "description")
CATEGORY_KEYS = ("category", "type", "tag", "account")


@dataclass
class Receipt:
    when: str
    vendor: str
    category: str
    amount: Decimal
    source: str

    @property
    def fingerprint(self) -> str:
        raw = f"{self.when}|{self.vendor.lower()}|{self.amount}"
        return hashlib.sha256(raw.encode()).hexdigest()[:12]


@dataclass
class Report:
    receipts: list[Receipt] = field(default_factory=list)
    duplicates: list[Receipt] = field(default_factory=list)
    unparsed_rows: int = 0

    @property
    def total(self) -> Decimal:
        return sum((r.amount for r in self.receipts), Decimal("0"))

    def by(self, attr: str) -> dict[str, Decimal]:
        out: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        for r in self.receipts:
            out[getattr(r, attr)] += r.amount
        return dict(sorted(out.items(), key=lambda kv: kv[1], reverse=True))

    def anomalies(self) -> list[str]:
        notes: list[str] = []
        if self.duplicates:
            notes.append(
                f"{len(self.duplicates)} duplicate receipt(s) excluded "
                f"({sum((r.amount for r in self.duplicates), Decimal('0'))} kept out of the total)."
            )
        amounts = sorted(r.amount for r in self.receipts)
        if len(amounts) >= 5:
            median = amounts[len(amounts) // 2]
            for r in self.receipts:
                if median > 0 and r.amount >= median * 8:
                    notes.append(
                        f"Outlier: {r.vendor} {r.amount} on {r.when} is "
                        f"{(r.amount / median):.0f}x the median receipt."
                    )
        if self.unparsed_rows:
            notes.append(f"{self.unparsed_rows} row(s) had no readable amount and were skipped.")
        return notes or ["No duplicates, outliers, or unreadable rows found."]


def parse_amount(raw: str) -> Decimal | None:
    cleaned = re.sub(r"[^0-9.\-]", "", raw or "")
    if not cleaned or cleaned in {"-", ".", "-."}:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def pick(row: dict, keys: tuple[str, ...]) -> str:
    lowered = {str(k).strip().lower(): (v or "") for k, v in row.items()}
    for key in keys:
        if lowered.get(key, "").strip():
            return lowered[key].strip()
    return ""


def parse_csv_text(text: str, source: str) -> tuple[list[Receipt], int]:
    receipts, skipped = [], 0
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return receipts, skipped
    for row in reader:
        amount = parse_amount(pick(row, AMOUNT_KEYS))
        if amount is None:
            skipped += 1
            continue
        receipts.append(
            Receipt(
                when=pick(row, DATE_KEYS) or "unknown-date",
                vendor=pick(row, VENDOR_KEYS) or "Unknown vendor",
                category=pick(row, CATEGORY_KEYS) or "uncategorized",
                amount=amount,
                source=source,
            )
        )
    return receipts, skipped


def reconcile(batches: list[tuple[list[Receipt], int]]) -> Report:
    report = Report()
    seen: set[str] = set()
    for receipts, skipped in batches:
        report.unparsed_rows += skipped
        for r in receipts:
            if r.fingerprint in seen:
                report.duplicates.append(r)
            else:
                seen.add(r.fingerprint)
                report.receipts.append(r)
    report.receipts.sort(key=lambda r: (r.when, r.vendor))
    return report


# ---------------------------------------------------------------- connectors

def discover_connectors(timeout: float = 1.0) -> dict:
    """Ask the Sprites gateway which connectors this Sprite may use.

    Returns {"gateway": url-or-None, "connectors": [...]}. Never sends an
    Authorization header: the gateway identifies the calling Sprite itself.
    """
    for url in GATEWAY_LIST_URLS:
        if not url:
            continue
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8", "replace"))
            items = payload if isinstance(payload, list) else payload.get("connectors", [])
            return {"gateway": url, "connectors": items}
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            continue
    return {"gateway": None, "connectors": []}


def box_gateway_base(connectors: list) -> str | None:
    for c in connectors:
        if not isinstance(c, dict):
            continue
        name = str(c.get("provider") or c.get("name") or "").lower()
        if "box" in name:
            return c.get("gateway_base_url") or c.get("gateway_url") or c.get("base_url")
    return None


def box_list_csvs(base: str, folder_id: str = "0", timeout: float = 10.0) -> list[dict]:
    url = f"{base.rstrip('/')}/2.0/folders/{folder_id}/items?fields=id,name,type&limit=100"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    return [
        e for e in payload.get("entries", [])
        if e.get("type") == "file" and str(e.get("name", "")).lower().endswith((".csv", ".tsv"))
    ]


def box_download(base: str, file_id: str, timeout: float = 15.0) -> str:
    url = f"{base.rstrip('/')}/2.0/files/{file_id}/content"
    with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def box_upload(base: str, filename: str, content: bytes, folder_id: str = "0",
               timeout: float = 20.0) -> dict:
    boundary = "shoebox-" + hashlib.sha256(content).hexdigest()[:16]
    attributes = json.dumps({"name": filename, "parent": {"id": folder_id}})
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"attributes\"\r\n\r\n"
        f"{attributes}\r\n--{boundary}\r\n"
        f"Content-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
        "Content-Type: text/html\r\n\r\n"
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"{base.rstrip('/')}/2.0/files/content", data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


# ------------------------------------------------------------------- report

def render_report(report: Report, origin: str) -> str:
    def money(d: Decimal) -> str:
        return f"${d:,.2f}"

    def table(title: str, rows: dict[str, Decimal]) -> str:
        body = "".join(
            f"<tr><td>{html.escape(k)}</td><td class=n>{money(v)}</td></tr>"
            for k, v in rows.items()
        )
        return f"<h2>{title}</h2><table>{body}</table>"

    notes = "".join(f"<li>{html.escape(n)}</li>" for n in report.anomalies())
    lines = "".join(
        f"<tr><td>{html.escape(r.when)}</td><td>{html.escape(r.vendor)}</td>"
        f"<td>{html.escape(r.category)}</td><td class=n>{money(r.amount)}</td>"
        f"<td>{html.escape(r.source)}</td></tr>"
        for r in report.receipts
    )
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<title>Shoebox report</title><style>
body{{font-family:system-ui,sans-serif;max-width:760px;margin:2rem auto;padding:0 1rem;color:#1c1917}}
h1{{font-size:1.6rem}} table{{width:100%;border-collapse:collapse;margin:.5rem 0 1.5rem}}
td,th{{padding:.35rem .5rem;border-bottom:1px solid #e7e5e4;text-align:left}}
.n{{text-align:right;font-variant-numeric:tabular-nums}}
.total{{font-size:2rem;font-weight:700}} .meta{{color:#78716c}}
</style></head><body>
<h1>🧦 Shoebox reconciliation</h1>
<p class=meta>Source: {html.escape(origin)} · generated {date.today().isoformat()} ·
{len(report.receipts)} receipts kept, {len(report.duplicates)} duplicates excluded</p>
<p class=total>{money(report.total)}</p>
<h2>What I checked</h2><ul>{notes}</ul>
{table("By category", report.by("category"))}
{table("By vendor", report.by("vendor"))}
<h2>Every receipt</h2><table>
<tr><th>Date<th>Vendor<th>Category<th class=n>Amount<th>File</tr>{lines}</table>
<p class=meta>Built for Fly.io Hack-mas 2026. Runs on a Sprite; Box is reached
through a Sprites connector, so no Box token ever lives on the machine.</p>
</body></html>"""


def run_pipeline() -> tuple[Report, str, dict]:
    """Box via connector when available, local samples otherwise."""
    found = discover_connectors()
    base = box_gateway_base(found["connectors"])
    status = {"gateway": found["gateway"], "box_connector": bool(base), "mode": "sample"}
    if base:
        try:
            batches = [
                parse_csv_text(box_download(base, f["id"]), f["name"])
                for f in box_list_csvs(base, os.environ.get("SHOEBOX_BOX_FOLDER", "0"))
            ]
            if batches:
                status["mode"] = "box"
                return reconcile(batches), "Box folder via Sprites connector", status
        except (urllib.error.URLError, TimeoutError, ValueError, OSError, KeyError) as exc:
            status["box_error"] = type(exc).__name__
    batches = [
        parse_csv_text(p.read_text(encoding="utf-8"), p.name)
        for p in sorted(SAMPLE_DIR.glob("*.csv"))
    ]
    return reconcile(batches), "bundled sample exports (connect Box to use your own)", status


# -------------------------------------------------------------------- server

class Handler(BaseHTTPRequestHandler):
    def _send(self, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib API
        if self.path.startswith("/connected"):
            found = discover_connectors()
            payload = {
                "gateway": found["gateway"],
                "box_connector": bool(box_gateway_base(found["connectors"])),
                "connector_count": len(found["connectors"]),
                "raw_keys_on_machine": 0,
            }
            self._send(json.dumps(payload, indent=2).encode(), "application/json")
            return
        if self.path.startswith("/healthz"):
            self._send(b"ok", "text/plain")
            return
        report, origin, _ = run_pipeline()
        self._send(render_report(report, origin).encode())

    def do_POST(self) -> None:  # noqa: N802 - stdlib API
        if not self.path.startswith("/sync"):
            self.send_response(404)
            self.end_headers()
            return
        report, origin, status = run_pipeline()
        result: dict = {"mode": status["mode"], "total": str(report.total),
                        "receipts": len(report.receipts), "uploaded": False}
        found = discover_connectors()
        base = box_gateway_base(found["connectors"])
        if base:
            try:
                name = f"shoebox-report-{date.today().isoformat()}.html"
                box_upload(base, name, render_report(report, origin).encode(),
                           os.environ.get("SHOEBOX_BOX_FOLDER", "0"))
                result["uploaded"] = True
                result["file"] = name
            except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
                result["upload_error"] = type(exc).__name__
        self._send(json.dumps(result, indent=2).encode(), "application/json")

    def log_message(self, *args) -> None:  # keep Sprite logs clean
        pass


if __name__ == "__main__":
    print(f"Shoebox listening on :{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
