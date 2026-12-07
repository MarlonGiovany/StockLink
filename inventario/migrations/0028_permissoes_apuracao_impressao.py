"""Dá às permissões do novo lançamento de impressão (ApuracaoImpressao) aos
grupos que já lidam com contrato.

* **Recepção** — ganha todas (ver, lançar, editar, excluir), como já tem para
  Aditivo.
* **Financeiro** — ganha ver, lançar e editar, sem excluir — mesmo recorte
  que já tem para Aditivo e Contrato.

Técnico não participa de contrato e não entra aqui.
"""

from django.contrib.auth.management import create_permissions
from django.db import migrations

FINANCEIRO = ["view_apuracaoimpressao", "add_apuracaoimpressao", "change_apuracaoimpressao"]
RECEPCAO = [
    "view_apuracaoimpressao", "add_apuracaoimpressao",
    "change_apuracaoimpressao", "delete_apuracaoimpressao",
]


def concede(apps, schema_editor):
    # As permissões do modelo novo só existem depois que todas as migrações
    # rodaram; cria agora para poder colocá-las nos grupos.
    for app_config in apps.get_app_configs():
        app_config.models_module = True
        create_permissions(app_config, apps=apps, verbosity=0)
        app_config.models_module = None

    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    for nome, codenames in (("Financeiro", FINANCEIRO), ("Recepção", RECEPCAO)):
        grupo = Group.objects.filter(name=nome).first()
        if grupo:
            grupo.permissions.add(*Permission.objects.filter(
                content_type__app_label="inventario", codename__in=codenames,
            ))


def desfaz(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    todas = Permission.objects.filter(
        content_type__app_label="inventario",
        codename__in=RECEPCAO,
    )
    for nome in ("Financeiro", "Recepção"):
        grupo = Group.objects.filter(name=nome).first()
        if grupo:
            grupo.permissions.remove(*todas)


class Migration(migrations.Migration):

    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("inventario", "0027_locacao_valor_por_pagina_apuracaoimpressao"),
    ]

    operations = [migrations.RunPython(concede, desfaz)]
