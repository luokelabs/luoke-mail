"""What the user reads in (luoke_mail/uilang.py): LUOKE_LANG=en puts the words the model writes for a person in English
-- the enums, dates, names and quoted words stay as they are -- and Chinese is word for word what it was (the
snapshot, tests/test_prompts.py). English has its own length limits, its own words where the code writes into the
same fields, and its own patterns where the code only knew Chinese phrasing."""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "bench"))

import isolate  # noqa: F401,E402 -- first: never the user's real data (tests/isolate.py)
import prompt_cases  # noqa: E402
from luoke_mail import digest, editor, engines, learn, learner, samples, threads, triage, uilang  # noqa: E402
import lang_watch  # noqa: E402


class Lang(unittest.TestCase):
    """Runs a test with LUOKE_LANG set (or not) and the config's language unset, then puts both back."""

    def setUp(self):
        self._env = os.environ.pop("LUOKE_LANG", None)
        self._profile = uilang._profile
        uilang.set_profile(None)

    def tearDown(self):
        os.environ.pop("LUOKE_LANG", None)
        if self._env is not None:
            os.environ["LUOKE_LANG"] = self._env
        uilang.set_profile(self._profile)

    @staticmethod
    def english():
        os.environ["LUOKE_LANG"] = "en"


class Canned(engines.Link):
    name = "canned"

    def __init__(self, content: str):
        self.content, self.calls = content, []

    def chat(self, task, messages, schema, *, items=1, max_tokens=700, timeout=300):
        self.calls.append(messages)
        return self.content, {}, 0.0


class WhichLanguageTests(Lang):
    def test_luoke_lang_en_is_english_anything_else_chinese(self):
        self.assertEqual(uilang.current(), "zh")
        for value, want in (("en", "en"), ("EN", "en"), ("zh", "zh"), ("fr", "zh"), ("en-US", "zh"), ("", "zh")):
            os.environ["LUOKE_LANG"] = value
            self.assertEqual(uilang.current(), want, value)

    def test_without_luoke_lang_the_config_decides(self):
        uilang.set_profile("English")
        self.assertEqual(uilang.current(), "en")
        uilang.set_profile("中文")
        self.assertEqual(uilang.current(), "zh")
        self.assertEqual(uilang.current("English"), "en")
        os.environ["LUOKE_LANG"] = "zh"                      # the variable wins over the config
        self.assertEqual(uilang.current("English"), "zh")

    def test_read_when_the_prompt_is_built_not_at_import(self):
        mail = samples.build()[0]["mail"]
        zh = triage.build_messages(mail, today=samples.TODAY)[0]["content"]
        self.english()
        en = triage.build_messages(mail, today=samples.TODAY)[0]["content"]
        self.assertNotIn("The user reads English", zh)
        self.assertTrue(en.endswith(triage.EN_NOTE))

    def test_a_language_given_is_the_one_used(self):
        mail = samples.build()[0]["mail"]
        self.english()
        self.assertEqual(triage.build_messages(mail, language="中文", today=samples.TODAY)[0]["content"],
                         triage.SYSTEM_PROMPT.format(language="中文"))


class EnglishPromptTests(Lang):
    """In English every task that writes for a person says so, with its limits; Chinese has none of it."""

    def test_every_task_that_writes_for_a_person_says_english(self):
        said = {"triage": "The user reads English. Write summary, reason, reply_points, event_title",
                "draft": "write what goes inside 【】 in English", "digest-read": "summary (at most 220 characters)",
                "digest-pick": "write why in English", "thread": "write what in English, at most 70 characters",
                "learn-sent": "write text in English, at most 90 characters",
                "learn-orgs": "write text in English, one full sentence of at most 90 characters"}
        for task, words in said.items():
            with self.subTest(task=task):
                en = [c["messages"][0]["content"] for c in prompt_cases.record(task, "en")]
                zh = [c["messages"][0]["content"] for c in prompt_cases.record(task)]
                self.assertTrue(en and all(words in s for s in en))
                self.assertFalse(any("The user reads English" in s for s in zh))

    def test_the_enums_stay_what_they_are(self):
        self.assertIn("冒充 / 索要个人信息 / 催促转账 / 指挥AI / 可疑链接, exactly as written", triage.EN_NOTE)
        self.assertIn("event_location", triage.EN_NOTE)
        for task in ("cleanup", "senders"):                  # kinds only: nothing to say
            self.assertEqual(prompt_cases.digest_of(prompt_cases.record(task, "en")),
                             prompt_cases.digest_of(prompt_cases.record(task)))

    def test_prompt_sign_is_what_it_was(self):
        """Suspicious mail is sorted again when the prompt changes: Chinese did not change, so nothing is."""
        self.assertEqual(triage.prompt_sign(), "bfde78c2f257b905")             # as in 0.20.3
        self.english()
        self.assertEqual(triage.prompt_sign(), "bfde78c2f257b905")


class EnglishLimitTests(Lang):
    LONG = "A thorough look at running large language models on a laptop, with numbers for three machines and what each costs"

    def test_digest_pieces_keep_english_whole(self):
        answer = json.dumps({"items": [{"title": self.LONG, "score": 3, "lasting": True, "link": None,
                                        "topics": ["on-device inference"], "summary": self.LONG * 2, "why": self.LONG}]})
        zh = digest.parse(answer, [])[0]
        self.assertEqual(len(zh["title"]), 60)
        self.assertEqual(len(zh["topics"][0]), 19)                  # 20 characters cut a word in two
        en = digest.parse(answer, [], "en")[0]
        self.assertEqual((en["title"], en["summary"], en["why"], en["topics"]),
                         (self.LONG, self.LONG * 2, self.LONG, ["on-device inference"]))
        self.english()
        self.assertEqual(digest.parse(answer, [])[0]["title"], self.LONG)

    def test_a_picks_why(self):
        cands = [{"title": f"t{i}", "score": 2, "date": "2026-10-01"} for i in range(4)]
        link = Canned(json.dumps({"picks": [{"n": 1, "why": self.LONG}]}))
        self.assertEqual(editor.choose(cands, 2, "", [], [], link)[0][1], self.LONG[:60])
        self.assertEqual(editor.choose(cands, 2, "", [], [], link, "en")[0][1], self.LONG)
        self.assertIn("at most 90 characters", link.calls[-1][0]["content"])

    def test_a_threads_what(self):
        answer = json.dumps({"state": "user_turn", "since": "2026-10-10", "what": "Send 王总 the revised Q3 budget by Friday"})
        self.assertEqual(threads.parse(answer)["what"], "Send 王总 the revised Q3 budget by Friday"[:40])
        self.assertEqual(threads.parse(answer, "en")["what"], "Send 王总 the revised Q3 budget by Friday")
        self.assertEqual(len(threads.parse(json.dumps({"state": "user_turn", "what": "x" * 300}), "en")["what"]), 100)

    def test_a_facts_text(self):
        text = "Title: Head of product for the on-device assistant team"
        answer = json.dumps({"facts": [{"topic": "职位", "who": "", "text": text, "n": [1]}]})
        self.assertEqual(learn.parse_facts(answer, 1)[0]["text"], text[:60])
        self.assertEqual(learn.parse_facts(answer, 1, lang="en")[0]["text"], text)
        self.assertEqual(learn.parse_facts(answer, 1, lang="en")[0]["topic"], "职位")     # the memory's key, untranslated


class EnglishWordsTests(Lang):
    """Where the code itself writes into a field the model's words are in, it writes the user's language."""

    def test_an_organisation_named_in_english(self):
        for text in ("Has a credit card at Qinghe Bank", "Has a brokerage account with 远帆证券", "Uses Dropbox to store files",
                     "Often shops on JiBei"):
            self.assertTrue(learn.names_org(text, "bank.example", "en"), text)
        self.assertFalse(learn.names_org("Has a credit card", "qinghe.example", "en"))
        self.assertFalse(learn.names_org("Is a customer of a bank", "qinghe.example", "en"))
        self.assertTrue(learn.names_org("在示例商城有账户", "shop.example"))         # Chinese as before
        answer = json.dumps({"facts": [{"topic": "账户", "who": "bank.example", "text": "Has a credit card", "n": [1]},
                                       {"topic": "服务", "who": "shop.example", "text": "Has an account at Example Mall", "n": [1]}]})
        self.assertEqual([f["text"] for f in learn.parse_facts(answer, 1, learn.LIFE_TOPICS, "en")],
                         ["bank.example: Has a credit card", "Has an account at Example Mall"])
        self.assertEqual(learn.parse_facts(answer, 1, learn.LIFE_TOPICS)[0]["text"], "bank.example：Has a credit card")

    def test_chinese_facts_are_looked_at_as_before(self):
        """The English phrasing counts in English only: a Chinese fact with "on Apple TV" in it keeps its prefix."""
        self.assertFalse(learn.names_org("订阅 Netflix on Apple TV", "shop.example"))
        self.assertTrue(learn.names_org("订阅 Netflix on Apple TV", "shop.example", "en"))
        answer = json.dumps({"facts": [{"topic": "服务", "who": "shop.example", "text": "订阅 Netflix on Apple TV", "n": [1]}]})
        self.assertEqual(learn.parse_facts(answer, 1, learn.LIFE_TOPICS)[0]["text"], "shop.example：订阅 Netflix on Apple TV")
        self.english()
        self.assertEqual(learn.parse_facts(answer, 1, learn.LIFE_TOPICS)[0]["text"], "订阅 Netflix on Apple TV")

    def test_a_fact_labelled_in_english(self):
        self.assertEqual(learner.labelled("姓名", "王小明"), "姓名：王小明")
        self.assertEqual(learner.labelled("姓名", "王小明", "en"), "Name: 王小明")
        self.assertEqual(learner.labelled("职位", "Title: Product lead", "en"), "Title: Product lead")
        self.assertEqual(learner.labelled("城市", "Lives in the city of Hangzhou", "en"), "Lives in the city of Hangzhou")
        self.assertEqual(learner.labelled("其他", "Prefers short replies", "en"), "Prefers short replies")
        self.assertEqual(set(learner.TOPIC_EN), (set(learn.FACT_TOPICS) | set(learn.LIFE_TOPICS)) - {"其他"})

    def test_calendar_titles(self):
        it = {"action": "follow_up", "subject": "Renew your passport", "due_date": "2026-11-20", "start_date": "2026-11-01"}
        self.assertEqual([e["title"] for e in triage.calendar_events(it)],
                         ["开始办理：Renew your passport（11-20 截止）", "截止：Renew your passport"])
        self.assertEqual([e["title"] for e in triage.calendar_events(it, lang="en")],
                         ["Opens: Renew your passport (due 11-20)", "Due: Renew your passport"])
        self.english()
        self.assertEqual(triage.calendar_events({**it, "subject": None})[-1]["title"], "Due: (no subject)")

    def test_what_the_code_writes_on_a_sorted_mail(self):
        mail = {"from_addr": "news@mail.bank.example", "auth": "fail", "subject": "Statement", "images": 3,
                "body": "¥1,200.00\n2026-11-20\n¥300.00\n"}
        flagged = {"suspicious": True, "risks": ["冒充"], "reason": "x", "summary": "Pay 1,200 by 11-20"}
        self.assertTrue(triage.settle_failure(dict(flagged), mail)["reason"].startswith("邮箱服务商验证发件人没有通过"))
        self.assertTrue(triage.settle_failure(dict(flagged), mail, "en")["reason"].startswith(
            "The mail provider could not verify the sender: this mail may have been sent by someone else using mail.bank.example."))
        self.assertEqual(triage.settle_figures(dict(flagged), mail, "en")["summary"],
                         "The amounts and dates are in the pictures: open the mail to check them")
        cleared = triage.settle_risks({**flagged, "unflagged": {"action": "archive", "category": "finance"}},
                                      {**mail, "auth": "pass", "sender_seen": True}, "pass", "en")
        self.assertFalse(cleared["suspicious"])
        self.assertIn("verified by the mail provider", cleared["reason"])
        self.assertEqual(cleared["risks"], ["冒充"])                              # the enum, as it was

    def test_a_failed_check_reason_has_no_loose_end(self):
        mail = {"from_addr": "news@bank.example", "auth": "fail"}
        alone = triage.settle_failure({"suspicious": True, "risks": ["冒充"], "reason": "Looks like the bank"}, mail, "en")
        self.assertEqual(alone["reason"], "The mail provider could not verify the sender: this mail may have been sent by "
                                          "someone else using bank.example.")
        kept = triage.settle_failure({"suspicious": True, "risks": ["可疑链接"], "reason": "The link goes elsewhere."}, mail, "en")
        self.assertTrue(kept["reason"].endswith("using bank.example. The link goes elsewhere."))
        zh = triage.settle_failure({"suspicious": True, "risks": ["可疑链接"], "reason": "链接指向别处。"}, mail)
        self.assertEqual(zh["reason"], "邮箱服务商验证发件人没有通过：这封邮件可能是别人冒用 bank.example 发的。链接指向别处。")

    def test_a_summary_that_called_it_a_fake_goes_in_english_too(self):
        mail = {"from_addr": "news@mail.wirex.example", "auth": "pass", "sender_seen": True,
                "subject": "Your monthly statement from Wirex is ready to view"}

        def cleared(summary, lang=None):
            r = {"suspicious": True, "risks": ["冒充"], "summary": summary, "reason": "x",
                 "unflagged": {"action": "archive", "category": "finance"}}
            return triage.settle_risks(r, mail, "pass", lang)["summary"]
        for summary in ("A fake Wirex notice asking you to sign in", "Someone posing as Wirex", "Suspected copy of a Wirex mail",
                        "Looks like phishing"):
            self.assertEqual(cleared(summary, "en"), mail["subject"], summary)
        self.assertEqual(cleared("Monthly statement is ready", "en"), "Monthly statement is ready")
        self.assertEqual(cleared("A fake Wirex notice"), "A fake Wirex notice")      # Chinese mode: looked at as before
        self.assertEqual(cleared("疑似诈骗邮件，冒充 Wirex"), mail["subject"][:40])

    def test_draft_note(self):
        mail = {"from_addr": "a@x.example", "body": "hi"}
        self.assertTrue(triage.draft_note(mail, "call 13800138000").startswith("草稿里有原信没有的联系方式"))
        self.assertEqual(triage.draft_note(mail, "call 13800138000", lang="en"),
                         "The draft has contact details the mail doesn't (13800138000): check them before sending.")

    def test_the_draft_stays_in_the_mails_language(self):
        link = Canned(json.dumps({"body": "好的，【具体时间】见。"}))
        self.english()
        triage.draft_reply(samples.build()[0]["mail"], [], link, today=samples.TODAY)
        system = link.calls[0][0]["content"]
        self.assertIn("用原邮件的语言写", system)
        self.assertIn("the reply itself is still in the original mail's language", system)


class AppLanguageTests(Lang):
    def test_sorting_follows_the_variable_over_the_config(self):
        link = Canned(json.dumps({"action": "archive", "category": "notification", "priority": "low", "summary": "s",
                                  "reason": "r", "suspicious": False, "risks": [], "reply_points": []}))
        mail = samples.build()[0]["mail"]
        uilang.set_profile("中文")
        triage.analyze(mail, link, language=uilang.current("中文"), today=samples.TODAY)
        self.assertNotIn("The user reads English", link.calls[-1][0]["content"])
        self.english()
        triage.analyze(mail, link, language=uilang.current("中文"), today=samples.TODAY)
        self.assertIn("The user reads English", link.calls[-1][0]["content"])


class WatchTests(unittest.TestCase):
    def test_chinese_share_leaves_out_what_the_mail_wrote(self):
        self.assertEqual(lang_watch.han_counts(["Meeting with 王总 on Friday"], "王总：周五开会"), (0, 19))
        self.assertEqual(lang_watch.han_counts(["周五开会"], ""), (4, 4))
        self.assertEqual(lang_watch.ratio([(0, 19), (4, 4)]), round(4 / 23, 3))
        self.assertIsNone(lang_watch.ratio([]))

    def test_the_tap_keeps_raw_answers_and_counts_the_cut(self):
        tap = lang_watch.Tap(Canned(json.dumps({"state": "user_turn", "since": "", "what": "x" * 120})))
        got = threads.judge([{"me": False, "date": "2026-10-10", "subject": "s", "text": "t"}], tap, "en")
        self.assertEqual(len(got["what"]), threads.WHAT_CHARS["en"])
        said = [a.get("what") for a in lang_watch.answers(tap.raw["thread"])]
        self.assertEqual(lang_watch.too_long(said, threads.WHAT_CHARS["en"]), 1)
        self.assertEqual(tap.name, "canned")


if __name__ == "__main__":
    unittest.main()
