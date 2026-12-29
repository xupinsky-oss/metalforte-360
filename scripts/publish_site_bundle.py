"""Publica o modelo comercial diretamente no armazenamento privado do Site.

Esta rotina roda depois da extração local do TOTVS/GoodData, sem Supabase.
"""
from __future__ import annotations

import gzip
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.publish_html_model import build_payload, enrich_operational  # noqa: E402
from src.data import load_data  # noqa: E402

SITE = "https://metalforte-360-validacao-executiva-2026.luxeporcupine32.chatgpt.site"


def send(kind: str, content: bytes) -> dict:
    bypass = os.environ["PORTAL_SITE_BYPASS_TOKEN"]
    ingest_key = os.environ["PORTAL_INGEST_KEY"]
    response = requests.post(
        f"{SITE}/api/ingest?kind={kind}",
        headers={
            "OAI-Sites-Authorization": f"Bearer {bypass}",
            "Authorization": f"Bearer {ingest_key}",
            "Content-Type": "application/gzip",
            "X-Run-Id": os.getenv("GITHUB_RUN_ID", "manual"),
        },
        data=content,
        timeout=300,
    )
    response.raise_for_status()
    return response.json()


def main() -> None:
    sales = load_data()
    payload = build_payload(sales)
    enrich_operational(payload, sales)
    keys = (
        "through", "rows", "sellers", "segments", "groups", "customers",
        "customerInfo", "skus", "skuNames", "orders", "stock", "ordersMonthly",
    )
    commercial = {key: payload[key] for key in keys}
    through = date.fromisoformat(commercial["through"])
    if (
        len(commercial["rows"]) < 100_000
        or any(row[0] < -1 for row in commercial["rows"])
        or through < date.today() - timedelta(days=14)
        or through > date.today()
    ):
        raise RuntimeError("A carga comercial não passou na conferência de período e volume.")

    flow = ROOT / "data" / "metalforte_fluxo.csv.gz"
    if flow.is_file():
        with gzip.open(flow, "rt", encoding="utf-8") as source:
            header = source.readline()
            first_row = source.readline()
        if header.startswith("Origem,") and first_row:
            result = send("flow", flow.read_bytes())
            print(json.dumps({"flow": result}, ensure_ascii=False))

    body = gzip.compress(json.dumps(commercial, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), compresslevel=6)
    result = send("commercial", body)
    print(json.dumps({"commercial": result, "bytes": len(body)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
