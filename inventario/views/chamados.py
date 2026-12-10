"""Views de chamados (extraído de views.py)."""

import os
from datetime import timedelta
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Case, Count, IntegerField, Max, Q, Value, When
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from .. import notificacoes

from ._comuns import _chamados_visiveis

from ..forms import (
    ChamadoAberturaForm,
    ChamadoAnexoForm,
    ChamadoCancelamentoForm,
    ChamadoEdicaoForm,
    ChamadoEncerramentoForm,
)

from ..models import (
    Chamado,
    Cliente,
    formata_duracao,
)

from ..permissoes import (
    eh_analista,
    exige_analista,
    exige_chamados,
    pode_cancelar_chamado,
    pode_ver_chamados,
    ve_todos_os_chamados,
)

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
