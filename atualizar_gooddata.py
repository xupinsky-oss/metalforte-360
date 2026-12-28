from src.data_catalog import object_path as dataset_path
import io,json,logging,os,shutil,sys,unicodedata,zipfile
from datetime import datetime
from pathlib import Path
import pandas as pd
from src.totvs import TotvsGoodDataConnector,REPORTS,STOCK_REPORTS,INDICATOR_REPORTS,DETAIL_REPORTS,FUNNEL_INDICATOR_REPORTS,FUNNEL_DETAIL_REPORTS,FUNNEL_DATE_REPORTS,LOSS_DETAIL_REPORTS,PEDIDOS_REALIZADO_REPORT
from src.inventory import prepare_stock
from src.dimensions import normalize_dimensions
from src.secure_credentials import load_credential
from src.cloud_storage import download_bytes,is_configured,upload_file,upload_bytes,upload_status
from src.targets import TARGET_COLUMNS,consolidate_targets,read_targets_workbook,targets_workbook_bytes,empty_targets_workbook_bytes
from src.product_groups import normalize_product_group

ROOT=Path(__file__).resolve().parent
DATA=ROOT/'data'; RAW=DATA/'raw'; BACKUP=DATA/'backup'; LOGS=ROOT/'logs'
ACTIVE=DATA/'metalforte_base.csv.gz'; CREDENTIAL=ROOT/'.streamlit'/'gooddata_credential.bin'
ACTIVE_TARGETS=DATA/'metalforte_metas.xlsx'; LEGACY_TARGETS=DATA/'metalforte_metas.csv.gz'; ACTIVE_FLOW=DATA/'metalforte_fluxo.csv.gz'
ACTIVE_STOCK=DATA/'metalforte_estoque.csv.gz'
ACTIVE_PEDIDOS_REALIZADO=DATA/'metalforte_pedidos_realizado.csv.gz'
INDICATORS=DATA/'indicadores_comerciais.json'
PRODUCT_MATRIX=ROOT/'resources'/'produtos_classificacao.csv.gz'
WORKSPACE=os.getenv('TOTVS_WORKSPACE','sltez8zoyskp9vazf6jomo5askrbntnl')
DASHBOARD=os.getenv('TOTVS_DASHBOARD','11078478')
BASE_URL=os.getenv('TOTVS_BASE_URL','https://analytics.totvs.com.br')
FINAL_COLUMNS=['Data','Data Pedido','Mes','Ano','Fonte Data','Filial','Vendedor','Cod Cliente','Cliente','Telefone','E-mail','UF','Município','Geo Fonte','Segmento Cliente','Tipologia Cliente','Curva Cliente','Pedido','NF','Produto Codigo','Produto','Fonte Classificação Produto','Grupo Produto','Subgrupo Produto','Tipo Produto','ESPEC.','Sub Espec.','Espessura','CFOP','TES','Faturamento','Peso','Preço Real Kg','Benchmark Grupo','Desvio Benchmark %','Custo','Impostos','PIS','COFINS','ICMS','Margem','Margem %']

for p in (RAW,BACKUP,LOGS): p.mkdir(parents=True,exist_ok=True)
logging.basicConfig(filename=LOGS/'atualizacao_gooddata.log',level=logging.INFO,format='%(asctime)s | %(levelname)s | %(message)s',encoding='utf-8')

def credentials():
    return load_credential()

def parse_raw(content,allow_single_column=False):
    if content[:2]==b'PK':
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            names=[n for n in z.namelist() if n.lower().endswith(('.csv','.txt'))]
            if not names: raise ValueError('ZIP do GoodData sem CSV.')
            content=z.read(names[0])
    for encoding in ('utf-8-sig','utf-16','latin-1'):
        for sep in (',',';','\t'):
            try:
                frame=pd.read_csv(io.BytesIO(content),encoding=encoding,sep=sep,low_memory=False)
                if frame.shape[1]>1 or (allow_single_column and frame.shape[1]==1): return frame
            except Exception: pass
    raise ValueError('Formato RAW não reconhecido.')

def normalize_order_actual(frame):
    """Normaliza as quatro medidas oficiais no grão mês × cliente × produto × vendedor."""
    if frame is None or frame.empty:
        raise ValueError('Relatório Pedido x Realizado sem linhas.')
    columns={_flow_name(column):column for column in frame.columns}

    def find(*needles):
        for needle in needles:
            key=_flow_name(needle)
            matches=[original for normalized,original in columns.items() if key in normalized]
            if matches:
                return matches[0]
        return None

    date_col=find('Month/Year (Data Emissão Geral)','Data Emissão Geral','Month and Year')
    client_col=find('Cod_Cliente','Cod Cliente')
    product_col=find('Cod_Produto','Cod Produto')
    seller_code_col=find('Cod_Vendedor','Cod Vendedor')
    seller_name_col=find('Nome Vendedor','Vendedor')
    order_value_col=find('C9_Total de Pedidos Liberados','Total de Pedidos Liberados')
    order_weight_col=find('C9_Peso de Pedidos Liberados','Peso de Pedidos Liberados')
    billed_value_col=find('D2_Total Faturado - Devolução de Vendas','D2_Total Faturado','Total Faturado - Devolução de Vendas')
    billed_weight_col=find('D2_Peso de Vendas Realizada','Peso de Vendas Realizada')
    required={
        'mês':date_col,'código do cliente':client_col,'código do produto':product_col,
        'código/nome do vendedor':seller_code_col or seller_name_col,
        'pedidos R$ (23)':order_value_col,'pedidos KG (24)':order_weight_col,
        'faturado R$ (03)':billed_value_col,'faturado KG (41)':billed_weight_col,
    }
    missing=[label for label,column in required.items() if column is None]
    if missing:
        raise ValueError(f'Relatório Pedido x Realizado sem campos: {missing}. Colunas recebidas: {list(frame.columns)}')

    raw_month=frame[date_col].astype('string').str.strip()
    competence=pd.to_datetime(raw_month,format='%m/%Y',errors='coerce')
    competence=competence.fillna(pd.to_datetime(raw_month,format='%Y-%m',errors='coerce'))
    competence=competence.fillna(pd.to_datetime(raw_month,dayfirst=True,errors='coerce'))
    result=pd.DataFrame({
        'Competência':competence.dt.to_period('M').dt.start_time,
        'Cod Cliente':_key(frame[client_col]),
        'Produto Codigo':_key(frame[product_col]),
        'Cod Vendedor':_key(frame[seller_code_col]) if seller_code_col else pd.NA,
        'Vendedor':frame[seller_name_col].astype('string').str.strip() if seller_name_col else frame[seller_code_col].astype('string').str.strip(),
        'Pedidos (R$)':frame[order_value_col].map(_parse_indicator_value),
        'Pedidos (kg)':frame[order_weight_col].map(_parse_indicator_value),
        'Faturado (R$)':frame[billed_value_col].map(_parse_indicator_value),
        'Faturado (kg)':frame[billed_weight_col].map(_parse_indicator_value),
    })
    invalid={'','sum','rollup','total','<na>','nan','none'}
    for key in ('Cod Cliente','Produto Codigo'):
        result[key]=result[key].astype('string').str.strip()
    result['Vendedor']=result['Vendedor'].fillna('').astype('string').str.strip()
    result=normalize_dimensions(result)
    result=result[result['Competência'].notna()]
    result=result[~result['Cod Cliente'].fillna('').str.casefold().isin(invalid)]
    result=result[~result['Produto Codigo'].fillna('').str.casefold().isin(invalid)]
    result=result[~result['Vendedor'].fillna('').str.casefold().isin(invalid)]
    if result.empty:
        raise ValueError('Relatório Pedido x Realizado não trouxe linhas analíticas válidas.')
    measures=['Pedidos (R$)','Pedidos (kg)','Faturado (R$)','Faturado (kg)']
    result[measures]=result[measures].apply(pd.to_numeric,errors='coerce').fillna(0)
    keys=['Competência','Cod Cliente','Produto Codigo','Cod Vendedor','Vendedor']
    result=result.groupby(keys,as_index=False,dropna=False)[measures].sum()
    result=result.sort_values(keys,kind='stable').reset_index(drop=True)
    return result

def _key(series):
    return pd.to_numeric(series,errors='coerce').astype('Int64').astype('string')

def prepare_product_matrix(frame):
    """Normaliza a matriz comercial e garante uma classificação por produto."""
    required=['Produto Codigo','Tipo Produto Matriz','Grupo Produto Matriz','Subgrupo Produto','ESPEC.','Sub Espec.','Espessura Matriz']
    missing=[column for column in required if column not in frame.columns]
    if missing: raise ValueError(f'Matriz de produtos sem colunas obrigatórias: {missing}')
    result=frame[required].copy()
    result['Produto Codigo']=_key(result['Produto Codigo'])
    for column in required[1:-1]:
        result[column]=result[column].astype('string').str.strip().replace('',pd.NA)
    result['Espessura Matriz']=pd.to_numeric(result['Espessura Matriz'],errors='coerce')
    result=result.dropna(subset=['Produto Codigo'])
    duplicated=result['Produto Codigo'].duplicated(keep=False)
    if duplicated.any():
        examples=result.loc[duplicated,'Produto Codigo'].drop_duplicates().head(5).tolist()
        raise ValueError(f'Matriz de produtos possui códigos duplicados: {examples}')
    result['Fonte Classificação Produto']='Matriz Ecommerce'
    return result

def load_product_matrix(path=PRODUCT_MATRIX):
    path=Path(path)
    if not path.exists(): raise FileNotFoundError(f'Matriz de produtos não encontrada: {path}')
    return prepare_product_matrix(pd.read_csv(path,sep=';',compression='infer',encoding='utf-8-sig',low_memory=False,dtype={'Produto Codigo':'string'}))

def _parse_indicator_value(value):
    """Converte os formatos exportados pelo GoodData (R$ e Kg) em número."""
    text=str(value).replace('\u00a0',' ').replace('R$','').replace('Kg','').replace('KG','').strip()
    text=''.join(ch for ch in text if ch.isdigit() or ch in '.,-')
    if not text or text in {'-','.',','}: return None
    if ',' in text and '.' in text:
        text=text.replace('.','').replace(',','.') if text.rfind(',')>text.rfind('.') else text.replace(',','')
    elif ',' in text:
        text=text.replace(',','.')
    try: return float(text)
    except ValueError: return None

def extract_indicator(frame):
    values=[]
    for value in frame.astype(str).to_numpy().ravel():
        parsed=_parse_indicator_value(value)
        if parsed is not None: values.append(parsed)
    if not values: raise ValueError('Indicador GoodData retornou sem valor numérico.')
    # Relatórios de indicador possuem uma medida e eventualmente ano/mês no
    # export. O maior valor absoluto é a medida, não o rótulo do período.
    return max(values,key=abs)

def extract_indicator_percentage(frame):
    """Lê cartão percentual sem transformar 68% em 6.800%."""
    values=[]
    for value in frame.astype(str).to_numpy().ravel():
        parsed=_parse_percentage(value)
        if parsed is not None: values.append(parsed)
    if not values: raise ValueError('Indicador percentual GoodData retornou sem valor numérico.')
    return max(values,key=abs)

def sum_detail_measure(frame, column_hint):
    """Soma uma medida de relatório analítico sem misturar valor e peso."""
    candidates=[column for column in frame.columns if column_hint.casefold() in str(column).casefold()]
    if not candidates:
        raise ValueError(f"Coluna '{column_hint}' não encontrada no detalhamento.")
    values=frame[candidates[0]].map(_parse_indicator_value).dropna()
    if values.empty:
        raise ValueError(f"Coluna '{candidates[0]}' não retornou valores numéricos.")
    return float(values.sum())

def extract_loss_reasons(frame):
    """Normaliza o relatório de perdas sem misturar valor financeiro e peso."""
    def candidate(*terms):
        matches = [column for column in frame.columns if all(term in _flow_name(column) for term in terms)]
        return matches[0] if matches else None

    reason_column = candidate("motivo")
    value_column = candidate("valor", "perda") or candidate("valor")
    weight_column = candidate("peso", "perda") or candidate("peso")
    if not reason_column or (not value_column and not weight_column):
        raise ValueError("Relatório de perdas sem colunas de motivo e medida reconhecíveis.")

    result = pd.DataFrame({"Motivo da perda": frame[reason_column].astype("string").str.strip()})
    result["Valor perdido (R$)"] = frame[value_column].map(_parse_indicator_value) if value_column else pd.NA
    result["Peso perdido (kg)"] = frame[weight_column].map(_parse_indicator_value) if weight_column else pd.NA
    invalid = {"", "<NA>", "nan", "none", "sum", "rollup", "total"}
    result = result[~result["Motivo da perda"].fillna("").str.casefold().isin(invalid)]
    result = result.dropna(subset=["Motivo da perda"])
    if result.empty:
        raise ValueError("Relatório de perdas sem linhas analíticas.")
    result = result.groupby("Motivo da perda", as_index=False).agg({"Valor perdido (R$)": "sum", "Peso perdido (kg)": "sum"})
    result = result.sort_values("Valor perdido (R$)", ascending=False, na_position="last")
    records = []
    for row in result.to_dict("records"):
        records.append({
            "Motivo da perda": str(row["Motivo da perda"]),
            "Valor perdido (R$)": round(float(row["Valor perdido (R$)"]), 4) if pd.notna(row["Valor perdido (R$)"]) else None,
            "Peso perdido (kg)": round(float(row["Peso perdido (kg)"]), 4) if pd.notna(row["Peso perdido (kg)"]) else None,
        })
    return records

def _flow_name(value):
    return ''.join(ch for ch in unicodedata.normalize('NFKD',str(value)).lower() if not unicodedata.combining(ch)).replace('.','').replace(' ','')

def _flow_column(frame, *names):
    normalized={_flow_name(column):column for column in frame.columns}
    for name in names:
        key=_flow_name(name)
        if key in normalized: return normalized[key]
    return None

def _flow_series(frame, *names, date=False):
    column=_flow_column(frame,*names)
    values=frame[column] if column else pd.Series(pd.NA,index=frame.index)
    return pd.to_datetime(values,dayfirst=True,errors='coerce') if date else values

def _parse_percentage(value):
    """Normaliza percentuais do GoodData para a escala decimal do app."""
    parsed=_parse_indicator_value(value)
    if parsed is None: return None
    text=str(value)
    return parsed/100 if '%' in text or abs(parsed)>1 else parsed

def _released_detail(frame):
    """Normaliza o Rel.029 no grão pedido × item, fonte oficial dos liberados."""
    if frame is None or frame.empty:
        # Pedidos liberados são uma fonte complementar. Períodos sem linhas
        # devem gerar uma tabela vazia e não bloquear a publicação das vendas.
        return pd.DataFrame(columns=[
            'Origem','Modalidade','Vendedor','Cod Cliente','Cliente','Grupo Produto',
            'Produto Codigo','Produto','Pedido','Item','OP','Data Orçamento','Data Pedido',
            'Data Liberação','Data Emissão OP','Data Confirmação OP','Data OS',
            'Data Montagem Carga','Data Emissão NF','Data Saída','Hora Saída',
            'Data Desejo Cliente','Data Previsão Entrega','Data Produção','Peso','Valor',
            'Projeção Custo','Projeção Imposto','Projeção Margem','Margem %'
        ])
    required = {
        "pedido": _flow_column(frame, "Nº Pedido", "N Pedido", "Pedido"),
        "item": _flow_column(frame, "Item"),
        "valor": _flow_column(frame, "Valor R$", "Valor", "Vlr. Pedidos"),
        "peso": _flow_column(frame, "Peso em kg", "Peso Kg", "Peso", "Peso Pedidos"),
    }
    missing = [key for key, column in required.items() if column is None]
    if missing:
        raise ValueError(f"Rel.029 sem campos obrigatórios: {', '.join(missing)}")
    rows = pd.DataFrame({
        "Origem": "Pedido liberado",
        "Modalidade": _flow_series(frame, "CIF / FOB", "CIF/FOB", "Modalidade"),
        "Vendedor": _flow_series(frame, "Vendedor", "Nome Vendedor"),
        "Cod Cliente": _flow_series(frame, "Cod Cliente", "Código Cliente", "Codigo Cliente", "Cód. Cliente", "Cod. Cliente"),
        "Cliente": _flow_series(frame, "Cliente", "Nome Cliente"),
        "Grupo Produto": _flow_series(frame, "Grupo", "Grupo Prod.", "Grupo Produto"),
        "Produto Codigo": _flow_series(frame, "Cod. Prod.", "Código Produto", "Codigo Produto", "Cód. Produto", "Produto Codigo"),
        "Produto": _flow_series(frame, "Produto", "Descrição Produto", "Descrição Prod."),
        "Pedido": frame[required["pedido"]],
        "Item": frame[required["item"]],
        "OP": pd.NA, "Data Orçamento": pd.NaT,
        "Data Pedido": _flow_series(frame, "Emissão", "Emissao", "Emissão Pedido", "Data Emissão", "Emiss. PV", date=True),
        "Data Liberação": _flow_series(frame, "Liberação", "Liberacao", "Data Liberação", "Lib. PV", date=True),
        "Data Emissão OP": _flow_series(frame, "Emissão OP", "Emissao OP", date=True),
        "Data Confirmação OP": _flow_series(frame, "Confirmação OP", "Confirm. OP", "Confirma. OP", date=True),
        "Data OS": _flow_series(frame, "Data OS", "Data O.S.", date=True),
        "Data Montagem Carga": _flow_series(frame, "Montagem Carga", "Mont. Carga", date=True),
        "Data Emissão NF": _flow_series(frame, "Emissão NF", "Emiss. NF", date=True),
        "Data Saída": _flow_series(frame, "Data Saída", date=True),
        "Hora Saída": _flow_series(frame, "Hora Saída", "Horário Saída"),
        "Data Desejo Cliente": _flow_series(frame, "Data Desejo Cliente", "Desejo Cliente", "Desejo Cli.", date=True),
        "Data Previsão Entrega": _flow_series(frame, "Previsão Entrega", "Data Previsão Entrega", date=True),
        "Data Produção": pd.NaT, "Peso": frame[required["peso"]], "Valor": frame[required["valor"]],
        "Projeção Custo": pd.NA, "Projeção Imposto": pd.NA, "Projeção Margem": pd.NA, "Margem %": pd.NA,
    })
    for col in ("Peso", "Valor"):
        rows[col] = rows[col].map(_parse_indicator_value)
    order = rows["Pedido"].astype("string").str.strip()
    return rows[order.notna() & ~order.str.casefold().isin(["", "sum", "rollup", "total"])]

def build_flow_timeline(frames):
    """Normaliza eventos oficiais sem imputar datas ausentes."""
    columns=['Origem','Modalidade','Vendedor','Cod Cliente','Cliente','Grupo Produto','Produto Codigo','Produto','Pedido','Item','OP','Data Orçamento','Data Pedido','Data Liberação','Data Emissão OP','Data Confirmação OP','Data OS','Data Montagem Carga','Data Emissão NF','Data Saída','Hora Saída','Data Desejo Cliente','Data Previsão Entrega','Data Produção','Peso','Valor','Projeção Custo','Projeção Imposto','Projeção Margem','Margem %']
    rows=[]
    released=frames.get('pedidos_liberados_detalhe')
    if released is not None and not released.empty:
        # Rel.029 é a fonte única das linhas e valores liberados. Não somar as
        # antigas extrações CIF/FOB junto com ela: duplicaria pedido, cliente e item.
        rows.append(_released_detail(released))
    else:
        # Compatibilidade com snapshots antigos do funil enquanto Rel.029 está
        # ausente/sem linhas. Conserva datas de processo sem contar em dobro.
        for legacy_name in ('fluxo_liberados_cif', 'fluxo_liberados_fob'):
            legacy = frames.get(legacy_name)
            if legacy is not None and not legacy.empty:
                rows.append(_released_detail(legacy))
    quote=frames.get('orcamentos_abertos_detalhe')
    if quote is not None and not quote.empty:
        rows.append(pd.DataFrame({'Origem':'Orçamento em aberto','Modalidade':pd.NA,'Vendedor':_flow_series(quote,'Nome Vendedor','Vendedor'),'Cod Cliente':_flow_series(quote,'Cod Cliente','Código Cliente','Codigo Cliente','Cód. Cliente','Cod. Cliente'),'Cliente':_flow_series(quote,'Nome Cliente','Cliente'),'Grupo Produto':_flow_series(quote,'Grupo Prod.','Grupo Produto'),'Produto Codigo':_flow_series(quote,'Produto Codigo','Código Produto','Codigo Produto','Cód. Produto','Cod. Produto'),'Produto':_flow_series(quote,'Produto','Descrição Produto'),'Pedido':_flow_series(quote,'Pedido'),'Item':pd.NA,'OP':pd.NA,'Data Orçamento':_flow_series(quote,'Emissão','Emissao',date=True),'Data Pedido':pd.NaT,'Data Liberação':pd.NaT,'Data Emissão OP':pd.NaT,'Data Confirmação OP':pd.NaT,'Data OS':pd.NaT,'Data Montagem Carga':pd.NaT,'Data Emissão NF':pd.NaT,'Data Saída':pd.NaT,'Hora Saída':pd.NA,'Data Desejo Cliente':pd.NaT,'Data Previsão Entrega':pd.NaT,'Data Produção':pd.NaT,'Peso':_flow_series(quote,'Peso'),'Valor':_flow_series(quote,'Total'),'Projeção Custo':_flow_series(quote,'Projeção Custo','Projecao Custo'),'Projeção Imposto':_flow_series(quote,'Projeção Imposto','Projecao Imposto'),'Projeção Margem':_flow_series(quote,'Projeção Margem','Projecao Margem'),'Margem %':_flow_series(quote,'Margem %','%')}))
    op=frames.get('op_sob_encomenda')
    if op is not None and not op.empty:
        # A OP não possui uma chave de pedido confiável neste relatório. Ela é
        # preservada como trilha produtiva independente, sem forçar uma junção.
        rows.append(pd.DataFrame({'Origem':'OP sob encomenda','Modalidade':pd.NA,'Vendedor':_flow_series(op,'Vendedor','Nome Vendedor'),'Cod Cliente':_flow_series(op,'Cod Cliente','Código Cliente','Codigo Cliente','Cód. Cliente','Cod. Cliente'),'Cliente':_flow_series(op,'Cliente','Nome Cliente'),'Grupo Produto':_flow_series(op,'Grupo','Grupo Produto'),'Produto Codigo':_flow_series(op,'Produto Codigo','Código Produto','Codigo Produto','Cód. Produto','Cod. Produto'),'Produto':_flow_series(op,'Produto'),'Pedido':pd.NA,'Item':_flow_series(op,'Item'),'OP':_flow_series(op,'OP'),'Data Orçamento':pd.NaT,'Data Pedido':pd.NaT,'Data Liberação':pd.NaT,'Data Emissão OP':_flow_series(op,'Emissão','Emissao',date=True),'Data Confirmação OP':_flow_series(op,'Confirma.','Confirma',date=True),'Data OS':pd.NaT,'Data Montagem Carga':pd.NaT,'Data Emissão NF':pd.NaT,'Data Saída':pd.NaT,'Hora Saída':pd.NA,'Data Desejo Cliente':_flow_series(op,'Desejo',date=True),'Data Previsão Entrega':_flow_series(op,'Previsão Entr.','Previsao Entr.',date=True),'Data Produção':_flow_series(op,'Produção','Producao',date=True),'Peso':_flow_series(op,'Kg Aberto'),'Valor':pd.NA,'Projeção Custo':pd.NA,'Projeção Imposto':pd.NA,'Projeção Margem':pd.NA,'Margem %':pd.NA}))
    result=pd.concat(rows,ignore_index=True) if rows else pd.DataFrame(columns=columns)
    for column in ('Peso','Valor','Projeção Custo','Projeção Imposto','Projeção Margem'):
        result[column]=result[column].map(_parse_indicator_value)
    result['Margem %']=result['Margem %'].map(_parse_percentage)
    # Exportações do GoodData podem trazer rodapés (Sum/Rollup). Remove-os
    # apenas quando a linha deveria ser um pedido/orçamento, mantendo as OPs.
    if not result.empty:
        pedido=result['Pedido'].astype('string').str.strip()
        is_order=result['Origem'].isin(['Pedido liberado','Orçamento em aberto'])
        result=result[~is_order | (pedido.notna() & ~pedido.str.casefold().isin(['','sum','rollup']))]
        op_key=result['OP'].astype('string').str.strip()
        is_production=result['Origem'].eq('OP sob encomenda')
        result=result[~is_production | (op_key.notna() & ~op_key.str.casefold().isin(['','sum','rollup']))]
    return normalize_dimensions(result.reindex(columns=columns))

def collect_target_periods(con,current_detail,current_value,existing_targets=None):
    """Atualiza metas correntes/futuras e consulta apenas competências históricas ausentes."""
    offset_from=int(os.getenv('TOTVS_TARGET_OFFSET_FROM','-12'))
    offset_to=int(os.getenv('TOTVS_TARGET_OFFSET_TO','12'))
    if offset_from>offset_to or offset_from < -24 or offset_to > 24:
        raise ValueError('Intervalo de competências da meta inválido; use limites entre -24 e 24 meses.')
    base_competence=pd.Timestamp.today().to_period('M').start_time
    existing_competences=set()
    if isinstance(existing_targets,pd.DataFrame) and not existing_targets.empty and 'Competência' in existing_targets:
        existing_competences=set(
            pd.to_datetime(existing_targets['Competência'],errors='coerce')
            .dropna().dt.to_period('M').dt.start_time
        )
    periods=[]
    errors=[]
    for offset in range(offset_from,offset_to+1):
        competence=base_competence+pd.DateOffset(months=offset)
        # Competências passadas já publicadas são históricas: não precisam ser
        # consultadas novamente a cada execução horária. Competência corrente e
        # futuras continuam sendo renovadas para capturar ajustes de orçamento.
        if offset<0 and competence in existing_competences:
            logging.info('Meta %s preservada do histórico publicado',competence.strftime('%Y-%m'))
            continue
        try:
            if offset==0:
                detail,value=current_detail,current_value
            else:
                detail=parse_raw(con.raw_report(
                    DETAIL_REPORTS['meta_kg_vendedor_grupo'],offset_from=offset,offset_to=offset
                ))
                value=parse_raw(con.raw_report(
                    INDICATOR_REPORTS['meta_valor'],offset_from=offset,offset_to=offset
                ),allow_single_column=True)
            period=consolidate_targets(detail,value,competence)
            periods.append(period)
            logging.info('Meta %s: %s linhas',competence.strftime('%Y-%m'),len(period))
        except Exception as exc:
            message=f"Meta {competence.strftime('%Y-%m')} indisponível ({type(exc).__name__}): {exc}"
            errors.append(message)
            logging.warning('%s',message,exc_info=True)
            # O offset corrente contém os dados recebidos nesta própria execução.
            # Se ele não puder ser interpretado, publicar meses vizinhos produziria
            # uma série temporal incompleta sem deixar isso claro.
            if offset == 0:
                raise RuntimeError(message) from exc
    if not periods:
        details='; '.join(errors) if errors else 'Nenhum período foi consultado.'
        raise RuntimeError(f'Nenhuma competência de meta disponível: {details}')
    return pd.concat(periods,ignore_index=True)

def consolidate(downloaded,product_matrix=None):
    fat=downloaded['faturamento'].copy(); fat.columns=['Filial','Data','Vendedor','Cliente','NF','Item','Produto','CFOP','TES','Faturamento','Peso','Preço Real Kg']
    cli=downloaded['clientes_pedidos'].copy(); cli.columns=['Vendedor CP','Cod Cliente','Cliente CP','Data Pedido','Pedido','NF','Item','Produto CP','Peso CP','Faturamento CP','Preço CP','Margem CP %']
    mar=downloaded['margem'].copy(); mar.columns=['Pedido M','NF','Item','Produto Codigo','Produto M','Margem M %','Margem','Preço M','Venda','Devolução','Faturamento M','Qtd Venda','Qtd Devolução','Qtd Faturada','Custo Unitário','Custo','COFINS','ICMS','PIS','Impostos']
    prod=downloaded['produto_classificacao'].copy(); prod.columns=['Produto Codigo','Produto Cadastro','Espessura','Grupo Produto','Tipo Produto','Peso Comercial','Peso Total']
    geo=downloaded['cliente_geo'].copy(); geo.columns=['Cod Cliente','Cliente Geo','UF','Município','Faturamento Geo']
    classification=downloaded['cliente_classificacao'].copy()
    original_classification_columns=list(classification.columns)
    contact_fields={}
    for index,raw_name in enumerate(original_classification_columns):
        normalized=''.join(char for char in unicodedata.normalize('NFKD',str(raw_name)).lower() if not unicodedata.combining(char))
        normalized=''.join(char for char in normalized if char.isalnum())
        if ('email' in normalized or 'mail' in normalized or 'correioeletronico' in normalized):
            contact_fields.setdefault('E-mail',classification.iloc[:,index])
        elif any(term in normalized for term in ('telefone','fone','celular','whatsapp','phone','mobile')):
            contact_fields.setdefault('Telefone',classification.iloc[:,index])
    expected_classification=['Cod Cliente','Loja Cliente','Cliente Classificação','CPF/CNPJ','Segmento Cliente','Tipologia Cliente','Vendedor Classificação','Vlr Venda Classificação','Faturamento Classificação','Qtd NF Classificação','Frequência','Última Compra Classificação','Recência','Margem Classificação %','Nota Margem','Soma Notas']
    if classification.shape[1] < 7:
        raise ValueError(f'Relatório de classificação de clientes incompleto: {classification.shape[1]} colunas')
    classification.columns=expected_classification[:classification.shape[1]] if classification.shape[1]<=len(expected_classification) else expected_classification+[f'Classificação Extra {i}' for i in range(classification.shape[1]-len(expected_classification))]
    for field,values in contact_fields.items():
        classification[field]=values.map(lambda value: '' if pd.isna(value) else str(int(value)) if isinstance(value,float) and value.is_integer() else str(value).strip())
    bench=downloaded['preco_benchmark'].copy(); bench.columns=['Mes Benchmark','Grupo Produto','Benchmark Grupo']

    for d in (fat,cli,mar):
        d['NF Chave']=_key(d['NF']); d['Item Chave']=_key(d['Item'])
    cli=cli.sort_values(['NF Chave','Item Chave']).drop_duplicates(['NF Chave','Item Chave'],keep='last')
    mar=mar.sort_values(['NF Chave','Item Chave']).drop_duplicates(['NF Chave','Item Chave'],keep='last')
    keep_cli=['NF Chave','Item Chave','Cod Cliente','Pedido','Data Pedido','Margem CP %']
    keep_mar=['NF Chave','Item Chave','Produto Codigo','Margem M %','Margem','Custo','Impostos','PIS','COFINS','ICMS']
    x=fat.merge(cli[keep_cli],on=['NF Chave','Item Chave'],how='left').merge(mar[keep_mar],on=['NF Chave','Item Chave'],how='left')
    x['Cod Cliente']=_key(x['Cod Cliente']); x['Produto Codigo']=_key(x['Produto Codigo'])
    prod['Produto Codigo']=_key(prod['Produto Codigo']); prod=prod.dropna(subset=['Produto Codigo']).drop_duplicates('Produto Codigo')
    geo['Cod Cliente']=_key(geo['Cod Cliente']); geo=geo.dropna(subset=['Cod Cliente']).sort_values('Faturamento Geo').drop_duplicates('Cod Cliente',keep='last')
    classification['Cod Cliente']=_key(classification['Cod Cliente'])
    classification=classification.dropna(subset=['Cod Cliente']).drop_duplicates('Cod Cliente',keep='last')
    x=x.merge(prod[['Produto Codigo','Grupo Produto','Tipo Produto','Espessura']],on='Produto Codigo',how='left')
    x=x.merge(geo[['Cod Cliente','UF','Município']],on='Cod Cliente',how='left')
    client_columns=['Cod Cliente','Segmento Cliente','Tipologia Cliente']+[column for column in ('Telefone','E-mail') if column in classification]
    x=x.merge(classification[client_columns],on='Cod Cliente',how='left')
    geo_names=geo.assign(_cliente=geo['Cliente Geo'].astype(str).str.strip().str.upper())
    geo_names=geo_names[~geo_names['_cliente'].duplicated(keep=False)].set_index('_cliente')
    name_key=x['Cliente'].astype(str).str.strip().str.upper()
    x['Cod Cliente']=x['Cod Cliente'].fillna(name_key.map(geo_names['Cod Cliente']))
    x['UF']=x['UF'].fillna(name_key.map(geo_names['UF'])); x['Município']=x['Município'].fillna(name_key.map(geo_names['Município']))
    x['Data']=pd.to_datetime(x['Data'],dayfirst=True,errors='coerce'); x['Data Pedido']=pd.to_datetime(x['Data Pedido'],dayfirst=True,errors='coerce'); x['Mes']=x['Data'].dt.strftime('%Y-%m'); x['Ano']=x['Data'].dt.year
    bench['Mes']=pd.to_datetime(bench['Mes Benchmark'],format='%b %Y',errors='coerce').dt.strftime('%Y-%m')
    bench=bench.dropna(subset=['Mes']).drop_duplicates(['Mes','Grupo Produto'],keep='last')
    x=x.merge(bench[['Mes','Grupo Produto','Benchmark Grupo']],on=['Mes','Grupo Produto'],how='left')
    # O benchmark continua conciliado pelo grupo oficial do GoodData. A matriz
    # comercial passa a prevalecer somente depois dessa junção.
    matrix=load_product_matrix() if product_matrix is None else prepare_product_matrix(product_matrix)
    x=x.merge(matrix,on='Produto Codigo',how='left',validate='many_to_one')
    x['Grupo Produto']=x['Grupo Produto Matriz'].combine_first(x['Grupo Produto'])
    x['Grupo Produto']=x['Grupo Produto'].map(normalize_product_group)
    x['Tipo Produto']=x['Tipo Produto Matriz'].combine_first(x['Tipo Produto'])
    x['Espessura']=x['Espessura Matriz'].combine_first(pd.to_numeric(x['Espessura'],errors='coerce'))
    x=x.drop(columns=['Grupo Produto Matriz','Tipo Produto Matriz','Espessura Matriz'])
    numeric=['Faturamento','Peso','Preço Real Kg','Benchmark Grupo','Custo','Impostos','PIS','COFINS','ICMS','Margem','Margem M %','Margem CP %','Espessura']
    for c in numeric: x[c]=pd.to_numeric(x[c],errors='coerce')
    x['Margem %']=x['Margem M %'].fillna(x['Margem CP %']); x['Margem']=x['Margem'].fillna(x['Margem %']*x['Faturamento'])
    x['Margem %']=x['Margem %'].fillna(x['Margem']/x['Faturamento'].replace(0,pd.NA)).fillna(0); x['Margem']=x['Margem'].fillna(0)
    x['Benchmark Grupo']=x['Benchmark Grupo'].fillna(0); x['Desvio Benchmark %']=(x['Preço Real Kg']/x['Benchmark Grupo'].replace(0,pd.NA)-1).fillna(0)
    for c in ['Custo','Impostos','PIS','COFINS','ICMS']: x[c]=x[c].fillna(0)
    x['UF']=x['UF'].fillna('Não mapeado'); x['Município']=x['Município'].fillna('Não mapeado'); x['Geo Fonte']=x['UF'].map(lambda v:'Código cliente' if v!='Não mapeado' else 'Não mapeado')
    for column in ('Telefone','E-mail'):
        if column not in x: x[column]=''
        x[column]=x[column].fillna('').astype(str).str.strip()
    x['Segmento Cliente']=x['Segmento Cliente'].fillna('Não classificado').astype(str).str.strip().replace('', 'Não classificado')
    x['Tipologia Cliente']=x['Tipologia Cliente'].fillna('Não classificado').astype(str).str.strip().replace('', 'Não classificado')
    for column in ['Grupo Produto','Subgrupo Produto','Tipo Produto','ESPEC.','Sub Espec.']:
        x[column]=x[column].fillna('Não mapeado')
    x['Fonte Classificação Produto']=x['Fonte Classificação Produto'].fillna('GoodData / não mapeado'); x['Fonte Data']='GoodData automático'
    revenue=x.groupby('Cod Cliente',dropna=False)['Faturamento'].sum().sort_values(ascending=False); positive=revenue.clip(lower=0); cum=positive.cumsum()/positive.sum() if positive.sum() else positive
    curve=pd.Series('C',index=cum.index); curve[cum<=.90]='B'; curve[cum<=.70]='A'; x['Curva Cliente']=x['Cod Cliente'].map(curve).fillna('C')
    x['NF']=_key(x['NF']); x['Filial']=pd.to_numeric(x['Filial'],errors='coerce')
    return normalize_dimensions(x[FINAL_COLUMNS])

def main():
    stamp=datetime.now().strftime('%Y%m%d_%H%M%S'); cred=credentials()
    con=TotvsGoodDataConnector(BASE_URL,WORKSPACE,DASHBOARD); con.login(cred['login'],cred['password'])
    downloaded={}
    for name,report_id in REPORTS.items():
        logging.info('Baixando %s (%s)',name,report_id)
        content=con.raw_report(report_id,offset_from=-60,offset_to=0)
        (RAW/f'{name}_{stamp}.raw').write_bytes(content)
        frame=parse_raw(content); frame.to_csv(RAW/f'{name}_atual.csv.gz',index=False,compression='gzip')
        downloaded[name]=frame; logging.info('%s: %s linhas, %s colunas',name,len(frame),len(frame.columns))
    order_actual_raw=None
    try:
        logging.info('Baixando Pedido x Realizado (%s)',PEDIDOS_REALIZADO_REPORT)
        content=con.raw_report(PEDIDOS_REALIZADO_REPORT,offset_from=-23,offset_to=0)
        (RAW/f'pedidos_realizado_{stamp}.raw').write_bytes(content)
        order_actual_raw=normalize_order_actual(parse_raw(content))
        logging.info('Pedido x Realizado normalizado: %s linhas, competência %s a %s',len(order_actual_raw),order_actual_raw['Competência'].min(),order_actual_raw['Competência'].max())
    except Exception as exc:
        logging.warning('Pedido x Realizado indisponível; mantendo arquivo publicado anterior: %s',type(exc).__name__,exc_info=True)
    indicators={}
    indicator_frames={}
    # Indicadores e metas são complementares à base transacional. Uma resposta
    # vazia do GoodData não deve bloquear a publicação das notas fiscais.
    # Métricas indisponíveis ficam ausentes na fotografia desta carga.
    required_indicators=set()
    for name,report_id in INDICATOR_REPORTS.items():
        if name in {'meta_peso', 'meta_valor'}:
            logging.info('Meta %s não é mais consultada no GoodData; a fonte oficial é o Excel privado do Supabase.', name)
            continue
        logging.info('Baixando indicador %s (%s)',name,report_id)
        try:
            content=con.raw_report(report_id,offset_from=0,offset_to=0)
            frame=parse_raw(content,allow_single_column=True)
            value=round(extract_indicator(frame),4)
        except Exception as exc:
            message=f"Indicador GoodData indisponível: {name} (relatório {report_id}; {type(exc).__name__})."
            if name in required_indicators:
                logging.error(message)
                print(f"ERRO: {message}")
                raise ValueError(message) from exc
            logging.warning(message)
            print(f"AVISO: {message} A carga da base comercial continuará.")
            continue
        indicator_frames[name]=frame
        indicators[name]=value
        logging.info('%s: %s',name,value)
    for name,report_id in FUNNEL_INDICATOR_REPORTS.items():
        logging.info('Baixando etapa do funil %s (%s)',name,report_id)
        try:
            frame=parse_raw(con.raw_report(report_id,offset_from=0,offset_to=0),allow_single_column=True)
            extractor=extract_indicator_percentage if name.endswith('_percent') else extract_indicator
            indicators[name]=round(extractor(frame),4)
        except Exception as exc:
            # A ausência de uma etapa opcional não interrompe as cargas de
            # faturamento. O painel a indicará como indisponível.
            logging.warning('Etapa do funil indisponível %s: %s',name,type(exc).__name__)
    for name,(report_id,column_hint) in FUNNEL_DETAIL_REPORTS.items():
        logging.info('Baixando detalhamento do funil %s (%s)',name,report_id)
        try:
            frame=parse_raw(con.raw_report(report_id,offset_from=0,offset_to=0))
            indicators[name]=round(sum_detail_measure(frame,column_hint),4)
        except Exception as exc:
            logging.warning('Detalhamento do funil indisponível %s: %s',name,type(exc).__name__)
    for name, report_id in LOSS_DETAIL_REPORTS.items():
        logging.info('Baixando perdas por motivo %s (%s)',name,report_id)
        try:
            # Mantém a fotografia de até 12 meses que a fonte disponibiliza;
            # o próprio relatório aplica suas regras comerciais de perda.
            frame = parse_raw(con.raw_report(report_id, offset_from=-12, offset_to=0))
            indicators[name] = extract_loss_reasons(frame)
        except Exception as exc:
            logging.warning('Perdas por motivo indisponíveis %s: %s', name, type(exc).__name__)
    flow_frames={}
    released_indicator_rows=pd.DataFrame(columns=['Valor','Peso'])
    for name,report_id in FUNNEL_DATE_REPORTS.items():
        if name == 'pedidos_liberados_detalhe':
            logging.info('Baixando fonte oficial de pedidos liberados Rel.029 (%s)', report_id)
            try:
                released_frame=parse_raw(con.raw_report(report_id,offset_from=-90,offset_to=0))
                normalized_released=_released_detail(released_frame)
                flow_frames[name]=released_frame if not normalized_released.empty else pd.DataFrame()
                if normalized_released.empty:
                    logging.warning('Rel.029 sem linhas liberadas na janela; a base de faturamento continuará sendo publicada.')
                released_indicator_frame=parse_raw(con.raw_report(report_id,offset_from=0,offset_to=0))
                released_indicator_rows=_released_detail(released_indicator_frame)
                if released_indicator_rows.empty:
                    logging.warning('Rel.029 sem linhas no período atual; métricas de pedidos liberados ficarão indisponíveis nesta carga.')
            except Exception as exc:
                flow_frames[name]=pd.DataFrame()
                released_indicator_rows=pd.DataFrame(columns=['Valor','Peso'])
                logging.warning('Rel.029 indisponível (%s); a base comercial continuará sem métricas de pedidos liberados.',type(exc).__name__)
            continue
        try:
            logging.info('Baixando eventos de data %s (%s)',name,report_id)
            flow_frames[name]=parse_raw(con.raw_report(report_id,offset_from=-90,offset_to=0))
        except Exception as exc:
            logging.warning('Eventos de data indisponíveis %s: %s',name,type(exc).__name__)
    # Os cartões 043/045 de peso já são exportados em kg. O multiplicador de
    # tonelada para kg aplica-se somente ao detalhamento da meta (relatório 044).
    weight_multiplier=float(os.getenv('TOTVS_INDICATOR_WEIGHT_MULTIPLIER','1'))
    for name in ('pedidos_nao_faturados_peso','pedidos_liberados_peso'):
        if name in indicators: indicators[name]=round(indicators[name]*weight_multiplier,4)
    detail_frames={}
    for name,report_id in DETAIL_REPORTS.items():
        if name in {'meta_kg_vendedor_grupo','meta_valor'}:
            logging.info('Fonte GoodData de metas ignorada; metas são mantidas no Excel privado do Supabase.')
            continue
        logging.info('Baixando detalhamento %s (%s)',name,report_id)
        try:
            content=con.raw_report(report_id,offset_from=0,offset_to=0)
        except Exception as exc:
            # Meta é complementar à base transacional. Uma falha da fonte não
            # deve impedir a atualização de vendas; o histórico anterior será
            # mantido e a competência indisponível ficará registrada no log.
            logging.warning('Detalhamento complementar indisponível %s (%s); preservando histórico anterior.',name,type(exc).__name__,exc_info=True)
            continue
        frame=parse_raw(content); detail_frames[name]=frame
        (RAW/f'{name}_{stamp}.raw').write_bytes(content)
        frame.to_csv(RAW/f'{name}_atual.csv.gz',index=False,compression='gzip')
    stock_frames={}
    for name,report_id in STOCK_REPORTS.items():
        logging.info('Baixando fotografia de estoque %s (%s)',name,report_id)
        try:
            content=con.raw_report(report_id,date_filter_obj=None,fixed_filters=[])
            (RAW/f'{name}_{stamp}.raw').write_bytes(content)
            frame=prepare_stock(parse_raw(content))
            frame.to_csv(RAW/f'{name}_atual.csv.gz',index=False,compression='gzip')
            stock_frames[name]=frame
        except Exception as exc:
            # Estoque é uma fotografia independente. Se falhar, atualizamos as
            # vendas normalmente e mantemos a última fotografia publicada.
            logging.warning('Fotografia de estoque indisponível (%s); preservando a base anterior.',type(exc).__name__,exc_info=True)
    main_df=consolidate(downloaded)
    order_actual=order_actual_raw
    if order_actual is not None and not order_actual.empty:
        # Os nomes e classificações são enriquecidos pela chave do cadastro sem
        # alterar o grão original do relatório nem multiplicar suas medidas.
        if 'Cod Cliente' in main_df:
            client_columns=['Cod Cliente']+[column for column in ('Cliente','Segmento Cliente','Tipologia Cliente','UF','Município','Cluster PIVOT') if column in main_df]
            client_dim=main_df[client_columns].dropna(subset=['Cod Cliente']).drop_duplicates('Cod Cliente',keep='last')
            order_actual=order_actual.merge(client_dim,on='Cod Cliente',how='left',validate='many_to_one')
        if 'Produto Codigo' in main_df:
            product_columns=['Produto Codigo']+[column for column in ('Produto','Grupo Produto','Subgrupo Produto','Tipo Produto','ESPEC.','Sub Espec.') if column in main_df]
            product_dim=main_df[product_columns].dropna(subset=['Produto Codigo']).drop_duplicates('Produto Codigo',keep='last')
            order_actual=order_actual.merge(product_dim,on='Produto Codigo',how='left',validate='many_to_one')
        for column in ('Cliente','Produto','Grupo Produto','Subgrupo Produto','Tipo Produto','ESPEC.','Sub Espec.','Segmento Cliente','Tipologia Cliente','UF','Município','Cluster PIVOT'):
            if column in order_actual:
                order_actual[column]=order_actual[column].fillna('Não mapeado').astype(str)
        order_actual=normalize_dimensions(order_actual)
    previous_targets=pd.DataFrame()
    target_cloud_updated=False
    target_path=dataset_path('targets')
    if is_configured():
        try:
            target_payload=download_bytes(object_path=target_path)
            previous_targets=read_targets_workbook(target_payload)
            logging.info('Metas carregadas do workbook privado do Supabase: %s linhas',len(previous_targets))
        except Exception as exc:
            status=getattr(getattr(exc,'response',None),'status_code',None)
            if status != 404:
                logging.warning('Workbook de metas indisponível ou inválido (%s); mantendo carga comercial independente.',type(exc).__name__)
            else:
                legacy_path=os.getenv('SUPABASE_TARGET_LEGACY_PATH','bases/metalforte_metas.csv.gz')
                try:
                    legacy_payload=download_bytes(object_path=legacy_path)
                    previous_targets=pd.read_csv(io.BytesIO(legacy_payload),compression='gzip',low_memory=False)
                    logging.info('Migrando histórico legado de metas (%s linhas) para Excel.',len(previous_targets))
                except Exception as legacy_exc:
                    if getattr(getattr(legacy_exc,'response',None),'status_code',None) != 404:
                        logging.warning('Histórico legado de metas não pôde ser lido (%s).',type(legacy_exc).__name__)
                if previous_targets.empty:
                    # Migração única: se não existir nem XLSX nem snapshot legado,
                    # captura a cobertura atual da fonte GoodData e a grava no Excel.
                    # Depois que o objeto Excel existir, execuções agendadas não
                    # consultam nem sobrescrevem metas no GoodData.
                    try:
                        current_detail=parse_raw(con.raw_report(DETAIL_REPORTS['meta_kg_vendedor_grupo'],offset_from=0,offset_to=0))
                        current_value=parse_raw(con.raw_report(INDICATOR_REPORTS['meta_valor'],offset_from=0,offset_to=0),allow_single_column=True)
                        previous_targets=collect_target_periods(con,current_detail,current_value)
                        logging.info('Migração inicial GoodData → Excel: %s linhas.',len(previous_targets))
                    except Exception as migration_exc:
                        logging.warning('Não foi possível migrar as metas iniciais do GoodData (%s); nenhum arquivo vazio será publicado.',type(migration_exc).__name__,exc_info=True)
                if not previous_targets.empty:
                    workbook_payload=targets_workbook_bytes(previous_targets)
                    try:
                        target_cloud_updated=upload_bytes(
                            workbook_payload,object_path=target_path,
                            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                        )
                        if target_cloud_updated:
                            logging.info('Workbook de metas Excel migrado para o Supabase: %s',target_path)
                    except Exception as upload_exc:
                        logging.warning('Migração do workbook de metas não concluiu (%s).',type(upload_exc).__name__,exc_info=True)
                else:
                    logging.error('Metas não foram migradas: arquivo Excel ausente e nenhum histórico legado disponível. Não publicar arquivo vazio.')
    elif LEGACY_TARGETS.exists():
        try:
            previous_targets=pd.read_csv(LEGACY_TARGETS,compression='gzip',low_memory=False)
        except Exception as exc:
            logging.warning('Arquivo local legado de metas indisponível (%s).',type(exc).__name__)
    elif ACTIVE_TARGETS.exists():
        try:
            previous_targets=read_targets_workbook(ACTIVE_TARGETS.read_bytes())
        except Exception as exc:
            logging.warning('Workbook local de metas indisponível (%s).',type(exc).__name__)
    target_df=previous_targets.copy()
    if len(main_df)<300000: raise ValueError(f'Base consolidada abaixo do mínimo de segurança: {len(main_df):,} linhas')
    if main_df['Data'].notna().mean()<.99: raise ValueError('Cobertura de datas abaixo de 99%.')
    source_total=pd.to_numeric(downloaded['faturamento'].iloc[:,9],errors='coerce').sum(); final_total=main_df['Faturamento'].sum()
    if source_total and abs(final_total/source_total-1)>.0001: raise ValueError('Total de faturamento divergiu na consolidação.')
    classified_revenue=main_df.loc[main_df['Segmento Cliente']!='Não classificado','Faturamento'].sum()
    classification_coverage=classified_revenue/final_total if final_total else 0
    if classification_coverage<.50: raise ValueError(f'Cobertura de classificação de clientes abaixo de 50%: {classification_coverage:.1%}')
    product_scope=main_df.dropna(subset=['Produto Codigo']).drop_duplicates('Produto Codigo')
    product_matrix_coverage=product_scope['Fonte Classificação Produto'].eq('Matriz Ecommerce').mean() if len(product_scope) else 0
    product_spec_coverage=product_scope['ESPEC.'].ne('Não mapeado').mean() if len(product_scope) else 0
    if product_matrix_coverage<.50: raise ValueError(f'Cobertura da matriz de produtos abaixo de 50%: {product_matrix_coverage:.1%}')
    # O portal mantém a série histórica comercial a partir de 2024.
    # Valide a extração completa antes de aplicar o recorte da base publicada.
    rows_before_period=len(main_df)
    main_df=main_df.loc[main_df['Data'].ge(pd.Timestamp('2024-01-01'))].copy()
    if len(main_df)<100000:
        raise ValueError(f'Base de 2024 em diante abaixo do mínimo de segurança: {len(main_df):,}')
    logging.info('Recorte comercial de 2024 em diante: %s de %s linhas; %s anteriores excluídas da publicação.',len(main_df),rows_before_period,rows_before_period-len(main_df))
    final_total=main_df['Faturamento'].sum()
    if ACTIVE.exists(): shutil.copy2(ACTIVE,BACKUP/f'metalforte_base_{stamp}.csv.gz')
    tmp=DATA/'metalforte_base.nova.csv.gz'; main_df.to_csv(tmp,index=False,compression='gzip')
    cloud_updated=upload_file(tmp)
    tmp.replace(ACTIVE)
    if not is_configured() and not target_df.empty:
        target_tmp=DATA/'metalforte_metas.novo.xlsx'
        target_tmp.write_bytes(targets_workbook_bytes(target_df))
        target_tmp.replace(ACTIVE_TARGETS)
    logging.info('Metas preservadas da planilha editável; nenhuma meta é sobrescrita pelo GoodData.')
    stock_df=stock_frames.get('estoque_atual')
    stock_cloud_updated=False
    if stock_df is not None:
        stock_tmp=DATA/'metalforte_estoque.novo.csv.gz'
        stock_df.to_csv(stock_tmp,index=False,compression='gzip')
        stock_path=dataset_path('stock')
        try:
            stock_cloud_updated=upload_file(stock_tmp,object_path=stock_path)
            if stock_cloud_updated or not is_configured(): stock_tmp.replace(ACTIVE_STOCK)
            else: stock_tmp.unlink(missing_ok=True)
        except Exception as exc:
            logging.warning('Publicação de estoque indisponível; mantendo a última base válida: %s',type(exc).__name__,exc_info=True)
            stock_tmp.unlink(missing_ok=True)
    flow=build_flow_timeline(flow_frames)
    # As métricas de pedidos liberados são publicadas apenas quando o Rel.029
    # trouxe linhas para o período; ausência de linhas não deve parecer zero.
    if not released_indicator_rows.empty:
        indicators['pedidos_liberados_valor']=round(float(released_indicator_rows['Valor'].fillna(0).sum()),4)
        indicators['pedidos_liberados_peso']=round(float(released_indicator_rows['Peso'].fillna(0).sum()),4)
    else:
        indicators.pop('pedidos_liberados_valor',None)
        indicators.pop('pedidos_liberados_peso',None)
    flow_cloud_updated=False
    flow_tmp=DATA/'metalforte_fluxo.novo.csv.gz'; flow.to_csv(flow_tmp,index=False,compression='gzip')
    try:
        flow_cloud_updated=upload_file(flow_tmp,object_path=dataset_path('flow'))
        flow_tmp.replace(ACTIVE_FLOW)
    except Exception as exc:
        logging.warning('Publicação da tabela de eventos do funil indisponível: %s',type(exc).__name__)
        flow_tmp.unlink(missing_ok=True)
    orders_cloud_updated=False
    if order_actual is not None and not order_actual.empty:
        orders_tmp=DATA/'metalforte_pedidos_realizado.novo.csv.gz'
        orders_actual_path=dataset_path('orders')
        order_actual.to_csv(orders_tmp,index=False,compression='gzip')
        try:
            orders_cloud_updated=upload_file(orders_tmp,object_path=orders_actual_path)
            orders_tmp.replace(ACTIVE_PEDIDOS_REALIZADO)
        except Exception as exc:
            logging.warning('Publicação da tabela Pedido x Realizado indisponível; mantendo a versão anterior: %s',type(exc).__name__,exc_info=True)
            orders_tmp.unlink(missing_ok=True)
    indicator_sources={**INDICATOR_REPORTS,**FUNNEL_INDICATOR_REPORTS,**{name: report_id for name,(report_id,_hint) in FUNNEL_DETAIL_REPORTS.items()},**LOSS_DETAIL_REPORTS,'pedidos_liberados_detalhe':FUNNEL_DATE_REPORTS['pedidos_liberados_detalhe'],'pedidos_liberados_valor':FUNNEL_DATE_REPORTS['pedidos_liberados_detalhe'],'pedidos_liberados_peso':FUNNEL_DATE_REPORTS['pedidos_liberados_detalhe']}
    INDICATORS.write_text(json.dumps({'atualizado_em':datetime.now().astimezone().isoformat(),'fontes':indicator_sources,'valores':indicators},ensure_ascii=False),encoding='utf-8')
    logging.info('Base ativa substituída: %s linhas',len(main_df))
    current_competence=pd.Timestamp.today().to_period('M').start_time
    current_snapshot=target_df[target_df['Competência']==current_competence] if not target_df.empty else pd.DataFrame(columns=TARGET_COLUMNS)
    meta_start=str(target_df['Competência'].min().date()) if not target_df.empty else None
    meta_end=str(target_df['Competência'].max().date()) if not target_df.empty else None
    result={'status':'ok','atualizado_em':datetime.now().astimezone().isoformat(),'raws':{k:len(v) for k,v in downloaded.items()},'indicadores':indicators,'base_substituida':True,'nuvem_atualizada':cloud_updated,'metas_publicadas':target_cloud_updated,'estoque_publicado':stock_cloud_updated,'estoque_atualizado_nesta_carga':stock_df is not None and (stock_cloud_updated or not is_configured()),'linhas_estoque':len(stock_df) if stock_df is not None else None,'eventos_funil_publicados':flow_cloud_updated,'linhas_eventos_funil':len(flow),'pedido_realizado_publicado':orders_cloud_updated,'linhas_pedido_realizado':len(order_actual) if order_actual is not None else 0,'pedido_realizado_competencia_inicio':str(order_actual['Competência'].min().date()) if order_actual is not None and not order_actual.empty else None,'pedido_realizado_competencia_fim':str(order_actual['Competência'].max().date()) if order_actual is not None and not order_actual.empty else None,'linhas':len(main_df),'ultima_data':str(main_df['Data'].max().date()),'faturamento':round(final_total,2),'meta_competencia':str(current_competence.date()),'meta_linhas':len(current_snapshot),'meta_kg':round(float(current_snapshot['Meta KG'].sum()),2),'meta_valor':round(float(current_snapshot['Meta R$'].sum()),2),'meta_cobertura_inicio':meta_start,'meta_cobertura_fim':meta_end,'cobertura_classificacao_clientes':round(classification_coverage,6),'cobertura_matriz_produtos':round(product_matrix_coverage,6),'cobertura_espec_produtos':round(product_spec_coverage,6),'segmentos_clientes':int(main_df.loc[main_df['Segmento Cliente']!='Não classificado','Segmento Cliente'].nunique()),'tipologias_clientes':int(main_df.loc[main_df['Tipologia Cliente']!='Não classificado','Tipologia Cliente'].nunique())}
    upload_status(result)
    print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__':
    try: main()
    except Exception as exc:
        logging.exception('Falha na atualização'); print(f'ERRO: {exc}',file=sys.stderr); raise
