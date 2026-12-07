"""Relatórios em Excel (.xlsx).

Cada função devolve a pasta de trabalho já montada; a view só entrega o
arquivo. Os valores vão como número de verdade (não texto), para quem abrir
no Excel poder somar e filtrar sem converter nada.
"""

import re
from io import BytesIO

from django.db.models import Count, Prefetch
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from .models import Locacao

FORMATO_REAIS = 'R$ #,##0.00'
FORMATO_DATA = "DD/MM/YYYY"


def _planilha(titulo, cabecalho):
    livro = Workbook()
    folha = livro.active
    folha.title = titulo
    folha.append(cabecalho)
    for celula in folha[1]:
        celula.font = Font(bold=True, color="FFFFFF")
        celula.fill = PatternFill("solid", fgColor="162D63")
    # Cabeçalho fica parado no topo ao rolar
    folha.freeze_panes = "A2"
    return livro, folha


def _adiciona_linha(folha, valores):
    """Acrescenta uma linha de dados, sempre como valor — nunca como fórmula.

    O openpyxl grava como fórmula qualquer texto que comece com "=". Um nome
    de cliente, local ou observação digitado como `=HYPERLINK(...)` viraria
    um link (ou um cálculo) vivo na planilha de quem a abrir. A planilha não
    usa fórmula nenhuma, então tudo que chegou como fórmula volta a ser texto.
    """
    folha.append(valores)
    for celula in folha[folha.max_row]:
        if celula.data_type == "f":
            celula.data_type = "s"


def _acerta_colunas(folha):
    for coluna in folha.columns:
        maior = max(len(str(c.value)) if c.value is not None else 0 for c in coluna)
        folha.column_dimensions[get_column_letter(coluna[0].column)].width = min(maior + 3, 50)
    folha.auto_filter.ref = folha.dimensions


def _formata(folha, coluna, formato):
    for (celula,) in folha.iter_rows(min_row=2, min_col=coluna, max_col=coluna):
        celula.number_format = formato


def em_bytes(livro):
    saida = BytesIO()
    livro.save(saida)
    return saida.getvalue()


def maquinas_locadas(cliente=None, com_contrato=False):
    """Uma linha por máquina em locação ativa, agrupada por cliente.

    O número do contrato só entra para quem pode ver a aba Contratos.
    """
    cabecalho = ["Cliente", "CPF/CNPJ", "INF", "Produto", "Marca", "Modelo",
                 "Nº de série", "Local", "Setor", "Início da locação", "Valor da locação"]
    if com_contrato:
        cabecalho.append("Contrato")
    livro, folha = _planilha("Máquinas locadas", cabecalho)

    locacoes = (
        Locacao.objects.filter(ativa=True)
        .select_related("cliente", "equipamento", "equipamento__produto", "contrato")
        .order_by("cliente__nome", "equipamento__numero_patrimonio")
    )
    if cliente is not None:
        locacoes = locacoes.filter(cliente=cliente)

    for loc in locacoes:
        m = loc.equipamento
        linha = [
            loc.cliente.nome, loc.cliente.documento, f"INF-{m.numero_patrimonio}",
            m.produto.nome if m.produto else "", m.marca, m.modelo,
            m.numero_serie, m.local, m.setor, loc.data_inicio, loc.valor,
        ]
        if com_contrato:
            linha.append(loc.contrato.identificacao if loc.contrato else "")
        _adiciona_linha(folha, linha)

    _formata(folha, 10, FORMATO_DATA)
    _formata(folha, 11, FORMATO_REAIS)
    _acerta_colunas(folha)
    return livro


def equipamentos(maquinas, titulo, com_locacao=False, com_contrato=False):
    """Os equipamentos do filtro da tela, um por linha.

    `com_locacao` acrescenta cliente, início e valor da locação ativa — só
    faz sentido para as locadas (nas outras situações essas colunas sairiam
    vazias). A ficha técnica (processador, memória, armazenamento) só entra
    se alguma máquina da lista tiver ela preenchida.
    """
    maquinas = list(
        maquinas.select_related("produto", "fornecedor")
        # distinct: o filtro por cliente junta as locações e multiplicaria a conta
        .annotate(qtd_manutencoes=Count("manutencoes", distinct=True))
        .prefetch_related(Prefetch(
            "locacoes",
            queryset=Locacao.objects.filter(ativa=True).select_related("cliente", "contrato"),
            to_attr="locacao_ativa_lista",
        ))
        .order_by("produto__nome", "numero_patrimonio")
    )
    com_ficha = any(m.processador or m.memoria_ram or m.armazenamento for m in maquinas)

    colunas = [
        ("INF", lambda m, l: f"INF-{m.numero_patrimonio}", None),
        ("Produto", lambda m, l: m.produto.nome if m.produto else "", None),
        ("Marca", lambda m, l: m.marca, None),
        ("Modelo", lambda m, l: m.modelo, None),
        ("Nº de série", lambda m, l: m.numero_serie, None),
        ("Status", lambda m, l: m.get_status_display(), None),
        ("Local", lambda m, l: m.local, None),
        ("Setor", lambda m, l: m.setor, None),
    ]
    if com_locacao:
        colunas += [
            ("Cliente", lambda m, l: l.cliente.nome if l else "", None),
            ("CPF/CNPJ", lambda m, l: l.cliente.documento if l else "", None),
            ("Início da locação", lambda m, l: l.data_inicio if l else None, FORMATO_DATA),
            ("Valor da locação", lambda m, l: l.valor if l else None, FORMATO_REAIS),
        ]
        if com_contrato:
            colunas.append(
                ("Contrato", lambda m, l: l.contrato.identificacao if l and l.contrato else "", None)
            )
    if com_ficha:
        colunas += [
            ("Processador", lambda m, l: m.processador, None),
            ("Memória RAM", lambda m, l: m.memoria_ram, None),
            ("Armazenamento", lambda m, l: m.armazenamento, None),
        ]
    colunas += [
        ("Fornecedor", lambda m, l: m.fornecedor.nome if m.fornecedor else "", None),
        ("Data de aquisição", lambda m, l: m.data_aquisicao, FORMATO_DATA),
        ("Valor pago", lambda m, l: m.valor_compra, FORMATO_REAIS),
        ("Manutenções", lambda m, l: m.qtd_manutencoes, None),
        ("Observações", lambda m, l: m.observacoes, None),
    ]

    # O Excel recusa \ / ? * [ ] : no nome da aba ("Baixado / Descartado")
    # e corta em 31 letras
    aba = re.sub(r"[\\/?*\[\]:]", "-", titulo)[:31]
    livro, folha = _planilha(aba, [nome for nome, _, _ in colunas])
    for m in maquinas:
        loc = m.locacao_ativa_lista[0] if m.locacao_ativa_lista else None
        _adiciona_linha(folha, [valor(m, loc) for _, valor, _ in colunas])
    for n, (_, _, formato) in enumerate(colunas, start=1):
        if formato:
            _formata(folha, n, formato)
    _acerta_colunas(folha)
    return livro


def _sem_fuso(momento):
    """O Excel não guarda fuso: grava a hora de Maceió, como aparece na tela."""
    from django.utils import timezone
    return timezone.localtime(momento).replace(tzinfo=None) if momento else None


def _nova_folha(livro, titulo, cabecalho):
    folha = livro.create_sheet(titulo)
    folha.append(cabecalho)
    for celula in folha[1]:
        celula.font = Font(bold=True, color="FFFFFF")
        celula.fill = PatternFill("solid", fgColor="162D63")
    folha.freeze_panes = "A2"
    return folha


def dashboard_mensal(dados, cliente=None):
    """O Dashboard Gerencial do mês, com uma aba para cada detalhamento."""
    livro, resumo = _planilha("Resumo", ["Indicador", "Valor"])
    sla = dados["sla"]
    linhas_resumo = [
        ("Período", dados["rotulo"]),
        ("Meses no período", dados["qtd_meses"]),
        ("Cliente", str(cliente) if cliente else "Todos"),
        ("Foto da receita e dos contratos em", dados["referencia"]),
        ("Comparada com", dados["ref_inicio"]),
        ("Faturamento", "Indisponível — o sistema não tem lançamentos de faturamento"),
        ("Lucro operacional", "Indisponível — o sistema não tem despesas cadastradas"),
        ("Receita recorrente (valor mensal dos contratos ativos)", dados["recorrente"]["valor"]),
        ("Receita recorrente na véspera do período", dados["recorrente_anterior"]["valor"]),
        ("Receita de impressão apurada no período (PrintWay)", dados["impressao"]["valor"]),
        ("Contratos ativos", dados["contratos_ativos"]),
        ("Novas contratações (contratos novos + aditivos com aumento)", dados["novas"]["quantidade"]),
        ("Contratos novos", dados["novas"]["contratos"]),
        ("Aditivos com aumento", dados["novas"]["aditivos"]),
        ("Valor das novas contratações (a mais por mês)", dados["novas"]["valor"]),
        ("Contratos cancelados", dados["perdas"]["cancelamentos"]),
        ("Reduções por aditivo", dados["perdas"]["reducoes"]),
        ("Receita perdida (a menos por mês)", dados["perdas"]["valor"]),
        ("Equipamentos instalados", len(dados["movimentos"]["instalados"])),
        ("Equipamentos retirados", len(dados["movimentos"]["retirados"])),
        ("Custo de manutenções registradas", dados["custo_manutencao"] or 0),
        ("Chamados encerrados", sla["qtd_encerrados"]),
        ("Tempo médio de resolução", sla["media_texto"]),
        (f"Encerrados em até {sla['prazo_horas']}h", sla["no_prazo"]),
        ("Encerrados fora do prazo", sla["fora_do_prazo"]),
        ("Cumprimento do SLA (%)",
         round(sla["percentual"], 1) if sla["percentual"] is not None else "Sem chamados encerrados"),
        ("Chamados em aberto no fim do período", sla["qtd_em_aberto"]),
    ]
    for linha in linhas_resumo:
        _adiciona_linha(resumo, list(linha))
    for aviso in dados["avisos"]:
        _adiciona_linha(resumo, ["Aviso", aviso])
    for (celula,) in resumo.iter_rows(min_row=2, min_col=2, max_col=2):
        if hasattr(celula.value, "year"):
            celula.number_format = FORMATO_DATA
        elif hasattr(celula.value, "as_tuple"):
            celula.number_format = FORMATO_REAIS
    _acerta_colunas(resumo)

    def maquinas(titulo, linhas, com_motivo=False):
        cab = ["Data", "Cliente", "INF", "Equipamento", "Marca / modelo",
               "Valor de referência da máquina (não entra na receita)"]
        if com_motivo:
            cab.append("Motivo")
        folha = _nova_folha(livro, titulo, cab)
        for l in linhas:
            valores = [l["data"], l["cliente"], l["inf"], l["equipamento"],
                       l["marca_modelo"], l["valor"]]
            if com_motivo:
                valores.append(l["motivo"])
            _adiciona_linha(folha, valores)
        _formata(folha, 1, FORMATO_DATA)
        _formata(folha, 6, FORMATO_REAIS)
        _acerta_colunas(folha)

    maquinas("Instalados", dados["movimentos"]["instalados"])
    maquinas("Retirados", dados["movimentos"]["retirados"], com_motivo=True)

    tipos = {"contrato": "Contrato novo", "aditivo": "Aditivo",
             "cancelamento": "Cancelamento"}
    for titulo, linhas in (("Novas contratações", dados["novas"]["linhas"]),
                           ("Receita perdida", dados["perdas"]["linhas"])):
        folha = _nova_folha(livro, titulo, [
            "Data", "Tipo", "Cliente", "Descrição / motivo", "Valor mensal antes",
            "Valor mensal depois", "Diferença por mês",
        ])
        for l in linhas:
            tipo = tipos[l["tipo"]]
            if l["tipo"] == "aditivo" and titulo == "Receita perdida":
                tipo = "Redução por aditivo"
            texto = l.get("motivo") if l["tipo"] == "cancelamento" else l["descricao"]
            depois = l.get("novo") if l["tipo"] != "contrato" else l["valor"]
            _adiciona_linha(folha, [l["data"], tipo, l["cliente"], texto or "",
                                    l.get("anterior"), depois, l["valor"]])
        _formata(folha, 1, FORMATO_DATA)
        for coluna in (5, 6, 7):
            _formata(folha, coluna, FORMATO_REAIS)
        _acerta_colunas(folha)

    for titulo, linhas in (("Chamados encerrados", sla["encerrados"]),
                           ("Chamados em aberto", sla["em_aberto"])):
        folha = _nova_folha(livro, titulo, [
            "OS", "Cliente", "Equipamento", "Técnico", "Abertura", "Encerramento",
            "Tempo", "Situação",
        ])
        for l in linhas:
            situacao = ("No prazo" if l["no_prazo"] else "Fora do prazo") if l["encerrado_em"] \
                else ("Aberto — atrasado" if not l["no_prazo"] else "Aberto")
            _adiciona_linha(folha, [
                l["numero"], l["cliente"], l["equipamento"], l["tecnico"],
                _sem_fuso(l["aberto_em"]), _sem_fuso(l["encerrado_em"]),
                l["tempo_texto"], situacao,
            ])
        _formata(folha, 5, "DD/MM/YYYY HH:MM")
        _formata(folha, 6, "DD/MM/YYYY HH:MM")
        _acerta_colunas(folha)

    return livro
