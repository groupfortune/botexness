# Bot Exness

Bot de Telegram para consultar o vinculo de clientes com uma conta parceira Exness, liberar convites para o canal VIP e oferecer suporte.

Esta versao inicial corresponde aos arquivos Python existentes em `/var/www/bots/exness` na VPS. As dependencias listadas correspondem as versoes instaladas nesse ambiente.

## Arquivos principais

- `bot.py`: cadastro, verificacao de vinculo, convites, comandos administrativos e campanhas.
- `bot_growth.py`: identificacao da origem de leads e resolucao de identificadores de clientes.
- `bot_journeys.py`: orientacoes opcionais, inscricoes e controle de entregas.
- `support_store.py`: historico e operacoes da caixa de atendimento.
- `backfill_client_uids.py`: preenchimento de identificadores de clientes antigos.
- `debug_exness_reports.py`: diagnostico da integracao de relatorios.

## Preparacao de um ambiente separado

Requer Python com suporte a `zoneinfo` e `asyncio.to_thread`, MySQL e acesso as APIs de Telegram e Exness. O controle de instancia utiliza `fcntl`, disponivel em Linux e macOS.

```sh
git clone https://github.com/groupfortune/botexness.git
cd botexness
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Preencha o `.env` com token do bot, ID do canal, IDs dos administradores, credenciais Exness e conexao MySQL. `TELEGRAM_ADMIN_IDS` aceita IDs numericos separados por virgula. O usuario MySQL precisa poder criar e atualizar as tabelas utilizadas pelo bot. O bot precisa das permissoes de administrador necessarias para criar convites e acompanhar a entrada no canal.

Depois de configurar um bot e um banco proprios para o ambiente:

```sh
python3 bot.py
```

## Producao

O bot existente na VPS e executado pelo gerenciador de processos atual. O vinculo com este repositorio nao configura deploy automatico. Nao inicie outro processo usando o mesmo token enquanto o bot de producao estiver ativo.

Credenciais, historico de usuarios, bancos de dados, logs e backups permanecem fora do Git. O arquivo `.env.example` contem somente os nomes das configuracoes. As orientacoes automaticas possuem configuracao propria no banco e nao sao ativadas pela instalacao das dependencias.
