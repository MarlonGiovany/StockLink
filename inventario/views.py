import json
import os
import unicodedata
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, IntegerField, Max, Q, Sum, Value, When
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

from . import dashboard as painel_gerencial
from . import notificacoes
from . import planilhas
from . import tarefas_sso

from .acesso import ip_do_pedido
from .forms import (
    AditivoEdicaoForm,
    AditivoForm,
    ApuracaoImpressaoForm,
    CancelamentoContratoForm,
    ChamadoAberturaForm,
    ChamadoAnexoForm,
    ChamadoCancelamentoForm,
    ChamadoEdicaoForm,
    ChamadoEncerramentoForm,
    ClienteForm,
    ContratoForm,
    EquipamentoForm,
    FornecedorForm,
    LocacaoEdicaoForm,
    LocacaoForm,
    ManutencaoForm,
    ProdutoForm,
    ValorEmLoteForm,
)
from .models import (
    AcessoRegistrado,
    Aditivo,
    ApuracaoImpressao,
    Chamado,
    Cliente,
    Contrato,
    Equipamento,
    Fornecedor,
    Locacao,
    Movimentacao,
    Produto,
    formata_duracao,
)
from .permissoes import (
    AREAS,
    PERFIS,
    VER_CONTRATOS,
    VER_DASHBOARD,
    VER_PDFS,
    VER_TAREFAS,
    aplica_perfil,
    exige_analista,
    eh_analista,
    exige_area,
    exige_chamados,
    perfil_do_usuario,
    pode_cancelar_chamado,
    pode_ver_chamados,
    pode_ver_contratos,
    usuario_analista,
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


# ----- Cadastros auxiliares (fornecedores e clientes) -----

@login_required
def fornecedor_lista(request):
    return render(
        request, "inventario/fornecedor_lista.html",
        {"fornecedores": Fornecedor.objects.all()},
    )


@login_required
@permission_required("inventario.add_fornecedor", raise_exception=True)
def fornecedor_novo(request):
    if request.method == "POST":
        form = FornecedorForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "Fornecedor cadastrado.")
            return redirect("fornecedor_lista")
    else:
        form = FornecedorForm()
    return render(
        request, "inventario/cadastro_form.html",
        {"form": form, "titulo": "Novo fornecedor", "voltar": reverse("fornecedor_lista")},
    )


@login_required
@permission_required("inventario.change_fornecedor", raise_exception=True)
def fornecedor_editar(request, pk):
    fornecedor = get_object_or_404(Fornecedor, pk=pk)
    if request.method == "POST":
        form = FornecedorForm(request.POST, instance=fornecedor)
        if form.is_valid():
            form.save()
            messages.success(request, "Fornecedor atualizado.")
            return redirect("fornecedor_lista")
    else:
        form = FornecedorForm(instance=fornecedor)
    return render(
        request, "inventario/cadastro_form.html",
        {
            "form": form,
            "titulo": f"Editar fornecedor — {fornecedor}",
            "voltar": reverse("fornecedor_lista"),
            "excluir": (
                reverse("fornecedor_excluir", args=[fornecedor.pk])
                if request.user.has_perm("inventario.delete_fornecedor") else ""
            ),
        },
    )


@login_required
@permission_required("inventario.delete_fornecedor", raise_exception=True)
def fornecedor_excluir(request, pk):
    """Fornecedor não trava nada: as máquinas compradas dele só ficam sem
    fornecedor anotado (o resto da ficha continua igual)."""
    fornecedor = get_object_or_404(Fornecedor, pk=pk)
    maquinas = fornecedor.equipamentos.count()
    if request.method == "POST":
        nome = str(fornecedor)
        fornecedor.delete()
        messages.success(request, f"Fornecedor '{nome}' removido.")
        return redirect("fornecedor_lista")
    return render(
        request, "inventario/fornecedor_excluir.html",
        {"fornecedor": fornecedor, "maquinas": maquinas},
    )


@login_required
def cliente_lista(request):
    """Lista de clientes, com busca pelo nome e quantas máquinas cada um tem
    locadas hoje (locações ativas)."""
    termo = request.GET.get("q", "").strip()
    clientes = Cliente.objects.annotate(
        maquinas_ativas=Count(
            "locacoes__equipamento", filter=Q(locacoes__ativa=True), distinct=True
        )
    )
    if termo:
        clientes = clientes.filter(nome__icontains=termo)
    # O SQLite ordena byte a byte (acentuados e minúsculas iam para o fim);
    # aqui a ordem ignora acentos, maiúsculas e espaços nas pontas.
    clientes = sorted(clientes, key=lambda c: _chave_alfabetica(c.nome))
    return render(
        request, "inventario/cliente_lista.html",
        {"clientes": clientes, "termo": termo, "total": len(clientes)},
    )


def _chave_alfabetica(texto):
    """Chave de ordenação que trata "Órfão" como "orfao"."""
    sem_acento = unicodedata.normalize("NFKD", texto)
    sem_acento = "".join(ch for ch in sem_acento if not unicodedata.combining(ch))
    return sem_acento.strip().casefold()


@login_required
@permission_required("inventario.add_cliente", raise_exception=True)
def cliente_novo(request):
    if request.method == "POST":
        form = ClienteForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "Cliente cadastrado.")
            return redirect("cliente_lista")
    else:
        form = ClienteForm()
    return render(
        request, "inventario/cadastro_form.html",
        {"form": form, "titulo": "Novo cliente", "voltar": reverse("cliente_lista")},
    )


def _vinculos_do_cliente(cliente):
    """O que está pendurado no cliente — e segura a exclusão dele.

    Locações e chamados são protegidos no banco (não deixam apagar). Contrato
    deixaria, mas ficaria sem cliente, então segura do mesmo jeito.
    """
    return {
        "locacoes_ativas": cliente.locacoes.filter(ativa=True).count(),
        "locacoes_encerradas": cliente.locacoes.filter(ativa=False).count(),
        "chamados": cliente.chamados.count(),
        "contratos": cliente.contratos.count(),
    }


@login_required
def cliente_detalhe(request, pk):
    cliente = get_object_or_404(Cliente, pk=pk)
    return render(
        request, "inventario/cliente_detalhe.html",
        {
            "cliente": cliente,
            "locacoes_ativas": cliente.locacoes.filter(ativa=True)
                .select_related("equipamento", "equipamento__produto", "contrato")
                .order_by("equipamento__numero_patrimonio"),
            "vinculos": _vinculos_do_cliente(cliente),
            "chamados": _chamados_visiveis(request.user)
                .filter(cliente=cliente)
                .select_related("equipamento", "tecnico")[:10],
        },
    )


@login_required
@permission_required("inventario.change_cliente", raise_exception=True)
def cliente_editar(request, pk):
    cliente = get_object_or_404(Cliente, pk=pk)
    if request.method == "POST":
        form = ClienteForm(request.POST, instance=cliente)
        if form.is_valid():
            form.save()
            messages.success(request, "Cliente atualizado.")
            return redirect("cliente_detalhe", pk=cliente.pk)
    else:
        form = ClienteForm(instance=cliente)
    return render(
        request, "inventario/cadastro_form.html",
        {
            "form": form,
            "titulo": f"Editar cliente — {cliente}",
            "voltar": reverse("cliente_detalhe", args=[cliente.pk]),
        },
    )


@login_required
@permission_required("inventario.delete_cliente", raise_exception=True)
def cliente_excluir(request, pk):
    """Exclui o cliente — ou, se ele tem histórico, transfere tudo para outro.

    Cliente sem nada pendurado sai direto. Com locação, chamado ou contrato,
    a exclusão simples é recusada e a tela oferece a saída que resolve o
    caso comum (cadastro duplicado ou feito no nome errado): passar
    locações, chamados e contratos para o cliente certo e só então apagar
    este. Nada do histórico se perde e o número das OS não muda.
    """
    cliente = get_object_or_404(Cliente, pk=pk)
    vinculos = _vinculos_do_cliente(cliente)
    tem_vinculo = any(vinculos.values())
    outros = sorted(
        Cliente.objects.exclude(pk=cliente.pk),
        key=lambda c: _chave_alfabetica(c.nome),
    )

    if request.method == "POST":
        destino_id = request.POST.get("destino", "").strip()
        if destino_id:
            destino = get_object_or_404(
                Cliente.objects.exclude(pk=cliente.pk), pk=destino_id
            )
            nome = str(cliente)
            with transaction.atomic():
                maquinas = Equipamento.objects.filter(
                    locacoes__cliente=cliente
                ).distinct()
                for equipamento in maquinas:
                    registrar_movimentacao(
                        equipamento, Movimentacao.Tipo.LOCACAO,
                        f"Cadastro do cliente {nome} unificado em {destino}: "
                        f"as locações passaram para {destino}.",
                        request.user,
                    )
                cliente.locacoes.update(cliente=destino)
                cliente.chamados.update(cliente=destino)
                cliente.contratos.update(cliente=destino)
                cliente.delete()
            messages.success(
                request,
                f"Cliente '{nome}' removido. Tudo o que era dele passou para "
                f"{destino}.",
            )
            return redirect("cliente_detalhe", pk=destino.pk)

        if tem_vinculo:
            # Revalida no servidor: a tela esconde o botão, mas um POST direto
            # chegaria aqui e o banco recusaria no meio da exclusão.
            messages.error(
                request,
                f"'{cliente}' ainda tem locações, chamados ou contratos. "
                f"Escolha para qual cliente transferir antes de excluir.",
            )
            return redirect("cliente_excluir", pk=cliente.pk)
        nome = str(cliente)
        cliente.delete()
        messages.success(request, f"Cliente '{nome}' removido.")
        return redirect("cliente_lista")

    return render(
        request, "inventario/cliente_excluir.html",
        {
            "cliente": cliente,
            "vinculos": vinculos,
            "tem_vinculo": tem_vinculo,
            "outros": outros,
        },
    )


# ----- Contratos -----

ORDENS_CONTRATO = {
    "data_desc": ("-data_contrato", "Data (mais recentes)"),
    "data_asc": ("data_contrato", "Data (mais antigos)"),
    "cliente_asc": ("cliente__nome", "Cliente (A–Z)"),
}


@login_required
@exige_area(VER_CONTRATOS)
def contrato_lista(request):
    # Duas abas na mesma tela: "ativos" (padrão) e "cancelados".
    aba = "cancelados" if request.GET.get("aba") == "cancelados" else "ativos"
    termo = request.GET.get("q", "").strip()
    ordenar = request.GET.get("ordenar", "data_desc")
    de = request.GET.get("de", "").strip()
    ate = request.GET.get("ate", "").strip()

    contratos = (
        Contrato.objects.select_related("cliente")
        # Máquina devolvida (locação encerrada) não entra no total do contrato
        .annotate(
            qtd_maquinas=Count("locacoes", filter=Q(locacoes__ativa=True))
        )
    )
    qtd_ativos = contratos.filter(data_cancelamento__isnull=True).count()
    qtd_cancelados = contratos.filter(data_cancelamento__isnull=False).count()
    if aba == "cancelados":
        contratos = contratos.select_related("cancelado_por").filter(
            data_cancelamento__isnull=False
        )
    else:
        contratos = contratos.filter(data_cancelamento__isnull=True)
    if termo:
        contratos = contratos.filter(
            Q(titulo__icontains=termo)
            | Q(cliente__nome__icontains=termo)
        )
    if de:
        contratos = contratos.filter(data_contrato__gte=de)
    if ate:
        contratos = contratos.filter(data_contrato__lte=ate)

    campo = ORDENS_CONTRATO.get(ordenar, ORDENS_CONTRATO["data_desc"])[0]
    contratos = list(contratos.order_by(campo, "-id"))

    contexto = {
        "contratos": contratos,
        "aba": aba,
        "qtd_ativos": qtd_ativos,
        "qtd_cancelados": qtd_cancelados,
        "termo": termo,
        "ordenar": ordenar,
        "de": de,
        "ate": ate,
        "ordens": ORDENS_CONTRATO,
        "total": len(contratos),
        # Renovação automática de 1 ano — aviso só pra quem está perto do
        # aniversário (ver Contrato.DIAS_ATE_RENOVACAO), calculado na hora.
        "qtd_renovando": sum(1 for c in contratos if c.renovacao_proxima),
    }
    return render(request, "inventario/contrato_lista.html", contexto)


def _reais(valor):
    """1250.5 -> "1.250,50" — para as mensagens saírem no padrão brasileiro."""
    return f"{valor:,.2f}".replace(",", "@").replace(".", ",").replace("@", ".")


@login_required
@permission_required("inventario.change_contrato", raise_exception=True)
@exige_area(VER_CONTRATOS)
def locacao_valor_em_lote(request, pk):
    """Aplica um mesmo valor de locação a várias máquinas do contrato de uma vez.

    Só mexe nas locações **ativas deste contrato**: a lista de ids vem do
    formulário, mas é filtrada pelo contrato aqui no servidor — senão daria
    para alterar a locação de outro cliente mexendo no HTML da página. E
    locação encerrada fica de fora porque é registro histórico.

    Cada máquina alterada ganha uma linha na movimentação, para o histórico
    continuar contando de onde veio cada valor.
    """
    contrato = get_object_or_404(Contrato, pk=pk)
    destino = redirect("contrato_detalhe", pk=contrato.pk)
    if request.method != "POST":
        return destino

    form = ValorEmLoteForm(request.POST)
    locacoes = list(
        contrato.locacoes
        .filter(pk__in=request.POST.getlist("locacoes"), ativa=True)
        .select_related("equipamento")
    )

    if not locacoes:
        messages.error(
            request,
            "Marque ao menos uma máquina ativa para aplicar o valor.",
        )
        return destino
    if not form.is_valid():
        # Não assume qual campo falhou — hoje só existe "valor", mas erros de
        # validação futuros (ou um clean() sem campo associado) não podem
        # estourar KeyError aqui.
        primeiro_erro = next(iter(form.errors.values()), ["Valor inválido."])[0]
        messages.error(request, primeiro_erro)
        return destino

    valor = form.cleaned_data["valor"]
    alteradas = []
    for locacao in locacoes:
        if locacao.valor == valor:
            continue
        anterior = locacao.valor
        locacao.valor = valor
        locacao.save(update_fields=["valor"])
        registrar_movimentacao(
            locacao.equipamento,
            Movimentacao.Tipo.LOCACAO,
            f"Valor da locação: R$ {_reais(anterior)} → R$ {_reais(valor)} "
            f"(alteração em lote, contrato {contrato.identificacao}).",
            request.user,
        )
        alteradas.append(locacao)

    if alteradas:
        messages.success(
            request,
            f"R$ {_reais(valor)} aplicado a {len(alteradas)} "
            f"máquina{'s' if len(alteradas) > 1 else ''} "
            f"do contrato {contrato.identificacao}."
            + (f" As outras {len(locacoes) - len(alteradas)} já estavam "
               f"com esse valor." if len(locacoes) > len(alteradas) else "")
        )
    else:
        messages.info(
            request,
            f"Nada a mudar: as {len(locacoes)} máquinas marcadas já estavam "
            f"com R$ {_reais(valor)}.",
        )
    return destino


@login_required
@permission_required("inventario.add_contrato", raise_exception=True)
@exige_area(VER_CONTRATOS)
def contrato_novo(request):
    # Quando vem da ficha de um equipamento locado (?locacao=<pk>),
    # já puxamos o cliente/equipamento e vinculamos o contrato à locação.
    locacao_id = request.GET.get("locacao")
    locacao = Locacao.objects.filter(pk=locacao_id).first() if locacao_id else None

    if request.method == "POST":
        form = ContratoForm(request.POST, request.FILES)
        if form.is_valid():
            contrato = form.save(commit=False)
            contrato.criado_por = request.user
            contrato.save()
            if locacao:
                locacao.contrato = contrato
                locacao.save(update_fields=["contrato"])
                messages.success(
                    request,
                    f"Contrato {contrato.identificacao} anexado e vinculado à locação de "
                    f"{locacao.equipamento}.",
                )
                return redirect("equipamento_detalhe", pk=locacao.equipamento.pk)
            messages.success(request, "Contrato anexado com sucesso.")
            return redirect("contrato_lista")
    else:
        initial = {}
        if locacao:
            initial = {
                "cliente": locacao.cliente_id,
                "titulo": f"Locação — {locacao.equipamento}",
            }
        form = ContratoForm(initial=initial)
    return render(
        request, "inventario/contrato_form.html",
        {"form": form, "titulo": "Anexar contrato", "locacao": locacao},
    )


@login_required
@permission_required("inventario.change_contrato", raise_exception=True)
@exige_area(VER_CONTRATOS)
def contrato_editar(request, pk):
    contrato = get_object_or_404(Contrato, pk=pk)
    if request.method == "POST":
        form = ContratoForm(request.POST, request.FILES, instance=contrato)
        if form.is_valid():
            form.save()
            messages.success(request, "Contrato atualizado.")
            return redirect("contrato_lista")
    else:
        form = ContratoForm(instance=contrato)
    return render(
        request, "inventario/contrato_form.html",
        {"form": form, "titulo": f"Editar contrato — {contrato.identificacao}", "contrato": contrato},
    )


@login_required
@permission_required("inventario.delete_contrato", raise_exception=True)
@exige_area(VER_CONTRATOS)
def contrato_excluir(request, pk):
    contrato = get_object_or_404(Contrato, pk=pk)
    if request.method == "POST":
        identificacao = contrato.identificacao
        if contrato.arquivo:
            contrato.arquivo.delete(save=False)
        contrato.delete()
        messages.success(request, f"Contrato {identificacao} excluído.")
        return redirect("contrato_lista")
    return render(
        request, "inventario/contrato_excluir.html", {"contrato": contrato}
    )


@login_required
@permission_required("inventario.change_contrato", raise_exception=True)
@exige_area(VER_CONTRATOS)
def contrato_cancelar(request, pk):
    """Cancela o contrato e devolve, de uma vez, todas as máquinas ativas nele.

    Cada máquina passa pelo mesmo caminho da devolução normal: locação
    encerrada, equipamento "Disponível" e uma Devolução no histórico.
    """
    contrato = get_object_or_404(Contrato, pk=pk)
    if contrato.cancelado:
        messages.info(request, "Este contrato já está cancelado.")
        return redirect("contrato_detalhe", pk=contrato.pk)

    locacoes = list(
        contrato.locacoes.filter(ativa=True)
        .select_related("equipamento", "equipamento__produto", "cliente")
    )
    if request.method == "POST":
        form = CancelamentoContratoForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data["data_cancelamento"]
            with transaction.atomic():
                for locacao in locacoes:
                    locacao.ativa = False
                    if not locacao.data_fim:
                        locacao.data_fim = data
                    locacao.save(update_fields=["ativa", "data_fim"])
                    equipamento = locacao.equipamento
                    equipamento.status = Equipamento.Status.DISPONIVEL
                    equipamento.save(update_fields=["status"])
                    registrar_movimentacao(
                        equipamento, Movimentacao.Tipo.DEVOLUCAO,
                        f"Devolução de {locacao.cliente} em {locacao.data_fim:%d/%m/%Y} "
                        f"(cancelamento do contrato {contrato.identificacao}).",
                        request.user,
                    )
                contrato.data_cancelamento = data
                contrato.motivo_cancelamento = form.cleaned_data["motivo"]
                contrato.cancelado_por = request.user
                contrato.save(update_fields=[
                    "data_cancelamento", "motivo_cancelamento", "cancelado_por",
                ])
            texto = f"Contrato {contrato.identificacao} cancelado."
            if locacoes:
                texto += f" {len(locacoes)} máquina(s) devolvida(s) e disponível(is)."
            messages.success(request, texto)
            return redirect("contrato_detalhe", pk=contrato.pk)
    else:
        form = CancelamentoContratoForm()
    return render(
        request, "inventario/contrato_cancelar.html",
        {"contrato": contrato, "form": form, "locacoes": locacoes},
    )


@login_required
@permission_required("inventario.change_contrato", raise_exception=True)
@exige_area(VER_CONTRATOS)
def contrato_reativar(request, pk):
    """Desfaz um cancelamento feito por engano.

    As máquinas devolvidas no cancelamento NÃO voltam sozinhas: se for o
    caso, cada uma é locada de novo pela ficha do equipamento.
    """
    contrato = get_object_or_404(Contrato, pk=pk)
    if not contrato.cancelado:
        return redirect("contrato_detalhe", pk=contrato.pk)
    if request.method == "POST":
        contrato.data_cancelamento = None
        contrato.motivo_cancelamento = ""
        contrato.cancelado_por = None
        contrato.save(update_fields=[
            "data_cancelamento", "motivo_cancelamento", "cancelado_por",
        ])
        messages.success(
            request,
            f"Contrato {contrato.identificacao} reativado. As máquinas devolvidas "
            "no cancelamento precisam ser locadas de novo, se for o caso.",
        )
        return redirect("contrato_detalhe", pk=contrato.pk)
    return render(request, "inventario/contrato_reativar.html", {"contrato": contrato})


@login_required
@exige_area(VER_CONTRATOS)
def contrato_detalhe(request, pk):
    contrato = get_object_or_404(Contrato, pk=pk)
    aditivos = list(contrato.aditivos.all())
    ultimo_id = aditivos[-1].id if aditivos else None
    locacoes = (
        contrato.locacoes
        .select_related("equipamento", "equipamento__produto", "cliente")
        .order_by("-ativa", "-data_inicio")
    )
    apuracoes_impressao = contrato.apuracoes_impressao.all()
    contexto = {
        "contrato": contrato,
        "aditivos": aditivos,
        "ultimo_aditivo_id": ultimo_id,
        "locacoes": locacoes,
        "apuracoes_impressao": apuracoes_impressao,
        "total_impressao": apuracoes_impressao.aggregate(total=Sum("valor"))["total"],
        # O contador mostra só o que está ativo hoje; a tabela abaixo continua
        # listando também as locações encerradas, como histórico do contrato.
        "qtd_maquinas": locacoes.filter(ativa=True).count(),
        "qtd_encerradas": locacoes.filter(ativa=False).count(),
        # Soma o valor só das locações ativas — mesmo recorte do contador acima.
        # Recalculado a cada carregamento da página, nunca fica desatualizado.
        "valor_total_maquinas": locacoes.filter(ativa=True).aggregate(
            total=Sum("valor")
        )["total"],
        "valor_lote_form": ValorEmLoteForm(),
    }
    return render(request, "inventario/contrato_detalhe.html", contexto)


@login_required
@permission_required("inventario.add_aditivo", raise_exception=True)
@exige_area(VER_CONTRATOS)
def aditivo_novo(request, pk):
    contrato = get_object_or_404(Contrato, pk=pk)
    if contrato.cancelado:
        messages.error(request, "Contrato cancelado não recebe aditivo. Reative-o antes.")
        return redirect("contrato_detalhe", pk=contrato.pk)
    if request.method == "POST":
        form = AditivoForm(request.POST, request.FILES)
        if form.is_valid():
            equipamentos = list(form.cleaned_data.get("equipamentos") or [])

            if equipamentos and not contrato.cliente_id:
                form.add_error(
                    None,
                    "Este contrato ainda não tem cliente definido. Edite o "
                    "contrato e escolha o cliente antes de incluir máquinas "
                    "por aditivo.",
                )
            else:
                # Revalida no servidor: a lista pode ter ficado desatualizada
                # entre abrir a tela e salvar (outra pessoa aditivou a mesma
                # máquina nesse meio-tempo).
                ids = [e.pk for e in equipamentos]
                disponiveis_ids = set(
                    Equipamento.objects.filter(
                        pk__in=ids, status=Equipamento.Status.DISPONIVEL
                    )
                    .exclude(locacoes__ativa=True)
                    .values_list("pk", flat=True)
                )
                indisponiveis = [e for e in equipamentos if e.pk not in disponiveis_ids]
                if indisponiveis:
                    nomes = ", ".join(
                        f"INF-{e.numero_patrimonio}" for e in indisponiveis
                    )
                    form.add_error(
                        "equipamentos",
                        f"Estas máquinas deixaram de estar disponíveis enquanto "
                        f"o formulário estava aberto: {nomes}. Atualize a "
                        f"página e tente de novo.",
                    )
                else:
                    # Cada máquina marcada tem seu próprio campo de valor no
                    # POST (valor_equip_<id>) — o preço pode variar de máquina
                    # pra máquina dentro do mesmo aditivo, então não dá pra
                    # aplicar um valor único a todas.
                    valores = {}
                    erro_valor = None
                    for equipamento in equipamentos:
                        bruto = request.POST.get(
                            f"valor_equip_{equipamento.pk}", ""
                        ).strip().replace(",", ".")
                        try:
                            valor = Decimal(bruto)
                            if valor < 0:
                                raise InvalidOperation
                        except (InvalidOperation, ValueError):
                            erro_valor = (
                                f"Informe um valor válido (0 ou maior) para "
                                f"a máquina INF-{equipamento.numero_patrimonio}."
                            )
                            break
                        valores[equipamento.pk] = valor

                    if erro_valor:
                        form.add_error("equipamentos", erro_valor)
                    else:
                        aditivo = form.save(commit=False)
                        aditivo.contrato = contrato
                        aditivo.criado_por = request.user
                        if equipamentos:
                            if not aditivo.descricao:
                                nomes = ", ".join(
                                    f"INF-{e.numero_patrimonio}" for e in equipamentos
                                )
                                aditivo.descricao = (
                                    f"{len(equipamentos)} máquina(s) incluída(s): {nomes}"
                                )

                        # O número do aditivo é o próximo livre do contrato. Duas
                        # pessoas salvando ao mesmo tempo podem calcular o mesmo
                        # "próximo" antes de qualquer uma gravar — a constraint
                        # única barra a segunda, e ela tenta de novo com um
                        # número recalculado em vez de estourar erro 500.
                        proximo = None
                        salvo = False
                        for _tentativa in range(3):
                            try:
                                with transaction.atomic():
                                    proximo = (
                                        contrato.aditivos.aggregate(
                                            m=Max("numero")
                                        )["m"] or 0
                                    ) + 1
                                    aditivo.numero = proximo
                                    aditivo.save()

                                    for equipamento in equipamentos:
                                        valor = valores[equipamento.pk]
                                        Locacao.objects.create(
                                            equipamento=equipamento,
                                            cliente=contrato.cliente,
                                            contrato=contrato,
                                            aditivo=aditivo,
                                            valor=valor,
                                            data_inicio=aditivo.data,
                                            ativa=True,
                                        )
                                        equipamento.status = Equipamento.Status.LOCADO
                                        equipamento.save(update_fields=["status"])
                                        registrar_movimentacao(
                                            equipamento, Movimentacao.Tipo.LOCACAO,
                                            f"Locado para {contrato.cliente} por "
                                            f"R$ {_reais(valor)} via Aditivo "
                                            f"{proximo} do contrato "
                                            f"{contrato.identificacao}.",
                                            request.user,
                                        )
                                salvo = True
                                break
                            except IntegrityError:
                                continue

                        if not salvo:
                            form.add_error(
                                None,
                                "Não foi possível registrar o aditivo agora "
                                "— outra pessoa salvou um aditivo neste "
                                "contrato ao mesmo tempo. Tente novamente.",
                            )
                        elif equipamentos:
                            messages.success(
                                request,
                                f"Aditivo {proximo} registrado com "
                                f"{len(equipamentos)} máquina(s) incluída(s).",
                            )
                            return redirect("contrato_detalhe", pk=contrato.pk)
                        else:
                            messages.success(request, f"Aditivo {proximo} registrado.")
                            return redirect("contrato_detalhe", pk=contrato.pk)
    else:
        # Abre com o valor atual: numa alteração que não muda o valor,
        # basta confirmar.
        form = AditivoForm(initial={"valor": contrato.valor_mensal_atual})
    return render(
        request, "inventario/aditivo_form.html",
        {"form": form, "contrato": contrato},
    )


@login_required
@permission_required("inventario.change_aditivo", raise_exception=True)
@exige_area(VER_CONTRATOS)
def aditivo_editar(request, pk):
    """Corrige descrição, data, PDF e observações de um aditivo já salvo.

    As máquinas do aditivo não mudam por aqui (ver AditivoEdicaoForm).
    """
    aditivo = get_object_or_404(Aditivo.objects.select_related("contrato"), pk=pk)
    contrato = aditivo.contrato
    if request.method == "POST":
        form = AditivoEdicaoForm(request.POST, request.FILES, instance=aditivo)
        if form.is_valid():
            form.save()
            messages.success(request, f"Aditivo {aditivo.numero} atualizado.")
            return redirect("contrato_detalhe", pk=contrato.pk)
    else:
        form = AditivoEdicaoForm(instance=aditivo)
    return render(
        request, "inventario/aditivo_editar.html",
        {"form": form, "aditivo": aditivo, "contrato": contrato},
    )


@login_required
@permission_required("inventario.delete_aditivo", raise_exception=True)
@exige_area(VER_CONTRATOS)
def aditivo_excluir(request, pk):
    aditivo = get_object_or_404(Aditivo, pk=pk)
    contrato = aditivo.contrato
    # Só permite excluir o último aditivo, para não furar a sequência/totais
    ultimo = contrato.aditivos.order_by("-numero").first()
    if aditivo.pk != ultimo.pk:
        messages.error(
            request,
            "Só é possível excluir o aditivo mais recente do contrato.",
        )
        return redirect("contrato_detalhe", pk=contrato.pk)
    # Máquinas que este aditivo incluiu: excluir o aditivo desfaz a inclusão
    # delas também, senão ficariam "Locadas" num contrato sem nenhum aditivo
    # ou locação que explique por quê.
    locacoes = list(aditivo.locacoes.select_related("equipamento"))
    if request.method == "POST":
        numero = aditivo.numero
        with transaction.atomic():
            for locacao in locacoes:
                equipamento = locacao.equipamento
                locacao.delete()
                # Só devolve a máquina a Disponível se não sobrar outra
                # locação ativa dela — não deveria acontecer, mas por
                # segurança não mexe no status se sobrar alguma.
                if not equipamento.locacoes.filter(ativa=True).exists():
                    equipamento.status = Equipamento.Status.DISPONIVEL
                    equipamento.save(update_fields=["status"])
                registrar_movimentacao(
                    equipamento, Movimentacao.Tipo.EDICAO,
                    f"Inclusão desfeita: o Aditivo {numero} do contrato "
                    f"{contrato.identificacao} foi excluído.",
                    request.user,
                )
            if aditivo.arquivo:
                aditivo.arquivo.delete(save=False)
            aditivo.delete()
        if locacoes:
            messages.success(
                request,
                f"Aditivo {numero} excluído — {len(locacoes)} máquina(s) "
                f"voltaram a ficar disponíveis.",
            )
        else:
            messages.success(request, f"Aditivo {numero} excluído.")
        return redirect("contrato_detalhe", pk=contrato.pk)
    return render(
        request, "inventario/aditivo_excluir.html",
        {"aditivo": aditivo, "contrato": contrato, "locacoes": locacoes},
    )


# ----- Faturamento por impressão (PrintWay) -----

@login_required
@permission_required("inventario.add_apuracaoimpressao", raise_exception=True)
@exige_area(VER_CONTRATOS)
def apuracao_impressao_novo(request, pk):
    contrato = get_object_or_404(Contrato, pk=pk)
    if request.method == "POST":
        form = ApuracaoImpressaoForm(request.POST, contrato=contrato)
        if form.is_valid():
            apuracao = form.save(commit=False)
            apuracao.contrato = contrato
            apuracao.criado_por = request.user
            apuracao.save()
            messages.success(
                request,
                f"Faturamento de {apuracao.mes_referencia.strftime('%m/%Y')} lançado.",
            )
            return redirect("contrato_detalhe", pk=contrato.pk)
    else:
        form = ApuracaoImpressaoForm(contrato=contrato)
    return render(
        request, "inventario/apuracao_impressao_form.html",
        {"form": form, "contrato": contrato},
    )


@login_required
@permission_required("inventario.change_apuracaoimpressao", raise_exception=True)
@exige_area(VER_CONTRATOS)
def apuracao_impressao_editar(request, pk):
    apuracao = get_object_or_404(ApuracaoImpressao.objects.select_related("contrato"), pk=pk)
    contrato = apuracao.contrato
    if request.method == "POST":
        form = ApuracaoImpressaoForm(request.POST, instance=apuracao, contrato=contrato)
        if form.is_valid():
            form.save()
            messages.success(request, "Lançamento atualizado.")
            return redirect("contrato_detalhe", pk=contrato.pk)
    else:
        form = ApuracaoImpressaoForm(instance=apuracao, contrato=contrato)
    return render(
        request, "inventario/apuracao_impressao_editar.html",
        {"form": form, "apuracao": apuracao, "contrato": contrato},
    )


@login_required
@permission_required("inventario.delete_apuracaoimpressao", raise_exception=True)
@exige_area(VER_CONTRATOS)
def apuracao_impressao_excluir(request, pk):
    apuracao = get_object_or_404(ApuracaoImpressao.objects.select_related("contrato"), pk=pk)
    contrato = apuracao.contrato
    if request.method == "POST":
        mes = apuracao.mes_referencia.strftime("%m/%Y")
        apuracao.delete()
        messages.success(request, f"Lançamento de {mes} excluído.")
        return redirect("contrato_detalhe", pk=contrato.pk)
    return render(
        request, "inventario/apuracao_impressao_excluir.html",
        {"apuracao": apuracao, "contrato": contrato},
    )


# ----- PDFs anexados (área restrita) -----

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


def _entregar_pdf(arquivo):
    """Devolve o PDF para abrir no navegador.

    Os PDFs não ficam mais numa URL pública: quem quiser abrir passa por aqui
    e o Django confere a permissão antes de entregar o arquivo.
    """
    if not arquivo:
        raise Http404("Nenhum PDF anexado.")
    try:
        return FileResponse(
            arquivo.open("rb"),
            content_type="application/pdf",
            filename=os.path.basename(arquivo.name),
        )
    except FileNotFoundError:
        raise Http404("O arquivo não está mais na pasta media.")


@login_required
@exige_area(VER_PDFS)
def contrato_pdf(request, pk):
    contrato = get_object_or_404(Contrato, pk=pk)
    _registra_acesso(request, AcessoRegistrado.Acao.CONTRATO_PDF, str(contrato))
    return _entregar_pdf(contrato.arquivo)


@login_required
@exige_area(VER_PDFS)
def aditivo_pdf(request, pk):
    aditivo = get_object_or_404(Aditivo, pk=pk)
    _registra_acesso(request, AcessoRegistrado.Acao.ADITIVO_PDF, str(aditivo))
    return _entregar_pdf(aditivo.arquivo)


# ----- Usuários e permissões (só o Analista) -----

@login_required
@exige_analista
def permissoes_usuarios(request):
    """Tela onde o Analista escolhe o perfil de cada usuário e libera as
    áreas restritas.

    O Analista não aparece na lista de propósito: ele enxerga tudo e não teria
    como se tirar do próprio acesso.
    """
    analista = usuario_analista()
    usuarios = (
        get_user_model().objects
        .exclude(pk=analista.pk)
        .prefetch_related("user_permissions", "groups__permissions")
        .order_by("username")
    )
    permissoes = {
        codigo: Permission.objects.get(
            content_type__app_label="inventario", codename=codigo
        )
        for codigo, _, _ in AREAS
    }
    codigos_perfil = {codigo for codigo, _, _ in PERFIS}

    if request.method == "POST":
        alterados = 0
        for usuario in usuarios:
            grupos = {g.name for g in usuario.groups.all()}
            perfil = request.POST.get(f"perfil_{usuario.pk}", "")
            if perfil in codigos_perfil and perfil != perfil_do_usuario(usuario, grupos):
                aplica_perfil(usuario, perfil)
                alterados += 1
            for codigo, _, _ in AREAS:
                marcado = f"{codigo}_{usuario.pk}" in request.POST
                tinha = permissoes[codigo] in usuario.user_permissions.all()
                if marcado and not tinha:
                    usuario.user_permissions.add(permissoes[codigo])
                    alterados += 1
                elif not marcado and tinha:
                    usuario.user_permissions.remove(permissoes[codigo])
                    alterados += 1
        if alterados:
            messages.success(request, "Permissões salvas.")
        else:
            messages.info(request, "Nada mudou nas permissões.")
        return redirect("permissoes_usuarios")

    # Monta a tabela: uma linha por usuário, uma coluna por área
    linhas = []
    for usuario in usuarios:
        grupos = {g.name for g in usuario.groups.all()}
        do_grupo = {
            p.codename
            for grupo in usuario.groups.all()
            for p in grupo.permissions.all()
        }
        diretas = {p.codename for p in usuario.user_permissions.all()}
        linhas.append({
            "usuario": usuario,
            "perfil": perfil_do_usuario(usuario, grupos),
            "areas": [
                {
                    "codigo": codigo,
                    "marcado": codigo in diretas,
                    "via_grupo": codigo in do_grupo,
                }
                for codigo, _, _ in AREAS
            ],
        })

    return render(
        request, "inventario/permissoes.html",
        {"analista": analista, "linhas": linhas, "areas": AREAS, "perfis": PERFIS},
    )


@login_required
@exige_analista
def usuario_trocar_senha(request, pk):
    """O Analista define uma senha nova para quem esqueceu a sua.

    Usa o formulário padrão do Django: senha nova duas vezes e as mesmas
    regras de senha do sistema (tamanho mínimo, não pode ser comum, etc.).
    Trocar a senha desconecta a pessoa de onde ela estiver logada.

    A senha do próprio Analista não passa por aqui — ele troca a dele em
    /admin/, como sempre.
    """
    from django.contrib.auth.forms import SetPasswordForm

    usuario = get_object_or_404(get_user_model(), pk=pk)
    if usuario.pk == usuario_analista().pk:
        raise Http404
    if request.method == "POST":
        form = SetPasswordForm(usuario, request.POST)
        if form.is_valid():
            form.save()
            messages.success(
                request,
                f"Senha de {usuario.get_username()} alterada. Passe a senha "
                f"nova para a pessoa — ela vai precisar entrar de novo.",
            )
            return redirect("permissoes_usuarios")
    else:
        form = SetPasswordForm(usuario)
    for campo in form.fields.values():
        campo.widget.attrs.update({"class": "form-control", "autocomplete": "new-password"})
    return render(
        request, "inventario/usuario_trocar_senha.html",
        {"usuario": usuario, "form": form},
    )


# ----- Chamados e Ordem de Serviço -----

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


def _confere_chamado_visivel(user, chamado):
    """403 para quem abre a OS de outro técnico (o painel mostra todas)."""
    if not ve_todos_os_chamados(user) and chamado.tecnico_id != user.pk:
        raise PermissionDenied


def _chamados_filtrados(request, status_padrao=None):
    """Aplica os filtros do painel de chamados e do histórico.

    Devolve (queryset, filtros) — `filtros` volta para o template deixar os
    campos preenchidos do jeito que o usuário escolheu.

    `status_padrao` é o status usado quando a pessoa **ainda não escolheu
    nada** — quando `status` não vem na URL. A distinção importa: o
    formulário sempre manda o campo, mesmo vazio, e vazio significa "quero
    todos, escolhi isso". Só o endereço pelado (`/chamados/`) cai no padrão.

    A lista usa isso para abrir mostrando só os chamados em aberto; o
    histórico não usa, porque histórico sem os encerrados não é histórico.
    """
    if "status" in request.GET:
        status = request.GET["status"].strip()
    else:
        status = status_padrao or ""
    tecnico_id = request.GET.get("tecnico", "").strip()
    cliente_id = request.GET.get("cliente", "").strip()
    de = request.GET.get("de", "").strip()
    ate = request.GET.get("ate", "").strip()

    chamados = _chamados_visiveis(request.user).select_related(
        "equipamento", "equipamento__produto", "tecnico", "cliente",
        "aberto_por", "encerrado_por",
    )
    if status == Chamado.Status.ENCERRADO:
        # O atalho "Encerrados" traz também os cancelados — os dois já
        # saíram do fluxo de atendimento, só o filtro exato da lista (o
        # <select>) isola um cancelado se alguém quiser só eles.
        chamados = chamados.filter(
            status__in=[Chamado.Status.ENCERRADO, Chamado.Status.CANCELADO]
        )
    elif status:
        chamados = chamados.filter(status=status)
    if tecnico_id:
        chamados = chamados.filter(tecnico_id=tecnico_id)
    if cliente_id:
        chamados = chamados.filter(cliente_id=cliente_id)
    if de:
        chamados = chamados.filter(aberto_em__date__gte=de)
    if ate:
        chamados = chamados.filter(aberto_em__date__lte=ate)

    filtros = {
        "status": status,
        "tecnico": tecnico_id,
        "cliente": cliente_id,
        "de": de,
        "ate": ate,
        "status_choices": Chamado.Status.choices,
        "tecnicos": get_user_model().objects
            .filter(chamados_designados__isnull=False)
            .distinct().order_by("username"),
        # Só os clientes que já tiveram atendimento — um cliente sem chamado
        # na lista só levaria a um resultado vazio.
        "clientes": Cliente.objects
            .filter(chamados__isnull=False)
            .distinct().order_by("nome"),
    }
    return chamados, filtros


@login_required
@exige_chamados
def chamado_lista(request):
    """Painel de chamados: tudo que a recepção abriu, com filtros.

    Abre mostrando **só os chamados em aberto** — que é o que alguém quer ver
    ao entrar aqui. Os encerrados só se acumulam, e depois de alguns meses
    eram eles que dominavam a tela. Ficam a um clique de distância, no botão
    do topo.
    """
    chamados, filtros = _chamados_filtrados(
        request, status_padrao=Chamado.Status.ABERTO
    )
    visiveis = _chamados_visiveis(request.user)
    contexto = {
        # Seleção para excluir: só o Analista, e só na lista de encerrados
        "pode_excluir": (
            eh_analista(request.user) and filtros["status"] == Chamado.Status.ENCERRADO
        ),
        "chamados": chamados,
        "total": chamados.count(),
        "abertos": visiveis.filter(status=Chamado.Status.ABERTO).count(),
        "qtd_encerrados": visiveis.filter(
            status__in=[Chamado.Status.ENCERRADO, Chamado.Status.CANCELADO]
        ).count(),
    }
    contexto.update(filtros)
    return render(request, "inventario/chamado_lista.html", contexto)


@login_required
@permission_required("inventario.add_chamado", raise_exception=True)
@exige_chamados
def chamado_novo(request):
    """Abertura do chamado na recepção.

    A hora de abertura é a hora em que este formulário é salvo — o campo
    `aberto_em` é preenchido sozinho (auto_now_add), ninguém digita.
    """
    if request.method == "POST":
        form = ChamadoAberturaForm(request.POST)
        if form.is_valid():
            chamado = form.save(commit=False)
            chamado.aberto_por = request.user
            chamado.save()
            notificacoes.avisa_tecnico(chamado)
            messages.success(
                request,
                f"Chamado aberto — Ordem de Serviço {chamado.numero_os}. "
                f"Imprima a OS física (o botão está aí em cima) e entregue "
                f"ao técnico.",
            )
            return redirect("chamado_detalhe", pk=chamado.pk)
    else:
        form = ChamadoAberturaForm()
    return render(request, "inventario/chamado_form.html", {"form": form})


@login_required
@permission_required("inventario.add_chamado", raise_exception=True)
@exige_chamados
def chamado_editar(request, pk):
    """Corrige cliente, máquina, urgência, descrição, técnico ou quem pediu.

    Fica com quem abre chamado (Recepção), não com o técnico: o técnico só
    registra o que fez e encerra. A OS continua com o mesmo número.
    """
    chamado = get_object_or_404(
        Chamado.objects.select_related("equipamento", "cliente"), pk=pk
    )
    if request.method == "POST":
        tecnico_anterior_id = chamado.tecnico_id
        form = ChamadoEdicaoForm(request.POST, instance=chamado)
        if form.is_valid():
            form.save()
            if chamado.tecnico_id != tecnico_anterior_id:
                notificacoes.avisa_tecnico(chamado)
            messages.success(
                request, f"Ordem de Serviço {chamado.numero_os} atualizada."
            )
            return redirect("chamado_detalhe", pk=chamado.pk)
    else:
        form = ChamadoEdicaoForm(instance=chamado)
    locacao = chamado.equipamento.locacao_ativa
    return render(
        request, "inventario/chamado_editar.html",
        {
            "form": form,
            "chamado": chamado,
            "dono_atual": locacao.cliente if locacao else None,
        },
    )


@login_required
@exige_analista
def chamado_excluir(request):
    """Exclui os chamados encerrados marcados na lista — só o Analista.

    Primeiro mostra a lista do que vai sumir; só apaga depois do "Sim,
    excluir". Chamado em aberto nunca entra, mesmo que o id venha no POST.
    O número das OS novas continua de onde parou (o SQLite não reaproveita
    id de linha apagada) — a menos que a exclusão apague **todos** os
    chamados e o Analista marque "recomeçar": aí a próxima OS volta a ser a
    0001. Só nesse caso, para nunca sair uma OS com o número de outra que
    ainda existe.
    """
    if request.method != "POST":
        return redirect(f"{reverse('chamado_lista')}?status=ENCERRADO")
    ids = [i for i in request.POST.getlist("chamados") if i.isdigit()]
    chamados = list(
        Chamado.objects.filter(pk__in=ids, status=Chamado.Status.ENCERRADO)
        .select_related("equipamento", "cliente", "tecnico")
        .order_by("pk")
    )
    voltar = f"{reverse('chamado_lista')}?status=ENCERRADO"
    if not chamados:
        messages.info(request, "Marque ao menos um chamado encerrado para excluir.")
        return redirect(voltar)

    apaga_todos = not Chamado.objects.exclude(
        pk__in=[c.pk for c in chamados]
    ).exists()

    if "confirmar" in request.POST:
        numeros = ", ".join(c.numero_os for c in chamados)
        recomecou = False
        with transaction.atomic():
            for chamado in chamados:
                if chamado.arquivo_os:
                    chamado.arquivo_os.delete(save=False)
                chamado.delete()
            # Confere de novo aqui dentro: alguém pode ter aberto um chamado
            # entre a tela de confirmação e o clique.
            if "recomecar" in request.POST and not Chamado.objects.exists():
                _recomeca_numeracao_das_os()
                recomecou = True
        mensagem = f"{len(chamados)} chamado(s) excluído(s): OS {numeros}."
        if recomecou:
            mensagem += " A próxima OS será a 0001."
        messages.success(request, mensagem)
        return redirect(voltar)

    return render(
        request, "inventario/chamado_excluir.html",
        {"chamados": chamados, "voltar": voltar, "apaga_todos": apaga_todos},
    )


def _recomeca_numeracao_das_os():
    """Zera o contador de id dos chamados (a OS é o id: 0001, 0002...).

    Usa o SQL que o próprio Django gera para o banco em uso — SQLite hoje,
    PostgreSQL se um dia mudar. Só pode rodar com a tabela vazia.
    """
    from django.core.management.color import no_style
    from django.db import connection

    comandos = connection.ops.sequence_reset_by_name_sql(
        no_style(), [{"table": Chamado._meta.db_table, "column": "id"}]
    )
    with connection.cursor() as cursor:
        for sql in comandos:
            cursor.execute(sql)


@login_required
@exige_chamados
def chamado_detalhe(request, pk):
    """A Ordem de Serviço: a ficha completa do chamado.

    É aqui que o técnico escreve o que fez e encerra — e o encerramento grava
    a data e a hora exatas, sem ninguém digitar.
    """
    chamado = get_object_or_404(
        Chamado.objects.select_related(
            "equipamento", "equipamento__produto", "tecnico", "cliente",
            "aberto_por", "encerrado_por",
        ),
        pk=pk,
    )
    _confere_chamado_visivel(request.user, chamado)
    pode_encerrar = request.user.has_perm("inventario.change_chamado")
    pode_cancelar = pode_cancelar_chamado(request.user)

    if request.method == "POST":
        if not pode_encerrar:
            raise PermissionDenied
        # Anexo avulso: a folha assinada chegou depois, com a OS já encerrada.
        if "anexar" in request.POST:
            anexo = ChamadoAnexoForm(
                request.POST, request.FILES, instance=chamado
            )
            if anexo.is_valid():
                anexo.save()
                messages.success(
                    request,
                    f"OS digitalizada anexada à Ordem de Serviço "
                    f"{chamado.numero_os}.",
                )
                return redirect("chamado_detalhe", pk=chamado.pk)
            return render(
                request, "inventario/chamado_detalhe.html",
                {
                    "chamado": chamado,
                    "form": ChamadoEncerramentoForm(instance=chamado),
                    "anexo_form": anexo,
                    "pode_encerrar": pode_encerrar,
                    "pode_cancelar": pode_cancelar,
                },
            )
        if chamado.finalizado:
            messages.info(request, "Este chamado já foi encerrado ou cancelado.")
            return redirect("chamado_detalhe", pk=chamado.pk)
        form = ChamadoEncerramentoForm(
            request.POST, request.FILES, instance=chamado
        )
        if form.is_valid():
            chamado = form.save(commit=False)
            chamado.status = Chamado.Status.ENCERRADO
            chamado.encerrado_em = timezone.now()
            chamado.encerrado_por = request.user
            chamado.save()
            messages.success(
                request,
                f"Ordem de Serviço {chamado.numero_os} encerrada "
                f"({chamado.duracao_texto} de atendimento).",
            )
            return redirect("chamado_detalhe", pk=chamado.pk)
    else:
        form = ChamadoEncerramentoForm(instance=chamado)

    return render(
        request, "inventario/chamado_detalhe.html",
        {
            "chamado": chamado,
            "form": form,
            "anexo_form": ChamadoAnexoForm(),
            "cancelamento_form": ChamadoCancelamentoForm(),
            "pode_encerrar": pode_encerrar,
            "pode_cancelar": pode_cancelar,
        },
    )


@login_required
@exige_chamados
def chamado_cancelar(request, pk):
    """Cancela o chamado — para quando não havia necessidade de atendimento.

    Só o Analista e a Recepção cancelam (ver `pode_cancelar_chamado`); exige
    motivo. Chamado já encerrado ou cancelado não pode ser cancelado de novo.
    """
    chamado = get_object_or_404(Chamado, pk=pk)
    _confere_chamado_visivel(request.user, chamado)
    if not pode_cancelar_chamado(request.user):
        raise PermissionDenied
    if request.method != "POST":
        return redirect("chamado_detalhe", pk=chamado.pk)
    if chamado.finalizado:
        messages.info(request, "Este chamado já foi encerrado ou cancelado.")
        return redirect("chamado_detalhe", pk=chamado.pk)

    form = ChamadoCancelamentoForm(request.POST, instance=chamado)
    if form.is_valid():
        chamado = form.save(commit=False)
        chamado.status = Chamado.Status.CANCELADO
        chamado.cancelado_em = timezone.now()
        chamado.cancelado_por = request.user
        chamado.save()
        messages.success(
            request, f"Ordem de Serviço {chamado.numero_os} cancelada."
        )
    else:
        messages.error(request, "Diga o motivo antes de cancelar o chamado.")
    return redirect("chamado_detalhe", pk=chamado.pk)


def _marca_chamados():
    """Uma "impressão digital" do estado dos chamados, em UMA consulta só.

    É o que a sentinela do painel compara de 3 em 3 segundos. Muda quando:
    entra chamado novo (`ultimo` sobe), alguém encerra (`abertos` cai e
    `ultimo_encerramento` muda). Qualquer uma dessas coisas faz a tela da
    área técnica buscar os cartões na hora, sem esperar o ciclo de 15s.

    O ponto é o custo: montar o painel inteiro são ~7 consultas mais o HTML
    de todos os cartões. Isto aqui é uma linha de agregação e uns 40 bytes de
    resposta — barato o bastante para rodar a cada 3 segundos o dia inteiro.
    """
    resumo = Chamado.objects.aggregate(
        ultimo=Max("id"),
        abertos=Count("id", filter=Q(status=Chamado.Status.ABERTO)),
        ultimo_encerramento=Max("encerrado_em"),
    )
    return "%s|%s|%s" % (
        resumo["ultimo"] or 0,
        resumo["abertos"] or 0,
        resumo["ultimo_encerramento"] or "",
    )


def _painel_dados():
    """O que o painel da área técnica mostra.

    Em cima os chamados em aberto (urgente na frente); embaixo os que foram
    encerrados hoje, para a equipe ver o que já saiu sem precisar abrir outra
    tela. `ultimo_id` é o maior número de OS já gravado — é ele que o painel
    compara a cada atualização para saber que entrou chamado novo e apitar.
    """
    base = Chamado.objects.select_related(
        "equipamento", "equipamento__produto", "tecnico", "cliente",
        "aberto_por", "encerrado_por",
    )
    limite_atraso = timezone.now() - timedelta(hours=Chamado.HORAS_ATE_ATRASO)
    abertos = (
        base.filter(status=Chamado.Status.ABERTO)
        .annotate(
            # Quem passou das 24h vai para o topo, seja qual for a urgência:
            # esperar um dia inteiro é o problema mais grave do painel.
            atraso=Case(
                When(aberto_em__lte=limite_atraso, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            ),
            # Depois: urgente na frente, normal, leve — e dentro de cada grupo
            # o mais antigo primeiro, que é quem está esperando há mais tempo.
            peso=Case(
                When(prioridade=Chamado.Prioridade.URGENTE, then=Value(1)),
                When(prioridade=Chamado.Prioridade.NORMAL, then=Value(2)),
                default=Value(3),
                output_field=IntegerField(),
            ),
        )
        .order_by("atraso", "peso", "aberto_em")
    )
    encerrados = (
        base.filter(
            status=Chamado.Status.ENCERRADO,
            encerrado_em__date=timezone.localdate(),
        )
        .order_by("-encerrado_em")
    )
    ultimo = Chamado.objects.order_by("-id").first()
    return {
        "chamados": abertos,
        "encerrados": encerrados,
        "total": abertos.count(),
        "urgentes": abertos.filter(
            prioridade=Chamado.Prioridade.URGENTE
        ).count(),
        "qtd_encerrados": encerrados.count(),
        "atrasados": abertos.filter(aberto_em__lte=limite_atraso).count(),
        "horas_ate_atraso": Chamado.HORAS_ATE_ATRASO,
        "ultimo_id": ultimo.pk if ultimo else 0,
        "ultimo_urgente": bool(ultimo and ultimo.urgente),
        "agora": timezone.now(),
        "segundos_atualizacao": 15,
        # De quanto em quanto tempo a sentinela pergunta "mudou alguma coisa?".
        # É este número que define em quantos segundos o chamado aberto na
        # recepção aparece na TV da área técnica.
        "segundos_sentinela": 3,
        "marca": _marca_chamados(),
    }


@login_required
@exige_chamados
def chamado_imprimir(request, pk):
    """A Ordem de Serviço em papel, do jeito que vai para a impressora.

    Sai com o **mesmo número** da OS do sistema — é por ele que a folha
    preenchida e assinada volta a ser ligada a esta ordem na hora de anexar
    a digitalização.
    """
    chamado = get_object_or_404(
        Chamado.objects.select_related(
            "equipamento", "equipamento__produto", "tecnico", "cliente",
            "aberto_por",
        ),
        pk=pk,
    )
    _confere_chamado_visivel(request.user, chamado)
    return render(
        request, "inventario/chamado_imprimir.html", {"chamado": chamado}
    )


@login_required
@exige_chamados
def chamado_arquivo(request, pk):
    """Abre a OS digitalizada anexada ao chamado.

    Passa pelo Django (e não por uma URL pública em media/) para que só quem
    está logado consiga abrir o comprovante assinado.
    """
    chamado = get_object_or_404(Chamado, pk=pk)
    _confere_chamado_visivel(request.user, chamado)
    arquivo = chamado.arquivo_os
    if not arquivo:
        raise Http404("Nenhuma OS digitalizada anexada a este chamado.")
    nome = os.path.basename(arquivo.name)
    tipos = {
        ".pdf": "application/pdf", ".png": "image/png",
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    }
    tipo = tipos.get(os.path.splitext(nome)[1].lower(), "application/octet-stream")
    try:
        return FileResponse(arquivo.open("rb"), content_type=tipo, filename=nome)
    except FileNotFoundError:
        raise Http404("O arquivo não está mais na pasta media.")


@login_required
@exige_chamados
def chamado_painel(request):
    """Painel da área técnica — a tela que fica no monitor transmitindo.

    Letra grande, fundo escuro e atualização sozinha. A primeira carga vem
    montada daqui; da segunda em diante quem atualiza é o JavaScript, por
    `chamado_painel_dados`.
    """
    return render(request, "inventario/chamado_painel.html", _painel_dados())


def chamado_painel_dados(request):
    """Os cartões do painel em JSON, para a tela se atualizar sem recarregar.

    Recarregar a página inteira (o velho `<meta refresh>`) **matava o alerta
    sonoro**: o navegador só deixa tocar som depois de um clique do usuário, e
    a cada reload essa liberação era perdida. Trocando o reload por esta busca
    em segundo plano, o clique em "Ativar som" vale para o dia inteiro.

    O HTML sai do mesmo `_painel_cards.html` que a primeira carga usa — assim
    o cartão é escrito num lugar só.

    **Sem `@login_required` de propósito.** O decorator responde a sessão
    caída com um *redirect* para a tela de login — que chega no JavaScript
    como uma página HTML com status 200. O `r.json()` quebrava, o erro caía
    no `catch` e o painel congelava na TV sem avisar ninguém: a tela continua
    lá, bonita, mostrando o quadro de meia hora atrás. Respondendo **401 em
    JSON**, o painel sabe que a sessão caiu e mostra o aviso na tela.
    """
    if not request.user.is_authenticated:
        return JsonResponse({"erro": "sessao_expirada"}, status=401)
    if not pode_ver_chamados(request.user):
        return JsonResponse({"erro": "sem_permissao"}, status=403)

    dados = _painel_dados()
    resposta = JsonResponse({
        "html": render_to_string(
            "inventario/_painel_cards.html", dados, request=request
        ),
        "total": dados["total"],
        "urgentes": dados["urgentes"],
        "qtd_encerrados": dados["qtd_encerrados"],
        "atrasados": dados["atrasados"],
        "ultimo_id": dados["ultimo_id"],
        "ultimo_urgente": dados["ultimo_urgente"],
        "marca": dados["marca"],
        "agora": timezone.localtime(dados["agora"]).strftime("%d/%m/%Y %H:%M:%S"),
    })
    # O painel pede sempre o estado de AGORA. Uma resposta guardada em cache
    # (pelo navegador ou por qualquer proxy no caminho) é, literalmente, o
    # chamado novo não aparecendo na tela.
    resposta["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resposta


def chamado_painel_sinal(request):
    """A sentinela: responde só "o estado é este" e nada mais.

    O painel pergunta de 3 em 3 segundos. Enquanto a resposta for igual à
    anterior, ninguém busca nada — a tela fica quieta. Na hora que a recepção
    salva um chamado, a resposta muda e o painel vai buscar os cartões na
    mesma hora, apita e pisca.

    É este endereço que faz o chamado aparecer "na hora" na área técnica sem
    pedir ao servidor que monte o painel inteiro 20 vezes por minuto.
    """
    if not request.user.is_authenticated:
        return JsonResponse({"erro": "sessao_expirada"}, status=401)
    if not pode_ver_chamados(request.user):
        return JsonResponse({"erro": "sem_permissao"}, status=403)
    resposta = JsonResponse({"marca": _marca_chamados()})
    resposta["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resposta


@login_required
@exige_chamados
def chamado_historico(request):
    """Histórico por técnico, para o gerente técnico.

    Cada linha mostra a hora que o chamado foi aberto, a hora que foi
    encerrado e quanto tempo levou. Em cima, o resumo de cada técnico.
    """
    chamados, filtros = _chamados_filtrados(request)
    chamados = chamados.order_by("tecnico__username", "-aberto_em")

    # Junta os chamados por técnico e vai somando o tempo dos encerrados.
    # Cancelado não conta como aberto nem como encerrado — não teve
    # atendimento de fato, só entra no total e na lista de chamados.
    resumo = {}
    for chamado in chamados:
        nome = chamado.tecnico.get_username() if chamado.tecnico else "— sem técnico —"
        dados = resumo.setdefault(nome, {
            "total": 0, "abertos": 0, "encerrados": 0, "cancelados": 0,
            "segundos": 0.0, "chamados": [],
        })
        dados["total"] += 1
        dados["chamados"].append(chamado)
        if chamado.cancelado:
            dados["cancelados"] += 1
        elif chamado.encerrado:
            dados["encerrados"] += 1
            if chamado.duracao:
                dados["segundos"] += chamado.duracao.total_seconds()
        else:
            dados["abertos"] += 1

    linhas = []
    for nome, dados in sorted(resumo.items()):
        if dados["encerrados"]:
            total_tempo = formata_duracao(timedelta(seconds=dados["segundos"]))
            medio = formata_duracao(
                timedelta(seconds=dados["segundos"] / dados["encerrados"])
            )
        else:
            total_tempo = medio = "—"
        linhas.append({
            "nome": nome,
            "total": dados["total"],
            "abertos": dados["abertos"],
            "encerrados": dados["encerrados"],
            "cancelados": dados["cancelados"],
            "tempo_total": total_tempo,
            "tempo_medio": medio,
            "chamados": dados["chamados"],
        })

    contexto = {"linhas": linhas, "total": chamados.count()}
    contexto.update(filtros)
    return render(request, "inventario/chamado_historico.html", contexto)


# ----- Planilhas em Excel -----

def _entrega_planilha(livro, nome):
    resposta = HttpResponse(
        planilhas.em_bytes(livro),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    hoje = timezone.localdate().strftime("%Y-%m-%d")
    resposta["Content-Disposition"] = f'attachment; filename="{nome}-{hoje}.xlsx"'
    return resposta


@login_required
def planilha_maquinas_locadas(request):
    """Todas as máquinas locadas hoje, ou só as de um cliente (?cliente=)."""
    cliente = None
    if request.GET.get("cliente", "").isdigit():
        cliente = get_object_or_404(Cliente, pk=request.GET["cliente"])
    livro = planilhas.maquinas_locadas(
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

    Só existe com uma situação escolhida (Disponível, Locado, Em manutenção
    ou Baixado). Se o filtro não trouxer nenhuma máquina, volta para a tela
    avisando, em vez de entregar uma planilha vazia.
    """
    equipamentos, filtros = _equipamentos_filtrados(request)
    status = filtros["status_atual"]
    rotulos = dict(Equipamento.Status.choices)
    voltar = f"{reverse('equipamento_lista')}?{request.GET.urlencode()}"
    if status not in rotulos:
        messages.info(request, "Escolha uma situação para baixar o Excel.")
        return redirect(voltar)
    if not equipamentos.exists():
        messages.info(
            request,
            f"Nenhum equipamento com a situação {rotulos[status]} neste filtro. "
            f"Nenhum arquivo foi gerado.",
        )
        return redirect(voltar)

    livro = planilhas.equipamentos(
        equipamentos, titulo=rotulos[status],
        com_locacao=status == Equipamento.Status.LOCADO,
        com_contrato=pode_ver_contratos(request.user),
    )
    _registra_acesso(request, AcessoRegistrado.Acao.PLANILHA_EQUIPAMENTOS, rotulos[status])
    return _entrega_planilha(livro, f"equipamentos-{slugify(rotulos[status])}")


# ----- Dashboard Gerencial -----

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
    return _entrega_planilha(planilhas.dashboard_mensal(dados, cliente), nome)


@login_required
@exige_area(VER_TAREFAS)
def tarefas_abrir(request):
    """Aba Tarefas: abre o Sistema de Tarefas já logado, sem pedir senha.

    Gera um passe que vale 60 segundos e uma vez só (ver tarefas_sso.py) e
    manda o navegador para o Sistema de Tarefas com o passe no fragmento do
    endereço. Lá, o passe é conferido e o painel abre no perfil ligado a este
    login do StockLink.
    """
    passe = tarefas_sso.gera_passe(request.user.get_username())
    if passe is None:
        messages.error(
            request,
            "O acesso ao Sistema de Tarefas ainda não foi configurado neste "
            "servidor (falta a chave TAREFAS_SSO_SECRET). Avise o Analista.",
        )
        return redirect("equipamento_lista")
    resposta = redirect(tarefas_sso.endereco_de_entrada(passe))
    # O passe não pode ficar guardado em cache nem vazar pelo Referer
    resposta["Cache-Control"] = "no-store"
    resposta["Referrer-Policy"] = "no-referrer"
    return resposta
