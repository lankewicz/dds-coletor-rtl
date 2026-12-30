# DDS Coletor ROTALOG (`dds-coletor-rtl`)

Agente autônomo e enxuto de borda (*Edge Daemon*) para coleta contínua de dados operacionais do **ROTALOG Copel (RTLWeb)** e sincronização direta no **Firebase Storage (GCS)**.

Projetado especificamente para rodar em hardware de baixo consumo como o **Orange Pi** (ou Raspberry Pi / mini PC em rede local), sem carregar dependências pesadas de servidores web ou bancos de dados relacionais.

---

**Instalações existentes** — Consulte o [roteiro de migração](documentacao/MIGRACAO.md)
antes de atualizar os serviços nos Oranges. A [política de armazenamento](documentacao/README_SSD.md)
explica quando o coletor permanece no cartão.

## 1. Arquitetura da Solução

### Limite de duração do turno

Turnos abertos há **mais de 18 horas** são considerados fechados no próximo
ciclo de coleta, inclusive quando a equipe não aparece mais na coleta. O fim
é estimado em início + 18 horas, com motivo `LIMITE_18_HORAS`; isso não conclui
automaticamente as OS. O diário e a fila de sincronização registram o fechamento.
Se o diário não puder ser recuperado, somente o índice é fechado e a falha é registrada.
Após esse fechamento, a abertura antiga só é substituída por um novo comando
**T reconhecido como abertura**, posterior ao fim do turno anterior. Reaparecer
na coleta ou ter uma OS ativa, sem esse comando, mantém o turno fechado.

```text
+-------------------------------------------------------------+
|                      REDE LOCAL (EDGE)                      |
|                                                             |
|  [Portal Copel RTLWeb]                                      |
|          | (HTTP / Sessão Autenticada com Cookies JSF)      |
|          v                                                  |
|  [Orange Pi - dds-coletor-rtl]                              |
|          |                                                  |
|          |-- (1. Gravação local contínua em daily/*.json.gz)|
|          |-- (2. Upload inteligente apenas no fechamento/OS)|
|          v                                                  |
+-------------------------------------------------------------+
           |
           v
+-------------------------------------------------------------+
|                        NUVEM (GCP)                          |
|                                                             |
|  [Firebase Storage - GCS Bucket]                            |
|    ├── dados/{empresa}/rotalog/equipes/current/index.json.gz| (Torre de Controle: ~9 KB)
|    └── dados/{empresa}/rotalog/equipes/daily/AAAA-MM-DD/    | (Histórico diário: ~1.5 KB/eq)
|          ^                                                  |
|          | (Leitura passiva HTTP em gzip)                   |
|  [DDS Monitor de Turnos / Dashboards / Mapas]               |
|                                                             |
+-------------------------------------------------------------+
```

---

## 2. Destaques da Arquitetura

Identidade de equipe: quando o ROTALOG cria grupos adicionais pelo AUTOTRACK, sufixos numéricos como
`E3T01(2)` e `E3T01(3)` são consolidados em `E3T01`. Turno, serviços, intervalos, quilometragem,
arquivos locais, índice e caminhos na nuvem usam sempre a equipe base.
As regras de identidade, validação, migração de snapshots e resolução por tablet ou integrantes ficam
centralizadas em `app/coletor/equipes/identidade.py`.

Quando um diário do mesmo veículo e data diverge da identidade observada, a coleta
continua com `identitySource: UNRESOLVED`, `teamId: null` e
`identityResolution.status: PENDENTE`. Serviços, turnos e fila continuam sendo
registrados por veículo, sem atribuição automática a outra identidade permanente.
Somente nomes comuns às composições observadas são mantidos; os demais ficam como
`NÃO IDENTIFICADO`. Os candidatos e as composições recebidas ficam no diagnóstico
`identityResolution`. Essa pendência não é resolvida apenas pela repetição dos nomes
em uma coleta posterior.

Antes da primeira gravação com identificação pendente, o diário original é
preservado em `rotalog/equipes/identity-history/<data>/<veículo>/<identificador>.json`.
A referência no cadastro da identidade anterior passa a apontar para essa cópia;
o diário incerto não é indexado como histórico da identidade nova. A cópia é local
e não substitui uma política de backup. Trocas de empresa, veículo ou data no merge
continuam bloqueadas. Observações antigas do índice não reatribuem veículos cujas
identidades já existem no cadastro.

1. **Compactação Nativa GZIP (`.json.gz`)**:
   - O tráfego de rede utiliza `.json.gz`; o diário consolidado local utiliza `.json` sem compactação.
   - O `index.json.gz` consolidado (todas as 100+ equipes) caiu de **785 KB para apenas 9.1 KB** (**~99% de economia**).
   - Cada arquivo de equipe compactado pesa entre **1.2 KB e 2.0 KB**.

2. **Torre de Controle Enxuta (`current/index.json.gz`)**:
   - Voltado para o tempo real: contém o status de conexão, turno, intervalos e **apenas o serviço atual** (`ordensServico.atual`) com protocolo, categoria e coordenadas geográficas (lat/long).
   - Se o turno estiver `FECHADO`, `ordensServico.atual` fica `null`.
   - Contadores de produtividade: `totalConcluidos` e `historicoUpdatedAt`.

3. **Política de Gravação Inteligente (Custo Zero no Firebase)**:
   - **Disco selecionado (SSD ou contingência)**: Grava todas as etapas (deslocamento, execução, intervalo, etc.) com fidelidade cirúrgica.
   - **Firebase Storage**:
     - `index.json.gz`: Enviado apenas quando os dados operacionais mudam. Horário de coleta e versão interna não provocam envio.
     - `daily/<data>/<equipe>.json.gz`: Enviado na **abertura do turno**, quando a equipe **conclui um serviço**, quando **fecha o turno** e quando um serviço concluído recebe uma correção posterior. Inclusões, correções e remoções das classificações **Deslocamento Isolado** e **Retirado pelo COD** também acionam a fila de envio, inclusive com o turno aberto.
   - **Economia**: O volume mensal para 115 equipes fica em **~40.000 gravações**, ficando **100% coberto pela cota gratuita de 50.000 gravações do Google Cloud Storage (Custo: R$ 0,00)**.

---

## 3. Estrutura de Arquivos

### Organização da interface de terminal

`tui.py` mantém o comando de entrada e os imports de compatibilidade. A implementação
fica em `app/interface/`: `state.py` guarda o estado compartilhado; `workers.py` faz
as leituras locais e executa os trabalhadores; `terminal.py` concentra curses, cores
e primitivas; `formatting.py` formata valores; `view.py`, `details.py` e `panels.py`
desenham as telas; `controller.py` trata a sessão e o teclado; `cli.py` configura os
argumentos, armazenamento e logs. Os comandos de uso continuam iguais.

Nos testes, o backend de terminal é substituído em `interface.terminal.curses`.
Isso permite validar os mesmos renderizadores sem abrir um terminal real.

A tecla `E` abre o panorama por Deslocamento, Execução, Intervalo, Sem execução,
Fechado e Conclusões recentes. `Tab` seleciona um bloco; setas e PgUp/PgDn rolam
somente esse bloco; `E` ou Esc retorna à tela principal. Em telas menores, apenas
o bloco selecionado é mostrado. Sem execução exige turno aberto sem SS ativa e
fora de intervalo, mostrando abertura e fila C/E. Conclusões recentes lê o arquivo
local de eventos das últimas 24 horas: é histórico, independente do estado atual.

### Arquivo do quadro de eventos

O coletor mantém `rotalog/events/current/index.json.gz` como projeção independente
do quadro `Hora | Equipe | Tipo | Protocolo | Status`. O arquivo contém eventos
disponíveis das últimas 24 horas, de todas as equipes, em ordem decrescente de
`occurredAt`. Os protocolos ficam completos; ocultar o ano é responsabilidade
da apresentação. O monitor existente ainda não foi alterado para consumir o arquivo.

O documento tem `schemaVersion`, `company`, `timezone`, `windowHours`, `updatedAt`
e `items`. Cada item tem `id`, `teamKey`, `type` (`C`, `E` ou `null`), `protocol`,
`status`, `entityId`, `occurredAt` e `timeSource`. Turnos e intervalos não têm
protocolo. Horários ausentes, futuros ou turnos com fim anterior ao início são
excluídos. `inferred` identifica campos marcados como estimados no consolidado;
`consolidated` significa horário recebido do diário, sem certificar sua origem real.

Uma correção de horário substitui a mesma etapa pelo identificador do atendimento,
sem deduplicar atendimentos distintos apenas pelo protocolo. Eventos de equipes
temporariamente ausentes continuam no arquivo até vencerem a janela. O arquivo é
preservado entre ciclos e reinicializações; o conteúdo só é gravado quando muda.

Com Firebase habilitado, publica em `dados/{empresa}/rotalog/events/current/index.json.gz`,
sob a mesma raiz configurada do índice. O recibo local `events/current/firebase-sync.json`
evita uploads repetidos e só é atualizado após confirmação. Falhas são tentadas
novamente no ciclo seguinte, sem interromper a coleta principal. Um arquivo local
corrompido é preservado e o erro é informado em `activityFeedError`.

O diário consolidado local fica em `rotalog/equipes/consolidated/AAAA-MM-DD.json`, sem compactação,
ao lado da torre (`current`) e dos diários individuais (`daily`). Quando alguma
equipe abre ou fecha turno ou conclui um serviço,
ele é salvo antes da distribuição dos arquivos por equipe e contém os documentos
completos, incluindo histórico de serviços, turnos e intervalos. O arquivo do dia
é atualizado somente nesses eventos e mantém equipes já observadas que não apareçam em
uma coleta posterior, inclusive após reiniciar o coletor. A data do arquivo é a
data local da coleta; cada equipe preserva sua `operationalDate`, inclusive em
turnos que atravessam a meia-noite. Dias anteriores ficam preservados. Esse
consolidado é exclusivamente local, mesmo com `--firebase`, e não entra na fila
de uploads. O caminho também aparece no log como `localConsolidatedDaily`.

A confirmação do último índice enviado fica em `current/firebase-sync.json`, vinculada ao bucket e ao caminho remoto. Sem confirmação local, o primeiro ciclo envia o índice; ciclos sem mudanças dispensam o upload, inclusive após reiniciar. Falhas são tentadas novamente nos ciclos seguintes com os dados mais recentes. O índice local continua sendo atualizado em cada coleta. No Firebase, `updatedAtIso` indica a última publicação, não a última coleta. Os logs de execução permanecem somente no Orange Pi e são consumidos pela TUI.

Se o índice ou o histórico diário de uma equipe estiver corrompido, o coletor tenta recuperar a cópia correspondente do Firebase. A cópia diária só é aceita quando equipe, data e estrutura são compatíveis. Depois da validação, o arquivo defeituoso recebe o sufixo `.corrupt-<identificador>` e permanece ao lado do arquivo reconstruído para diagnóstico. Se não existir uma cópia remota válida, o ciclo registra erro e preserva o arquivo original; ele não cria um histórico vazio sobre dados corrompidos. Arquivo ausente em um dia novo continua sendo tratado como início normal, sem recuperação remota.

Os uploads dos históricos de equipe passam pela fila persistente `rotalog/sync/<empresa>/pending-daily.json.gz`. Uma pendência é gravada antes da tentativa de envio e removida apenas depois da confirmação do Firebase. Falhas mantêm o número de tentativas, o último erro e o horário da tentativa. O ciclo seguinte retoma a fila, inclusive após reiniciar, e envia a versão local mais recente de cada combinação de data e equipe. Eventos repetidos para a mesma equipe no mesmo dia são consolidados em um único upload pendente. Intervalos continuam disponíveis na torre de controle e não provocam upload do histórico diário.

Todos os destinos remotos são derivados de `ROTALOG_GCS_ROOT_PREFIX`, substituindo `{empresa}` pela chave normalizada de `--empresa`. Índice, equipes, logs e quilometragem permanecem sob essa mesma raiz. A configuração antiga `ROTALOG_GCS_CACHE_BLOB` continua aceita quando aponta para a empresa selecionada; configurações divergentes são bloqueadas antes de qualquer upload. Para executar duas empresas no mesmo equipamento, informe um `--output-dir` diferente para cada uma. O coletor detecta índices e arquivos diários identificados como pertencentes a outra empresa e interrompe o ciclo sem misturar os dados.


```text
dds-coletor-rtl/
├── app/                  Código e dependências
│   ├── coletor/          Comunicação, processamento, armazenamento, equipes, histórico e torre
│   ├── coleta_unica/     Coleta complementar no SSD
│   ├── interface/        Terminal
│   ├── api/              API de leitura
│   ├── redundancia/      Agente e controle da frota
│   ├── servicos/         Unidades systemd e permissões
│   └── ferramentas/      Instalação, manutenção e publicação
├── dados/                Local e ignorado pelo Git
│   ├── configuracoes/    .env, .storage.env e .torre-api.env
│   ├── credenciais/      firebase_config.json
│   └── contingencia/     Base local na ausência do SSD
├── documentacao/
├── testes/
├── main.py, tui.py, fleet
└── subir.bat
```

Os diretórios vazios em `dados/` são locais. O Git não os distribui.
No Orange, mantenha o SSD no ponto de montagem já cadastrado. O diretório
operacional fica em `/mnt/ssd/dds-coletor-rtl/chicoeletro/dados-local` para
ChicoEletro. As subpastas de histórico, logs, filas e índices acompanham
essa seleção. A coleta única usa sua própria pasta no mesmo SSD.

Para testar o projeto a partir da raiz, execute
`python -B -m unittest discover -s testes -t .`. Para consultar a seleção
sem aplicar uma migração, execute
`python app/ferramentas/instalacao/prepare_ssd.py`.

---

## Publicar uma alteração no Git pelo Windows

Na primeira publicação da reorganização, a seleção precisa incluir os arquivos
novos em `app/`, `testes/` e `documentacao/`, os atalhos na raiz, as regras
do Git e a retirada dos caminhos antigos. Confira `git diff --cached --stat`.
Nunca inclua `dados/`. O lote valida a mudança do caminho da versão e executa
os testes em cópia temporária antes de criar um commit.

Na raiz do projeto, use o lote para versionar e publicar em `origin` na branch
atual. Com duplo clique, ele pede a descrição. No PowerShell, a primeira linha
abaixo mostra uma previsão local e a segunda executa a publicação.

```powershell
.\subir.bat --simular "Corrige a leitura do SSD"
.\subir.bat "Corrige a leitura do SSD"
```

Se houver arquivos preparados com `git add`, o lote usa somente essa seleção,
inclusive trechos preparados parcialmente. Sem seleção, inclui as alterações
rastreadas pelo Git, inclusive exclusões. Para incluir arquivos novos, prepare
com `git add --` todos os arquivos desejados. Os commits locais ainda não
enviados também seguem para o remoto. Sem alterações ou commits pendentes,
o lote encerra sem criar versão.

| Mensagem | Exemplo partindo de `1.0.0` |
|---|---|
| `Corrige o cálculo do turno` | `1.0.1` |
| `feat: adiciona alerta de disco` | `1.1.0` |
| `feat!: altera o protocolo de réplica` | `2.0.0` |

O lote compara numericamente a versão de `app/coletor/__init__.py` com as tags
estáveis `vX.Y.Z` locais e remotas. Considera também os prefixos dos commits
pendentes. A simulação usa apenas as referências já disponíveis no computador.
O envio real exige Git, Python com as dependências do projeto e acesso ao
remoto. Ele testa uma cópia temporária dos arquivos selecionados, faz o
commit com a versão, cria uma tag anotada e solicita ao Git um envio
atômico da branch e da tag. O lote confere as duas referências no destino
antes de informar sucesso.

Se o commit foi criado e o envio falhou, confira `git log -1` e use
`.\subir.bat --retomar` para reenviar a mesma versão, preservando novas edições.
Isso também cobre o caso em que a branch chegou, mas a tag ficou pendente.
O lote atua no Git. A instalação nos Oranges continua separada. Um
`git push` executado manualmente fora do lote não gera versão.

## Heartbeat e saúde dos equipamentos

O agente atualiza o heartbeat e a saúde no arquivo local a cada 60 segundos. No
Firebase, publica a cada 30 minutos entre 07h e 20h e a cada 2 horas fora desse
horário. Cada heartbeat inclui saúde local: temperatura, espaço em disco,
memória disponível, carga, uptime, necessidade de reboot e o estado recente do
coletor. O recibo local `current/firebase-sync.json`, gravado somente após o upload
confirmado do índice, é enviado como informação operacional (`lastIndexUploadAt`),
mas não substitui o heartbeat. A verificação local não consulta o Firebase.
Configure `FLEET_DATA_DIR` se o coletor usar um `--output-dir` diferente de
`dados-local`. Falhas de upload e ciclos sem mudanças não renovam o recibo.
O agente publica somente heartbeat e não lista nem executa comandos de deploy.
O deploy remoto permanece desabilitado mesmo que uma configuração antiga ainda
contenha `FLEET_COMMANDS_ENABLED=true`.
No Windows, a descoberta consulta também o índice remoto identificado pelo publicador,
com tolerância de 45 minutos no pico e 2h30 fora dele. Isso indica comunicação
recente, não garante saúde do coletor. A CLI `python fleet --status` continua disponível
para consultar equipamentos e versões, mas solicitações de atualização não são
processadas pelos agentes.

### Instalação inicial no Orange Pi

Adicione ao `.env` de cada equipamento uma identidade exclusiva:

```dotenv
FLEET_NODE_ID=orange-01
```

Instale as unidades fornecidas:

```bash
sudo install -m 0644 app/servicos/systemd/fleet-agent.service /etc/systemd/system/fleet-agent.service
sudo install -m 0644 app/servicos/systemd/fleet-agent.timer /etc/systemd/system/fleet-agent.timer
sudo systemctl daemon-reload
sudo systemctl enable --now fleet-agent.timer
```

O agente não requer permissão para iniciar, parar ou reiniciar `rotalog.service`; ele
apenas consulta o estado do serviço para compor a informação de saúde do heartbeat.

---

## 4. Dependências Mínimas

O projeto requer apenas **Python 3.11+** e 4 pacotes essenciais:
* `requests`
* `beautifulsoup4`
* `google-cloud-storage`
* `python-dotenv`

*(Zero Django, Zero Pandas, Zero dependências de servidor web pesado. O ambiente virtual consome menos de 35 MB).*

---

## 5. Configuração do Ambiente (.env)

Crie o arquivo `.env` baseado no `.env.example`:

```bash
mkdir -p dados/configuracoes dados/credenciais
cp -n documentacao/.env.example dados/configuracoes/.env
```

Preencha os valores:
```env
ROTALOG_USUARIO=seu_usuario_copel
ROTALOG_SENHA=sua_senha_copel
DDS_BUCKET_NAME=dds-treinamentos.firebasestorage.app
ROTALOG_GCS_ROOT_PREFIX=dados/{empresa}/rotalog
DDS_EMPRESA_PADRAO=ChicoEletro
DDS_TIMEZONE=America/Sao_Paulo
ROTALOG_UPLOAD_FIREBASE=true
# GOOGLE_APPLICATION_CREDENTIALS=/caminho/absoluto/credencial.json
```

Coloque o arquivo de chave da conta de serviço do Google Cloud (`serviceAccountKey.json`) na raiz do diretório.

---

## 6. Como Executar

### Teste Rápido (Executa um único ciclo)
```bash
python main.py --once
```

### Execução Contínua no Terminal
```bash
# Execução com grade horária adaptativa (3 min no pico 07h-20h / 10 min no noturno 20h-07h):
python main.py --firebase

# Ou forçando um intervalo fixo em segundos (ex: 120 segundos):
python main.py --firebase --interval-seconds 120
```

### Painel Interativo de Terminal (TUI)
```bash
# Modo ativo (executa a raspagem com tela gráfica no terminal e grade adaptativa):
python tui.py --firebase

# Modo passivo (apenas visualiza o serviço systemd sem interferir no ciclo):
python tui.py --view
```
### Coleta de Quilometragem Diária e Mensal (Arquivo Único / Custo Mínimo)

Quando a página de tempo real responde com uma timeline sem eventos reconhecidos,
o coletor preserva o último estado válido e faz seis novas tentativas, com espera
de 30 segundos após o término de cada coleta. Persistindo a resposta vazia, espera
180 segundos antes do próximo ciclo normal e repete a sequência. Dados válidos ou
outro tipo de erro encerram a sequência e restauram o intervalo configurado.
As tentativas rápidas sem dados válidos consultam somente o ROTALOG e gravam logs
locais: não consultam o Firebase/GCS, não enviam pendências nem publicam a torre.
Se uma tentativa rápida recuperar dados válidos, o processamento e a publicação
normais são retomados usando a resposta já obtida. A TUI mostra o intervalo e a
próxima tentativa (1/6 a 6/6), inclusive no visualizador passivo. O ciclo normal
após a pausa continua podendo sincronizar pendências existentes.

Na TUI, quando a coleta atual falha ou o índice do tempo real está desatualizado,
o quadro de equipes passa a exibir **Última coleta diária**, se houver histórico
local válido. O resumo vem de `rotalog/quilometragem/diario/AAAA-MM-DD.json.gz`,
é relido a cada 30 segundos e mostra a referência, a data da coleta, serviços e
quilômetros informados/autorizados por equipe. A medição oficial da tela de
equipes tem prioridade sobre a listagem de eventos; turnos do mesmo veículo são
somados. Não são exibidos estado operacional ou fila como se fossem atuais.
Arquivos de outra empresa, incompletos ou corrompidos não são usados. Se o dia
mais recente estiver inválido, o último dia válido é exibido com aviso; referências
anteriores a ontem são marcadas como atrasadas. Sem diário válido, o último estado
do tempo real permanece sinalizado como desatualizado. Uma coleta válida e recente
restaura automaticamente o quadro de situação atual, inclusive no modo expandido.
Essa leitura é exclusivamente local e não altera o índice do coletor ou os arquivos
publicados no Firebase.

Em vez de atualizar cada equipe individualmente (o que geraria centenas de acessos ao Firebase Storage), o sistema consolida todos os serviços e quilometragens em um **ÚNICO arquivo diário** compactado em GZIP filtrado pelos contratos monitorados (`4600026988` e `4600025149`):

* **Estrutura do Arquivo Diário**:
  * `dados/{empresa}/rotalog/quilometragem/diario/AAAA-MM-DD.json.gz` (~9 KB)
  * Indexado por **`protocolos`**: `protocolo -> { "equipe": "E3K95", "kmInformado": 14.0, "kmAutorizadoFinal": 14.0 }`.
  * Indexado por **`totaisPorEquipe`**: `equipe -> { "kmInformado": 247.0, "kmAutorizadoFinal": 204.24, "contrato": "4600026988" }`.
  * **Consumo no Firebase**: **2 gravações por dia**: arquivo bruto de auditoria e consolidado diário.

```bash
# 1. Coleta diária (ontem D-1 por padrão) gerando o arquivo único do dia:
python main.py --historico --firebase

# 2. Coleta de uma data específica:
python main.py --historico 2026-09-12 --firebase
```

#### Coleta única e reconciliação diária às 01:00

O timer persistente inicia a coleta única às 01:00 no fuso
`America/Sao_Paulo`. Se o Orange Pi estiver desligado nesse horário, o systemd
executa a coleta pendente quando o equipamento voltar. A coleta única roda
primeiro e grava seus dados no SSD; em seguida, a reconciliação normal processa
suas janelas de 7, 30 ou 60 dias.

Em cada ciclo, a coleta única atualiza primeiro a mesma janela da reconciliação:
7 dias normalmente, 30 no domingo ou 60 no dia 10. A coleta normal começa depois.
Se o SSD, o portal ou a coleta única falhar, a reconciliação normal ainda é
executada e consulta o portal como fallback para dias sem cache válido. Só são
reaproveitados recibos completos, sem filtro por veículo e com até 24 horas.
Assim, o cache não mascara alterações recentes nos dias que estão sendo
reconciliados. O cache elimina a segunda raspagem da tabela de eventos e
reaproveita detalhes de profissionais; a tela `/paginas/equipes` continua sendo
consultada para preservar as métricas oficiais de quilometragem.

Nos domingos a janela aumenta para 30 dias; no dia 10 de cada mês, para 60 dias.
Quando coincidem, somente a maior janela é executada. O dia atual fica fora da
consulta. Cada dia consulta serviços e a tabela principal de equipes, mantendo
as quilometragens oficiais atualizadas. Os nomes exibidos pela tabela enriquecem
o cadastro permanente `rotalog/equipes/team-registry.json`. Matrículas e nomes
completos são reaproveitados do cache da coleta única quando a composição
corresponde sem ambiguidade; sem cache compatível, são consultados individualmente
após a paginação. Essa etapa acrescentou cerca de 13 minutos por dia no teste
com 108 equipes; a janela de 60 dias poderá levar aproximadamente 14 horas.
O arquivo compactado remoto do cadastro é sincronizado pelo próximo ciclo do
coletor somente quando seu conteúdo tiver mudado.

O mesmo cadastro mantém `assignmentHistory` por equipe, com a data observada,
veículo, agência/base, tablet e eletricistas identificados. `assignmentChanges`
registra diferenças calculadas automaticamente entre observações consecutivas,
por campo, com valor anterior e novo; por exemplo, uma troca de veículo é
registrada mesmo que a composição da equipe permaneça igual. Esse diff é uma
sugestão baseada na coleta, não uma aprovação manual nem um registro de decisão.
Quando disponível, `sourceDiaryId` preserva o `id` do link do diário no ROTALOG
em `assignmentHistory` e `crewHistory`. O mesmo ID atualiza a observação mesmo
se o horário ou a referência forem corrigidos; IDs diferentes permanecem
separados, inclusive com horários iguais. O ID é extraído do diário atual,
nunca do diário antigo usado para reaproveitar nomes e matrículas.
Registros legados sem ID só são associados por referência exata ou sobreposição
quando há um único candidato compatível. Sem ID e sem correspondência segura,
a nova observação é preservada separadamente; não há deduplicação garantida.
A adoção do identificador vale para observações recebidas pelas próximas
coletas, quando a origem fornecer o ID. Os dados antigos continuam com o
tratamento atual, sem migração em massa, reconstrução obrigatória ou criação
de IDs retroativos. A reconciliação histórica existente continua funcionando;
se uma nova consulta trouxer o ID real e corresponder de forma única a uma
observação antiga, o cadastro pode preservá-lo nessa atualização normal.

O fluxo pretendido para o site e o aplicativo DDS é descrito em
[INSTRUCOES_SITE_DDS_ALTERACOES_EQUIPES.md](./documentacao/INSTRUCOES_SITE_DDS_ALTERACOES_EQUIPES.md):
o Orange coleta e publica; o site apresenta e permite aprovar/rejeitar; o DDS
consome o estado aceito e o histórico auditável.

```bash
sudo install -m 0644 app/servicos/systemd/rotalog-history.service /etc/systemd/system/rotalog-history.service
sudo install -m 0644 app/servicos/systemd/coleta-unica.service /etc/systemd/system/coleta-unica.service
sudo install -m 0644 app/servicos/systemd/rotalog-history.timer /etc/systemd/system/rotalog-history.timer
sudo systemctl daemon-reload
sudo systemctl enable --now rotalog-history.timer
sudo systemctl restart rotalog-history.timer
systemctl list-timers rotalog-history.timer
```

O cache fica em
`/mnt/ssd/dds-coletor-rtl/coleta-unica/dados`; configure
`COLETA_UNICA_SSD_MOUNT` ou `COLETA_UNICA_SAIDA` no `.env` se necessário. A
pipeline usa o mesmo Python do coletor normal e pode ser acompanhada com
`journalctl -u rotalog-history.service`. `coleta-unica.service` permanece
disponível para preenchimento manual do histórico completo; não o execute ao
mesmo tempo que `rotalog-history.service`, pois ambos usam a mesma pasta de saída.
Se o timer mensal legado já estiver habilitado, desative-o com
`sudo systemctl disable --now rotalog-monthly.timer`.

### Fechamento mensal no dia 10

No dia 10, após atualizar os 60 dias, a mesma rotina consulta uma vez o fechamento
oficial do mês anterior, sem repetir a raspagem diária. Não é necessário habilitar
um timer mensal separado.

Na primeira passagem, falhas não interrompem os demais dias. Somente as falhas são
repetidas, até dez tentativas totais por dia, com esperas de 1, 2, 4, 8 e 15 minutos
(limitadas a 15 minutos). O progresso fica em
`rotalog/sync/<empresa>/historico/reconciliacoes/`. Após interrupção, a mesma
execução retoma apenas pendências. No dia seguinte, a nova janela e as pendências
antigas são reunidas, inclusive quando saem da janela de 60 dias. Falhas de upload
são tratadas na fila de envio, sem repetir consultas concluídas.

Teste manual em dados isolados (a janela depende da data da execução):

```bash
python main.py --reconciliar-agendado --no-firebase --output-dir ~/dds-coletor-teste-data
```

Para correções com mais de 60 dias, continua disponível `--historico DATA
--historico-fim DATA`. A janela móvel não alcança automaticamente meses anteriores.

O `rotalog-monthly.timer` legado não deve ser habilitado: o timer diário já
executa a janela de 60 dias e o fechamento do mês no dia 10. Se já estiver
habilitado na instalação, desative-o com
`sudo systemctl disable --now rotalog-monthly.timer`.

### Fechamento Mensal e Varredura do Mês Anterior (Notas de Cobrança)

Ao longo do mês, a fiscalização da Copel homologa pareceres de glosas. No **dia 10**, após a reconciliação dos 60 dias, é gerado um **ÚNICO arquivo mensal de fechamento**:

* `dados/{empresa}/rotalog/quilometragem/mensal/AAAA-MM.json.gz`
* Contém todos os protocolos homologados e a medição final consolidada por equipe para geração das notas de cobrança.

```bash
# Execução manual sob demanda:
python main.py --mes-anterior --firebase
python main.py --mes 2026-08 --firebase
```

### 6. Relatórios Diário e Mensal (Fontes Distintas e Paginação Completa)

O coletor possui duas fontes oficiais distintas no portal RTLWeb da Copel, cada uma com paginação PrimeFaces em múltiplas páginas tratada automaticamente:

#### Relatório Diário (`/paginas/listagemEventos`)
* **Fonte**: Tela **Listagem de Eventos** (`https://www.copel.com/rtlweb/paginas/listagemEventos`).
* **Conteúdo**: Detalhamento operacional e auditoria de cada serviço executado no dia (protocolo, equipe, horários de início/retorno do deslocamento, início/fim da execução, KM informado com limitador e KM autorizado final).
* **Paginação**: Varre todas as páginas da tabela PrimeFaces (`form:tbListagemEventos`) até obter 100% dos eventos.
* **Saída local**: 
  - `dados-local/rotalog/eventos/diario/AAAA-MM-DD.json.gz` (eventos brutos para auditoria)
  - `dados-local/rotalog/quilometragem/diario/AAAA-MM-DD.json.gz` (dados estruturados)
  - `dados-local/rotalog/eletricistas/diario/AAAA-MM-DD.json.gz` (índice compacto de equipe, tablet, matrícula e nome)

```bash
# Execução diária manual para uma data específica:
python main.py --historico 2026-09-14 --no-firebase
```

#### Relatório Mensal (`/paginas/equipes`)
* **Fonte**: Tela **Equipes** (`https://www.copel.com/rtlweb/paginas/equipes`).
* **Conteúdo**: Fechamento oficial e homologado das equipes para faturamento e notas de cobrança. Apresenta por contrato e equipe: serviços executados, KM informada, glosada crítica, glosada por parecer, autorizada inicial, recuperados por parecer, autorizada final, aguardando justificativa, em análise, alertas e diferença percentual.
* **Paginação**: Consulta o período do mês e navega por todas as páginas PrimeFaces (`form:tbEquipes`) via AJAX, consolidando todos os registros de fechamento.
* **Saída local**:
  - `dados-local/rotalog/quilometragem/mensal/AAAA-MM.json.gz`

```bash
# Execução mensal manual:
python main.py --mes 08/2026 --no-firebase
python main.py --mes 2026-08 --firebase
python main.py --mes-anterior --firebase
```

As coletas geram somente JSONs compactados. Os dados por contrato, equipe e serviço ficam disponíveis para uma futura consulta no visualizador de turnos. Não são gerados relatórios HTML diários ou mensais.

---

## 7. Instalação e Implantação no Orange Pi

Em uma atualização do layout antigo, siga primeiro o [roteiro de migração](documentacao/MIGRACAO.md). A sequência abaixo pressupõe que já foram migrados os arquivos locais e os serviços.

### Teste isolado antes da implantação

Em uma cópia separada do projeto, prepare o ambiente virtual e execute o smoke
test abaixo. Ele roda a suíte automatizada e coleta apenas o dia anterior em um
diretório isolado, sempre com Firebase desativado. O script não instala, inicia
ou reinicia serviços systemd.

```bash
cd /opt/dds-coletor-rtl-teste
python3 -m venv .venv
.venv/bin/pip install -r app/requirements.txt
chmod +x app/ferramentas/manutencao/orangepi-smoke-test.sh
./app/ferramentas/manutencao/orangepi-smoke-test.sh /var/lib/dds-coletor-teste
```

O teste recusa caminhos conhecidos de produção e valida os dois arquivos GZIP
gerados. Com TLS seguro (padrão), use `ROTALOG_CA_BUNDLE` caso o Orange Pi
precise de uma cadeia de certificados corporativa. Não use o diretório de dados
da instância ativa.

### Passo 1: Parar o serviço antigo
```bash
sudo systemctl stop rotalog
```

### Passo 2: Clonar ou atualizar o projeto
```bash
cd /home/orangepi/dds-coletor-rtl
git pull --ff-only
```

### Passo 3: Ativar o virtualenv e atualizar dependências
```bash
source .venv-3.14/bin/activate
pip install -r app/requirements.txt
```

### Passo 4: Testar a execução manual (1 ciclo)
```bash
.venv-3.14/bin/python main.py --once --firebase
```
Se o terminal exibir `{"status": "success", ...}`, a coleta e o envio funcionaram perfeitamente!

### Passo 5: Atualizar e reiniciar o serviço systemd
```bash
sudo cp app/servicos/systemd/rotalog.service /etc/systemd/system/rotalog.service
sudo systemctl daemon-reload
sudo systemctl enable rotalog
sudo systemctl restart rotalog
```

### Passo 6: Monitorar o serviço
```bash
# Acompanhar logs em tempo real
journalctl -u rotalog -f

# Ou abrir o painel gráfico interativo via SSH
cd /home/orangepi/dds-coletor-rtl
.venv-3.14/bin/python tui.py --view
```
