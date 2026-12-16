"""Build the commercial payload consumed by the legacy Metalforte HTML layout."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Allow direct execution from scripts/ in GitHub Actions.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd


def build_payload(sales: pd.DataFrame) -> dict:
    required = [
        "Data", "Vendedor", "Segmento Cliente", "Grupo Produto", "Cod Cliente",
        "Cliente", "Produto Codigo", "Produto", "Pedido", "NF", "Faturamento",
        "Peso", "Margem", "UF", "Município",
    ]
    missing = [column for column in required if column not in sales.columns]
    if missing:
        raise ValueError(f"Colunas ausentes para o modelo HTML: {missing}")

    frame = sales.copy()
    frame["Data"] = pd.to_datetime(frame["Data"], errors="coerce")
    frame = frame[frame["Data"].notna()].copy()
    frame["Cod Cliente"] = frame["Cod Cliente"].astype("string").str.replace(r"\.0$", "", regex=True)
    frame["Produto Codigo"] = frame["Produto Codigo"].astype("string").str.replace(r"\.0$", "", regex=True)
    # Linhas sem código de cliente também fazem parte do faturamento.
    # Vincule pelo nome somente quando ele aponta para um código único.
    names = frame["Cliente"].fillna("").astype(str).str.strip().str.casefold()
    known = frame[frame["Cod Cliente"].notna()].copy()
    known["_name"] = names[known.index]
    unique_codes = known.groupby("_name")["Cod Cliente"].agg(lambda x: x.dropna().unique().tolist())
    unambiguous = {name: codes[0] for name, codes in unique_codes.items() if len(codes) == 1}
    missing_customer = frame["Cod Cliente"].isna() | frame["Cod Cliente"].str.strip().eq("").fillna(False)
    frame.loc[missing_customer, "Cod Cliente"] = names[missing_customer].map(unambiguous)
    still_missing = frame["Cod Cliente"].isna() | frame["Cod Cliente"].str.strip().eq("").fillna(False)
    frame.loc[still_missing, "Cod Cliente"] = "SEM_CODIGO:" + names[still_missing]
    missing_product = frame["Produto Codigo"].isna() | frame["Produto Codigo"].str.strip().eq("").fillna(False)
    frame.loc[missing_product, "Produto Codigo"] = "SEM_CODIGO:" + frame.loc[missing_product, "Produto"].fillna("").astype(str).str.strip()
    for column in ("Faturamento", "Peso", "Margem"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce").fillna(0)
    for column in ("Vendedor", "Segmento Cliente", "Grupo Produto", "Cliente", "Produto"):
        frame[column] = frame[column].fillna("Não classificado").astype(str).str.strip()

    def catalog(column):
        return sorted(frame[column].dropna().unique().tolist(), key=str.casefold)

    sellers, segments, groups = catalog("Vendedor"), catalog("Segmento Cliente"), catalog("Grupo Produto")
    customers = sorted(frame["Cod Cliente"].dropna().unique().tolist())
    skus = sorted(frame["Produto Codigo"].dropna().unique().tolist())
    orders = sorted(set(
        ("PED", str(v)) if pd.notna(v) and str(v).strip() else ("NF", str(n)) if pd.notna(n) else ("LINHA", str(i))
        for i, (v, n) in enumerate(zip(frame["Pedido"], frame["NF"]))
    ))
    idx = {
        "Vendedor": {v: i for i, v in enumerate(sellers)},
        "Segmento Cliente": {v: i for i, v in enumerate(segments)},
        "Grupo Produto": {v: i for i, v in enumerate(groups)},
        "Cod Cliente": {v: i for i, v in enumerate(customers)},
        "Produto Codigo": {v: i for i, v in enumerate(skus)},
        "_order": {v: i for i, v in enumerate(orders)},
    }

    # HTML units: revenue cents, weight grams, margin cents; dimensions are catalog indexes.
    rows = []
    for i, row in enumerate(frame.itertuples(index=False, name=None)):
        record = dict(zip(frame.columns, row))
        day = record["Data"]
        order_value, nf = record["Pedido"], record["NF"]
        order_key = ("PED", str(order_value)) if pd.notna(order_value) and str(order_value).strip() else ("NF", str(nf)) if pd.notna(nf) else ("LINHA", str(i))
        rows.append([
            int(day.year) - 2025, int(day.month) - 1, int(day.day),
            idx["Vendedor"][record["Vendedor"]], idx["Segmento Cliente"][record["Segmento Cliente"]],
            idx["Grupo Produto"][record["Grupo Produto"]], idx["Cod Cliente"][record["Cod Cliente"]],
            idx["Produto Codigo"][record["Produto Codigo"]], idx["_order"][order_key],
            round(float(record["Faturamento"] or 0) * 100), round(float(record["Peso"] or 0) * 1000),
            round(float(record["Margem"] or 0) * 100),
        ])

    customer_info = {}
    customer_names = {}
    sku_names = {}
    for code, frame_customer in frame.groupby("Cod Cliente", sort=False):
        first = frame_customer["Data"].min()
        telha = frame_customer[frame_customer["Grupo Produto"].str.contains("telha", case=False, na=False)]
        geo = frame_customer.dropna(subset=["UF", "Município"]).sort_values("Data").tail(1)
        city_info = {}
        if not geo.empty:
            city_info = {"state": str(geo.iloc[0]["UF"]), "city": str(geo.iloc[0]["Município"]), "asOf": geo.iloc[0]["Data"].date().isoformat()}
        customer_info[str(idx["Cod Cliente"][code])] = {
            "name": str(frame_customer["Cliente"].dropna().iloc[-1]),
            "first": first.date().isoformat(),
            "firstTelha": telha["Data"].min().date().isoformat() if not telha.empty else "",
            "geo": city_info,
        }
        customer_names[str(idx["Cod Cliente"][code])] = str(code)
    for code, frame_sku in frame.groupby("Produto Codigo", sort=False):
        sku_names[str(idx["Produto Codigo"][code])] = str(frame_sku["Produto"].dropna().iloc[-1]).strip()

    latest = frame["Data"].max().date().isoformat()
    return {
        "through": latest, "rows": rows, "ordersMonthly": [], "stock": [],
        "competitorQuotes": [], "complaintOrders": [], "existingComplaints": [],
        "plan2027": [], "portfolioProposed": [], "proposedMonthly": [], "dre": [],
        "dreMargin": [], "geoVisual": [], "sellers": sellers, "segments": segments,
        "groups": groups, "customers": customer_names, "customerInfo": customer_info,
        "customerCredit": {}, "customerRfmv": {}, "rfmvSource": {}, "creditSource": {},
        "skus": {str(i): code for i, code in enumerate(skus)}, "skuNames": sku_names,
        "orders": {str(i): str(value[1]) for i, value in enumerate(orders)},
    }


def enrich_operational(payload: dict, sales: pd.DataFrame) -> None:
    """Atualiza as duas fontes do HTML que também vêm da carga diária."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.data import load_stock, load_pedidos_realizado
    from src.inventory import build_inventory_analysis

    sellers = {name: index for index, name in enumerate(payload["sellers"])}
    groups = {name: index for index, name in enumerate(payload["groups"])}

    def index_of(catalog, mapping, value):
        name = str(value).strip() if pd.notna(value) else "Não mapeado"
        if name not in mapping:
            mapping[name] = len(catalog)
            catalog.append(name)
        return mapping[name]

    stock = load_stock()
    if not stock.empty:
        analysis = build_inventory_analysis(stock, sales)
        stock_rows = []
        for row in analysis.to_dict("records"):
            raw_sku = row.get("Produto Codigo")
            sku = str(raw_sku).replace(".0", "") if pd.notna(raw_sku) else ""
            if not sku or sku == "<NA>":
                continue
            group = index_of(payload["groups"], groups, row.get("Grupo Produto"))
            value = lambda column: round(float(pd.to_numeric(row.get(column), errors="coerce") if pd.notna(pd.to_numeric(row.get(column), errors="coerce")) else 0) * 1000)
            stock_rows.append([
                sku, str(row.get("Produto")) if pd.notna(row.get("Produto")) else "", group,
                value("Saldo Total"), value("Reserva Total"),
                value("Estoque disponível (kg)"), value("Venda média diária (kg)"),
                value("Aguardando estoque (kg)"),
            ])
        payload["stock"] = {
            "snapshot": datetime.now(ZoneInfo("America/Sao_Paulo")).isoformat(),
            "basis": "média diária dos últimos 3 meses da carga comercial",
            "rows": stock_rows,
        }

    orders = load_pedidos_realizado()
    if not orders.empty and "Grupo Produto" in orders:
        result = []
        for row in orders.to_dict("records"):
            date = pd.to_datetime(row.get("Competência"), errors="coerce")
            if pd.isna(date):
                continue
            seller = index_of(payload["sellers"], sellers, row.get("Vendedor"))
            group = index_of(payload["groups"], groups, row.get("Grupo Produto"))
            money = lambda column: round(float(pd.to_numeric(row.get(column), errors="coerce") if pd.notna(pd.to_numeric(row.get(column), errors="coerce")) else 0) * 100)
            weight = lambda column: round(float(pd.to_numeric(row.get(column), errors="coerce") if pd.notna(pd.to_numeric(row.get(column), errors="coerce")) else 0) * 1000)
            result.append([
                int(date.year) - 2025, int(date.month) - 1, seller, group,
                money("Pedidos (R$)"), weight("Pedidos (kg)"),
                money("Faturado (R$)"), weight("Faturado (kg)"),
            ])
        payload["ordersMonthly"] = result


def main():
    import os
    from src.data import load_data
    from src.cloud_storage import upload_bytes

    sales = load_data()
    payload = build_payload(sales)
    enrich_operational(payload, sales)
    columns = ["through", "rows", "sellers", "segments", "groups", "customers", "customerInfo", "skus", "skuNames", "orders", "stock", "ordersMonthly"]
    commercial = {key: payload[key] for key in columns}
    if not commercial["rows"] or not commercial["through"]:
        raise RuntimeError("O modelo HTML não contém vendas válidas")
    body = json.dumps(commercial, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    object_path = os.getenv("SUPABASE_HTML_MODEL_PATH", "dashboard/html-model/commercial.json")
    if not upload_bytes(body, object_path, content_type="application/json; charset=utf-8", timeout=300):
        raise RuntimeError("Supabase não está configurado para publicar o modelo HTML")
    print(json.dumps({"status": "ok", "through": commercial["through"], "rows": len(commercial["rows"]), "customers": len(commercial["customers"]), "bytes": len(body)}))


if __name__ == "__main__":
    main()
