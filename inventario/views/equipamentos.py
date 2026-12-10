"""Views de equipamentos (extraído de views.py)."""

import json
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from ._comuns import _equipamentos_filtrados, registrar_movimentacao

from ..forms import (
    EquipamentoForm,
    LocacaoEdicaoForm,
    LocacaoForm,
    ManutencaoForm,
    ProdutoForm,
)

from ..models import (
    Contrato,
    Equipamento,
    Locacao,
    Movimentacao,
    Produto,
)

@login_required
def equipamento_lista(request):
    """Abre no painel de produtos. Só mostra a lista corrida depois que o
    usuário escolhe um produto, clica em "Todos" ou faz uma busca."""
    termo = request.GET.get("q", "").strip()
    status = request.GET.get("status", "").strip()
    produto_param = request.GET.get("produto", "").strip()
    cliente_param = request.GET.get("cliente", "").strip()

    # Painel inicial: um botão por produto, com a quantidade de cada um
    if not produto_param and not termo and not status and not cliente_param:
        produtos = (
            Produto.objects.filter(ativo=True)
            .annotate(qtd=Count("equipamentos"))
        )
        return render(
            request, "inventario/equipamento_produtos.html",
            {
                "produtos": produtos,
                "total_geral": Equipamento.objects.count(),
                "sem_produto": Equipamento.objects.filter(
                    produto__isnull=True
                ).count(),
            },
        )

    equipamentos, filtros = _equipamentos_filtrados(request)
    # 20 por página. O "pk" no fim deixa a ordem estável: sem ele, máquinas
    # de mesma marca e modelo podiam pular de uma página para outra.
    paginas = Paginator(equipamentos.order_by("marca", "modelo", "pk"), 20)
    pagina = paginas.get_page(request.GET.get("pagina"))
    # Os links de página levam junto a busca e os filtros da tela
    parametros = request.GET.copy()
    parametros.pop("pagina", None)
    contexto = {
        "equipamentos": pagina.object_list,
        "pagina": pagina,
        "filtros_da_url": parametros.urlencode(),
        "status_choices": Equipamento.Status.choices,
        "total": paginas.count,
    }
    contexto.update(filtros)
    return render(request, "inventario/equipamento_lista.html", contexto)


@login_required
def equipamento_detalhe(request, pk):
    equipamento = get_object_or_404(Equipamento, pk=pk)
    locacao_ativa = equipamento.locacao_ativa

    # Contratos que já existem para o cliente desta locação — é a lista que
    # aparece no "vincular a contrato existente", para não duplicar contrato.
    contratos_do_cliente = Contrato.objects.none()
    if locacao_ativa and locacao_ativa.cliente_id:
        contratos_do_cliente = (
            Contrato.objects
            .filter(cliente_id=locacao_ativa.cliente_id,
                    data_cancelamento__isnull=True)
            .annotate(
                qtd_maquinas=Count("locacoes", filter=Q(locacoes__ativa=True))
            )
            .order_by("-data_contrato", "-id")
        )
        if locacao_ativa.contrato_id:
            contratos_do_cliente = contratos_do_cliente.exclude(
                pk=locacao_ativa.contrato_id
            )

    contexto = {
        "equipamento": equipamento,
        "manutencoes": equipamento.manutencoes.all(),
        "locacoes": equipamento.locacoes.all(),
        "movimentacoes": equipamento.movimentacoes.all(),
        "locacao_ativa": locacao_ativa,
        "contratos_do_cliente": contratos_do_cliente,
    }
    return render(request, "inventario/equipamento_detalhe.html", contexto)


def contexto_equipamento_form(form, titulo):
    """Contexto comum das telas de novo/editar equipamento.

    `produtos_config_json` diz ao template quais produtos abrem os campos de
    processador / RAM / armazenamento.
    """
    ids_com_config = list(
        Produto.objects.filter(ativo=True, pede_configuracao=True)
        .values_list("id", flat=True)
    )
    return {
        "form": form,
        "titulo": titulo,
        "produtos_config_json": json.dumps(ids_com_config),
        "campos_configuracao": EquipamentoForm.CAMPOS_CONFIGURACAO,
        "pode_add_produto": True,
    }


@login_required
@permission_required("inventario.add_equipamento", raise_exception=True)
def equipamento_novo(request):
    if request.method == "POST":
        form = EquipamentoForm(request.POST)
        if form.is_valid():
            equipamento = form.save()
            registrar_movimentacao(
                equipamento,
                Movimentacao.Tipo.CADASTRO,
                f"{equipamento.produto or 'Equipamento'} cadastrado em "
                f"'{equipamento.local_e_setor or 'sem local'}'.",
                request.user,
            )
            messages.success(request, "Equipamento cadastrado com sucesso.")
            comemorar_marca_de_cadastro(request)
            return redirect("equipamento_detalhe", pk=equipamento.pk)
    else:
        # Vindo do painel de produtos (?produto=<id>), já deixa escolhido
        inicial = {}
        produto_id = request.GET.get("produto")
        if produto_id and Produto.objects.filter(pk=produto_id, ativo=True).exists():
            inicial["produto"] = produto_id
        form = EquipamentoForm(initial=inicial)
    return render(
        request, "inventario/equipamento_form.html",
        contexto_equipamento_form(form, "Novo equipamento"),
    )


PRIMEIRA_MARCA_DE_CADASTRO = 500


INTERVALO_ENTRE_MARCAS = 100


def marca_de_cadastro_atingida(total):
    """O total de máquinas caiu bem numa marca? 500, 600, 700..."""
    return (
        total >= PRIMEIRA_MARCA_DE_CADASTRO
        and total % INTERVALO_ENTRE_MARCAS == 0
    )


def comemorar_marca_de_cadastro(request):
    """Se a máquina recém-cadastrada fechou uma marca, avisa quem cadastrou.

    Conta todas as máquinas, inclusive as baixadas. A mensagem leva a tag
    "comemoracao", e o base.html estoura o confete quando a vê.
    """
    total = Equipamento.objects.count()
    if not marca_de_cadastro_atingida(total):
        return
    nome = request.user.get_full_name() or request.user.get_username()
    messages.success(
        request,
        f"🎉 Marca atingida: {total} máquinas cadastradas! "
        f"Parabéns, {nome} — foi você quem cadastrou a {total}ª!",
        extra_tags="comemoracao",
    )


@login_required
@permission_required("inventario.add_produto", raise_exception=True)
def produto_novo(request):
    """Cadastra um produto novo na lista.

    Chamado por fetch() a partir do botão "+ Adicionar novo produto" da tela
    de cadastro de equipamento — responde JSON para o produto já aparecer
    escolhido sem recarregar a página e sem perder o que já foi digitado.
    Sem JavaScript, cai na página normal de formulário.
    """
    pede_json = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    if request.method == "POST":
        form = ProdutoForm(request.POST)
        if form.is_valid():
            produto = form.save()
            if pede_json:
                return JsonResponse({
                    "ok": True,
                    "id": produto.pk,
                    "nome": produto.nome,
                    "pede_configuracao": produto.pede_configuracao,
                })
            messages.success(request, f'Produto "{produto.nome}" adicionado.')
            return redirect(
                f"{reverse('equipamento_novo')}?produto={produto.pk}"
            )
        if pede_json:
            erros = [e for lista in form.errors.values() for e in lista]
            return JsonResponse(
                {"ok": False, "erro": erros[0] if erros else "Não foi possível salvar."},
                status=400,
            )
    else:
        form = ProdutoForm()

    return render(
        request, "inventario/cadastro_form.html",
        {"form": form, "titulo": "Novo produto", "voltar": reverse("equipamento_lista")},
    )


@login_required
@permission_required("inventario.change_equipamento", raise_exception=True)
def equipamento_editar(request, pk):
    equipamento = get_object_or_404(Equipamento, pk=pk)
    local_antigo = equipamento.local
    setor_antigo = equipamento.setor
    status_antigo = equipamento.status

    if request.method == "POST":
        form = EquipamentoForm(request.POST, instance=equipamento)
        if form.is_valid():
            equipamento = form.save()
            # Só trocar para maiúsculas não é mudança de lugar
            if local_antigo.upper() != equipamento.local.upper():
                registrar_movimentacao(
                    equipamento, Movimentacao.Tipo.LOCAL,
                    f"Localização: '{local_antigo or '—'}' → '{equipamento.local or '—'}'.",
                    request.user,
                )
            if setor_antigo.upper() != equipamento.setor.upper():
                registrar_movimentacao(
                    equipamento, Movimentacao.Tipo.LOCAL,
                    f"Setor: '{setor_antigo or '—'}' → '{equipamento.setor or '—'}'.",
                    request.user,
                )
            if status_antigo != equipamento.status:
                registrar_movimentacao(
                    equipamento, Movimentacao.Tipo.STATUS,
                    f"Status: '{status_antigo}' → '{equipamento.status}'.",
                    request.user,
                )
            registrar_movimentacao(
                equipamento, Movimentacao.Tipo.EDICAO,
                "Dados do equipamento editados.", request.user,
            )
            messages.success(request, "Equipamento atualizado.")
            return redirect("equipamento_detalhe", pk=equipamento.pk)
    else:
        form = EquipamentoForm(instance=equipamento)
    return render(
        request, "inventario/equipamento_form.html",
        contexto_equipamento_form(form, f"Editar — {equipamento}"),
    )


@login_required
@permission_required("inventario.delete_equipamento", raise_exception=True)
def equipamento_excluir(request, pk):
    equipamento = get_object_or_404(Equipamento, pk=pk)
    locacao_ativa = equipamento.locacao_ativa
    if request.method == "POST":
        if locacao_ativa:
            # Revalida no servidor: o botão de excluir não é escondido quando
            # o equipamento está locado, então um POST ainda conseguiria
            # remover uma máquina que está com um cliente no momento.
            messages.error(
                request,
                f"Este equipamento está locado para {locacao_ativa.cliente} e "
                f"não pode ser excluído. Encerre a locação antes de remover "
                f"o equipamento.",
            )
            return redirect("equipamento_detalhe", pk=equipamento.pk)
        nome = str(equipamento)
        equipamento.delete()
        messages.success(request, f"Equipamento '{nome}' removido.")
        return redirect("equipamento_lista")
    return render(
        request, "inventario/equipamento_excluir.html",
        {"equipamento": equipamento, "locacao_ativa": locacao_ativa},
    )


@login_required
@permission_required("inventario.add_manutencao", raise_exception=True)
def manutencao_nova(request, pk):
    equipamento = get_object_or_404(Equipamento, pk=pk)
    if request.method == "POST":
        form = ManutencaoForm(request.POST)
        if form.is_valid():
            manutencao = form.save(commit=False)
            manutencao.equipamento = equipamento
            manutencao.registrado_por = request.user
            manutencao.save()
            registrar_movimentacao(
                equipamento, Movimentacao.Tipo.MANUTENCAO,
                f"Manutenção registrada: {manutencao.descricao[:120]}",
                request.user,
            )
            messages.success(request, "Manutenção registrada.")
            return redirect("equipamento_detalhe", pk=equipamento.pk)
    else:
        form = ManutencaoForm()
    return render(
        request, "inventario/manutencao_form.html",
        {"form": form, "equipamento": equipamento},
    )


@login_required
@permission_required("inventario.add_locacao", raise_exception=True)
def locacao_nova(request, pk):
    equipamento = get_object_or_404(Equipamento, pk=pk)
    if request.method == "POST":
        form = LocacaoForm(request.POST)
        if form.is_valid():
            locacao_ativa = equipamento.locacao_ativa
            if form.cleaned_data["ativa"] and locacao_ativa:
                # Revalida no servidor: a tela esconde o botão quando já há uma
                # locação ativa, mas um POST direto ainda conseguiria criar uma
                # segunda para o mesmo equipamento.
                messages.error(
                    request,
                    f"Este equipamento já está locado para "
                    f"{locacao_ativa.cliente}. Encerre a locação atual antes "
                    f"de registrar uma nova.",
                )
            else:
                locacao = form.save(commit=False)
                locacao.equipamento = equipamento
                locacao.save()
                if locacao.ativa:
                    equipamento.status = Equipamento.Status.LOCADO
                    equipamento.save(update_fields=["status"])
                vinculo = (
                    f" Vinculado ao contrato {locacao.contrato.identificacao}."
                    if locacao.contrato else ""
                )
                registrar_movimentacao(
                    equipamento, Movimentacao.Tipo.LOCACAO,
                    f"Locado para {locacao.cliente} por R$ {locacao.valor} "
                    f"(início {locacao.data_inicio:%d/%m/%Y}).{vinculo}",
                    request.user,
                )
                messages.success(request, "Locação registrada.")
                return redirect("equipamento_detalhe", pk=equipamento.pk)
    else:
        form = LocacaoForm()
    return render(
        request, "inventario/locacao_form.html",
        {"form": form, "equipamento": equipamento},
    )


@login_required
@permission_required("inventario.change_locacao", raise_exception=True)
def locacao_editar(request, pk):
    """Corrige o valor (e o valor por página) de uma locação já registrada.

    Troca de contrato e devolução têm suas próprias telas — aqui é só o
    valor, para o caso de uma impressora que passou a ser cobrada pelo
    PrintWay depois de já instalada, ou um valor digitado errado.
    """
    locacao = get_object_or_404(Locacao, pk=pk)
    equipamento = locacao.equipamento
    if request.method == "POST":
        form = LocacaoEdicaoForm(request.POST, instance=locacao)
        if form.is_valid():
            form.save()
            messages.success(request, "Locação atualizada.")
            return redirect("equipamento_detalhe", pk=equipamento.pk)
    else:
        form = LocacaoEdicaoForm(instance=locacao)
    return render(
        request, "inventario/locacao_editar.html",
        {"form": form, "locacao": locacao, "equipamento": equipamento},
    )


@login_required
@permission_required("inventario.change_locacao", raise_exception=True)
def locacao_vincular_contrato(request, pk):
    """Pendura uma locação já registrada num contrato que JÁ EXISTE.

    É o que evita duplicar contrato quando o mesmo cliente aluga mais de uma
    máquina: todas as locações dele apontam para o mesmo contrato.
    """
    locacao = get_object_or_404(Locacao, pk=pk)
    equipamento = locacao.equipamento

    if request.method != "POST":
        return redirect("equipamento_detalhe", pk=equipamento.pk)

    contrato_id = request.POST.get("contrato", "").strip()
    if not contrato_id:
        messages.error(request, "Escolha um contrato para vincular.")
        return redirect("equipamento_detalhe", pk=equipamento.pk)

    contrato = get_object_or_404(Contrato, pk=contrato_id)
    if contrato.cancelado:
        messages.error(
            request,
            f"O contrato {contrato.identificacao} está cancelado e não recebe máquinas.",
        )
        return redirect("equipamento_detalhe", pk=locacao.equipamento_id)

    # Mesma trava do formulário: contrato de outro cliente, não.
    if contrato.cliente_id and contrato.cliente_id != locacao.cliente_id:
        messages.error(
            request,
            f'O contrato "{contrato.identificacao}" é do cliente "{contrato.cliente}" '
            f'e esta locação é de "{locacao.cliente}".',
        )
        return redirect("equipamento_detalhe", pk=equipamento.pk)

    anterior = locacao.contrato
    locacao.contrato = contrato
    locacao.save(update_fields=["contrato"])

    if anterior and anterior.pk != contrato.pk:
        texto = (f"Contrato da locação alterado: {anterior.identificacao} → "
                 f"{contrato.identificacao}.")
    else:
        texto = f"Locação vinculada ao contrato {contrato.identificacao}."
    registrar_movimentacao(
        equipamento, Movimentacao.Tipo.LOCACAO, texto, request.user
    )

    messages.success(
        request,
        f"Locação vinculada ao contrato {contrato.identificacao} "
        f"({contrato.maquinas_ativas} máquina(s) neste contrato).",
    )
    return redirect("equipamento_detalhe", pk=equipamento.pk)


@login_required
@permission_required("inventario.change_locacao", raise_exception=True)
def locacao_encerrar(request, pk):
    locacao = get_object_or_404(Locacao, pk=pk, ativa=True)
    equipamento = locacao.equipamento
    if request.method == "POST":
        locacao.ativa = False
        if not locacao.data_fim:
            locacao.data_fim = timezone.now().date()
        locacao.save()
        equipamento.status = Equipamento.Status.DISPONIVEL
        equipamento.save(update_fields=["status"])
        registrar_movimentacao(
            equipamento, Movimentacao.Tipo.DEVOLUCAO,
            f"Devolução de {locacao.cliente} em {locacao.data_fim:%d/%m/%Y}.",
            request.user,
        )
        messages.success(request, "Devolução registrada.")
        return redirect("equipamento_detalhe", pk=equipamento.pk)
    return render(
        request, "inventario/locacao_encerrar.html",
        {"locacao": locacao, "equipamento": equipamento},
    )
