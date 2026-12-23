# 📦 StockLink — Controle de Equipamentos, Contratos e Chamados

Sistema web (Django) da **INFORLINK** para controlar o parque de máquinas:
equipamentos, locações, contratos, manutenções e os **chamados técnicos com
Ordem de Serviço**. Funciona no computador, no tablet e no celular.

- **Produção:** roda no **PythonAnywhere**, com banco SQLite.
- **Desenvolvimento:** roda localmente no Windows, também com SQLite.
- **Tecnologia:** Python 3.12 ou superior, Django 6.0, Bootstrap e openpyxl
  (planilhas).

## Como rodar no computador (toda vez)

Abra o terminal **dentro da pasta do projeto** e:

```bat
venv\Scripts\activate
python manage.py runserver
```

Depois acesse no navegador: **http://127.0.0.1:8000**

Para parar o servidor: tecle **Ctrl + C** no terminal.

> 🆕 Vai instalar em outro computador? Veja o passo a passo em **`COMO_RODAR.md`**.

## Usuários e senhas

As credenciais de acesso não ficam neste repositório. Consulte o arquivo
guardado separadamente (fora do Git).

## O que o sistema faz

### Acesso e perfis

- **Login** com usuário e senha (com opção de ver a senha digitada).
- **Limite de tentativas:** errou a senha 5 vezes em 15 minutos, o login
  daquele usuário fica bloqueado por um tempo naquele endereço. Uma segunda
  trava soma os erros de qualquer endereço: 20 em 1 hora bloqueiam o usuário.
- **Perfis**, escolhidos na tela **Usuários e permissões**:
  - **Analista** (o login `Admin`) — o único que dá permissões, escolhe o
    perfil de cada pessoa e troca a senha de quem esqueceu;
  - **Superusuário** — faz tudo nas telas, mas não mexe em permissões, não
    cancela nem exclui chamado e só entra nas áreas restritas (abaixo) se o
    Analista liberar;
  - **Recepção** — cuida de equipamentos, clientes, fornecedores, contratos e
    chamados, inclusive excluir cadastros. Não dá permissões nem exclui
    chamado;
  - **Financeiro** — contratos (tudo, menos excluir), PDFs e Dashboard
    Gerencial; cadastra e edita clientes e fornecedores, sem excluir. Só
    consulta os equipamentos e não vê chamados;
  - **Técnico** — cadastra equipamento, registra manutenção e cuida só das
    OS dele.
- **Áreas restritas** liberadas pessoa por pessoa pelo Analista: a aba
  **Contratos**, os **PDFs anexados**, o **Dashboard Gerencial** e o
  **Sistema de Tarefas**. O perfil Financeiro já vem com as três primeiras.
- **Aba Tarefas:** abre o Sistema de Tarefas
  (inforlink-tarefas.vercel.app) em outra aba, **já logado**, sem pedir senha.
  O StockLink gera um passe assinado que vale 60 segundos e uma vez só
  (`inventario/tarefas_sso.py`). Para funcionar:
  1. a variável de ambiente `TAREFAS_SSO_SECRET` precisa ter a **mesma** chave
     cadastrada na Vercel, com pelo menos 32 caracteres (sem ela, a aba avisa
     que o acesso não está configurado); `TAREFAS_URL` é opcional e já
     aponta para o endereço do sistema;
  2. o Analista libera a área **Sistema de Tarefas** para a pessoa;
  3. no Sistema de Tarefas, um administrador liga o perfil da pessoa ao login
     dela no StockLink, em **Equipe → Ligar StockLink**.
- **Registro de acessos (LGPD):** cada PDF de contrato ou aditivo aberto e
  cada planilha baixada ficam registrados, com usuário, IP e hora. Só o
  Analista consulta, em `/admin/`, e ninguém edita nem apaga por ali.
- Página de **acesso negado** clara, explicando o que faltou.

### Equipamentos

- **Produtos**: os tipos de item que a empresa trabalha (Desktop, Notebook,
  Tablet, Monitor, Impressora, Scanner, Estabilizador, Transformador). A aba
  **Equipamentos** abre num painel com um botão por produto; o botão
  **Todos** mostra a lista completa. Produtos novos entram pelo botão
  **"+ Adicionar novo produto"** no cadastro de equipamento.
- **Cadastro**: produto, marca, modelo, nº de série, **INF** (a etiqueta
  colada na máquina), valor de compra, data de aquisição, fornecedor,
  localização, **setor** (onde a máquina está dentro do local) e status
  (Disponível, Locado, Em manutenção, Baixado). Os textos são gravados
  sempre em **MAIÚSCULAS**.
- **Busca** por marca, modelo, nº de série, INF, produto, local, setor,
  cliente ou contrato, sem diferenciar acento nem maiúsculas. A lista mostra
  20 equipamentos por página.
- **Ficha técnica** (Desktop e Notebook): processador, memória RAM e
  armazenamento. Em `/admin/` → **Produtos** dá para ligar isso em outro
  produto (campo "Pede configuração").
- **Cores de manutenção** 🟢🟡🟠🔴: a "bolinha" mostra quantas vezes a
  máquina já foi pra manutenção — 🟢 até 2 · 🟡 3ª · 🟠 4ª · 🔴 5ª ou mais.
- **Manutenções**: histórico completo por equipamento.
- Equipamento **locado não pode ser excluído** — a tela explica o motivo.
  Também não dá para mudá-lo para Disponível ou Baixado na edição: quem
  libera a máquina é a devolução.

### Clientes e fornecedores

- Cadastro com **máscara automática** de CPF/CNPJ e telefone.
- Aviso quando já existe um **cliente parecido** (não barra, só avisa).
- Lista de clientes em **ordem alfabética** e com a **quantidade de máquinas
  locadas hoje** — o número abre a lista dessas máquinas.
- Clientes e fornecedores podem ser **editados e excluídos** pelo sistema.

### Locações

- Cliente, valor, datas de início/fim e devolução.
- Ao registrar, já dá para **escolher o contrato** do cliente. Um contrato
  atende **várias máquinas**; dá para vincular depois pela ficha do
  equipamento.
- Não deixa a mesma máquina ter **duas locações ativas**.
- **Editar valor**: corrige o valor de uma locação já registrada, pela ficha
  do equipamento. Impressora cobrada por página pode guardar também o **valor
  por página**, só como referência.
- **Valor em lote**: ajusta o valor de várias máquinas do contrato de uma vez.

### Contratos

- Não têm número: cada contrato é identificado por **cliente + data**
  (ex.: "Padaria Silva, 12/03/2025").
- **Vigência de 1 ano com renovação automática.** A lista avisa quando o
  aniversário do contrato está chegando (15 dias antes) — é aviso de
  renovação, não de vencimento.
- Mostra as **máquinas vinculadas**, o **valor total cobrado** delas e o
  **valor mensal do contrato**, que é digitado, não é a soma das máquinas.
- Anexa o **PDF do contrato** (até 10 MB). A lista tem busca, filtro por
  período e abre em **ordem alfabética de cliente**.
- **Aditivos**: numerados, com data, tipo (adição ou remoção) e PDF opcional.
  - Cada aditivo guarda o **novo valor mensal do contrato**, que passa a valer
    a partir da data dele. Se o valor não mudou, repete-se o atual.
  - Na adição dá para incluir **várias máquinas de uma vez**, cada uma com seu
    valor: elas já ficam locadas para o cliente do contrato.
- **Cancelamento**: pede data e motivo, e **devolve de uma vez** todas as
  máquinas ativas do contrato. Ele vai para a aba **Cancelados** e pode ser
  **reativado**, mas as máquinas precisam ser locadas de novo.
- **Faturamento por impressão (PrintWay)**: um lançamento por mês em cada
  contrato, com o valor que o PrintWay apurou (por página ou excedente de
  franquia). O StockLink não calcula esse valor, só registra.
- Os PDFs **não têm link público**: só abre quem tem permissão.

### Dashboard Gerencial

- Painel em `/dashboard/`, para um período de **1 a 12 meses**, com filtro por
  cliente, gráficos mês a mês e detalhes ao clicar nos cartões. Sai em
  **Excel** ou em PDF, pela impressão do navegador.
- **Financeiro**: receita recorrente (soma do valor mensal dos contratos
  ativos), receita de impressão (PrintWay) e receita perdida (cancelamentos e
  reduções por aditivo).
- **Comercial**: novas contratações, cancelamentos e contratos ativos.
- **Equipamentos**: máquinas instaladas e retiradas, com ranking por cliente.
- **Chamados**: tempo médio de resolução e quantos foram encerrados dentro do
  prazo de **24 horas** (SLA).
- **Faturamento** e **Lucro operacional** aparecem como "Indisponível": o
  sistema ainda não tem cadastro de lançamentos de receitas e despesas.

### Chamados e Ordem de Serviço

- A recepção abre o chamado: cliente, máquina, o que fazer, técnico
  designado e urgência (🔴 Urgente · 🟡 Normal · 🟢 Leve). Depois ainda dá
  para corrigir esses dados, inclusive a máquina.
- **Aviso por e-mail** ao técnico quando um chamado é designado a ele. Só
  funciona com a conta de envio configurada (veja **Variáveis de ambiente**)
  e com o e-mail do técnico cadastrado; sem isso, o chamado é salvo
  normalmente, sem aviso.
- O nº do chamado é o **nº da OS**. A OS sai **impressa numa folha A4** e,
  depois do atendimento, a folha assinada pode ser **anexada digitalizada**
  (PDF ou imagem, até 10 MB).
- No encerramento o técnico registra o que foi feito, se houve **troca de
  peça** e observações. O sistema grava sozinho a hora de abertura e de
  encerramento.
- **Cancelamento**, com motivo obrigatório, para o chamado que não precisava
  de atendimento. Só o Analista e a Recepção cancelam.
- **Painel da área técnica** para ficar numa TV/monitor: letra grande,
  atualiza sozinho em segundos quando entra chamado novo, com **bips de
  alerta** para chamado aberto há mais de 24 horas.
- **Histórico** por técnico, com o tempo de cada atendimento. Encerrados e
  cancelados saem da frente, a um clique de distância. Só o Analista exclui os
  encerrados; se não sobrar nenhum chamado, pode recomeçar a numeração em 0001.

### Planilhas em Excel

- **Lista de equipamentos**: escolha uma situação (ex.: Locado) ou um produto
  (ex.: todas as impressoras já cadastradas) e baixe o filtro inteiro.
- **Máquinas locadas de cada cliente**, pela lista ou pela ficha do cliente.
- **Dashboard Gerencial** do período escolhido.
- Os valores saem como número: dá para somar e filtrar.

### Outros

- **Histórico de movimentações**: registro de tudo que acontece
  (cadastro, edição, mudança de local/status, manutenção, locação, devolução)
  — só acrescenta, nunca apaga.
- **Tema escuro**, botão no topo da tela.
- **Tema de Natal**, que liga sozinho de 1º/dez a 6/jan.
- **Confete** na tela quando o cadastro chega a 500 máquinas e, depois, a
  cada 100.
- **Painel administrativo** em `/admin/`, com o visual do StockLink e
  funcionando no celular.

## Comandos úteis

Rodam no terminal, com o `venv` ativado.

> ⚠️ `importar_clientes` **grava direto** se você não usar `--simular`. Já o
> `importar_maquinas` só grava com `--confirmar`.

```bat
:: Importar clientes de uma planilha Excel (--simular só mostra)
python manage.py importar_clientes "caminho\clientes.xlsx" --simular

:: Cadastrar em lote as máquinas de um cliente, já locadas para ele
:: (77 é o id do cliente; sem --confirmar só mostra o que faria)
python manage.py importar_maquinas "caminho\maquinas.csv" --cliente 77 --confirmar

:: Importar o protótipo antigo (já feito uma vez)
python manage.py importar_json "caminho\equipamentos.json"

:: Atualizar o banco depois de baixar uma versão nova do código
python manage.py migrate

:: Rodar os testes automáticos (leva alguns minutos)
python manage.py test
```

## Variáveis de ambiente

No computador de desenvolvimento **não precisa configurar nada**. Em produção
elas ficam no arquivo WSGI do PythonAnywhere. Nunca coloque os valores neste
repositório.

| Variável | Para que serve |
| --- | --- |
| `DJANGO_SECRET_KEY` | **Obrigatória em produção.** Sem ela o site não sobe. |
| `DJANGO_ALLOWED_HOSTS` | **Obrigatória em produção.** Endereços do site, separados por vírgula. |
| `DJANGO_DEBUG` | Modo de desenvolvimento. Deixe **sem definir** em produção. |
| `DJANGO_HSTS_SECONDS` | Por quanto tempo o navegador exige HTTPS (padrão: 3600, 1 hora). |
| `TAREFAS_SSO_SECRET`, `TAREFAS_URL` | Aba Tarefas (ver **Acesso e perfis**). |
| `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` | Conta que envia o aviso ao técnico. Sem elas, o aviso fica desligado. |
| `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USE_TLS`, `DEFAULT_FROM_EMAIL` | Ajustes do envio de e-mail (padrão: Gmail, porta 587, com TLS). |
| `DJANGO_TEMA_NATAL` | `auto` (padrão), `sim` ou `nao`. |
| `DB_ENGINE`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT` | Só para usar PostgreSQL (`DB_ENGINE=postgresql`) no lugar do SQLite. |

## Estrutura

```
StockLink/
├── config/         # configurações do Django
├── inventario/     # o app principal (models, forms, admin, permissões, testes)
│   ├── views/      # as telas, um arquivo por área (contratos, chamados...)
│   ├── management/ # os comandos de importação
│   ├── migrations/ # mudanças no banco de dados
│   └── static/     # CSS, JavaScript e ícones
├── templates/      # páginas HTML (Bootstrap)
├── db.sqlite3      # banco de dados (NÃO apagar — são seus dados!)
├── media/          # PDFs dos contratos, aditivos e OS (NÃO apagar!)
└── venv/           # ambiente Python isolado
```

## 💾 Backup (IMPORTANTE)

Seus dados ficam em **dois lugares**. Para um backup completo, copie os dois
para um lugar seguro (pen drive, nuvem):

1. **`db.sqlite3`** — o banco de dados (equipamentos, clientes, contratos,
   chamados...).
2. **pasta `media`** — os PDFs dos contratos, dos aditivos e as OS
   digitalizadas.

**Não apague** nenhum dos dois.
