import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests
from bs4 import BeautifulSoup
import bot


def forum(ids, pagination=""):
    return "".join(
        f'<div class="topicslist_row"><a class="topictitle" href="/t{i}-question">Question {i}</a></div>'
        for i in ids
    ) + pagination


def topic(ids, pagination=""):
    return "".join(
        f'<article class="post_row" id="p{i}"><div class="post_head"><div class="post_pseudo"><strong>Auteur {i}</strong></div></div></article>'
        for i in ids
    ) + pagination


def response(url, html):
    return Mock(status_code=200, url=url, content=html.encode("utf-8"))


class GlindaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "posted_glinda.json"
        self.session = Mock()
        self.guests = forum([10])
        self.support = topic([100])
        self.session.get.side_effect = lambda url, **kw: response(
            url, self.guests if "/f9" in url else self.support)
        self.session.post.return_value = Mock(status_code=200, json=lambda: {"id": "123456"})

    def run_bot(self, **kwargs):
        return bot.run(self.session, "https://discord.com/api/webhooks/123/FAKE", self.state, **kwargs)

    def test_first_run_no_historical_alert_then_only_new_items(self):
        self.assertEqual(self.run_bot(), 0)
        self.session.post.assert_not_called()
        self.guests = forum([11, 10])
        self.support = topic([100, 101, 102])
        self.assertEqual(self.run_bot(), 0)
        self.assertEqual(self.session.post.call_count, 3)
        messages = [call.kwargs["json"] for call in self.session.post.call_args_list]
        self.assertIn("Un invité", messages[0]["embeds"][0]["description"])
        self.assertIn("accompagnement", messages[1]["embeds"][0]["description"])
        self.assertTrue(messages[2]["embeds"][0]["url"].endswith("#102"))
        self.run_bot()
        self.assertEqual(self.session.post.call_count, 3)

    def test_reply_to_guest_topic_and_renamed_topic_are_not_new_topics(self):
        self.run_bot()
        self.guests = forum([10]).replace("-question", "-titre-modifie") + '<a href="/t10-question#999">Dernier message</a>'
        self.run_bot()
        self.session.post.assert_not_called()

    def test_globals_and_ads_excluded(self):
        self.guests += '<div class="topicslist_row folder_global"><a class="topictitle" href="/t999-global">Global</a></div>'
        self.support += topic([0])
        self.run_bot()
        state = bot.load_state(self.state)
        self.assertEqual(state["guests"], ["10"])
        self.assertEqual(state["support"], ["100"])

    def test_pagination_is_restricted_to_the_two_targets(self):
        pages = {
            bot.GUESTS_URL: forum([10], '<div class="pagination"><a href="/f9p50-foreign-affairs">2</a><a href="/f11-roll-call">Autre forum</a><a href="https://example.com/f9p50-x">Externe</a></div>'),
            bot.BASE + "/f9p50-foreign-affairs": forum([9]),
            bot.SUPPORT_URL: topic([100], '<div class="pagination"><a href="/t2685p15-we-got-you">2</a><a href="/t999p15-autre">Autre sujet</a></div>'),
            bot.BASE + "/t2685p15-we-got-you": topic([101]),
        }
        self.session.get.side_effect = lambda url, **kw: response(url, pages[url])
        self.run_bot()
        self.assertEqual(bot.load_state(self.state)["guests"], ["9", "10"])
        self.assertEqual(bot.load_state(self.state)["support"], ["100", "101"])
        self.assertEqual(self.session.get.call_count, 4)

    def test_inaccessible_support_does_not_block_guests_or_initialize_support(self):
        self.support = '<form name="form_login"></form>'
        self.assertEqual(self.run_bot(), 1)
        self.assertIsNone(bot.load_state(self.state)["support"])
        self.guests = forum([10, 11])
        self.assertEqual(self.run_bot(), 1)
        self.assertEqual(self.session.post.call_count, 1)
        self.support = topic([100, 101])
        self.assertEqual(self.run_bot(), 0)
        self.assertEqual(self.session.post.call_count, 1)  # Première lecture publique sans rafale.

    def test_confirmed_alerts_persist_when_next_send_fails(self):
        self.run_bot()
        self.guests = forum([10, 11, 12])
        self.session.post.side_effect = [Mock(status_code=200, json=lambda: {"id": "1"}), requests.Timeout("SECRET")]
        self.assertEqual(self.run_bot(), 1)
        self.assertEqual(bot.load_state(self.state)["guests"], ["10", "11"])
        self.session.post.side_effect = None
        self.assertEqual(self.run_bot(), 0)
        self.assertEqual(bot.load_state(self.state)["guests"], ["10", "11", "12"])

    def test_second_page_failure_does_not_advance_history(self):
        self.run_bot()
        self.guests = forum([10, 11], '<div class="pagination"><a href="/f9p50-x">2</a></div>')
        def get(url, **kwargs):
            if "p50" in url:
                return Mock(status_code=503)
            return response(url, self.guests if "/f9" in url else self.support)
        self.session.get.side_effect = get
        self.assertEqual(self.run_bot(), 1)
        self.assertEqual(bot.load_state(self.state)["guests"], ["10"])
        self.session.post.assert_not_called()

    def test_corrupt_history_fails_closed(self):
        self.state.write_text("oops")
        with self.assertRaises(bot.BotError):
            self.run_bot()
        self.session.post.assert_not_called()

    def test_dry_run_does_not_write_or_send(self):
        self.assertEqual(self.run_bot(dry_run=True), 0)
        self.assertFalse(self.state.exists())
        self.session.post.assert_not_called()

    def test_only_team_role_is_mentioned_and_titles_are_limited(self):
        data = bot.payload("guests", {"title": "x" * 500, "url": bot.GUESTS_URL})
        self.assertEqual(len(data["embeds"][0]["title"]), 256)
        self.assertEqual(data["allowed_mentions"], {"parse": [], "roles": ["1576684333740200007"]})
        self.assertEqual(data["content"], "📢 <@&1576684333740200007>")
        self.assertEqual(data["username"], "Glinda Bot")

    def test_both_alerts_restrict_mentions_even_if_title_contains_everyone(self):
        event = {"title": "@everyone @here <@&123456789012345678>", "author": "@everyone", "url": bot.SUPPORT_URL}
        for source in ("guests", "support"):
            data = bot.payload(source, event)
            self.assertEqual(data["content"], "📢 <@&1576684333740200007>")
            self.assertEqual(data["allowed_mentions"], {"parse": [], "roles": ["1576684333740200007"]})

    def test_invalid_role_does_not_fall_back_to_everyone(self):
        with self.assertRaises(bot.BotError):
            bot.payload("guests", {"title": "Test", "url": bot.GUESTS_URL}, "@Team Intégration")

    def test_rate_limit_then_confirmation(self):
        self.session.post.side_effect = [Mock(status_code=429, json=lambda: {"retry_after": 0}), Mock(status_code=200, json=lambda: {"id": "ok"})]
        with patch("bot.time.sleep"):
            bot.send_discord(self.session, "SECRET", {})
        self.assertEqual(self.session.post.call_count, 2)
        self.assertEqual(self.session.post.call_args.kwargs["params"], {"wait": "true"})

    def test_timeout_error_does_not_expose_webhook(self):
        self.session.post.side_effect = requests.Timeout("https://discord.com/SECRET")
        with self.assertRaises(bot.BotError) as error:
            bot.send_discord(self.session, "SECRET", {})
        self.assertNotIn("SECRET", str(error.exception))

    def test_no_confirmation_is_not_a_success(self):
        self.session.post.return_value = Mock(status_code=200, json=lambda: {})
        with self.assertRaises(bot.BotError):
            bot.send_discord(self.session, "SECRET", {})

    def test_wrong_topic_redirect_rejected(self):
        self.session.get.return_value = response(bot.BASE + "/t999-autre", topic([99]))
        self.session.get.side_effect = None
        with self.assertRaises(bot.BotError):
            bot.scan(self.session, "support")


if __name__ == "__main__":
    unittest.main()
