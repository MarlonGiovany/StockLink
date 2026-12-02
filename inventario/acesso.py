"""Limite de tentativas de login.

Quem erra a senha 5 vezes em 15 minutos, com o mesmo usuário e do mesmo IP,
fica sem conseguir entrar até os erros mais antigos saírem da janela de 15
minutos — nem com a senha certa. É o que impede alguém na internet de ficar
testando senhas no usuário Admin sem parar.

A trava é por usuário + IP: quem tenta de fora não consegue trancar a
recepção, que entra de outro endereço.

Segunda trava: por usuário, em qualquer IP
-------------------------------------------

A trava acima não pega um ataque espalhado por muitos endereços (lista de
proxies, botnet): cada IP sozinho nunca chega aos 5 erros. Por isso existe
um segundo limite, por usuário sem olhar o IP — bem mais alto e com janela
mais larga (20 erros em 1 hora, de qualquer endereço), para não travar o uso
normal (ninguém erra a senha 20 vezes numa hora), só quem testa senha
trocando de endereço a cada poucas tentativas.
"""

from datetime import timedelta

from django import forms
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth.forms import AuthenticationForm
from django.utils import timezone

from .models import TentativaDeLogin

LIMITE_DE_ERROS = 5
MINUTOS_DE_BLOQUEIO = 15

# Segunda trava (ver docstring do módulo): por usuário, somando todos os IPs.
LIMITE_GLOBAL_DE_ERROS = 20
MINUTOS_DE_BLOQUEIO_GLOBAL = 60

MENSAGEM_BLOQUEIO = (
    f"Muitas tentativas com senha errada. Por segurança, o login deste "
    f"usuário está bloqueado por até {MINUTOS_DE_BLOQUEIO} minutos. "
    f"Aguarde e tente de novo."
)


def ip_do_pedido(request):
    """O IP de quem está tentando entrar.

    No PythonAnywhere o pedido chega pelo proxy deles, que põe o IP
    verdadeiro no cabeçalho X-Real-IP; sem proxy (no computador de
    desenvolvimento) vale o REMOTE_ADDR.
    """
    if request is None:
        return ""
    meta = request.META
    return (meta.get("HTTP_X_REAL_IP") or meta.get("REMOTE_ADDR") or "")[:45]


def _chave_usuario(usuario):
    # "admin" e "ADMIN" contam como o mesmo usuário: quem testa senhas não
    # ganha tentativas extras trocando maiúsculas.
    return (usuario or "").strip().casefold()[:150]


def _inicio_da_janela():
    return timezone.now() - timedelta(minutes=MINUTOS_DE_BLOQUEIO)


def _inicio_da_janela_global():
    return timezone.now() - timedelta(minutes=MINUTOS_DE_BLOQUEIO_GLOBAL)


def esta_bloqueado(usuario, ip):
    chave = _chave_usuario(usuario)
    bloqueado_no_ip = TentativaDeLogin.objects.filter(
        usuario=chave, ip=ip, quando__gte=_inicio_da_janela()
    ).count() >= LIMITE_DE_ERROS
    if bloqueado_no_ip:
        return True
    # Não bateu o limite num IP só, mas muitos erros vindos de endereços
    # diferentes também bloqueiam — é a trava contra ataque distribuído.
    return TentativaDeLogin.objects.filter(
        usuario=chave, quando__gte=_inicio_da_janela_global()
    ).count() >= LIMITE_GLOBAL_DE_ERROS


def registra_erro(usuario, ip):
    # Aproveita para jogar fora o que já saiu das duas janelas: a tabela não
    # cresce. A retenção segue a janela global, que é a mais larga das duas.
    TentativaDeLogin.objects.filter(quando__lt=_inicio_da_janela_global()).delete()
    TentativaDeLogin.objects.create(usuario=_chave_usuario(usuario), ip=ip)


def limpa_erros(usuario, ip):
    TentativaDeLogin.objects.filter(usuario=_chave_usuario(usuario), ip=ip).delete()


class LimiteDeTentativasMixin:
    """Põe o limite de tentativas num formulário de login do Django."""

    bloqueado = False

    def clean(self):
        usuario = self.cleaned_data.get("username")
        ip = ip_do_pedido(self.request)
        if usuario and esta_bloqueado(usuario, ip):
            # Nem confere a senha: senão quem testa senhas descobriria a
            # certa mesmo com o login fechado.
            self.bloqueado = True
            raise forms.ValidationError(MENSAGEM_BLOQUEIO, code="bloqueado")
        try:
            dados = super().clean()
        except forms.ValidationError:
            if usuario and self.cleaned_data.get("password"):
                registra_erro(usuario, ip)
            raise
        if usuario:
            limpa_erros(usuario, ip)
        return dados


class LoginForm(LimiteDeTentativasMixin, AuthenticationForm):
    pass


class AdminLoginForm(LimiteDeTentativasMixin, AdminAuthenticationForm):
    pass
