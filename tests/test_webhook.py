import unittest
from unittest.mock import patch

import webhook


AUTHORIZED_CHAT_ID = "5511999999999@c.us"
REPLY_CHAT_ID = "10257136906457@lid"
INSTANCE_ID = "123456"
WEBHOOK_TOKEN = "secret-test"

BASE_ENV = {
    "AUTHORIZED_CHAT_ID": AUTHORIZED_CHAT_ID,
    "GREEN_API_REPLY_CHAT_ID": REPLY_CHAT_ID,
    "GREEN_API_URL": "https://api.green-api.com",
    "GREEN_API_ID": INSTANCE_ID,
    "GREEN_API_TOKEN": "api-token-test",
    "GREEN_API_WEBHOOK_TOKEN": WEBHOOK_TOKEN,
}


class WebhookParsingTests(unittest.TestCase):
    def test_extracts_text_message(self):
        payload = {
            "typeWebhook": "incomingMessageReceived",
            "idMessage": "message-text",
            "senderData": {"chatId": AUTHORIZED_CHAT_ID},
            "messageData": {
                "typeMessage": "textMessage",
                "textMessageData": {"textMessage": "Olá"},
            },
        }

        self.assertEqual(
            webhook.extract_incoming_message(payload),
            ("message-text", AUTHORIZED_CHAT_ID, "Olá"),
        )

    def test_extracts_extended_text_message(self):
        payload = {
            "typeWebhook": "incomingMessageReceived",
            "idMessage": "message-extended",
            "senderData": {"chatId": AUTHORIZED_CHAT_ID},
            "messageData": {
                "typeMessage": "extendedTextMessage",
                "extendedTextMessageData": {"text": "menu"},
            },
        }

        self.assertEqual(
            webhook.extract_incoming_message(payload),
            ("message-extended", AUTHORIZED_CHAT_ID, "menu"),
        )

    def test_extracts_template_button_reply(self):
        payload = {
            "typeWebhook": "incomingMessageReceived",
            "idMessage": "message-button",
            "senderData": {"chatId": AUTHORIZED_CHAT_ID},
            "messageData": {
                "typeMessage": "templateButtonsReplyMessage",
                "templateButtonReplyMessage": {
                    "selectedId": "generation_today",
                    "selectedDisplayText": "☀️ Geração de hoje",
                },
            },
        }

        self.assertEqual(
            webhook.extract_incoming_message(payload),
            (
                "message-button",
                AUTHORIZED_CHAT_ID,
                "generation_today",
            ),
        )

    def test_extracts_interactive_buttons_response(self):
        payload = {
            "typeWebhook": "incomingMessageReceived",
            "idMessage": "message-interactive-response",
            "senderData": {"chatId": AUTHORIZED_CHAT_ID},
            "messageData": {
                "typeMessage": "interactiveButtonsResponse",
                "interactiveButtonsResponse": {
                    "stanzaId": "message-menu",
                    "selectedIndex": 0,
                    "selectedId": "generation_today",
                    "selectedDisplayText": "☀️ Geração de hoje",
                },
            },
        }

        self.assertEqual(
            webhook.extract_incoming_message(payload),
            (
                "message-interactive-response",
                AUTHORIZED_CHAT_ID,
                "generation_today",
            ),
        )

    def test_extracts_legacy_button_response(self):
        payload = {
            "typeWebhook": "incomingMessageReceived",
            "idMessage": "message-legacy-button",
            "senderData": {"chatId": AUTHORIZED_CHAT_ID},
            "messageData": {
                "typeMessage": "buttonsResponseMessage",
                "buttonsResponseMessage": {
                    "selectedButtonId": "generation_month",
                    "selectedButtonText": "📊 Geração do mês",
                },
            },
        }

        self.assertEqual(
            webhook.extract_incoming_message(payload),
            (
                "message-legacy-button",
                AUTHORIZED_CHAT_ID,
                "generation_month",
            ),
        )


class WebhookSecurityTests(unittest.TestCase):
    def setUp(self):
        webhook._recent_message_ids.clear()

    def test_authorization_accepts_bearer_token(self):
        with patch.dict("os.environ", BASE_ENV, clear=True):
            self.assertTrue(
                webhook.webhook_authorized(
                    f"Bearer {WEBHOOK_TOKEN}"
                )
            )
            self.assertFalse(
                webhook.webhook_authorized("Bearer wrong-token")
            )

    def test_health_does_not_require_secrets(self):
        with patch.dict("os.environ", {}, clear=True):
            client = webhook.app.test_client()
            response = client.get("/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "ok"})

    def test_webhook_rejects_missing_authorization(self):
        with patch.dict("os.environ", BASE_ENV, clear=True):
            client = webhook.app.test_client()
            response = client.post(
                "/webhook/green-api",
                json={},
            )

        self.assertEqual(response.status_code, 401)

    def test_webhook_rejects_other_instance(self):
        payload = {
            "typeWebhook": "incomingMessageReceived",
            "instanceData": {"idInstance": "999999"},
            "idMessage": "message-other-instance",
            "senderData": {"chatId": AUTHORIZED_CHAT_ID},
            "messageData": {
                "typeMessage": "textMessage",
                "textMessageData": {"textMessage": "Olá"},
            },
        }

        with patch.dict("os.environ", BASE_ENV, clear=True):
            client = webhook.app.test_client()
            response = client.post(
                "/webhook/green-api",
                headers={
                    "Authorization": f"Bearer {WEBHOOK_TOKEN}",
                },
                json=payload,
            )

        self.assertEqual(response.status_code, 403)

    @patch("webhook._executor.submit")
    def test_valid_webhook_is_dispatched_once(self, submit):
        payload = {
            "typeWebhook": "incomingMessageReceived",
            "instanceData": {"idInstance": int(INSTANCE_ID)},
            "idMessage": "message-valid",
            "senderData": {"chatId": AUTHORIZED_CHAT_ID},
            "messageData": {
                "typeMessage": "textMessage",
                "textMessageData": {"textMessage": "Olá"},
            },
        }

        with patch.dict("os.environ", BASE_ENV, clear=True):
            client = webhook.app.test_client()

            first = client.post(
                "/webhook/green-api",
                headers={
                    "Authorization": f"Bearer {WEBHOOK_TOKEN}",
                },
                json=payload,
            )
            second = client.post(
                "/webhook/green-api",
                headers={
                    "Authorization": f"Bearer {WEBHOOK_TOKEN}",
                },
                json=payload,
            )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        submit.assert_called_once_with(
            webhook.process_message,
            AUTHORIZED_CHAT_ID,
            "Olá",
        )

    def test_authorization_with_non_ascii_header_is_rejected_not_crashed(self):
        with patch.dict("os.environ", BASE_ENV, clear=True):
            self.assertFalse(webhook.webhook_authorized("Bearer secreto-ç"))
            self.assertFalse(webhook.webhook_authorized(""))

            client = webhook.app.test_client()
            response = client.post(
                "/webhook/green-api",
                headers={"Authorization": "Bearer çãõ".encode("utf-8").decode("latin-1")},
                json={},
            )

        self.assertEqual(response.status_code, 401)

    def test_duplicate_is_still_detected_after_late_retry(self):
        # A GREEN-API reenvia por até 24 h; um reenvio 23 h depois continua sendo duplicado.
        with patch("webhook.time.monotonic", return_value=1_000.0):
            self.assertFalse(webhook._is_duplicate_message("late-retry"))
        with patch("webhook.time.monotonic", return_value=1_000.0 + 23 * 3600):
            self.assertTrue(webhook._is_duplicate_message("late-retry"))

    def test_instance_disconnect_is_logged_as_warning(self):
        payload = {
            "typeWebhook": "stateInstanceChanged",
            "instanceData": {"idInstance": int(INSTANCE_ID)},
            "stateInstance": "notAuthorized",
        }

        with patch.dict("os.environ", BASE_ENV, clear=True):
            client = webhook.app.test_client()
            with self.assertLogs(webhook.logger, level="WARNING") as logs:
                response = client.post(
                    "/webhook/green-api",
                    headers={"Authorization": f"Bearer {WEBHOOK_TOKEN}"},
                    json=payload,
                )

        self.assertEqual(response.status_code, 200)
        self.assertIn("notAuthorized", logs.output[0])

    def test_instance_state_change_requires_authorization(self):
        payload = {"typeWebhook": "stateInstanceChanged", "stateInstance": "notAuthorized"}

        with patch.dict("os.environ", BASE_ENV, clear=True):
            client = webhook.app.test_client()
            response = client.post("/webhook/green-api", json=payload)

        self.assertEqual(response.status_code, 401)


class MessageProcessingTests(unittest.TestCase):
    @patch("webhook._executor.submit")
    def test_interactive_button_webhook_dispatches_selected_id(self, submit):
        payload = {
            "typeWebhook": "incomingMessageReceived",
            "instanceData": {"idInstance": int(INSTANCE_ID)},
            "idMessage": "message-interactive-dispatch",
            "senderData": {"chatId": AUTHORIZED_CHAT_ID},
            "messageData": {
                "typeMessage": "interactiveButtonsResponse",
                "interactiveButtonsResponse": {
                    "stanzaId": "message-menu",
                    "selectedIndex": 0,
                    "selectedId": "generation_today",
                    "selectedDisplayText": "☀️ Geração de hoje",
                },
            },
        }

        with patch.dict("os.environ", BASE_ENV, clear=True):
            client = webhook.app.test_client()
            response = client.post(
                "/webhook/green-api",
                headers={
                    "Authorization": f"Bearer {WEBHOOK_TOKEN}",
                },
                json=payload,
            )

        self.assertEqual(response.status_code, 200)
        submit.assert_called_once_with(
            webhook.process_message,
            AUTHORIZED_CHAT_ID,
            "generation_today",
        )


    @patch("webhook.send_green_api")
    @patch("webhook.send_green_api_interactive")
    def test_greeting_sends_interactive_menu(
        self,
        send_interactive,
        send_text,
    ):
        with patch.dict("os.environ", BASE_ENV, clear=True):
            webhook.process_message(AUTHORIZED_CHAT_ID, "Olá!")

        send_interactive.assert_called_once()
        self.assertEqual(
            send_interactive.call_args.kwargs["chat_id"],
            REPLY_CHAT_ID,
        )
        send_text.assert_not_called()

    @patch("webhook.send_green_api")
    @patch("webhook.send_green_api_interactive")
    def test_interactive_failure_uses_text_fallback(
        self,
        send_interactive,
        send_text,
    ):
        send_interactive.side_effect = RuntimeError(
            "Falha simulada."
        )

        with patch.dict("os.environ", BASE_ENV, clear=True):
            webhook.process_message(AUTHORIZED_CHAT_ID, "menu")

        send_interactive.assert_called_once()
        self.assertEqual(
            send_interactive.call_args.kwargs["chat_id"],
            REPLY_CHAT_ID,
        )
        send_text.assert_called_once()
        self.assertEqual(
            send_text.call_args.kwargs["chat_id"],
            REPLY_CHAT_ID,
        )

    @patch("webhook.send_green_api")
    @patch("webhook.send_green_api_interactive")
    def test_reply_falls_back_to_incoming_chat_when_not_configured(
        self,
        send_interactive,
        send_text,
    ):
        env_without_reply = {
            key: value
            for key, value in BASE_ENV.items()
            if key != "GREEN_API_REPLY_CHAT_ID"
        }

        with patch.dict("os.environ", env_without_reply, clear=True):
            webhook.process_message(AUTHORIZED_CHAT_ID, "Olá!")

        send_interactive.assert_called_once()
        self.assertEqual(
            send_interactive.call_args.kwargs["chat_id"],
            AUTHORIZED_CHAT_ID,
        )
        send_text.assert_not_called()

    @patch("webhook.send_green_api")
    @patch("webhook.send_green_api_interactive")
    def test_unauthorized_chat_is_ignored(
        self,
        send_interactive,
        send_text,
    ):
        with patch.dict("os.environ", BASE_ENV, clear=True):
            webhook.process_message(
                "5500000000000@c.us",
                "Olá",
            )

        send_interactive.assert_not_called()
        send_text.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class SecondAuthorizedChatTest(unittest.TestCase):
    RANGEL = "5577888887777@c.us"

    @patch("webhook.build_reply", return_value="resposta")
    @patch("webhook.send_green_api")
    def test_second_chat_gets_reply_in_own_chat(self, send_text, _build):
        env_vars = dict(BASE_ENV, AUTHORIZED_CHAT_ID_2="+55 77 88888-7777")
        with patch.dict("os.environ", env_vars, clear=True):
            webhook.process_message(self.RANGEL, "quanto gerou hoje?")

        send_text.assert_called_once()
        self.assertEqual(send_text.call_args.kwargs["chat_id"], self.RANGEL)

    @patch("webhook.send_green_api")
    @patch("webhook.send_green_api_interactive")
    def test_second_chat_ignored_when_not_configured(self, send_interactive, send_text):
        with patch.dict("os.environ", BASE_ENV, clear=True):
            webhook.process_message(self.RANGEL, "Olá!")

        send_interactive.assert_not_called()
        send_text.assert_not_called()


PROMO_URL = "https://promo.example.test/webhook/segredo"
PROMO_CHAT_ID = "557788328324@c.us"
PROMO_ENV = {**BASE_ENV, "PROMO_WEBHOOK_URL": PROMO_URL, "PROMO_FORWARD_CHAT_IDS": PROMO_CHAT_ID}


def _promo_payload(message_id, chat_id=PROMO_CHAT_ID, message_data=None, type_webhook="incomingMessageReceived"):
    return {
        "typeWebhook": type_webhook,
        "instanceData": {"idInstance": int(INSTANCE_ID)},
        "idMessage": message_id,
        "senderData": {"chatId": chat_id, "sender": chat_id},
        "messageData": message_data
        or {
            "typeMessage": "textMessage",
            "textMessageData": {"textMessage": "Olha essa https://meli.la/abc123"},
        },
    }


class PromoForwardTests(unittest.TestCase):
    def _post(self, payload, env=PROMO_ENV):
        with patch.dict("os.environ", env, clear=True):
            client = webhook.app.test_client()
            return client.post(
                "/webhook/green-api",
                headers={"Authorization": f"Bearer {WEBHOOK_TOKEN}"},
                json=payload,
            )

    @patch("webhook._executor.submit")
    def test_link_from_authorized_number_is_forwarded_and_not_processed(self, submit):
        payload = _promo_payload("promo-link")
        response = self._post(payload)

        self.assertEqual(response.status_code, 200)
        submit.assert_called_once()
        func, raw_body, message_id = submit.call_args.args
        self.assertIs(func, webhook.forward_promo)
        self.assertEqual(message_id, "promo-link")
        import json
        self.assertEqual(json.loads(raw_body), payload)  # corpo intacto

    @patch("webhook._executor.submit")
    def test_image_and_caption_are_forwarded(self, submit):
        image = _promo_payload(
            "promo-image",
            message_data={"typeMessage": "imageMessage", "fileMessageData": {"downloadUrl": "https://x/y.jpg", "caption": ""}},
        )
        caption = _promo_payload(
            "promo-caption",
            message_data={"typeMessage": "videoMessage", "fileMessageData": {"caption": "corre https://amzn.to/x"}},
        )
        self._post(image)
        self._post(caption)
        self.assertEqual(submit.call_count, 2)
        self.assertTrue(all(c.args[0] is webhook.forward_promo for c in submit.call_args_list))

    @patch("webhook._executor.submit")
    def test_number_with_extra_nine_matches(self, submit):
        self._post(_promo_payload("promo-nine", chat_id="5577988328324@c.us"))
        self.assertIs(submit.call_args.args[0], webhook.forward_promo)

    @patch("webhook._executor.submit")
    def test_owner_lid_is_forwarded_with_default_list(self, submit):
        env = {k: v for k, v in PROMO_ENV.items() if k != "PROMO_FORWARD_CHAT_IDS"}  # usa o padrão
        self._post(_promo_payload("promo-lid", chat_id="10257136906457@lid"), env=env)
        self.assertIs(submit.call_args.args[0], webhook.forward_promo)

    @patch("webhook._executor.submit")
    def test_other_lid_is_not_forwarded(self, submit):
        self._post(_promo_payload("promo-other-lid", chat_id="99999999999999@lid"))
        self.assertIs(submit.call_args.args[0], webhook.process_message)

    @patch("webhook._executor.submit")
    def test_retry_is_forwarded_once(self, submit):
        payload = _promo_payload("promo-retry")
        self._post(payload)
        self._post(payload)
        submit.assert_called_once()

    @patch("webhook._executor.submit")
    def test_other_number_is_not_forwarded(self, submit):
        self._post(_promo_payload("promo-other", chat_id=AUTHORIZED_CHAT_ID))
        self.assertIs(submit.call_args.args[0], webhook.process_message)

    @patch("webhook._executor.submit")
    def test_text_without_link_follows_solar_flow(self, submit):
        payload = _promo_payload(
            "promo-nolink",
            message_data={"typeMessage": "textMessage", "textMessageData": {"textMessage": "quanto gerou hoje?"}},
        )
        self._post(payload)
        self.assertIs(submit.call_args.args[0], webhook.process_message)

    @patch("webhook._executor.submit")
    def test_promo_commands_are_forwarded(self, submit):
        for i, text in enumerate(["/quero smart tv até 1500 marcar +55 77 99941-5222", "/pedidos", " /cacador", "👍", "👎 capa"]):
            self._post(_promo_payload(f"promo-cmd-{i}", message_data={"typeMessage": "textMessage", "textMessageData": {"textMessage": text}}))
        self.assertEqual(submit.call_count, 5)
        self.assertTrue(all(c.args[0] is webhook.forward_promo for c in submit.call_args_list))

    @patch("webhook._executor.submit")
    def test_reply_to_hunter_alert_is_forwarded(self, submit):
        payload = _promo_payload(
            "promo-reply",
            message_data={
                "typeMessage": "quotedMessage",
                "extendedTextMessageData": {"text": "esse foi bom"},
                "quotedMessage": {"stanzaId": "3EB0", "typeMessage": "textMessage", "textMessage": "🎯 Caçador de preços (modo teste) ... (aviso C3)"},
            },
        )
        self._post(payload)
        self.assertIs(submit.call_args.args[0], webhook.forward_promo)

    @patch("webhook._executor.submit")
    def test_command_from_other_number_is_not_forwarded(self, submit):
        self._post(_promo_payload("promo-cmd-other", chat_id=AUTHORIZED_CHAT_ID, message_data={"typeMessage": "textMessage", "textMessageData": {"textMessage": "/pedidos"}}))
        self.assertIs(submit.call_args.args[0], webhook.process_message)

    @patch("webhook._executor.submit")
    def test_whatsapp_channel_posts_are_forwarded(self, submit):
        payload = _promo_payload(
            "promo-channel",
            chat_id="120363000000000001@newsletter",
            message_data={"typeMessage": "textMessage", "textMessageData": {"textMessage": "Fone Aiwa\n💵 R$91,20\n🏬 Shopee\n➡️ https://pelando.promo/3mPxm"}},
        )
        self._post(payload)
        self.assertIs(submit.call_args.args[0], webhook.forward_promo)

    def _group_payload(self, message_id, name, text, sender="557799999999@c.us"):
        payload = _promo_payload(message_id, chat_id="120363111111111111@g.us",
                                 message_data={"typeMessage": "textMessage", "textMessageData": {"textMessage": text}})
        payload["senderData"].update({"sender": sender, "chatName": name})
        return payload

    @patch("webhook._executor.submit")
    def test_promo_source_group_posts_are_forwarded(self, submit):
        self._post(self._group_payload("grp-1", "XET DAS PROMOÇÕES 🔥", "Air fryer R$ 199 https://amzn.to/abc"))
        self.assertIs(submit.call_args.args[0], webhook.forward_promo)

    @patch("webhook._executor.submit")
    def test_promo_source_group_chat_without_link_is_not_forwarded(self, submit):
        self._post(self._group_payload("grp-2", "Xet das Promoções", "bom dia pessoal"))
        self.assertIsNot(submit.call_args.args[0], webhook.forward_promo)

    @patch("webhook._executor.submit")
    def test_other_groups_are_not_forwarded(self, submit):
        self._post(self._group_payload("grp-3", "Família", "olha https://meli.la/x"))
        self.assertIsNot(submit.call_args.args[0], webhook.forward_promo)

    @patch("webhook._executor.submit")
    def test_other_webhook_types_are_not_forwarded(self, submit):
        self._post(_promo_payload("promo-out", type_webhook="outgoingMessageReceived"))
        submit.assert_not_called()

    @patch("webhook._executor.submit")
    def test_nothing_is_forwarded_without_url(self, submit):
        env = {k: v for k, v in PROMO_ENV.items() if k != "PROMO_WEBHOOK_URL"}
        self._post(_promo_payload("promo-nourl"), env=env)
        self.assertIs(submit.call_args.args[0], webhook.process_message)

    @patch("webhook._executor.submit")
    def test_unauthenticated_call_is_not_forwarded(self, submit):
        with patch.dict("os.environ", PROMO_ENV, clear=True):
            client = webhook.app.test_client()
            response = client.post("/webhook/green-api", json=_promo_payload("promo-noauth"))
        self.assertEqual(response.status_code, 401)
        submit.assert_not_called()

    @patch("webhook.requests.post")
    def test_forward_posts_raw_body_with_short_timeout(self, post):
        post.return_value.ok = True
        with patch.dict("os.environ", PROMO_ENV, clear=True):
            webhook.forward_promo(b'{"a": 1}', "id-1")
        args, kwargs = post.call_args
        self.assertEqual(args[0], PROMO_URL)
        self.assertEqual(kwargs["data"], b'{"a": 1}')
        self.assertEqual(kwargs["timeout"], 5)

    @patch("webhook.requests.post", side_effect=RuntimeError("rede caiu"))
    def test_forward_error_is_swallowed_and_url_not_logged(self, _post):
        with patch.dict("os.environ", PROMO_ENV, clear=True), self.assertLogs("webhook", level="WARNING") as logs:
            webhook.forward_promo(b"{}", "id-2")
        self.assertNotIn("segredo", "\n".join(logs.output))
