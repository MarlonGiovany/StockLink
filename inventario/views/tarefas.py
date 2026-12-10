"""Views de tarefas (extraído de views.py)."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect

from .. import tarefas_sso

from ..permissoes import (
    VER_TAREFAS,
    exige_area,
)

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
