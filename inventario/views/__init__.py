"""Pacote de views do StockLink — era um único views.py; dividido por
área para ficar mais fácil achar e alterar código (ver varredura de
arquitetura). Reexporta tudo daqui para o resto do projeto continuar
usando `from . import views` e `views.nome_da_view` sem mudar nada.
"""

from ._comuns import (
    _chamados_visiveis,
    _chave_alfabetica,
    _entrega_planilha,
    _equipamentos_filtrados,
    _ids_que_batem_com_a_busca,
    _registra_acesso,
    registrar_movimentacao,
)
from .equipamentos import (
    INTERVALO_ENTRE_MARCAS,
    PRIMEIRA_MARCA_DE_CADASTRO,
    comemorar_marca_de_cadastro,
    contexto_equipamento_form,
    equipamento_detalhe,
    equipamento_editar,
    equipamento_excluir,
    equipamento_lista,
    equipamento_novo,
    locacao_editar,
    locacao_encerrar,
    locacao_nova,
    locacao_vincular_contrato,
    manutencao_nova,
    marca_de_cadastro_atingida,
    produto_novo,
)
from .clientes import (
    _vinculos_do_cliente,
    cliente_detalhe,
    cliente_editar,
    cliente_excluir,
    cliente_lista,
    cliente_novo,
    fornecedor_editar,
    fornecedor_excluir,
    fornecedor_lista,
    fornecedor_novo,
)
from .contratos import (
    ORDENS_CONTRATO,
    _reais,
    aditivo_editar,
    aditivo_excluir,
    aditivo_novo,
    apuracao_impressao_editar,
    apuracao_impressao_excluir,
    apuracao_impressao_novo,
    contrato_cancelar,
    contrato_detalhe,
    contrato_editar,
    contrato_excluir,
    contrato_lista,
    contrato_novo,
    contrato_reativar,
    locacao_valor_em_lote,
)
from .pdfs import (
    _entregar_pdf,
    aditivo_pdf,
    contrato_pdf,
)
from .usuarios import (
    permissoes_usuarios,
    usuario_trocar_senha,
)
from .chamados import (
    _chamados_filtrados,
    _confere_chamado_visivel,
    _marca_chamados,
    _painel_dados,
    _recomeca_numeracao_das_os,
    chamado_arquivo,
    chamado_cancelar,
    chamado_detalhe,
    chamado_editar,
    chamado_excluir,
    chamado_historico,
    chamado_imprimir,
    chamado_lista,
    chamado_novo,
    chamado_painel,
    chamado_painel_dados,
    chamado_painel_sinal,
)
from .planilhas import (
    planilha_equipamentos,
    planilha_maquinas_locadas,
)
from .dashboard_gerencial import (
    _desloca,
    _filtros_dashboard,
    _le_mes,
    _mes_texto,
    dashboard,
    dashboard_excel,
)
from .tarefas import tarefas_abrir
