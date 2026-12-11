"""Views de planilhas (extraído de views.py)."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.text import slugify

from .. import planilhas as planilhas_excel

from ._comuns import _entrega_planilha, _equipamentos_filtrados, _registra_acesso

from ..models import (
    AcessoRegistrado,
    Cliente,
    Equipamento,
)

from ..permissoes import pode_ver_contratos

@login_required
def planilha_maquinas_locadas(request):
    """Todas as máquinas locadas hoje, ou só as de um cliente (?cliente=)."""
    cliente = None
    if request.GET.get("cliente", "").isdigit():
        cliente = get_object_or_404(Cliente, pk=request.GET["cliente"])
    livro = planilhas_excel.maquinas_locadas(
        cliente=cliente, com_contrato=pode_ver_contratos(request.user)
    )
    nome = "maquinas-locadas"
    if cliente:
        nome += "-" + slugify(cliente.nome)
    _registra_acesso(
        request, AcessoRegistrado.Acao.PLANILHA_MAQUINAS,
        cliente.nome if cliente else "Todos os clientes",
    )
    return _entrega_planilha(livro, nome)


@login_required
def planilha_equipamentos(request):
    """O "Baixar Excel" da lista de equipamentos: o mesmo recorte da tela.

    Precisa de uma situação escolhida (Disponível, Locado, Em manutenção ou
    Baixado) OU de um produto específico escolhido (ex.: só Impressora) — daí
    sai tudo que já foi cadastrado daquele produto, qualquer situação. Com
    "Todos os produtos" e nenhuma situação, não dá: a planilha ficaria sem
    filtro nenhum. Se o filtro não trouxer nenhuma máquina, volta para a tela
    avisando, em vez de entregar uma planilha vazia.
    """
    equipamentos, filtros = _equipamentos_filtrados(request)
    status = filtros["status_atual"]
    produto_atual = filtros["produto_atual"]
    rotulos = dict(Equipamento.Status.choices)
    voltar = f"{reverse('equipamento_lista')}?{request.GET.urlencode()}"

    if status in rotulos:
        titulo = rotulos[status]
        descricao_vazio = f"com a situação {titulo}"
    elif produto_atual:
        titulo = produto_atual.nome
        descricao_vazio = f"do produto {titulo}"
    else:
        messages.info(request, "Escolha uma situação ou um produto para baixar o Excel.")
        return redirect(voltar)

    if not equipamentos.exists():
        messages.info(
            request,
            f"Nenhum equipamento {descricao_vazio} neste filtro. "
            f"Nenhum arquivo foi gerado.",
        )
        return redirect(voltar)

    livro = planilhas_excel.equipamentos(
        equipamentos, titulo=titulo,
        com_locacao=status in (Equipamento.Status.LOCADO, ""),
        com_contrato=pode_ver_contratos(request.user),
    )
    _registra_acesso(request, AcessoRegistrado.Acao.PLANILHA_EQUIPAMENTOS, titulo)
    return _entrega_planilha(livro, f"equipamentos-{slugify(titulo)}")
