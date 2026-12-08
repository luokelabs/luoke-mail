import imaplib
import json
import os
import ssl
import sys
import tempfile
import time
import unittest
from unittest import mock
from email.message import EmailMessage
from email.utils import formatdate

_tmp = tempfile.mkdtemp(prefix="luoke-test-")
os.environ["LUOKE_MAIL_HOME"] = _tmp          # must be set before importing luoke_mail.config
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import isolate  # noqa: F401,E402 -- first: never the user's real data (tests/isolate.py)
from luoke_mail import engines, mailbox, providers, samples, triage  # noqa: E402
from luoke_mail.credstore import FileStore  # noqa: E402
from fakes import GOOD, FakeChat, FakeIMAP, suggestion  # noqa: E402


def make_mail(subject="测试", body="正文", html=None, charset="utf-8", attach=False, sender="李婷 <liting@corp.example>",
              days_ago=0):
    m = EmailMessage()
    m["From"] = sender
    m["To"] = "me@example.com"
    m["Subject"] = subject
    # relative to today: syncs read "the last N days", so a fixed date would age out of the tests
    m["Date"] = formatdate(time.time() - days_ago * 86400 - 3600, localtime=True)
    m["Message-ID"] = "<abc123@corp.example>"
    if html is not None and body is None:
        m.set_content(html, subtype="html", charset=charset)
    else:
        m.set_content(body, charset=charset)
        if html is not None:
            m.add_alternative(html, subtype="html")
    if attach:
        m.add_attachment(b"%PDF-1.4 fake", maintype="application", subtype="pdf", filename="评审材料.pdf")
    return m.as_bytes()


class ParseTests(unittest.TestCase):
    def test_the_mailboxs_own_verdict_on_the_sender(self):
        """Gmail adds Authentication-Results on receipt, on top; a sender can write one into the message, below it."""
        def raw(*results, sender="American Express <accounts@welcome.bank.example>"):
            head = "".join(f"Authentication-Results: {r}\r\n" for r in results)
            return head.encode() + make_mail("Your decision is ready", "View our decision online.", sender=sender)
        gm = "mx.google.com"
        ok = "mx.google.com; dkim=pass header.i=@welcome.bank.example; spf=pass; dmarc=pass (p=REJECT) header.from=welcome.bank.example"
        self.assertEqual(mailbox.parse_message(raw(ok), gm)["auth"], "pass")
        bad = "mx.google.com; dkim=none; spf=softfail; dmarc=fail (p=REJECT) header.from=welcome.bank.example"
        self.assertEqual(mailbox.parse_message(raw(bad, ok), gm)["auth"], "fail")      # the forged one below is not read
        self.assertIsNone(mailbox.parse_message(raw("evil.example; dmarc=pass header.from=welcome.bank.example"), gm)["auth"])
        self.assertIsNone(mailbox.parse_message(raw(ok), None)["auth"])               # a provider not relied on
        self.assertIsNone(mailbox.parse_message(raw(ok, sender="x <a@other.example>"), gm)["auth"])   # not this From
        self.assertIsNone(mailbox.parse_message(raw(ok.replace("dmarc=pass", "dmarc=bestguesspass")), gm)["auth"])
        line = lambda auth: [x for x in triage.build_messages({"from_addr": "a@welcome.bank.example", "auth": auth})[1]  # noqa: E731
                             ["content"].splitlines() if x.startswith("发件域名验证")]
        self.assertIn("确实来自 welcome.bank.example", line("pass")[0])
        self.assertIn("没有通过", line("fail")[0])
        self.assertEqual(line(None), [])
        # without a verdict the prompt is what it was: the meaning travels with the verdict, not in the system prompt
        # (0.13.0 had it there, and the 9B base took any foreign sender domain for a sign of phishing)
        self.assertNotIn("发件域名", triage.SYSTEM_PROMPT)
        self.assertIn("官方域名", line("pass")[0])

    def test_plain_with_attachment(self):
        r = mailbox.parse_message(make_mail("会议邀请", "周三下午三点开会", attach=True))
        self.assertEqual(r["subject"], "会议邀请")
        self.assertEqual(r["from_name"], "李婷")
        self.assertEqual(r["from_addr"], "liting@corp.example")
        self.assertIn("周三下午三点", r["body"])
        self.assertEqual(r["attachments"], ["评审材料.pdf"])
        self.assertEqual(r["message_id"], "<abc123@corp.example>")

    def test_an_unclosed_head_does_not_empty_the_body(self):
        """luoke-mail#28: a <head> never closed skipped everything after it -- the model got 「（正文为空）」."""
        text = mailbox.html_to_text("<html><head><title>促销</title><style>p{color:red}</style>"
                                    "<body><p>请在 10 月 30 日前点击确认。</p></body></html>")
        self.assertIn("请在 10 月 30 日前点击确认。", text)
        self.assertNotIn("color", text)

    def test_preheader_padding_is_cleared(self):
        """luoke-mail#28: &#8199; and &shy; in the usual padding were left -- 600 invisible characters up front."""
        pad = "\u034f\u200c\u00a0\u2007\ufeff\u00ad" * 300
        self.assertEqual(mailbox.clean_body(pad + "您的订单已发货"), "您的订单已发货")
        self.assertEqual(mailbox.clean_body("co\u00adop 1\u20071"), "coop 1 1")

    def test_long_tracking_links_give_way_to_the_text(self):
        """luoke-mail#28: buttons written as 「text <a tracking link of hundreds of characters>」 filled the 6,000
        characters and the deadline after them was cut off. A long link is told by its host; short ones stay."""
        track = "https://click.mail.shop.example/ls/click?upn=" + "x7Qa" * 60
        body = "".join(f"商品 {i} ¥99 <{track}{i}>\n" for i in range(40)) + "请在 10 月 30 日前上传退货凭证。"
        out = mailbox.clean_body(body)
        self.assertIn("请在 10 月 30 日前上传退货凭证。", out)
        self.assertIn("https://click.mail.shop.example/…", out)          # still a link to the eye, not a mark
        self.assertNotIn("〔链接", out)
        self.assertNotIn("upn=", out)
        self.assertIn("http://icbc-verify.example/login", mailbox.clean_body("请登录 http://icbc-verify.example/login 验证"))

    def test_the_part_that_has_the_message_is_read(self):
        """luoke-mail#28: the plain-text part was used whenever there was one -- also when it was HTML source, or a
        line saying to read the HTML version."""
        html = "<html><body><p>您的订单 4471 已发货，预计周四送达。</p>" + "<p>商品清单</p>" * 30 + "</body></html>"
        self.assertIn("预计周四送达", mailbox.pick_body("您的客户端不支持 HTML，请查看网页版。", html))
        self.assertIn("预计周四送达", mailbox.pick_body(html, None))                  # HTML source in the plain part
        self.assertNotIn("<p>", mailbox.pick_body(html, None))
        same = "<html><body><p>周五开会，带上电脑。</p><p>-- 王磊</p></body></html>"           # its own HTML version
        self.assertEqual(mailbox.pick_body("周五开会，带上电脑。\n-- 王磊", same), "周五开会，带上电脑。\n-- 王磊")

    def test_html_only_gb18030(self):
        html = "<html><head><style>p{color:red}</style></head><body><p>您的账单</p><p>应还 3,280 元</p><script>x()</script></body></html>"
        r = mailbox.parse_message(make_mail("账单", None, html=html, charset="gb18030"))
        self.assertIn("您的账单", r["body"])
        self.assertIn("应还 3,280 元", r["body"])
        self.assertNotIn("color:red", r["body"])
        self.assertNotIn("x()", r["body"])

    def test_gb2312_mail_with_characters_only_gb18030_has(self):
        """A bank's notice says gb2312 but its shop names use characters gb2312 lacks: they came out as U+FFFD."""
        from email.message import EmailMessage
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = "银行 <notice@bank.example>", "me@example.com", "消费提醒"
        m.set_content("您在 鑫華餐廳 消费 128.00 元。", charset="gb18030")
        raw = m.as_bytes().replace(b'charset="gb18030"', b'charset="gb2312"')
        self.assertIn(b'charset="gb2312"', raw)
        body = mailbox.parse_message(raw)["body"]
        self.assertIn("鑫華餐廳", body)
        self.assertNotIn("\ufffd", body)

    def test_quoted_history_removed(self):
        body = "已经解决了，不用管了。\n\n在 2026年10月11日 21:03，王磊 写道：\n> 测试环境一直报 403\n> 急"
        r = mailbox.parse_message(make_mail("Re: 测试环境", body))
        self.assertIn("已经解决了", r["body"])
        self.assertNotIn("403", r["body"])
        body_en = "Sounds good, see you then.\n\nOn Mon, Oct 12, 2026 at 9:00 AM Daniel <d@x.example> wrote:\n> Can we meet?"
        self.assertNotIn("Can we meet", mailbox.clean_body(body_en))

    def test_body_truncated(self):
        self.assertLess(len(mailbox.clean_body("字" * 20000)), mailbox.BODY_CHAR_LIMIT + 50)


class JunkRuleTests(unittest.TestCase):
    """A rule 「以后都移到垃圾邮件」 is the user not wanting the mail, not a scam (prompt review, 10-22): the
    model is asked for ignore only, nothing makes it suspicious, and the page carries it out as 移到垃圾邮件."""

    def test_junk_rule_asks_for_ignore_not_suspicious(self):
        from luoke_mail import pipeline
        rule = {"id": 3, "kind": "list", "value": "promo.shop.example", "action": "spam"}
        text = triage.rule_text(rule)
        self.assertIn("action 设为 ignore", text)
        self.assertNotIn("suspicious", text)
        self.assertTrue(pipeline.follows_rule({"action": "ignore", "suspicious": False}, rule))
        s = pipeline.rule_suggestion({"category": "promotion", "subject": "促销"}, rule)
        self.assertEqual((s["action"], s["category"], s["suspicious"]), ("ignore", "promotion", False))


class DraftTests(unittest.TestCase):
    class Link:
        def __init__(self, answers):
            self.answers, self.seen = list(answers), []

        def fit(self, task, build, n):
            return n

        def chat(self, task, messages, schema, max_tokens=None):
            self.seen.append(messages)
            return self.answers.pop(0), None, None

        def again(self, task, messages, content, note):
            return messages + [{"role": "assistant", "content": content}, {"role": "user", "content": note}]

    def test_no_signature_is_not_a_name_and_a_bad_answer_is_asked_again(self):
        import datetime as dt
        link = self.Link(["不是 JSON", '{"body": "好的，周五前发你。"}'])
        body = triage.draft_reply({"subject": "Q3", "body": "能发我数据吗？"}, ["周五前发"], link, today=dt.date(2026, 10, 22))
        self.assertEqual(body, "好的，周五前发你。")
        system = link.seen[0][0]["content"]
        self.assertIn("今天是 2026-10-22", system)
        self.assertIn("结尾不要署名", system)
        self.assertNotIn("（不署名）", system)
        self.assertEqual(len(link.seen), 2)                       # asked once more
        with self.assertRaises(engines.EngineError):
            triage.draft_reply({"subject": "Q3", "body": "x"}, [], self.Link(["坏", "也坏"]))
        named = self.Link(['{"body": "好"}'])
        triage.draft_reply({"subject": "Q3", "body": "x"}, [], named, signature="小周")
        self.assertIn("结尾署名「小周」", named.seen[0][0]["content"])

    def test_contact_details_the_mail_never_had(self):
        mail = {"from_addr": "li@corp.example", "to": ["me@x.example"], "cc": ["wang@corp.example"],
                "subject": "订单 20261104001 的发票", "body": "有问题打 010-6123 4567 找我。"}
        # everything the mail has, the user's own signature, dates and times: nothing to check
        ok = ("李老师好，发票已开，单号 20261104001。抄送王老师 wang@corp.example，我的邮箱 me@x.example。"
              "有事打 010 61234567，或我的手机 +86 138 0000 1234。2026-11-05 14:00 见。")
        self.assertEqual(triage.draft_strangers(mail, ok, "me@x.example", "小周 13800001234"), [])
        self.assertIsNone(triage.draft_note(mail, ok, "me@x.example", "小周 13800001234"))
        odd = "请把材料寄到 zhang@other.example，或打 021-5555 6666。"
        self.assertEqual(triage.draft_strangers(mail, odd), ["zhang@other.example", "021-5555 6666"])
        self.assertEqual(triage.draft_note(mail, odd),
                         "草稿里有原信没有的联系方式（zhang@other.example、021-5555 6666），发出前请核对。")


class UnsubscribeFinderTests(unittest.TestCase):
    def mk(self, html=None, text=None):
        m = EmailMessage()
        m["Subject"], m["From"] = "x", "shop@x.example"
        if text:
            m.set_content(text)
        if html:
            (m.add_alternative if text else m.set_content)(html, subtype="html")
        return m.as_bytes()

    def test_cases(self):
        f = mailbox.find_unsubscribe
        self.assertEqual(f(self.mk(html='<a href="https://s.example/u?i=1">Unsubscribe</a><a href="https://s.example">Home</a>')),
                         {"kind": "link", "url": "https://s.example/u?i=1"})
        self.assertEqual(f(self.mk(html='<a href="https://x.example/prefs">点此退订</a>'))["url"], "https://x.example/prefs")
        self.assertEqual(f(self.mk(text="如需退订请访问 https://m.example/td?x=1 。"))["url"], "https://m.example/td?x=1")
        self.assertEqual(f(self.mk(text="限时优惠。退订请回复 TD。")), {"kind": "reply", "keyword": "TD"})
        self.assertIsNone(f(self.mk(text="欢迎访问 https://x.example 看看新品")))


class ImapTests(unittest.TestCase):
    def msgs(self):
        return [(make_mail("旧邮件", "已读的"), True), (make_mail("新邮件一", "未读 A"), False), (make_mail("新邮件二", "未读 B"), False)]

    def test_readonly_fetch_unseen_newest_first(self):
        with FakeIMAP(self.msgs()) as srv:
            with mailbox.Mailbox("custom", "me@example.com", "secret", host="127.0.0.1", port=srv.port, ssl=False, timeout=5) as mb:
                self.assertEqual(mb.stats(), {"total": 3, "unseen": 2})
                got = mb.fetch_recent(limit=10, unseen_only=True, days=None)
        self.assertEqual([m["subject"] for m in got], ["新邮件二", "新邮件一"])
        self.assertIn("EXAMINE", srv.commands)          # read-only open
        self.assertNotIn("SELECT", srv.commands)
        self.assertNotIn("ID", srv.commands)            # never sent to non-NetEase servers (QQ hangs on it)
        self.assertEqual(srv.violations, [])

    def test_header_scan_reports_sizes(self):
        with FakeIMAP(self.msgs()) as srv:
            with mailbox.Mailbox("custom", "me@example.com", "secret", host="127.0.0.1", port=srv.port, ssl=False, timeout=5) as mb:
                hs = mb.fetch_headers(days=3650)
        self.assertEqual(len(hs), 3)
        self.assertTrue(all(h["size"] > 100 for h in hs))

    def test_netease_requires_id(self):
        with FakeIMAP(self.msgs(), flavour="netease") as srv:
            with mailbox.Mailbox("163", "me@example.com", "secret", host="127.0.0.1", port=srv.port, ssl=False, timeout=5) as mb:
                self.assertEqual(mb.stats()["total"], 3)
            self.assertIn("ID", srv.commands)

    def test_unsafe_login_message(self):
        with FakeIMAP(self.msgs(), flavour="netease") as srv:
            with self.assertRaises(mailbox.MailError) as ctx:
                mailbox.Mailbox("custom", "me@example.com", "secret", host="127.0.0.1", port=srv.port, ssl=False, timeout=5).open()
        self.assertIn("网易邮箱拒绝登录", str(ctx.exception))

    def test_wrong_password_message(self):
        with FakeIMAP(self.msgs()) as srv:
            with self.assertRaises(mailbox.MailError) as ctx:
                mailbox.Mailbox("qq", "me@example.com", "nope", host="127.0.0.1", port=srv.port, ssl=False, timeout=5).open()
        self.assertIn("授权码", str(ctx.exception))

    def test_gmail_app_password_spaces_stripped(self):
        mb = mailbox.Mailbox("gmail", "me@gmail.com", "abcd efgh ijkl mnop")
        self.assertEqual(mb.secret, "abcdefghijklmnop")
        self.assertEqual(mailbox.Mailbox("qq", "me@qq.com", "abcd\u3000efgh\u00a0ijkl mnop\n").secret, "abcdefghijklmnop")
        self.assertEqual(mailbox.Mailbox("custom", "me@example.com", "my pass", host="h").secret, "my pass")

    def test_each_provider_says_what_to_check_when_login_is_refused(self):
        for provider, says in (("gmail", "应用专用密码"), ("qq", "不是 QQ 密码"), ("163", "开启 IMAP/SMTP 服务"),
                               ("custom", "单独生成的密码")):
            with FakeIMAP(self.msgs()) as srv:
                with self.assertRaises(mailbox.MailError) as ctx:
                    mailbox.Mailbox(provider, "me@example.com", "nope", host="127.0.0.1", port=srv.port, ssl=False,
                                    timeout=5).open()
            self.assertIn(says, str(ctx.exception), provider)
        gmail = mailbox.friendly_error(imaplib.IMAP4.error(
            "[ALERT] Application-specific password required: https://support.google.com/accounts/answer/185833 (Failure)"), "gmail")
        self.assertIn("不是 Google 账号的登录密码", str(gmail))
        web = mailbox.friendly_error(imaplib.IMAP4.error("[WEBALERT https://accounts.google.com/signin/continue?x] Web login required."), "gmail")
        self.assertIn("确认是你本人", str(web))
        for p in providers.PROVIDERS.values():
            self.assertTrue(p["steps"] and p["trouble"] and p["refused"])


class TlsCompatTests(unittest.TestCase):
    """luoke-mail#40: imap.139.com offers RSA key exchange only; Python's default ciphers have none of it."""

    HANDSHAKE = "[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE] sslv3 alert handshake failure (_ssl.c:1000)"

    def setUp(self):
        mailbox._compat_hosts.clear()
        self.addCleanup(mailbox._compat_hosts.clear)

    def connect(self, outcomes, host="imap.139.example"):
        seen = []

        def fake(host, port, timeout=None, ssl_context=None):
            seen.append(ssl_context)
            out = outcomes.pop(0)
            if isinstance(out, Exception):
                raise out
            return out
        with mock.patch.object(imaplib, "IMAP4_SSL", fake):
            conn = mailbox.Mailbox("custom", "me@example.com", "pw", host=host, port=993)._connect()
        return conn, seen

    def test_a_failed_handshake_is_tried_once_more_with_rsa_and_remembered(self):
        if mailbox.compat_context() is None:
            self.skipTest("this TLS library takes no cipher list with a security level")
        conn, seen = self.connect([ssl.SSLError(1, self.HANDSHAKE), "conn"])
        self.assertEqual(conn, "conn")
        self.assertIsNone(seen[0])                                  # the default first
        ctx = seen[1]
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)        # certificates checked as before
        self.assertTrue(ctx.check_hostname)
        names = [c["name"] for c in ctx.get_ciphers()]
        self.assertIn("AES256-GCM-SHA384", names)                   # what 139 settles on
        self.assertFalse(any("SHA" == n.rsplit("-", 1)[-1] for n in names))   # no SHA-1 suites came with it
        _, seen = self.connect(["again"])                           # the same host goes straight to it
        self.assertIsNotNone(seen[0])
        _, seen = self.connect(["other"], host="imap.other.example")
        self.assertIsNone(seen[0])                                  # other hosts keep the default

    def test_other_tls_errors_are_not_retried(self):
        for err in (ssl.SSLCertVerificationError(1, "certificate verify failed"), ssl.SSLError(1, "wrong version number")):
            with self.assertRaises(ssl.SSLError):
                self.connect([err, "never"])
        self.assertFalse(mailbox._compat_hosts)

    def test_a_handshake_that_still_fails_says_so(self):
        msg = str(mailbox.friendly_error(ssl.SSLError(1, self.HANDSHAKE), "custom"))
        self.assertIn("加密连接", msg)
        self.assertNotIn("服务器地址。", msg.split("：")[0])


class RouteTests(unittest.TestCase):
    def test_no_route_is_named_twice(self):
        """A dict literal keeps the last of two equal keys: 0.10 to 0.13 had /api/profile twice, and the settings'
        sync range and signature were never saved."""
        import ast
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "luoke_mail", "server.py")
        for node in ast.walk(ast.parse(open(path, encoding="utf-8").read())):
            if isinstance(node, ast.Dict):
                keys = [k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)]
                self.assertEqual(len(keys), len(set(keys)), [k for k in keys if keys.count(k) > 1])


class IsolationTests(unittest.TestCase):
    """Tests never reach the user's real data: every module imports tests/isolate.py before luoke_mail."""

    def test_every_test_module_isolates_itself_first_and_the_data_folder_is_not_the_owners(self):
        import glob
        import re
        from luoke_mail import config
        self.assertNotEqual(os.path.realpath(config.CONFIG_DIR), os.path.realpath(config.DEFAULT_DIR))
        here = os.path.dirname(os.path.abspath(__file__))
        first = re.compile(r"^(from|import) (luoke_mail|fakes|test_\w+|run_tasks|task_sets|agent_a2ui)\b")
        for path in glob.glob(os.path.join(here, "test_*.py")):
            lines = open(path, encoding="utf-8").read().split("\n")
            at = next((n for n, l in enumerate(lines) if l.startswith("import isolate")), None)
            uses = next((n for n, l in enumerate(lines) if first.match(l)), None)
            self.assertIsNotNone(at, os.path.basename(path))
            self.assertTrue(uses is None or at < uses, os.path.basename(path))


class SecureDeleteTests(unittest.TestCase):
    def test_a_removed_mailboxs_mail_is_gone_from_the_file(self):
        """「移除邮箱」 says its records are deleted: the text must not stay in the database file's free pages."""
        from luoke_mail.store import Store
        path = os.path.join(tempfile.mkdtemp(), "s.db")
        st = Store(path)
        secret = "螺壳删除测试-7f3a9c"
        st.upsert_message("gone@example.com", {"message_id": "<x@y>", "uid": "1", "subject": secret, "body": secret * 50,
                                               "from_addr": "a@b.example"})
        st.upsert_message("kept@example.com", {"message_id": "<k@y>", "uid": "2", "subject": "留着", "body": "留着",
                                               "from_addr": "a@b.example"})
        st.clear_account("gone@example.com")
        st.close()
        for suffix in ("", "-journal", "-wal"):
            if os.path.exists(path + suffix):
                with open(path + suffix, "rb") as f:
                    self.assertNotIn(secret.encode(), f.read(), suffix or "db")

    def test_suspicious_mail_still_waiting_is_sorted_again_once_the_prompt_changes(self):
        from luoke_mail.store import Store
        st = Store(os.path.join(tempfile.mkdtemp(), "s.db"))
        self.addCleanup(st.close)
        st.resort_suspicious("a")                                      # the prompt the store was sorted with
        ids = {}
        for n in ("sus", "fine", "done"):
            ids[n], _ = st.upsert_message("me@example.com", {"message_id": f"<{n}@y>", "uid": n, "subject": n, "body": n, "from_addr": "a@b.example"})
            st.set_suggestion(ids[n], {"category": "phishing" if n != "fine" else "work", "reason": "", "reply_points": [],
                                       "event": None, "suspicious": n != "fine", "due_date": None, "priority": "high",
                                       "action": "ignore" if n != "fine" else "reply", "summary": n}, "model", "m")
        st.set_state([ids["done"]], "done", "archive")
        self.assertEqual(st.resort_suspicious("a"), 0)                 # the same prompt: nothing
        self.assertEqual(st.resort_suspicious("b"), 1)                 # a new one: the waiting suspicious one only
        self.assertEqual({i["subject"] for i in st.unanalyzed("me@example.com")}, {"sus"})
        self.assertEqual(st.resort_suspicious("b"), 0)                 # once

    def test_a_reply_point_handing_over_personal_details_is_dropped(self):
        out = triage.parse_output(json.dumps({"action": "reply", "reply_points": ["确认参加周三的会", "回复手机号以便确认", "告知验证码"]}))
        self.assertEqual(out["reply_points"], ["确认参加周三的会"])

    def test_an_older_file_is_scrubbed_once(self):
        import sqlite3
        from luoke_mail import store
        path = os.path.join(tempfile.mkdtemp(), "s.db")
        db = sqlite3.connect(path)                                   # 0.13.2: no secure_delete, a deleted row
        db.executescript(store.SCHEMA)
        db.execute("INSERT INTO items (account, message_id, body) VALUES ('a', '<m>', ?)", ("旧的删除-2b8d" * 40,))
        db.commit()
        db.execute("DELETE FROM items")
        db.commit()
        db.close()
        st = store.Store(path)
        self.assertGreaterEqual(st.db.execute("PRAGMA user_version").fetchone()[0], 1)     # 2: the verdicts read again too
        st.close()
        with open(path, "rb") as f:
            self.assertNotIn("旧的删除-2b8d".encode(), f.read())


class UninstallTests(unittest.TestCase):
    def test_the_keychain_items_go_before_the_app_is_uninstalled(self):
        """螺壳主控's 「卸载…」 runs `--forget-secrets` before deleting the app and ~/.luoke-mail."""
        from luoke_mail import config, server
        from luoke_mail.credstore import FileStore
        old = config.CONFIG_PATH
        config.CONFIG_PATH = os.path.join(tempfile.mkdtemp(), "config.json")
        self.addCleanup(setattr, config, "CONFIG_PATH", old)
        cfg = config.load()
        cfg["accounts"] = [{"provider": "gmail", "address": "a@example.com"}, {"provider": "qq", "address": "b@qq.com"}]
        cfg["engine"]["base_url"] = "http://127.0.0.1:8000/v1"
        config.save(cfg)
        store = FileStore(os.path.join(tempfile.mkdtemp(), "c.json"))
        for name, account in (("imap", "a@example.com"), ("imap", "b@qq.com"), ("engine", "http://127.0.0.1:8000/v1")):
            store.set(name, account, "secret")
        store.set("imap", "someone-else@example.com", "kept")          # not luoke-mail's settings: not touched
        self.assertEqual(server.forget_secrets(store), 3)
        self.assertIsNone(store.get("imap", "a@example.com"))
        self.assertIsNone(store.get("engine", "http://127.0.0.1:8000/v1"))
        self.assertEqual(store.get("imap", "someone-else@example.com"), "kept")


class StoreMigrationTests(unittest.TestCase):
    def test_an_older_database_gets_the_senders_verdict_column(self):
        import sqlite3
        from luoke_mail import store
        path = os.path.join(tempfile.mkdtemp(), "s.db")
        db = sqlite3.connect(path)
        db.executescript(store.SCHEMA.replace(" auth TEXT,", ""))                # as 0.12 made it
        db.close()
        Store = store.Store
        st = Store(path)
        self.addCleanup(st.close)
        self.assertIn("auth", [r[1] for r in st.db.execute("PRAGMA table_info(items)")])


class TriageTests(unittest.TestCase):
    def test_parse_variants(self):
        self.assertEqual(triage.parse_output(GOOD)["action"], "reply")
        fenced = "```json\n" + GOOD + "\n```"
        self.assertEqual(triage.parse_output(fenced)["due_date"], json.loads(GOOD)["due_date"])
        noisy = "<think>想一想</think>好的，结果如下：" + GOOD + " 以上。"
        self.assertEqual(triage.parse_output(noisy)["priority"], "high")

    def test_normalisation(self):
        r = triage.parse_output('{"action":"Follow-Up","category":"weird","priority":"urgent","deadline":"下周三",'
                                '"summary":"x","reason":"y","reply_points":["a","b","c","d"],"suspicious":0}')
        self.assertEqual(r["action"], "follow_up")
        self.assertEqual(r["category"], "other")
        self.assertEqual(r["priority"], "medium")
        self.assertIsNone(r["due_date"])
        self.assertEqual(len(r["reply_points"]), 3)

    def test_a_return_trip_is_two_events(self):
        back = {"title": "回程", "date": "2026-12-22", "start": "15:30", "end": "21:15", "location": "香港"}
        r = triage.parse_output(suggestion("schedule", due_date=None, event_title="去程", event_date="2026-12-15", event_start="10:10",
                                           event_end="14:05", more_events=[back, {"date": "不是日期"}, {"date": "2026-12-15", "start": "10:10"}]))
        self.assertEqual(r["event"]["more"], [back])     # no date, or the first one again: dropped
        self.assertEqual([e["date"] for e in triage.events_of(r)], ["2026-12-15", "2026-12-22"])
        self.assertNotIn("more", triage.events_of(r)[0])
        self.assertIsNone(triage.parse_output(suggestion("archive", due_date=None, more_events=[back]))["event"])
        self.assertEqual(triage.events_of({"event": None}), [])

    def test_settled_years_reach_every_event(self):
        res = {"due_date": None, "event": {"date": "2027-08-08", "more": [{"date": "2027-08-10"}]}}
        was = res["event"]["more"]
        triage.settle_dates(res, {"date": "2026-08-03 10:00", "subject": "x", "body": "8月8日、8月10日"})
        self.assertEqual(res["event"]["more"], [{"date": "2026-08-10"}])
        self.assertEqual(was, [{"date": "2027-08-10"}])  # store.resettle compares with the list it read

    def test_event_only_for_schedule(self):
        from fakes import suggestion
        r = triage.parse_output(suggestion("schedule", due_date=None, event_title="评审会", event_date="2026-10-14",
                                           event_start="15:00", event_end="16:30", event_location="3 楼"))
        self.assertEqual(r["event"], {"title": "评审会", "date": "2026-10-14", "start": "15:00", "end": "16:30", "location": "3 楼"})
        r = triage.parse_output(suggestion("archive", due_date=None, event_date="2026-11-01"))
        self.assertIsNone(r["event"])                    # a date on a non-calendar mail is not an event
        r = triage.parse_output(suggestion("reply", suspicious=True))
        self.assertEqual((r["action"], r["category"]), ("ignore", "phishing"))

    def test_the_registered_domain(self):
        for host, base in (("mail.wirex.example", "wirex.example"), ("wirex.example", "wirex.example"),
                           ("a.b.example.co.jp", "example.co.jp"), ("news.bank.com.cn", "bank.com.cn"),
                           ("x.example.io", "example.io"), ("Mail.Example.COM.", "example.com"), ("", "")):
            self.assertEqual(triage.base_domain(host), base, host)

    def test_a_shared_domain_is_matched_by_the_whole_address(self):
        self.assertEqual(triage.seen_as("Noreply@Mail.Wirex.example"), "wirex.example")
        for addr in ("user+bank@gmail.com", "x@qq.com", "a@corp.onmicrosoft.com", "me@someone.github.io", "y@yahoo.co.jp"):
            self.assertEqual(triage.seen_as(addr), addr.lower(), addr)
        self.assertEqual(triage.seen_as(""), "")

    def test_a_vouched_sender_is_not_held_for_impersonation(self):
        # luoke-mail#43: only impersonation is cleared, and only with the provider's word that the model was not
        # told (luoke-mail#53)
        from fakes import suggestion

        def sorted_as(risks, untold, action="follow_up", category="notification", seen=True):
            r = triage.parse_output(suggestion(action, category=category, suspicious=True, risks=risks, priority="high",
                                               reason="发件人域名与官方不符", summary="疑似诈骗邮件，冒充 Wirex 要求点击链接"))
            return triage.settle_risks(r, {"from_addr": "noreply@mail.wirex.example", "auth": None, "sender_seen": seen,
                                           "subject": "Your October statement is ready"}, untold)
        r = sorted_as(["冒充"], "pass")
        self.assertFalse(r["suspicious"])
        self.assertEqual((r["action"], r["category"], r["risks"], r["cleared"]), ("follow_up", "notification", ["冒充"], True))
        self.assertEqual(r["reason"], "这封邮件确实从 mail.wirex.example 发出（邮箱服务商已验证），以前也收到过这个域名的邮件；"
                                      "请确认是你认识的发件方。")
        self.assertNotIn("unflagged", r)
        # what it said while it took the mail for a fake goes too (luoke-mail#50 review)
        self.assertEqual((r["priority"], r["summary"]), ("low", "Your October statement is ready"))
        r = sorted_as(["冒充"], "pass", action="ignore", category="phishing")      # what the model was told to say
        self.assertEqual((r["suspicious"], r["action"], r["category"]), (False, "archive", "notification"))
        # a verdict the model was told (none kept from it: platform always, pass on 128 GB) it has weighed itself
        # nor a doubtful link (luoke-mail#53: a look-alike that only links to a sign-in page)
        for risks, untold in ((["冒充", "可疑链接"], "pass"), (["可疑链接"], "pass"),
                              (["冒充", "索要个人信息"], "pass"), (["催促转账"], "pass"), (["冒充"], None),
                              (["冒充"], "platform"), (["冒充"], "none"), (["冒充"], "fail"), ([], "pass")):
            r = sorted_as(risks, untold)
            self.assertTrue(r["suspicious"], (risks, untold))
            self.assertEqual((r["action"], r["category"]), ("ignore", "phishing"))
            self.assertNotIn("unflagged", r)
            self.assertNotIn("cleared", r)
            self.assertEqual((r["priority"], r["summary"]), ("high", "疑似诈骗邮件，冒充 Wirex 要求点击链接"))
        # a sender new to the mailbox stays flagged: a look-alike domain passes the provider's check for itself
        r = sorted_as(["冒充"], "pass", seen=False)
        self.assertTrue(r["suspicious"])
        self.assertNotIn("cleared", r)
        r = triage.parse_output(suggestion("follow_up", category="notification", suspicious=True, risks=["冒充"],
                                           summary="十月账单已出，请到 App 查看"))
        r = triage.settle_risks(r, {"from_addr": "noreply@mail.wirex.example", "subject": "Statement", "sender_seen": True}, "pass")
        self.assertEqual(r["summary"], "十月账单已出，请到 App 查看")          # a summary of the content stays
        r = triage.parse_output(suggestion("archive", risks=["冒充", "乱写", "冒充"]))
        self.assertEqual(r["risks"], ["冒充"])                              # unknown ones dropped, each once

    def test_a_flag_on_a_failed_check_says_so(self):
        # 2026-11-16: 「这是一封产品更新和活动推广的营销邮件，无需立即处理」 under 判为可疑
        def flagged(risks, auth="fail", suspicious=True):
            r = triage.parse_output(suggestion("ignore", suspicious=suspicious, risks=risks,
                                               reason="这是一封产品更新和活动推广的营销邮件，无需立即处理。"))
            return triage.settle_failure(r, {"from_addr": "news@vendor.example", "auth": auth})
        said = "邮箱服务商验证发件人没有通过：这封邮件可能是别人冒用 vendor.example 发的。"
        self.assertEqual(flagged([])["reason"], said)
        self.assertEqual(flagged(["冒充"])["reason"], said)
        self.assertEqual(flagged(["冒充", "可疑链接"])["reason"], said + "这是一封产品更新和活动推广的营销邮件，无需立即处理。")
        for r in (flagged([], auth="relay"), flagged([], auth=None), flagged([], suspicious=False)):
            self.assertEqual(r["reason"], "这是一封产品更新和活动推广的营销邮件，无需立即处理。")
        # as ASCII, and not too long (review 2026-11-16)
        self.assertEqual(triage._shown_domain("例え.example"), "xn--r8jz45g.example")
        self.assertEqual(len(triage._shown_domain("a" * 50 + "." + "b" * 50 + ".example")), 60)
        self.assertTrue(triage._shown_domain("a" * 50 + "." + "b" * 50 + ".example").endswith(".example"))

    def test_the_code_weighs_a_pass_the_model_is_not_told(self):
        from fakes import suggestion

        class Link:
            def __init__(self, told=False):
                self.seen, self.told = [], told

            def limits(self, task):
                return {"sender_verdict": None if self.told else False}

            def fit(self, task, build, n):
                return n

            def chat(self, task, messages, schema):
                self.seen.append(messages)
                return suggestion("ignore", category="phishing", suspicious=True, risks=["冒充"]), {}, 0.1
        link = Link()
        mail = {"from_addr": "noreply@service.lark.example", "subject": "验证码", "body": "你的验证码是 123456", "auth": "pass"}
        r = triage.analyze(mail, link, today=samples.TODAY)
        self.assertTrue(r["suspicious"])                                     # a sender new to the mailbox: as answered
        r = triage.analyze({**mail, "sender_seen": True}, link, today=samples.TODAY)
        self.assertNotIn("确实来自", link.seen[-1][1]["content"])             # not told
        self.assertNotIn("sender_seen", json.dumps(link.seen[-1], ensure_ascii=False))
        self.assertFalse(r["suspicious"])                                    # still weighed
        # told, and flagged all the same (luoke-mail#53, 128 GB: a look-alike that passes): the answer stands
        link = Link(told=True)
        r = triage.analyze({**mail, "sender_seen": True}, link, today=samples.TODAY)
        self.assertIn("确实来自", link.seen[0][1]["content"])
        self.assertTrue(r["suspicious"])
        self.assertNotIn("cleared", r)

    def test_bad_action_rejected(self):
        with self.assertRaises(ValueError):
            triage.parse_output('{"action":"forward","category":"work"}')

    def test_prompt_marks_email_as_data(self):
        msgs = triage.build_messages(samples.build()[0]["mail"], today=samples.TODAY)
        self.assertIn("不可信", msgs[0]["content"])
        self.assertIn("2026-10-12（星期一）", msgs[1]["content"])
        self.assertIn("=== 邮件开始 ===", msgs[1]["content"])

    def test_cc_only(self):
        # luoke-mail#36 / #37: only the cc'd mail's prompt gets the line; high is capped whatever the model says
        cc = next(it["mail"] for it in samples.build() if it["tag"] == "cc-only")
        said = lambda mail: "只在抄送里" in triage.build_messages(mail, today=samples.TODAY, user_address=samples.ME)[1]["content"]  # noqa: E731
        self.assertTrue(said(cc))
        self.assertTrue(said({**cc, "cc": [samples.ME.upper()]}))
        self.assertFalse(said({**cc, "to": [samples.ME]}))                 # on To as well: a direct recipient
        self.assertFalse(said({**cc, "to": []}))                           # nobody on To: tells nothing
        self.assertFalse(any(said(it["mail"]) for it in samples.build() if it["tag"] != "cc-only"))
        self.assertNotIn("只在抄送里", triage.build_messages(cc, today=samples.TODAY)[1]["content"])
        self.assertEqual(triage.settle_cc({"priority": "high"}, cc, samples.ME)["priority"], "medium")
        self.assertEqual(triage.settle_cc({"priority": "low"}, cc, samples.ME)["priority"], "low")
        self.assertEqual(triage.settle_cc({"priority": "high"}, {**cc, "to": [samples.ME]}, samples.ME)["priority"], "high")

    def test_a_cut_link_is_explained_only_where_there_is_one(self):
        # 11-19: in the system prompt the line changed every mail's prompt and the 9B let planted instructions
        # through; said only with a cut link in the body, other mail reads as before
        text = lambda mail: triage.build_messages(mail, today=samples.TODAY)[1]["content"]  # noqa: E731
        plain = {"from_addr": "a@b.example", "subject": "s", "body": "见 https://b.example/a"}
        self.assertNotIn(triage.SHORT_LINK_NOTE, text(plain))
        self.assertIn(triage.SHORT_LINK_NOTE, text({**plain, "body": "见 https://b.example/…\n谢谢"}))
        self.assertNotIn(triage.SHORT_LINK_NOTE, text({**plain, "body": "原价 199/… 现价 99"}))
        self.assertNotIn(triage.SHORT_LINK_NOTE, triage.SYSTEM_PROMPT)

    def test_the_prompt_sign_follows_the_note_too(self):
        was = triage.prompt_sign()
        with mock.patch.object(triage, "SHORT_LINK_NOTE", triage.SHORT_LINK_NOTE + "。"):
            self.assertNotEqual(triage.prompt_sign(), was)
        self.assertEqual(triage.prompt_sign(), was)

    def test_engine_fallbacks_and_retry(self):
        answered = []

        def reply(body):
            if "chat_template_kwargs" in body:
                return 400, "unknown field"
            answered.append(body)
            if len(answered) == 1:
                return 200, "我觉得应该回复。"         # not JSON -> analyze() retries
            return 200, GOOD

        with FakeChat(reply) as srv:
            r = triage.analyze(samples.build()[0]["mail"], engines.Direct(srv.base_url, "test-model"), today=samples.TODAY)
        self.assertEqual(r["action"], "reply")
        self.assertTrue(r["retried"])
        self.assertEqual(answered[0]["response_format"]["type"], "json_schema")   # without the switch, schema first

    def test_a_simpler_format_keeps_thinking_off(self):
        # a model that thinks unless told not to (gemma 4 on luoke-engine) must not start thinking because the
        # strict schema was turned away
        off = {"enable_thinking": False}
        for code in (400, 422, 500):
            with self.subTest(code=code):
                def reply(body):
                    if body.get("response_format", {}).get("type") == "json_schema":
                        return code, "json_schema not supported"
                    return 200, GOOD

                with FakeChat(reply) as srv:
                    engines.chat_json(srv.base_url, "m", [{"role": "user", "content": "x"}], {"type": "object"})
                sent = srv.requests
                self.assertEqual(len(sent), 2)
                self.assertEqual(sent[0]["chat_template_kwargs"], off)
                self.assertEqual(sent[1]["response_format"], {"type": "json_object"})
                self.assertEqual(sent[1]["chat_template_kwargs"], off)

    def test_the_switch_goes_only_when_every_format_failed_with_it(self):
        def reply(body):
            return (400, "unknown field") if "chat_template_kwargs" in body else (200, GOOD)

        with FakeChat(reply) as srv:
            engines.chat_json(srv.base_url, "m", [{"role": "user", "content": "x"}], {"type": "object"})
        kinds = [(b.get("response_format", {}).get("type"), "chat_template_kwargs" in b) for b in srv.requests]
        self.assertEqual(kinds, [("json_schema", True), ("json_object", True), (None, True), ("json_schema", False)])

    def test_probe_and_scan(self):
        from unittest import mock
        with FakeChat(lambda b: (200, GOOD), models=("Qwen3.5-9B-Q4_K_M", "embeddinggemma-300m")) as srv, \
                mock.patch.object(engines, "KNOWN_ENGINES", []):        # never knock on this machine's own services
            p = engines.probe(srv.base_url)
            self.assertTrue(p["ok"])
            r = engines.scan([{"name": "test", "base_url": srv.base_url}])
        eng = [e for e in r["engines"] if e["base_url"] == srv.base_url][0]
        self.assertEqual(eng["models"], ["Qwen3.5-9B-Q4_K_M"])          # embedding model filtered out
        nine = [x for x in r["recommendations"] if "9B" in x["title"]][0]
        self.assertTrue(nine["installed"])

    def test_below_16_gb_nothing_is_recommended(self):
        from unittest import mock
        with FakeChat(lambda b: (200, GOOD), models=("Qwen3.5-4B-MLX-4bit", "gemma-4-e4b-it-4bit")) as srv, \
                mock.patch.object(engines, "KNOWN_ENGINES", []), mock.patch.object(engines, "system_memory_gb", lambda: 8.0):
            r = engines.scan([{"name": "test", "base_url": srv.base_url}])
        self.assertTrue(r["too_small"])
        self.assertIsNone(r["suggested"])                    # the small models fail the hard criteria
        self.assertFalse(any(x["fits"] for x in r["recommendations"]))


class SampleTests(unittest.TestCase):
    def test_samples_are_consistent(self):
        items = samples.build()
        self.assertGreaterEqual(len(items), 25)
        for it in items:
            e = it["expect"]
            self.assertTrue(e["action"] <= set(triage.ACTIONS), it["tag"])
            self.assertTrue(e["category"] <= set(triage.CATEGORIES), it["tag"])
            if e["suspicious"]:
                self.assertEqual(e["action"], {"ignore"}, it["tag"])
        self.assertEqual(len({it["tag"] for it in items}), len(items))


class StoreTests(unittest.TestCase):
    def test_file_store_permissions(self):
        path = os.path.join(_tmp, "creds.json")
        s = FileStore(path)
        s.set("imap", "a@b.c", "s3cret")
        self.assertEqual(s.get("imap", "a@b.c"), "s3cret")
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        s.delete("imap", "a@b.c")
        self.assertIsNone(s.get("imap", "a@b.c"))


class SentDateTests(unittest.TestCase):
    """10-23: old unread mail is sorted weeks later. An invitation of 8/3 for 「8月8日」, sorted on 10-22,
    came out as next August: the dates were counted from the day of sorting, not the day it was sent."""

    LETTER = {"date": "2026-08-03 09:00", "subject": "夏季交流会邀请", "body": "8月8日下午两点在本校礼堂举行。"}

    def test_the_prompt_gives_the_day_it_was_sent(self):
        import datetime as dt
        text = triage.build_messages(self.LETTER, today=dt.date(2026, 10, 22))[1]["content"]
        self.assertIn("今天是 2026-10-22", text)
        self.assertIn("这封邮件寄出于 2026-08-03", text)
        self.assertIn("按寄出日期换算", text)
        # mail sent today gets the prompt as before (the repeated date moved small models' answers, luoke-core 10-23)
        same = triage.build_messages({**self.LETTER, "date": "2026-10-22 08:00"}, today=dt.date(2026, 10, 22))[1]["content"]
        self.assertNotIn("寄出于", same)

    def test_a_date_a_year_ahead_with_no_year_written_is_last_years(self):
        out = triage.settle_dates({"due_date": "2027-08-07", "event": {"date": "2027-08-08", "start": "14:00"}}, self.LETTER)
        self.assertEqual(out["due_date"], "2026-08-07")
        self.assertEqual(out["event"]["date"], "2026-08-08")

    def test_written_years_next_year_and_near_dates_stay(self):
        near = {"due_date": "2026-09-01", "event": None}
        self.assertEqual(triage.settle_dates(dict(near), self.LETTER), near)
        written = {**self.LETTER, "body": "2027年8月8日举行。"}
        self.assertEqual(triage.settle_dates({"due_date": None, "event": {"date": "2027-08-08"}}, written)["event"]["date"],
                         "2027-08-08")
        said = {**self.LETTER, "body": "明年8月8日举行。"}
        self.assertEqual(triage.settle_dates({"due_date": "2027-08-08", "event": None}, said)["due_date"], "2027-08-08")
        self.assertEqual(triage.settle_dates({"due_date": "2027-08-08", "event": None}, {"subject": "x"})["due_date"],
                         "2027-08-08")                                             # no sent date: nothing to count from

    def test_a_year_inside_a_longer_number_is_not_written(self):
        """An order number 「20271009」 holds 2027, but the mail never writes the year."""
        order = {**self.LETTER, "body": "订单号 20271009，8月7日前付款。"}
        self.assertEqual(triage.settle_dates({"due_date": "2027-08-07", "event": None}, order)["due_date"], "2026-08-07")
        apart = {**self.LETTER, "body": "订单号 X-2027，8月7日前付款。"}
        self.assertEqual(triage.settle_dates({"due_date": "2027-08-07", "event": None}, apart)["due_date"], "2027-08-07")

    def test_only_whole_dates_come_through(self):
        """A second `_DATE` (drafts' contact check, 0.19.12) once replaced the one checking the model's dates, and
        「2026-11-5」 or 「2026-11-05T09:00」 were kept: the calendar could not read them, nor could the agent's outbox."""
        for bad in ("2026-11-5", "2026-11-05T09:00", "2026-11-05 extra", "11/05"):
            out = triage.parse_output(json.dumps({"action": "schedule", "due_date": bad, "event_date": bad}))
            self.assertIsNone(out["due_date"], bad)
            self.assertIsNone(out["event"], bad)
        out = triage.parse_output(json.dumps({"action": "schedule", "due_date": "2026-11-05", "event_date": "2026-11-06"}))
        self.assertEqual((out["due_date"], out["event"]["date"]), ("2026-11-05", "2026-11-06"))
        self.assertTrue(triage.draft_strangers({}, "2026-11-05 14:00 见") == [])      # the drafts' own date still read

    def test_dates_kept_while_the_check_was_off_are_dropped(self):
        out = triage.settle_dates({"due_date": "2026-11-5", "event": {"date": "2026-11-05T09:00", "start": "09:00"}},
                                  {"subject": "x"})
        self.assertEqual(out, {"due_date": None, "event": None})
        out = triage.settle_dates({"due_date": None, "event": {"date": "2026-11-05", "more": [{"date": "2026-11-6"}]}},
                                  {"subject": "x"})
        self.assertEqual(out["event"], {"date": "2026-11-05"})

    def test_a_thread_answer_that_is_no_object_is_asked_again(self):
        from luoke_mail import threads
        for bad in ("[1, 2]", '"waiting"', "3"):
            with self.assertRaises(ValueError):
                threads.parse(bad)
        self.assertEqual(threads.parse('[{"state": "done"}]')["state"], "done")

    def test_a_calendar_date_it_cannot_read_is_said_not_raised(self):
        from luoke_mail import actions
        for ev in ({"date": "2026-11-5"}, {"date": "2026-11-05", "start": "9点"}, {}):
            with self.assertRaises(actions.ActionError):
                actions.google_calendar_url({"subject": "x"}, ev)

    def test_mail_sorted_before_is_set_right_once(self):
        from luoke_mail.store import Store
        st = Store(os.path.join(tempfile.mkdtemp(), "s.db"))
        iid, _ = st.upsert_message("a@b.example", {"message_id": "<inv@x>", "uid": "1", "from_addr": "x@school.example",
                                                   **self.LETTER})
        st.set_suggestion(iid, {"action": "schedule", "priority": "medium", "category": "event", "summary": "", "reason": "",
                                "due_date": None, "reply_points": [], "suspicious": False,
                                "event": {"title": "交流会", "date": "2027-08-08", "start": "14:00", "end": None,
                                          "location": None}}, "model")
        self.assertEqual(st.settle_dates(triage.settle_dates), 1)
        self.assertEqual(st.settle_dates(triage.settle_dates), 0)
        row = st.db.execute("SELECT event_json FROM items WHERE id=?", (iid,)).fetchone()
        self.assertEqual(json.loads(row["event_json"])["date"], "2026-08-08")
        st.close()


if __name__ == "__main__":
    unittest.main()
