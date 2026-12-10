"""Views de pdfs (extraído de views.py)."""

import os
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404

from ._comuns import _registra_acesso

from ..models import (
    AcessoRegistrado,
    Aditivo,
    Contrato,
)

from ..permissoes import (
    VER_PDFS,
    exige_area,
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
