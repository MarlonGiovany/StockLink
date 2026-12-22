"""Testes das telas de Produto (painel de produtos + cadastro com ficha técnica).

Rodam num banco de dados temporário — o db.sqlite3 de verdade não é tocado.
Para rodar:  python manage.py test inventario
"""

import importlib
import io
import json
import os
import re
import tempfile
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError, QuerySet
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import views
from .forms import EquipamentoForm, ValorEmLoteForm
from .models import (
    AcessoRegistrado, Aditivo, ApuracaoImpressao, Chamado, Cliente, Contrato,
    Equipamento, Locacao, Manutencao, Movimentacao, Produto,
)

# A função de classificação mora na migração 0009 (nome começa com dígito,
# por isso o import tem que ser via importlib).
classificar = importlib.import_module(
    "inventario.migrations.0009_produtos_iniciais"
).classificar


class ClassificacaoTests(TestCase):
    """A regra que separou os 47 equipamentos já cadastrados por produto."""

    def test_reconhece_tipo_escrito_na_marca(self):
        casos = [
            ("DESKTOP DELL", "OPTIPLEX3080", "Desktop"),
            ("DESKTOP LENOVO", "THINKCENTRE", "Desktop"),
            ("NOTEBOOK ACER", "ASPIRE 3", "Notebook"),
            ("MONITOR LOG", "P190VH", "Monitor"),
            ("ESTABILIZADOR SMS", "REVOLUTION", "Estabilizador"),
            ("TRANSFORMADOR RAGTECH", "SENSE MICROPROCESOR", "Transformador"),
            ("DEMAPE", "AUTO TRANSFORMADOR BIVOLT", "Transformador"),
        ]
        for marca, modelo, esperado in casos:
            with self.subTest(marca=marca):
                self.assertEqual(classificar(marca, modelo), esperado)

    def test_cai_na_marca_quando_o_tipo_nao_esta_escrito(self):
        casos = [
            ("SAMSUMG", "SL-M4070"),   # typo de SAMSUNG que existe no banco
            ("HP", "LASER 432 FDN"),
            ("MARCA HP", "432"),
            ("BROTHER", "DCP-L2540"),
            ("CANON", "G3110"),
            ("EPSON", "L6270"),
            ("PANTUM", "M7310"),
        ]
        for marca, modelo in casos:
            with self.subTest(marca=marca):
                self.assertEqual(classificar(marca, modelo), "Impressora")

    def test_notebook_sem_a_palavra_notebook(self):
        self.assertEqual(classificar("LENOVO", "IDEAPAD SLIM 3 15IRH10"), "Notebook")

    def test_desconhecido_fica_sem_produto(self):
        self.assertIsNone(classificar("MARCA XPTO", "MODELO 123"))


class BaseLogada(TestCase):
    def setUp(self):
        # O login do Analista (settings.USUARIO_ANALISTA) enxerga
        # contratos e PDFs sem precisar de permissão marcada.
        self.user = get_user_model().objects.create_superuser(
            settings.USUARIO_ANALISTA, "teste@exemplo.com", "senha-de-teste"
        )
        self.client.force_login(self.user)

        # Os 7 produtos já vêm da migração 0009 — pegar (em vez de criar)
        # também serve de prova de que a migração rodou como esperado.
        self.desktop = Produto.objects.get(nome="Desktop")
        self.impressora = Produto.objects.get(nome="Impressora")
        self.scanner = Produto.objects.get(nome="Scanner")
        self.assertTrue(self.desktop.pede_configuracao)
        self.assertTrue(Produto.objects.get(nome="Notebook").pede_configuracao)
        self.assertFalse(self.impressora.pede_configuracao)

        Equipamento.objects.create(
            produto=self.desktop, marca="DELL", modelo="OPTIPLEX",
            numero_patrimonio="1001",
        )
        Equipamento.objects.create(
            produto=self.impressora, marca="HP", modelo="LASER 432",
            numero_patrimonio="1002",
        )
        Equipamento.objects.create(
            produto=self.impressora, marca="SAMSUNG", modelo="SL-M4070",
            numero_patrimonio="1003",
        )


class PainelDeProdutosTests(BaseLogada):
    def test_abre_no_painel_e_nao_na_lista_corrida(self):
        resposta = self.client.get(reverse("equipamento_lista"))
        self.assertEqual(resposta.status_code, 200)
        self.assertTemplateUsed(resposta, "inventario/equipamento_produtos.html")

    def test_painel_traz_a_contagem_de_cada_produto(self):
        resposta = self.client.get(reverse("equipamento_lista"))
        contagens = {p.nome: p.qtd for p in resposta.context["produtos"]}
        self.assertEqual(contagens["Desktop"], 1)
        self.assertEqual(contagens["Impressora"], 2)
        self.assertEqual(contagens["Scanner"], 0)
        self.assertEqual(resposta.context["total_geral"], 3)

    def test_produto_vazio_continua_aparecendo(self):
        resposta = self.client.get(reverse("equipamento_lista"))
        nomes = [p.nome for p in resposta.context["produtos"]]
        self.assertIn("Scanner", nomes)

    def test_filtrar_por_produto_mostra_so_aquele_produto(self):
        resposta = self.client.get(
            reverse("equipamento_lista"), {"produto": self.impressora.pk}
        )
        self.assertTemplateUsed(resposta, "inventario/equipamento_lista.html")
        self.assertEqual(resposta.context["total"], 2)
        self.assertEqual(resposta.context["produto_atual"], self.impressora)

    def test_todos_mostra_a_lista_completa(self):
        resposta = self.client.get(reverse("equipamento_lista"), {"produto": "todos"})
        self.assertTemplateUsed(resposta, "inventario/equipamento_lista.html")
        self.assertEqual(resposta.context["total"], 3)
        self.assertIsNone(resposta.context["produto_atual"])

    def test_busca_pula_o_painel(self):
        resposta = self.client.get(reverse("equipamento_lista"), {"q": "OPTIPLEX"})
        self.assertTemplateUsed(resposta, "inventario/equipamento_lista.html")
        self.assertEqual(resposta.context["total"], 1)

    def test_filtro_de_status_pula_o_painel(self):
        resposta = self.client.get(
            reverse("equipamento_lista"), {"status": "DISPONIVEL"}
        )
        self.assertTemplateUsed(resposta, "inventario/equipamento_lista.html")

    def test_status_junto_com_produto_nao_perde_o_produto(self):
        resposta = self.client.get(
            reverse("equipamento_lista"),
            {"produto": self.impressora.pk, "status": "DISPONIVEL"},
        )
        self.assertEqual(resposta.context["total"], 2)
        self.assertEqual(resposta.context["produto_atual"], self.impressora)

    def test_busca_encontra_pelo_nome_do_produto(self):
        resposta = self.client.get(
            reverse("equipamento_lista"), {"q": "Impressora"}
        )
        self.assertEqual(resposta.context["total"], 2)


class CadastroComProdutoTests(BaseLogada):
    def dados_base(self, **extra):
        dados = {
            "produto": self.desktop.pk,
            "marca": "DELL", "modelo": "OPTIPLEX 7010",
            "numero_serie": "", "numero_patrimonio": "9001",
            "processador": "", "memoria_ram": "", "armazenamento": "",
            "valor_compra": "", "data_aquisicao": "",
            "fornecedor": "", "local": "INFORLINK",
            "status": "DISPONIVEL", "observacoes": "",
        }
        dados.update(extra)
        return dados

    def test_produto_e_obrigatorio(self):
        resposta = self.client.post(
            reverse("equipamento_novo"), self.dados_base(produto="")
        )
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("produto", resposta.context["form"].errors)
        self.assertFalse(Equipamento.objects.filter(numero_patrimonio="9001").exists())

    def test_erro_sem_campo_associado_aparece_na_tela(self):
        """Regressão: um clean() que recusa sem apontar campo (form.add_error
        com None) ficava invisível — o template não renderizava
        non_field_errors. Simula esse caso com um clean() que sempre recusa."""
        def clean_recusa_geral(self_form):
            self_form.add_error(None, "Motivo qualquer sem campo associado.")
            return self_form.cleaned_data

        with mock.patch.object(EquipamentoForm, "clean", clean_recusa_geral):
            resposta = self.client.post(
                reverse("equipamento_novo"), self.dados_base()
            )
        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, "Motivo qualquer sem campo associado.")
        self.assertFalse(
            Equipamento.objects.filter(numero_patrimonio="9001").exists()
        )

    def test_desktop_salva_a_ficha_tecnica(self):
        resposta = self.client.post(
            reverse("equipamento_novo"),
            self.dados_base(
                processador="Intel Core i5-10500",
                memoria_ram="8 GB DDR4",
                armazenamento="SSD 256 GB",
            ),
        )
        self.assertEqual(resposta.status_code, 302)
        eq = Equipamento.objects.get(numero_patrimonio="9001")
        self.assertEqual(eq.produto, self.desktop)
        self.assertEqual(eq.processador, "INTEL CORE I5-10500")
        self.assertEqual(eq.memoria_ram, "8 GB DDR4")
        self.assertEqual(eq.armazenamento, "SSD 256 GB")

    def test_produto_sem_configuracao_nao_guarda_ficha_tecnica(self):
        """Se o usuário digitou a ficha e depois trocou para Impressora,
        os três campos não podem ficar salvos com lixo."""
        self.client.post(
            reverse("equipamento_novo"),
            self.dados_base(
                produto=self.impressora.pk,
                numero_patrimonio="9002",
                processador="Intel Core i7",
                memoria_ram="16 GB",
                armazenamento="SSD 512 GB",
            ),
        )
        eq = Equipamento.objects.get(numero_patrimonio="9002")
        self.assertEqual(eq.produto, self.impressora)
        self.assertEqual(eq.processador, "")
        self.assertEqual(eq.memoria_ram, "")
        self.assertEqual(eq.armazenamento, "")

    def test_formulario_informa_quais_produtos_pedem_ficha_tecnica(self):
        resposta = self.client.get(reverse("equipamento_novo"))
        ids = json.loads(resposta.context["produtos_config_json"])
        self.assertIn(self.desktop.pk, ids)
        self.assertNotIn(self.impressora.pk, ids)

    def test_vindo_do_painel_o_produto_ja_vem_escolhido(self):
        resposta = self.client.get(
            reverse("equipamento_novo"), {"produto": self.desktop.pk}
        )
        self.assertEqual(
            str(resposta.context["form"].initial.get("produto")), str(self.desktop.pk)
        )

    def test_editar_mantem_o_produto(self):
        eq = Equipamento.objects.get(numero_patrimonio="1001")
        resposta = self.client.get(reverse("equipamento_editar", args=[eq.pk]))
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(resposta.context["form"].instance.produto, self.desktop)


class ComemoracaoDeMarcaDeCadastroTests(BaseLogada):
    """Confete quando o cadastro fecha 500, 600, 700... máquinas."""

    def completar_ate(self, total):
        # O BaseLogada já criou 3 máquinas
        faltam = total - Equipamento.objects.count()
        Equipamento.objects.bulk_create([
            Equipamento(marca="HP", modelo="X", numero_patrimonio=f"L{i}")
            for i in range(faltam)
        ])

    def cadastrar(self):
        return self.client.post(reverse("equipamento_novo"), {
            "produto": self.impressora.pk, "marca": "HP", "modelo": "LASER",
            "numero_serie": "", "numero_patrimonio": "NOVA",
            "valor_compra": "", "data_aquisicao": "", "fornecedor": "",
            "local": "", "status": "DISPONIVEL", "observacoes": "",
        }, follow=True)

    def test_quais_numeros_sao_marca(self):
        marca = views.marca_de_cadastro_atingida
        for total in (500, 600, 700, 1000, 2300):
            self.assertTrue(marca(total), total)
        for total in (0, 100, 400, 499, 501, 550, 599, 601):
            self.assertFalse(marca(total), total)

    def test_quinhentesima_maquina_estoura_confete(self):
        self.completar_ate(499)
        html = self.cadastrar().content.decode()
        self.assertIn("Marca atingida: 500 máquinas cadastradas!", html)
        self.assertIn("foi você quem cadastrou a 500ª", html)
        self.assertIn('id="confete"', html)
        # A classe do alerta continua sendo a do Bootstrap
        self.assertIn("alert alert-success fw-semibold", html)

    def test_seiscentesima_tambem(self):
        self.completar_ate(599)
        self.assertIn('id="confete"', self.cadastrar().content.decode())

    def test_fora_da_marca_nao_tem_confete(self):
        self.completar_ate(500)
        html = self.cadastrar().content.decode()  # 501ª
        self.assertIn("Equipamento cadastrado com sucesso.", html)
        self.assertNotIn('id="confete"', html)
        self.assertNotIn("Marca atingida", html)

    def test_abaixo_de_500_nao_comemora(self):
        self.completar_ate(399)
        self.assertNotIn('id="confete"', self.cadastrar().content.decode())

    def test_maquinas_baixadas_contam(self):
        self.completar_ate(499)
        Equipamento.objects.filter(numero_patrimonio="L0").update(
            status=Equipamento.Status.BAIXADO
        )
        self.assertIn('id="confete"', self.cadastrar().content.decode())


class ProdutoNovoTests(BaseLogada):
    def test_cria_produto_via_botao_e_devolve_json(self):
        resposta = self.client.post(
            reverse("produto_novo"), {"nome": "Projetor"},
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        self.assertEqual(resposta.status_code, 200)
        dados = resposta.json()
        self.assertTrue(dados["ok"])
        self.assertEqual(dados["nome"], "Projetor")
        self.assertFalse(dados["pede_configuracao"])
        self.assertTrue(Produto.objects.filter(nome="Projetor").exists())

    def test_produto_novo_entra_no_fim_da_lista(self):
        self.client.post(
            reverse("produto_novo"), {"nome": "Projetor"},
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        novo = Produto.objects.get(nome="Projetor")
        self.assertGreater(novo.ordem, self.scanner.ordem)
        self.assertEqual(Produto.objects.last(), novo)

    def test_nao_deixa_repetir_produto_ignorando_maiuscula(self):
        resposta = self.client.post(
            reverse("produto_novo"), {"nome": "impressora"},
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        self.assertEqual(resposta.status_code, 400)
        dados = resposta.json()
        self.assertFalse(dados["ok"])
        self.assertIn("já existe", dados["erro"])
        self.assertEqual(Produto.objects.filter(nome__iexact="impressora").count(), 1)

    def test_nome_vazio_da_erro(self):
        resposta = self.client.post(
            reverse("produto_novo"), {"nome": "   "},
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        self.assertEqual(resposta.status_code, 400)
        self.assertFalse(resposta.json()["ok"])

    def test_tira_espaco_sobrando_do_nome(self):
        self.client.post(
            reverse("produto_novo"), {"nome": "  Nobreak  "},
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        self.assertTrue(Produto.objects.filter(nome="Nobreak").exists())

    def test_sem_javascript_redireciona_com_o_produto_escolhido(self):
        resposta = self.client.post(reverse("produto_novo"), {"nome": "Projetor"})
        novo = Produto.objects.get(nome="Projetor")
        self.assertRedirects(
            resposta, f"{reverse('equipamento_novo')}?produto={novo.pk}"
        )

    def test_operador_sem_permissao_nao_cria_produto(self):
        sem_perm = get_user_model().objects.create_user("zezinho", password="x")
        self.client.force_login(sem_perm)
        resposta = self.client.post(
            reverse("produto_novo"), {"nome": "Projetor"},
            headers={"x-requested-with": "XMLHttpRequest"},
        )
        self.assertEqual(resposta.status_code, 403)
        self.assertFalse(Produto.objects.filter(nome="Projetor").exists())


class ProtecaoDosDadosTests(BaseLogada):
    def test_nao_apaga_produto_que_tem_equipamento(self):
        with self.assertRaises(ProtectedError):
            self.impressora.delete()
        self.assertTrue(Produto.objects.filter(pk=self.impressora.pk).exists())

    def test_produto_vazio_pode_ser_apagado(self):
        self.scanner.delete()
        self.assertFalse(Produto.objects.filter(nome="Scanner").exists())

    def test_precisa_estar_logado(self):
        self.client.logout()
        resposta = self.client.get(reverse("equipamento_lista"))
        self.assertEqual(resposta.status_code, 302)
        self.assertIn("/login/", resposta.url)


class ContratoCompartilhadoTests(BaseLogada):
    """Um mesmo contrato atendendo várias máquinas do mesmo cliente.

    É o caso real da RODOSERGIPE, que tinha um contrato por máquina.
    """

    def setUp(self):
        super().setUp()
        self.rodo = Cliente.objects.create(nome="RODOSERGIPE")
        self.outro = Cliente.objects.create(nome="HOSPITAL RENASCENCA")

        self.contrato_rodo = Contrato.objects.create(
            numero="03", cliente=self.rodo, data_contrato="2026-08-01"
        )
        self.contrato_outro = Contrato.objects.create(
            numero="99", cliente=self.outro, data_contrato="2026-08-02"
        )

        self.maquina1 = Equipamento.objects.get(numero_patrimonio="1002")
        self.maquina2 = Equipamento.objects.get(numero_patrimonio="1003")

    def dados_locacao(self, **extra):
        dados = {
            "cliente": self.rodo.pk, "contrato": "", "valor": "250.00",
            "data_inicio": "2026-08-05", "data_fim": "",
            "ativa": "on", "observacoes": "",
        }
        dados.update(extra)
        return dados

    def test_um_contrato_recebe_duas_maquinas(self):
        for maquina in (self.maquina1, self.maquina2):
            resposta = self.client.post(
                reverse("locacao_nova", args=[maquina.pk]),
                self.dados_locacao(contrato=self.contrato_rodo.pk),
            )
            self.assertEqual(resposta.status_code, 302)

        self.assertEqual(self.contrato_rodo.locacoes.count(), 2)
        self.assertEqual(Contrato.objects.count(), 2)  # nenhum contrato novo

    def test_nao_deixa_usar_contrato_de_outro_cliente(self):
        resposta = self.client.post(
            reverse("locacao_nova", args=[self.maquina1.pk]),
            self.dados_locacao(contrato=self.contrato_outro.pk),
        )
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("contrato", resposta.context["form"].errors)
        self.assertFalse(Locacao.objects.filter(equipamento=self.maquina1).exists())

    def test_locacao_sem_contrato_continua_valendo(self):
        resposta = self.client.post(
            reverse("locacao_nova", args=[self.maquina1.pk]), self.dados_locacao()
        )
        self.assertEqual(resposta.status_code, 302)
        locacao = Locacao.objects.get(equipamento=self.maquina1)
        self.assertIsNone(locacao.contrato)

    def criar_locacao_sem_contrato(self, maquina):
        self.client.post(
            reverse("locacao_nova", args=[maquina.pk]), self.dados_locacao()
        )
        return Locacao.objects.get(equipamento=maquina)

    def test_vincula_locacao_existente_a_contrato_existente(self):
        locacao = self.criar_locacao_sem_contrato(self.maquina1)
        resposta = self.client.post(
            reverse("locacao_vincular_contrato", args=[locacao.pk]),
            {"contrato": self.contrato_rodo.pk},
        )
        self.assertEqual(resposta.status_code, 302)
        locacao.refresh_from_db()
        self.assertEqual(locacao.contrato, self.contrato_rodo)

    def test_vincular_a_contrato_de_outro_cliente_e_recusado(self):
        locacao = self.criar_locacao_sem_contrato(self.maquina1)
        self.client.post(
            reverse("locacao_vincular_contrato", args=[locacao.pk]),
            {"contrato": self.contrato_outro.pk},
        )
        locacao.refresh_from_db()
        self.assertIsNone(locacao.contrato)

    def test_ficha_do_equipamento_lista_contratos_do_cliente(self):
        locacao = self.criar_locacao_sem_contrato(self.maquina1)
        resposta = self.client.get(
            reverse("equipamento_detalhe", args=[self.maquina1.pk])
        )
        contratos = list(resposta.context["contratos_do_cliente"])
        self.assertIn(self.contrato_rodo, contratos)
        self.assertNotIn(self.contrato_outro, contratos)
        self.assertEqual(resposta.context["locacao_ativa"], locacao)

    def test_sem_contrato_oferece_vincular_existente_E_criar_novo(self):
        self.criar_locacao_sem_contrato(self.maquina1)
        html = self.client.get(
            reverse("equipamento_detalhe", args=[self.maquina1.pk])
        ).content.decode()
        self.assertIn('name="contrato"', html)          # escolher um que já existe
        self.assertIn("Criar contrato novo", html)      # ou criar do zero

    def test_cliente_sem_contrato_so_oferece_criar_novo(self):
        Contrato.objects.filter(cliente=self.rodo).delete()
        self.criar_locacao_sem_contrato(self.maquina1)
        html = self.client.get(
            reverse("equipamento_detalhe", args=[self.maquina1.pk])
        ).content.decode()
        self.assertNotIn('name="contrato"', html)
        self.assertIn("Criar contrato novo", html)

    def test_contrato_ja_vinculado_nao_aparece_como_opcao_de_troca(self):
        locacao = self.criar_locacao_sem_contrato(self.maquina1)
        self.client.post(
            reverse("locacao_vincular_contrato", args=[locacao.pk]),
            {"contrato": self.contrato_rodo.pk},
        )
        resposta = self.client.get(
            reverse("equipamento_detalhe", args=[self.maquina1.pk])
        )
        self.assertNotIn(
            self.contrato_rodo, list(resposta.context["contratos_do_cliente"])
        )

    def test_pagina_do_contrato_mostra_as_maquinas(self):
        for maquina in (self.maquina1, self.maquina2):
            self.client.post(
                reverse("locacao_nova", args=[maquina.pk]),
                self.dados_locacao(contrato=self.contrato_rodo.pk),
            )
        resposta = self.client.get(
            reverse("contrato_detalhe", args=[self.contrato_rodo.pk])
        )
        self.assertEqual(resposta.context["qtd_maquinas"], 2)
        patrimonios = {
            l.equipamento.numero_patrimonio for l in resposta.context["locacoes"]
        }
        self.assertEqual(patrimonios, {"1002", "1003"})

    def test_lista_de_contratos_conta_as_maquinas(self):
        self.client.post(
            reverse("locacao_nova", args=[self.maquina1.pk]),
            self.dados_locacao(contrato=self.contrato_rodo.pk),
        )
        resposta = self.client.get(reverse("contrato_lista"))
        por_numero = {c.numero: c.qtd_maquinas for c in resposta.context["contratos"]}
        self.assertEqual(por_numero["03"], 1)
        self.assertEqual(por_numero["99"], 0)

    def test_formulario_oferece_contratos_marcados_com_o_cliente(self):
        """O `data-cliente` em cada opção é o que faz a tela filtrar."""
        resposta = self.client.get(reverse("locacao_nova", args=[self.maquina1.pk]))
        html = resposta.content.decode()
        self.assertIn(f'data-cliente="{self.rodo.pk}"', html)
        self.assertIn(f'data-cliente="{self.outro.pk}"', html)

    def test_encerrar_locacao_nao_desfaz_o_vinculo_do_contrato(self):
        self.client.post(
            reverse("locacao_nova", args=[self.maquina1.pk]),
            self.dados_locacao(contrato=self.contrato_rodo.pk),
        )
        locacao = Locacao.objects.get(equipamento=self.maquina1)
        self.client.post(reverse("locacao_encerrar", args=[locacao.pk]))
        locacao.refresh_from_db()
        self.assertFalse(locacao.ativa)
        self.assertEqual(locacao.contrato, self.contrato_rodo)


class NumeroDoAditivoConcorrenteTests(BaseLogada):
    """Duas pessoas salvando aditivo no mesmo contrato ao mesmo tempo.

    Se a leitura do "próximo número" já estiver desatualizada quando a
    segunda tentativa for gravada, a constraint única (contrato, numero)
    rejeita — a view precisa recalcular e tentar de novo, não estourar 500.
    """

    def setUp(self):
        super().setUp()
        self.cliente = Cliente.objects.create(nome="RODOSERGIPE")
        self.contrato = Contrato.objects.create(
            numero="10", cliente=self.cliente, data_contrato="2026-08-01"
        )
        # Simula que outra pessoa acabou de gravar o aditivo 1 bem no
        # instante em que esta requisição ainda vai ler o "próximo".
        Aditivo.objects.create(contrato=self.contrato, numero=1, descricao="x")

    def test_recalcula_numero_apos_colisao_em_vez_de_quebrar(self):
        chamadas = {"n": 0}
        original_aggregate = QuerySet.aggregate

        def aggregate_com_leitura_desatualizada(self_qs, *args, **kwargs):
            chamadas["n"] += 1
            if chamadas["n"] == 1:
                return {"m": 0}  # já não vale mais: o aditivo 1 já existe
            return original_aggregate(self_qs, *args, **kwargs)

        with mock.patch.object(
            QuerySet, "aggregate", aggregate_com_leitura_desatualizada
        ):
            resposta = self.client.post(
                reverse("aditivo_novo", args=[self.contrato.pk]),
                {
                    "tipo": Aditivo.Tipo.ADICAO, "descricao": "Nova cláusula",
                    "valor": "1000.00", "data": "2026-09-01", "observacoes": "",
                    "equipamentos": [],
                },
            )
        self.assertEqual(resposta.status_code, 302)
        numeros = set(
            Aditivo.objects.filter(contrato=self.contrato)
            .values_list("numero", flat=True)
        )
        self.assertEqual(numeros, {1, 2})

    def test_desiste_com_mensagem_amigavel_se_colidir_sempre(self):
        def aggregate_sempre_desatualizado(self_qs, *args, **kwargs):
            return {"m": 0}

        with mock.patch.object(
            QuerySet, "aggregate", aggregate_sempre_desatualizado
        ):
            resposta = self.client.post(
                reverse("aditivo_novo", args=[self.contrato.pk]),
                {
                    "tipo": Aditivo.Tipo.ADICAO, "descricao": "Nova cláusula",
                    "valor": "1000.00", "data": "2026-09-01", "observacoes": "",
                    "equipamentos": [],
                },
            )
        self.assertEqual(resposta.status_code, 200)  # não é 500
        self.assertContains(resposta, "Tente novamente")
        self.assertEqual(Aditivo.objects.filter(contrato=self.contrato).count(), 1)


class LocacaoDuplicadaTests(BaseLogada):
    """Não pode existir uma 2ª locação ativa para o mesmo equipamento.

    A tela esconde o botão "Registrar locação" quando já existe uma ativa,
    mas isso não impede um POST direto para a URL — a trava de verdade tem
    que estar no servidor.
    """

    def setUp(self):
        super().setUp()
        self.cliente1 = Cliente.objects.create(nome="RODOSERGIPE")
        self.cliente2 = Cliente.objects.create(nome="HOSPITAL RENASCENCA")
        self.maquina = Equipamento.objects.get(numero_patrimonio="1002")
        self.locacao_atual = Locacao.objects.create(
            equipamento=self.maquina, cliente=self.cliente1,
            valor="200.00", data_inicio="2026-08-01", ativa=True,
        )

    def dados_locacao(self, **extra):
        dados = {
            "cliente": self.cliente2.pk, "contrato": "", "valor": "300.00",
            "data_inicio": "2026-09-01", "data_fim": "",
            "ativa": "on", "observacoes": "",
        }
        dados.update(extra)
        return dados

    def test_recusa_segunda_locacao_ativa_via_post_direto(self):
        resposta = self.client.post(
            reverse("locacao_nova", args=[self.maquina.pk]), self.dados_locacao()
        )
        self.assertEqual(resposta.status_code, 200)  # não redireciona: erro
        self.assertContains(resposta, "já está locado para")
        self.assertEqual(
            Locacao.objects.filter(equipamento=self.maquina, ativa=True).count(), 1
        )
        self.assertEqual(
            Locacao.objects.filter(equipamento=self.maquina).count(), 1
        )

    def test_permite_registrar_locacao_encerrada_como_historico(self):
        """Marcar a nova locação como não-ativa não conflita com a atual."""
        resposta = self.client.post(
            reverse("locacao_nova", args=[self.maquina.pk]),
            self.dados_locacao(ativa=""),
        )
        self.assertEqual(resposta.status_code, 302)
        self.assertEqual(Locacao.objects.filter(equipamento=self.maquina).count(), 2)

    def test_libera_nova_locacao_apos_encerrar_a_atual(self):
        self.client.post(reverse("locacao_encerrar", args=[self.locacao_atual.pk]))
        resposta = self.client.post(
            reverse("locacao_nova", args=[self.maquina.pk]), self.dados_locacao()
        )
        self.assertEqual(resposta.status_code, 302)
        self.assertEqual(
            Locacao.objects.filter(equipamento=self.maquina, ativa=True).count(), 1
        )


class LocacaoAtivaUnicaTests(BaseLogada):
    """Uma máquina nunca fica locada para dois clientes ao mesmo tempo.

    O caminho que furava a regra: mudar o status de uma máquina locada para
    "Disponível" na edição e depois incluí-la num aditivo de outro contrato.
    A edição recusa, o aditivo confere a locação (não só o status) e o banco
    tem a trava final.
    """

    def setUp(self):
        super().setUp()
        self.cliente = Cliente.objects.create(nome="RODOSERGIPE")
        self.outro_cliente = Cliente.objects.create(nome="HOSPITAL RENASCENCA")
        self.maquina = Equipamento.objects.get(numero_patrimonio="1002")
        self.maquina.status = Equipamento.Status.LOCADO
        self.maquina.save()
        Locacao.objects.create(
            equipamento=self.maquina, cliente=self.cliente,
            valor="200.00", data_inicio="2026-08-01", ativa=True,
        )
        self.contrato_outro = Contrato.objects.create(
            cliente=self.outro_cliente, data_contrato="2026-08-01"
        )

    def editar(self, **extra):
        dados = {
            "produto": self.impressora.pk, "marca": "HP", "modelo": "LASER 432",
            "numero_serie": "", "numero_patrimonio": "1002",
            "processador": "", "memoria_ram": "", "armazenamento": "",
            "valor_compra": "", "data_aquisicao": "", "fornecedor": "",
            "local": "", "status": Equipamento.Status.LOCADO, "observacoes": "",
        }
        dados.update(extra)
        return self.client.post(
            reverse("equipamento_editar", args=[self.maquina.pk]), dados
        )

    def ativas(self):
        return Locacao.objects.filter(equipamento=self.maquina, ativa=True).count()

    def test_edicao_recusa_disponivel_com_locacao_ativa(self):
        resposta = self.editar(status=Equipamento.Status.DISPONIVEL)
        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, "Registre a devolução")
        self.maquina.refresh_from_db()
        self.assertEqual(self.maquina.status, Equipamento.Status.LOCADO)

    def test_edicao_recusa_baixado_com_locacao_ativa(self):
        resposta = self.editar(status=Equipamento.Status.BAIXADO)
        self.assertEqual(resposta.status_code, 200)
        self.maquina.refresh_from_db()
        self.assertEqual(self.maquina.status, Equipamento.Status.LOCADO)

    def test_edicao_de_outros_campos_continua_funcionando(self):
        resposta = self.editar(local="Sala 2")
        self.assertEqual(resposta.status_code, 302)
        self.maquina.refresh_from_db()
        self.assertEqual(self.maquina.local, "SALA 2")

    def test_edicao_libera_disponivel_depois_da_devolucao(self):
        locacao = Locacao.objects.get(equipamento=self.maquina, ativa=True)
        self.client.post(reverse("locacao_encerrar", args=[locacao.pk]))
        resposta = self.editar(status=Equipamento.Status.DISPONIVEL)
        self.assertEqual(resposta.status_code, 302)

    def test_aditivo_nao_inclui_maquina_que_ainda_tem_locacao_ativa(self):
        # Status "Disponível" com locação ativa: o estado que a edição deixava
        # criar (e que pode já existir em bancos antigos).
        Equipamento.objects.filter(pk=self.maquina.pk).update(
            status=Equipamento.Status.DISPONIVEL
        )
        url = reverse("aditivo_novo", args=[self.contrato_outro.pk])
        tela = self.client.get(url)
        oferecidas = tela.context["form"].fields["equipamentos"].queryset
        self.assertNotIn(self.maquina, oferecidas)
        self.assertIn(Equipamento.objects.get(numero_patrimonio="1001"), oferecidas)

        resposta = self.client.post(url, {
            "tipo": Aditivo.Tipo.ADICAO, "descricao": "", "valor": "1000.00",
            "data": "2026-09-01", "observacoes": "",
            "equipamentos": [self.maquina.pk],
            f"valor_equip_{self.maquina.pk}": "100",
        })
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(self.ativas(), 1)
        self.assertFalse(Aditivo.objects.filter(contrato=self.contrato_outro).exists())

    def test_banco_recusa_segunda_locacao_ativa(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Locacao.objects.create(
                equipamento=self.maquina, cliente=self.outro_cliente,
                valor="100.00", data_inicio="2026-09-01", ativa=True,
            )
        self.assertEqual(self.ativas(), 1)

    def test_banco_aceita_varias_locacoes_encerradas(self):
        for inicio in ("2025-01-01", "2025-06-01"):
            Locacao.objects.create(
                equipamento=self.maquina, cliente=self.outro_cliente,
                valor="100.00", data_inicio=inicio, ativa=False,
            )
        self.assertEqual(Locacao.objects.filter(equipamento=self.maquina).count(), 3)

    def test_migracao_passa_quando_nao_ha_duplicadas(self):
        from django.apps import apps

        migracao = importlib.import_module("inventario.migrations.0021_locacao_ativa_unica")
        self.assertIsNone(migracao.confere_locacoes_duplicadas(apps, None))


class ExclusaoDeEquipamentoTests(BaseLogada):
    """Equipamento locado não pode ser excluído.

    Igual à locação duplicada: a tela de confirmação explica por que não dá
    para excluir, mas a trava real precisa estar no servidor.
    """

    def setUp(self):
        super().setUp()
        self.cliente = Cliente.objects.create(nome="RODOSERGIPE")
        self.maquina = Equipamento.objects.get(numero_patrimonio="1002")
        self.locacao = Locacao.objects.create(
            equipamento=self.maquina, cliente=self.cliente,
            valor="200.00", data_inicio="2026-08-01", ativa=True,
        )

    def test_recusa_excluir_equipamento_locado_via_post_direto(self):
        resposta = self.client.post(
            reverse("equipamento_excluir", args=[self.maquina.pk])
        )
        self.assertRedirects(
            resposta, reverse("equipamento_detalhe", args=[self.maquina.pk])
        )
        self.assertTrue(Equipamento.objects.filter(pk=self.maquina.pk).exists())

    def test_ficha_mostra_excluir_mesmo_locado_e_a_tela_explica_o_motivo(self):
        ficha = self.client.get(
            reverse("equipamento_detalhe", args=[self.maquina.pk])
        )
        self.assertContains(
            ficha, reverse("equipamento_excluir", args=[self.maquina.pk])
        )
        resposta = self.client.get(
            reverse("equipamento_excluir", args=[self.maquina.pk])
        )
        self.assertContains(resposta, "Encerre a locação")

    def test_tela_de_confirmacao_nao_mostra_botao_de_excluir_se_locado(self):
        resposta = self.client.get(
            reverse("equipamento_excluir", args=[self.maquina.pk])
        )
        self.assertNotContains(resposta, "Sim, excluir")

    def test_exclui_normalmente_depois_de_encerrar_a_locacao(self):
        self.client.post(reverse("locacao_encerrar", args=[self.locacao.pk]))
        resposta = self.client.post(
            reverse("equipamento_excluir", args=[self.maquina.pk])
        )
        self.assertRedirects(resposta, reverse("equipamento_lista"))
        self.assertFalse(Equipamento.objects.filter(pk=self.maquina.pk).exists())


class BuscaDeClienteTests(BaseLogada):
    """O filtro de busca da aba Clientes."""

    def setUp(self):
        super().setUp()
        Cliente.objects.create(nome="RODOVIÁRIO SANTA MARIA")
        Cliente.objects.create(nome="SANTA CASA DE MISERICÓRDIA")
        Cliente.objects.create(nome="PADARIA DO JOÃO")

    def nomes(self, **get):
        resposta = self.client.get(reverse("cliente_lista"), get)
        return {c.nome for c in resposta.context["clientes"]}

    def test_sem_busca_traz_todos(self):
        self.assertEqual(len(self.nomes()), 3)

    def test_busca_por_parte_do_nome(self):
        self.assertEqual(
            self.nomes(q="SANTA"),
            {"RODOVIÁRIO SANTA MARIA", "SANTA CASA DE MISERICÓRDIA"},
        )

    def test_busca_ignora_maiuscula(self):
        self.assertEqual(self.nomes(q="padaria"), {"PADARIA DO JOÃO"})

    def test_busca_sem_resultado_nao_quebra(self):
        resposta = self.client.get(reverse("cliente_lista"), {"q": "XPTO"})
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(resposta.context["total"], 0)
        self.assertIn("XPTO", resposta.content.decode())

    def test_lista_em_ordem_alfabetica_ignorando_acento_e_maiuscula(self):
        Cliente.objects.create(nome="ÓTICA CENTRAL")
        Cliente.objects.create(nome="clínica bem estar")
        resposta = self.client.get(reverse("cliente_lista"))
        self.assertEqual(
            [c.nome for c in resposta.context["clientes"]],
            [
                "clínica bem estar",
                "ÓTICA CENTRAL",
                "PADARIA DO JOÃO",
                "RODOVIÁRIO SANTA MARIA",
                "SANTA CASA DE MISERICÓRDIA",
            ],
        )


class ProdutoTabletTests(BaseLogada):
    """A migração 0013 acrescentou Tablet à lista de produtos."""

    def test_tablet_existe_ativo_e_pede_configuracao(self):
        tablet = Produto.objects.get(nome="Tablet")
        self.assertTrue(tablet.ativo)
        self.assertTrue(tablet.pede_configuracao)

    def test_tablet_entra_depois_de_notebook_e_antes_de_monitor(self):
        ordem = list(
            Produto.objects.order_by("ordem", "nome").values_list("nome", flat=True)
        )
        self.assertEqual(
            ordem[ordem.index("Notebook") + 1], "Tablet"
        )
        self.assertEqual(ordem[ordem.index("Tablet") + 1], "Monitor")

    def test_tablet_aparece_no_formulario_de_equipamento(self):
        html = self.client.get(reverse("equipamento_novo")).content.decode()
        self.assertIn("Tablet", html)


class ContagemDeMaquinasDoContratoTests(BaseLogada):
    """Máquina devolvida (locação encerrada) não conta no total do contrato."""

    def setUp(self):
        super().setUp()
        self.cliente = Cliente.objects.create(nome="RODOVIÁRIO")
        self.contrato = Contrato.objects.create(numero="77", cliente=self.cliente)
        self.m1, self.m2 = (
            Equipamento.objects.get(numero_patrimonio="1002"),
            Equipamento.objects.get(numero_patrimonio="1003"),
        )
        for maquina in (self.m1, self.m2):
            Locacao.objects.create(
                equipamento=maquina, cliente=self.cliente, contrato=self.contrato,
                valor="250.00", data_inicio="2026-08-05", ativa=True,
            )

    def encerra_uma(self):
        locacao = Locacao.objects.get(equipamento=self.m2)
        locacao.ativa = False
        locacao.save(update_fields=["ativa"])

    def test_com_as_duas_ativas_conta_duas(self):
        self.assertEqual(self.contrato.maquinas_ativas, 2)

    def test_encerrada_sai_da_conta_mas_fica_no_historico(self):
        self.encerra_uma()
        self.assertEqual(self.contrato.maquinas_ativas, 1)
        self.assertEqual(self.contrato.locacoes.count(), 2)

    def test_ficha_do_contrato_conta_so_as_ativas(self):
        self.encerra_uma()
        resposta = self.client.get(reverse("contrato_detalhe", args=[self.contrato.pk]))
        self.assertEqual(resposta.context["qtd_maquinas"], 1)
        self.assertEqual(resposta.context["qtd_encerradas"], 1)
        # A encerrada continua listada abaixo, como histórico
        self.assertEqual(len(resposta.context["locacoes"]), 2)

    def test_lista_de_contratos_conta_so_as_ativas(self):
        self.encerra_uma()
        resposta = self.client.get(reverse("contrato_lista"))
        por_numero = {c.numero: c.qtd_maquinas for c in resposta.context["contratos"]}
        self.assertEqual(por_numero["77"], 1)


class OrdemDaListaDeContratosTests(BaseLogada):
    """A lista de Contratos abre em ordem alfabética por cliente."""

    def setUp(self):
        super().setUp()
        self.zeta = Cliente.objects.create(nome="ZETA")
        self.alfa = Cliente.objects.create(nome="ALFA")
        Contrato.objects.create(numero="1", cliente=self.zeta, data_contrato="2026-01-01")
        Contrato.objects.create(numero="2", cliente=self.alfa, data_contrato="2026-06-01")

    def test_sem_escolher_ordem_vem_de_a_a_z_por_cliente(self):
        resposta = self.client.get(reverse("contrato_lista"))
        self.assertEqual(resposta.context["ordenar"], "cliente_asc")
        clientes = [str(c.cliente) for c in resposta.context["contratos"]]
        self.assertEqual(clientes, ["ALFA", "ZETA"])

    def test_outras_ordens_continuam_disponiveis(self):
        resposta = self.client.get(reverse("contrato_lista"), {"ordenar": "data_asc"})
        numeros = [c.numero for c in resposta.context["contratos"]]
        self.assertEqual(numeros, ["1", "2"])
        resposta = self.client.get(reverse("contrato_lista"), {"ordenar": "data_desc"})
        numeros = [c.numero for c in resposta.context["contratos"]]
        self.assertEqual(numeros, ["2", "1"])


class BaseComChamado(BaseLogada):
    """Um cliente com máquina locada e um chamado aberto para ela."""

    def setUp(self):
        super().setUp()
        self.cliente = Cliente.objects.create(nome="RODOVIÁRIO")
        self.outro_cliente = Cliente.objects.create(nome="PADARIA")
        self.maquina = Equipamento.objects.get(numero_patrimonio="1002")
        self.maquina_outro = Equipamento.objects.get(numero_patrimonio="1003")
        for maquina, cliente in (
            (self.maquina, self.cliente), (self.maquina_outro, self.outro_cliente)
        ):
            Locacao.objects.create(
                equipamento=maquina, cliente=cliente, valor="250.00",
                data_inicio="2026-08-05", ativa=True,
            )
        self.chamado = Chamado.objects.create(
            cliente=self.cliente, equipamento=self.maquina,
            descricao="Não liga.", tecnico=self.user, aberto_por=self.user,
            prioridade=Chamado.Prioridade.URGENTE,
        )
        self.chamado_outro = Chamado.objects.create(
            cliente=self.outro_cliente, equipamento=self.maquina_outro,
            descricao="Papel enroscado.", tecnico=self.user, aberto_por=self.user,
        )


class FiltroDeChamadoPorClienteTests(BaseComChamado):
    def test_sem_filtro_traz_os_dois(self):
        resposta = self.client.get(reverse("chamado_lista"))
        self.assertEqual(resposta.context["total"], 2)

    def test_filtra_pelo_cliente_escolhido(self):
        resposta = self.client.get(
            reverse("chamado_lista"), {"cliente": self.cliente.pk}
        )
        self.assertEqual(
            [c.pk for c in resposta.context["chamados"]], [self.chamado.pk]
        )

    def test_a_lista_de_clientes_do_filtro_so_tem_quem_teve_chamado(self):
        Cliente.objects.create(nome="SEM CHAMADO")
        resposta = self.client.get(reverse("chamado_lista"))
        nomes = {c.nome for c in resposta.context["clientes"]}
        self.assertEqual(nomes, {"RODOVIÁRIO", "PADARIA"})

    def test_historico_por_tecnico_tambem_filtra_por_cliente(self):
        resposta = self.client.get(
            reverse("chamado_historico"), {"cliente": self.outro_cliente.pk}
        )
        self.assertEqual(resposta.context["total"], 1)


class PainelDaAreaTecnicaTests(BaseComChamado):
    def envelhece(self, chamado, horas):
        """Recua a abertura do chamado. `aberto_em` é auto_now_add, então só
        um update() direto no banco consegue mexer nele."""
        quando = timezone.now() - timedelta(hours=horas)
        Chamado.objects.filter(pk=chamado.pk).update(aberto_em=quando)
        chamado.refresh_from_db()

    def test_o_painel_manda_o_ultimo_id_para_o_alerta_sonoro(self):
        resposta = self.client.get(reverse("chamado_painel"))
        self.assertEqual(resposta.context["ultimo_id"], self.chamado_outro.pk)
        html = resposta.content.decode()
        # O <meta refresh> saiu: recarregar a página matava o som liberado
        self.assertNotIn("http-equiv=\"refresh\"", html)

    def test_o_painel_nao_pede_para_ativar_o_som(self):
        """O som é automático — a TV fica transmitindo sem ninguém por perto."""
        html = self.client.get(reverse("chamado_painel")).content.decode()
        self.assertNotIn("Ativar som", html)
        self.assertIn("Clique em qualquer lugar para ligar o som", html)

    def test_dados_do_painel_vem_em_json_com_os_cartoes(self):
        resposta = self.client.get(reverse("chamado_painel_dados"))
        dados = json.loads(resposta.content)
        self.assertEqual(dados["total"], 2)
        self.assertEqual(dados["urgentes"], 1)
        self.assertEqual(dados["ultimo_id"], self.chamado_outro.pk)
        self.assertIn(f"OS {self.chamado.numero_os}", dados["html"])
        self.assertIn("Aberto", dados["html"])

    def test_chamado_novo_aumenta_o_ultimo_id(self):
        antes = json.loads(
            self.client.get(reverse("chamado_painel_dados")).content
        )["ultimo_id"]
        novo = Chamado.objects.create(
            cliente=self.cliente, equipamento=self.maquina,
            descricao="Outro problema.", tecnico=self.user,
        )
        depois = json.loads(
            self.client.get(reverse("chamado_painel_dados")).content
        )
        self.assertGreater(depois["ultimo_id"], antes)
        self.assertEqual(depois["ultimo_id"], novo.pk)

    def test_chamado_recente_nao_conta_como_atrasado(self):
        resposta = self.client.get(reverse("chamado_painel"))
        self.assertEqual(resposta.context["atrasados"], 0)
        self.assertFalse(self.chamado.atrasado)

    def test_passou_de_24h_em_aberto_vira_atrasado(self):
        self.envelhece(self.chamado, horas=25)
        self.assertTrue(self.chamado.atrasado)
        dados = json.loads(
            self.client.get(reverse("chamado_painel_dados")).content
        )
        self.assertEqual(dados["atrasados"], 1)
        self.assertIn("MAIS DE 24H EM ABERTO", dados["html"])

    def test_exatamente_24h_ja_conta(self):
        self.envelhece(self.chamado, horas=24)
        self.assertTrue(self.chamado.atrasado)

    def test_23h_ainda_nao_conta(self):
        self.envelhece(self.chamado, horas=23)
        self.assertFalse(self.chamado.atrasado)

    def test_chamado_encerrado_nunca_conta_como_atrasado(self):
        self.envelhece(self.chamado, horas=50)
        self.chamado.status = Chamado.Status.ENCERRADO
        self.chamado.realizado = "Resolvido."
        self.chamado.encerrado_em = timezone.now()
        self.chamado.save()
        self.assertFalse(self.chamado.atrasado)
        dados = json.loads(
            self.client.get(reverse("chamado_painel_dados")).content
        )
        self.assertEqual(dados["atrasados"], 0)

    def test_atrasado_vai_para_o_topo_mesmo_sendo_leve(self):
        """Esperar um dia inteiro é pior que a urgência escrita na abertura."""
        self.chamado_outro.prioridade = Chamado.Prioridade.LEVE
        self.chamado_outro.save(update_fields=["prioridade"])
        self.envelhece(self.chamado_outro, horas=30)
        resposta = self.client.get(reverse("chamado_painel"))
        ordem = [c.pk for c in resposta.context["chamados"]]
        # o urgente self.chamado fica atrás do leve que está parado há 30h
        self.assertEqual(ordem[0], self.chamado_outro.pk)

    def test_encerrado_hoje_aparece_no_painel_com_o_status(self):
        self.chamado_outro.status = Chamado.Status.ENCERRADO
        self.chamado_outro.realizado = "Retirado o papel."
        self.chamado_outro.encerrado_em = timezone.now()
        self.chamado_outro.save()
        dados = json.loads(
            self.client.get(reverse("chamado_painel_dados")).content
        )
        self.assertEqual(dados["total"], 1)
        self.assertEqual(dados["qtd_encerrados"], 1)
        self.assertIn("Encerrado", dados["html"])


class OrdemDeServicoImpressaTests(BaseComChamado):
    """A folha física tem que sair com o mesmo número da OS do sistema."""

    def test_o_documento_traz_o_numero_da_os(self):
        resposta = self.client.get(reverse("chamado_imprimir", args=[self.chamado.pk]))
        self.assertEqual(resposta.status_code, 200)
        html = resposta.content.decode()
        self.assertEqual(html.count(self.chamado.numero_os) >= 3, True)
        self.assertIn("Ordem de Serviço Nº", html)

    def test_o_documento_traz_os_dados_ja_preenchidos(self):
        self.cliente.documento = "12.345.678/0001-90"
        self.cliente.telefone = "(82) 99999-0000"
        self.cliente.save()
        html = self.client.get(
            reverse("chamado_imprimir", args=[self.chamado.pk])
        ).content.decode()
        for esperado in (
            "RODOVIÁRIO", "12.345.678/0001-90", "(82) 99999-0000",
            self.maquina.numero_patrimonio, "HP", "LASER 432",
            "Não liga.", self.user.get_username(),
        ):
            with self.subTest(esperado=esperado):
                self.assertIn(esperado, html)

    def test_o_documento_tem_os_campos_para_o_tecnico_preencher(self):
        html = self.client.get(
            reverse("chamado_imprimir", args=[self.chamado.pk])
        ).content.decode()
        for secao in (
            "Serviço realizado", "Troca de peça", "Peça substituída",
            "Observações", "Assinatura do técnico",
            "Assinatura do cliente / acompanhante",
        ):
            with self.subTest(secao=secao):
                self.assertIn(secao, html)

    def test_so_quem_esta_logado_imprime(self):
        self.client.logout()
        resposta = self.client.get(reverse("chamado_imprimir", args=[self.chamado.pk]))
        self.assertEqual(resposta.status_code, 302)
        self.assertIn("/login/", resposta["Location"])


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class EncerramentoDaOrdemDeServicoTests(BaseComChamado):
    """O encerramento carrega o que foi escrito na OS física."""

    def dados(self, **extra):
        base = {
            "realizado": "Trocada a fonte queimada.",
            "peca_substituida": "",
            "observacoes": "",
        }
        base.update(extra)
        return base

    def encerra(self, **extra):
        return self.client.post(
            reverse("chamado_detalhe", args=[self.chamado.pk]), self.dados(**extra)
        )

    def test_encerra_sem_troca_de_peca(self):
        self.assertEqual(self.encerra().status_code, 302)
        self.chamado.refresh_from_db()
        self.assertTrue(self.chamado.encerrado)
        self.assertFalse(self.chamado.houve_troca_peca)
        self.assertEqual(self.chamado.peca_texto, "Não houve troca de peça")

    def test_troca_de_peca_exige_dizer_qual_peca(self):
        resposta = self.encerra(houve_troca_peca="on")
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("peca_substituida", resposta.context["form"].errors)
        self.chamado.refresh_from_db()
        self.assertFalse(self.chamado.encerrado)

    def test_grava_a_peca_substituida_e_as_observacoes(self):
        self.encerra(
            houve_troca_peca="on", peca_substituida="Fonte 500W",
            observacoes="Cliente pediu orçamento de SSD.",
        )
        self.chamado.refresh_from_db()
        self.assertTrue(self.chamado.houve_troca_peca)
        self.assertEqual(self.chamado.peca_substituida, "Fonte 500W")
        self.assertEqual(self.chamado.peca_texto, "Fonte 500W")
        self.assertIn("SSD", self.chamado.observacoes)

    def test_peca_escrita_sem_marcar_a_caixinha_marca_sozinho(self):
        """Esquecer de marcar é comum; perder a informação da peça, não."""
        self.encerra(peca_substituida="Toner preto")
        self.chamado.refresh_from_db()
        self.assertTrue(self.chamado.houve_troca_peca)

    def test_encerra_ja_anexando_a_os_digitalizada(self):
        pdf = SimpleUploadedFile(
            "os-0001.pdf", b"%PDF-1.4 assinado", content_type="application/pdf"
        )
        self.encerra(arquivo_os=pdf)
        self.chamado.refresh_from_db()
        self.assertTrue(self.chamado.encerrado)
        self.assertIn("os-0001", self.chamado.nome_arquivo_os)

    def test_recusa_arquivo_que_nao_e_pdf_nem_imagem(self):
        ruim = SimpleUploadedFile("os.docx", b"nao", content_type="application/msword")
        resposta = self.encerra(arquivo_os=ruim)
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("arquivo_os", resposta.context["form"].errors)

    def test_recusa_pdf_falso_na_os(self):
        """Nome termina em .pdf, mas o conteúdo não começa com %PDF-."""
        falso = SimpleUploadedFile(
            "os-0001.pdf", b"isto nao e um pdf de verdade",
            content_type="application/pdf",
        )
        resposta = self.encerra(arquivo_os=falso)
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("arquivo_os", resposta.context["form"].errors)
        self.chamado.refresh_from_db()
        self.assertFalse(self.chamado.arquivo_os)


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class AnexoDaOrdemDeServicoTests(BaseComChamado):
    """A folha assinada pode chegar depois — inclusive com a OS já encerrada."""

    def anexa(self, nome="os-0001.pdf", conteudo=b"%PDF-1.4 assinado"):
        return self.client.post(
            reverse("chamado_detalhe", args=[self.chamado.pk]),
            {
                "anexar": "1",
                "arquivo_os": SimpleUploadedFile(
                    nome, conteudo, content_type="application/pdf"
                ),
            },
        )

    def encerra_o_chamado(self):
        self.chamado.status = Chamado.Status.ENCERRADO
        self.chamado.realizado = "Trocada a fonte."
        self.chamado.encerrado_em = timezone.now()
        self.chamado.save()

    def test_anexa_depois_do_encerramento(self):
        self.encerra_o_chamado()
        self.assertEqual(self.anexa().status_code, 302)
        self.chamado.refresh_from_db()
        self.assertIn("os-0001", self.chamado.nome_arquivo_os)
        self.assertTrue(self.chamado.encerrado)   # continua encerrado

    def test_anexar_nao_encerra_um_chamado_aberto(self):
        self.anexa()
        self.chamado.refresh_from_db()
        self.assertTrue(self.chamado.arquivo_os)
        self.assertFalse(self.chamado.encerrado)

    def test_anexar_sem_escolher_arquivo_da_erro(self):
        resposta = self.client.post(
            reverse("chamado_detalhe", args=[self.chamado.pk]), {"anexar": "1"}
        )
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("arquivo_os", resposta.context["anexo_form"].errors)

    def test_o_arquivo_anexado_abre_pelo_django(self):
        self.anexa()
        resposta = self.client.get(reverse("chamado_arquivo", args=[self.chamado.pk]))
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(resposta["Content-Type"], "application/pdf")

    def test_sem_anexo_o_link_do_arquivo_da_404(self):
        resposta = self.client.get(reverse("chamado_arquivo", args=[self.chamado.pk]))
        self.assertEqual(resposta.status_code, 404)

    def test_quem_nao_esta_logado_nao_abre_o_comprovante(self):
        self.anexa()
        self.client.logout()
        resposta = self.client.get(reverse("chamado_arquivo", args=[self.chamado.pk]))
        self.assertEqual(resposta.status_code, 302)


class ValorNaoNegativoTests(TestCase):
    """Zero é um valor válido (equipamento cedido sem cobrança) — só
    negativo é barrado, nos 5 campos de valor monetário do sistema."""

    def test_valor_compra_do_equipamento(self):
        equipamento = Equipamento(
            marca="DELL", modelo="OPTIPLEX", numero_patrimonio="5001",
            valor_compra=Decimal("-1"),
        )
        with self.assertRaises(ValidationError):
            equipamento.full_clean()
        equipamento.valor_compra = Decimal("0")
        equipamento.full_clean()

    def test_custo_da_manutencao(self):
        equipamento = Equipamento.objects.create(
            marca="DELL", modelo="OPTIPLEX", numero_patrimonio="5002",
        )
        manutencao = Manutencao(
            equipamento=equipamento, descricao="Troca de peça",
            custo=Decimal("-1"),
        )
        with self.assertRaises(ValidationError):
            manutencao.full_clean()
        manutencao.custo = Decimal("0")
        manutencao.full_clean()

    def test_valor_da_locacao(self):
        equipamento = Equipamento.objects.create(
            marca="DELL", modelo="OPTIPLEX", numero_patrimonio="5003",
        )
        cliente = Cliente.objects.create(nome="CLIENTE X")
        locacao = Locacao(
            equipamento=equipamento, cliente=cliente, valor=Decimal("-1"),
            data_inicio="2026-08-01",
        )
        with self.assertRaises(ValidationError):
            locacao.full_clean()
        locacao.valor = Decimal("0")
        locacao.full_clean()

    def test_valor_do_contrato(self):
        contrato = Contrato(numero="1", valor=Decimal("-1"))
        with self.assertRaises(ValidationError):
            contrato.full_clean()
        contrato.valor = Decimal("0")
        contrato.full_clean()

    def test_valor_do_aditivo(self):
        contrato = Contrato.objects.create(numero="1")
        aditivo = Aditivo(
            contrato=contrato, numero=1, descricao="x", valor=Decimal("-1"),
        )
        with self.assertRaises(ValidationError):
            aditivo.full_clean()
        aditivo.valor = Decimal("0")
        aditivo.full_clean()


class ValorDoAditivoPorMaquinaTests(BaseLogada):
    """O valor de cada máquina marcada no aditivo vem de um campo próprio
    (lido direto do POST, fora do ModelForm) — zero é aceito (equipamento
    cedido sem cobrança), só negativo é recusado."""

    def setUp(self):
        super().setUp()
        self.cliente = Cliente.objects.create(nome="RODOSERGIPE")
        self.contrato = Contrato.objects.create(
            numero="10", cliente=self.cliente, data_contrato="2026-08-01"
        )
        self.maquina = Equipamento.objects.get(numero_patrimonio="1001")

    def enviar(self, valor):
        return self.client.post(
            reverse("aditivo_novo", args=[self.contrato.pk]),
            {
                "tipo": Aditivo.Tipo.ADICAO, "descricao": "", "valor": "1000.00",
                "data": "2026-09-01", "observacoes": "",
                "equipamentos": [self.maquina.pk],
                f"valor_equip_{self.maquina.pk}": valor,
            },
        )

    def test_aceita_maquina_marcada_com_valor_zero(self):
        resposta = self.enviar("0")
        self.assertEqual(resposta.status_code, 302)
        self.assertEqual(
            Locacao.objects.get(equipamento=self.maquina).valor, Decimal("0")
        )

    def test_recusa_valor_negativo(self):
        resposta = self.enviar("-50")
        self.assertEqual(resposta.status_code, 200)
        self.assertFalse(Locacao.objects.filter(equipamento=self.maquina).exists())


class ValorDeLocacaoEmLoteTests(BaseLogada):
    """Aplicar um mesmo valor a várias máquinas do contrato de uma vez."""

    def setUp(self):
        super().setUp()
        self.cliente = Cliente.objects.create(nome="RODOVIÁRIO")
        self.contrato = Contrato.objects.create(numero="77", cliente=self.cliente)
        self.outro_contrato = Contrato.objects.create(
            numero="88", cliente=self.cliente
        )
        self.m1 = Equipamento.objects.get(numero_patrimonio="1001")
        self.m2 = Equipamento.objects.get(numero_patrimonio="1002")
        self.m3 = Equipamento.objects.get(numero_patrimonio="1003")
        self.l1 = self.loca(self.m1, self.contrato, "100.00")
        self.l2 = self.loca(self.m2, self.contrato, "150.00")
        self.l3 = self.loca(self.m3, self.outro_contrato, "999.00")

    def loca(self, maquina, contrato, valor, ativa=True):
        return Locacao.objects.create(
            equipamento=maquina, cliente=self.cliente, contrato=contrato,
            valor=valor, data_inicio="2026-08-05", ativa=ativa,
        )

    def aplica(self, ids, valor="250.00", contrato=None):
        return self.client.post(
            reverse("locacao_valor_em_lote",
                    args=[(contrato or self.contrato).pk]),
            {"valor": valor, "locacoes": ids},
        )

    def test_erro_de_validacao_fora_do_campo_valor_nao_quebra(self):
        """Regressão: `form.errors["valor"][0]` estourava KeyError se o erro
        de validação não viesse do campo "valor" (ex.: um clean() futuro que
        recusa sem apontar campo nenhum)."""
        def clean_com_erro_geral(self_form):
            raise ValidationError("Algo deu errado na validação.")

        with mock.patch.object(ValorEmLoteForm, "clean", clean_com_erro_geral):
            resposta = self.aplica([self.l1.pk])
        self.assertEqual(resposta.status_code, 302)  # redireciona, não quebra
        self.l1.refresh_from_db()
        self.assertEqual(str(self.l1.valor), "100.00")  # nada foi alterado

    def test_aplica_o_mesmo_valor_nas_marcadas(self):
        resposta = self.aplica([self.l1.pk, self.l2.pk])
        self.assertEqual(resposta.status_code, 302)
        self.l1.refresh_from_db(); self.l2.refresh_from_db()
        self.assertEqual(str(self.l1.valor), "250.00")
        self.assertEqual(str(self.l2.valor), "250.00")

    def test_nao_mexe_em_quem_nao_foi_marcado(self):
        self.aplica([self.l1.pk])
        self.l2.refresh_from_db()
        self.assertEqual(str(self.l2.valor), "150.00")

    def test_nao_alcanca_locacao_de_outro_contrato(self):
        """Mesmo mandando o id na mão, a locação do contrato 88 não muda."""
        self.aplica([self.l1.pk, self.l3.pk])
        self.l3.refresh_from_db()
        self.assertEqual(str(self.l3.valor), "999.00")

    def test_nao_altera_locacao_encerrada(self):
        self.l2.ativa = False
        self.l2.save(update_fields=["ativa"])
        self.aplica([self.l1.pk, self.l2.pk])
        self.l2.refresh_from_db()
        self.assertEqual(str(self.l2.valor), "150.00")

    def test_sem_marcar_nenhuma_avisa_e_nao_muda_nada(self):
        self.aplica([])
        self.l1.refresh_from_db()
        self.assertEqual(str(self.l1.valor), "100.00")

    def test_valor_zero_e_aceito(self):
        """Máquina cedida sem cobrança — zero é um valor válido, só negativo não é."""
        resposta = self.aplica([self.l1.pk], valor="0")
        self.assertEqual(resposta.status_code, 302)
        self.l1.refresh_from_db()
        self.assertEqual(str(self.l1.valor), "0.00")

    def test_valor_negativo_e_recusado(self):
        self.aplica([self.l1.pk], valor="-10")
        self.l1.refresh_from_db()
        self.assertEqual(str(self.l1.valor), "100.00")

    def test_valor_vazio_e_recusado(self):
        self.aplica([self.l1.pk], valor="")
        self.l1.refresh_from_db()
        self.assertEqual(str(self.l1.valor), "100.00")

    def test_cada_alteracao_vira_linha_no_historico(self):
        self.aplica([self.l1.pk, self.l2.pk])
        historico = Movimentacao.objects.filter(equipamento=self.m1)
        self.assertEqual(historico.count(), 1)
        texto = historico.first().descricao
        self.assertIn("100,00", texto)
        self.assertIn("250,00", texto)
        self.assertIn(self.contrato.identificacao, texto)

    def test_quem_ja_estava_no_valor_nao_gera_historico(self):
        self.aplica([self.l1.pk, self.l2.pk], valor="100.00")
        self.assertEqual(
            Movimentacao.objects.filter(equipamento=self.m1).count(), 0
        )
        self.l2.refresh_from_db()
        self.assertEqual(str(self.l2.valor), "100.00")

    def test_get_nao_altera_nada(self):
        self.client.get(reverse("locacao_valor_em_lote", args=[self.contrato.pk]))
        self.l1.refresh_from_db()
        self.assertEqual(str(self.l1.valor), "100.00")

    def test_a_tela_do_contrato_oferece_marcar_e_aplicar(self):
        html = self.client.get(
            reverse("contrato_detalhe", args=[self.contrato.pk])
        ).content.decode()
        self.assertIn('name="locacoes"', html)
        self.assertIn("marcar-todas", html)
        self.assertIn("Aplicar às", html)

    def test_sem_permissao_de_alterar_a_tela_nao_mostra_o_lote(self):
        sem_poder = get_user_model().objects.create_user(
            "recepcao", "r@exemplo.com", "senha-de-teste"
        )
        self.client.force_login(sem_poder)
        html = self.client.get(
            reverse("contrato_detalhe", args=[self.contrato.pk])
        ).content.decode()
        self.assertNotIn('name="locacoes"', html)

    def test_sem_permissao_o_post_e_barrado(self):
        sem_poder = get_user_model().objects.create_user(
            "recepcao2", "r2@exemplo.com", "senha-de-teste"
        )
        self.client.force_login(sem_poder)
        resposta = self.aplica([self.l1.pk])
        self.assertEqual(resposta.status_code, 403)
        self.l1.refresh_from_db()
        self.assertEqual(str(self.l1.valor), "100.00")


class ImportarClientesTests(TestCase):
    """Comando importar_clientes: cadastra só os novos, respeitando filiais."""

    def importa(self, linhas, **opcoes):
        from openpyxl import Workbook

        planilha = Workbook()
        planilha.active.append(["Cliente", "CNPJ", "Telefone"])
        for linha in linhas:
            planilha.active.append(list(linha))
        with tempfile.TemporaryDirectory() as pasta:
            caminho = os.path.join(pasta, "clientes.xlsx")
            planilha.save(caminho)
            saida = io.StringIO()
            call_command("importar_clientes", caminho, stdout=saida, **opcoes)
        return saida.getvalue()

    def nomes(self):
        return sorted(Cliente.objects.values_list("nome", flat=True))

    def test_cadastra_novos_e_ignora_repetidos(self):
        Cliente.objects.create(nome="Alfa Ltda", documento="11.111.111/0001-11")
        saida = self.importa([
            ("ALFA LTDA", "11111111000111", ""),      # mesmo nome e CNPJ
            ("Beta", "22.222.222/0001-22", "7199990000"),
            ("Beta", "22.222.222/0001-22", ""),       # repetido na planilha
        ])
        self.assertEqual(self.nomes(), ["Alfa Ltda", "Beta"])
        self.assertIn("1 novos, 2 já cadastrados, 0 para revisar", saida)

    def test_mesmo_cnpj_com_nome_diferente_ja_esta_cadastrado(self):
        Cliente.objects.create(nome="Clínica Qualidor", documento="46.683.617/0001-50")
        saida = self.importa([
            ("QUALIDOR", "46.683.617/0001-50", ""),   # nome escrito de outro jeito
            ("QUALIDOR /", "46683617000150", ""),
        ])
        self.assertEqual(self.nomes(), ["Clínica Qualidor"])
        self.assertIn("0 novos, 2 já cadastrados", saida)

    def test_mesmo_cnpj_repetido_na_planilha_com_nomes_diferentes_entra_uma_vez(self):
        self.importa([
            ("Hospital Cirurgia", "13.016.332/0001-06", ""),
            ("Hospital Cirurgia Recarga", "13.016.332/0001-06", ""),
        ])
        self.assertEqual(self.nomes(), ["Hospital Cirurgia"])

    def test_filiais_mesmo_cnpj_com_nome_diferente_entra_como_filial(self):
        Cliente.objects.create(nome="Matriz", documento="33.333.333/0001-33")
        self.importa(
            [
                ("Filial Centro", "33.333.333/0001-33", ""),
                ("MATRIZ", "33.333.333/0001-33", ""),   # mesmo nome e CNPJ
            ],
            filiais=True,
        )
        self.assertEqual(self.nomes(), ["Filial Centro", "Matriz"])

    def test_mesmo_nome_com_cnpj_diferente_vai_para_revisar(self):
        Cliente.objects.create(nome="Master Truck", documento="23.425.699/7000-13")
        saida = self.importa([("MASTER TRUCK", "23.425.69970001-37", "")])
        self.assertEqual(self.nomes(), ["Master Truck"])
        self.assertIn("Linha 2 para revisar", saida)
        self.assertIn("1 para revisar", saida)

    def test_mesmo_nome_sem_cnpj_cadastrado_vai_para_revisar(self):
        Cliente.objects.create(nome="Sem Documento")
        self.importa([("Sem Documento", "44.444.444/0001-44", "")])
        self.assertEqual(Cliente.objects.count(), 1)

    def test_linha_sem_cnpj_compara_so_pelo_nome(self):
        Cliente.objects.create(nome="Órfão", documento="55.555.555/0001-55")
        self.importa([("ORFAO", "SEM PREENCHIMENTO", ""), ("Novo", "", "")])
        self.assertEqual(self.nomes(), ["Novo", "Órfão"])

    def test_documento_sem_numeros_fica_vazio(self):
        self.importa([("Gama", "SEM PREENCHIMENTO", "")])
        self.assertEqual(Cliente.objects.get(nome="Gama").documento, "")

    def test_remover_palavras_e_junta_as_linhas_da_mesma_empresa(self):
        self.importa(
            [
                ("GUIMA MOTOS (IMPRESSORA)", "57.794.914/0001-99", ""),
                ("GUIMA MOTOS (NOTEBOOK)", "57.794.914/0001-99", ""),
                ("GUIMA NOTEBOOK", "06.723.468.0001-90", ""),
                ("GUIMA", "06.723.468.0001-90", ""),
                ("RENASCEÇA IMPRESSORA", "", ""),
            ],
            remover_palavras="notebook,impressora",
        )
        self.assertEqual(self.nomes(), ["GUIMA", "GUIMA MOTOS", "RENASCEÇA"])

    def test_sem_a_opcao_as_palavras_ficam_no_nome(self):
        self.importa([("RENASCEÇA IMPRESSORA", "", "")])
        self.assertEqual(self.nomes(), ["RENASCEÇA IMPRESSORA"])

    def test_simular_nao_grava(self):
        saida = self.importa([("Delta", "66.666.666/0001-66", "")], simular=True)
        self.assertEqual(Cliente.objects.count(), 0)
        self.assertIn("SIMULAÇÃO", saida)
        self.assertIn("1 novos", saida)

    def test_linha_sem_nome_e_relatada(self):
        saida = self.importa([("", "77.777.777/0001-77", "")])
        self.assertEqual(Cliente.objects.count(), 0)
        self.assertIn("sem nome", saida)



def _pdf(nome="documento.pdf"):
    return SimpleUploadedFile(nome, b"%PDF-1.4 teste", content_type="application/pdf")


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class LinkDoArquivoAtualTests(BaseComChamado):
    """O "Atualmente: arquivo" dos campos de upload abre pela view protegida.

    A pasta media não é servida por URL pública, então o link padrão do
    Django (/media/...) dava 404 — e, quando era servida, abria o PDF sem
    checar permissão.
    """

    def setUp(self):
        super().setUp()
        self.contrato = Contrato.objects.create(
            numero="20", cliente=self.cliente, data_contrato="2026-08-01",
            arquivo=_pdf("contrato-20.pdf"),
        )
        self.aditivo = Aditivo.objects.create(
            contrato=self.contrato, numero=1, descricao="Manual",
            data="2026-09-01", arquivo=_pdf("aditivo-1.pdf"),
        )
        self.chamado.arquivo_os = _pdf("os.pdf")
        self.chamado.save()

    def confere(self, url, protegida):
        html = self.client.get(url).content.decode()
        self.assertNotIn("/media/", html)
        self.assertIn(f'href="{protegida}"', html)

    def test_editar_contrato(self):
        self.confere(
            reverse("contrato_editar", args=[self.contrato.pk]),
            reverse("contrato_pdf", args=[self.contrato.pk]),
        )

    def test_editar_aditivo(self):
        self.confere(
            reverse("aditivo_editar", args=[self.aditivo.pk]),
            reverse("aditivo_pdf", args=[self.aditivo.pk]),
        )

    def test_encerramento_do_chamado(self):
        self.confere(
            reverse("chamado_detalhe", args=[self.chamado.pk]),
            reverse("chamado_arquivo", args=[self.chamado.pk]),
        )

    def test_admin_do_contrato_e_aditivos_dentro_dele(self):
        url = reverse("admin:inventario_contrato_change", args=[self.contrato.pk])
        self.confere(url, reverse("contrato_pdf", args=[self.contrato.pk]))
        self.confere(url, reverse("aditivo_pdf", args=[self.aditivo.pk]))

    def test_admin_do_aditivo(self):
        self.confere(
            reverse("admin:inventario_aditivo_change", args=[self.aditivo.pk]),
            reverse("aditivo_pdf", args=[self.aditivo.pk]),
        )

    def test_admin_do_chamado(self):
        self.confere(
            reverse("admin:inventario_chamado_change", args=[self.chamado.pk]),
            reverse("chamado_arquivo", args=[self.chamado.pk]),
        )

    def test_limpar_continua_removendo_o_pdf_do_contrato(self):
        resposta = self.client.post(
            reverse("contrato_editar", args=[self.contrato.pk]),
            {
                "numero": "20", "titulo": "", "cliente": self.cliente.pk,
                "data_contrato": "2026-08-01", "valor": "",
                "observacoes": "", "arquivo-clear": "on",
            },
        )
        self.assertEqual(resposta.status_code, 302)
        self.contrato.refresh_from_db()
        self.assertFalse(self.contrato.arquivo)


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class EdicaoDeAditivoTests(BaseLogada):
    """Editar um aditivo corrige o registro sem mexer nas máquinas."""

    def setUp(self):
        super().setUp()
        self.cliente = Cliente.objects.create(nome="RODOSERGIPE")
        self.contrato = Contrato.objects.create(
            numero="10", cliente=self.cliente, data_contrato="2026-08-01"
        )
        self.manual = Aditivo.objects.create(
            contrato=self.contrato, numero=1, tipo=Aditivo.Tipo.REMOCAO,
            descricao="1 máquina removida", valor="100.00", data="2026-08-10",
        )
        self.maquina = Equipamento.objects.get(numero_patrimonio="1001")
        self.com_maquina = Aditivo.objects.create(
            contrato=self.contrato, numero=2, tipo=Aditivo.Tipo.ADICAO,
            descricao="1 máquina(s) incluída(s): INF-1001", valor="250.00",
            data="2026-09-01",
        )
        self.locacao = Locacao.objects.create(
            equipamento=self.maquina, cliente=self.cliente,
            contrato=self.contrato, aditivo=self.com_maquina,
            valor="250.00", data_inicio="2026-09-01", ativa=True,
        )

    def edita(self, aditivo, **extra):
        dados = {
            "tipo": aditivo.tipo, "descricao": aditivo.descricao,
            "valor": aditivo.valor, "data": "2026-09-15",
            "observacoes": "corrigido",
        }
        dados.update(extra)
        return self.client.post(reverse("aditivo_editar", args=[aditivo.pk]), dados)

    def test_corrige_os_dados_e_mantem_o_numero(self):
        resposta = self.edita(self.manual, descricao="2 máquinas removidas", valor="80")
        self.assertRedirects(
            resposta, reverse("contrato_detalhe", args=[self.contrato.pk])
        )
        self.manual.refresh_from_db()
        self.assertEqual(self.manual.descricao, "2 máquinas removidas")
        self.assertEqual(self.manual.valor, Decimal("80"))
        self.assertEqual(str(self.manual.data), "2026-09-15")
        self.assertEqual(self.manual.numero, 1)

    def test_com_maquinas_so_o_tipo_fica_travado(self):
        # O valor é o novo valor mensal do contrato: pode ser corrigido.
        self.edita(self.com_maquina, tipo=Aditivo.Tipo.REMOCAO, valor="999")
        self.com_maquina.refresh_from_db()
        self.assertEqual(self.com_maquina.tipo, Aditivo.Tipo.ADICAO)
        self.assertEqual(self.com_maquina.valor, Decimal("999"))
        self.assertEqual(self.com_maquina.observacoes, "corrigido")
        self.locacao.refresh_from_db()
        self.assertTrue(self.locacao.ativa)
        self.assertEqual(self.locacao.aditivo, self.com_maquina)

    def test_troca_o_pdf(self):
        self.edita(self.manual, arquivo=_pdf("aditivo-assinado.pdf"))
        self.manual.refresh_from_db()
        self.assertIn("aditivo-assinado", self.manual.arquivo.name)

    def test_recusa_arquivo_que_nao_e_pdf(self):
        resposta = self.edita(
            self.manual, arquivo=SimpleUploadedFile("foto.jpg", b"x")
        )
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("arquivo", resposta.context["form"].errors)

    def test_recusa_pdf_falso(self):
        """Nome termina em .pdf, mas o conteúdo não começa com %PDF-."""
        resposta = self.edita(
            self.manual,
            arquivo=SimpleUploadedFile(
                "aditivo.pdf", b"isto nao e um pdf de verdade",
                content_type="application/pdf",
            ),
        )
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("arquivo", resposta.context["form"].errors)
        self.manual.refresh_from_db()
        self.assertFalse(self.manual.arquivo)

    def test_botao_de_editar_aparece_na_ficha_do_contrato(self):
        html = self.client.get(
            reverse("contrato_detalhe", args=[self.contrato.pk])
        ).content.decode()
        self.assertIn(reverse("aditivo_editar", args=[self.manual.pk]), html)
        self.assertIn(reverse("aditivo_editar", args=[self.com_maquina.pk]), html)

    def test_sem_permissao_de_alterar_aditivo_da_403(self):
        sem_perm = get_user_model().objects.create_user("sem", password="x")
        self.client.force_login(sem_perm)
        resposta = self.client.get(reverse("aditivo_editar", args=[self.manual.pk]))
        self.assertEqual(resposta.status_code, 403)


class BaseComPerfis(BaseComChamado):
    """O Analista (de BaseLogada) mais um técnico, a recepção
    e um superusuário que não é o Analista."""

    def setUp(self):
        from django.contrib.auth.models import Group

        super().setUp()
        User = get_user_model()
        self.tecnico = User.objects.create_user("tecnico", password="x")
        self.tecnico.groups.add(Group.objects.get(name="Técnico"))
        self.recepcao = User.objects.create_user("Pedrorios1", password="x")
        self.recepcao.groups.add(Group.objects.get(name="Recepção"))
        self.outro_super = User.objects.create_superuser("chefe", password="x")
        # O chamado de BaseComChamado é do técnico; o outro fica com o Analista
        Chamado.objects.filter(pk=self.chamado.pk).update(tecnico=self.tecnico)
        self.chamado.refresh_from_db()


class AnalistaTests(BaseComPerfis):
    """Só o Analista define perfis e libera áreas — nem outro superusuário."""

    def test_so_o_analista_abre_a_tela_de_permissoes(self):
        url = reverse("permissoes_usuarios")
        self.assertEqual(self.client.get(url).status_code, 200)
        for usuario in (self.outro_super, self.recepcao, self.tecnico):
            self.client.force_login(usuario)
            self.assertEqual(self.client.get(url).status_code, 403)

    def test_administrador_antigo_nao_abre_mais(self):
        self.tecnico.is_staff = True
        self.tecnico.save()
        self.client.force_login(self.tecnico)
        self.assertEqual(self.client.get(reverse("permissoes_usuarios")).status_code, 403)

    def test_so_o_analista_mexe_em_usuarios_no_admin(self):
        lista = reverse("admin:auth_user_changelist")
        ficha = reverse("admin:auth_user_change", args=[self.outro_super.pk])
        self.assertEqual(self.client.get(lista).status_code, 200)
        self.client.force_login(self.outro_super)
        self.assertEqual(self.client.get(lista).status_code, 403)
        self.assertEqual(self.client.get(ficha).status_code, 403)
        # ...mas continua entrando no /admin/ para cuidar dos dados
        self.assertEqual(
            self.client.get(reverse("admin:inventario_cliente_changelist")).status_code,
            200,
        )

    def test_superusuario_nao_ganha_contratos_sozinho(self):
        self.client.force_login(self.outro_super)
        self.assertEqual(self.client.get(reverse("contrato_lista")).status_code, 403)

    def test_bloqueio_mostra_pagina_explicando_que_nao_e_erro(self):
        self.client.force_login(self.outro_super)
        resposta = self.client.get(reverse("contrato_lista"))
        self.assertContains(
            resposta, "Você não tem permissão para abrir esta área", status_code=403
        )

    def perfil(self, usuario, codigo):
        self.client.post(
            reverse("permissoes_usuarios"), {f"perfil_{usuario.pk}": codigo}
        )
        usuario.refresh_from_db()
        return {g.name for g in usuario.groups.all()}

    def test_analista_da_e_tira_superusuario(self):
        grupos = self.perfil(self.tecnico, "super")
        self.assertTrue(self.tecnico.is_superuser and self.tecnico.is_staff)
        self.assertEqual(grupos, set())
        grupos = self.perfil(self.tecnico, "tecnico")
        self.assertFalse(self.tecnico.is_superuser or self.tecnico.is_staff)
        self.assertEqual(grupos, {"Técnico"})

    def test_analista_troca_tecnico_por_recepcao(self):
        self.assertEqual(self.perfil(self.tecnico, "recepcao"), {"Recepção"})

    def test_analista_libera_contratos(self):
        self.client.post(
            reverse("permissoes_usuarios"),
            {f"perfil_{self.tecnico.pk}": "tecnico",
             f"ver_contratos_{self.tecnico.pk}": "on"},
        )
        self.client.force_login(self.tecnico)
        self.assertEqual(self.client.get(reverse("contrato_lista")).status_code, 200)

    @override_settings(USUARIO_ANALISTA="outro-login")
    def test_o_analista_e_o_login_configurado(self):
        self.assertEqual(self.client.get(reverse("permissoes_usuarios")).status_code, 403)


class ContratosNoAdminTests(BaseComPerfis):
    """O /admin/ respeita a área Contratos, igual às telas do sistema.

    Antes, o superusuário que não recebeu "ver_contratos" levava 403 em
    /contratos/ mas via a lista inteira em /admin/inventario/contrato/.
    """

    def setUp(self):
        super().setUp()
        self.contrato = Contrato.objects.create(
            cliente=self.cliente, data_contrato="2026-08-01", titulo="Locação de impressoras"
        )
        self.aditivo = Aditivo.objects.create(
            contrato=self.contrato, numero=1, descricao="1 máquina incluída"
        )
        self.urls = [
            reverse("admin:inventario_contrato_changelist"),
            reverse("admin:inventario_contrato_change", args=[self.contrato.pk]),
            reverse("admin:inventario_contrato_add"),
            reverse("admin:inventario_contrato_delete", args=[self.contrato.pk]),
            reverse("admin:inventario_aditivo_changelist"),
            reverse("admin:inventario_aditivo_change", args=[self.aditivo.pk]),
        ]

    def libera_contratos(self, usuario):
        from django.contrib.auth.models import Permission

        usuario.user_permissions.add(Permission.objects.get(
            content_type__app_label="inventario", codename="ver_contratos"
        ))

    def test_superusuario_sem_a_area_nao_abre_contratos_no_admin(self):
        self.client.force_login(self.outro_super)
        for url in self.urls:
            self.assertEqual(self.client.get(url).status_code, 403, url)

    def test_superusuario_sem_a_area_nao_ve_contratos_no_indice_do_admin(self):
        self.client.force_login(self.outro_super)
        indice = self.client.get(reverse("admin:index"))
        self.assertNotContains(indice, reverse("admin:inventario_contrato_changelist"))
        self.assertNotContains(indice, reverse("admin:inventario_aditivo_changelist"))
        # O resto do admin continua igual
        self.assertContains(indice, reverse("admin:inventario_cliente_changelist"))

    def test_superusuario_nao_exclui_contrato_pelo_admin(self):
        self.client.force_login(self.outro_super)
        self.client.post(
            reverse("admin:inventario_contrato_delete", args=[self.contrato.pk]),
            {"post": "yes"},
        )
        self.assertTrue(Contrato.objects.filter(pk=self.contrato.pk).exists())

    def test_superusuario_com_a_area_liberada_abre_contratos_no_admin(self):
        self.libera_contratos(self.outro_super)
        self.client.force_login(self.outro_super)
        for url in self.urls:
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_analista_abre_contratos_no_admin(self):
        for url in self.urls:
            self.assertEqual(self.client.get(url).status_code, 200, url)


class LocacoesNoAdminTests(BaseComPerfis):
    """No /admin/ de Locações e de Equipamentos, quem não tem a área Contratos
    não vê de qual contrato é cada locação — e o vínculo não se perde ao salvar.
    Também vale ali a trava de status da máquina locada."""

    def setUp(self):
        super().setUp()
        self.contrato = Contrato.objects.create(
            cliente=self.cliente, data_contrato="2026-03-15"
        )
        self.maquina.status = Equipamento.Status.LOCADO
        self.maquina.save()
        # A locação ativa da máquina vem de BaseComChamado; aqui ganha contrato
        self.locacao = Locacao.objects.get(equipamento=self.maquina, ativa=True)
        self.locacao.contrato = self.contrato
        self.locacao.save()

    def test_lista_de_locacoes_sem_contrato_para_quem_nao_tem_a_area(self):
        self.client.force_login(self.outro_super)
        lista = self.client.get(reverse("admin:inventario_locacao_changelist"))
        self.assertEqual(lista.status_code, 200)
        self.assertNotContains(lista, "15/03/2026")

    def test_lista_de_locacoes_com_contrato_para_o_analista(self):
        lista = self.client.get(reverse("admin:inventario_locacao_changelist"))
        self.assertContains(lista, "15/03/2026")

    def test_busca_pelo_contrato_so_para_quem_tem_a_area(self):
        from django.contrib import admin as django_admin

        modelo_admin = django_admin.site._registry[Locacao]
        pedido = mock.Mock(user=self.outro_super)
        self.assertNotIn("contrato__numero", modelo_admin.get_search_fields(pedido))
        pedido.user = self.user
        self.assertIn("contrato__numero", modelo_admin.get_search_fields(pedido))

    def test_ficha_da_locacao_sem_campo_de_contrato(self):
        self.client.force_login(self.outro_super)
        url = reverse("admin:inventario_locacao_change", args=[self.locacao.pk])
        ficha = self.client.get(url)
        self.assertNotContains(ficha, 'name="contrato"')
        self.assertNotContains(ficha, 'name="aditivo"')
        self.client.force_login(self.user)
        self.assertContains(self.client.get(url), 'name="contrato"')

    def test_salvar_a_locacao_sem_a_area_mantem_o_contrato(self):
        self.client.force_login(self.outro_super)
        resposta = self.client.post(
            reverse("admin:inventario_locacao_change", args=[self.locacao.pk]),
            {
                "equipamento": self.maquina.pk, "cliente": self.cliente.pk,
                "valor": "300.00", "data_inicio": "2026-08-05", "data_fim": "",
                "ativa": "on", "observacoes": "",
            },
        )
        self.assertEqual(resposta.status_code, 302)
        self.locacao.refresh_from_db()
        self.assertEqual(self.locacao.valor, Decimal("300.00"))
        self.assertEqual(self.locacao.contrato, self.contrato)

    def test_ficha_do_equipamento_sem_contrato_nas_locacoes(self):
        url = reverse("admin:inventario_equipamento_change", args=[self.maquina.pk])
        self.client.force_login(self.outro_super)
        self.assertNotContains(self.client.get(url), 'name="locacoes-0-contrato"')
        self.client.force_login(self.user)
        self.assertContains(self.client.get(url), 'name="locacoes-0-contrato"')

    def _form_do_admin(self, status):
        from django.contrib import admin as django_admin
        from django.forms.models import model_to_dict

        modelo_admin = django_admin.site._registry[Equipamento]
        Form = modelo_admin.get_form(mock.Mock(user=self.user), self.maquina)
        dados = {k: ("" if v is None else v) for k, v in model_to_dict(self.maquina).items()}
        dados["status"] = status
        return Form(dados, instance=self.maquina)

    def test_admin_recusa_disponivel_com_locacao_ativa(self):
        form = self._form_do_admin(Equipamento.Status.DISPONIVEL)
        self.assertFalse(form.is_valid())
        self.assertIn("Registre a devolução", str(form.errors["status"]))

    def test_admin_aceita_editar_maquina_locada_sem_mudar_o_status(self):
        form = self._form_do_admin(Equipamento.Status.LOCADO)
        self.assertTrue(form.is_valid(), form.errors)


class TrocaDeSenhaPeloAnalistaTests(BaseComPerfis):
    """O Analista define uma senha nova para quem esqueceu a sua."""

    SENHA = "Nova-senha-2026!"

    def troca(self, usuario, senha1=SENHA, senha2=SENHA):
        return self.client.post(
            reverse("usuario_trocar_senha", args=[usuario.pk]),
            {"new_password1": senha1, "new_password2": senha2},
        )

    def test_analista_troca_a_senha_e_a_pessoa_entra_com_ela(self):
        resposta = self.troca(self.tecnico)
        self.assertRedirects(resposta, reverse("permissoes_usuarios"))
        self.tecnico.refresh_from_db()
        self.assertTrue(self.tecnico.check_password(self.SENHA))
        self.assertTrue(self.client.login(username="tecnico", password=self.SENHA))

    def test_senhas_diferentes_ou_fracas_sao_recusadas(self):
        for s1, s2 in ((self.SENHA, "outra-coisa-2026"), ("123", "123")):
            resposta = self.troca(self.tecnico, s1, s2)
            self.assertEqual(resposta.status_code, 200)
            self.assertTrue(resposta.context["form"].errors)
        self.tecnico.refresh_from_db()
        self.assertFalse(self.tecnico.check_password(self.SENHA))

    def test_trocar_a_senha_desconecta_a_pessoa(self):
        from django.test import Client

        do_tecnico = Client()
        do_tecnico.force_login(self.tecnico)
        self.assertEqual(do_tecnico.get(reverse("chamado_lista")).status_code, 200)
        self.troca(self.tecnico)
        self.assertEqual(do_tecnico.get(reverse("chamado_lista")).status_code, 302)

    def test_so_o_analista_troca_senha(self):
        for usuario in (self.outro_super, self.recepcao, self.tecnico):
            self.client.force_login(usuario)
            resposta = self.troca(self.outro_super if usuario != self.outro_super else self.tecnico)
            self.assertEqual(resposta.status_code, 403, usuario.username)

    def test_senha_do_analista_nao_passa_por_aqui(self):
        self.assertEqual(self.troca(self.user).status_code, 404)

    def test_botao_aparece_na_tela_de_permissoes(self):
        html = self.client.get(reverse("permissoes_usuarios")).content.decode()
        self.assertIn(reverse("usuario_trocar_senha", args=[self.tecnico.pk]), html)


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class TecnicoTests(BaseComPerfis):
    """Cadastra equipamento e manutenção; vê e encerra só as OS dele."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.tecnico)

    def test_ve_so_as_proprias_os_na_lista_e_no_historico(self):
        lista = self.client.get(reverse("chamado_lista"), {"status": ""})
        self.assertEqual(list(lista.context["chamados"]), [self.chamado])
        self.assertEqual(lista.context["abertos"], 1)
        historico = self.client.get(reverse("chamado_historico"))
        self.assertEqual(historico.context["total"], 1)

    def test_card_da_propria_os_marcado_para_o_toque_duplo(self):
        self.client.force_login(self.recepcao)   # vê as duas OS
        Chamado.objects.filter(pk=self.chamado_outro.pk).update(tecnico=self.recepcao)
        html = self.client.get(reverse("chamado_lista"), {"status": ""}).content.decode()
        propria = reverse("chamado_detalhe", args=[self.chamado_outro.pk])
        alheia = reverse("chamado_detalhe", args=[self.chamado.pk])
        # Cada card: a abertura do <tr> até o data-url, com a classe no meio
        cards = dict(
            (url, classes) for classes, url in
            re.findall(r'<tr class="(linha-chamado[^"]*)"[^>]*?data-url="([^"]+)"', html, re.S)
        )
        self.assertEqual(cards[propria], "linha-chamado minha-os")
        self.assertEqual(cards[alheia], "linha-chamado")
        # Selo "Sua OS" só no card dele (fora a legenda da dica de toque)
        self.assertEqual(html.count('ms-1">Sua OS</span>'), 1)

    def test_os_de_outro_tecnico_da_403(self):
        for rota in ("chamado_detalhe", "chamado_imprimir", "chamado_arquivo"):
            resposta = self.client.get(reverse(rota, args=[self.chamado_outro.pk]))
            self.assertEqual(resposta.status_code, 403, rota)

    def test_o_painel_continua_mostrando_todos(self):
        dados = self.client.get(reverse("chamado_painel_dados")).json()
        self.assertEqual(dados["total"], 2)

    def test_encerra_a_propria_os_com_foto(self):
        resposta = self.client.post(
            reverse("chamado_detalhe", args=[self.chamado.pk]),
            {"realizado": "Trocada a fonte.", "peca_substituida": "",
             "observacoes": "",
             "arquivo_os": SimpleUploadedFile("os.jpg", b"\xff\xd8\xff\xe0foto",
                                              content_type="image/jpeg")},
        )
        self.assertEqual(resposta.status_code, 302)
        self.chamado.refresh_from_db()
        self.assertTrue(self.chamado.encerrado)
        self.assertTrue(self.chamado.arquivo_os.name.endswith(".jpg"))

    def test_nao_encerra_os_de_outro(self):
        resposta = self.client.post(
            reverse("chamado_detalhe", args=[self.chamado_outro.pk]),
            {"realizado": "x", "peca_substituida": "", "observacoes": ""},
        )
        self.assertEqual(resposta.status_code, 403)
        self.chamado_outro.refresh_from_db()
        self.assertFalse(self.chamado_outro.encerrado)

    def test_cadastra_equipamento_e_registra_manutencao(self):
        maquina = Equipamento.objects.get(numero_patrimonio="1001")
        self.assertEqual(self.client.get(reverse("equipamento_novo")).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("manutencao_nova", args=[maquina.pk])).status_code,
            200,
        )

    def test_nao_cadastra_cliente_fornecedor_nem_abre_chamado(self):
        for rota in ("cliente_novo", "fornecedor_novo", "chamado_novo"):
            self.assertEqual(self.client.get(reverse(rota)).status_code, 403, rota)

    def test_nao_exclui_equipamento(self):
        maquina = Equipamento.objects.get(numero_patrimonio="1001")
        resposta = self.client.post(reverse("equipamento_excluir", args=[maquina.pk]))
        self.assertEqual(resposta.status_code, 403)
        self.assertTrue(Equipamento.objects.filter(pk=maquina.pk).exists())

    def test_sem_permissao_de_excluir_nada(self):
        from django.contrib.auth.models import Group

        codenames = set(
            Group.objects.get(name="Técnico")
            .permissions.values_list("codename", flat=True)
        )
        self.assertFalse({c for c in codenames if c.startswith("delete_")})
        self.assertNotIn("add_cliente", codenames)
        self.assertNotIn("add_fornecedor", codenames)


class RecepcaoTests(BaseComPerfis):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.recepcao)

    def test_tem_tudo_do_cargo_menos_dar_permissoes(self):
        for rota in ("contrato_lista", "cliente_novo", "fornecedor_novo",
                     "equipamento_novo", "chamado_novo"):
            self.assertEqual(self.client.get(reverse(rota)).status_code, 200, rota)
        maquina = Equipamento.objects.get(numero_patrimonio="1001")
        resposta = self.client.post(reverse("equipamento_excluir", args=[maquina.pk]))
        self.assertEqual(resposta.status_code, 302)
        self.assertFalse(Equipamento.objects.filter(pk=maquina.pk).exists())
        self.assertTrue(self.recepcao.has_perm("inventario.delete_cliente"))
        self.assertTrue(self.recepcao.has_perm("inventario.delete_fornecedor"))
        self.assertEqual(self.client.get(reverse("permissoes_usuarios")).status_code, 403)
        # Não é superusuário: nem entra no /admin/
        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 302)

    def test_abre_chamado_e_ve_todas_as_os(self):
        self.assertEqual(self.client.get(reverse("chamado_novo")).status_code, 200)
        lista = self.client.get(reverse("chamado_lista"), {"status": ""})
        self.assertEqual(lista.context["total"], 2)
        self.assertEqual(
            self.client.get(reverse("chamado_detalhe", args=[self.chamado.pk])).status_code,
            200,
        )


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class LimiteDeTamanhoDoArquivoTests(BaseComChamado):
    def anexa(self, tamanho):
        # Prefixo de JPEG de verdade — senão a checagem de conteúdo (não só
        # de tamanho) barraria o arquivo antes de chegar no teste do limite.
        conteudo = b"\xff\xd8\xff" + b"x" * max(tamanho - 3, 0)
        return self.client.post(
            reverse("chamado_detalhe", args=[self.chamado.pk]),
            {"anexar": "1",
             "arquivo_os": SimpleUploadedFile("foto.jpg", conteudo,
                                              content_type="image/jpeg")},
        )

    def test_recusa_arquivo_acima_do_limite(self):
        from .forms import LIMITE_ARQUIVO_MB

        resposta = self.anexa(LIMITE_ARQUIVO_MB * 1024 * 1024 + 1)
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("limite", str(resposta.context["anexo_form"].errors))
        self.chamado.refresh_from_db()
        self.assertFalse(self.chamado.arquivo_os)

    def test_aceita_arquivo_dentro_do_limite(self):
        self.assertEqual(self.anexa(1024).status_code, 302)

    def test_editar_sem_trocar_o_arquivo_nao_confere_o_tamanho(self):
        cliente = Cliente.objects.create(nome="X")
        contrato = Contrato.objects.create(
            numero="1", cliente=cliente, data_contrato="2026-08-01",
        )
        # Arquivo "salvo" que não existe mais na pasta: não pode quebrar
        Contrato.objects.filter(pk=contrato.pk).update(arquivo="contratos/sumiu.pdf")
        resposta = self.client.post(
            reverse("contrato_editar", args=[contrato.pk]),
            {"numero": "1", "titulo": "", "cliente": cliente.pk,
             "data_contrato": "2026-08-01", "valor": "", "observacoes": ""},
        )
        self.assertEqual(resposta.status_code, 302)


class AplicarPerfisTests(BaseComPerfis):
    def roda(self, *args):
        saida = io.StringIO()
        call_command("aplicar_perfis", *args, stdout=saida)
        return saida.getvalue()

    def test_sem_confirmar_nao_grava(self):
        saida = self.roda("--recepcao", "tecnico")
        self.assertIn("Nada foi gravado", saida)
        self.outro_super.refresh_from_db()
        self.assertTrue(self.outro_super.is_superuser)

    def test_confirmar_tira_superusuario_de_todos_menos_o_analista(self):
        self.roda("--recepcao", "tecnico", "--confirmar")
        self.outro_super.refresh_from_db()
        self.assertFalse(self.outro_super.is_superuser or self.outro_super.is_staff)
        self.assertEqual(
            [g.name for g in self.outro_super.groups.all()], ["Técnico"]
        )
        self.assertEqual([g.name for g in self.tecnico.groups.all()], ["Recepção"])
        self.assertEqual([g.name for g in self.recepcao.groups.all()], ["Recepção"])
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_superuser)

    def test_superusuario_escolhido_fica_e_ganha_contratos(self):
        self.roda(
            "--superusuario", "Pedrorios1", "--contratos", "Pedrorios1",
            "--confirmar",
        )
        self.recepcao.refresh_from_db()
        self.assertTrue(self.recepcao.is_superuser and self.recepcao.is_staff)
        self.client.force_login(self.recepcao)
        for rota in ("contrato_lista", "cliente_novo", "fornecedor_novo", "chamado_novo"):
            self.assertEqual(self.client.get(reverse(rota)).status_code, 200, rota)
        # ...mas não dá permissão a ninguém
        self.assertEqual(self.client.get(reverse("permissoes_usuarios")).status_code, 403)
        self.assertEqual(
            self.client.get(reverse("admin:auth_user_changelist")).status_code, 403
        )

    def test_rodar_de_novo_nao_muda_nada(self):
        args = ("--superusuario", "Pedrorios1", "--contratos", "Pedrorios1")
        self.roda(*args, "--confirmar")
        self.assertIn("0 usuário(s) mudariam", self.roda(*args))

    def test_limpa_permissoes_diretas_mas_mantem_contratos(self):
        from django.contrib.auth.models import Permission

        diretas = Permission.objects.filter(
            content_type__app_label="inventario",
            codename__in=["add_cliente", "delete_equipamento", "ver_contratos"],
        )
        self.tecnico.user_permissions.add(*diretas)
        self.assertIn("2 permissões diretas", self.roda())
        self.roda("--confirmar")
        tecnico = get_user_model().objects.get(pk=self.tecnico.pk)
        self.assertFalse(tecnico.has_perm("inventario.add_cliente"))
        self.assertFalse(tecnico.has_perm("inventario.delete_equipamento"))
        self.assertEqual(
            [p.codename for p in tecnico.user_permissions.all()], ["ver_contratos"]
        )

    def test_login_inexistente_para_tudo(self):
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            self.roda("--recepcao", "ninguem", "--confirmar")
        self.outro_super.refresh_from_db()
        self.assertTrue(self.outro_super.is_superuser)

    @override_settings(USUARIO_ANALISTA="nao-existe")
    def test_sem_analista_nao_faz_nada(self):
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            self.roda("--confirmar")
        self.outro_super.refresh_from_db()
        self.assertTrue(self.outro_super.is_superuser)


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class ExclusaoDeChamadosTests(BaseComPerfis):
    """O Analista apaga chamados encerrados (os de teste), com confirmação."""

    def setUp(self):
        super().setUp()
        self.chamado_outro.status = Chamado.Status.ENCERRADO
        self.chamado_outro.realizado = "Teste."
        self.chamado_outro.encerrado_em = timezone.now()
        self.chamado_outro.arquivo_os = SimpleUploadedFile("os.pdf", b"%PDF-1.4")
        self.chamado_outro.save()
        self.caminho = self.chamado_outro.arquivo_os.path
        self.url = reverse("chamado_excluir")

    def test_selecao_so_aparece_para_o_analista_nos_encerrados(self):
        lista = reverse("chamado_lista")
        self.assertTrue(self.client.get(lista, {"status": "ENCERRADO"}).context["pode_excluir"])
        self.assertFalse(self.client.get(lista, {"status": "ABERTO"}).context["pode_excluir"])
        self.client.force_login(self.outro_super)
        self.assertFalse(self.client.get(lista, {"status": "ENCERRADO"}).context["pode_excluir"])

    def test_primeiro_mostra_a_lista_sem_apagar(self):
        resposta = self.client.post(self.url, {"chamados": [self.chamado_outro.pk]})
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(resposta.context["chamados"], [self.chamado_outro])
        self.assertTrue(Chamado.objects.filter(pk=self.chamado_outro.pk).exists())

    def test_confirmando_apaga_o_chamado_e_o_arquivo(self):
        resposta = self.client.post(
            self.url, {"chamados": [self.chamado_outro.pk], "confirmar": "1"}
        )
        self.assertEqual(resposta.status_code, 302)
        self.assertFalse(Chamado.objects.filter(pk=self.chamado_outro.pk).exists())
        self.assertFalse(os.path.exists(self.caminho))

    def test_chamado_aberto_nunca_e_apagado(self):
        self.client.post(
            self.url,
            {"chamados": [self.chamado.pk, self.chamado_outro.pk], "confirmar": "1"},
        )
        self.assertTrue(Chamado.objects.filter(pk=self.chamado.pk).exists())
        self.assertFalse(Chamado.objects.filter(pk=self.chamado_outro.pk).exists())

    def test_so_o_analista_exclui(self):
        for usuario in (self.outro_super, self.recepcao, self.tecnico):
            self.client.force_login(usuario)
            resposta = self.client.post(
                self.url, {"chamados": [self.chamado_outro.pk], "confirmar": "1"}
            )
            self.assertEqual(resposta.status_code, 403, usuario.username)
        self.assertTrue(Chamado.objects.filter(pk=self.chamado_outro.pk).exists())

    def encerra_o_aberto(self):
        Chamado.objects.filter(pk=self.chamado.pk).update(
            status=Chamado.Status.ENCERRADO, encerrado_em=timezone.now(),
            realizado="Teste.",
        )

    def novo_chamado(self):
        return Chamado.objects.create(
            cliente=self.cliente, equipamento=self.maquina, descricao="Novo",
            tecnico=self.user, aberto_por=self.user,
        )

    def test_apagando_todos_a_proxima_os_e_a_0001(self):
        self.encerra_o_aberto()
        todos = [self.chamado.pk, self.chamado_outro.pk]
        tela = self.client.post(self.url, {"chamados": todos})
        self.assertTrue(tela.context["apaga_todos"])
        self.client.post(
            self.url, {"chamados": todos, "confirmar": "1", "recomecar": "on"}
        )
        self.assertEqual(self.novo_chamado().numero_os, "0001")

    def test_sem_marcar_recomecar_a_numeracao_continua(self):
        self.encerra_o_aberto()
        todos = [self.chamado.pk, self.chamado_outro.pk]
        self.client.post(self.url, {"chamados": todos, "confirmar": "1"})
        self.assertGreater(self.novo_chamado().pk, max(todos))

    def test_nao_recomeca_se_sobrar_chamado(self):
        tela = self.client.post(self.url, {"chamados": [self.chamado_outro.pk]})
        self.assertFalse(tela.context["apaga_todos"])
        self.client.post(
            self.url,
            {"chamados": [self.chamado_outro.pk], "confirmar": "1", "recomecar": "on"},
        )
        self.assertGreater(self.novo_chamado().pk, self.chamado_outro.pk)

    def test_numero_da_proxima_os_nao_se_repete(self):
        ultimo = self.chamado_outro.pk
        self.client.post(self.url, {"chamados": [ultimo], "confirmar": "1"})
        novo = Chamado.objects.create(
            cliente=self.cliente, equipamento=self.maquina, descricao="Novo",
            tecnico=self.user, aberto_por=self.user,
        )
        self.assertGreater(novo.pk, ultimo)


class CancelamentoDeChamadoTests(BaseComPerfis):
    """Só o Analista e a Recepção cancelam um chamado, e com motivo."""

    def setUp(self):
        super().setUp()
        self.url = reverse("chamado_cancelar", args=[self.chamado.pk])

    def cancela(self, usuario=None, **extra):
        if usuario:
            self.client.force_login(usuario)
        dados = {"motivo_cancelamento": "Cliente resolveu sozinho."}
        dados.update(extra)
        return self.client.post(self.url, dados)

    def test_analista_cancela(self):
        resposta = self.cancela()
        self.assertEqual(resposta.status_code, 302)
        self.chamado.refresh_from_db()
        self.assertTrue(self.chamado.cancelado)
        self.assertEqual(self.chamado.motivo_cancelamento, "Cliente resolveu sozinho.")
        self.assertEqual(self.chamado.cancelado_por, self.user)
        self.assertIsNotNone(self.chamado.cancelado_em)

    def test_recepcao_cancela(self):
        self.cancela(usuario=self.recepcao)
        self.chamado.refresh_from_db()
        self.assertTrue(self.chamado.cancelado)
        self.assertEqual(self.chamado.cancelado_por, self.recepcao)

    def test_tecnico_nao_cancela(self):
        resposta = self.cancela(usuario=self.tecnico)
        self.assertEqual(resposta.status_code, 403)
        self.chamado.refresh_from_db()
        self.assertFalse(self.chamado.cancelado)

    def test_superusuario_que_nao_e_o_analista_nao_cancela(self):
        resposta = self.cancela(usuario=self.outro_super)
        self.assertEqual(resposta.status_code, 403)

    def test_motivo_e_obrigatorio(self):
        resposta = self.cancela(motivo_cancelamento="")
        self.assertEqual(resposta.status_code, 302)
        self.chamado.refresh_from_db()
        self.assertFalse(self.chamado.cancelado)

    def test_nao_cancela_chamado_ja_encerrado(self):
        self.chamado.status = Chamado.Status.ENCERRADO
        self.chamado.encerrado_em = timezone.now()
        self.chamado.realizado = "Teste."
        self.chamado.save()
        self.cancela()
        self.chamado.refresh_from_db()
        self.assertFalse(self.chamado.cancelado)
        self.assertTrue(self.chamado.encerrado)

    def test_nao_cancela_duas_vezes(self):
        self.cancela()
        self.cancela(motivo_cancelamento="Outro motivo.")
        self.chamado.refresh_from_db()
        self.assertEqual(self.chamado.motivo_cancelamento, "Cliente resolveu sozinho.")

    def test_cancelado_nao_fica_atrasado_nem_em_painel(self):
        from .views import _painel_dados

        Chamado.objects.filter(pk=self.chamado.pk).update(
            aberto_em=timezone.now() - timedelta(hours=48)
        )
        self.chamado.refresh_from_db()
        self.assertTrue(self.chamado.atrasado)
        self.cancela()
        self.chamado.refresh_from_db()
        self.assertFalse(self.chamado.atrasado)
        painel = _painel_dados()
        self.assertNotIn(
            self.chamado.pk, [c.pk for c in painel["chamados"]]
        )

    def test_cancelado_entra_junto_dos_encerrados_na_lista(self):
        self.cancela()
        resposta = self.client.get(reverse("chamado_lista"), {"status": "ENCERRADO"})
        self.assertIn(self.chamado.pk, [c.pk for c in resposta.context["chamados"]])

    def test_cancelado_nao_entra_no_sla_do_dashboard(self):
        from .dashboard import montar

        self.cancela()
        hoje = timezone.localdate()
        painel = montar((hoje.year, hoje.month), (hoje.year, hoje.month))
        ids = [
            linha["chamado"].pk
            for linha in painel["sla"]["encerrados"] + painel["sla"]["em_aberto"]
        ]
        self.assertNotIn(self.chamado.pk, ids)


class ContagemDeMaquinasPorClienteTests(BaseLogada):
    """A lista de clientes mostra quantas máquinas cada um tem locadas hoje."""

    def test_conta_so_as_locacoes_ativas(self):
        cliente = Cliente.objects.create(nome="FUNDAÇÃO TESTE")
        vazio = Cliente.objects.create(nome="SEM MÁQUINA")
        m1, m2, m3 = Equipamento.objects.order_by("numero_patrimonio")[:3]
        for maquina, ativa in ((m1, True), (m2, True), (m3, False)):
            Locacao.objects.create(
                equipamento=maquina, cliente=cliente, valor="0",
                data_inicio="2026-09-25", ativa=ativa,
            )
        resposta = self.client.get(reverse("cliente_lista"))
        contagem = {c.nome: c.maquinas_ativas for c in resposta.context["clientes"]}
        self.assertEqual(contagem["FUNDAÇÃO TESTE"], 2)
        self.assertEqual(contagem["SEM MÁQUINA"], 0)
        self.assertContains(resposta, "Máquinas locadas")

    def test_numero_abre_as_maquinas_do_cliente(self):
        cliente = Cliente.objects.create(nome="FUNDAÇÃO TESTE")
        outro = Cliente.objects.create(nome="PADARIA")
        m1, m2, m3 = Equipamento.objects.order_by("numero_patrimonio")[:3]
        Locacao.objects.create(equipamento=m1, cliente=cliente, valor="0",
                               data_inicio="2026-09-25", ativa=True)
        Locacao.objects.create(equipamento=m2, cliente=cliente, valor="0",
                               data_inicio="2026-01-01", ativa=False)   # devolvida
        Locacao.objects.create(equipamento=m3, cliente=outro, valor="0",
                               data_inicio="2026-09-25", ativa=True)
        link = f'{reverse("equipamento_lista")}?cliente={cliente.pk}'
        self.assertContains(self.client.get(reverse("cliente_lista")), link)
        resposta = self.client.get(reverse("equipamento_lista"), {"cliente": cliente.pk})
        self.assertEqual(list(resposta.context["equipamentos"]), [m1])
        self.assertContains(resposta, "Máquinas locadas para FUNDAÇÃO TESTE")
        # A busca dentro da tela continua presa ao cliente
        resposta = self.client.get(
            reverse("equipamento_lista"), {"cliente": cliente.pk, "q": m3.numero_patrimonio}
        )
        self.assertEqual(list(resposta.context["equipamentos"]), [])

    def test_busca_continua_funcionando(self):
        Cliente.objects.create(nome="FUNDAÇÃO TESTE")
        Cliente.objects.create(nome="PADARIA")
        resposta = self.client.get(reverse("cliente_lista"), {"q": "funda"})
        self.assertEqual([c.nome for c in resposta.context["clientes"]], ["FUNDAÇÃO TESTE"])


class ImportarMaquinasTests(BaseLogada):
    """Máquinas de um cliente em lote: cadastradas e já locadas para ele."""

    CABECALHO = "inf;produto;marca;modelo;serie;local\n"

    def setUp(self):
        super().setUp()
        self.cliente = Cliente.objects.create(nome="FUNDAÇÃO BAHIANA")
        self.pasta = tempfile.mkdtemp()

    def csv(self, *linhas):
        caminho = os.path.join(self.pasta, "maquinas.csv")
        with open(caminho, "w", encoding="utf-8") as f:
            f.write(self.CABECALHO + "\n".join(linhas) + "\n")
        return caminho

    def roda(self, caminho, *extra):
        saida = io.StringIO()
        call_command("importar_maquinas", caminho, "--cliente", str(self.cliente.pk),
                     *extra, stdout=saida)
        return saida.getvalue()

    def test_sem_confirmar_nao_grava(self):
        caminho = self.csv("2755;Impressora;PANTUM;P3010DW;CP2LV00027;Comando")
        self.assertIn("Nada foi gravado", self.roda(caminho))
        self.assertFalse(Equipamento.objects.filter(numero_patrimonio="2755").exists())

    def test_confirmar_cadastra_locada_para_o_cliente(self):
        caminho = self.csv(
            "2755;Impressora;PANTUM;P3010DW;CP2LV00027;Comando",
            "3472;Impressora;EPSON;L6270;X8G6067601;GERENTE UTI",
        )
        self.roda(caminho, "--confirmar")
        eq = Equipamento.objects.get(numero_patrimonio="2755")
        self.assertEqual((eq.marca, eq.modelo, eq.numero_serie, eq.local, eq.produto.nome),
                         ("PANTUM", "P3010DW", "CP2LV00027", "COMANDO", "Impressora"))
        self.assertEqual(eq.status, Equipamento.Status.LOCADO)
        locacao = eq.locacoes.get()
        self.assertTrue(locacao.ativa)
        self.assertEqual(locacao.cliente, self.cliente)
        self.assertEqual(locacao.valor, Decimal("0"))
        self.assertEqual(locacao.data_inicio, timezone.localdate())
        self.assertIsNone(locacao.contrato)
        self.assertEqual(
            sorted(eq.movimentacoes.values_list("tipo", flat=True)),
            [Movimentacao.Tipo.CADASTRO, Movimentacao.Tipo.LOCACAO],
        )
        self.assertEqual(self.cliente.locacoes.filter(ativa=True).count(), 2)

    def test_inf_que_ja_existe_barra_tudo(self):
        caminho = self.csv(
            "2755;Impressora;PANTUM;P3010DW;CP2LV00027;Comando",
            "1001;Impressora;PANTUM;P3010DW;OUTRA;UTI",      # 1001 vem de BaseLogada
        )
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            self.roda(caminho, "--confirmar")
        self.assertFalse(Equipamento.objects.filter(numero_patrimonio="2755").exists())

    def test_linha_sem_inf_barra_tudo(self):
        caminho = self.csv(
            "2755;Impressora;PANTUM;P3010DW;CP2LV00027;Comando",
            ";Impressora;PANTUM;P3010DW;CP2LV001HM;Enfermagem",
        )
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            self.roda(caminho, "--confirmar")
        self.assertFalse(Equipamento.objects.filter(numero_patrimonio="2755").exists())

    def test_produto_inexistente_barra_tudo(self):
        caminho = self.csv("2755;Multifuncional;PANTUM;M7310DW;X;UTI")
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            self.roda(caminho, "--confirmar")


class EdicaoEExclusaoDeClienteTests(BaseComPerfis):
    """Ficha do cliente, editar e excluir — com a transferência que resolve
    o cadastro duplicado sem perder histórico."""

    def setUp(self):
        super().setUp()
        self.duplicado = Cliente.objects.create(nome="RODOVIARIO SEM CNPJ")
        maquina = Equipamento.objects.get(numero_patrimonio="1001")
        self.loc_ativa = Locacao.objects.create(
            equipamento=maquina, cliente=self.duplicado, valor="0",
            data_inicio="2026-09-28", ativa=True,
        )
        self.loc_antiga = Locacao.objects.create(
            equipamento=self.maquina, cliente=self.duplicado, valor="0",
            data_inicio="2026-09-01", data_fim="2026-09-10", ativa=False,
        )
        self.chamado_dup = Chamado.objects.create(
            cliente=self.duplicado, equipamento=maquina, descricao="Fusor.",
            tecnico=self.tecnico, aberto_por=self.recepcao,
        )
        self.contrato_dup = Contrato.objects.create(numero="77", cliente=self.duplicado)

    def test_ficha_mostra_maquinas_e_chamados(self):
        resposta = self.client.get(reverse("cliente_detalhe", args=[self.duplicado.pk]))
        self.assertContains(resposta, "INF-1001")
        self.assertContains(resposta, self.chamado_dup.numero_os)
        self.assertContains(resposta, reverse("cliente_excluir", args=[self.duplicado.pk]))

    def test_lista_leva_para_a_ficha(self):
        resposta = self.client.get(reverse("cliente_lista"))
        self.assertContains(resposta, reverse("cliente_detalhe", args=[self.duplicado.pk]))

    def test_editar_salva(self):
        resposta = self.client.post(
            reverse("cliente_editar", args=[self.duplicado.pk]),
            {"nome": "TRANSPORTADORA NORTE", "documento": "", "telefone": "",
             "email": "", "endereco": "", "observacoes": ""},
        )
        self.assertRedirects(resposta, reverse("cliente_detalhe", args=[self.duplicado.pk]))
        self.duplicado.refresh_from_db()
        self.assertEqual(self.duplicado.nome, "TRANSPORTADORA NORTE")

    def test_sem_vinculo_exclui_direto(self):
        vazio = Cliente.objects.create(nome="ERRADO")
        resposta = self.client.post(reverse("cliente_excluir", args=[vazio.pk]))
        self.assertRedirects(resposta, reverse("cliente_lista"))
        self.assertFalse(Cliente.objects.filter(pk=vazio.pk).exists())

    def test_com_vinculo_nao_exclui_sem_destino(self):
        resposta = self.client.get(reverse("cliente_excluir", args=[self.duplicado.pk]))
        self.assertContains(resposta, "Transferir e excluir")
        self.assertContains(resposta, "1</strong> chamado(s)")
        self.client.post(reverse("cliente_excluir", args=[self.duplicado.pk]))
        self.assertTrue(Cliente.objects.filter(pk=self.duplicado.pk).exists())

    def test_transferir_passa_tudo_e_exclui(self):
        numero_os = self.chamado_dup.numero_os
        resposta = self.client.post(
            reverse("cliente_excluir", args=[self.duplicado.pk]),
            {"destino": self.cliente.pk},
        )
        self.assertRedirects(resposta, reverse("cliente_detalhe", args=[self.cliente.pk]))
        self.assertFalse(Cliente.objects.filter(pk=self.duplicado.pk).exists())
        for obj in (self.loc_ativa, self.loc_antiga, self.chamado_dup, self.contrato_dup):
            obj.refresh_from_db()
            self.assertEqual(obj.cliente_id, self.cliente.pk)
        self.assertEqual(self.chamado_dup.numero_os, numero_os)
        self.assertTrue(self.loc_ativa.ativa)
        self.assertTrue(Movimentacao.objects.filter(
            equipamento=self.loc_ativa.equipamento, descricao__contains="unificado em",
        ).exists())

    def test_nao_transfere_para_ele_mesmo(self):
        resposta = self.client.post(
            reverse("cliente_excluir", args=[self.duplicado.pk]),
            {"destino": self.duplicado.pk},
        )
        self.assertEqual(resposta.status_code, 404)
        self.assertTrue(Cliente.objects.filter(pk=self.duplicado.pk).exists())

    def test_recepcao_edita_e_exclui(self):
        self.client.force_login(self.recepcao)
        for nome in ("cliente_editar", "cliente_excluir"):
            with self.subTest(nome=nome):
                resposta = self.client.get(reverse(nome, args=[self.duplicado.pk]))
                self.assertEqual(resposta.status_code, 200)

    def test_tecnico_ve_ficha_mas_nao_edita_nem_exclui(self):
        self.client.force_login(self.tecnico)
        resposta = self.client.get(reverse("cliente_detalhe", args=[self.outro_cliente.pk]))
        self.assertEqual(resposta.status_code, 200)
        self.assertNotContains(resposta, reverse("cliente_excluir", args=[self.outro_cliente.pk]))
        # Na ficha, o técnico só vê as OS dele (a do outro cliente é do Analista)
        self.assertNotIn(self.chamado_outro, list(resposta.context["chamados"]))
        for nome in ("cliente_editar", "cliente_excluir"):
            with self.subTest(nome=nome):
                resposta = self.client.post(reverse(nome, args=[self.duplicado.pk]),
                                            {"destino": self.cliente.pk})
                self.assertEqual(resposta.status_code, 403)
        self.assertTrue(Cliente.objects.filter(pk=self.duplicado.pk).exists())


class EdicaoEExclusaoDeFornecedorTests(BaseComPerfis):
    def setUp(self):
        super().setUp()
        from .models import Fornecedor
        self.fornecedor = Fornecedor.objects.create(nome="DISTRIBUIDORA")
        self.maquina.fornecedor = self.fornecedor
        self.maquina.save(update_fields=["fornecedor"])

    def test_lista_leva_para_a_edicao(self):
        resposta = self.client.get(reverse("fornecedor_lista"))
        self.assertContains(resposta, reverse("fornecedor_editar", args=[self.fornecedor.pk]))

    def test_editar_salva(self):
        self.client.post(
            reverse("fornecedor_editar", args=[self.fornecedor.pk]),
            {"nome": "DISTRIBUIDORA SUL", "cnpj": "", "telefone": "",
             "email": "", "observacoes": ""},
        )
        self.fornecedor.refresh_from_db()
        self.assertEqual(self.fornecedor.nome, "DISTRIBUIDORA SUL")

    def test_excluir_deixa_a_maquina_sem_fornecedor(self):
        resposta = self.client.get(reverse("fornecedor_excluir", args=[self.fornecedor.pk]))
        self.assertContains(resposta, "1 máquina(s)")
        self.client.post(reverse("fornecedor_excluir", args=[self.fornecedor.pk]))
        self.maquina.refresh_from_db()
        self.assertIsNone(self.maquina.fornecedor)

    def test_tecnico_nao_edita(self):
        self.client.force_login(self.tecnico)
        for nome in ("fornecedor_editar", "fornecedor_excluir"):
            with self.subTest(nome=nome):
                resposta = self.client.post(reverse(nome, args=[self.fornecedor.pk]))
                self.assertEqual(resposta.status_code, 403)


class EdicaoDoChamadoTests(BaseComPerfis):
    def dados(self, **troca):
        dados = {
            "cliente": self.chamado.cliente_id, "equipamento": self.chamado.equipamento_id,
            "prioridade": self.chamado.prioridade,
            "descricao": self.chamado.descricao, "tecnico": self.chamado.tecnico_id,
            "solicitante": "",
        }
        dados.update(troca)
        return dados

    def test_recepcao_troca_cliente_e_maquina_juntos_e_a_os_nao_muda(self):
        self.client.force_login(self.recepcao)
        resposta = self.client.post(
            reverse("chamado_editar", args=[self.chamado.pk]),
            self.dados(cliente=self.outro_cliente.pk, equipamento=self.maquina_outro.pk),
        )
        self.assertRedirects(resposta, reverse("chamado_detalhe", args=[self.chamado.pk]))
        self.chamado.refresh_from_db()
        self.assertEqual(self.chamado.cliente, self.outro_cliente)
        self.assertEqual(self.chamado.equipamento, self.maquina_outro)

    def test_recepcao_corrige_so_a_maquina_errada(self):
        # A máquina 1001 (sem produto de impressora) não tem locação — vamos
        # dar uma locação ativa dela para o mesmo cliente do chamado, para
        # simular "o operador escolheu a máquina errada na abertura".
        maquina_certa = Equipamento.objects.get(numero_patrimonio="1001")
        Locacao.objects.create(
            equipamento=maquina_certa, cliente=self.cliente, valor="250.00",
            data_inicio="2026-08-05", ativa=True,
        )
        self.client.force_login(self.recepcao)
        resposta = self.client.post(
            reverse("chamado_editar", args=[self.chamado.pk]),
            self.dados(equipamento=maquina_certa.pk),
        )
        self.assertRedirects(resposta, reverse("chamado_detalhe", args=[self.chamado.pk]))
        self.chamado.refresh_from_db()
        self.assertEqual(self.chamado.equipamento, maquina_certa)
        self.assertEqual(self.chamado.cliente, self.cliente)

    def test_maquina_sem_locacao_para_o_cliente_e_rejeitada(self):
        self.client.force_login(self.recepcao)
        resposta = self.client.post(
            reverse("chamado_editar", args=[self.chamado.pk]),
            self.dados(equipamento=self.maquina_outro.pk),
        )
        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, "não está locada")
        self.chamado.refresh_from_db()
        self.assertEqual(self.chamado.equipamento, self.maquina)

    def test_editar_outros_campos_nao_exige_recorrigir_maquina_antiga(self):
        # Locação da máquina do chamado termina depois da abertura — mas
        # continua dando para editar os outros campos sem precisar trocar a
        # máquina, porque cliente e equipamento não mudaram.
        self.maquina.locacoes.update(ativa=False)
        self.client.force_login(self.recepcao)
        resposta = self.client.post(
            reverse("chamado_editar", args=[self.chamado.pk]),
            self.dados(descricao="Não liga nem com outro cabo."),
        )
        self.assertRedirects(resposta, reverse("chamado_detalhe", args=[self.chamado.pk]))
        self.chamado.refresh_from_db()
        self.assertEqual(self.chamado.descricao, "Não liga nem com outro cabo.")

    def test_botao_editar_na_os(self):
        self.client.force_login(self.recepcao)
        resposta = self.client.get(reverse("chamado_detalhe", args=[self.chamado.pk]))
        self.assertContains(resposta, reverse("chamado_editar", args=[self.chamado.pk]))

    def test_tecnico_nao_edita(self):
        self.client.force_login(self.tecnico)
        resposta = self.client.get(reverse("chamado_detalhe", args=[self.chamado.pk]))
        self.assertNotContains(resposta, reverse("chamado_editar", args=[self.chamado.pk]))
        resposta = self.client.post(
            reverse("chamado_editar", args=[self.chamado.pk]),
            self.dados(cliente=self.outro_cliente.pk),
        )
        self.assertEqual(resposta.status_code, 403)
        self.chamado.refresh_from_db()
        self.assertEqual(self.chamado.cliente, self.cliente)

    def test_tecnico_desativado_continua_na_lista(self):
        self.tecnico.is_active = False
        self.tecnico.save()
        resposta = self.client.post(
            reverse("chamado_editar", args=[self.chamado.pk]),
            self.dados(descricao="Não liga nem com outro cabo."),
        )
        self.assertEqual(resposta.status_code, 302)


class AvisoPorEmailAoTecnicoTests(BaseComPerfis):
    """E-mail ao técnico na abertura do chamado e sempre que ele é trocado.

    Sem EMAIL_HOST_USER configurado (o padrão nos testes), o aviso é só
    pulado — por isso cada teste que espera e-mail liga a conta via
    override_settings.
    """

    def setUp(self):
        super().setUp()
        self.tecnico.email = "tecnico@example.com"
        self.tecnico.save()
        self.client.force_login(self.recepcao)

    def dados_abertura(self, **troca):
        dados = {
            "cliente": self.cliente.pk, "equipamento": self.maquina.pk,
            "prioridade": Chamado.Prioridade.NORMAL, "descricao": "Tela azul.",
            "tecnico": self.tecnico.pk, "solicitante": "",
        }
        dados.update(troca)
        return dados

    def dados_edicao(self, **troca):
        dados = {
            "cliente": self.chamado.cliente_id, "equipamento": self.chamado.equipamento_id,
            "prioridade": self.chamado.prioridade, "descricao": self.chamado.descricao,
            "tecnico": self.chamado.tecnico_id, "solicitante": "",
        }
        dados.update(troca)
        return dados

    @override_settings(EMAIL_HOST_USER="recepcao@example.com",
                        DEFAULT_FROM_EMAIL="recepcao@example.com")
    def test_abrir_chamado_avisa_o_tecnico(self):
        resposta = self.client.post(reverse("chamado_novo"), self.dados_abertura())
        self.assertEqual(resposta.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.tecnico.email, mail.outbox[0].to)

    @override_settings(EMAIL_HOST_USER="recepcao@example.com",
                        DEFAULT_FROM_EMAIL="recepcao@example.com")
    def test_trocar_o_tecnico_na_edicao_avisa_o_novo(self):
        from django.contrib.auth.models import Group
        novo_tecnico = get_user_model().objects.create_user(
            "tecnico2", password="x", email="tecnico2@example.com"
        )
        novo_tecnico.groups.add(Group.objects.get(name="Técnico"))
        resposta = self.client.post(
            reverse("chamado_editar", args=[self.chamado.pk]),
            self.dados_edicao(tecnico=novo_tecnico.pk),
        )
        self.assertEqual(resposta.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(novo_tecnico.email, mail.outbox[0].to)

    @override_settings(EMAIL_HOST_USER="recepcao@example.com",
                        DEFAULT_FROM_EMAIL="recepcao@example.com")
    def test_editar_sem_trocar_o_tecnico_nao_avisa(self):
        resposta = self.client.post(
            reverse("chamado_editar", args=[self.chamado.pk]),
            self.dados_edicao(descricao="Atualizado."),
        )
        self.assertEqual(resposta.status_code, 302)
        self.assertEqual(len(mail.outbox), 0)

    def test_sem_conta_de_email_configurada_nao_trava_o_salvamento(self):
        resposta = self.client.post(reverse("chamado_novo"), self.dados_abertura())
        self.assertEqual(resposta.status_code, 302)
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(EMAIL_HOST_USER="recepcao@example.com",
                        DEFAULT_FROM_EMAIL="recepcao@example.com")
    def test_tecnico_sem_email_nao_trava_o_salvamento(self):
        self.tecnico.email = ""
        self.tecnico.save()
        resposta = self.client.post(reverse("chamado_novo"), self.dados_abertura())
        self.assertEqual(resposta.status_code, 302)
        self.assertEqual(len(mail.outbox), 0)


class AvisoDeClienteParecidoTests(BaseLogada):
    """Cliente parecido com um que já existe: avisa e pede confirmação,
    mas não barra (GUIMA e GUIMA MOTOS são cadastros legítimos)."""

    def setUp(self):
        super().setUp()
        self.guima = Cliente.objects.create(nome="GUIMA", documento="98.765.432/0001-10")

    def dados(self, **troca):
        dados = {"nome": "", "documento": "", "telefone": "", "email": "",
                 "endereco": "", "observacoes": ""}
        dados.update(troca)
        return dados

    def test_nome_parecido_para_e_mostra_o_existente(self):
        resposta = self.client.post(reverse("cliente_novo"), self.dados(nome="Guima Motos"))
        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, "Já existe cliente parecido", count=1)
        self.assertNotContains(resposta, "alert-danger")
        self.assertContains(resposta, reverse("cliente_detalhe", args=[self.guima.pk]))
        self.assertFalse(Cliente.objects.filter(nome="Guima Motos").exists())

    def test_confirmando_salva(self):
        resposta = self.client.post(
            reverse("cliente_novo"),
            self.dados(nome="GUIMA MOTOS", documento="98765432000110", confirmar_parecido="on"),
        )
        self.assertRedirects(resposta, reverse("cliente_lista"))
        self.assertEqual(Cliente.objects.filter(documento="98.765.432/0001-10").count(), 2)

    def test_mesmo_cnpj_com_nome_diferente_tambem_avisa(self):
        resposta = self.client.post(
            reverse("cliente_novo"), self.dados(nome="OFICINA CENTRO", documento="98765432000110"),
        )
        self.assertContains(resposta, "mesmo CPF/CNPJ")
        self.assertFalse(Cliente.objects.filter(nome="OFICINA CENTRO").exists())

    def test_acento_e_nome_maior_contam(self):
        Cliente.objects.create(nome="RENASCENÇA")
        resposta = self.client.post(
            reverse("cliente_novo"), self.dados(nome="Hospital Renascenca"),
        )
        self.assertContains(resposta, "nome parecido")

    def test_pedaco_de_palavra_nao_conta(self):
        Cliente.objects.create(nome="ANA")
        resposta = self.client.post(reverse("cliente_novo"), self.dados(nome="SANTANA"))
        self.assertRedirects(resposta, reverse("cliente_lista"))

    def test_sem_parecido_salva_sem_perguntar(self):
        resposta = self.client.post(reverse("cliente_novo"), self.dados(nome="PADARIA"))
        self.assertRedirects(resposta, reverse("cliente_lista"))
        self.assertNotContains(self.client.get(reverse("cliente_novo")), "Salvar assim mesmo")

    def test_editar_telefone_nao_pergunta_de_novo(self):
        motos = Cliente.objects.create(nome="GUIMA MOTOS", documento="98.765.432/0001-10")
        resposta = self.client.post(
            reverse("cliente_editar", args=[motos.pk]),
            self.dados(nome="GUIMA MOTOS", documento="98.765.432/0001-10",
                       telefone="(34) 99999-0000"),
        )
        self.assertRedirects(resposta, reverse("cliente_detalhe", args=[motos.pk]))

    def test_editar_nao_se_compara_com_ele_mesmo(self):
        resposta = self.client.post(
            reverse("cliente_editar", args=[self.guima.pk]),
            self.dados(nome="GUIMA LTDA", documento="98.765.432/0001-10"),
        )
        self.assertRedirects(resposta, reverse("cliente_detalhe", args=[self.guima.pk]))


class PlanilhasTests(BaseComPerfis):
    """Planilhas em Excel: máquinas locadas por cliente e estoque."""

    def linhas(self, resposta):
        from openpyxl import load_workbook
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("attachment;", resposta["Content-Disposition"])
        folha = load_workbook(io.BytesIO(resposta.content)).active
        return [list(l) for l in folha.iter_rows(values_only=True)]

    def test_maquinas_locadas_uma_linha_por_maquina(self):
        contrato = Contrato.objects.create(numero="55", cliente=self.cliente)
        Locacao.objects.filter(equipamento=self.maquina).update(contrato=contrato)
        linhas = self.linhas(self.client.get(reverse("planilha_maquinas_locadas")))
        self.assertEqual(linhas[0][0], "Cliente")
        self.assertEqual(linhas[0][-1], "Contrato")
        dados = {l[2]: l for l in linhas[1:]}
        self.assertEqual(set(dados), {"INF-1002", "INF-1003"})
        self.assertEqual(dados["INF-1002"][0], "RODOVIÁRIO")
        self.assertEqual(dados["INF-1002"][linhas[0].index("Valor da locação")], 250)  # número, não texto
        self.assertEqual(dados["INF-1002"][-1], contrato.identificacao)

    def test_so_de_um_cliente(self):
        linhas = self.linhas(self.client.get(
            reverse("planilha_maquinas_locadas"), {"cliente": self.outro_cliente.pk}
        ))
        self.assertEqual([l[2] for l in linhas[1:]], ["INF-1003"])

    def test_devolvida_nao_entra(self):
        Locacao.objects.filter(equipamento=self.maquina).update(ativa=False)
        linhas = self.linhas(self.client.get(reverse("planilha_maquinas_locadas")))
        self.assertEqual([l[2] for l in linhas[1:]], ["INF-1003"])

    def test_sem_acesso_a_contratos_nao_ve_a_coluna(self):
        self.client.force_login(self.tecnico)
        linhas = self.linhas(self.client.get(reverse("planilha_maquinas_locadas")))
        self.assertNotIn("Contrato", linhas[0])

    def test_botoes_nas_telas(self):
        # Na lista: um ⬇ por cliente com máquina locada, nenhum geral no topo
        vazio = Cliente.objects.create(nome="SEM MÁQUINA")
        lista = self.client.get(reverse("cliente_lista"))
        url = reverse("planilha_maquinas_locadas")
        self.assertContains(lista, f"{url}?cliente={self.cliente.pk}")
        self.assertContains(lista, f"{url}?cliente={self.outro_cliente.pk}")
        self.assertNotContains(lista, f"{url}?cliente={vazio.pk}")
        self.assertNotContains(lista, f'href="{url}"')
        self.assertContains(
            self.client.get(reverse("cliente_detalhe", args=[self.cliente.pk])),
            f'{reverse("planilha_maquinas_locadas")}?cliente={self.cliente.pk}',
        )

    def test_precisa_estar_logado(self):
        self.client.logout()
        resposta = self.client.get(reverse("planilha_equipamentos"), {"status": "LOCADO"})
        self.assertEqual(resposta.status_code, 302)
        self.assertIn(reverse("login"), resposta["Location"])


class ExcelDaListaDeEquipamentosTests(BaseComPerfis):
    """O "Baixar Excel" da lista de equipamentos segue o filtro da tela."""

    def setUp(self):
        super().setUp()
        # As locadas de BaseComChamado ficam com status Locado, como no sistema
        Equipamento.objects.filter(numero_patrimonio__in=["1002", "1003"]).update(
            status=Equipamento.Status.LOCADO
        )
        Equipamento.objects.create(marca="EPSON", modelo="L3250", numero_patrimonio="1004",
                                   status=Equipamento.Status.BAIXADO)

    def baixa(self, **filtros):
        return self.client.get(reverse("planilha_equipamentos"), filtros)

    def linhas(self, resposta):
        from openpyxl import load_workbook
        self.assertEqual(resposta.status_code, 200)
        folha = load_workbook(io.BytesIO(resposta.content)).active
        return [list(l) for l in folha.iter_rows(values_only=True)]

    def test_botao_so_aparece_com_situacao_escolhida(self):
        url = reverse("equipamento_lista")
        self.assertNotContains(self.client.get(url, {"produto": "todos"}), "Baixar Excel")
        resposta = self.client.get(url, {"produto": "todos", "status": "DISPONIVEL"})
        self.assertContains(resposta, "Baixar Excel")
        self.assertContains(resposta, f'{reverse("planilha_equipamentos")}?produto=todos&amp;status=DISPONIVEL')

    def test_cada_situacao_baixa_so_as_suas(self):
        casos = {"DISPONIVEL": ["INF-1001"], "LOCADO": ["INF-1002", "INF-1003"],
                 "BAIXADO": ["INF-1004"]}
        for status, esperado in casos.items():
            with self.subTest(status=status):
                linhas = self.linhas(self.baixa(produto="todos", status=status))
                self.assertEqual(sorted(l[0] for l in linhas[1:]), esperado)

    def test_locadas_trazem_cliente_e_contrato(self):
        contrato = Contrato.objects.create(numero="55", cliente=self.cliente)
        Locacao.objects.filter(equipamento=self.maquina).update(contrato=contrato)
        linhas = self.linhas(self.baixa(produto="todos", status="LOCADO"))
        cab = linhas[0]
        linha = next(l for l in linhas[1:] if l[0] == "INF-1002")
        self.assertEqual(linha[cab.index("Cliente")], "RODOVIÁRIO")
        self.assertEqual(linha[cab.index("Contrato")], contrato.identificacao)
        self.assertEqual(linha[cab.index("Valor da locação")], 250)

    def test_outras_situacoes_sem_colunas_de_locacao(self):
        cab = self.linhas(self.baixa(produto="todos", status="DISPONIVEL"))[0]
        self.assertNotIn("Cliente", cab)
        self.assertIn("Marca", cab)
        self.assertIn("Nº de série", cab)

    def test_tecnico_nao_ve_contrato(self):
        self.client.force_login(self.tecnico)
        cab = self.linhas(self.baixa(produto="todos", status="LOCADO"))[0]
        self.assertIn("Cliente", cab)
        self.assertNotIn("Contrato", cab)

    def test_respeita_busca_e_produto(self):
        linhas = self.linhas(self.baixa(produto=self.impressora.pk, status="LOCADO", q="samsung"))
        self.assertEqual([l[0] for l in linhas[1:]], ["INF-1003"])

    def test_botao_aparece_so_com_produto_escolhido_mesmo_sem_situacao(self):
        url = reverse("equipamento_lista")
        resposta = self.client.get(url, {"produto": self.impressora.pk})
        self.assertContains(resposta, "Baixar Excel")
        self.assertContains(
            resposta,
            f'{reverse("planilha_equipamentos")}?produto={self.impressora.pk}',
        )

    def test_produto_escolhido_sem_situacao_baixa_todas_as_situacoes(self):
        """Pedido: ter em Excel todas as impressoras já cadastradas."""
        Equipamento.objects.create(
            produto=self.impressora, marca="BROTHER", modelo="DCP-L2540",
            numero_patrimonio="1005", status=Equipamento.Status.DISPONIVEL,
        )
        linhas = self.linhas(self.baixa(produto=self.impressora.pk))
        self.assertEqual(
            sorted(l[0] for l in linhas[1:]), ["INF-1002", "INF-1003", "INF-1005"]
        )
        cab = linhas[0]
        self.assertIn("Status", cab)
        self.assertIn("Cliente", cab)  # com_locacao: mistura status, inclui locação

    def test_produto_sem_maquina_cadastrada_nao_baixa(self):
        scanner = Produto.objects.get(nome="Scanner")
        resposta = self.baixa(produto=scanner.pk)
        self.assertEqual(resposta.status_code, 302)

    def test_sem_situacao_e_sem_produto_especifico_nao_baixa(self):
        resposta = self.baixa(produto="todos")
        self.assertEqual(resposta.status_code, 302)

    def test_vazio_avisa_e_nao_gera_arquivo(self):
        resposta = self.baixa(produto="todos", status="MANUTENCAO")
        self.assertEqual(resposta.status_code, 302)
        self.assertNotIn("Content-Disposition", resposta)
        resposta = self.client.get(resposta["Location"])
        self.assertContains(resposta, "Nenhum arquivo foi gerado")

    def test_sem_situacao_nao_baixa(self):
        resposta = self.baixa(produto="todos")
        self.assertEqual(resposta.status_code, 302)
        self.assertNotIn("Content-Disposition", resposta)

    def test_ficha_tecnica_so_quando_existe(self):
        cab = self.linhas(self.baixa(produto="todos", status="BAIXADO"))[0]
        self.assertNotIn("Processador", cab)
        Equipamento.objects.filter(numero_patrimonio="1004").update(processador="i5")
        cab = self.linhas(self.baixa(produto="todos", status="BAIXADO"))[0]
        self.assertIn("Processador", cab)


class TemaNatalTests(TestCase):
    """O tema de Natal liga sozinho de 1º/dez a 6/jan e pode ser forçado."""

    def test_automatico_so_vale_na_epoca_do_natal(self):
        from datetime import date

        from django.test import override_settings

        from .context_processors import tema_natal_ligado

        with override_settings(TEMA_NATAL="auto"):
            self.assertTrue(tema_natal_ligado(date(2026, 12, 1)))
            self.assertTrue(tema_natal_ligado(date(2027, 1, 6)))
            self.assertFalse(tema_natal_ligado(date(2027, 1, 7)))
            self.assertFalse(tema_natal_ligado(date(2026, 11, 30)))

    def test_forcar_liga_e_desliga(self):
        from datetime import date

        from django.test import override_settings

        from .context_processors import tema_natal_ligado

        with override_settings(TEMA_NATAL="sim"):
            self.assertTrue(tema_natal_ligado(date(2026, 7, 1)))
        with override_settings(TEMA_NATAL="nao"):
            self.assertFalse(tema_natal_ligado(date(2026, 12, 25)))

    def test_login_mostra_chapeu_e_neve_so_com_o_tema_ligado(self):
        from django.test import override_settings

        with override_settings(TEMA_NATAL="sim"):
            ligado = self.client.get(reverse("login"))
        with override_settings(TEMA_NATAL="nao"):
            desligado = self.client.get(reverse("login"))
        self.assertContains(ligado, "chapeu-natal")
        self.assertContains(ligado, 'id="neve"')
        # Na tela de login a neve cai sempre; dentro do sistema, só no começo
        self.assertContains(ligado, 'data-modo="continua"')
        self.assertNotContains(desligado, "chapeu-natal")
        self.assertNotContains(desligado, 'id="neve"')

    def test_dentro_do_sistema_a_neve_so_cai_no_inicio(self):
        from django.test import override_settings

        self.client.force_login(
            get_user_model().objects.create_user("natal", password="x")
        )
        with override_settings(TEMA_NATAL="sim"):
            resposta = self.client.get(reverse("equipamento_lista"))
        self.assertContains(resposta, 'data-modo="inicial"')


class RotulosDoPainelTests(BaseLogada):
    """O cartão do painel da área técnica usa "Solicitou atendimento" e
    "Operador" (antes: "Pediu" e "Abriu")."""

    def test_cartao_mostra_os_novos_rotulos(self):
        cliente = Cliente.objects.create(nome="TESTE Padaria")
        Chamado.objects.create(
            cliente=cliente, equipamento=Equipamento.objects.get(numero_patrimonio="1001"),
            descricao="Não liga.", tecnico=self.user,
            aberto_por=self.user, solicitante="Maria",
        )
        resposta = self.client.get(reverse("chamado_painel"))
        self.assertContains(resposta, "Solicitou atendimento: Maria")
        self.assertContains(resposta, f"Operador: {self.user.get_username()}")
        self.assertNotContains(resposta, "Pediu:")
        self.assertNotContains(resposta, "Abriu:")


class ContratoSemNumeroTests(BaseLogada):
    """O número do contrato saiu das telas: ele é identificado por cliente + data."""

    def setUp(self):
        super().setUp()
        self.cliente = Cliente.objects.create(nome="PADARIA SILVA")
        self.contrato = Contrato.objects.create(
            numero="XYZ-987", cliente=self.cliente, data_contrato=date(2025, 3, 12),
        )

    def test_identificacao_e_cliente_mais_data(self):
        self.assertEqual(self.contrato.identificacao, "PADARIA SILVA, 12/03/2025")
        self.assertEqual(str(self.contrato), "Contrato — PADARIA SILVA, 12/03/2025")

    def test_sem_cliente_avisa_no_lugar_do_nome(self):
        contrato = Contrato.objects.create(data_contrato=date(2025, 3, 12))
        self.assertEqual(contrato.identificacao, "Sem cliente, 12/03/2025")

    def test_anexar_contrato_nao_pede_numero(self):
        resposta = self.client.post(
            reverse("contrato_novo"),
            {"titulo": "", "cliente": self.cliente.pk,
             "data_contrato": "2026-08-01", "valor": "", "observacoes": ""},
        )
        self.assertEqual(resposta.status_code, 302)
        self.assertTrue(
            Contrato.objects.filter(cliente=self.cliente, numero="",
                                    data_contrato="2026-08-01").exists()
        )

    def test_editar_guarda_o_numero_antigo_no_banco(self):
        self.client.post(
            reverse("contrato_editar", args=[self.contrato.pk]),
            {"titulo": "Novo título", "cliente": self.cliente.pk,
             "data_contrato": "2025-03-12", "valor": "", "observacoes": ""},
        )
        self.contrato.refresh_from_db()
        self.assertEqual(self.contrato.titulo, "Novo título")
        self.assertEqual(self.contrato.numero, "XYZ-987")

    def test_numero_nao_aparece_na_lista_nem_na_ficha(self):
        for url in (reverse("contrato_lista"),
                    reverse("contrato_detalhe", args=[self.contrato.pk])):
            html = self.client.get(url).content.decode()
            self.assertNotIn("XYZ-987", html)
            self.assertIn("PADARIA SILVA", html)


class PlanilhaSemFormulaTests(BaseLogada):
    """Texto digitado com "=" no começo sai como texto, nunca como fórmula."""

    TEXTO = '=HYPERLINK("http://exemplo.invalido","clique")'

    def setUp(self):
        super().setUp()
        cliente = Cliente.objects.create(nome=self.TEXTO)
        self.maquina = Equipamento.objects.get(numero_patrimonio="1001")
        self.maquina.local = self.TEXTO
        self.maquina.status = Equipamento.Status.LOCADO
        self.maquina.save()
        Locacao.objects.create(
            equipamento=self.maquina, cliente=cliente, valor=Decimal("10"),
            data_inicio=date.today(), ativa=True,
        )

    def _celulas(self, resposta):
        from openpyxl import load_workbook

        folha = load_workbook(io.BytesIO(resposta.content)).active
        return [c for linha in folha.iter_rows(min_row=2) for c in linha]

    def _confere(self, resposta):
        celulas = [c for c in self._celulas(resposta) if c.value == self.TEXTO]
        self.assertTrue(celulas)
        for celula in celulas:
            self.assertEqual(celula.data_type, "s")

    def test_maquinas_locadas(self):
        self._confere(self.client.get(reverse("planilha_maquinas_locadas")))

    def test_lista_de_equipamentos(self):
        self._confere(self.client.get(
            reverse("planilha_equipamentos"), {"status": Equipamento.Status.LOCADO}
        ))

    def test_numero_e_data_continuam_numero_e_data(self):
        resposta = self.client.get(reverse("planilha_maquinas_locadas"))
        valores = [c.value for c in self._celulas(resposta)]
        self.assertIn(10, valores)  # valor da locação segue sendo número
        self.assertTrue(any(hasattr(v, "year") for v in valores))  # e a data, data


class LimiteDeTentativasDeLoginTests(TestCase):
    SENHA = "senha-certa-123"

    def setUp(self):
        self.usuario = get_user_model().objects.create_user(
            "recepcao", password=self.SENHA
        )

    def _entra(self, senha, usuario="recepcao", url=None, ip="10.0.0.1"):
        return self.client.post(
            url or reverse("login"),
            {"username": usuario, "password": senha},
            REMOTE_ADDR=ip,
        )

    def _erra(self, vezes, **kwargs):
        for _ in range(vezes):
            self._entra("errada", **kwargs)

    def test_quatro_erros_ainda_deixam_entrar(self):
        self._erra(4)
        self.assertRedirects(
            self._entra(self.SENHA), reverse("equipamento_lista"),
            fetch_redirect_response=False,
        )

    def test_cinco_erros_bloqueiam_ate_a_senha_certa(self):
        self._erra(5)
        resposta = self._entra(self.SENHA)
        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, "Muitas tentativas")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_erro_comum_mostra_a_mensagem_de_sempre(self):
        resposta = self._entra("errada")
        self.assertContains(resposta, "Usuário ou senha inválidos.")
        self.assertNotContains(resposta, "Muitas tentativas")

    def test_bloqueio_acaba_depois_de_15_minutos(self):
        self._erra(5)
        depois = timezone.now() + timedelta(minutes=16)
        with mock.patch("django.utils.timezone.now", return_value=depois):
            resposta = self._entra(self.SENHA)
        self.assertEqual(resposta.status_code, 302)

    def test_acertar_a_senha_zera_os_erros(self):
        from .models import TentativaDeLogin

        self._erra(4)
        self._entra(self.SENHA)
        self.assertFalse(TentativaDeLogin.objects.exists())

    def test_maiusculas_contam_como_o_mesmo_usuario(self):
        self._erra(3)
        self._erra(2, usuario="RECEPCAO")
        self.assertContains(self._entra(self.SENHA), "Muitas tentativas")

    def test_outro_ip_nao_fica_trancado(self):
        self._erra(5, ip="203.0.113.9")
        resposta = self._entra(self.SENHA, ip="10.0.0.1")
        self.assertEqual(resposta.status_code, 302)

    def test_ip_do_proxy_do_pythonanywhere(self):
        for _ in range(5):
            self.client.post(
                reverse("login"), {"username": "recepcao", "password": "x"},
                REMOTE_ADDR="10.0.0.1", HTTP_X_REAL_IP="203.0.113.9",
            )
        # Mesmo proxy, outra pessoa: entra normalmente
        resposta = self.client.post(
            reverse("login"), {"username": "recepcao", "password": self.SENHA},
            REMOTE_ADDR="10.0.0.1", HTTP_X_REAL_IP="198.51.100.7",
        )
        self.assertEqual(resposta.status_code, 302)

    def test_login_do_admin_tambem_tem_limite(self):
        get_user_model().objects.create_superuser(
            settings.USUARIO_ANALISTA, "a@exemplo.com", self.SENHA
        )
        url = reverse("admin:login")
        self._erra(5, usuario=settings.USUARIO_ANALISTA, url=url)
        resposta = self._entra(self.SENHA, usuario=settings.USUARIO_ANALISTA, url=url)
        self.assertContains(resposta, "Muitas tentativas")
        self.assertNotIn("_auth_user_id", self.client.session)

    def _erra_de_ips_diferentes(self, vezes, usuario="recepcao"):
        for i in range(vezes):
            self._entra("errada", usuario=usuario, ip=f"203.0.113.{i}")

    def test_dezenove_erros_de_ips_diferentes_ainda_deixam_entrar(self):
        # Cada IP sozinho erra só uma vez — a trava por IP nunca bateria.
        self._erra_de_ips_diferentes(19)
        resposta = self._entra(self.SENHA, ip="198.51.100.1")
        self.assertEqual(resposta.status_code, 302)

    def test_vinte_erros_de_ips_diferentes_bloqueiam_mesmo_de_um_ip_novo(self):
        self._erra_de_ips_diferentes(20)
        resposta = self._entra(self.SENHA, ip="198.51.100.1")
        self.assertContains(resposta, "Muitas tentativas")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_bloqueio_global_acaba_depois_de_1_hora(self):
        self._erra_de_ips_diferentes(20)
        depois = timezone.now() + timedelta(minutes=61)
        with mock.patch("django.utils.timezone.now", return_value=depois):
            resposta = self._entra(self.SENHA, ip="198.51.100.1")
        self.assertEqual(resposta.status_code, 302)


class BuscaPorClienteELocalTests(BaseLogada):
    """A busca da lista de equipamentos olha o local físico E o cliente /
    contrato da locação ativa, sem diferença de acento ou maiúsculas."""

    def setUp(self):
        super().setUp()
        self.hospital = Cliente.objects.create(nome="Hospital Renascença")
        self.outro = Cliente.objects.create(nome="PADARIA")
        self.contrato = Contrato.objects.create(
            numero="77", titulo="Impressão", cliente=self.hospital,
            data_contrato="2026-08-01",
        )
        self.locada, self.no_local, self.as_duas = (
            Equipamento.objects.order_by("numero_patrimonio")
        )
        # Locada para o hospital, mas guardada em outro lugar
        Locacao.objects.create(
            equipamento=self.locada, cliente=self.hospital, contrato=self.contrato,
            valor="0", data_inicio="2026-09-25", ativa=True,
        )
        # Fisicamente no hospital, locada para outro cliente
        self.no_local.local = "HOSPITAL RENASCENÇA - 2º andar"
        self.no_local.save()
        Locacao.objects.create(
            equipamento=self.no_local, cliente=self.outro,
            valor="0", data_inicio="2026-09-25", ativa=True,
        )
        # Locada para o hospital E no hospital: não pode aparecer duas vezes
        self.as_duas.local = "Renascença"
        self.as_duas.save()
        Locacao.objects.create(
            equipamento=self.as_duas, cliente=self.hospital,
            valor="0", data_inicio="2026-09-25", ativa=True,
        )

    def _busca(self, **params):
        resposta = self.client.get(reverse("equipamento_lista"), params)
        return list(resposta.context["equipamentos"])

    def test_traz_cliente_ou_local_sem_duplicar(self):
        achados = self._busca(q="Renascença")
        self.assertCountEqual(achados, [self.locada, self.no_local, self.as_duas])
        self.assertEqual(len(achados), 3)

    def test_ignora_acento_e_maiusculas(self):
        for termo in ("renascenca", "RENASCENÇA", "rEnAsCeN"):
            with self.subTest(termo=termo):
                self.assertEqual(len(self._busca(q=termo)), 3)

    def test_busca_pelo_contrato_da_locacao(self):
        self.assertEqual(self._busca(q="impressao"), [self.locada])

    def test_locacao_encerrada_nao_conta(self):
        Locacao.objects.filter(equipamento=self.locada).update(ativa=False)
        achados = self._busca(q="Renascença")
        self.assertCountEqual(achados, [self.no_local, self.as_duas])

    def test_busca_respeita_status_e_produto(self):
        self.assertEqual(
            self._busca(q="Renascença", produto=self.impressora.pk),
            sorted([self.no_local, self.as_duas], key=lambda e: e.marca),
        )


class EquipamentoEmMaiusculasTests(BaseLogada):
    """Os textos do equipamento são gravados em maiúsculas."""

    def setUp(self):
        super().setUp()
        self.maquina = Equipamento.objects.get(numero_patrimonio="1001")

    def dados(self, **extra):
        dados = {
            "produto": self.desktop.pk, "marca": "dell", "modelo": "optiplex",
            "numero_serie": "ab1c", "numero_patrimonio": "a10",
            "processador": "intel i5", "memoria_ram": "8 gb",
            "armazenamento": "ssd 256 gb", "valor_compra": "",
            "data_aquisicao": "", "fornecedor": "", "local": "fundação",
            "setor": "recepção", "status": "DISPONIVEL",
            "observacoes": "não liga",
        }
        dados.update(extra)
        return dados

    def confere(self, eq):
        for campo in Equipamento.CAMPOS_MAIUSCULOS:
            self.assertEqual(getattr(eq, campo), self.dados()[campo].upper(), campo)

    def test_cadastro(self):
        self.client.post(reverse("equipamento_novo"), self.dados())
        eq = Equipamento.objects.get(numero_patrimonio="A10")
        self.confere(eq)
        self.assertEqual(eq.produto.nome, "Desktop")

    def test_edicao(self):
        self.client.post(reverse("equipamento_editar", args=[self.maquina.pk]),
                         self.dados())
        self.maquina.refresh_from_db()
        self.confere(self.maquina)

    def test_admin(self):
        url = reverse("admin:inventario_equipamento_add")
        self.assertContains(self.client.get(url), "maiusculas.js")
        dados = self.dados()
        for prefixo in ("manutencoes", "locacoes", "movimentacoes"):
            dados[f"{prefixo}-TOTAL_FORMS"] = "0"
            dados[f"{prefixo}-INITIAL_FORMS"] = "0"
        self.client.post(url, dados)
        self.confere(Equipamento.objects.get(numero_patrimonio="A10"))

    def test_tela_marca_os_campos_e_carrega_o_script(self):
        resposta = self.client.get(reverse("equipamento_novo"))
        self.assertContains(resposta, "maiusculas.js")
        self.assertContains(resposta, "data-maiusculas",
                            count=len(Equipamento.CAMPOS_MAIUSCULOS))
        # No celular, o teclado já nasce em maiúsculas nesses campos.
        self.assertContains(resposta, 'autocapitalize="characters"',
                            count=len(Equipamento.CAMPOS_MAIUSCULOS))

    def test_so_trocar_a_caixa_nao_vira_mudanca_de_lugar(self):
        Equipamento.objects.filter(pk=self.maquina.pk).update(
            local="Fundação", setor="Recepção")
        self.client.post(reverse("equipamento_editar", args=[self.maquina.pk]),
                         self.dados())
        self.maquina.refresh_from_db()
        self.assertEqual(self.maquina.local, "FUNDAÇÃO")
        self.assertFalse(self.maquina.movimentacoes.filter(
            tipo=Movimentacao.Tipo.LOCAL).exists())

    def test_inf_antigo_em_minusculas_nao_se_repete(self):
        Equipamento.objects.filter(pk=self.maquina.pk).update(numero_patrimonio="a10")
        resposta = self.client.post(reverse("equipamento_novo"), self.dados())
        self.assertContains(resposta, "já existe")
        self.assertFalse(Equipamento.objects.filter(numero_patrimonio="A10").exists())
        # A própria máquina antiga continua editável
        self.client.post(reverse("equipamento_editar", args=[self.maquina.pk]),
                         self.dados())
        self.maquina.refresh_from_db()
        self.assertEqual(self.maquina.numero_patrimonio, "A10")

    def test_importacao_json(self):
        Equipamento.objects.filter(pk=self.maquina.pk).update(numero_patrimonio="a10")
        caminho = os.path.join(tempfile.mkdtemp(), "e.json")
        base = {"marca": "dell", "modelo": "optiplex", "serie": "x1y",
                "local": "recepção", "status": "outro"}
        with open(caminho, "w", encoding="utf-8") as f:
            json.dump([{**base, "inf": "a10"}, {**base, "inf": "b20"}], f)
        call_command("importar_json", caminho, stdout=io.StringIO())
        self.assertFalse(Equipamento.objects.filter(numero_patrimonio="A10").exists())
        eq = Equipamento.objects.get(numero_patrimonio="B20")
        self.assertEqual((eq.marca, eq.modelo, eq.numero_serie, eq.local),
                         ("DELL", "OPTIPLEX", "X1Y", "RECEPÇÃO"))
        self.assertEqual(eq.observacoes, eq.observacoes.upper())

    def test_importacao_csv(self):
        cliente = Cliente.objects.create(nome="Cliente")
        caminho = os.path.join(tempfile.mkdtemp(), "m.csv")
        with open(caminho, "w", encoding="utf-8") as f:
            f.write("inf;produto;marca;modelo;serie;local;setor\n"
                    "b20;Impressora;epson;l6270;x1y;recepção;uti\n")
        call_command("importar_maquinas", caminho, "--cliente", str(cliente.pk),
                     "--confirmar", stdout=io.StringIO())
        eq = Equipamento.objects.get(numero_patrimonio="B20")
        self.assertEqual((eq.marca, eq.modelo, eq.numero_serie, eq.local, eq.setor),
                         ("EPSON", "L6270", "X1Y", "RECEPÇÃO", "UTI"))
        self.assertEqual(eq.produto, self.impressora)


class PaginacaoDaListaDeEquipamentosTests(BaseLogada):
    """20 equipamentos por página, mantendo busca e filtros nos links."""

    def setUp(self):
        super().setUp()
        for n in range(42):   # 3 do BaseLogada + 42 = 45 → 3 páginas
            Equipamento.objects.create(
                produto=self.impressora, marca="EPSON", modelo="L3250",
                numero_patrimonio=f"9{n:03d}",
            )

    def _lista(self, **params):
        return self.client.get(reverse("equipamento_lista"), {"produto": "todos", **params})

    def test_primeira_pagina_tem_20_e_seta_para_a_pagina_2(self):
        resposta = self._lista()
        self.assertEqual(len(resposta.context["equipamentos"]), 20)
        self.assertEqual(resposta.context["total"], 45)
        self.assertContains(resposta, "Página 2 &rsaquo;")
        self.assertContains(resposta, "Página 1 de 3")
        self.assertNotContains(resposta, "&lsaquo; Página")

    def test_ultima_pagina_volta_e_nao_avanca(self):
        resposta = self._lista(pagina=3)
        self.assertEqual(len(resposta.context["equipamentos"]), 5)
        self.assertContains(resposta, "&lsaquo; Página 2")
        self.assertNotContains(resposta, "&rsaquo;</a>")

    def test_paginas_nao_repetem_nem_perdem_maquina(self):
        vistos = []
        for n in (1, 2, 3):
            vistos += list(self._lista(pagina=n).context["equipamentos"])
        self.assertEqual(len(vistos), 45)
        self.assertEqual(len(set(vistos)), 45)

    def test_links_mantem_busca_e_filtros(self):
        resposta = self._lista(q="epson", status="DISPONIVEL")
        self.assertEqual(resposta.context["total"], 42)
        self.assertContains(
            resposta, "?produto=todos&amp;q=epson&amp;status=DISPONIVEL&amp;pagina=2"
        )

    def test_pagina_invalida_cai_numa_pagina_valida(self):
        self.assertEqual(self._lista(pagina="abc").context["pagina"].number, 1)
        self.assertEqual(self._lista(pagina=99).context["pagina"].number, 3)

    def test_poucos_resultados_nao_mostram_navegacao(self):
        resposta = self._lista(q="OPTIPLEX")
        self.assertNotContains(resposta, "Página 1 de")


class SetorDoEquipamentoTests(BaseLogada):
    """O setor dentro do local (UTI, Recepção...) tem campo próprio, em vez
    de ir parar nas Observações."""

    def setUp(self):
        super().setUp()
        self.maquina = Equipamento.objects.get(numero_patrimonio="1001")

    def dados(self, **extra):
        dados = {
            "produto": self.desktop.pk, "marca": "DELL", "modelo": "OPTIPLEX",
            "numero_serie": "", "numero_patrimonio": "1001",
            "processador": "", "memoria_ram": "", "armazenamento": "",
            "valor_compra": "", "data_aquisicao": "", "fornecedor": "",
            "local": "Hospital Renascença", "setor": "", "status": "DISPONIVEL",
            "observacoes": "",
        }
        dados.update(extra)
        return dados

    def test_cadastro_grava_o_setor_e_registra_no_historico(self):
        self.client.post(reverse("equipamento_novo"), self.dados(
            numero_patrimonio="5000", setor="UTI 2",
        ))
        eq = Equipamento.objects.get(numero_patrimonio="5000")
        self.assertEqual(eq.setor, "UTI 2")
        self.assertIn("'HOSPITAL RENASCENÇA — UTI 2'",
                      eq.movimentacoes.get(tipo=Movimentacao.Tipo.CADASTRO).descricao)

    def test_setor_e_opcional(self):
        self.client.post(reverse("equipamento_novo"), self.dados(numero_patrimonio="5001"))
        self.assertEqual(Equipamento.objects.get(numero_patrimonio="5001").setor, "")

    def test_troca_de_setor_entra_no_historico(self):
        self.client.post(reverse("equipamento_editar", args=[self.maquina.pk]),
                         self.dados(setor="Recepção"))
        self.client.post(reverse("equipamento_editar", args=[self.maquina.pk]),
                         self.dados(setor="Faturamento"))
        descricoes = list(self.maquina.movimentacoes.filter(
            tipo=Movimentacao.Tipo.LOCAL, descricao__startswith="Setor"
        ).values_list("descricao", flat=True))
        self.assertCountEqual(descricoes, [
            "Setor: '—' → 'RECEPÇÃO'.",
            "Setor: 'RECEPÇÃO' → 'FATURAMENTO'.",
        ])

    def test_editar_sem_mudar_setor_nao_registra(self):
        Equipamento.objects.filter(pk=self.maquina.pk).update(
            local="Hospital Renascença", setor="UTI"
        )
        self.client.post(reverse("equipamento_editar", args=[self.maquina.pk]),
                         self.dados(setor="UTI"))
        self.assertFalse(self.maquina.movimentacoes.filter(
            descricao__startswith="Setor").exists())

    def test_aparece_na_ficha_e_na_lista(self):
        Equipamento.objects.filter(pk=self.maquina.pk).update(setor="Almoxarifado")
        ficha = self.client.get(reverse("equipamento_detalhe", args=[self.maquina.pk]))
        self.assertContains(ficha, "<th>Setor</th><td>Almoxarifado</td>", html=True)
        lista = self.client.get(reverse("equipamento_lista"), {"produto": "todos"})
        self.assertContains(lista, "<th>Setor</th>", html=True)
        self.assertContains(lista, "<td>Almoxarifado</td>", html=True)

    def test_busca_encontra_pelo_setor(self):
        Equipamento.objects.filter(pk=self.maquina.pk).update(setor="Faturamento")
        resposta = self.client.get(reverse("equipamento_lista"), {"q": "faturamento"})
        self.assertEqual(list(resposta.context["equipamentos"]), [self.maquina])

    def test_local_e_setor(self):
        casos = [("Hospital X", "UTI", "Hospital X — UTI"), ("Hospital X", "", "Hospital X"),
                 ("", "UTI", "UTI"), ("", "", "")]
        for local, setor, esperado in casos:
            with self.subTest(local=local, setor=setor):
                self.assertEqual(Equipamento(local=local, setor=setor).local_e_setor, esperado)

    def test_excel_da_lista_traz_o_setor(self):
        from openpyxl import load_workbook
        Equipamento.objects.filter(pk=self.maquina.pk).update(setor="UTI 2")
        resposta = self.client.get(reverse("planilha_equipamentos"),
                                   {"produto": "todos", "status": "DISPONIVEL", "q": "1001"})
        linhas = list(load_workbook(io.BytesIO(resposta.content)).active.iter_rows(values_only=True))
        self.assertEqual(linhas[1][linhas[0].index("Setor")], "UTI 2")

    def test_importacao_aceita_setor_opcional(self):
        cliente = Cliente.objects.create(nome="HOSPITAL TESTE")
        pasta = tempfile.mkdtemp()
        com, sem = os.path.join(pasta, "com.csv"), os.path.join(pasta, "sem.csv")
        with open(com, "w", encoding="utf-8") as f:
            f.write("inf;produto;marca;modelo;serie;local;setor\n"
                    "6000;Impressora;EPSON;L3250;S6000;Hospital Teste;UTI 2\n")
        with open(sem, "w", encoding="utf-8") as f:
            f.write("inf;produto;marca;modelo;serie;local\n"
                    "6001;Impressora;EPSON;L3250;S6001;Hospital Teste\n")
        for caminho in (com, sem):
            call_command("importar_maquinas", caminho, "--cliente", str(cliente.pk),
                         "--confirmar", stdout=io.StringIO())
        self.assertEqual(Equipamento.objects.get(numero_patrimonio="6000").setor, "UTI 2")
        self.assertEqual(Equipamento.objects.get(numero_patrimonio="6001").setor, "")


class CancelamentoContratoTests(BaseLogada):
    """Cancelar contrato devolve as máquinas e manda o contrato para a aba Cancelados."""

    def setUp(self):
        super().setUp()
        self.cliente = Cliente.objects.create(nome="PADARIA SILVA")
        self.contrato = Contrato.objects.create(
            cliente=self.cliente, data_contrato="2026-01-10"
        )
        self.maquinas = [
            Equipamento.objects.get(numero_patrimonio="1002"),
            Equipamento.objects.get(numero_patrimonio="1003"),
        ]
        for maquina in self.maquinas:
            Locacao.objects.create(
                equipamento=maquina, cliente=self.cliente, contrato=self.contrato,
                valor=Decimal("100"), data_inicio="2026-01-10",
            )
            maquina.status = Equipamento.Status.LOCADO
            maquina.save(update_fields=["status"])

    def cancelar(self, **extra):
        dados = {"data_cancelamento": "2026-11-16", "motivo": "Cliente fechou a loja."}
        dados.update(extra)
        return self.client.post(reverse("contrato_cancelar", args=[self.contrato.pk]), dados)

    def test_cancelar_devolve_todas_as_maquinas(self):
        resposta = self.cancelar()
        self.assertEqual(resposta.status_code, 302)

        self.contrato.refresh_from_db()
        self.assertTrue(self.contrato.cancelado)
        self.assertEqual(self.contrato.data_cancelamento, date(2026, 11, 16))
        self.assertEqual(self.contrato.motivo_cancelamento, "Cliente fechou a loja.")
        self.assertEqual(self.contrato.cancelado_por, self.user)

        self.assertFalse(self.contrato.locacoes.filter(ativa=True).exists())
        for maquina in self.maquinas:
            maquina.refresh_from_db()
            self.assertEqual(maquina.status, Equipamento.Status.DISPONIVEL)
            locacao = maquina.locacoes.get()
            self.assertEqual(locacao.data_fim, date(2026, 11, 16))
            self.assertTrue(
                maquina.movimentacoes.filter(tipo=Movimentacao.Tipo.DEVOLUCAO).exists()
            )

    def test_motivo_e_obrigatorio(self):
        resposta = self.cancelar(motivo="   ")
        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, "Escreva o motivo do cancelamento.")
        self.contrato.refresh_from_db()
        self.assertFalse(self.contrato.cancelado)
        self.assertEqual(self.contrato.locacoes.filter(ativa=True).count(), 2)

    def test_abas_separam_ativos_e_cancelados(self):
        Contrato.objects.create(cliente=self.cliente, titulo="CONTRATO QUE CONTINUA")
        self.cancelar()

        ativos = self.client.get(reverse("contrato_lista"))
        self.assertEqual([c.pk for c in ativos.context["contratos"]],
                         [Contrato.objects.get(titulo="CONTRATO QUE CONTINUA").pk])
        self.assertEqual(ativos.context["qtd_cancelados"], 1)

        cancelados = self.client.get(reverse("contrato_lista") + "?aba=cancelados")
        self.assertEqual([c.pk for c in cancelados.context["contratos"]], [self.contrato.pk])
        self.assertContains(cancelados, "Cliente fechou a loja.")

    def test_cancelado_nao_avisa_renovacao(self):
        self.contrato.data_contrato = timezone.now().date() - timedelta(days=360)
        self.contrato.save()
        self.assertTrue(self.contrato.renovacao_proxima)
        self.cancelar()
        self.contrato.refresh_from_db()
        self.assertFalse(self.contrato.renovacao_proxima)

    def test_cancelado_nao_recebe_maquina_nem_aditivo(self):
        self.cancelar()
        maquina = self.maquinas[0]
        resposta = self.client.post(reverse("locacao_nova", args=[maquina.pk]), {
            "cliente": self.cliente.pk, "contrato": self.contrato.pk, "valor": "50",
            "data_inicio": "2026-11-17", "data_fim": "", "ativa": "on", "observacoes": "",
        })
        self.assertEqual(resposta.status_code, 200)  # formulário recusou
        self.assertFalse(self.contrato.locacoes.filter(ativa=True).exists())

        resposta = self.client.get(reverse("aditivo_novo", args=[self.contrato.pk]))
        self.assertRedirects(resposta, reverse("contrato_detalhe", args=[self.contrato.pk]))

    def test_reativar_desfaz_cancelamento_sem_relocar_maquinas(self):
        self.cancelar()
        resposta = self.client.post(reverse("contrato_reativar", args=[self.contrato.pk]))
        self.assertEqual(resposta.status_code, 302)
        self.contrato.refresh_from_db()
        self.assertFalse(self.contrato.cancelado)
        self.assertEqual(self.contrato.motivo_cancelamento, "")
        self.assertIsNone(self.contrato.cancelado_por)
        self.assertFalse(self.contrato.locacoes.filter(ativa=True).exists())



class ValorMensalDoContratoTests(BaseLogada):
    """Cada aditivo guarda o novo valor mensal do contrato a partir da sua data."""

    def setUp(self):
        super().setUp()
        self.cliente = Cliente.objects.create(nome="CIRURGIA")
        self.contrato = Contrato.objects.create(
            cliente=self.cliente, data_contrato=date(2026, 1, 10), valor=Decimal("20000"),
        )

    def aditivo(self, numero, dia, valor):
        return Aditivo.objects.create(
            contrato=self.contrato, numero=numero, descricao="x", data=dia,
            valor=None if valor is None else Decimal(valor),
        )

    def test_valor_segue_o_ultimo_aditivo_ate_a_data(self):
        self.aditivo(1, date(2026, 5, 1), "20500")
        self.aditivo(2, date(2026, 8, 1), "19000")
        self.aditivo(3, date(2026, 9, 1), None)  # aditivo antigo, sem valor: ignorado
        self.assertEqual(self.contrato.valor_mensal_em(date(2026, 4, 30)), Decimal("20000"))
        self.assertEqual(self.contrato.valor_mensal_em(date(2026, 5, 1)), Decimal("20500"))
        self.assertEqual(self.contrato.valor_mensal_em(date(2026, 9, 15)), Decimal("19000"))

    def test_formulario_abre_com_o_valor_atual_e_exige_valor(self):
        self.aditivo(1, date(2026, 5, 1), "20500")
        tela = self.client.get(reverse("aditivo_novo", args=[self.contrato.pk]))
        self.assertEqual(tela.context["form"].initial["valor"], Decimal("20500"))

        resposta = self.client.post(reverse("aditivo_novo", args=[self.contrato.pk]), {
            "tipo": Aditivo.Tipo.REMOCAO, "descricao": "1 monitor devolvido", "valor": "",
            "data": "2026-10-01", "observacoes": "",
        })
        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, "Informe o novo valor mensal do contrato")

    def test_aditivo_com_maquinas_grava_o_valor_digitado_e_nao_a_soma(self):
        maquina = Equipamento.objects.get(numero_patrimonio="1001")
        self.client.post(reverse("aditivo_novo", args=[self.contrato.pk]), {
            "tipo": Aditivo.Tipo.ADICAO, "descricao": "", "valor": "20500.00",
            "data": "2026-10-01", "observacoes": "",
            "equipamentos": [maquina.pk], f"valor_equip_{maquina.pk}": "350",
        })
        aditivo = self.contrato.aditivos.get()
        self.assertEqual(aditivo.valor, Decimal("20500"))
        self.assertEqual(Locacao.objects.get(equipamento=maquina).valor, Decimal("350"))


class DashboardGerencialTests(BaseLogada):
    """Os números do Dashboard Gerencial saem das datas reais de cada evento."""

    def setUp(self):
        super().setUp()
        from . import dashboard
        self.painel = dashboard
        self.hoje = date(2026, 11, 20)
        self.cliente_a = Cliente.objects.create(nome="HOSPITAL A")
        self.cliente_b = Cliente.objects.create(nome="CLINICA B")
        self.m1, self.m2, self.m3 = [
            Equipamento.objects.get(numero_patrimonio=n) for n in ("1001", "1002", "1003")
        ]

    def contrato(self, cliente, inicio, valor):
        return Contrato.objects.create(
            cliente=cliente, data_contrato=inicio,
            valor=None if valor is None else Decimal(valor),
        )

    def aditivo(self, contrato, numero, dia, valor, tipo=Aditivo.Tipo.ADICAO):
        return Aditivo.objects.create(
            contrato=contrato, numero=numero, descricao=f"Aditivo de teste {numero}",
            data=dia, valor=Decimal(valor), tipo=tipo,
        )

    def loca(self, maquina, cliente, inicio, valor="100", fim=None, contrato=None):
        return Locacao.objects.create(
            equipamento=maquina, cliente=cliente, contrato=contrato, valor=Decimal(valor),
            data_inicio=inicio, data_fim=fim, ativa=fim is None,
        )

    def montar(self, ano=2026, mes=10, cliente=None, ate=None):
        return self.painel.montar((ano, mes), ate, cliente, hoje=self.hoje)

    # ----- Período de vários meses -----

    def test_periodo_soma_os_eventos_e_tira_a_foto_no_fim(self):
        c = self.contrato(self.cliente_a, date(2026, 1, 1), "20000")
        self.aditivo(c, 1, date(2026, 6, 10), "20500")   # +500 em junho
        self.aditivo(c, 2, date(2026, 9, 10), "21000")   # +500 em setembro
        self.contrato(self.cliente_b, date(2026, 8, 1), "1000")  # novo em agosto
        self.loca(self.m1, self.cliente_a, date(2026, 6, 2), contrato=c)
        self.loca(self.m2, self.cliente_a, date(2026, 9, 2), contrato=c)

        d = self.montar(ano=2026, mes=6, ate=(2026, 9))
        self.assertEqual(d["qtd_meses"], 4)
        self.assertEqual(d["rotulo"], "Junho a Setembro de 2026")
        self.assertEqual(d["novas"]["quantidade"], 3)
        self.assertEqual(d["novas"]["valor"], Decimal("2000"))
        self.assertEqual(len(d["movimentos"]["instalados"]), 2)
        # Foto do fim (30/09) comparada com a véspera do início (31/05)
        self.assertEqual(d["recorrente"]["valor"], Decimal("22000"))
        self.assertEqual(d["recorrente_anterior"]["valor"], Decimal("20000"))
        self.assertAlmostEqual(d["recorrente_variacao"], 10.0)
        # Os gráficos mostram exatamente os meses do período
        self.assertEqual([m["rotulo"] for m in d["serie"]], ["Jun/26", "Jul/26", "Ago/26", "Set/26"])

    def test_um_mes_so_mostra_os_12_meses_no_grafico(self):
        self.assertEqual(len(self.montar(mes=10)["serie"]), 12)

    def test_periodo_de_janeiro_a_dezembro_mostra_os_12_meses(self):
        d = self.painel.montar((2025, 1), (2025, 12), hoje=self.hoje)
        self.assertEqual(d["qtd_meses"], 12)
        self.assertEqual(len(d["serie"]), 12)
        self.assertEqual(d["rotulo"], "Janeiro a Dezembro de 2025")

    def test_periodo_valido_arruma_o_que_foi_pedido(self):
        valido = self.painel.periodo_valido
        self.assertEqual(valido((2026, 9), (2026, 6), self.hoje)[:2], ((2026, 6), (2026, 9)))
        de, ate, aviso = valido((2024, 1), (2026, 11), self.hoje)
        self.assertEqual((de, ate), ((2025, 12), (2026, 11)))
        self.assertIn("12 meses", aviso)
        de, ate, aviso = valido((2026, 10), (2027, 3), self.hoje)
        self.assertEqual((de, ate), ((2026, 10), (2026, 11)))
        self.assertIn("mês atual", aviso)

    def test_tela_aceita_periodo_e_o_link_antigo_de_um_mes(self):
        resposta = self.client.get(reverse("dashboard") + "?de=2026-01&ate=2026-06")
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(resposta.context["d"]["qtd_meses"], 6)
        resposta = self.client.get(reverse("dashboard") + "?mes=2026-03")
        self.assertEqual(resposta.context["d"]["qtd_meses"], 1)
        self.assertEqual(resposta.context["d"]["de"], (2026, 3))
        resposta = self.client.get(reverse("dashboard_excel") + "?de=2026-01&ate=2026-06")
        self.assertIn("dashboard-2026-01-a-2026-06", resposta["Content-Disposition"])

    # ----- Receita -----

    def test_receita_recorrente_vem_do_valor_do_contrato_e_nao_das_maquinas(self):
        c = self.contrato(self.cliente_a, date(2026, 1, 1), "20000")
        # Máquinas com valor cadastrado, mas dentro do contrato (franquia etc.)
        self.loca(self.m1, self.cliente_a, date(2026, 1, 1), valor="900", contrato=c)
        self.loca(self.m2, self.cliente_a, date(2026, 1, 1), valor="0", contrato=c)
        d = self.montar()
        self.assertEqual(d["recorrente"]["valor"], Decimal("20000"))
        self.assertEqual(d["contratos_ativos"], 1)

    def test_aditivo_muda_a_receita_a_partir_da_sua_data(self):
        c = self.contrato(self.cliente_a, date(2026, 1, 1), "20000")
        self.aditivo(c, 56, date(2026, 10, 15), "20500")
        self.assertEqual(self.montar(mes=9)["recorrente"]["valor"], Decimal("20000"))
        outubro = self.montar(mes=10)
        self.assertEqual(outubro["recorrente"]["valor"], Decimal("20500"))
        self.assertAlmostEqual(outubro["recorrente_variacao"], 2.5)

    def test_aditivo_com_aumento_conta_como_nova_contratacao(self):
        # O exemplo do Cirurgia: R$ 20.000,00 → Aditivo 56 com R$ 20.500,00
        c = self.contrato(self.cliente_a, date(2025, 3, 1), "20000")
        self.aditivo(c, 56, date(2026, 10, 15), "20500")
        novas = self.montar()["novas"]
        self.assertEqual(novas["quantidade"], 1)
        self.assertEqual(novas["aditivos"], 1)
        self.assertEqual(novas["contratos"], 0)
        self.assertEqual(novas["valor"], Decimal("500"))
        self.assertEqual(novas["linhas"][0]["anterior"], Decimal("20000"))

    def test_contrato_novo_conta_pelo_valor_mensal(self):
        self.contrato(self.cliente_b, date(2026, 10, 3), "1200")
        self.contrato(self.cliente_b, date(2026, 10, 9), None)
        d = self.montar()
        self.assertEqual(d["novas"]["contratos"], 2)
        self.assertEqual(d["novas"]["valor"], Decimal("1200"))
        self.assertEqual(d["novas"]["sem_valor"], 1)
        self.assertTrue(any("sem valor mensal" in a for a in d["avisos"]))

    def test_remocao_sem_mudar_valor_nao_e_perda(self):
        c = self.contrato(self.cliente_a, date(2026, 1, 1), "20000")
        self.aditivo(c, 1, date(2026, 10, 5), "20000", tipo=Aditivo.Tipo.REMOCAO)
        d = self.montar()
        self.assertEqual(d["perdas"]["linhas"], [])
        self.assertEqual(d["novas"]["linhas"], [])

    def test_aditivo_que_reduz_entra_na_receita_perdida(self):
        c = self.contrato(self.cliente_a, date(2026, 1, 1), "20500")
        self.aditivo(c, 1, date(2026, 10, 5), "19000", tipo=Aditivo.Tipo.REMOCAO)
        perdas = self.montar()["perdas"]
        self.assertEqual(perdas["valor"], Decimal("1500"))
        self.assertEqual(perdas["reducoes"], 1)
        self.assertEqual(perdas["cancelamentos"], 0)

    def test_cancelamento_perde_o_valor_mensal_da_vespera(self):
        c = self.contrato(self.cliente_a, date(2026, 1, 1), "20000")
        self.aditivo(c, 1, date(2026, 6, 1), "20500")
        self.loca(self.m1, self.cliente_a, date(2026, 1, 1), contrato=c)
        self.loca(self.m2, self.cliente_a, date(2026, 1, 1), contrato=c)
        self.client.post(reverse("contrato_cancelar", args=[c.pk]), {
            "data_cancelamento": "2026-11-10", "motivo": "Fechou a unidade.",
        })
        d = self.montar(mes=11)
        self.assertEqual(d["perdas"]["cancelamentos"], 1)
        self.assertEqual(d["perdas"]["valor"], Decimal("20500"))
        self.assertEqual(d["perdas"]["por_cliente"], [("HOSPITAL A", Decimal("20500"))])
        self.assertEqual(d["recorrente"]["valor"], Decimal("0"))
        self.assertEqual(d["contratos_ativos"], 0)
        # As máquinas devolvidas aparecem como retiradas, com o motivo
        self.assertEqual(len(d["movimentos"]["retirados"]), 2)
        self.assertIn("Fechou a unidade.", d["movimentos"]["retirados"][0]["motivo"])

    def test_contrato_sem_valor_e_maquina_sem_contrato_viram_aviso(self):
        self.contrato(self.cliente_a, date(2026, 1, 1), None)
        self.loca(self.m1, self.cliente_b, date(2026, 10, 5), valor="0")
        d = self.montar()
        self.assertEqual(len(d["recorrente"]["sem_valor"]), 1)
        self.assertEqual(d["movimentos"]["instalados_suspeitos"], 1)
        self.assertTrue(any("sem valor mensal" in a for a in d["avisos"]))
        self.assertTrue(any("sem contrato vinculado" in a for a in d["avisos"]))

    def test_filtro_por_cliente(self):
        self.contrato(self.cliente_a, date(2026, 1, 1), "300")
        self.contrato(self.cliente_b, date(2026, 1, 1), "200")
        self.loca(self.m1, self.cliente_a, date(2026, 10, 2))
        self.loca(self.m2, self.cliente_b, date(2026, 10, 2))
        d = self.montar(cliente=self.cliente_b)
        self.assertEqual(d["recorrente"]["valor"], Decimal("200"))
        self.assertEqual(len(d["movimentos"]["instalados"]), 1)

    # ----- Máquinas -----

    def test_mesma_maquina_que_vai_e_volta_conta_cada_evento(self):
        # Outubro: m1 vai para A, volta, e vai para B — 2 instalações, 1 retirada
        self.loca(self.m1, self.cliente_a, date(2026, 10, 2), fim=date(2026, 10, 10))
        self.loca(self.m1, self.cliente_b, date(2026, 10, 15))
        d = self.montar()
        self.assertEqual(len(d["movimentos"]["instalados"]), 2)
        self.assertEqual(len(d["movimentos"]["retirados"]), 1)
        self.assertEqual(d["movimentos"]["retirados"][0]["cliente"], "HOSPITAL A")
        self.assertEqual(
            d["movimentos"]["ranking_instalados"], [("CLINICA B", 1), ("HOSPITAL A", 1)]
        )

    # ----- SLA -----

    def test_sla_conta_so_os_encerrados_no_mes(self):
        fuso = timezone.get_current_timezone()

        def chamado(aberto, encerrado=None):
            ch = Chamado.objects.create(equipamento=self.m1, cliente=self.cliente_a, descricao="x")
            dados = {"aberto_em": aberto}
            if encerrado:
                dados.update(encerrado_em=encerrado, status=Chamado.Status.ENCERRADO)
            Chamado.objects.filter(pk=ch.pk).update(**dados)

        chamado(datetime(2026, 10, 1, 8, tzinfo=fuso), datetime(2026, 10, 1, 12, tzinfo=fuso))   # 4h
        chamado(datetime(2026, 10, 2, 8, tzinfo=fuso), datetime(2026, 10, 4, 8, tzinfo=fuso))    # 48h
        chamado(datetime(2026, 10, 30, 8, tzinfo=fuso))                                          # aberto
        chamado(datetime(2026, 10, 31, 8, tzinfo=fuso), datetime(2026, 11, 2, 8, tzinfo=fuso))   # fechou em nov.

        sla = self.montar()["sla"]
        self.assertEqual(sla["qtd_encerrados"], 2)
        self.assertEqual(sla["media"], timedelta(hours=26))
        self.assertEqual(sla["no_prazo"], 1)
        self.assertEqual(sla["percentual"], 50.0)
        # Em aberto no fim de outubro: o que segue aberto e o que só fechou em novembro
        self.assertEqual(sla["qtd_em_aberto"], 2)

    def test_sem_dados_nao_inventa_numero(self):
        d = self.montar()
        self.assertEqual(d["recorrente"]["valor"], Decimal("0"))
        self.assertIsNone(d["recorrente_variacao"])
        self.assertIsNone(d["sla"]["media"])
        self.assertIsNone(d["sla"]["percentual"])
        self.assertEqual(d["avisos"], [])

    # ----- Tela, Excel e acesso -----

    def test_tela_e_excel_abrem(self):
        c = self.contrato(self.cliente_a, date(2026, 1, 1), "20000")
        self.aditivo(c, 56, date(2026, 10, 15), "20500")
        self.aditivo(c, 57, date(2026, 10, 20), "20000", tipo=Aditivo.Tipo.REMOCAO)
        self.loca(self.m1, self.cliente_a, date(2026, 10, 2), contrato=c)
        resposta = self.client.get(reverse("dashboard") + "?mes=2026-10")
        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, "Dashboard Gerencial")
        self.assertContains(resposta, "Indisponível")
        self.assertContains(resposta, "Redução por aditivo")
        resposta = self.client.get(reverse("dashboard_excel") + "?mes=2026-10")
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("spreadsheetml", resposta["Content-Type"])

    def test_mes_invalido_cai_no_mes_atual(self):
        resposta = self.client.get(reverse("dashboard") + "?mes=banana")
        self.assertEqual(resposta.status_code, 200)

    def test_sem_permissao_nao_entra(self):
        from django.contrib.auth.models import Permission
        comum = get_user_model().objects.create_user("comum", password="x")
        self.client.force_login(comum)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 403)
        self.assertEqual(self.client.get(reverse("dashboard_excel")).status_code, 403)
        comum.user_permissions.add(Permission.objects.get(codename="ver_dashboard"))
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_numero_de_consultas_nao_cresce_com_os_meses_do_grafico(self):
        """Contratos, locações, chamados e apurações são carregados uma vez
        só e recortados em memória por mês — não uma consulta por mês do
        gráfico. Um período de 1 mês mostra 12 meses no gráfico (volta no
        tempo); um de 3 meses mostra só os 3 — teria consultas diferentes se
        ainda dependesse do número de meses do gráfico."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as grafico_de_12_meses:
            self.painel.montar((2026, 11), hoje=self.hoje)
        with CaptureQueriesContext(connection) as grafico_de_3_meses:
            self.painel.montar((2026, 1), (2026, 3), hoje=self.hoje)
        self.assertEqual(
            len(grafico_de_12_meses.captured_queries),
            len(grafico_de_3_meses.captured_queries),
        )


class PerfilFinanceiroTests(BaseLogada):
    """Financeiro: contratos, dashboard, clientes e fornecedores; equipamento
    só para consulta; chamados, nem ver nem abrir."""

    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import Group
        from .permissoes import aplica_perfil
        self.analista = self.user
        self.fin = get_user_model().objects.create_user("financeiro1", password="x")
        aplica_perfil(self.fin, "financeiro")
        self.assertTrue(self.fin.groups.filter(name="Financeiro").exists())
        self.Group = Group
        self.cliente = Cliente.objects.create(nome="PADARIA")
        self.contrato = Contrato.objects.create(cliente=self.cliente, valor=Decimal("500"))
        self.maquina = Equipamento.objects.get(numero_patrimonio="1001")
        Locacao.objects.create(
            equipamento=self.maquina, cliente=self.cliente, contrato=self.contrato,
            valor=Decimal("100"), data_inicio="2026-10-01",
        )
        self.chamado = Chamado.objects.create(
            equipamento=self.maquina, cliente=self.cliente, descricao="x",
        )
        self.client.force_login(self.fin)

    def status(self, nome, *args, metodo="get", dados=None):
        url = reverse(nome, args=args)
        resposta = self.client.post(url, dados or {}) if metodo == "post" else self.client.get(url)
        return resposta.status_code

    def test_ve_contratos_dashboard_clientes_fornecedores_e_equipamentos(self):
        for nome, args in [
            ("contrato_lista", []), ("contrato_detalhe", [self.contrato.pk]),
            ("contrato_novo", []), ("contrato_editar", [self.contrato.pk]),
            ("contrato_cancelar", [self.contrato.pk]), ("aditivo_novo", [self.contrato.pk]),
            ("dashboard", []), ("cliente_lista", []), ("cliente_novo", []),
            ("cliente_detalhe", [self.cliente.pk]), ("cliente_editar", [self.cliente.pk]),
            ("fornecedor_lista", []), ("fornecedor_novo", []),
            ("equipamento_lista", []), ("equipamento_detalhe", [self.maquina.pk]),
        ]:
            with self.subTest(tela=nome):
                self.assertEqual(self.status(nome, *args), 200)

    def test_nao_exclui_contrato_cliente_nem_fornecedor(self):
        self.assertEqual(self.status("contrato_excluir", self.contrato.pk), 403)
        self.assertEqual(self.status("cliente_excluir", self.cliente.pk), 403)

    def test_equipamento_so_consulta(self):
        for nome, args in [
            ("equipamento_novo", []), ("equipamento_editar", [self.maquina.pk]),
            ("equipamento_excluir", [self.maquina.pk]), ("manutencao_nova", [self.maquina.pk]),
            ("locacao_nova", [self.maquina.pk]),
        ]:
            with self.subTest(tela=nome):
                self.assertEqual(self.status(nome, *args), 403)
        locacao = self.maquina.locacoes.get()
        self.assertEqual(self.status("locacao_encerrar", locacao.pk, metodo="post"), 403)
        locacao.refresh_from_db()
        self.assertTrue(locacao.ativa)
        ficha = self.client.get(reverse("equipamento_detalhe", args=[self.maquina.pk]))
        self.assertNotContains(ficha, reverse("equipamento_editar", args=[self.maquina.pk]))
        self.assertNotContains(ficha, "Registrar devolução")

    def test_nao_ve_nem_abre_chamados(self):
        for nome, args in [
            ("chamado_lista", []), ("chamado_novo", []), ("chamado_painel", []),
            ("chamado_historico", []), ("chamado_detalhe", [self.chamado.pk]),
            ("chamado_imprimir", [self.chamado.pk]), ("chamado_editar", [self.chamado.pk]),
            ("chamado_painel_dados", []), ("chamado_painel_sinal", []),
        ]:
            with self.subTest(tela=nome):
                self.assertEqual(self.status(nome, *args), 403)
        self.assertEqual(
            self.status("chamado_novo", metodo="post", dados={"descricao": "x"}), 403
        )
        self.assertEqual(Chamado.objects.count(), 1)

    def test_menu_e_ficha_do_cliente_sem_chamados(self):
        tela = self.client.get(reverse("cliente_detalhe", args=[self.cliente.pk]))
        self.assertNotContains(tela, reverse("chamado_lista"))
        self.assertNotContains(tela, "Últimos chamados")
        self.assertContains(tela, reverse("contrato_lista"))
        self.assertContains(tela, reverse("dashboard"))

    def test_ajusta_valor_em_lote_do_contrato(self):
        locacao = self.maquina.locacoes.get()
        self.client.post(
            reverse("locacao_valor_em_lote", args=[self.contrato.pk]),
            {"valor": "250.00", "locacoes": [locacao.pk]},
        )
        locacao.refresh_from_db()
        self.assertEqual(locacao.valor, Decimal("250"))

    def test_perfil_aparece_na_tela_de_permissoes_e_tecnico_continua_vendo_chamados(self):
        from .permissoes import aplica_perfil
        self.client.force_login(self.analista)
        tela = self.client.get(reverse("permissoes_usuarios"))
        self.assertContains(tela, "Financeiro")
        tecnico = get_user_model().objects.create_user("tec1", password="x")
        aplica_perfil(tecnico, "tecnico")
        self.client.force_login(tecnico)
        self.assertEqual(self.client.get(reverse("chamado_lista")).status_code, 200)

    def test_trocar_de_financeiro_para_tecnico_tira_o_grupo(self):
        from .permissoes import aplica_perfil, perfil_do_usuario
        aplica_perfil(self.fin, "tecnico")
        grupos = {g.name for g in self.fin.groups.all()}
        self.assertEqual(grupos, {"Técnico"})
        self.assertEqual(perfil_do_usuario(self.fin, grupos), "tecnico")


CHAVE_DE_TESTE = "chave-de-teste-do-sistema-de-tarefas-0123456789"


def _abre_passe(passe, chave=CHAVE_DE_TESTE):
    """Confere a assinatura como o Sistema de Tarefas faz e devolve o corpo."""
    import base64
    import hashlib
    import hmac

    def b64(texto):
        return base64.urlsafe_b64decode(texto + "=" * (-len(texto) % 4))

    cabecalho, corpo, assinatura = passe.split(".")
    esperado = hmac.new(
        chave.encode(), f"{cabecalho}.{corpo}".encode(), hashlib.sha256
    ).digest()
    if not hmac.compare_digest(esperado, b64(assinatura)):
        raise AssertionError("assinatura inválida")
    return json.loads(b64(cabecalho)), json.loads(b64(corpo))


@override_settings(
    TAREFAS_SSO_SECRET=CHAVE_DE_TESTE, TAREFAS_URL="https://tarefas.exemplo/",
)
class AbaTarefasTests(BaseComPerfis):
    """Aba Tarefas: só para quem o Analista liberar; gera um passe assinado
    que leva ao Sistema de Tarefas já logado."""

    def passe_de(self, resposta):
        self.assertEqual(resposta.status_code, 302)
        inicio = "https://tarefas.exemplo/sso#passe="
        self.assertTrue(resposta["Location"].startswith(inicio), resposta["Location"])
        return resposta["Location"][len(inicio):]

    def libera(self, usuario):
        from django.contrib.auth.models import Permission
        usuario.user_permissions.add(Permission.objects.get(codename="ver_tarefas"))

    def test_analista_abre_e_o_passe_e_dele(self):
        passe = self.passe_de(self.client.get(reverse("tarefas_abrir")))
        cabecalho, corpo = _abre_passe(passe)
        self.assertEqual(cabecalho, {"alg": "HS256", "typ": "JWT"})
        self.assertEqual(corpo["sub"], settings.USUARIO_ANALISTA)
        self.assertEqual(corpo["iss"], "stocklink")
        self.assertEqual(corpo["aud"], "inforlink-tarefas")
        self.assertEqual(corpo["exp"] - corpo["iat"], 60)
        self.assertGreaterEqual(len(corpo["jti"]), 16)

    def test_cada_clique_gera_um_passe_diferente(self):
        um = _abre_passe(self.passe_de(self.client.get(reverse("tarefas_abrir"))))[1]
        outro = _abre_passe(self.passe_de(self.client.get(reverse("tarefas_abrir"))))[1]
        self.assertNotEqual(um["jti"], outro["jti"])

    def test_passe_nao_fica_em_cache_nem_vaza_pelo_referer(self):
        resposta = self.client.get(reverse("tarefas_abrir"))
        self.assertEqual(resposta["Cache-Control"], "no-store")
        self.assertEqual(resposta["Referrer-Policy"], "no-referrer")

    def test_chave_errada_nao_confere(self):
        passe = self.passe_de(self.client.get(reverse("tarefas_abrir")))
        with self.assertRaises(AssertionError):
            _abre_passe(passe, chave="outra-chave-qualquer-com-mais-de-32-letras")

    def test_sem_a_area_nao_entra_nem_ve_a_aba(self):
        for usuario in (self.tecnico, self.recepcao, self.outro_super):
            self.client.force_login(usuario)
            self.assertEqual(self.client.get(reverse("tarefas_abrir")).status_code, 403)
            tela = self.client.get(reverse("equipamento_lista"))
            self.assertNotContains(tela, reverse("tarefas_abrir"))

    def test_com_a_area_ve_a_aba_e_o_passe_sai_no_login_dele(self):
        self.libera(self.recepcao)
        self.client.force_login(self.recepcao)
        tela = self.client.get(reverse("equipamento_lista"))
        self.assertContains(tela, reverse("tarefas_abrir"))
        passe = self.passe_de(self.client.get(reverse("tarefas_abrir")))
        self.assertEqual(_abre_passe(passe)[1]["sub"], "Pedrorios1")

    def test_analista_libera_pela_tela_de_permissoes(self):
        tela = self.client.get(reverse("permissoes_usuarios"))
        self.assertContains(tela, "Sistema de Tarefas")
        self.client.post(
            reverse("permissoes_usuarios"),
            {f"perfil_{self.tecnico.pk}": "tecnico",
             f"ver_tarefas_{self.tecnico.pk}": "on"},
        )
        self.client.force_login(self.tecnico)
        passe = self.passe_de(self.client.get(reverse("tarefas_abrir")))
        self.assertEqual(_abre_passe(passe)[1]["sub"], "tecnico")

    def test_trocar_perfil_mantem_a_area_tarefas(self):
        from .permissoes import aplica_perfil
        self.libera(self.tecnico)
        aplica_perfil(self.tecnico, "recepcao")
        self.client.force_login(self.tecnico)
        self.assertEqual(self.client.get(reverse("tarefas_abrir")).status_code, 302)

    def test_nenhum_perfil_ganha_a_area_sozinho(self):
        from django.contrib.auth.models import Group
        for grupo in Group.objects.all():
            self.assertFalse(grupo.permissions.filter(codename="ver_tarefas").exists(), grupo)

    def test_deslogado_vai_para_o_login(self):
        self.client.logout()
        resposta = self.client.get(reverse("tarefas_abrir"))
        self.assertEqual(resposta.status_code, 302)
        self.assertIn(reverse("login"), resposta["Location"])

    @override_settings(TAREFAS_SSO_SECRET="")
    def test_sem_chave_avisa_e_nao_sai_do_sistema(self):
        resposta = self.client.get(reverse("tarefas_abrir"), follow=True)
        self.assertRedirects(resposta, reverse("equipamento_lista"))
        self.assertContains(resposta, "ainda não foi configurado")

    @override_settings(TAREFAS_SSO_SECRET="curta")
    def test_chave_curta_demais_conta_como_sem_chave(self):
        resposta = self.client.get(reverse("tarefas_abrir"))
        self.assertRedirects(resposta, reverse("equipamento_lista"))


class ApuracaoImpressaoTests(BaseLogada):
    """Lançamento mensal do faturamento por página (PrintWay) de um contrato."""

    def setUp(self):
        super().setUp()
        self.cliente = Cliente.objects.create(nome="FUNDAÇÃO DE BENEFICÊNCIA")
        self.contrato = Contrato.objects.create(
            cliente=self.cliente, valor=Decimal("29400"), data_contrato=date(2026, 1, 1),
        )

    def test_mes_de_referencia_vira_sempre_dia_1(self):
        a = ApuracaoImpressao.objects.create(
            contrato=self.contrato, mes_referencia=date(2026, 11, 17), valor=Decimal("850"),
        )
        self.assertEqual(a.mes_referencia, date(2026, 11, 1))

    def test_nao_deixa_lancar_duas_vezes_o_mesmo_mes_pelo_banco(self):
        ApuracaoImpressao.objects.create(
            contrato=self.contrato, mes_referencia=date(2026, 11, 1), valor=Decimal("850"),
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            ApuracaoImpressao.objects.create(
                contrato=self.contrato, mes_referencia=date(2026, 11, 5), valor=Decimal("900"),
            )

    def test_tela_lanca_edita_e_exclui(self):
        resposta = self.client.post(
            reverse("apuracao_impressao_novo", args=[self.contrato.pk]),
            {"mes_referencia": "2026-11", "valor": "850.00", "observacoes": "180.000 páginas"},
        )
        self.assertRedirects(resposta, reverse("contrato_detalhe", args=[self.contrato.pk]))
        a = self.contrato.apuracoes_impressao.get()
        self.assertEqual(a.mes_referencia, date(2026, 11, 1))
        self.assertEqual(a.valor, Decimal("850.00"))
        self.assertEqual(a.criado_por, self.user)

        resposta = self.client.post(
            reverse("apuracao_impressao_editar", args=[a.pk]),
            {"mes_referencia": "2026-11", "valor": "900.00", "observacoes": "corrigido"},
        )
        self.assertRedirects(resposta, reverse("contrato_detalhe", args=[self.contrato.pk]))
        a.refresh_from_db()
        self.assertEqual(a.valor, Decimal("900.00"))

        resposta = self.client.post(reverse("apuracao_impressao_excluir", args=[a.pk]))
        self.assertRedirects(resposta, reverse("contrato_detalhe", args=[self.contrato.pk]))
        self.assertEqual(self.contrato.apuracoes_impressao.count(), 0)

    def test_tela_recusa_lancar_o_mesmo_mes_duas_vezes(self):
        ApuracaoImpressao.objects.create(
            contrato=self.contrato, mes_referencia=date(2026, 11, 1), valor=Decimal("850"),
        )
        resposta = self.client.post(
            reverse("apuracao_impressao_novo", args=[self.contrato.pk]),
            {"mes_referencia": "2026-11", "valor": "900.00", "observacoes": ""},
        )
        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, "Já existe um lançamento")
        self.assertEqual(self.contrato.apuracoes_impressao.count(), 1)

    def test_contrato_detalhe_mostra_o_total_lancado(self):
        ApuracaoImpressao.objects.create(
            contrato=self.contrato, mes_referencia=date(2026, 10, 1), valor=Decimal("700"),
        )
        ApuracaoImpressao.objects.create(
            contrato=self.contrato, mes_referencia=date(2026, 11, 1), valor=Decimal("850"),
        )
        tela = self.client.get(reverse("contrato_detalhe", args=[self.contrato.pk]))
        self.assertContains(tela, "R$ 1.550,00")

    def test_locacao_aceita_valor_por_pagina_opcional(self):
        impressora = self.impressora
        maquina = Equipamento.objects.create(
            produto=impressora, marca="HP", modelo="M428", numero_patrimonio="9001",
        )
        resposta = self.client.post(
            reverse("locacao_nova", args=[maquina.pk]),
            {
                "cliente": self.cliente.pk, "valor": "0", "valor_por_pagina": "0.05",
                "data_inicio": "2026-11-01", "ativa": "on",
            },
        )
        self.assertRedirects(resposta, reverse("equipamento_detalhe", args=[maquina.pk]))
        locacao = maquina.locacoes.get()
        self.assertEqual(locacao.valor_por_pagina, Decimal("0.0500"))

        ficha = self.client.get(reverse("equipamento_detalhe", args=[maquina.pk]))
        self.assertContains(ficha, "Valor por página")


class EdicaoDeLocacaoTests(BaseLogada):
    """Corrige o valor (e o valor por página) de uma locação já registrada."""

    def setUp(self):
        super().setUp()
        self.cliente = Cliente.objects.create(nome="CLINICA Y")
        self.maquina = Equipamento.objects.get(numero_patrimonio="1002")  # impressora
        self.locacao = Locacao.objects.create(
            equipamento=self.maquina, cliente=self.cliente,
            valor=Decimal("0"), data_inicio=date(2026, 11, 1),
        )

    def test_tela_mostra_o_link_e_atualiza_o_valor(self):
        ficha = self.client.get(reverse("equipamento_detalhe", args=[self.maquina.pk]))
        self.assertContains(ficha, reverse("locacao_editar", args=[self.locacao.pk]))

        resposta = self.client.post(
            reverse("locacao_editar", args=[self.locacao.pk]),
            {"valor": "0", "valor_por_pagina": "0.08", "observacoes": "Cobrada pelo PrintWay"},
        )
        self.assertRedirects(resposta, reverse("equipamento_detalhe", args=[self.maquina.pk]))
        self.locacao.refresh_from_db()
        self.assertEqual(self.locacao.valor_por_pagina, Decimal("0.0800"))
        self.assertEqual(self.locacao.observacoes, "Cobrada pelo PrintWay")

        ficha = self.client.get(reverse("equipamento_detalhe", args=[self.maquina.pk]))
        self.assertContains(ficha, "0,0800")

    def test_nao_muda_cliente_nem_contrato(self):
        outro_cliente = Cliente.objects.create(nome="OUTRO CLIENTE")
        self.client.post(
            reverse("locacao_editar", args=[self.locacao.pk]),
            {
                "valor": "50", "valor_por_pagina": "", "observacoes": "",
                "cliente": outro_cliente.pk,
            },
        )
        self.locacao.refresh_from_db()
        self.assertEqual(self.locacao.cliente, self.cliente)
        self.assertEqual(self.locacao.valor, Decimal("50"))

    def test_exige_permissao(self):
        tecnico = get_user_model().objects.create_user("tec-sem-permissao", password="x")
        self.client.force_login(tecnico)
        self.assertEqual(
            self.client.get(reverse("locacao_editar", args=[self.locacao.pk])).status_code, 403
        )
        self.assertEqual(
            self.client.post(
                reverse("locacao_editar", args=[self.locacao.pk]), {"valor": "999"}
            ).status_code, 403,
        )
        self.locacao.refresh_from_db()
        self.assertEqual(self.locacao.valor, Decimal("0"))


class PerfilFinanceiroEImpressaoTests(BaseLogada):
    """O Financeiro lança e edita faturamento de impressão, mas não exclui."""

    def setUp(self):
        super().setUp()
        from .permissoes import aplica_perfil
        self.fin = get_user_model().objects.create_user("financeiro2", password="x")
        aplica_perfil(self.fin, "financeiro")
        self.cliente = Cliente.objects.create(nome="CLINICA X")
        self.contrato = Contrato.objects.create(cliente=self.cliente, valor=Decimal("1000"))
        self.apuracao = ApuracaoImpressao.objects.create(
            contrato=self.contrato, mes_referencia=date(2026, 11, 1), valor=Decimal("300"),
        )
        self.client.force_login(self.fin)

    def test_lanca_e_edita(self):
        resposta = self.client.post(
            reverse("apuracao_impressao_novo", args=[self.contrato.pk]),
            {"mes_referencia": "2026-12", "valor": "400.00", "observacoes": ""},
        )
        self.assertEqual(resposta.status_code, 302)
        resposta = self.client.post(
            reverse("apuracao_impressao_editar", args=[self.apuracao.pk]),
            {"mes_referencia": "2026-11", "valor": "350.00", "observacoes": ""},
        )
        self.assertEqual(resposta.status_code, 302)

    def test_nao_exclui(self):
        resposta = self.client.post(
            reverse("apuracao_impressao_excluir", args=[self.apuracao.pk])
        )
        self.assertEqual(resposta.status_code, 403)
        self.assertEqual(ApuracaoImpressao.objects.count(), 1)


class ReceitaDeImpressaoNoDashboardTests(BaseLogada):
    """A receita de impressão do painel soma os lançamentos do PrintWay no período."""

    def setUp(self):
        super().setUp()
        from . import dashboard
        self.painel = dashboard
        self.hoje = date(2026, 11, 20)
        self.cliente_a = Cliente.objects.create(nome="HOSPITAL A")
        self.cliente_b = Cliente.objects.create(nome="CLINICA B")
        self.contrato_a = Contrato.objects.create(
            cliente=self.cliente_a, valor=Decimal("1000"), data_contrato=date(2026, 1, 1),
        )
        self.contrato_b = Contrato.objects.create(
            cliente=self.cliente_b, valor=Decimal("0"), data_contrato=date(2026, 1, 1),
        )

    def montar(self, ano=2026, mes=11, cliente=None, ate=None):
        return self.painel.montar((ano, mes), ate, cliente, hoje=self.hoje)

    def test_soma_so_os_lancamentos_dentro_do_periodo(self):
        ApuracaoImpressao.objects.create(
            contrato=self.contrato_a, mes_referencia=date(2026, 11, 1), valor=Decimal("850"),
        )
        ApuracaoImpressao.objects.create(
            contrato=self.contrato_b, mes_referencia=date(2026, 11, 1), valor=Decimal("200"),
        )
        # Fora do período pedido (outubro) — não entra na conta de novembro.
        ApuracaoImpressao.objects.create(
            contrato=self.contrato_a, mes_referencia=date(2026, 10, 1), valor=Decimal("700"),
        )
        d = self.montar(mes=11)
        self.assertEqual(d["impressao"]["valor"], Decimal("1050"))
        self.assertEqual(len(d["impressao"]["linhas"]), 2)

    def test_filtra_por_cliente(self):
        ApuracaoImpressao.objects.create(
            contrato=self.contrato_a, mes_referencia=date(2026, 11, 1), valor=Decimal("850"),
        )
        ApuracaoImpressao.objects.create(
            contrato=self.contrato_b, mes_referencia=date(2026, 11, 1), valor=Decimal("200"),
        )
        d = self.montar(mes=11, cliente=self.cliente_a)
        self.assertEqual(d["impressao"]["valor"], Decimal("850"))

    def test_nao_entra_na_receita_recorrente(self):
        ApuracaoImpressao.objects.create(
            contrato=self.contrato_a, mes_referencia=date(2026, 11, 1), valor=Decimal("850"),
        )
        d = self.montar(mes=11)
        self.assertEqual(d["recorrente"]["valor"], Decimal("1000"))

    def test_tela_do_dashboard_mostra_o_card(self):
        ApuracaoImpressao.objects.create(
            contrato=self.contrato_a, mes_referencia=date(2026, 11, 1), valor=Decimal("850"),
        )
        resposta = self.client.get(reverse("dashboard") + "?mes=2026-11")
        self.assertContains(resposta, "Receita de impressão")
        self.assertContains(resposta, "R$ 850,00")


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class AcessoRegistradoTests(BaseComPerfis):
    """Rastro de LGPD: quem baixou um PDF ou exportou uma planilha de cliente."""

    def setUp(self):
        super().setUp()
        self.contrato = Contrato.objects.create(
            numero="20", cliente=self.cliente, data_contrato="2026-08-01",
            arquivo=_pdf("contrato-20.pdf"),
        )
        self.aditivo = Aditivo.objects.create(
            contrato=self.contrato, numero=1, descricao="Manual",
            data="2026-09-01", arquivo=_pdf("aditivo-1.pdf"),
        )
        # Como no sistema: a locação é que marca o equipamento como Locado.
        Equipamento.objects.filter(numero_patrimonio__in=["1002", "1003"]).update(
            status=Equipamento.Status.LOCADO
        )

    def test_abrir_pdf_de_contrato_registra_acesso(self):
        self.client.get(reverse("contrato_pdf", args=[self.contrato.pk]))
        registro = AcessoRegistrado.objects.get()
        self.assertEqual(registro.usuario, self.user)
        self.assertEqual(registro.acao, AcessoRegistrado.Acao.CONTRATO_PDF)
        self.assertIn("RODOVIÁRIO", registro.descricao)
        self.assertTrue(registro.ip)

    def test_abrir_pdf_de_aditivo_registra_acesso(self):
        self.client.get(reverse("aditivo_pdf", args=[self.aditivo.pk]))
        registro = AcessoRegistrado.objects.get()
        self.assertEqual(registro.acao, AcessoRegistrado.Acao.ADITIVO_PDF)
        self.assertIn("Aditivo 1", registro.descricao)

    def test_exportar_planilha_de_maquinas_locadas_registra_acesso(self):
        self.client.get(reverse("planilha_maquinas_locadas"), {"cliente": self.cliente.pk})
        registro = AcessoRegistrado.objects.get()
        self.assertEqual(registro.acao, AcessoRegistrado.Acao.PLANILHA_MAQUINAS)
        self.assertEqual(registro.descricao, "RODOVIÁRIO")

    def test_exportar_planilha_de_maquinas_locadas_sem_filtro(self):
        self.client.get(reverse("planilha_maquinas_locadas"))
        registro = AcessoRegistrado.objects.get()
        self.assertEqual(registro.descricao, "Todos os clientes")

    def test_exportar_planilha_de_equipamentos_registra_acesso(self):
        self.client.get(reverse("planilha_equipamentos"), {"status": "LOCADO"})
        registro = AcessoRegistrado.objects.get()
        self.assertEqual(registro.acao, AcessoRegistrado.Acao.PLANILHA_EQUIPAMENTOS)
        self.assertEqual(registro.descricao, "Locado")

    def test_exportar_dashboard_excel_registra_acesso(self):
        self.client.get(reverse("dashboard_excel") + "?mes=2026-11")
        registro = AcessoRegistrado.objects.get()
        self.assertEqual(registro.acao, AcessoRegistrado.Acao.DASHBOARD_EXCEL)

    def test_so_o_analista_ve_o_registro_no_admin(self):
        AcessoRegistrado.objects.create(usuario=self.user, acao=AcessoRegistrado.Acao.CONTRATO_PDF)
        lista = reverse("admin:inventario_acessoregistrado_changelist")
        self.assertEqual(self.client.get(lista).status_code, 200)
        self.client.force_login(self.outro_super)
        self.assertEqual(self.client.get(lista).status_code, 403)

    def test_ninguem_cria_edita_ou_apaga_pelo_admin(self):
        registro = AcessoRegistrado.objects.create(
            usuario=self.user, acao=AcessoRegistrado.Acao.CONTRATO_PDF,
        )
        # Nem o Analista: é só pra consulta.
        self.assertEqual(
            self.client.get(reverse("admin:inventario_acessoregistrado_add")).status_code, 403
        )
        # Com permissão de ver mas não de editar, o Django abre a ficha em
        # modo só-leitura (200), sem botão de salvar — não é 403.
        resposta = self.client.get(
            reverse("admin:inventario_acessoregistrado_change", args=[registro.pk])
        )
        self.assertEqual(resposta.status_code, 200)
        self.assertNotContains(resposta, 'name="_save"')
        self.assertEqual(
            self.client.get(
                reverse("admin:inventario_acessoregistrado_delete", args=[registro.pk])
            ).status_code, 403,
        )
