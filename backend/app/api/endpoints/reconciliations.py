from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.models.company import Empresa
from app.models.reconciliation import Conciliacao
from app.services.reconciliation import ReconciliationService

router = APIRouter()

@router.get("/{empresa_id}/historico")
def get_historico(empresa_id: str, db: Session = Depends(get_db)):
    from sqlalchemy import func, case
    
    # Single query that gets both totals and status breakdown
    breakdown_raw = (
        db.query(
            Conciliacao.periodo,
            Conciliacao.status,
            func.count(Conciliacao.id).label("cnt"),
            func.max(Conciliacao.created_at).label("last_run"),
        )
        .filter(Conciliacao.empresa_id == empresa_id)
        .group_by(Conciliacao.periodo, Conciliacao.status)
        .all()
    )

    # Merge in Python: group by periodo
    period_map = {}
    for row in breakdown_raw:
        if row.periodo not in period_map:
            period_map[row.periodo] = {
                "periodo": row.periodo,
                "total": 0,
                "ok": 0,
                "faltante": 0,
                "divergente": 0,
                "ignorada": 0,
                "nao_atribuida": 0,
                "last_run": None,
            }
        entry = period_map[row.periodo]
        entry["total"] += row.cnt
        status_key = {
            "OK": "ok",
            "FALTANTE": "faltante",
            "DIVERGENTE": "divergente",
            "IGNORADA_POR_REGRA": "ignorada",
            "NAO_ATRIBUIDA": "nao_atribuida",
        }.get(row.status)
        if status_key:
            entry[status_key] += row.cnt
        if row.last_run and (entry["last_run"] is None or row.last_run > entry["last_run"]):
            entry["last_run"] = row.last_run

    # Sort by most recent and format
    history = sorted(period_map.values(), key=lambda x: x["last_run"] or "", reverse=True)
    for h in history:
        h["last_run"] = h["last_run"].isoformat() if h["last_run"] else None
        
    return history

@router.post("")
def run_reconciliation(empresa_id: str, periodo: str, sync_sieg: bool = False, db: Session = Depends(get_db)):
    empresa = db.query(Empresa).filter(Empresa.id == empresa_id).first()
    if not empresa:
        raise HTTPException(status_code=404, detail="Empresa não encontrada")

    if sync_sieg:
        from app.services.sieg_connector import SiegConnector
        from app.services.xml_parser import XMLParser
        from app.models.xml import DocumentoXML
        import base64
        
        sieg = SiegConnector()
        sieg_result = sieg.sync_documents(empresa.cnpj, periodo)
        
        if sieg_result.get("status") == "error":
            raise HTTPException(status_code=400, detail=sieg_result.get("message", "Erro na API da SIEG"))
        
        if sieg_result.get("status") == "success":
            for xml_b64 in sieg_result.get("xmls", []):
                try:
                    xml_bytes = base64.b64decode(xml_b64)
                    parsed = XMLParser.parse(xml_bytes)
                    
                    # Upsert by chave_nfe
                    existing = db.query(DocumentoXML).filter(DocumentoXML.chave_nfe == parsed["chave_nfe"]).first()
                    if existing:
                        for k, v in parsed.items():
                            setattr(existing, k, v)
                        existing.origem = "SIEG"
                    else:
                        new_xml = DocumentoXML(
                            empresa_id=empresa_id,
                            origem="SIEG",
                            **parsed
                        )
                        db.add(new_xml)
                except Exception as e:
                    print(f"Erro ao parsear XML do Sieg: {e}")
            db.commit()

    try:
        # Clear previous reconciliations for the period
        db.query(Conciliacao).filter(
            Conciliacao.empresa_id == empresa_id,
            Conciliacao.periodo == periodo
        ).delete(synchronize_session=False)

        # Run synchronously for MVP simplicity, or could be enqueued
        svc = ReconciliationService(db, empresa_id, periodo)
        results = svc.run()

        docs_to_insert = []
        for r in results:
            docs_to_insert.append(Conciliacao(
                empresa_id=empresa_id,
                periodo=periodo,
                **r
            ))
        if docs_to_insert:
            db.bulk_save_objects(docs_to_insert)
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Erro na conciliação: {str(e)}")

    warning = None
    if sync_sieg and 'sieg_result' in locals():
        if sieg_result.get("downloaded_count", 0) == 0 and "Nenhum documento" in sieg_result.get("message", ""):
            warning = "Nenhum XML foi localizado na SIEG. Verifique se o Certificado A1 está cadastrado no painel deles."

    return {"message": "Conciliação executada com sucesso", "total_registros": len(results), "warning": warning}

def get_faltantes_stream(empresa_id: str, db: Session):
    """Notas realmente NÃO escrituradas, consolidadas de todos os períodos.

    A conciliação é mensal: ela compara o XML apenas com o SPED daquele mês.
    Assim, uma nota emitida em janeiro mas escriturada no SPED de fevereiro
    fica marcada como FALTANTE em janeiro. Para o relatório consolidado isso
    seria um falso positivo. Aqui fazemos a releitura GLOBAL: partimos dos
    FALTANTE, mas descartamos os que foram escriturados em QUALQUER mês do
    SPED (casados por chave) ou que a conciliação já casou (OK) em algum
    período. Sobra só o que de fato não foi escriturado em nenhum mês."""
    from app.models.xml import DocumentoXML
    from app.models.sped import DocumentoSped
    from sqlalchemy import exists, and_
    from sqlalchemy.orm import aliased

    # Nota escriturada em QUALQUER período (SPED não cancelado), casada por chave.
    escriturada_no_sped = exists().where(and_(
        DocumentoSped.empresa_id == empresa_id,
        DocumentoSped.chave_nfe == DocumentoXML.chave_nfe,
        DocumentoSped.chave_nfe.isnot(None),
        ~DocumentoSped.cod_sit.in_(('02', '03', '04', '05')),
    ))

    # Mesma nota (XML) já conciliada com sucesso em algum período — cobre
    # também os matches por composto (modelo/série/número/CNPJ) que a
    # conciliação resolveu quando o SPED não trazia a chave.
    conc_ok = aliased(Conciliacao)
    ja_conciliada = exists().where(and_(
        conc_ok.documento_fiscal_id == Conciliacao.documento_fiscal_id,
        conc_ok.status != "FALTANTE",
    ))

    query = db.query(
        Conciliacao.periodo, Conciliacao.observacao,
        DocumentoXML.chave_nfe, DocumentoXML.cnpj_emitente, DocumentoXML.cnpj_destinatario,
        DocumentoXML.modelo, DocumentoXML.serie, DocumentoXML.numero,
        DocumentoXML.data_emissao, DocumentoXML.valor_total,
        DocumentoXML.situacao, DocumentoXML.origem
    )\
        .join(DocumentoXML, Conciliacao.documento_fiscal_id == DocumentoXML.id)\
        .filter(
            Conciliacao.empresa_id == empresa_id,
            Conciliacao.status == "FALTANTE",
            ~escriturada_no_sped,
            ~ja_conciliada,
        )\
        .order_by(Conciliacao.periodo.desc(), DocumentoXML.data_emissao.desc())

    seen = set()
    for row in query.yield_per(2000):
        # Dedup: a mesma nota não deve aparecer mais de uma vez no consolidado.
        dedup_key = row.chave_nfe or f"{row.modelo}-{row.serie}-{row.numero}-{row.cnpj_emitente}"
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        yield {
            "periodo": row.periodo,
            "chave_nfe": row.chave_nfe,
            "cnpj_emitente": row.cnpj_emitente,
            "cnpj_destinatario": row.cnpj_destinatario,
            "modelo": row.modelo,
            "serie": row.serie,
            "numero": row.numero,
            "data_emissao": row.data_emissao.strftime("%d/%m/%Y") if row.data_emissao else None,
            "valor_xml": float(row.valor_total) if row.valor_total else None,
            "situacao_nota": row.situacao,
            "origem_documento": row.origem,
            "observacao": row.observacao,
        }

@router.get("/{empresa_id}/faltantes/exportar.xlsx")
def export_faltantes_excel(empresa_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Relatório consolidado: todas as notas faltantes (XML não encontrado no
    SPED) de todos os períodos já conciliados da empresa, num único Excel."""
    from fastapi.responses import FileResponse
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    import tempfile, os

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx")
    tmp.close()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Faltantes"

    headers = [
        "Período", "Chave da NF-e", "CNPJ emitente", "CNPJ destinatário",
        "Modelo", "Série", "Número", "Data de emissão", "Valor no XML",
        "Situação da nota", "Origem do documento", "Observação do sistema"
    ]
    ws.append(headers)

    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = header_alignment

    row_idx = 2
    for row in get_faltantes_stream(empresa_id, db):
        ws.append([
            row.get("periodo"), row.get("chave_nfe"), row.get("cnpj_emitente"),
            row.get("cnpj_destinatario"), row.get("modelo"), row.get("serie"),
            row.get("numero"), row.get("data_emissao"), row.get("valor_xml"),
            row.get("situacao_nota"), row.get("origem_documento"), row.get("observacao")
        ])
        for col, val in enumerate(ws[row_idx], 1):
            val.alignment = Alignment(vertical="center")
            if col == 9:  # Valor no XML
                val.number_format = '#,##0.00'
        row_idx += 1

    for col in ws.columns:
        max_length = 0
        column = col[0].column_letter
        for cell in col:
            try:
                if len(str(cell.value)) > max_length:
                    max_length = len(str(cell.value))
            except Exception:
                pass
        ws.column_dimensions[column].width = min((max_length + 2), 40)

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions

    wb.save(tmp.name)
    background_tasks.add_task(os.remove, tmp.name)

    return FileResponse(
        path=tmp.name,
        filename=f"faltantes_consolidado_{empresa_id}.xlsx",
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )

def _fmt_brl(value):
    """Formata número no padrão R$ 1.234,56."""
    if value is None:
        return "-"
    s = f"{float(value):,.2f}"
    return "R$ " + s.replace(",", "X").replace(".", ",").replace("X", ".")

@router.get("/{empresa_id}/faltantes/exportar.pdf")
def export_faltantes_pdf(empresa_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Relatório consolidado em PDF: todas as notas faltantes (XML não
    encontrado no SPED) de todos os períodos já conciliados da empresa."""
    from fastapi.responses import FileResponse
    from datetime import datetime
    import tempfile, os
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.units import mm
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

    empresa = db.query(Empresa).filter(Empresa.id == empresa_id).first()
    if not empresa:
        raise HTTPException(status_code=404, detail="Empresa não encontrada")

    # Paleta (consistente com o tema do app)
    DARK = colors.HexColor("#1E293B")
    GOLD = colors.HexColor("#C8A24B")
    ZEBRA = colors.HexColor("#F3F4F6")
    MUTED = colors.HexColor("#64748B")

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("t", parent=styles["Title"], fontSize=16, textColor=DARK, spaceAfter=2)
    sub_style = ParagraphStyle("s", parent=styles["Normal"], fontSize=10, textColor=MUTED, spaceAfter=1)
    cell_style = ParagraphStyle("c", parent=styles["Normal"], fontSize=6.5, leading=8)
    cellc_style = ParagraphStyle("cc", parent=cell_style, alignment=1)
    head_style = ParagraphStyle("h", parent=styles["Normal"], fontSize=7, leading=8,
                                textColor=colors.white, fontName="Helvetica-Bold", alignment=1)

    col_headers = ["Período", "Chave da NF-e", "CNPJ emitente", "Mod.", "Série",
                   "Número", "Emissão", "Valor (R$)", "Situação"]
    data = [[Paragraph(h, head_style) for h in col_headers]]

    total_count = 0
    total_valor = 0.0
    for row in get_faltantes_stream(empresa_id, db):
        total_count += 1
        if row.get("valor_xml"):
            total_valor += float(row["valor_xml"])
        data.append([
            Paragraph(str(row.get("periodo") or "-"), cellc_style),
            Paragraph(str(row.get("chave_nfe") or "-"), cell_style),
            Paragraph(str(row.get("cnpj_emitente") or "-"), cell_style),
            Paragraph(str(row.get("modelo") or "-"), cellc_style),
            Paragraph(str(row.get("serie") or "-"), cellc_style),
            Paragraph(str(row.get("numero") or "-"), cellc_style),
            Paragraph(str(row.get("data_emissao") or "-"), cellc_style),
            Paragraph(_fmt_brl(row.get("valor_xml")), ParagraphStyle("r", parent=cell_style, alignment=2)),
            Paragraph(str(row.get("situacao_nota") or "-"), cellc_style),
        ])

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
    tmp.close()

    doc = SimpleDocTemplate(
        tmp.name, pagesize=landscape(A4),
        leftMargin=12 * mm, rightMargin=12 * mm, topMargin=12 * mm, bottomMargin=14 * mm,
        title="Relatório de Notas Faltantes",
    )

    elements = [
        Paragraph("Relatório de Notas Faltantes", title_style),
        Paragraph(f"{empresa.razao_social} &nbsp;·&nbsp; CNPJ {empresa.cnpj}" + (f" &nbsp;·&nbsp; {empresa.uf}" if empresa.uf else ""), sub_style),
        Paragraph("Notas com XML na base que não foram escrituradas em nenhum mês do SPED (releitura de todos os períodos conciliados).", sub_style),
        Paragraph(f"Gerado em {datetime.now().strftime('%d/%m/%Y às %H:%M')} &nbsp;·&nbsp; <b>{total_count}</b> nota(s) &nbsp;·&nbsp; Valor total: <b>{_fmt_brl(total_valor)}</b>", sub_style),
        Spacer(1, 6 * mm),
    ]

    if total_count == 0:
        elements.append(Paragraph("Nenhuma nota faltante encontrada para esta empresa.", cell_style))
    else:
        # larguras (soma ~ 273mm úteis em A4 paisagem com margens)
        col_widths = [16 * mm, 92 * mm, 30 * mm, 11 * mm, 12 * mm, 22 * mm, 20 * mm, 28 * mm, 22 * mm]
        table = Table(data, colWidths=col_widths, repeatRows=1)
        style = [
            ("BACKGROUND", (0, 0), (-1, 0), DARK),
            ("LINEBELOW", (0, 0), (-1, 0), 1.2, GOLD),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#E2E8F0")),
        ]
        for i in range(1, len(data)):
            if i % 2 == 0:
                style.append(("BACKGROUND", (0, i), (-1, i), ZEBRA))
        table.setStyle(TableStyle(style))
        elements.append(table)

    def _footer(canvas, doc_):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(MUTED)
        canvas.drawString(12 * mm, 7 * mm, "FiscalMatch · Relatório de notas faltantes")
        canvas.drawRightString(landscape(A4)[0] - 12 * mm, 7 * mm, f"Página {doc_.page}")
        canvas.restoreState()

    doc.build(elements, onFirstPage=_footer, onLaterPages=_footer)
    background_tasks.add_task(os.remove, tmp.name)

    return FileResponse(
        path=tmp.name,
        filename=f"faltantes_consolidado_{empresa_id}.pdf",
        media_type="application/pdf",
    )

def _escrituracao_outros_periodos(db: Session, empresa_id: str, periodo: str, chaves):
    """Para as chaves informadas, retorna {chave: "2026-02, 2026-03"} com os
    períodos do SPED (diferentes de `periodo`, não cancelados) em que a nota
    foi de fato escriturada. Serve para sinalizar lançamentos extemporâneos
    (nota faltante no mês de emissão, porém escriturada em outro mês)."""
    from app.models.sped import DocumentoSped, ArquivoSped
    chaves = [c for c in set(chaves) if c]
    if not chaves:
        return {}
    mapa = {}
    CHUNK = 1000
    for i in range(0, len(chaves), CHUNK):
        sub = chaves[i:i + CHUNK]
        rows = db.query(DocumentoSped.chave_nfe, ArquivoSped.periodo)\
            .join(ArquivoSped, DocumentoSped.arquivo_sped_id == ArquivoSped.id)\
            .filter(
                DocumentoSped.empresa_id == empresa_id,
                DocumentoSped.chave_nfe.in_(sub),
                ArquivoSped.periodo != periodo,
                ~DocumentoSped.cod_sit.in_(('02', '03', '04', '05')),
            ).distinct().all()
        for chave, per in rows:
            mapa.setdefault(chave, set()).add(per)
    return {k: ", ".join(sorted(v)) for k, v in mapa.items()}

@router.get("/{empresa_id}/{periodo}/relatorio")
def get_relatorio(empresa_id: str, periodo: str, status: str = None, limit: int = None, db: Session = Depends(get_db)):
    from app.models.xml import DocumentoXML
    from app.models.sped import DocumentoSped

    query = db.query(Conciliacao, DocumentoXML, DocumentoSped)\
        .outerjoin(DocumentoXML, Conciliacao.documento_fiscal_id == DocumentoXML.id)\
        .outerjoin(DocumentoSped, Conciliacao.documento_sped_id == DocumentoSped.id)\
        .filter(
            Conciliacao.empresa_id == empresa_id,
            Conciliacao.periodo == periodo
        )

    if status and status != 'ALL':
        query = query.filter(Conciliacao.status == status)

    # Order by status, then created_at to have a consistent order
    query = query.order_by(Conciliacao.status.desc(), Conciliacao.created_at.desc())

    if limit is not None:
        query = query.limit(limit)

    records = query.all()

    # Para os faltantes, verifica se a nota foi escriturada em outro período.
    faltante_chaves = [xml.chave_nfe for (r, xml, sped) in records
                       if r.status == "FALTANTE" and xml and xml.chave_nfe]
    fora_map = _escrituracao_outros_periodos(db, empresa_id, periodo, faltante_chaves)

    report = []
    for r, xml, sped in records:
        fora = fora_map.get(xml.chave_nfe) if (r.status == "FALTANTE" and xml and xml.chave_nfe) else None
        report.append({
            "id": str(r.id),
            "status": r.status,
            "chave_nfe": xml.chave_nfe if xml else (sped.chave_nfe if sped else None),
            "cnpj_emitente": xml.cnpj_emitente if xml else (sped.cnpj_part if sped else None),
            "cnpj_destinatario": xml.cnpj_destinatario if xml else None,
            "nome_participante": sped.nome_part if sped else None,
            "modelo": xml.modelo if xml else (sped.modelo if sped else None),
            "serie": xml.serie if xml else (sped.serie if sped else None),
            "numero": xml.numero if xml else (sped.numero if sped else None),
            "data_emissao": xml.data_emissao.strftime("%d/%m/%Y") if xml and xml.data_emissao else (sped.data_doc.strftime("%d/%m/%Y") if sped and sped.data_doc else None),
            "data_entrada_saida": sped.data_entrada_saida.strftime("%d/%m/%Y") if sped and sped.data_entrada_saida else None,
            "valor_xml": float(xml.valor_total) if xml and xml.valor_total else None,
            "valor_sped": float(sped.valor_doc) if sped and sped.valor_doc else None,
            "diferenca": r.diferencas_json,
            "situacao_nota": xml.situacao if xml else (sped.cod_sit if sped else None),
            "origem_documento": xml.origem if xml else None,
            "observacao": r.observacao,
            "escriturada_fora_periodo": fora,
        })

    return report

@router.get("/{empresa_id}/{periodo}/exportar.xlsx")
def export_excel(empresa_id: str, periodo: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    from fastapi.responses import FileResponse
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    import tempfile, json, os
    
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx")
    tmp.close()
    
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Conciliação"
    
    headers = [
        "Status da conciliação", "Chave da NF-e", "CNPJ emitente", "CNPJ destinatário",
        "Nome do participante", "Modelo", "Série", "Número", "Data de emissão",
        "Data de entrada/saída", "Valor no XML", "Valor no SPED", "Diferença",
        "Situação da nota", "Origem do documento", "Observação do sistema",
        "Escriturada fora do período"
    ]
    ws.append(headers)
    
    # Estilizar cabeçalho
    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    
    for col_idx, cell in enumerate(ws[1], 1):
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = header_alignment
    
    row_idx = 2
    for row in get_relatorio_stream(empresa_id, periodo, db):
        diferenca = row.get("diferenca")
        if isinstance(diferenca, dict) or isinstance(diferenca, list):
            diferenca = json.dumps(diferenca, ensure_ascii=False)
            
        valor_xml = row.get("valor_xml")
        valor_sped = row.get("valor_sped")
        
        ws.append([
            row.get("status"), row.get("chave_nfe"), row.get("cnpj_emitente"), row.get("cnpj_destinatario"),
            row.get("nome_participante"), row.get("modelo"), row.get("serie"), row.get("numero"),
            row.get("data_emissao"), row.get("data_entrada_saida"), valor_xml,
            valor_sped, diferenca, row.get("situacao_nota"),
            row.get("origem_documento"), row.get("observacao"), row.get("escriturada_fora_periodo")
        ])
        
        # Formatar células da linha atual
        for col, val in enumerate(ws[row_idx], 1):
            val.alignment = Alignment(vertical="center")
            
            # Colunas de valor (K e L -> 11 e 12)
            if col in (11, 12):
                val.number_format = '#,##0.00'
        
        row_idx += 1
        
    # Auto-ajustar largura das colunas
    for col in ws.columns:
        max_length = 0
        column = col[0].column_letter
        for cell in col:
            try:
                if len(str(cell.value)) > max_length:
                    max_length = len(str(cell.value))
            except:
                pass
        adjusted_width = min((max_length + 2), 40) # limite máximo de 40 para não ficar gigante
        ws.column_dimensions[column].width = adjusted_width
        
    ws.auto_filter.ref = ws.dimensions
        
    wb.save(tmp.name)
    background_tasks.add_task(os.remove, tmp.name)
    
    return FileResponse(
        path=tmp.name, 
        filename=f"conciliacao_{periodo}.xlsx", 
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )

def get_relatorio_stream(empresa_id: str, periodo: str, db: Session):
    from app.models.xml import DocumentoXML
    from app.models.sped import DocumentoSped
    
    query = db.query(
        Conciliacao.id, Conciliacao.status, Conciliacao.diferencas_json, Conciliacao.observacao,
        DocumentoXML.chave_nfe.label("xml_chave_nfe"), DocumentoXML.cnpj_emitente.label("xml_cnpj_emitente"),
        DocumentoXML.cnpj_destinatario.label("xml_cnpj_destinatario"), DocumentoXML.modelo.label("xml_modelo"),
        DocumentoXML.serie.label("xml_serie"), DocumentoXML.numero.label("xml_numero"),
        DocumentoXML.data_emissao.label("xml_data_emissao"), DocumentoXML.valor_total.label("xml_valor_total"),
        DocumentoXML.situacao.label("xml_situacao"), DocumentoXML.origem.label("xml_origem"),
        DocumentoSped.chave_nfe.label("sped_chave_nfe"), DocumentoSped.cnpj_part.label("sped_cnpj_part"),
        DocumentoSped.nome_part.label("sped_nome_part"), DocumentoSped.modelo.label("sped_modelo"),
        DocumentoSped.serie.label("sped_serie"), DocumentoSped.numero.label("sped_numero"),
        DocumentoSped.data_doc.label("sped_data_doc"), DocumentoSped.data_entrada_saida.label("sped_data_es"),
        DocumentoSped.valor_doc.label("sped_valor_doc"), DocumentoSped.cod_sit.label("sped_cod_sit")
    )\
        .outerjoin(DocumentoXML, Conciliacao.documento_fiscal_id == DocumentoXML.id)\
        .outerjoin(DocumentoSped, Conciliacao.documento_sped_id == DocumentoSped.id)\
        .filter(
            Conciliacao.empresa_id == empresa_id,
            Conciliacao.periodo == periodo
        )

    # Sinalização de lançamento extemporâneo: para as notas faltantes do
    # período, descobre se foram escrituradas em outro mês do SPED.
    faltante_chaves = [c[0] for c in db.query(DocumentoXML.chave_nfe)
                       .join(Conciliacao, Conciliacao.documento_fiscal_id == DocumentoXML.id)
                       .filter(
                           Conciliacao.empresa_id == empresa_id,
                           Conciliacao.periodo == periodo,
                           Conciliacao.status == "FALTANTE",
                           DocumentoXML.chave_nfe.isnot(None),
                       ).all()]
    fora_map = _escrituracao_outros_periodos(db, empresa_id, periodo, faltante_chaves)

    for row in query.yield_per(2000):
        yield {
            "status": row.status,
            "chave_nfe": row.xml_chave_nfe or row.sped_chave_nfe,
            "cnpj_emitente": row.xml_cnpj_emitente or row.sped_cnpj_part,
            "cnpj_destinatario": row.xml_cnpj_destinatario,
            "nome_participante": row.sped_nome_part,
            "modelo": row.xml_modelo or row.sped_modelo,
            "serie": row.xml_serie or row.sped_serie,
            "numero": row.xml_numero or row.sped_numero,
            "data_emissao": row.xml_data_emissao.strftime("%d/%m/%Y") if row.xml_data_emissao else (row.sped_data_doc.strftime("%d/%m/%Y") if row.sped_data_doc else None),
            "data_entrada_saida": row.sped_data_es.strftime("%d/%m/%Y") if row.sped_data_es else None,
            "valor_xml": float(row.xml_valor_total) if row.xml_valor_total else None,
            "valor_sped": float(row.sped_valor_doc) if row.sped_valor_doc else None,
            "diferenca": row.diferencas_json,
            "situacao_nota": row.xml_situacao or row.sped_cod_sit,
            "origem_documento": row.xml_origem,
            "observacao": row.observacao,
            "escriturada_fora_periodo": (fora_map.get(row.xml_chave_nfe) if row.status == "FALTANTE" else None),
        }

@router.get("/{empresa_id}/{periodo}/exportar.csv")
def export_csv(empresa_id: str, periodo: str, db: Session = Depends(get_db)):
    import csv, io, json
    
    def iter_csv():
        output = io.StringIO()
        headers = [
            "Status da conciliação", "Chave da NF-e", "CNPJ emitente", "CNPJ destinatário",
            "Nome do participante", "Modelo", "Série", "Número", "Data de emissão",
            "Data de entrada/saída", "Valor no XML", "Valor no SPED", "Diferença",
            "Situação da nota", "Origem do documento", "Observação do sistema",
            "Escriturada fora do período"
        ]
        writer = csv.DictWriter(output, fieldnames=headers)
        writer.writeheader()
        yield output.getvalue()
        output.seek(0)
        output.truncate(0)
        
        for row in get_relatorio_stream(empresa_id, periodo, db):
            diferenca = row.get("diferenca")
            if isinstance(diferenca, dict) or isinstance(diferenca, list):
                diferenca = json.dumps(diferenca, ensure_ascii=False)
                
            mapped_row = {
                "Status da conciliação": row.get("status"),
                "Chave da NF-e": row.get("chave_nfe"),
                "CNPJ emitente": row.get("cnpj_emitente"),
                "CNPJ destinatário": row.get("cnpj_destinatario"),
                "Nome do participante": row.get("nome_participante"),
                "Modelo": row.get("modelo"),
                "Série": row.get("serie"),
                "Número": row.get("numero"),
                "Data de emissão": row.get("data_emissao"),
                "Data de entrada/saída": row.get("data_entrada_saida"),
                "Valor no XML": row.get("valor_xml"),
                "Valor no SPED": row.get("valor_sped"),
                "Diferença": diferenca,
                "Situação da nota": row.get("situacao_nota"),
                "Origem do documento": row.get("origem_documento"),
                "Observação do sistema": row.get("observacao"),
                "Escriturada fora do período": row.get("escriturada_fora_periodo"),
            }
            writer.writerow(mapped_row)
            yield output.getvalue()
            output.seek(0)
            output.truncate(0)
            
    headers = {'Content-Disposition': f'attachment; filename="conciliacao_{periodo}.csv"'}
    return StreamingResponse(iter_csv(), headers=headers, media_type='text/csv')

@router.get("/{empresa_id}/auditoria/xml")
def auditoria_xml(empresa_id: str, mes: str, db: Session = Depends(get_db)):
    """
    Relatório Reverso: Busca todos os XMLs de um determinado mês e verifica
    em quais períodos do SPED eles foram efetivamente escriturados.
    """
    from sqlalchemy import func
    from app.models.xml import DocumentoXML
    
    # Busca todos os XMLs emitidos no mês
    xmls = db.query(DocumentoXML).filter(
        DocumentoXML.empresa_id == empresa_id,
        func.to_char(DocumentoXML.data_emissao, 'YYYY-MM') == mes
    ).all()
    
    # Para cada XML, vamos ver se ele tem alguma conciliação com documento_sped_id não nulo
    xml_ids = [xml.id for xml in xmls]
    
    conciliacoes = db.query(Conciliacao).filter(
        Conciliacao.documento_fiscal_id.in_(xml_ids),
        Conciliacao.documento_sped_id.isnot(None)
    ).all()
    
    # Agrupa períodos escriturados por XML
    escriturados_map = {}
    for c in conciliacoes:
        if c.documento_fiscal_id not in escriturados_map:
            escriturados_map[c.documento_fiscal_id] = []
        if c.periodo not in escriturados_map[c.documento_fiscal_id]:
            escriturados_map[c.documento_fiscal_id].append({
                "periodo": c.periodo,
                "status": c.status
            })
            
    report = []
    for xml in xmls:
        speds_encontrados = escriturados_map.get(xml.id, [])
        
        report.append({
            "id": str(xml.id),
            "chave_nfe": xml.chave_nfe,
            "numero": xml.numero,
            "serie": xml.serie,
            "data_emissao": xml.data_emissao.strftime("%d/%m/%Y %H:%M") if xml.data_emissao else None,
            "valor": float(xml.valor_total) if xml.valor_total else 0.0,
            "situacao_sefaz": xml.situacao,
            "escriturado": len(speds_encontrados) > 0,
            "speds_encontrados": speds_encontrados
        })
        
    return {
        "mes": mes,
        "total_xmls": len(xmls),
        "total_escriturados": sum(1 for r in report if r["escriturado"]),
        "total_nao_escriturados": sum(1 for r in report if not r["escriturado"]),
        "detalhes": report
    }
