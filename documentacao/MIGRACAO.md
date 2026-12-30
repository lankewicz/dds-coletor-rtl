# Migração do DDS para app/ e dados/

O diretório do projeto continua em `/home/orangepi/dds-coletor-rtl`. O Python
dos serviços continua em `.venv-3.14`. Os arquivos em `app/` podem ser
distribuídos sem transportar as credenciais de outro equipamento.

## Antes de atualizar os Oranges

Faça o ensaio primeiro no DDS-02 com o coletor desligado. A mudança de layout
não implementa promoção automática. Não ative dois coletores para a mesma empresa.
Mantenha os UUIDs, o fstab e os marcadores atuais de cada equipamento.
Verifique se a versão publicada já contém `app/` antes de trocar os serviços.

1. Na raiz do projeto, registre `git status --short`, `git rev-parse HEAD`,
   `findmnt -M /mnt/ssd -o SOURCE,UUID,TARGET,OPTIONS` e os serviços e timers
   ativos. Preserve alterações locais, inclusive os antigos arquivos .bak.
2. Antes de alterar o equipamento, salve uma cópia da instalação, dos arquivos
   locais de configuração, das unidades instaladas e da base de contingência.
   Proteja o backup das credenciais. Pare os timers antes dos serviços.
   Aguarde a conclusão de ciclos em andamento, feche a TUI e confira se há
   processos de coleta executados manualmente.
3. Atualize o código com a versão aprovada. Se o Git reportar divergência ou
   arquivos em conflito, preserve-os e resolva a divergência antes de continuar.
   Não misture o conteúdo das duas bases de dados.

## Configuração de cada máquina

Use o usuário `orangepi` na raiz do projeto, com os serviços parados. Execute
apenas depois de conferir a cópia de segurança.

```bash
cd /home/orangepi/dds-coletor-rtl
umask 077
mkdir -p dados/configuracoes dados/credenciais
chmod 700 dados/configuracoes dados/credenciais
for f in .env .storage.env .torre-api.env; do
  if [ -f "$f" ]; then cp -n -- "$f" dados/configuracoes/; fi
done
for f in firebase_config.json firebase_credentials.json serviceAccountKey.json; do
  if [ -f "$f" ]; then cp -n -- "$f" dados/credenciais/; fi
done
find dados/configuracoes dados/credenciais -type f -exec chmod 600 {} +
```

Os comandos preservam arquivos de destino existentes. Confira se correspondem
ao próprio equipamento. Verifique `FLEET_NODE_ID` sem exibir o resto do
arquivo. Se houver referências absolutas a credenciais, atualize-as. Os
serviços passam a executar dentro de `app/`. Prefira caminhos absolutos nas
configurações de dispositivos e certificados.

Para a contingência, se houver uma base local antiga, preserve a árvore inteira
e os arquivos pendentes. O comando abaixo só move essa pasta do cartão se o
destino não existir. Antes, confira se a pasta não é uma montagem, se está no
cartão e se não há uma coleta em andamento.

```bash
if [ -d dados-local ] && [ ! -L dados-local ] && ! mountpoint -q dados-local &&
   [ ! -e dados/contingencia ] && [ ! -L dados/contingencia ]; then
  mv -nT -- dados-local dados/contingencia
fi
```

Se as duas pastas contiverem arquivos, interrompa a migração e reconcilie os
dados. Confira caminhos absolutos em filas antigas antes de mover uma base
com pendências. A instalação ainda aceita a base antiga como contingência se
ela for a única preenchida. Confira também `FLEET_DATA_DIR` e aponte-o para
o mesmo caminho lógico do cartão ou remova a variável para usar o padrão.

Em `dados/configuracoes/.storage.env`, mantenha as opções próprias da máquina.
Exemplo para uma contingência já migrada:

```dotenv
DDS_STORAGE_MODE=auto
DDS_SSD_MOUNT=/mnt/ssd
DDS_CARD_DATA_DIR=/home/orangepi/dds-coletor-rtl/dados/contingencia
```

Se já houver `DDS_STORAGE_UUIDS`, preserve a lista. O modo automático confere a
montagem e o marcador da empresa. Se o cartão tiver índice mais novo, o DDS
permanece nele até reconciliação. A coleta única exige o SSD válido. O processo
diário ainda tenta a reconciliação normal se a coleta única falhar. Não há
fusão de dados, retorno automático a quente nem formatação do disco.

## Conferência antes da ativação

```bash
.venv-3.14/bin/python -m pip install -r app/requirements.txt
.venv-3.14/bin/python -m pip check
.venv-3.14/bin/python -B app/ferramentas/instalacao/prepare_ssd.py
.venv-3.14/bin/python -B main.py --help
.venv-3.14/bin/python -B tui.py --help
```

O diagnóstico é de leitura. Para um SSD existente, espere `mode=ssd`,
`reason=registered-ssd` e o UUID físico daquele Orange. Se o cartão foi
selecionado, investigue o motivo antes de iniciar o serviço. Não use
`--apply` nos discos já registrados.

Reinstale somente as unidades que cada Orange já utiliza. Os modelos ficam em
`app/servicos/systemd/`. Exemplo para o serviço principal, sem ativá-lo:

```bash
sudo install -m 0644 app/servicos/systemd/rotalog.service /etc/systemd/system/
sudo systemctl daemon-reload
systemctl cat rotalog.service
```

Faça a mesma conferência para os serviços de histórico, coleta única, agente e
API que estavam instalados. O timer mensal antigo permanece desnecessário.
Restaure apenas os serviços e timers apropriados ao papel de cada máquina.
Confira o destino efetivo nos registros e a continuidade da primeira coleta.
Somente depois retire as configurações antigas da raiz, mantendo o backup.

Se precisar reverter, pare os escritores, recupere o código, as unidades e os
caminhos anteriores e confira as filas antes de reativar. Preserve as gravações
novas. Nunca restaure um índice antigo sobre a base atual.
