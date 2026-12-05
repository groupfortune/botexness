"""Cadastro guiado e verificacoes em segundo plano no unico bot existente."""
import asyncio
from datetime import datetime, timedelta, timezone

from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Keyboard

import vip_store as store
from vip_flow import WHATSAPP_SUPPORT_URL, member_is_present, normalize_email


def whatsapp_button():
    return Button('💬 Ajuda no WhatsApp', url=WHATSAPP_SUPPORT_URL)


def keyboard(rows):
    return Keyboard([[whatsapp_button() if action == 'falar_suporte' else Button(label, callback_data=action)
                      for label, action in row] for row in rows])


def signup_keyboard(signup_url, rows):
    return Keyboard([[Button('🚀 Criar conta Exness pelo meu link', url=signup_url)],
                     *keyboard(rows).inline_keyboard])


def recovery_keyboard(partner_help=False, signup_url=None):
    rows = [[('🔎 Verificar novamente', 'verificar_novamente')],
            [('✏️ Corrigir e-mail', 'corrigir_email')]]
    if partner_help:
        rows.append([('Como consultar meu parceiro?', 'ajuda_parceiro')])
    rows.extend([[('💬 Preciso de ajuda', 'falar_suporte')], [('Voltar ao início', 'menu_vip')]])
    return signup_keyboard(signup_url, rows) if signup_url else keyboard(rows)


class VipOnboarding:
    def __init__(self, legacy):
        self.legacy = legacy
        self.jobs = {}
        self.semaphore = None

    async def record(self, telegram_id, kind, key=None):
        try:
            await asyncio.to_thread(store.event, telegram_id, kind, key)
        except Exception:
            print('[vip] Registro de evento indisponível.')

    async def acknowledge(self, update):
        if update.callback_query:
            await update.callback_query.answer()

    async def whatsapp_support(self, update, context):
        await self.acknowledge(update)
        await self.record(update.effective_user.id, 'suporte_aberto', str(update.update_id))
        await update.effective_message.reply_text(
            'Para receber ajuda, fale com nosso atendimento pelo WhatsApp: +55 47 98472-7713.\n\n'
            'Toque no botão abaixo para abrir a conversa.',
            reply_markup=Keyboard([[whatsapp_button()],
                                   [Button('Voltar ao cadastro', callback_data='menu_vip')]]))

    async def menu(self, update, context):
        await self.acknowledge(update)
        user = update.effective_user
        await asyncio.to_thread(self.legacy.registrar_lead_inicio, user,
                                self.legacy.source_from_args(context.args) if not update.callback_query else None)
        current = await asyncio.to_thread(store.state, user.id)
        await asyncio.to_thread(store.set_mode, user.id, 'menu')
        await self.record(user.id, 'menu', str(update.update_id))
        context.user_data.pop('vip_email_candidate', None)
        if current['approved']:
            try:
                member = await context.bot.get_chat_member(self.legacy.CANAL_ID, user.id)
                if member_is_present(member):
                    if not current['entrou_canal_at'] or current['saiu_canal_at']:
                        await asyncio.to_thread(self.legacy.registrar_lead_entrou_canal, user)
                    text = '✅ Você já está no VIP de operações ao vivo de Forex.\n\nSeu acesso está liberado. Use as opções abaixo quando precisar.'
                else:
                    if current['entrou_canal_at'] and not current['saiu_canal_at']:
                        await asyncio.to_thread(self.legacy.registrar_lead_saiu_canal, user)
                    text = '✅ Etapa 3 de 3: entrar no VIP\n\nSeu cadastro já está aprovado. Toque abaixo para receber seu convite.'
            except Exception:
                text = '✅ Seu cadastro já está aprovado.\n\nReceba seu convite pelo botão abaixo.'
            rows = [[('🔗 Entrar no VIP', 'receber_convite_canal')], [('💬 Falar com suporte', 'falar_suporte')]]
            markup = keyboard(rows)
        elif current['ultimo_email']:
            text = ('🔎 Etapa 2 de 3: verificar seu cadastro\n\n'
                    f"E-mail informado: {current['ultimo_email']}\n\n"
                    'Se ainda não criou sua conta pelo meu link, comece pelo primeiro botão. '
                    'Se já criou, consulte o vínculo novamente ou corrija o e-mail informado.')
            await update.effective_message.reply_text(text, reply_markup=recovery_keyboard(signup_url=self.legacy.EXNESS_SIGNUP_URL))
            return
        elif current['ja_criei_at']:
            await self.ask_email(update, context, acknowledge=False, register=False)
            return
        else:
            text = ('👋 Bem-vindo ao VIP de operações ao vivo de Forex!\n\n'
                    'Comece criando sua conta Exness pelo meu link para vincular seu cadastro ao nosso parceiro.\n\n'
                    '1. Toque em “Criar conta Exness pelo meu link” e conclua o cadastro.\n'
                    '2. Volte aqui, toque em “Já criei minha conta” e envie o e-mail cadastrado.\n'
                    '3. Com o vínculo confirmado, receba o convite e entre no VIP.\n\n'
                    'Etapa 1 de 3: criar sua conta pelo meu link. Nunca envie sua senha.\n\n'
                    'Já possui conta? Use a opção abaixo para consultar o vínculo.')
            rows = [[('✅ Já criei minha conta', 'ja_criei_conta')],
                    [('🔁 Já tenho conta Exness', 'ja_tenho_conta')],
                    [('💬 Preciso de ajuda', 'falar_suporte')]]
            markup = signup_keyboard(self.legacy.EXNESS_SIGNUP_URL, rows)
        await update.effective_message.reply_text(text, reply_markup=markup)

    async def create_account(self, update, context):
        await self.acknowledge(update)
        await self.record(update.effective_user.id, 'cadastro_orientacao', str(update.update_id))
        rows = [[Button('🚀 Abrir cadastro Exness', url=self.legacy.EXNESS_SIGNUP_URL)],
                [Button('✅ Já criei: verificar meu e-mail', callback_data='ja_criei_conta')],
                [Button('Já tenho conta', callback_data='ja_tenho_conta')],
                [whatsapp_button()]]
        await update.effective_message.reply_text(
            'Etapa 1 de 3: criar sua conta\n\nAbra o cadastro pelo botão abaixo. '
            'Depois de concluir, volte aqui e toque em “Já criei”.\n\n'
            'Se você já tem uma conta, consulte primeiro o vínculo usando seu e-mail.', reply_markup=Keyboard(rows))

    async def ask_email(self, update, context, acknowledge=True, register=True):
        if acknowledge:
            await self.acknowledge(update)
        current = await asyncio.to_thread(store.state, update.effective_user.id)
        if current['approved']:
            await self.send_invite(update.effective_message, context.bot, update.effective_user.id)
            return
        if register:
            await asyncio.to_thread(self.legacy.registrar_lead_ja_criei, update.effective_user)
        await asyncio.to_thread(store.set_mode, update.effective_user.id, 'email')
        context.user_data.pop('vip_email_candidate', None)
        await update.effective_message.reply_text(
            'Etapa 2 de 3: consultar sua conta\n\nEnvie o e-mail cadastrado na Exness. '
            'Vou verificar seu vínculo antes de orientar qualquer alteração.\n\n'
            'Se ainda não criou sua conta pelo meu link, use o primeiro botão e depois volte para enviar o e-mail.\n\n'
            'Exemplo: seuemail@gmail.com\nNunca envie sua senha.',
            reply_markup=signup_keyboard(self.legacy.EXNESS_SIGNUP_URL,
                                         [[('💬 Preciso de ajuda', 'falar_suporte')], [('Voltar ao início', 'menu_vip')]]))

    async def partner_help(self, update, context):
        await self.acknowledge(update)
        rows = []
        if self.legacy.EXNESS_TUTORIAL_VIDEO_URL:
            rows.append([Button('▶️ Ver tutorial', url=self.legacy.EXNESS_TUTORIAL_VIDEO_URL)])
        rows.extend([[Button('🔎 Já solicitei: verificar vínculo', callback_data='verificar_novamente')],
                     [whatsapp_button()],
                     [Button('✏️ Corrigir meu e-mail', callback_data='corrigir_email')]])
        await update.effective_message.reply_text(
            'Se o e-mail estiver correto e o vínculo ainda não aparecer, entre na sua área pessoal da Exness '
            'e consulte o suporte sobre o parceiro da sua conta.\n\n'
            f'Nosso link de parceiro: {self.legacy.EXNESS_SIGNUP_URL}\n\n'
            'Se precisar solicitar uma troca, siga as condições e o prazo informados pela própria Exness. '
            'Após a confirmação, volte aqui para verificar novamente. Você também pode pedir ajuda abaixo.',
            reply_markup=Keyboard(rows))

    async def retry(self, update, context):
        await self.acknowledge(update)
        current = await asyncio.to_thread(store.state, update.effective_user.id)
        if current['approved']:
            await self.send_invite(update.effective_message, context.bot, update.effective_user.id)
        elif current['ultimo_email']:
            await self.verify(update, context, current['ultimo_email'], current=current)
        else:
            await self.ask_email(update, context, acknowledge=False)

    async def confirm_email(self, update, context):
        await self.acknowledge(update)
        email = context.user_data.pop('vip_email_candidate', None)
        if not email:
            await self.ask_email(update, context, acknowledge=False)
            return
        await self.verify(update, context, email)

    async def receive(self, update, context):
        user, message = update.effective_user, update.effective_message
        current = await asyncio.to_thread(store.state, user.id)
        text = message.text or ''
        if current['mode'] == 'support':
            await self.legacy.avisar_admins_mensagem_usuario(context, user, self.legacy.conteudo_da_mensagem(update),
                                                           message_id=message.message_id, private_chat=True)
            await self.legacy.responder_aviso_atendimento(update)
            return
        email = normalize_email(text)
        candidate = normalize_email(text, allow_sentence=True) if current['mode'] == 'email' else None
        if not email and candidate:
            context.user_data['vip_email_candidate'] = candidate
            await message.reply_text(f'Encontrei este e-mail: {candidate}\n\nQuer consultar o vínculo dessa conta?',
                                     reply_markup=keyboard([[('✅ Confirmar e-mail', 'confirmar_email')], [('✏️ Digitar outro', 'corrigir_email')]]))
            return
        if email:
            if current['approved']:
                await self.send_invite(message, context.bot, user.id)
            else:
                await self.verify(update, context, email, current=current)
        elif current['mode'] == 'email':
            await message.reply_text('Não consegui identificar um único e-mail. Envie o endereço completo cadastrado na Exness, '
                                     'por exemplo: seuemail@gmail.com.', reply_markup=keyboard([
                                         [('💬 Pedir ajuda', 'falar_suporte')], [('Voltar ao início', 'menu_vip')]]))
        else:
            await self.legacy.avisar_admins_mensagem_usuario(context, user, self.legacy.conteudo_da_mensagem(update),
                                                           message_id=message.message_id, private_chat=True)
            await self.legacy.responder_aviso_atendimento(update, incluir_orientacao_email=not current['approved'])

    async def verify(self, update, context, email, current=None):
        tid, message = update.effective_user.id, update.effective_message
        if tid in self.jobs:
            await message.reply_text('Sua consulta já está em andamento. Vou responder aqui assim que terminar.')
            return
        current = current or await asyncio.to_thread(store.state, tid)
        checked = current.get('checked_at')
        if checked and current.get('ultimo_email') == email:
            remaining = 30 - (datetime.now(timezone.utc).replace(tzinfo=None) - checked).total_seconds()
            if remaining > 0:
                await message.reply_text(f'Aguarde {int(remaining) + 1} segundos antes de consultar novamente.', reply_markup=recovery_keyboard())
                return
        if len(self.jobs) >= 100:
            await message.reply_text('Há muitas consultas em andamento. Tente novamente em instantes.', reply_markup=recovery_keyboard())
            return
        await asyncio.to_thread(self.legacy.registrar_lead_email_enviado, update.effective_user, email)
        await asyncio.to_thread(store.set_mode, tid, 'retry')
        await self.record(tid, 'email_enviado', str(update.update_id))
        await message.reply_text('🔎 Etapa 2 de 3: verificando sua conta. Você receberá o resultado nesta conversa.')
        self.jobs[tid] = context.application.create_task(self._verify(update, context, email), update=update)

    async def _verify(self, update, context, email):
        tid, message = update.effective_user.id, update.effective_message
        if self.semaphore is None:
            self.semaphore = asyncio.Semaphore(4)
        try:
            async with self.semaphore:
                status, data = await asyncio.to_thread(self.legacy.verificar_status_afiliacao, email)
                current = await asyncio.to_thread(store.state, tid)
                if current['approved']:
                    await self.send_invite(message, context.bot, tid)
                    return
                await asyncio.to_thread(store.validation, tid, status)
                await self.record(tid, 'vinculo_' + status, str(update.update_id))
                if status == 'vinculado':
                    await asyncio.to_thread(self.legacy.aprovar_usuario, tid, email, data.get('client_uid'))
                    await self.record(tid, 'aprovado', str(update.update_id))
                    await self.send_invite(message, context.bot, tid, '✅ Etapa 3 de 3: seu acesso foi aprovado!')
                elif status == 'nao_vinculado':
                    await message.reply_text(
                        'Ainda não apareceu um vínculo confirmado para esse e-mail.\n\n'
                        'Confira o endereço informado. Se o cadastro ou uma alteração forem recentes, '
                        'a atualização pode ainda estar pendente. Você pode verificar novamente ou pedir ajuda.',
                        reply_markup=recovery_keyboard(partner_help=True))
                else:
                    await message.reply_text(
                        'A consulta à Exness está indisponível ou não trouxe uma resposta conclusiva.\n\n'
                        'Seu e-mail está salvo. Tente novamente em instantes ou peça ajuda para consultar seu cadastro.',
                        reply_markup=recovery_keyboard())
        except store.AccountAlreadyLinked as exc:
            await asyncio.to_thread(store.validation, tid, 'conta_ja_cadastrada')
            await self.record(tid, 'conta_ja_cadastrada', str(update.update_id))
            await message.reply_text(str(exc), reply_markup=recovery_keyboard())
        except asyncio.CancelledError:
            raise
        except Exception:
            print('[vip] Consulta interrompida; cadastro disponível para nova tentativa.')
            await message.reply_text('Não consegui concluir sua consulta agora. Use “Verificar novamente” ou peça ajuda abaixo.',
                                     reply_markup=recovery_keyboard())
        finally:
            self.jobs.pop(tid, None)

    async def generate_invite(self, bot, telegram_id):
        existing = await asyncio.to_thread(store.active_invite, telegram_id)
        if existing:
            return existing
        expires = datetime.now(timezone.utc) + timedelta(hours=24)
        invitation = await bot.create_chat_invite_link(chat_id=self.legacy.CANAL_ID, creates_join_request=True,
                                                       expire_date=expires, name='vip:' + str(telegram_id))
        try:
            await asyncio.to_thread(store.save_invite, invitation.invite_link, telegram_id, expires)
        except Exception:
            await bot.revoke_chat_invite_link(self.legacy.CANAL_ID, invitation.invite_link)
            raise
        return invitation.invite_link

    async def send_invite(self, message, bot, telegram_id, text='✅ Seu acesso está aprovado!'):
        try:
            link = await self.generate_invite(bot, telegram_id)
            await message.reply_text(text + '\n\nToque no botão e solicite a entrada. '
                                     'O bot confirma automaticamente o Telegram aprovado. O convite vale por 24 horas. '
                                     'Se precisar de outro, use /convite.',
                                     reply_markup=Keyboard([[Button('✅ Entrar no VIP', url=link)],
                                                            [whatsapp_button()]]))
            await self.record(telegram_id, 'convite_entregue')
        except Exception:
            print('[vip] Convite indisponível; aprovação preservada.')
            await message.reply_text('Seu acesso está aprovado, mas não consegui entregar o convite agora. '
                                     'Tente novamente pelo botão ou peça ajuda.', reply_markup=keyboard([
                                         [('🔗 Gerar convite', 'receber_convite_canal')], [('💬 Pedir ajuda', 'falar_suporte')]]))

    async def invite_callback(self, update, context):
        await self.acknowledge(update)
        current = await asyncio.to_thread(store.state, update.effective_user.id)
        if current['approved']:
            await self.send_invite(update.effective_message, context.bot, update.effective_user.id)
        else:
            await self.ask_email(update, context, acknowledge=False)

    async def join_request(self, update, context):
        request = update.chat_join_request
        if not request or request.chat.id != self.legacy.CANAL_ID or not request.invite_link:
            return
        link = request.invite_link.invite_link
        invitation = await asyncio.to_thread(store.invite, link)
        if not invitation:
            return  # Convites de outros administradores continuam sob controle deles.
        valid = (invitation['telegram_id'] == request.from_user.id and not invitation['consumed_at']
                 and invitation['expires_at'] > datetime.now(timezone.utc).replace(tzinfo=None))
        approved = valid and await asyncio.to_thread(self.legacy.usuario_aprovado, request.from_user.id)
        if not approved:
            await request.decline()
            return
        await request.approve()
        await asyncio.to_thread(store.consume_invite, link)
        await asyncio.to_thread(self.legacy.registrar_lead_entrou_canal, request.from_user)
        await self.record(request.from_user.id, 'entrada_confirmada', str(update.update_id))
        try:
            await context.bot.revoke_chat_invite_link(self.legacy.CANAL_ID, link)
        except Exception:
            print('[vip] Convite consumido registrado; revogação pendente.')
