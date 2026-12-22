import re
import unicodedata
from decimal import Decimal

from django import forms
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import UploadedFile
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from .models import (
    Aditivo,
    ApuracaoImpressao,
    Chamado,
    Cliente,
    Contrato,
    Equipamento,
    Fornecedor,
    Locacao,
    Manutencao,
    Produto,
)


def _apenas_digitos(valor):
    return re.sub(r"\D", "", valor or "")


def _formata_cpf(digitos):
    return f"{digitos[0:3]}.{digitos[3:6]}.{digitos[6:9]}-{digitos[9:11]}"


def _formata_cnpj(digitos):
    return f"{digitos[0:2]}.{digitos[2:5]}.{digitos[5:8]}/{digitos[8:12]}-{digitos[12:14]}"


def _formata_telefone(digitos):
    if len(digitos) == 11:
        return f"({digitos[0:2]}) {digitos[2:7]}-{digitos[7:11]}"
    return f"({digitos[0:2]}) {digitos[2:6]}-{digitos[6:10]}"


# Tamanho máximo de cada arquivo enviado (PDF de contrato/aditivo, OS
# digitalizada ou foto). A conta do servidor tem 512 MB no total; uma foto de
# celular fica em 3 a 6 MB e um PDF escaneado em 1 a 2 MB.
LIMITE_ARQUIVO_MB = 10


def _valida_tamanho(arquivo):
    # Só confere o que acabou de chegar: o arquivo que já estava salvo passa
    # direto (e ler o tamanho dele quebraria se sumisse da pasta media).
    if not isinstance(arquivo, UploadedFile):
        return arquivo
    if arquivo.size > LIMITE_ARQUIVO_MB * 1024 * 1024:
        raise forms.ValidationError(
            f"O arquivo tem {arquivo.size / (1024 * 1024):.1f} MB — o limite é "
            f"{LIMITE_ARQUIVO_MB} MB. Diminua a resolução da foto ou do "
            f"escaneamento e tente de novo."
        )
    return arquivo


# Primeiros bytes de cada formato aceito (a "assinatura" do arquivo). Conferir
# só a extensão do nome deixava passar qualquer conteúdo renomeado para
# ".pdf"/".jpg"/etc — renomear um arquivo não muda os bytes dele.
ASSINATURAS_POR_EXTENSAO = {
    ".pdf": (b"%PDF-",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".png": (b"\x89PNG\r\n\x1a\n",),
}

MENSAGEM_CONTEUDO_NAO_BATE = (
    "Este arquivo não parece ser do tipo esperado — o conteúdo não bate com "
    "a extensão do nome. Confira se é o arquivo certo e tente de novo."
)


def _confere_conteudo(arquivo, extensao):
    """O começo do arquivo é mesmo da extensão que ele diz ter?

    Mesma regra do `_valida_tamanho`: só confere o que acabou de chegar. Sem
    assinatura cadastrada para a extensão, deixa passar.
    """
    if not isinstance(arquivo, UploadedFile):
        return True
    assinaturas = ASSINATURAS_POR_EXTENSAO.get(extensao)
    if not assinaturas:
        return True
    inicio = arquivo.read(8)
    arquivo.seek(0)
    return any(inicio.startswith(a) for a in assinaturas)


class _ArquivoAtual:
    """O arquivo já anexado, como o widget de upload o mostra.

    Mesmo texto de sempre (o caminho do arquivo); só o endereço do link muda.
    """

    def __init__(self, arquivo, url):
        self.arquivo = arquivo
        self.url = url

    def __str__(self):
        return str(self.arquivo)


class LinkProtegidoMixin:
    """Faz o "Atualmente: arquivo.pdf" do campo de upload abrir pela view
    que confere a permissão, e não por /media/.

    O Django monta esse link com o endereço público do arquivo (/media/...),
    que o servidor não entrega mais — a pasta media só sai pelo Django, depois
    da checagem de login e de permissão. Sem a troca o link dava 404; antes
    de a pasta ser fechada, ele abria o PDF para qualquer um.

    Quem define o endereço é `protege_arquivo()`, porque ele depende do
    registro que está sendo editado.
    """

    url_protegida = None

    def get_context(self, name, value, attrs):
        contexto = super().get_context(name, value, attrs)
        if contexto["widget"]["is_initial"] and self.url_protegida:
            contexto["widget"]["value"] = _ArquivoAtual(value, self.url_protegida)
        return contexto


class ArquivoProtegidoInput(LinkProtegidoMixin, forms.ClearableFileInput):
    pass


def protege_arquivo(form, campo, rota):
    """Aponta o link do arquivo atual de `campo` para a view `rota`."""
    instancia = form.instance
    if campo in form.fields and instancia.pk and getattr(instancia, campo):
        form.fields[campo].widget.url_protegida = reverse(rota, args=[instancia.pk])


class BootstrapFormMixin:
    """Aplica classes do Bootstrap automaticamente a todos os campos."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, (forms.CheckboxInput,)):
                widget.attrs.setdefault("class", "form-check-input")
            elif isinstance(widget, forms.Select):
                widget.attrs.setdefault("class", "form-select")
            else:
                widget.attrs.setdefault("class", "form-control")


class ProdutoForm(BootstrapFormMixin, forms.ModelForm):
    """Cadastro rápido de um produto novo — só o nome."""

    class Meta:
        model = Produto
        fields = ["nome"]
        widgets = {
            "nome": forms.TextInput(
                attrs={"placeholder": "Ex.: Projetor, Servidor, Nobreak...",
                       "autofocus": "autofocus"}
            ),
        }

    def clean_nome(self):
        nome = (self.cleaned_data.get("nome") or "").strip()
        if not nome:
            raise forms.ValidationError("Escreva o nome do produto.")
        # Evita "impressora" virar um produto separado de "Impressora"
        existente = Produto.objects.filter(nome__iexact=nome).first()
        if existente and existente.pk != self.instance.pk:
            raise forms.ValidationError(
                f'O produto "{existente.nome}" já existe na lista.'
            )
        return nome

    def save(self, commit=True):
        produto = super().save(commit=False)
        # Produto novo entra no fim da lista
        ultimo = Produto.objects.order_by("-ordem").first()
        produto.ordem = (ultimo.ordem + 10) if ultimo else 10
        if commit:
            produto.save()
        return produto


class EquipamentoMaiusculasMixin:
    """Textos do equipamento em maiúsculas, na tela do sistema e no /admin/.

    O maiusculas.js converte enquanto se digita ou cola; aqui é a garantia
    do servidor, que vale mesmo sem JavaScript. O autocapitalize é para o
    teclado virtual do celular: lá a composição por palavra só avisa o
    JavaScript no fim da palavra, então sem isto o campo parecia minúsculo
    enquanto se digitava, como se o Caps não estivesse ativo.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for nome in Equipamento.CAMPOS_MAIUSCULOS:
            if nome in self.fields:
                self.fields[nome].widget.attrs["data-maiusculas"] = ""
                self.fields[nome].widget.attrs["autocapitalize"] = "characters"

    def clean(self):
        dados = super().clean()
        for nome in Equipamento.CAMPOS_MAIUSCULOS:
            if dados.get(nome):
                dados[nome] = dados[nome].upper()
        # O unique do banco diferencia "a10" de "A10": sem isto, repetir o
        # INF de uma máquina antiga em minúsculas passaria como novo.
        inf = dados.get("numero_patrimonio")
        if inf and Equipamento.objects.filter(
            numero_patrimonio__iexact=inf
        ).exclude(pk=self.instance.pk).exists():
            self.add_error(
                "numero_patrimonio", "Equipamento com este INF já existe."
            )
        return dados


class EquipamentoForm(EquipamentoMaiusculasMixin, BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Equipamento
        fields = [
            "produto",
            "marca", "modelo", "numero_serie", "numero_patrimonio",
            "processador", "memoria_ram", "armazenamento",
            "valor_compra", "data_aquisicao", "fornecedor",
            "local", "setor", "status", "observacoes",
        ]
        widgets = {
            "data_aquisicao": forms.DateInput(
                attrs={"type": "date"}, format="%Y-%m-%d"
            ),
            "observacoes": forms.Textarea(attrs={"rows": 3}),
            "processador": forms.TextInput(
                attrs={"placeholder": "Ex.: Intel Core i5-10500"}
            ),
            "memoria_ram": forms.TextInput(attrs={"placeholder": "Ex.: 8 GB DDR4"}),
            "armazenamento": forms.TextInput(attrs={"placeholder": "Ex.: SSD 256 GB"}),
        }

    # Campos que só aparecem quando o produto pede configuração
    CAMPOS_CONFIGURACAO = ["processador", "memoria_ram", "armazenamento"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["produto"].queryset = Produto.objects.filter(ativo=True)
        self.fields["produto"].required = True
        self.fields["produto"].empty_label = "— escolha o produto —"

    def clean(self):
        dados = super().clean()
        produto = dados.get("produto")
        # Se o produto não pede configuração, não guarda lixo nesses campos
        if produto and not produto.pede_configuracao:
            for campo in self.CAMPOS_CONFIGURACAO:
                dados[campo] = ""
        confere_status_de_maquina_locada(self, dados)
        return dados


def confere_status_de_maquina_locada(form, dados):
    """Máquina locada não vira "Disponível" nem "Baixado" pela edição.

    A locação continuaria ativa, e a máquina "disponível" entraria no aditivo
    de outro cliente, ficando locada para dois ao mesmo tempo. Quem libera a
    máquina é a devolução, na ficha do equipamento. Vale para a tela do
    sistema e para o /admin/.
    """
    status = dados.get("status")
    locacao = form.instance.locacao_ativa if form.instance.pk else None
    if locacao and status in (
        Equipamento.Status.DISPONIVEL, Equipamento.Status.BAIXADO
    ):
        form.add_error(
            "status",
            f"Este equipamento está locado para {locacao.cliente}. "
            f"Registre a devolução na ficha do equipamento antes de "
            f"mudar a situação para {Equipamento.Status(status).label}.",
        )


class ManutencaoForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Manutencao
        fields = ["data", "descricao", "custo", "tecnico"]
        widgets = {
            "data": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "descricao": forms.Textarea(attrs={"rows": 3}),
        }


class ContratoSelect(forms.Select):
    """Select de contratos que marca cada opção com o cliente dono.

    O `data-cliente` é o que permite a tela mostrar só os contratos do
    cliente escolhido na locação.
    """

    def create_option(self, name, value, label, selected, index,
                      subindex=None, attrs=None):
        opcao = super().create_option(
            name, value, label, selected, index, subindex, attrs
        )
        contrato = getattr(value, "instance", None)
        if contrato is not None:
            opcao["attrs"]["data-cliente"] = contrato.cliente_id or ""
        return opcao


class ContratoChoiceField(forms.ModelChoiceField):
    """Mostra o contrato de um jeito reconhecível: cliente e data."""

    widget = ContratoSelect

    def label_from_instance(self, obj):
        return obj.identificacao


def contratos_disponiveis():
    # Contrato cancelado não recebe máquina nova.
    return Contrato.objects.select_related("cliente").filter(
        data_cancelamento__isnull=True
    )


class LocacaoForm(BootstrapFormMixin, forms.ModelForm):
    contrato = ContratoChoiceField(
        queryset=Contrato.objects.none(),
        required=False,
        label="Contrato",
        empty_label="— sem contrato por enquanto —",
        help_text="Escolha um contrato que já existe para este cliente. "
                  "Um mesmo contrato pode ter várias máquinas.",
    )

    class Meta:
        model = Locacao
        fields = [
            "cliente", "contrato", "valor", "valor_por_pagina",
            "data_inicio", "data_fim", "ativa", "observacoes",
        ]
        widgets = {
            "valor_por_pagina": forms.NumberInput(attrs={"step": "0.0001", "min": "0"}),
            "data_inicio": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "data_fim": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "observacoes": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["contrato"].queryset = contratos_disponiveis()

    def clean(self):
        dados = super().clean()
        cliente = dados.get("cliente")
        contrato = dados.get("contrato")
        # Trava de segurança: não deixa pendurar a locação no contrato de outro cliente
        if contrato and cliente and contrato.cliente_id:
            if contrato.cliente_id != cliente.pk:
                self.add_error(
                    "contrato",
                    f'O contrato "{contrato.identificacao}" é do cliente '
                    f'"{contrato.cliente}". Escolha um contrato de {cliente} '
                    f'ou deixe em branco para anexar depois.',
                )
        return dados


class LocacaoEdicaoForm(BootstrapFormMixin, forms.ModelForm):
    """Corrige o valor de uma locação já registrada.

    Não mexe em cliente, contrato ou datas: trocar de contrato já tem sua
    própria tela (`locacao_vincular_contrato`) e devolver a máquina também
    (`locacao_encerrar`). Aqui é só para corrigir o valor ou o valor por
    página — por exemplo, numa impressora que passou a ser cobrada pelo
    PrintWay depois de já estar instalada.
    """

    class Meta:
        model = Locacao
        fields = ["valor", "valor_por_pagina", "observacoes"]
        widgets = {
            "valor_por_pagina": forms.NumberInput(attrs={"step": "0.0001", "min": "0"}),
            "observacoes": forms.Textarea(attrs={"rows": 2}),
        }


class ValorEmLoteForm(forms.Form):
    """O valor único que vai ser aplicado às máquinas marcadas.

    Num contrato é comum a frota inteira sair pelo mesmo preço; digitar
    máquina por máquina era o trabalho que a edição em lote tira.
    """

    valor = forms.DecimalField(
        label="Aplicar este valor", max_digits=12, decimal_places=2,
        min_value=Decimal("0"),
        widget=forms.NumberInput(attrs={
            "class": "form-control", "step": "0.01", "min": "0",
            "placeholder": "Ex.: 250,00",
        }),
        error_messages={
            "required": "Digite o valor da locação.",
            "invalid": "Valor inválido — use números, ex.: 250.00",
            "min_value": "O valor da locação não pode ser negativo.",
        },
    )


class FornecedorForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Fornecedor
        fields = ["nome", "cnpj", "telefone", "email", "observacoes"]
        widgets = {
            "cnpj": forms.TextInput(attrs={
                "data-mascara": "cnpj",
                "inputmode": "numeric",
                "autocomplete": "off",
                "placeholder": "00.000.000/0000-00",
            }),
            "telefone": forms.TextInput(attrs={
                "data-mascara": "telefone",
                "inputmode": "numeric",
                "autocomplete": "off",
                "placeholder": "(00) 00000-0000",
            }),
            "observacoes": forms.Textarea(attrs={"rows": 2}),
        }

    def clean_cnpj(self):
        valor = (self.cleaned_data.get("cnpj") or "").strip()
        if not valor:
            return valor
        digitos = _apenas_digitos(valor)
        if len(digitos) != 14:
            raise forms.ValidationError("Digite um CNPJ com 14 números.")
        return _formata_cnpj(digitos)

    def clean_telefone(self):
        valor = (self.cleaned_data.get("telefone") or "").strip()
        if not valor:
            return valor
        digitos = _apenas_digitos(valor)
        if len(digitos) not in (10, 11):
            raise forms.ValidationError(
                "Digite um telefone com DDD (10 ou 11 números)."
            )
        return _formata_telefone(digitos)


def _nome_comparavel(nome):
    """ "Hospital Renascença Ltda." → "hospital renascenca ltda" """
    sem_acento = unicodedata.normalize("NFKD", nome or "")
    sem_acento = "".join(c for c in sem_acento if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^\w]+", " ", sem_acento.casefold()).split())


def _nomes_parecidos(a, b):
    """Iguais, ou um contido no outro como palavras inteiras.

    Pega "GUIMA" × "GUIMA MOTOS" e "RENASCENÇA" × "HOSPITAL RENASCENÇA",
    mas não "ANA" × "SANTANA". Nome curto demais (até 2 letras) não conta.
    """
    a, b = _nome_comparavel(a), _nome_comparavel(b)
    curto, longo = sorted((a, b), key=len)
    if len(curto) < 3:
        return False
    return f" {curto} " in f" {longo} "


class ClienteForm(BootstrapFormMixin, forms.ModelForm):
    """Cadastro do cliente, com aviso de possível duplicado.

    Mesmo CNPJ ou nome parecido com um cliente que já existe não é barrado —
    há casos legítimos, como GUIMA e GUIMA MOTOS: mesma empresa, contratos e
    centros de custo diferentes. O formulário só para uma vez, mostra os
    parecidos e pede que a pessoa marque que é mesmo outro cadastro.
    """

    confirmar_parecido = forms.BooleanField(
        required=False,
        label="É outro cadastro mesmo (outro contrato ou centro de custo). Salvar assim mesmo.",
    )

    class Meta:
        model = Cliente
        fields = ["nome", "documento", "telefone", "email", "endereco", "observacoes"]
        widgets = {
            "documento": forms.TextInput(attrs={
                "data-mascara": "documento",
                "inputmode": "numeric",
                "autocomplete": "off",
                "placeholder": "CPF ou CNPJ — só números",
            }),
            "telefone": forms.TextInput(attrs={
                "data-mascara": "telefone",
                "inputmode": "numeric",
                "autocomplete": "off",
                "placeholder": "(00) 00000-0000",
            }),
            "observacoes": forms.Textarea(attrs={"rows": 2}),
        }

    def clean_documento(self):
        valor = (self.cleaned_data.get("documento") or "").strip()
        if not valor:
            return valor
        digitos = _apenas_digitos(valor)
        if len(digitos) == 11:
            return _formata_cpf(digitos)
        if len(digitos) == 14:
            return _formata_cnpj(digitos)
        raise forms.ValidationError(
            "Digite um CPF (11 números) ou um CNPJ (14 números)."
        )

    def clean_telefone(self):
        valor = (self.cleaned_data.get("telefone") or "").strip()
        if not valor:
            return valor
        digitos = _apenas_digitos(valor)
        if len(digitos) not in (10, 11):
            raise forms.ValidationError(
                "Digite um telefone com DDD (10 ou 11 números)."
            )
        return _formata_telefone(digitos)

    def clean(self):
        dados = super().clean()
        self.parecidos = []
        nome = dados.get("nome")
        if not nome or "documento" in self.errors:
            return dados
        # Editar o telefone de um cliente que já foi confirmado não pede de novo
        if self.instance.pk and not {"nome", "documento"} & set(self.changed_data):
            return dados

        documento = _apenas_digitos(dados.get("documento"))
        for outro in Cliente.objects.exclude(pk=self.instance.pk).order_by("nome"):
            mesmo_doc = documento and _apenas_digitos(outro.documento) == documento
            if mesmo_doc or _nomes_parecidos(nome, outro.nome):
                self.parecidos.append((outro, "mesmo CPF/CNPJ" if mesmo_doc else "nome parecido"))

        if self.parecidos and not dados.get("confirmar_parecido"):
            raise forms.ValidationError(
                "Já existe cliente parecido. Confira a lista abaixo antes de salvar."
            )
        return dados


class CancelamentoContratoForm(BootstrapFormMixin, forms.Form):
    data_cancelamento = forms.DateField(
        label="Data do cancelamento", initial=timezone.localdate,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        error_messages={"required": "Informe a data do cancelamento."},
    )
    motivo = forms.CharField(
        label="Motivo do cancelamento",
        widget=forms.Textarea(attrs={"rows": 3}),
        error_messages={"required": "Escreva o motivo do cancelamento."},
    )

    def clean_motivo(self):
        motivo = self.cleaned_data["motivo"].strip()
        if not motivo:
            raise forms.ValidationError("Escreva o motivo do cancelamento.")
        return motivo


class ContratoForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Contrato
        fields = [
            "titulo", "cliente", "data_contrato",
            "valor", "arquivo", "observacoes",
        ]
        widgets = {
            "data_contrato": forms.DateInput(
                attrs={"type": "date"}, format="%Y-%m-%d"
            ),
            "observacoes": forms.Textarea(attrs={"rows": 2}),
            "arquivo": ArquivoProtegidoInput,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        protege_arquivo(self, "arquivo", "contrato_pdf")

    def clean_arquivo(self):
        arquivo = self.cleaned_data.get("arquivo")
        if arquivo and getattr(arquivo, "name", ""):
            if not arquivo.name.lower().endswith(".pdf"):
                raise forms.ValidationError("O contrato precisa estar em PDF (.pdf).")
            if not _confere_conteudo(arquivo, ".pdf"):
                raise forms.ValidationError(MENSAGEM_CONTEUDO_NAO_BATE)
        return _valida_tamanho(arquivo)


def exige_novo_valor(form):
    form.fields["valor"].required = True
    form.fields["valor"].error_messages["required"] = (
        "Informe o novo valor mensal do contrato. Se não mudou, repita o valor atual."
    )


class AditivoForm(BootstrapFormMixin, forms.ModelForm):
    """Registra o aditivo e, quando for Adição, já inclui as máquinas marcadas.

    `valor` é o **novo valor mensal do contrato** e é obrigatório (a view
    já abre com o valor atual preenchido). `descricao` sai sozinha quando
    há máquinas marcadas. Cada máquina marcada tem seu próprio campo de
    valor no template (`valor_equip_<id>`, lido direto do POST na view, não
    é campo deste form): é o valor da locação daquela máquina, guardado na
    ficha dela, e não mexe no valor do contrato.
    """

    equipamentos = forms.ModelMultipleChoiceField(
        queryset=Equipamento.objects.none(),
        required=False,
        label="Máquinas incluídas neste aditivo",
        widget=forms.CheckboxSelectMultiple,
        help_text="Só aparecem as máquinas com status Disponível — as demais já "
                  "estão locadas, em manutenção ou baixadas.",
    )

    class Meta:
        model = Aditivo
        fields = ["tipo", "descricao", "valor", "data", "arquivo", "observacoes"]
        widgets = {
            "data": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "observacoes": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Disponível de verdade: status certo E nenhuma locação ativa. O status
        # sozinho já deixou passar máquina que ainda estava com outro cliente.
        self.fields["equipamentos"].queryset = (
            Equipamento.objects.filter(status=Equipamento.Status.DISPONIVEL)
            .exclude(locacoes__ativa=True)
            .select_related("produto")
            .order_by("numero_patrimonio")
        )
        # O mixin bootstrap marca todo campo fora de select/checkbox único como
        # "form-control"; aqui é uma lista de checkboxes, então corrige a classe.
        self.fields["equipamentos"].widget.attrs["class"] = "form-check-input"
        # Preenchida automaticamente quando há máquinas marcadas (ver clean()).
        self.fields["descricao"].required = False
        exige_novo_valor(self)

    def clean_arquivo(self):
        arquivo = self.cleaned_data.get("arquivo")
        if arquivo and getattr(arquivo, "name", ""):
            if not arquivo.name.lower().endswith(".pdf"):
                raise forms.ValidationError("O aditivo precisa estar em PDF (.pdf).")
            if not _confere_conteudo(arquivo, ".pdf"):
                raise forms.ValidationError(MENSAGEM_CONTEUDO_NAO_BATE)
        return _valida_tamanho(arquivo)

    def clean(self):
        dados = super().clean()
        equipamentos = dados.get("equipamentos")
        if not equipamentos and not dados.get("descricao"):
            self.add_error(
                "descricao",
                "Marque ao menos uma máquina disponível acima, ou descreva a "
                "alteração manualmente (é o caso de uma Remoção, por exemplo).",
            )
        return dados


class AditivoEdicaoForm(BootstrapFormMixin, forms.ModelForm):
    """Corrige um aditivo já registrado — só os dados do registro.

    Não mexe nas máquinas: incluir ou tirar máquina continua sendo pelo
    aditivo novo e pela exclusão do último aditivo, que cuidam das locações
    e do status de cada equipamento. O número também não muda, para não
    furar a sequência do contrato.

    Quando o aditivo incluiu máquinas, o tipo (Adição) fica travado: mudar
    só aqui deixaria o registro dizendo uma coisa e as locações outra. O
    novo valor mensal do contrato pode ser corrigido normalmente.
    """

    class Meta:
        model = Aditivo
        fields = ["tipo", "descricao", "valor", "data", "arquivo", "observacoes"]
        widgets = {
            "data": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "observacoes": forms.Textarea(attrs={"rows": 2}),
            "arquivo": ArquivoProtegidoInput,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        protege_arquivo(self, "arquivo", "aditivo_pdf")
        exige_novo_valor(self)
        if self.instance.pk and self.instance.locacoes.exists():
            self.fields["tipo"].disabled = True

    def clean_arquivo(self):
        arquivo = self.cleaned_data.get("arquivo")
        if arquivo and getattr(arquivo, "name", ""):
            if not arquivo.name.lower().endswith(".pdf"):
                raise forms.ValidationError("O aditivo precisa estar em PDF (.pdf).")
            if not _confere_conteudo(arquivo, ".pdf"):
                raise forms.ValidationError(MENSAGEM_CONTEUDO_NAO_BATE)
        return _valida_tamanho(arquivo)


class ApuracaoImpressaoForm(BootstrapFormMixin, forms.ModelForm):
    """Lançamento mensal do que o PrintWay apurou para um contrato de impressão."""

    class Meta:
        model = ApuracaoImpressao
        fields = ["mes_referencia", "valor", "observacoes"]
        widgets = {
            "mes_referencia": forms.DateInput(
                attrs={"type": "month"}, format="%Y-%m",
            ),
            "observacoes": forms.Textarea(attrs={
                "rows": 2,
                "placeholder": "Ex.: 180.000 páginas impressas, ou excedente de "
                               "12.000 páginas sobre a franquia.",
            }),
        }

    def __init__(self, *args, contrato=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["mes_referencia"].input_formats = ["%Y-%m"]
        # Passado pela view (contrato da URL, ou o da própria instância numa
        # edição) — não é campo do formulário, só serve para a trava abaixo.
        self.contrato = contrato or getattr(self.instance, "contrato", None)

    def clean_mes_referencia(self):
        mes = self.cleaned_data.get("mes_referencia")
        return mes.replace(day=1) if mes else mes

    def clean(self):
        dados = super().clean()
        mes = dados.get("mes_referencia")
        if mes and self.contrato:
            ja_existe = ApuracaoImpressao.objects.filter(
                contrato=self.contrato, mes_referencia=mes,
            ).exclude(pk=self.instance.pk)
            if ja_existe.exists():
                self.add_error(
                    "mes_referencia",
                    "Já existe um lançamento para este contrato neste mês. "
                    "Edite o lançamento existente em vez de criar outro.",
                )
        return dados


class EquipamentoSelect(forms.Select):
    """Select de máquinas que marca cada opção com o cliente dono.

    O `data-cliente` é o que permite a tela mostrar só as máquinas do cliente
    escolhido — mesma ideia do select de contratos da locação.
    """

    def create_option(self, name, value, label, selected, index,
                      subindex=None, attrs=None):
        opcao = super().create_option(
            name, value, label, selected, index, subindex, attrs
        )
        equipamento = getattr(value, "instance", None)
        if equipamento is not None:
            locacao = equipamento.locacao_ativa
            opcao["attrs"]["data-cliente"] = locacao.cliente_id if locacao else ""
        return opcao


class EquipamentoChoiceField(forms.ModelChoiceField):
    """Mostra a máquina do jeito que a recepção reconhece: INF + modelo."""

    widget = EquipamentoSelect

    def label_from_instance(self, obj):
        produto = f"{obj.produto} — " if obj.produto else ""
        return f"INF-{obj.numero_patrimonio} — {produto}{obj.marca} {obj.modelo}"


def maquinas_com_cliente():
    """As máquinas que estão locadas para algum cliente hoje.

    O chamado é sempre da máquina de um cliente, então a lista sai daqui:
    equipamento com locação **ativa**. Máquina sem locação não aparece.
    """
    return (
        Equipamento.objects
        .filter(locacoes__ativa=True)
        .select_related("produto")
        .distinct()
        .order_by("numero_patrimonio")
    )


class ChamadoAberturaForm(BootstrapFormMixin, forms.ModelForm):
    """O que a recepção preenche ao abrir o chamado.

    A ordem dos campos é a ordem de preenchimento: **primeiro o cliente**, e
    só então a máquina — a lista de máquinas mostra apenas as daquele cliente.
    A data e a hora de abertura não estão aqui de propósito: quem grava é o
    sistema, no momento em que o chamado é salvo.
    """

    equipamento = EquipamentoChoiceField(
        queryset=Equipamento.objects.none(),
        label="Máquina",
        empty_label="— escolha o cliente primeiro —",
    )

    class Meta:
        model = Chamado
        fields = [
            "cliente", "equipamento", "prioridade",
            "descricao", "tecnico", "solicitante",
        ]
        widgets = {
            "descricao": forms.Textarea(
                attrs={"rows": 4,
                       "placeholder": "Ex.: computador não liga; trocar toner..."}
            ),
            "solicitante": forms.TextInput(
                attrs={"placeholder": "Ex.: Maria, do faturamento"}
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Só clientes que têm ao menos uma máquina locada — escolher um cliente
        # sem máquina só levaria a uma lista vazia na linha de baixo.
        self.fields["cliente"].queryset = (
            Cliente.objects.filter(locacoes__ativa=True).distinct().order_by("nome")
        )
        self.fields["cliente"].required = True
        self.fields["cliente"].empty_label = "— escolha o cliente —"

        self.fields["equipamento"].queryset = maquinas_com_cliente()

        self.fields["tecnico"].queryset = (
            get_user_model().objects.filter(is_active=True).order_by("username")
        )
        self.fields["tecnico"].required = True
        self.fields["tecnico"].empty_label = "— escolha o técnico —"

    def clean(self):
        dados = super().clean()
        cliente = dados.get("cliente")
        equipamento = dados.get("equipamento")

        # Trava de segurança: a máquina precisa estar mesmo com aquele cliente,
        # senão dava para burlar a lista mexendo no HTML da página.
        if cliente and equipamento:
            locacao = equipamento.locacao_ativa
            if not locacao or locacao.cliente_id != cliente.pk:
                dono = locacao.cliente if locacao else None
                self.add_error(
                    "equipamento",
                    f"A máquina INF-{equipamento.numero_patrimonio} não está "
                    f"locada para {cliente}"
                    + (f" — ela está com {dono}." if dono else "."),
                )
        return dados


class ChamadoEdicaoForm(BootstrapFormMixin, forms.ModelForm):
    """Corrige o que a recepção preencheu ao abrir o chamado.

    A máquina entra aqui para corrigir o caso de o operador ter escolhido a
    errada na abertura. Vale a mesma trava de segurança da abertura: a
    máquina escolhida precisa estar mesmo locada para o cliente do chamado.
    O número impresso na folha (nº da OS) continua o mesmo — ele é o `pk`,
    não muda com a edição.
    """

    equipamento = EquipamentoChoiceField(
        queryset=Equipamento.objects.none(),
        label="Máquina",
    )

    class Meta:
        model = Chamado
        fields = [
            "cliente", "equipamento", "prioridade",
            "descricao", "tecnico", "solicitante",
        ]
        widgets = {
            "descricao": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["cliente"].queryset = Cliente.objects.order_by("nome")
        self.fields["cliente"].required = True
        self.fields["cliente"].empty_label = "— escolha o cliente —"
        # A máquina já escolhida continua na lista mesmo que a locação tenha
        # acabado depois — senão o formulário não salvaria sem trocá-la.
        self.fields["equipamento"].queryset = Equipamento.objects.filter(
            Q(locacoes__ativa=True) | Q(pk=self.instance.equipamento_id)
        ).select_related("produto").distinct().order_by("numero_patrimonio")
        # O técnico já designado continua na lista mesmo que tenha sido
        # desativado depois — senão o formulário não salvaria sem trocá-lo.
        self.fields["tecnico"].queryset = get_user_model().objects.filter(
            Q(is_active=True) | Q(pk=self.instance.tecnico_id)
        ).order_by("username")
        self.fields["tecnico"].required = True
        self.fields["tecnico"].empty_label = "— escolha o técnico —"

    def clean(self):
        dados = super().clean()
        cliente = dados.get("cliente")
        equipamento = dados.get("equipamento")

        # Só reexige a locação ativa quando cliente ou máquina de fato mudam
        # — chamado antigo cuja locação já terminou continua editável nos
        # outros campos sem precisar corrigir essa dupla.
        mudou = (
            (equipamento and equipamento.pk != self.instance.equipamento_id)
            or (cliente and cliente.pk != self.instance.cliente_id)
        )
        if mudou and cliente and equipamento:
            locacao = equipamento.locacao_ativa
            if not locacao or locacao.cliente_id != cliente.pk:
                dono = locacao.cliente if locacao else None
                self.add_error(
                    "equipamento",
                    f"A máquina INF-{equipamento.numero_patrimonio} não está "
                    f"locada para {cliente}"
                    + (f" — ela está com {dono}." if dono else "."),
                )
        return dados


# Formatos aceitos na digitalização da OS: o scanner da recepção costuma
# entregar PDF, mas foto do celular resolve quando o scanner está ocupado.
EXTENSOES_OS = (".pdf", ".jpg", ".jpeg", ".png")


def _valida_arquivo_os(arquivo):
    nome = getattr(arquivo, "name", "") if arquivo else ""
    if nome:
        nome = nome.lower()
        if not nome.endswith(EXTENSOES_OS):
            raise forms.ValidationError(
                "A OS digitalizada precisa ser PDF, JPG ou PNG."
            )
    arquivo = _valida_tamanho(arquivo)
    if nome:
        extensao = next(e for e in EXTENSOES_OS if nome.endswith(e))
        if not _confere_conteudo(arquivo, extensao):
            raise forms.ValidationError(MENSAGEM_CONTEUDO_NAO_BATE)
    return arquivo


class ChamadoEncerramentoForm(BootstrapFormMixin, forms.ModelForm):
    """O que o técnico passa da OS física para o sistema ao encerrar.

    Os campos são os mesmos da folha impressa, na mesma ordem: o que foi
    feito, se trocou peça, qual peça, observações e a folha digitalizada.
    """

    class Meta:
        model = Chamado
        fields = [
            "realizado", "houve_troca_peca", "peca_substituida",
            "observacoes", "arquivo_os",
        ]
        widgets = {
            "realizado": forms.Textarea(
                attrs={"rows": 5,
                       "placeholder": "Descreva o que foi feito no atendimento."}
            ),
            "peca_substituida": forms.TextInput(
                attrs={"placeholder": "Ex.: Fonte 500W, Toner preto, SSD 240 GB"}
            ),
            "observacoes": forms.Textarea(
                attrs={"rows": 3,
                       "placeholder": "Outras observações pertinentes (opcional)."}
            ),
            "arquivo_os": ArquivoProtegidoInput,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        protege_arquivo(self, "arquivo_os", "chamado_arquivo")

    def clean_realizado(self):
        texto = (self.cleaned_data.get("realizado") or "").strip()
        if not texto:
            raise forms.ValidationError(
                "Escreva o que foi realizado antes de encerrar o chamado."
            )
        return texto

    def clean_arquivo_os(self):
        return _valida_arquivo_os(self.cleaned_data.get("arquivo_os"))

    def clean(self):
        dados = super().clean()
        # "Sim, trocou peça" sem dizer qual peça não serve de comprovante —
        # é justamente essa informação que a OS física pede.
        if dados.get("houve_troca_peca") and not (dados.get("peca_substituida") or "").strip():
            self.add_error(
                "peca_substituida",
                "Diga qual peça foi substituída.",
            )
        # Peça escrita com o "houve troca" desmarcado é quase sempre esquecimento
        # de marcar a caixinha — melhor marcar do que perder o dado.
        if dados.get("peca_substituida") and not dados.get("houve_troca_peca"):
            dados["houve_troca_peca"] = True
        return dados


class ChamadoCancelamentoForm(BootstrapFormMixin, forms.ModelForm):
    """Cancela o chamado — para quando não havia necessidade de atendimento.

    O motivo é obrigatório: fica gravado na ficha como justificativa de por
    que a OS foi cancelada sem passar pela área técnica.
    """

    class Meta:
        model = Chamado
        fields = ["motivo_cancelamento"]
        widgets = {
            "motivo_cancelamento": forms.Textarea(
                attrs={"rows": 3,
                       "placeholder": "Por que este chamado não precisa de atendimento?"}
            ),
        }

    def clean_motivo_cancelamento(self):
        texto = (self.cleaned_data.get("motivo_cancelamento") or "").strip()
        if not texto:
            raise forms.ValidationError(
                "Diga o motivo antes de cancelar o chamado."
            )
        return texto


class ChamadoAnexoForm(BootstrapFormMixin, forms.ModelForm):
    """Anexa (ou troca) a OS digitalizada, inclusive depois do encerramento.

    Existe separado do encerramento porque nem sempre a folha assinada é
    digitalizada na hora — o scanner pode estar ocupado, e a OS não deve
    ficar travada esperando por isso.
    """

    class Meta:
        model = Chamado
        fields = ["arquivo_os"]
        widgets = {"arquivo_os": ArquivoProtegidoInput}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        protege_arquivo(self, "arquivo_os", "chamado_arquivo")

    def clean_arquivo_os(self):
        arquivo = _valida_arquivo_os(self.cleaned_data.get("arquivo_os"))
        if not arquivo:
            raise forms.ValidationError("Escolha o arquivo digitalizado.")
        return arquivo
