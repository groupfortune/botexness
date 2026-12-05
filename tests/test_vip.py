import asyncio
import contextlib
import io
import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault('TOKEN', '123456789:OFFLINE_TEST_TOKEN')
os.environ.setdefault('CANAL_ID', '-1000000000000')

import bot
import debug_exness_reports
import vip_store
from vip_flow import affiliation_status, is_progress_action, normalize_email, same_uid
from vip_handlers import VipOnboarding, recovery_keyboard


def current(**kwargs):
    value = dict(approved=False, ultimo_email=None, ja_criei_at=None, entrou_canal_at=None,
                 saiu_canal_at=None, mode='menu', checked_at=None, validation_status=None)
    value.update(kwargs)
    return value


def fixture(text='test@example.invalid', callback=None, tid=9001):
    user = NS(id=tid, username='test', first_name='Teste', last_name=None)
    message = NS(text=text, caption=None, photo=[], message_id=10, reply_text=AsyncMock())
    query = NS(data=callback, answer=AsyncMock(), message=message, from_user=user) if callback else None
    update = NS(update_id=100, effective_user=user, effective_chat=NS(type='private'),
                effective_message=message, message=None if query else message, callback_query=query)
    def create_task(coro, **kwargs):
        return asyncio.create_task(coro)
    context = NS(args=[], user_data={}, application=NS(create_task=create_task, bot_data={}),
                 bot=NS(get_chat_member=AsyncMock(return_value=NS(status='left')),
                        create_chat_invite_link=AsyncMock(return_value=NS(invite_link='https://t.me/+test')),
                        revoke_chat_invite_link=AsyncMock(), send_message=AsyncMock()))
    return update, context


class FlowRules(unittest.TestCase):
    def test_explicit_denial_cannot_be_overridden_by_uid(self):
        self.assertEqual(affiliation_status({'affiliation': False, 'client_uid': 'test-uid'}), 'nao_vinculado')
        self.assertEqual(affiliation_status({'affiliation': {'active': False, 'client_uid': 'x'}}), 'nao_vinculado')

    def test_inconclusive_responses_are_not_negative_or_approved(self):
        for value in ({}, [], None, {'affiliation': 'unknown'}, {'client_uid': 12}):
            self.assertEqual(affiliation_status(value), 'erro')
        self.assertEqual(affiliation_status({'affiliation': True}), 'vinculado')
        self.assertEqual(affiliation_status({'client_uid': 'verified-client'}), 'vinculado')

    def test_email_sentence_requires_opt_in_to_extraction(self):
        self.assertEqual(normalize_email(' USER@EXAMPLE.COM '), 'user@example.com')
        self.assertIsNone(normalize_email('Meu e-mail é user@example.com'))
        self.assertEqual(normalize_email('Meu e-mail é user@example.com', True), 'user@example.com')
        self.assertIsNone(normalize_email('a@example.com ou b@example.com', True))
        self.assertIsNone(normalize_email('a@@example.com'))

    def test_only_real_uid_prefixes_match(self):
        uid = '12345678-1234-4234-8234-123456789012'
        self.assertTrue(same_uid('12345678', uid))
        self.assertTrue(same_uid(uid, '12345678'))
        self.assertFalse(same_uid('', uid))
        self.assertFalse(same_uid('123', uid))

    def test_progress_preserves_consent_but_support_and_opt_out_do_not(self):
        for action in ('ja_criei_conta', 'ja_tenho_conta', 'verificar_novamente', 'corrigir_email'):
            self.assertTrue(is_progress_action(callback=action))
        for text in ('/start src_instagram', '/convite', '/start@TestBot', 'a@example.com'):
            self.assertTrue(is_progress_action(text))
        for text in ('/suporte', '/parar_orientacoes', '/pausar_orientacoes', 'preciso de ajuda'):
            self.assertFalse(is_progress_action(text))


class ExnessResponses(unittest.TestCase):
    def test_concurrent_session_refresh_does_not_invalidate_other_queries(self):
        response = NS(status_code=200, json=lambda: {'token': 'new-synthetic-token'})
        with patch.object(bot, 'token_cache', 'expired-synthetic-token'), patch.object(bot, 'token_expiry', time.time() + 100), \
                patch.object(bot.requests, 'post', return_value=response) as request:
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: bot.login_exness(force=True, invalid_token='expired-synthetic-token'), range(4)))
            self.assertEqual(results, ['new-synthetic-token'] * 4)
            request.assert_called_once()

    @patch.object(bot, 'login_exness', return_value='synthetic')
    @patch.object(bot, '_chamar_api_afiliado')
    def test_server_error_and_absent_affiliation_are_distinct(self, request, login):
        request.return_value = NS(status_code=503, headers={}, json=Mock())
        self.assertEqual(bot.verificar_status_afiliacao('a@example.invalid')[0], 'erro')
        request.return_value = NS(status_code=200, json=lambda: {'affiliation': False})
        self.assertEqual(bot.verificar_status_afiliacao('a@example.invalid')[0], 'nao_vinculado')

    @patch.object(bot, 'login_exness', return_value='synthetic')
    @patch.object(bot, '_chamar_api_afiliado')
    def test_expired_session_refreshes_once(self, request, login):
        request.side_effect = [NS(status_code=401), NS(status_code=200, json=lambda: {'affiliation': True})]
        self.assertEqual(bot.verificar_status_afiliacao('a@example.invalid')[0], 'vinculado')
        self.assertEqual(request.call_count, 2)
        login.assert_any_call(force=True, invalid_token='synthetic')

    def test_diagnostic_does_not_print_credentials(self):
        response = NS(status_code=200, headers={'content-type': 'application/json'},
                      json=lambda: {'token': 'PRIVATE_TOKEN', 'email': 'private@example.invalid'})
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            debug_exness_reports.compact_response(response)
        self.assertNotIn('PRIVATE_TOKEN', output.getvalue())
        self.assertNotIn('private@example.invalid', output.getvalue())


class Handlers(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.vip = VipOnboarding(bot)
        self.patches = [patch.object(vip_store, 'state', return_value=current()),
                        patch.object(vip_store, 'set_mode'), patch.object(vip_store, 'validation'),
                        patch.object(vip_store, 'event'), patch.object(vip_store, 'save_invite'),
                        patch.object(vip_store, 'active_invite', return_value=None),
                        patch.object(bot, 'registrar_lead_inicio'), patch.object(bot, 'registrar_lead_ja_criei'),
                        patch.object(bot, 'registrar_lead_email_enviado'), patch.object(bot, 'registrar_lead_entrou_canal'),
                        patch.object(bot, 'registrar_lead_saiu_canal')]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    async def test_existing_account_is_checked_before_partner_change(self):
        update, context = fixture(callback='ja_tenho_conta')
        await self.vip.ask_email(update, context)
        text = update.effective_message.reply_text.call_args.args[0]
        self.assertIn('e-mail', text)
        self.assertNotIn('Trocar parceiro', text)
        self.assertNotIn('3 dias', text)

    async def test_signup_is_first_action_and_opens_exact_partner_link_directly(self):
        update, context = fixture('/start')
        await self.vip.menu(update, context)
        args = update.message.reply_text.call_args
        first = args.kwargs['reply_markup'].inline_keyboard[0][0]
        self.assertEqual(first.url, bot.EXNESS_SIGNUP_URL)
        self.assertEqual(first.url, 'https://one.exnessonelink.com/a/53a4w57r66')
        self.assertIsNone(first.callback_data)
        self.assertIn('pelo meu link', args.args[0])

    async def test_main_menu_help_opens_whatsapp_directly_and_keeps_referral_first(self):
        update, context = fixture('/start')
        await self.vip.menu(update, context)
        rows = update.message.reply_text.call_args.kwargs['reply_markup'].inline_keyboard
        self.assertEqual(rows[0][0].url, bot.EXNESS_SIGNUP_URL)
        help_button = rows[-1][0]
        self.assertEqual(help_button.url, 'https://wa.me/5547984727713')
        self.assertIsNone(help_button.callback_data)

    async def test_validation_recovery_help_uses_the_same_whatsapp_number(self):
        markup = recovery_keyboard(partner_help=True)
        buttons = [button for row in markup.inline_keyboard for button in row]
        help_buttons = [button for button in buttons if button.url]
        self.assertEqual(len(help_buttons), 1)
        self.assertEqual(help_buttons[0].url, 'https://wa.me/5547984727713')

    async def test_old_support_button_and_command_redirect_to_whatsapp(self):
        for callback in ('falar_suporte', None):
            update, context = fixture('/suporte', callback=callback)
            if callback:
                await bot.falar_suporte_callback(update, context)
                update.callback_query.answer.assert_awaited_once()
            else:
                await bot.suporte(update, context)
            reply = update.effective_message.reply_text.call_args
            self.assertEqual(reply.kwargs['reply_markup'].inline_keyboard[0][0].url, 'https://wa.me/5547984727713')
            self.assertNotIn('assunto do atendimento', reply.args[0])
            vip_store.set_mode.assert_not_called()

    async def test_returning_unapproved_user_keeps_direct_signup_link_visible(self):
        vip_store.state.return_value = current(ultimo_email='a@example.invalid')
        update, context = fixture('/start')
        await self.vip.menu(update, context)
        first = update.message.reply_text.call_args.kwargs['reply_markup'].inline_keyboard[0][0]
        self.assertEqual(first.url, bot.EXNESS_SIGNUP_URL)

    async def test_email_step_keeps_partner_link_available(self):
        update, context = fixture(callback='ja_criei_conta')
        await self.vip.ask_email(update, context)
        first = update.effective_message.reply_text.call_args.kwargs['reply_markup'].inline_keyboard[0][0]
        self.assertEqual(first.url, bot.EXNESS_SIGNUP_URL)

    async def test_approved_menu_never_sends_user_back_to_signup(self):
        vip_store.state.return_value = current(approved=True)
        update, context = fixture('/start')
        await self.vip.menu(update, context)
        markup = update.message.reply_text.call_args.kwargs['reply_markup']
        actions = [button.callback_data for row in markup.inline_keyboard for button in row]
        self.assertIn('receber_convite_canal', actions)
        self.assertNotIn('criar_conta', actions)

    async def test_old_account_button_also_respects_existing_approval(self):
        vip_store.state.return_value = current(approved=True)
        update, context = fixture(callback='ja_criei_conta')
        await self.vip.ask_email(update, context)
        context.bot.create_chat_invite_link.assert_awaited_once()
        bot.registrar_lead_ja_criei.assert_not_called()

    async def test_returning_user_can_retry_saved_email(self):
        vip_store.state.return_value = current(ultimo_email='a@example.invalid')
        update, context = fixture('/start')
        await self.vip.menu(update, context)
        markup = update.message.reply_text.call_args.kwargs['reply_markup']
        self.assertIn('verificar_novamente', [b.callback_data for row in markup.inline_keyboard for b in row])

    async def test_api_failure_never_recommends_another_account(self):
        update, context = fixture()
        with patch.object(bot, 'verificar_status_afiliacao', return_value=('erro', None)), patch.object(bot, 'aprovar_usuario') as approve:
            await self.vip._verify(update, context, update.message.text)
        text = update.message.reply_text.call_args.args[0]
        self.assertIn('indisponível', text)
        self.assertNotIn('nova conta', text)
        approve.assert_not_called()
        context.bot.create_chat_invite_link.assert_not_awaited()

    async def test_negative_affiliation_offers_recovery_without_approval(self):
        update, context = fixture()
        with patch.object(bot, 'verificar_status_afiliacao', return_value=('nao_vinculado', {})), patch.object(bot, 'aprovar_usuario') as approve:
            await self.vip._verify(update, context, update.message.text)
        self.assertIn('vínculo confirmado', update.message.reply_text.call_args.args[0])
        approve.assert_not_called()

    async def test_approval_conflict_does_not_issue_invite(self):
        update, context = fixture()
        with patch.object(bot, 'verificar_status_afiliacao', return_value=('vinculado', {'client_uid': 'x'})), \
                patch.object(bot, 'aprovar_usuario', side_effect=vip_store.AccountAlreadyLinked('Conta já cadastrada.')):
            await self.vip._verify(update, context, update.message.text)
        context.bot.create_chat_invite_link.assert_not_awaited()
        self.assertIn('já cadastrada', update.message.reply_text.call_args.args[0])

    async def test_sentence_email_is_confirmed_before_query(self):
        vip_store.state.return_value = current(mode='email')
        update, context = fixture('Meu e-mail é user@example.com')
        with patch.object(self.vip, 'verify', new_callable=AsyncMock) as verify:
            await self.vip.receive(update, context)
            verify.assert_not_awaited()
            self.assertEqual(context.user_data['vip_email_candidate'], 'user@example.com')
            await self.vip.confirm_email(update, context)
            verify.assert_awaited_once()

    async def test_email_in_support_is_not_treated_as_new_application(self):
        vip_store.state.return_value = current(mode='support')
        update, context = fixture()
        with patch.object(bot, 'avisar_admins_mensagem_usuario', new_callable=AsyncMock) as support, \
                patch.object(bot, 'responder_aviso_atendimento', new_callable=AsyncMock), \
                patch.object(self.vip, 'verify', new_callable=AsyncMock) as verify:
            await self.vip.receive(update, context)
        support.assert_awaited_once()
        verify.assert_not_awaited()

    async def test_repeated_requests_have_one_background_job(self):
        update, context = fixture()
        self.vip.jobs[9001] = NS()
        with patch.object(bot, 'verificar_status_afiliacao') as request:
            await self.vip.verify(update, context, update.message.text)
        request.assert_not_called()
        self.assertIn('andamento', update.message.reply_text.call_args.args[0])

    async def test_retry_cooldown_does_not_call_api(self):
        vip_store.state.return_value = current(ultimo_email='test@example.invalid', checked_at=datetime.now(timezone.utc).replace(tzinfo=None))
        update, context = fixture()
        with patch.object(bot, 'verificar_status_afiliacao') as request:
            await self.vip.verify(update, context, update.message.text)
        request.assert_not_called()
        self.assertFalse(self.vip.jobs)

    async def test_slow_query_does_not_block_other_chat(self):
        entered, release = threading.Event(), threading.Event()
        def slow_query(email):
            entered.set()
            release.wait(2)
            return 'erro', None
        update, context = fixture()
        with patch.object(bot, 'verificar_status_afiliacao', side_effect=slow_query):
            await self.vip.verify(update, context, update.message.text)
            task = self.vip.jobs[9001]
            try:
                await asyncio.wait_for(asyncio.to_thread(entered.wait, 1), 1.5)
                other, second_context = fixture('/start', tid=9002)
                await asyncio.wait_for(self.vip.menu(other, second_context), 0.5)
                self.assertFalse(task.done())
                other.message.reply_text.assert_awaited_once()
            finally:
                release.set()
                await task

    async def test_invite_is_join_request_bound_and_expires(self):
        update, context = fixture()
        await self.vip.send_invite(update.message, context.bot, 9001)
        args = context.bot.create_chat_invite_link.call_args.kwargs
        self.assertTrue(args['creates_join_request'])
        self.assertNotIn('member_limit', args)
        self.assertLess(args['expire_date'], datetime.now(timezone.utc) + timedelta(hours=25))
        self.assertEqual(vip_store.save_invite.call_args.args[1], 9001)

    async def test_unrecorded_invite_is_revoked_and_not_delivered(self):
        vip_store.save_invite.side_effect = RuntimeError('database unavailable')
        update, context = fixture()
        await self.vip.send_invite(update.message, context.bot, 9001)
        context.bot.revoke_chat_invite_link.assert_awaited_once()
        markup = update.message.reply_text.call_args.kwargs['reply_markup']
        urls = [button.url for row in markup.inline_keyboard for button in row if button.url]
        self.assertEqual(urls, ['https://wa.me/5547984727713'])

    async def test_existing_valid_invite_is_reused(self):
        vip_store.active_invite.return_value = 'https://t.me/+existing'
        update, context = fixture()
        await self.vip.send_invite(update.message, context.bot, 9001)
        context.bot.create_chat_invite_link.assert_not_awaited()
        markup = update.message.reply_text.call_args.kwargs['reply_markup']
        self.assertEqual(markup.inline_keyboard[0][0].url, 'https://t.me/+existing')

    async def test_job_failure_does_not_permanently_lock_user(self):
        update, context = fixture()
        self.vip.jobs[9001] = NS()
        with patch.object(bot, 'verificar_status_afiliacao', side_effect=RuntimeError('unavailable')):
            await self.vip._verify(update, context, update.message.text)
        self.assertNotIn(9001, self.vip.jobs)


class JoinRequests(unittest.IsolatedAsyncioTestCase):
    async def scenario(self, expected_tid=9001, actual_tid=9001, expired=False, approved=True, known=True):
        update, context = fixture(tid=actual_tid)
        request = NS(chat=NS(id=bot.CANAL_ID), invite_link=NS(invite_link='https://t.me/+test'),
                     from_user=update.effective_user, approve=AsyncMock(), decline=AsyncMock())
        update.chat_join_request = request
        invitation = dict(telegram_id=expected_tid, consumed_at=None,
                          expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=-1 if expired else 1))
        with patch.object(vip_store, 'invite', return_value=invitation if known else None), \
                patch.object(vip_store, 'consume_invite') as consume, patch.object(vip_store, 'event'), \
                patch.object(bot, 'usuario_aprovado', return_value=approved), \
                patch.object(bot, 'registrar_lead_entrou_canal'):
            await VipOnboarding(bot).join_request(update, context)
        return request, consume

    async def test_matching_approved_user_is_accepted(self):
        request, consume = await self.scenario()
        request.approve.assert_awaited_once()
        consume.assert_called_once()

    async def test_forwarded_link_cannot_admit_another_user(self):
        request, consume = await self.scenario(actual_tid=9002)
        request.decline.assert_awaited_once()
        request.approve.assert_not_awaited()
        consume.assert_not_called()

    async def test_expired_or_unapproved_request_is_refused(self):
        for options in ({'expired': True}, {'approved': False}):
            request, consume = await self.scenario(**options)
            request.decline.assert_awaited_once()
            consume.assert_not_called()

    async def test_other_admins_invites_are_not_intercepted(self):
        request, consume = await self.scenario(known=False)
        request.approve.assert_not_awaited()
        request.decline.assert_not_awaited()


class BackgroundAndConsent(unittest.IsolatedAsyncioTestCase):
    async def test_actual_progress_handler_does_not_pause_but_support_does(self):
        with patch.object(bot.bot_journeys, 'pause_on_reply') as pause:
            for action in ('ja_criei_conta', 'verificar_novamente', 'menu_vip'):
                update, context = fixture(callback=action)
                await bot.journey_pause_incoming(update, context)
            pause.assert_not_called()
            update, context = fixture(callback='falar_suporte')
            await bot.journey_pause_incoming(update, context)
            pause.assert_called_once_with(9001)

    async def test_campaign_runs_once_without_blocking_update_processing(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def campaign(update, context):
            started.set()
            await release.wait()
        update, context = fixture('/confirmar_mensagem_leads')
        dispatch = bot.admin_background(campaign, campaign=True)
        with patch.object(bot, 'exigir_admin', new_callable=AsyncMock, return_value=True):
            await dispatch(update, context)
            await asyncio.wait_for(started.wait(), 0.5)
            task = context.application.bot_data['admin_jobs']['campaign']
            await dispatch(update, context)
            self.assertEqual(len(context.application.bot_data['admin_jobs']), 1)
            self.assertIn('andamento', update.message.reply_text.call_args.args[0])
            release.set()
            await task
            self.assertFalse(context.application.bot_data['admin_jobs'])

    async def test_email_during_human_support_also_pauses_reminders(self):
        update, context = fixture('test@example.invalid')
        with patch.object(vip_store, 'state', return_value=current(mode='support')), \
                patch.object(bot.bot_journeys, 'pause_on_reply') as pause:
            await bot.journey_pause_incoming(update, context)
        pause.assert_called_once_with(9001)

    async def test_telegram_rate_limit_waits_but_timeout_is_not_retried(self):
        from telegram.error import RetryAfter, TimedOut
        send = AsyncMock(side_effect=[RetryAfter(1), 'sent'])
        with patch.object(bot.asyncio, 'sleep', new_callable=AsyncMock) as sleep:
            self.assertEqual(await bot.enviar_telegram(send, chat_id=9001, text='test'), 'sent')
            sleep.assert_awaited_once()
        self.assertEqual(send.await_count, 2)
        send = AsyncMock(side_effect=TimedOut())
        with self.assertRaises(TimedOut):
            await bot.enviar_telegram(send, chat_id=9001, text='test')
        self.assertEqual(send.await_count, 1)


class ApplicationConfiguration(unittest.IsolatedAsyncioTestCase):
    async def test_handlers_are_private_and_old_buttons_still_exist(self):
        app = bot.build_application()
        try:
            from telegram.ext import CommandHandler, CallbackQueryHandler, ChatJoinRequestHandler
            handlers = app.handlers[0]
            names = {name for h in handlers if isinstance(h, CommandHandler) for name in h.commands}
            self.assertTrue({'start', 'convite', 'suporte', 'funil', 'origens', 'pausar_orientacoes'}.issubset(names))
            patterns = {h.pattern.pattern for h in handlers if isinstance(h, CallbackQueryHandler)}
            self.assertIn('^ja_tenho_conta$', patterns)
            self.assertIn('^ja_criei_conta$', patterns)
            self.assertTrue(any(isinstance(h, ChatJoinRequestHandler) for h in handlers))
        finally:
            await app.bot.request.shutdown()


if __name__ == '__main__':
    unittest.main()
