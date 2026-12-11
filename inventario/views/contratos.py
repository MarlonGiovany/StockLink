"""Views de contratos (extraído de views.py)."""

from decimal import Decimal, InvalidOperation
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.db import IntegrityError, transaction
from django.db.models import Count, Max, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render

from ._comuns import registrar_movimentacao

from ..forms import (
    AditivoEdicaoForm,
    AditivoForm,
    ApuracaoImpressaoForm,
    CancelamentoContratoForm,
    ContratoForm,
    ValorEmLoteForm,
)

from ..models import (
    Aditivo,
    ApuracaoImpressao,
    Contrato,
    Equipamento,
    Locacao,
    Movimentacao,
)

from ..permissoes import (
    VER_CONTRATOS,
    exige_area,
)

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
    ordenar = request.GET.get("ordenar", "cliente_asc")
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

    campo = ORDENS_CONTRATO.get(ordenar, ORDENS_CONTRATO["cliente_asc"])[0]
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
