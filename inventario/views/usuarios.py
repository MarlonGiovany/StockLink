"""Views de usuarios (extraído de views.py)."""

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import Permission
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from ..permissoes import (
    AREAS,
    PERFIS,
    aplica_perfil,
    exige_analista,
    perfil_do_usuario,
    usuario_analista,
)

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
