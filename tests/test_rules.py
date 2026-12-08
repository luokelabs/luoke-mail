"""Rules belong to one inbox; exporting them as a Gmail filter file; a part of the subject or From line as a rule."""
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import isolate  # noqa: F401,E402 -- first: never the user's real data (tests/isolate.py)
from luoke_mail import gmailfilters, server  # noqa: E402
from luoke_mail.credstore import FileStore  # noqa: E402
from luoke_mail.store import Store, rule_matches, rule_value  # noqa: E402

ME = "me@example.com"
APPS = "{http://schemas.google.com/apps/2006}"
ATOM = "{http://www.w3.org/2005/Atom}"


def props(xml: str) -> list[dict]:
    root = ET.fromstring(xml)
    return [{p.get("name"): p.get("value") for p in e.iter(APPS + "property")} for e in root.iter(ATOM + "entry")]


class RuleScopeTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "s.db")

    def test_v02_rules_are_migrated_and_sorted(self):
        db = sqlite3.connect(self.path)
        db.executescript("""CREATE TABLE rules (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, value TEXT NOT NULL,
                            action TEXT NOT NULL, label TEXT, created_at TEXT, hits INTEGER DEFAULT 0, UNIQUE(kind, value));
                            INSERT INTO rules (kind, value, action, label, hits) VALUES
                              ('list', 'promo.mall.example', 'archive', '归档', 3),
                              ('sender', 'info@kfc.example', 'ignore', '忽略', 1);""")
        db.commit()
        db.close()
        st = Store(self.path)
        self.addCleanup(st.close)
        st.adopt_rules(None, "demo", {"promo.mall.example"})
        self.assertEqual([r["value"] for r in st.rules("demo")], ["promo.mall.example"])
        self.assertEqual(st.rules("demo")[0]["hits"], 3)
        st.adopt_rules(ME, "demo", {"promo.mall.example"})           # once a mailbox is connected
        self.assertEqual([r["value"] for r in st.rules(ME)], ["info@kfc.example"])

    def test_demo_rules_never_touch_the_mailbox(self):
        st = Store(self.path)
        self.addCleanup(st.close)
        st.add_rule("demo", "sender", "no-reply@accounts.google.com", "ignore", "忽略")
        item = {"from_addr": "no-reply@accounts.google.com", "from_domain": "accounts.google.com"}
        self.assertIsNone(st.match_rule({**item, "account": ME}))
        self.assertEqual(st.match_rule({**item, "account": "demo"})["action"], "ignore")

    def test_changing_the_action_invalidates_the_export_and_undo_is_exact(self):
        st = Store(self.path)
        self.addCleanup(st.close)
        rid = st.add_rule(ME, "domain", "shop.example", "archive", "归档")
        st.mark_exported([rid])
        before = st.rule(rid)
        self.assertEqual(st.add_rule(ME, "domain", "shop.example", "archive", "归档"), rid)
        self.assertIsNotNone(st.rule(rid)["exported_at"])           # same action: still exported
        st.add_rule(ME, "domain", "shop.example", "ignore", "忽略")
        self.assertIsNone(st.rule(rid)["exported_at"])              # the Gmail filter no longer matches
        st.restore_rule(before, ME)
        self.assertEqual(st.rule(rid), before)


class GmailFilterFileTests(unittest.TestCase):
    def test_xml_matches_gmails_format(self):
        rules = [{"id": 1, "kind": "sender", "value": "notice@forum.example", "action": "ignore"},
                 {"id": 2, "kind": "list", "value": "promo.mall.example", "action": "archive"},
                 {"id": 3, "kind": "domain", "value": "bad&co.example", "action": "spam"},
                 {"id": 4, "kind": "sender", "value": "boss@corp.example", "action": "reply"}]
        ok, skipped = gmailfilters.split(rules)
        self.assertEqual([r["id"] for r in ok], [1, 2, 3])
        self.assertEqual(skipped[0]["rule"]["id"], 4)
        xml = gmailfilters.build_xml(ok, ME, at=0)
        entries = props(xml)
        self.assertEqual(entries[0], {"from": "notice@forum.example", "shouldMarkAsRead": "true", "shouldTrash": "true"})
        self.assertEqual(entries[1], {"hasTheWord": "list:(promo.mall.example)", "shouldArchive": "true", "shouldMarkAsRead": "true"})
        self.assertEqual(entries[2], {"from": "bad&co.example", "shouldTrash": "true"})     # escaped, and spam -> trash
        self.assertTrue(gmailfilters.filename(0).endswith(".xml"))


class ExportTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.mkdtemp()
        self.app = server.App(secret_store=FileStore(os.path.join(home, "c.json")), state_store=Store(os.path.join(home, "s.db")))
        self.addCleanup(self.app.store.close)

    def test_export_only_new_rules_and_explain_deletes(self):
        a = self.app
        r1 = a.add_rule({"source": "demo", "kind": "sender", "value": "notice@forum.example", "action": "ignore"})
        a.add_rule({"source": "demo", "kind": "sender", "value": "boss@corp.example", "action": "reply"})
        out = a.export_gmail_filters({"source": "demo"})
        self.assertEqual(out["count"], 1)
        self.assertEqual(props(out["xml"])[0]["from"], "notice@forum.example")
        self.assertEqual(len(out["skipped"]), 1)
        self.assertIsNone(out["settings_url"])                    # demo: nothing to open
        with self.assertRaises(ValueError):                       # nothing new; importing twice would duplicate
            a.export_gmail_filters({"source": "demo"})
        again = a.export_gmail_filters({"source": "demo", "include_exported": True})
        self.assertEqual(again["count"], 1)
        one = a.export_gmail_filters({"source": "demo", "ids": [r1["id"]]})
        self.assertEqual(one["count"], 1)
        d = a.delete_rule({"source": "demo", "id": r1["id"]})
        self.assertIn("Gmail", d["message"])                      # the imported filter is still in Gmail

    def test_only_gmail_can_import(self):
        a = self.app
        a.cfg["accounts"] = [{"provider": "qq", "address": "me@qq.example", "host": None, "port": 993}]
        a.secrets.set(server.MAIL_SECRET, "me@qq.example", "x")
        a.add_rule({"source": "mailbox", "kind": "sender", "value": "ad@shop.example", "action": "ignore"})
        with self.assertRaises(ValueError):
            a.export_gmail_filters({"source": "mailbox"})
        self.assertFalse(a.rules_view("mailbox")["gmail"])
        self.assertEqual(a.rules_view("demo")["rules"], [])       # the mailbox rule stays in the mailbox


class PartRuleTests(unittest.TestCase):
    """「主题包含」「发件人包含」: a part of the subject / of the From line (name and address), in any case."""

    def setUp(self):
        home = tempfile.mkdtemp()
        self.app = server.App(secret_store=FileStore(os.path.join(home, "c.json")), state_store=Store(os.path.join(home, "s.db")))
        self.addCleanup(self.app.store.close)
        self.st = self.app.store

    def mail(self, n: int, subject: str, name: str, addr: str) -> int:
        iid, _ = self.st.upsert_message("demo", {"message_id": f"<p{n}@x.example>", "uid": str(n), "subject": subject,
                                                 "from_name": name, "from_addr": addr,
                                                 "from_domain": addr.rsplit("@", 1)[-1]})
        self.st.set_suggestion(iid, {"action": "reply", "priority": "medium"}, "model")
        return iid

    def test_kept_in_lower_case_with_spaces_made_one(self):
        rid = self.st.add_rule(ME, "subject", "  Invoice   DUE ", "archive", "归档")
        self.assertEqual(self.st.rule(rid)["value"], "invoice due")
        self.assertEqual(self.st.add_rule(ME, "subject", "invoice due", "archive", "归档"), rid)     # the same rule
        rid2 = self.st.add_rule(ME, "from", "Acme News", "ignore", "删除")
        self.assertEqual(self.st.rule(rid2)["value"], "acme news")
        self.assertEqual(rule_value("sender", " A@B.example "), "a@b.example")                       # as before
        with self.assertRaisesRegex(ValueError, "未知的规则类型"):
            self.st.add_rule(ME, "body", "anything", "archive", "归档")

    def test_too_short_is_refused(self):
        for kind in ("subject", "from"):
            for short in ("a", "ab", " a  b ", "!!!", "--x", "票", "【票】"):
                with self.assertRaisesRegex(ValueError, "太短", msg=(kind, short)):
                    rule_value(kind, short)
            for ok in ("abc", "a1b", "发票", "a票", "票 1"):
                self.assertTrue(rule_value(kind, ok), (kind, ok))
        self.assertEqual(rule_value("sender", "a"), "a")                  # whole-value kinds: no minimum, as before
        with self.assertRaisesRegex(ValueError, "太短"):                 # from the page: nothing kept, nothing logged
            self.app.add_rule({"source": "demo", "kind": "subject", "value": "票", "action": "archive"})
        self.assertEqual(self.st.rules("demo"), [])
        self.assertEqual(self.st.log_entries("demo"), [])

    def test_full_width_invisible_and_quotes(self):
        self.assertEqual(rule_value("subject", "ＩＮＶ"), "inv")                  # full-width is the same letters
        with self.assertRaisesRegex(ValueError, "太短"):
            rule_value("subject", "ａｂ")                                        # ...and counts as they do
        with self.assertRaisesRegex(ValueError, "太短"):
            rule_value("subject", "１２")
        self.assertTrue(rule_matches("subject", rule_value("subject", "ｓａｌｅ"), {"subject": "Big SALE today"}))
        self.assertTrue(rule_matches("subject", "sale", {"subject": "Big ＳＡＬＥ today"}))
        self.assertEqual(rule_value("subject", "a\u200bb\u200bc\x01"), "abc")    # invisible and control: gone
        self.assertTrue(rule_matches("subject", "abc", {"subject": "x a\u200bbc y"}))
        with self.assertRaisesRegex(ValueError, "太短"):
            rule_value("subject", "\u200b\u200b\u200b")
        raw = rule_value("from", '"Acme, Inc." <News@Acme.example>')              # a From header pasted as it is
        self.assertEqual(raw, "acme, inc. <news@acme.example>")
        self.assertTrue(rule_matches("from", raw, {"from_name": "Acme, Inc.", "from_addr": "news@acme.example"}))
        self.assertTrue(rule_matches("from", "bob the builder", {"from_name": 'Bob "the builder"', "from_addr": "b@x.example"}))
        self.assertEqual(rule_value("subject", 'say "hi" now'), 'say "hi" now')   # a subject keeps its quotes
        xml = gmailfilters.build_xml([{"id": 1, "kind": "subject", "value": rule_value("subject", "ok\x01go"),
                                       "action": "archive"}], ME, at=0)
        self.assertEqual(props(xml)[0]["subject"], '"okgo"')                     # well-formed XML

    def test_the_agent_hears_of_whole_words(self):
        from luoke_mail import agent_data
        self.app.jobs["f1"] = {"id": "f1", "kind": "filter_preview", "account": "demo", "status": "done", "stage": "",
                               "done": 0, "total": 0, "error": None, "cancel": False,
                               "result": {"rule": {"id": 1, "kind": "subject", "value": "news", "action": "archive"},
                                          "checked": False, "advice": "", "ways": []}}
        self.assertTrue(agent_data.job(self.app, {"id": "f1"})["result"]["whole_words"])
        self.app.jobs["f1"]["result"]["rule"]["kind"] = "sender"
        self.assertFalse(agent_data.job(self.app, {"id": "f1"})["result"]["whole_words"])
        self.app.add_rule({"source": "demo", "kind": "subject", "value": "news", "action": "archive"})
        with mock.patch.object(agent_data, "_one", return_value="demo"):
            out = agent_data.gmail_filters(self.app, {}, {})
        self.assertIn("按整个词匹配", out["text"])

    def test_subject_part_in_any_case(self):
        m = {"subject": "Your  INVOICE due soon", "from_name": "Shop", "from_addr": "billing@shop.example"}
        self.assertTrue(rule_matches("subject", "invoice due", m))           # the subject's runs of spaces made one
        self.assertTrue(rule_matches("subject", "voice", m))                 # a part of a word: a part
        self.assertFalse(rule_matches("subject", "invoices", m))
        self.assertFalse(rule_matches("subject", "shop", m))                 # the sender is not the subject
        self.assertFalse(rule_matches("subject", "invoice", {"from_addr": "a@b.example"}))
        self.assertTrue(rule_matches("subject", "发票", {"subject": "【电子发票】您的订单"}))
        self.assertFalse(rule_matches("subject", "发票", {"subject": "您的订单已发货"}))

    def test_from_part_is_the_name_and_the_address(self):
        m = {"subject": "news from acme", "from_name": "ACME 新闻", "from_addr": "letters@mail.acme.example"}
        self.assertTrue(rule_matches("from", "acme 新闻", m))
        self.assertTrue(rule_matches("from", "letters@", m))
        self.assertTrue(rule_matches("from", "acme.example", m))
        self.assertTrue(rule_matches("from", "新闻 <letters", m))           # as the From line reads
        whole = rule_value("from", "  ACME   新闻 <Letters@Mail.Acme.example> ")       # as typed, brackets and all
        self.assertTrue(rule_matches("from", whole, m))
        self.assertFalse(rule_matches("from", "news", m))                    # the subject is not the sender
        self.assertFalse(rule_matches("from", "beta", m))
        self.assertTrue(rule_matches("from", "letters@mail", {"from_addr": "letters@mail.acme.example"}))   # no name
        self.assertFalse(rule_matches("from", "acme", {}))

    def test_sorting_applies_it_to_pending_mail_and_undo_takes_it_back(self):
        hit = self.mail(1, "【电子发票】十一月账单", "某某商城", "billing@shop.example")
        miss = self.mail(2, "十一月账单", "某某商城", "billing@shop.example")
        other = self.mail(3, "Weekly Digest", "Acme NEWS", "letters@acme.example")
        r = self.app.add_rule({"source": "demo", "kind": "subject", "value": "电子发票", "action": "archive"})
        self.assertEqual(r["applied"], 1)
        self.assertEqual(self.st.get(hit)["action"], "archive")
        self.assertEqual(self.st.get(miss)["action"], "reply")
        self.assertIn("主题包含「电子发票」", self.st.get(hit)["reason"])
        r2 = self.app.add_rule({"source": "demo", "kind": "from", "value": "acme news", "action": "ignore"})
        self.assertEqual((r2["applied"], self.st.get(other)["action"]), (1, "ignore"))
        self.assertEqual(self.st.rules("demo")[0]["hits"], 1)
        self.app.undo("demo", r["log_id"])
        self.assertEqual(self.st.get(hit)["action"], "reply")
        self.assertEqual([x["kind"] for x in self.st.rules("demo")], ["from"])

    def test_the_model_is_told_the_rule(self):
        from luoke_mail import triage
        self.assertIn("主题包含「电子发票」", triage.rule_text({"kind": "subject", "value": "电子发票", "action": "archive"}))
        self.assertIn("发件人包含「acme」", triage.rule_text({"kind": "from", "value": "acme", "action": "ignore"}))

    def test_remembering_a_change_never_makes_a_part_rule(self):
        iid = self.mail(1, "Hello there", "Bob", "bob@x.example")
        r = self.app.override({"source": "demo", "ids": [iid], "action": "archive", "remember": "subject"})
        self.assertNotIn("规则", r["message"])
        self.assertEqual(self.st.rules("demo"), [])

    def test_filter_preview_counts_by_the_part_and_offers_nothing_wider(self):
        rid, _, _ = self.app._add_rule("demo", "subject", "invoice", "archive")
        rule = self.st.rule(rid)
        headers = [{"message_id": "<1@x>", "subject": "Invoice #12", "from_addr": "a@shop.example", "from_domain": "shop.example",
                    "list_id": "bills.shop.example"},
                   {"message_id": "<2@x>", "subject": "Your INVOICE", "from_addr": "a@shop.example", "from_domain": "shop.example",
                    "list_id": "bills.shop.example"},
                   {"message_id": "<3@x>", "subject": "Sale", "from_addr": "a@shop.example", "from_domain": "shop.example",
                    "list_id": "bills.shop.example"}]
        job = {"cancel": False, "stage": "", "done": 0, "total": 0}
        with mock.patch.object(self.app, "has_model", return_value=False):
            res = self.app._filter_preview("demo", rule, headers, job)
        self.assertEqual([(w["kind"], w["count"], w["label"]) for w in res["ways"]], [("subject", 2, "主题包含")])
        self.assertIn("按整个词匹配", res["advice"])
        sender, _, _ = self.app._add_rule("demo", "sender", "a@shop.example", "archive")        # as before: wider ways
        with mock.patch.object(self.app, "has_model", return_value=False):
            res = self.app._filter_preview("demo", self.st.rule(sender), headers, job)
        self.assertEqual([w["kind"] for w in res["ways"]], ["sender", "domain", "list"])
        self.assertNotIn("按整个词匹配", res["advice"])

    def test_gmail_export_as_a_phrase(self):
        rules = [{"id": 1, "kind": "subject", "value": "invoice due", "action": "archive"},
                 {"id": 2, "kind": "from", "value": "acme news", "action": "ignore"},
                 {"id": 3, "kind": "subject", "value": '-say "hi" or bye', "action": "follow_up"},
                 {"id": 4, "kind": "subject", "value": "电子发票", "action": "reply"}]
        ok, skipped = gmailfilters.split(rules)
        self.assertEqual(([r["id"] for r in ok], skipped[0]["rule"]["id"]), ([1, 2, 3], 4))
        entries = props(gmailfilters.build_xml(ok, ME, at=0))
        self.assertEqual(entries[0], {"subject": '"invoice due"', "shouldArchive": "true", "shouldMarkAsRead": "true"})
        self.assertEqual(entries[1], {"from": '"acme news"', "shouldMarkAsRead": "true", "shouldTrash": "true"})
        self.assertEqual(entries[2]["subject"], '"-say hi or bye"')         # operators are words in a phrase
        self.assertIn("主题包含「电子发票」", gmailfilters.describe(skipped[0]["rule"]))
        self.app.add_rule({"source": "demo", "kind": "subject", "value": "Invoice Due", "action": "archive"})
        out = self.app.export_gmail_filters({"source": "demo"})
        self.assertEqual(props(out["xml"])[0]["subject"], '"invoice due"')
        self.assertIn("按整个词匹配", out["note"])
        self.app.add_rule({"source": "demo", "kind": "sender", "value": "a@b.example", "action": "archive"})
        self.assertIsNone(self.app.export_gmail_filters({"source": "demo"})["note"])          # only that one
        self.assertIn("subject", self.app.state()["gmail_word_kinds"])


if __name__ == "__main__":
    unittest.main()
