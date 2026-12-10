"""Views de dashboard_gerencial (extraído de views.py)."""

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.utils import timezone
from django.utils.text import slugify

from .. import dashboard as painel_gerencial
from .. import planilhas as planilhas_excel

from ._comuns import _entrega_planilha, _registra_acesso

from ..models import (
    AcessoRegistrado,
    Cliente,
)

from ..permissoes import (
    VER_DASHBOARD,
    exige_area,
)

def _le_mes(texto):
    """'2026-11' -> (2026, 11); None se não for um mês válido."""
    try:
        ano, mes = (int(parte) for parte in texto.split("-"))
    except ValueError:
        return None
    if 1 <= mes <= 12 and 2000 <= ano <= 2100:
        return ano, mes
    return None


def _filtros_dashboard(request):
    """Período (?de=2026-06&ate=2026-11; padrão: o mês atual) e cliente.

    `?mes=2026-11` (um mês só) continua valendo para links antigos.
    """
    hoje = timezone.localdate()
    atual = (hoje.year, hoje.month)
    unico = _le_mes(request.GET.get("mes", ""))
    de = _le_mes(request.GET.get("de", "")) or unico
    ate = _le_mes(request.GET.get("ate", "")) or unico or de or atual
    de = de or ate
    de, ate, aviso = painel_gerencial.periodo_valido(de, ate, hoje)
    cliente = None
    if request.GET.get("cliente", "").isdigit():
        cliente = Cliente.objects.filter(pk=request.GET["cliente"]).first()
    return de, ate, cliente, aviso


def _mes_texto(ano_mes):
    return f"{ano_mes[0]:04d}-{ano_mes[1]:02d}"


def _desloca(ano_mes, meses):
    total = ano_mes[0] * 12 + (ano_mes[1] - 1) + meses
    return total // 12, total % 12 + 1


@login_required
@exige_area(VER_DASHBOARD)
def dashboard(request):
    de, ate, cliente, aviso = _filtros_dashboard(request)
    dados = painel_gerencial.montar(de, ate, cliente)
    hoje = timezone.localdate()
    atual = (hoje.year, hoje.month)
    tamanho = dados["qtd_meses"]

    def link(novo_de, novo_ate):
        partes = [f"de={_mes_texto(novo_de)}", f"ate={_mes_texto(novo_ate)}"]
        if cliente:
            partes.append(f"cliente={cliente.pk}")
        return "?" + "&".join(partes)

    # ‹ › andam o período inteiro para trás/frente, mantendo o tamanho
    seguinte_ate = _desloca(ate, tamanho)
    contexto = {
        "d": dados,
        "cliente": cliente,
        "clientes": Cliente.objects.order_by("nome"),
        "de_valor": _mes_texto(de),
        "ate_valor": _mes_texto(ate),
        "mes_atual_valor": _mes_texto(atual),
        "link_anterior": link(_desloca(de, -tamanho), _desloca(ate, -tamanho)),
        "link_seguinte": (
            link(_desloca(de, tamanho), seguinte_ate) if seguinte_ate <= atual else ""
        ),
        # Atalhos: os últimos N meses, terminando no mês atual
        "atalhos": [
            (rotulo, link(_desloca(atual, 1 - n), atual), tamanho == n and ate == atual)
            for rotulo, n in (("Este mês", 1), ("3 meses", 3), ("6 meses", 6), ("12 meses", 12))
        ],
        "aviso_periodo": aviso,
        "atualizado_em": timezone.localtime(),
        "query": request.GET.urlencode(),
    }
    return render(request, "inventario/dashboard.html", contexto)


@login_required
@exige_area(VER_DASHBOARD)
def dashboard_excel(request):
    de, ate, cliente, _aviso = _filtros_dashboard(request)
    dados = painel_gerencial.montar(de, ate, cliente)
    nome = f"dashboard-{_mes_texto(de)}"
    if de != ate:
        nome += f"-a-{_mes_texto(ate)}"
    if cliente:
        nome += "-" + slugify(cliente.nome)
    descricao = f"{_mes_texto(de)}" + (f" a {_mes_texto(ate)}" if de != ate else "")
    if cliente:
        descricao += f" — {cliente.nome}"
    _registra_acesso(request, AcessoRegistrado.Acao.DASHBOARD_EXCEL, descricao)
    return _entrega_planilha(planilhas_excel.dashboard_mensal(dados, cliente), nome)
