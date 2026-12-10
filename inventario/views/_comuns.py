"""Views de _comuns (extraído de views.py)."""

import unicodedata
from django.db.models import Count
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone

from .. import planilhas as planilhas_excel
from ..acesso import ip_do_pedido

from ..models import (
    AcessoRegistrado,
    Chamado,
    Cliente,
    Equipamento,
    Locacao,
    Movimentacao,
    Produto,
)

from ..permissoes import (
    pode_ver_chamados,
    ve_todos_os_chamados,
)

def registrar_movimentacao(equipamento, tipo, descricao, usuario):
    """Cria um registro no histórico de movimentações (append-only)."""
    Movimentacao.objects.create(
        equipamento=equipamento,
        tipo=tipo,
        descricao=descricao,
        usuario=usuario if usuario and usuario.is_authenticated else None,
    )


def _chave_alfabetica(texto):
    """Chave de ordenação que trata "Órfão" como "orfao"."""
    sem_acento = unicodedata.normalize("NFKD", texto)
    sem_acento = "".join(ch for ch in sem_acento if not unicodedata.combining(ch))
    return sem_acento.strip().casefold()


def _equipamentos_filtrados(request):
    """Os filtros da lista de equipamentos: produto, busca, status e cliente.

    Fica separado porque o "Baixar Excel" usa exatamente o mesmo recorte — a
    planilha nunca pode trazer algo diferente do que a pessoa está vendo.
    """
    termo = request.GET.get("q", "").strip()
    status = request.GET.get("status", "").strip()
    produto_param = request.GET.get("produto", "").strip()
    cliente_param = request.GET.get("cliente", "").strip()

    # qtd_manutencoes evita uma consulta por máquina na lista (nivel_problema
    # usa o valor anotado quando ele vem pronto daqui). distinct=True é
    # obrigatório: sem ele, o filtro por cliente mais abaixo (que junta
    # locações) multiplicaria a contagem de manutenções.
    equipamentos = Equipamento.objects.select_related("produto").annotate(
        qtd_manutencoes=Count("manutencoes", distinct=True)
    )
    produto_atual = None
    if produto_param == "sem":
        equipamentos = equipamentos.filter(produto__isnull=True)
    elif produto_param and produto_param != "todos":
        produto_atual = get_object_or_404(Produto, pk=produto_param)
        equipamentos = equipamentos.filter(produto=produto_atual)

    if termo:
        equipamentos = equipamentos.filter(
            pk__in=_ids_que_batem_com_a_busca(equipamentos, termo)
        )
    if status:
        equipamentos = equipamentos.filter(status=status)

    # Vindo da lista de clientes: só as máquinas locadas hoje para o cliente
    cliente_atual = None
    if cliente_param:
        cliente_atual = get_object_or_404(Cliente, pk=cliente_param)
        equipamentos = equipamentos.filter(
            locacoes__cliente=cliente_atual, locacoes__ativa=True
        ).distinct()

    return equipamentos, {
        "termo": termo,
        "status_atual": status,
        "produto_atual": produto_atual,
        "produto_param": produto_param,
        "cliente_atual": cliente_atual,
    }


def _ids_que_batem_com_a_busca(equipamentos, termo):
    """Ids dos equipamentos em que o termo aparece em algum campo (OR).

    Olha os dados da própria máquina (marca, modelo, série, INF, local,
    setor, produto) e também o cliente e o contrato da locação ativa. Assim,
    "Renascença" traz tanto o que está locado para o Hospital Renascença
    quanto o que está fisicamente lá.

    A comparação é feita aqui, sem acento e sem diferença de maiúsculas,
    porque o icontains do SQLite só ignora a caixa em letras sem acento
    ("RENASCENÇA" não achava "Renascença"). O retorno é um conjunto, então
    quem bate em mais de um critério aparece uma vez só.
    """
    alvo = _chave_alfabetica(termo)
    ids = set()

    campos = ("marca", "modelo", "numero_serie", "numero_patrimonio",
              "local", "setor", "produto__nome")
    for pk, *valores in equipamentos.values_list("pk", *campos):
        if any(alvo in _chave_alfabetica(v or "") for v in valores):
            ids.add(pk)

    locacoes = Locacao.objects.filter(
        ativa=True, equipamento__in=equipamentos
    ).values_list("equipamento_id", "cliente__nome",
                  "contrato__numero", "contrato__titulo")
    for pk, *valores in locacoes:
        if any(alvo in _chave_alfabetica(v or "") for v in valores):
            ids.add(pk)

    return ids


def _chamados_visiveis(user):
    """Os chamados que o usuário pode ver fora do painel.

    Técnico: só as OS designadas a ele. Recepção e superusuário: todas
    (ver `ve_todos_os_chamados`).
    """
    if not pode_ver_chamados(user):
        return Chamado.objects.none()
    chamados = Chamado.objects.all()
    if not ve_todos_os_chamados(user):
        chamados = chamados.filter(tecnico=user)
    return chamados


def _registra_acesso(request, acao, descricao=""):
    """Grava quem baixou um PDF ou exportou uma planilha com dado de cliente.

    Rastro para a LGPD — quem acessou/exportou o quê (ver `AcessoRegistrado`).
    Append-only: não existe tela para editar ou apagar isto.
    """
    AcessoRegistrado.objects.create(
        usuario=request.user if request.user.is_authenticated else None,
        acao=acao,
        descricao=descricao[:200],
        ip=ip_do_pedido(request),
    )


def _entrega_planilha(livro, nome):
    resposta = HttpResponse(
        planilhas_excel.em_bytes(livro),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    hoje = timezone.localdate().strftime("%Y-%m-%d")
    resposta["Content-Disposition"] = f'attachment; filename="{nome}-{hoje}.xlsx"'
    return resposta
