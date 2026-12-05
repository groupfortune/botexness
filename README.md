# Bot Exness

Bot de Telegram para consultar o vinculo de clientes com uma conta parceira Exness, liberar convites para o canal VIP e oferecer suporte.

A base deste projeto foi importada de `/var/www/bots/exness` na VPS. As dependencias listadas correspondem as versoes instaladas nesse ambiente.

## Arquivos principais

- `bot.py`: cadastro, verificacao de vinculo, convites, comandos administrativos e campanhas.
- `bot_growth.py`: identificacao da origem de leads e resolucao de identificadores de clientes.
- `bot_journeys.py`: orientacoes opcionais, inscricoes e controle de entregas.
- `support_store.py`: historico e operacoes da caixa de atendimento.
- `vip_flow.py`: regras de e-mail, vinculo e etapas do cadastro.
- `vip_handlers.py`: cadastro guiado, consultas em segundo plano e admissao no VIP.
- `vip_store.py`: estado persistente, eventos, protecao contra duplicidade e convites.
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

## Fluxo de entrada no VIP

O menu retoma o cadastro a partir do e-mail salvo ou da aprovacao existente. Quem ja tem conta consulta o vinculo antes de receber orientacoes sobre parceiro. Falhas de API e respostas inconclusivas permitem tentar novamente ou pedir suporte, sem exigir outro cadastro.

Para pessoas ainda nao aprovadas, o cadastro pelo link de indicacao aparece em destaque no inicio e na retomada do cadastro. O primeiro botao abre diretamente a Exness, sem uma tela intermediaria. Depois de criar a conta, a pessoa retorna ao bot para informar o e-mail e consultar o vinculo.

As consultas rodam em segundo plano, com ate quatro consultas simultaneas e uma consulta em andamento por pessoa. Repetir a mesma consulta exige um intervalo minimo de 30 segundos. Relatorios e disparos administrativos tambem rodam em segundo plano; somente uma campanha pode executar por vez.

Novos convites expiram em 24 horas e utilizam solicitacao de entrada. O bot aprova automaticamente somente o Telegram ao qual o convite foi associado e que consta como aprovado. Convites de outros administradores continuam sob controle deles. Links antigos, emitidos antes desta versao, nao sao revogados em massa.

Novas aprovacoes impedem reutilizar o mesmo e-mail ou identificador de cliente em outro Telegram. Duplicidades historicas sao preservadas para revisao humana. A confirmacao de vinculo continua sendo feita pela API Exness; ela nao constitui uma verificacao independente da titularidade do e-mail.

Os botoes de ajuda abrem diretamente o WhatsApp do atendimento em `https://wa.me/5547984727713`. O comando `/suporte` e os botoes de atendimento em mensagens antigas tambem apresentam esse contato. Nenhuma mensagem e enviada automaticamente ao WhatsApp; a pessoa abre a conversa e escreve sua duvida. O historico de mensagens recebidas no Telegram permanece disponivel na caixa existente.

O inicio da nova versao cria as tabelas adicionais `vip_states`, `vip_events` e `vip_invites`. Os registros existentes permanecem preservados. O usuario MySQL precisa de permissao de criacao dessas tabelas. O bot precisa da permissao `can_invite_users` para aprovar solicitacoes de entrada.

## Medicao e acompanhamento

- `/origens`: gera links para Instagram, YouTube e TikTok; aceita ate dez nomes de campanha como argumentos.
- `/funil [dias]`: mostra uma coorte de cadastros e pessoas distintas por origem e acao observada. O padrao e 30 dias.
- `/pausar_orientacoes`: pausa os lembretes opcionais. Acoes de cadastro nao cancelam uma inscricao ja consentida; `/suporte` e duvidas recebidas pelo bot pausam os envios. Cliques diretos em links externos nao geram eventos no Telegram.

As origens so passam a ser identificadas quando os links de campanha sao compartilhados e utilizados. Eventos novos nao reconstroem o historico anterior. A ativacao das orientacoes e o envio de campanhas continuam sendo operacoes explicitas; nenhuma inscricao historica e reativada pela atualizacao.

## Verificacao

```sh
python3 -m unittest discover -s tests -v
```

Os testes locais simulam Telegram e Exness. Os testes de MySQL sao opcionais e so executam com `EXNESS_TEST_MYSQL=1` e `MYSQL_DATABASE=botexness_test_...`, apontando para um banco descartavel previamente criado. Eles apagam apenas os dados desse banco de testes. Nunca configure esse modo com um banco real.
