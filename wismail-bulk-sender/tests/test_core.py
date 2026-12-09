import datetime as dt
import io
import os
import sqlite3
import tempfile
import unittest
import zipfile
from unittest import mock

import core
import server
from cryptography.fernet import Fernet
from template_xlsx import build_template


SETTINGS = {
    "SMTP_HOST": "smtp.example.test", "SMTP_PORT": "587", "SMTP_USER": "sender@example.test",
    "SMTP_PASSWORD": "test-secret", "SMTP_FROM": "sender@example.test",
    "MIN_INTERVAL_SECONDS": "1", "DAILY_LIMIT": "100", "UTC_OFFSET_HOURS": "8",
}


class CampaignTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp.name, "test.sqlite3")
        core.init_db(self.db_path)

    def tearDown(self):
        self.temp.cleanup()

    def test_page_window_handles_empty_invalid_and_oversized_pages(self):
        self.assertEqual(server.page_window(0, "bad", 50), (1, 1, 0))
        self.assertEqual(server.page_window(101, -2, 50), (1, 3, 0))
        self.assertEqual(server.page_window(101, 999, 50), (3, 3, 100))

    def test_search_treats_sql_wildcards_as_literal_text(self):
        owner = "sender@example.test"
        core.create_draft(self.db_path, "报价 100%", [(1, "a@example.test", "A", "Body")], owner)
        core.create_draft(self.db_path, "报价 1000", [(1, "b@example.test", "A", "Body")], owner)
        with core.connect(self.db_path) as db:
            db.executemany("""INSERT INTO templates(owner_email,name,created_at,updated_at)
                              VALUES (?,?,?,?)""", [(owner, name, "2026-12-01T00:00:00",
                                                      "2026-12-01T00:00:00") for name in ("模板_一", "模板A一")])
            db.executemany("""INSERT INTO contacts(owner_email,email,name,created_at,updated_at)
                              VALUES (?,?,?,?,?)""", [(owner, "c{}@example.test".format(i), name,
                                                         "2026-12-01T00:00:00", "2026-12-01T00:00:00")
                                                        for i, name in enumerate(("客户_一", "客户A一"))])
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            self.assertIn("共 1 条", server.tasks_page(owner, search="%"))
            self.assertIn("符合条件 1 个", server.templates_page(owner, search="_"))
            self.assertIn("符合条件 1 人", server.contacts_page(owner, search="_"))
        finally:
            server.DB_PATH = old_path

    def test_template_roundtrip_with_chinese_and_multiline_body(self):
        original = build_template()
        source = zipfile.ZipFile(io.BytesIO(original))
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as target:
            for item in source.infolist():
                data = source.read(item.filename)
                if item.filename == "xl/worksheets/sheet1.xml":
                    data = data.replace(b"</sheetData>", '''<row r="2"><c r="A2" t="inlineStr"><is><t>buyer@example.com</t></is></c><c r="B2" t="inlineStr"><is><t>产品报价</t></is></c><c r="C2" t="inlineStr"><is><t>您好，\n请查收报价。</t></is></c></row></sheetData>'''.encode("utf-8"))
                target.writestr(item, data)
        rows = core.parse_upload("mail.xlsx", output.getvalue())
        self.assertEqual(rows, [(2, "buyer@example.com", "产品报价", "您好，\n请查收报价。")])

    def test_rejects_duplicates_and_unfilled_placeholders(self):
        data = "收件邮箱,邮件主题,邮件正文\nbuyer@example.com,报价,您好\nbuyer@example.com,报价,您好\nother@example.com,询盘,您好{{客户名}}\n".encode("utf-8")
        with self.assertRaises(ValueError) as error:
            core.parse_upload("mail.csv", data)
        self.assertIn("第 3 行", str(error.exception))
        self.assertIn("第 4 行", str(error.exception))

    def test_schedules_submits_once_and_completes(self):
        batch_id = core.create_draft(self.db_path, "报价跟进", [(2, "buyer@example.com", "报价", "您好")])
        local = (core.utcnow() + dt.timedelta(hours=8, minutes=2)).strftime("%Y-%m-%dT%H:%M")
        core.schedule_batch(self.db_path, batch_id, local, 60)
        with core.connect(self.db_path) as db:
            db.execute("UPDATE messages SET next_attempt_at=? WHERE batch_id=?", (core.iso(core.utcnow() - dt.timedelta(seconds=5)), batch_id))
        with mock.patch.object(core, "_smtp_submit", return_value="<test@example.test>") as submit:
            self.assertTrue(core.dispatch_one(self.db_path, SETTINGS))
            self.assertFalse(core.dispatch_one(self.db_path, SETTINGS))
            submit.assert_called_once()
        with core.connect(self.db_path) as db:
            row = db.execute("SELECT status,submitted_at,message_id FROM messages WHERE batch_id=?", (batch_id,)).fetchone()
            self.assertEqual(row["status"], "submitted")
            self.assertTrue(row["submitted_at"])
            self.assertEqual(row["message_id"], "<test@example.test>")
        # A later scheduler pass closes the batch without sending again.
        with mock.patch.object(core, "_smtp_submit") as submit:
            core.dispatch_one(self.db_path, SETTINGS)
            submit.assert_not_called()
        with core.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT state FROM batches WHERE id=?", (batch_id,)).fetchone()["state"], "completed")

    def test_schedule_accepts_twenty_seconds_and_rejects_shorter_interval(self):
        batch_id = core.create_draft(self.db_path, "快速发送", [
            (1, "one@example.test", "主题", "正文"),
            (2, "two@example.test", "主题", "正文"),
        ])
        with self.assertRaisesRegex(ValueError, "20 秒"):
            core.schedule_batch(self.db_path, batch_id, "now", 19)
        core.schedule_batch(self.db_path, batch_id, "now", 20)
        with core.connect(self.db_path) as db:
            rows = db.execute("SELECT scheduled_at FROM messages WHERE batch_id=? ORDER BY row_number", (batch_id,)).fetchall()
        self.assertEqual((core.parse_iso(rows[1][0]) - core.parse_iso(rows[0][0])).total_seconds(), 20)

    def test_batch_hourly_limit_allows_other_batches_and_resets_after_hour(self):
        first = core.create_draft(self.db_path, "慢速批次", [
            (1, "one@example.test", "主题", "正文"),
            (2, "two@example.test", "主题", "正文")])
        second = core.create_draft(self.db_path, "另一个批次", [(1, "three@example.test", "主题", "正文")])
        core.schedule_batch(self.db_path, first, "now", 60, hourly_limit=1)
        core.schedule_batch(self.db_path, second, "now", 60)
        now = core.utcnow()
        with core.connect(self.db_path) as db:
            db.execute("UPDATE messages SET next_attempt_at=?", (core.iso(now - dt.timedelta(seconds=5)),))
        settings = dict(SETTINGS, HOURLY_LIMIT="20")
        with mock.patch.object(core, "utcnow", return_value=now) as clock, \
                mock.patch.object(core, "_smtp_submit", side_effect=[
                    "<test-1@example.test>", "<test-2@example.test>", "<test-3@example.test>"]) as submit:
            self.assertTrue(core.dispatch_one(self.db_path, settings))
            clock.return_value = now + dt.timedelta(seconds=2)
            self.assertTrue(core.dispatch_one(self.db_path, settings))
            self.assertFalse(core.dispatch_one(self.db_path, settings))
            clock.return_value = now + dt.timedelta(minutes=61)
            self.assertTrue(core.dispatch_one(self.db_path, settings))
            self.assertEqual(submit.call_count, 3)
        with core.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT hourly_limit FROM batches WHERE id=?", (first,)).fetchone()[0], 1)
            self.assertIsNone(db.execute("SELECT hourly_limit FROM batches WHERE id=?", (second,)).fetchone()[0])
            self.assertEqual([row[0] for row in db.execute(
                "SELECT recipient_email FROM messages WHERE submitted_at IS NOT NULL ORDER BY submitted_at,id")],
                ["one@example.test", "three@example.test", "two@example.test"])
        third = core.create_draft(self.db_path, "无效上限", [(1, "four@example.test", "主题", "正文")])
        with self.assertRaisesRegex(ValueError, "1 至 1000"):
            core.schedule_batch(self.db_path, third, "now", 60, hourly_limit=0)

    def test_capped_backlog_does_not_hide_later_batch(self):
        backlog = core.create_draft(self.db_path, "积压批次", [
            (number, "buyer{}@example.test".format(number), "主题", "正文")
            for number in range(102)])
        later = core.create_draft(self.db_path, "其他批次", [(1, "later@example.test", "主题", "正文")])
        core.schedule_batch(self.db_path, backlog, "now", 60, hourly_limit=1)
        core.schedule_batch(self.db_path, later, "now", 60)
        now = core.utcnow()
        with core.connect(self.db_path) as db:
            db.execute("UPDATE messages SET next_attempt_at=?", (core.iso(now - dt.timedelta(seconds=5)),))
        settings = dict(SETTINGS, HOURLY_LIMIT="20")
        with mock.patch.object(core, "utcnow", return_value=now) as clock, \
                mock.patch.object(core, "_smtp_submit", side_effect=[
                    "<backlog@example.test>", "<later@example.test>"]):
            self.assertTrue(core.dispatch_one(self.db_path, settings))
            clock.return_value = now + dt.timedelta(seconds=2)
            self.assertTrue(core.dispatch_one(self.db_path, settings))
        with core.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT status FROM messages WHERE batch_id=?", (later,)).fetchone()[0],
                             "submitted")

    def test_dispatch_keeps_selected_message_content_and_tracking_settings(self):
        batch = core.create_draft(self.db_path, "正文检查", [
            (1, "buyer@example.test", "主题", "纯文本正文", "<p>HTML 正文</p>")])
        core.schedule_batch(self.db_path, batch, "now", 60, track_open=True, track_click=True,
                            reply_to="reply@example.test", sender_email="sender@example.test")
        with mock.patch.object(core, "_smtp_submit", return_value="<complete@example.test>") as submit:
            self.assertTrue(core.dispatch_one(self.db_path, SETTINGS))
        selected = submit.call_args.args[0]
        self.assertEqual(selected["body"], "纯文本正文")
        self.assertEqual(selected["body_html"], "<p>HTML 正文</p>")
        self.assertEqual(selected["reply_to"], "reply@example.test")
        self.assertEqual((selected["track_open"], selected["track_click"]), (1, 1))

    def test_account_hourly_limit_still_applies_to_batch(self):
        batch = core.create_draft(self.db_path, "账号上限", [
            (1, "one@example.test", "主题", "正文"),
            (2, "two@example.test", "主题", "正文")])
        core.schedule_batch(self.db_path, batch, "now", 60, hourly_limit=2)
        now = core.utcnow()
        with core.connect(self.db_path) as db:
            db.execute("UPDATE messages SET next_attempt_at=?", (core.iso(now - dt.timedelta(seconds=5)),))
        with mock.patch.object(core, "utcnow", return_value=now) as clock, \
                mock.patch.object(core, "_smtp_submit", return_value="<one@example.test>") as submit:
            self.assertTrue(core.dispatch_one(self.db_path, dict(SETTINGS, HOURLY_LIMIT="1")))
            clock.return_value = now + dt.timedelta(seconds=2)
            self.assertFalse(core.dispatch_one(self.db_path, dict(SETTINGS, HOURLY_LIMIT="1")))
            submit.assert_called_once()

    def test_restart_leaves_uncertain_send_for_manual_review(self):
        batch_id = core.create_draft(self.db_path, "重启检查", [(2, "buyer@example.com", "主题", "正文")])
        with core.connect(self.db_path) as db:
            db.execute("UPDATE messages SET status='sending' WHERE batch_id=?", (batch_id,))
        core.init_db(self.db_path)
        with core.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT status FROM messages WHERE batch_id=?", (batch_id,)).fetchone()["status"], "needs_review")

    def test_dashboard_escapes_uploaded_content(self):
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            core.create_draft(self.db_path, '<script>alert(1)</script>', [(2, "buyer@example.com", "报价", "正文")])
            page = server.dashboard()
            self.assertNotIn("<script>alert(1)</script>", page)
            self.assertIn("&lt;script&gt;", page)
        finally:
            server.DB_PATH = old_path

    def test_batch_source_survives_copy_and_legacy_migration(self):
        owner = "owner@example.test"
        upload = core.create_draft(self.db_path, "文件任务", [(2, "file@example.test", "A", "Body")], owner)
        template = core.create_draft(self.db_path, "模板任务", [(1, "template@example.test", "B", "Body")],
                                     owner, source_kind="template")
        copied = core.copy_batch(self.db_path, owner, template, "模板副本")
        with core.connect(self.db_path) as db:
            self.assertEqual([row[0] for row in db.execute(
                "SELECT source_kind FROM batches WHERE id IN (?,?,?) ORDER BY id", (upload, template, copied))],
                ["upload", "template", "template"])
            db.execute("UPDATE messages SET template_id=9 WHERE batch_id=?", (template,))
            db.execute("ALTER TABLE batches DROP COLUMN source_kind")
        core.init_db(self.db_path)
        with core.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT source_kind FROM batches WHERE id=?", (upload,)).fetchone()[0],
                             "upload")
            self.assertEqual(db.execute("SELECT source_kind FROM batches WHERE id=?", (template,)).fetchone()[0],
                             "template")

    def test_task_list_filters_sources_and_escapes_names(self):
        owner = "owner@example.test"
        core.create_draft(self.db_path, "文件任务", [(1, "file@example.test", "A", "Body")], owner)
        template_id = core.create_draft(self.db_path, "<模板任务>",
                                        [(1, "template@example.test", "B", "Body")],
                                        owner, source_kind="template")
        with core.connect(self.db_path) as db:
            db.execute("UPDATE batches SET state='active' WHERE id=?", (template_id,))
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            markup = server.tasks_page(owner, source="template")
            self.assertIn("&lt;模板任务&gt;", markup)
            self.assertNotIn("文件任务", markup)
            self.assertIn('aria-current="page"', markup)
            self.assertIn("模板群发", markup)
            self.assertIn('action="/batches/{}/pause"'.format(template_id), markup)
            self.assertIn('aria-label="暂停任务：&lt;模板任务&gt;"', markup)
        finally:
            server.DB_PATH = old_path

    def test_workspace_domain_and_contact_pages_render_without_sending(self):
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            with mock.patch.object(server, "domain_health", return_value=(
                    "example.test", [("MX", "检测到", "mail.example.test"),
                                     ("DKIM", "未检测到", "—")])):
                domain_markup = server.domains_page("sender@example.test")
            self.assertIn("发送域名管理", domain_markup)
            self.assertIn("mail.example.test", domain_markup)
            self.assertIn('class="domain-state unresolved"', domain_markup)
            contacts_markup = server.contacts_page("sender@example.test")
            self.assertIn('href="#contact-categories"', contacts_markup)
            self.assertIn('id="contact-list"', contacts_markup)
            self.assertIn('id="contact-import"', contacts_markup)
            account_markup = server.account_page("sender@example.test")
            self.assertIn('href="/domains"', account_markup)
            self.assertIn('id="account-aliases"', account_markup)
            self.assertIn("尚无代发地址", account_markup)
        finally:
            server.DB_PATH = old_path

    def test_domain_selection_only_accepts_verified_sender_domains(self):
        owner = "sender@example.test"
        with core.connect(self.db_path) as db:
            db.execute("""INSERT INTO sender_aliases(owner_email,alias_email,verified_at)
                          VALUES (?,?,?)""", (owner, "team@other.test", "2026-12-01T00:00:00"))
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            with mock.patch.object(server, "domain_health", return_value=("other.test", [])) as check:
                markup = server.domains_page(owner, "other.test")
                check.assert_called_once_with("team@other.test", server.SETTINGS)
            self.assertIn('href="/domains?domain=other.test"', markup)
            with mock.patch.object(server, "domain_health", return_value=("example.test", [])) as check:
                server.domains_page(owner, "untrusted.test")
                check.assert_called_once_with(owner, server.SETTINGS)
        finally:
            server.DB_PATH = old_path

    def test_contact_pagination_preserves_filters_and_recycle_view(self):
        owner = "sender@example.test"
        with core.connect(self.db_path) as db:
            db.executemany("""INSERT INTO contacts(owner_email,email,created_at,updated_at)
                              VALUES (?,?,?,?)""", [(owner, "buyer{}@example.test".format(i),
                                                      "2026-12-01T00:00:00", "2026-12-01T00:00:00")
                                                     for i in range(201)])
            db.execute("""INSERT INTO contacts(owner_email,email,deleted_at,created_at,updated_at)
                          VALUES (?,?,?,?,?)""", (owner, "old@example.test", "2026-12-02T00:00:00",
                                                   "2026-12-01T00:00:00", "2026-12-02T00:00:00"))
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            markup = server.contacts_page(owner, search="buyer", status="subscribed", page_number=2)
            self.assertIn("符合条件 201 人 · 第 2/2 页", markup)
            self.assertEqual(markup.count('action="/contacts/status"'), 1)
            self.assertIn("q=buyer&amp;status=subscribed", markup)
            recycle = server.contacts_page(owner, recycle=True)
            self.assertIn('name="recycle" value="1"', recycle)
            self.assertIn("old@example.test", recycle)
            self.assertNotIn("buyer0@example.test", recycle)
        finally:
            server.DB_PATH = old_path

    def test_template_list_search_and_pagination_are_owner_scoped(self):
        owner = "sender@example.test"
        with core.connect(self.db_path) as db:
            db.executemany("""INSERT INTO templates(owner_email,name,created_at,updated_at)
                              VALUES (?,?,?,?)""", [(owner, "产品模板 {}".format(i),
                                                      "2026-12-01T00:00:00", "2026-12-01T00:00:00")
                                                     for i in range(51)])
            db.execute("""INSERT INTO templates(owner_email,name,created_at,updated_at)
                          VALUES (?,?,?,?)""", ("other@example.test", "产品模板 不可见",
                                                   "2026-12-01T00:00:00", "2026-12-01T00:00:00"))
            db.execute("""INSERT INTO template_versions(template_id,version,subject,body_text,created_at)
                          VALUES (1,1,'主题','正文','2026-12-01T00:00:00')""")
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            markup = server.templates_page(owner, selected_id=1, selected_version=1,
                                           search="产品模板", page_number=2)
            self.assertIn("符合条件 51 个 · 第 2/2 页", markup)
            self.assertIn("产品模板 0", markup)
            self.assertNotIn("产品模板 不可见", markup)
            self.assertIn("q=%E4%BA%A7%E5%93%81%E6%A8%A1%E6%9D%BF&amp;page=1&amp;id=1&amp;version=1", markup)
        finally:
            server.DB_PATH = old_path

    def test_task_list_progress_uses_processed_message_states(self):
        owner = "sender@example.test"
        batch_id = core.create_draft(self.db_path, "进度任务", [
            (1, "first@example.test", "A", "Body"),
            (2, "second@example.test", "B", "Body")], owner)
        with core.connect(self.db_path) as db:
            db.execute("UPDATE messages SET status='submitted',submitted_at='2026-12-01T00:00:00' WHERE batch_id=? AND row_number=1", (batch_id,))
            db.execute("UPDATE messages SET status='suppressed' WHERE batch_id=? AND row_number=2", (batch_id,))
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            markup = server.tasks_page(owner)
            self.assertIn("2/2 · 100%", markup)
            self.assertIn('progress value="2" max="2"', markup)
            self.assertIn("已提交", markup)
        finally:
            server.DB_PATH = old_path

    def test_report_and_automation_sections_have_navigation(self):
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            report_markup = server.reports_page("sender@example.test", "2026-12-01", "2026-12-03")
            automation_markup = server.automations_page("sender@example.test")
            self.assertIn('href="#report-failures"', report_markup)
            self.assertIn('id="report-days"', report_markup)
            self.assertIn('href="#scheduled-rules"', automation_markup)
            self.assertIn('id="behavior-rules"', automation_markup)
        finally:
            server.DB_PATH = old_path

    def test_report_trend_includes_days_without_submissions(self):
        owner = "sender@example.test"
        batch_id = core.create_draft(self.db_path, "趋势任务", [
            (1, "first@example.test", "A", "Body"),
            (2, "second@example.test", "B", "Body")], owner)
        with core.connect(self.db_path) as db:
            for row_number, day in ((1, "01"), (2, "03")):
                db.execute("""UPDATE messages SET status='submitted',submitted_at=?
                              WHERE batch_id=? AND row_number=?""",
                           ("2026-12-{}T01:00:00".format(day), batch_id, row_number))
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            markup = server.reports_page(owner, "2026-12-01", "2026-12-03")
            self.assertIn("2026-12-02，SMTP 已接受 0 封", markup)
            self.assertIn("2026-12-03，SMTP 已接受 1 封", markup)
            self.assertIn('aria-label="快速选择统计日期"', markup)
        finally:
            server.DB_PATH = old_path

    def test_report_trend_groups_across_month_and_year_boundaries(self):
        first, last = dt.date(2025, 12, 30), dt.date(2026, 1, 6)
        counts = {"2025-12-31": 2, "2026-01-01": 3, "2026-01-06": 4}
        self.assertEqual(server.report_trend_buckets(first, last, counts, "week"),
                         [("2025-12-29", 5), ("2026-01-05", 4)])
        self.assertEqual(server.report_trend_buckets(first, last, counts, "month"),
                         [("2025-12", 2), ("2026-01", 7)])
        self.assertIn(("2026-01-02", 0), server.report_trend_buckets(first, last, counts, "day"))
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            markup = server.reports_page("sender@example.test", first.isoformat(), last.isoformat(), "week")
            self.assertIn("每周提交趋势", markup)
            self.assertIn('href="#report-trend"', markup)
            self.assertIn('id="report-trend"', markup)
            self.assertIn('href="/reports?start=2025-12-30&amp;end=2026-01-06&amp;interval=week" aria-current="page"', markup)
            self.assertIn('name="interval" value="week"', markup)
        finally:
            server.DB_PATH = old_path

    def test_automation_filter_and_missing_template_label(self):
        owner = "sender@example.test"
        with core.connect(self.db_path) as db:
            db.executemany("""INSERT INTO automation_rules(owner_email,event_kind,category_name,
                              followup_template_id,enabled,created_at) VALUES (?,?,?,?,?,?)""", [
                (owner, "open", "启用分类", 999, 1, "2026-12-01T00:00:00"),
                (owner, "click", "暂停分类", None, 0, "2026-12-01T00:00:00")])
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            markup = server.automations_page(owner, state="enabled")
            self.assertIn("规则总数", markup)
            self.assertIn("启用分类", markup)
            self.assertNotIn("暂停分类", markup)
            self.assertIn("模板已不存在", markup)
            self.assertIn('href="/automations?state=enabled" aria-current="page"', markup)
        finally:
            server.DB_PATH = old_path

    def test_notification_unread_filter_keeps_read_state(self):
        events = [dict(id=1, observed_at="2026-12-01T00:00:00", kind="failed", batch_id=1,
                       batch_name="未读任务", recipient_email="first@example.test", read_at=None),
                  dict(id=2, observed_at="2026-12-02T00:00:00", kind="bounce", batch_id=2,
                       batch_name="已读任务", recipient_email="second@example.test",
                       read_at="2026-12-03T00:00:00")]
        with mock.patch.object(server, "notification_preferences", return_value=(True, True)), \
             mock.patch.object(server, "list_notifications", return_value=events):
            markup = server.notifications_page("sender@example.test", unread=True)
        self.assertIn("有 1 条未读提醒", markup)
        self.assertIn("未读任务", markup)
        self.assertNotIn("已读任务", markup)
        self.assertIn('href="/notifications?unread=1" aria-current="page"', markup)

    def test_audit_search_paginates_with_account_scope(self):
        owner = "sender@example.test"
        with core.connect(self.db_path) as db:
            db.executemany("""INSERT INTO audit_events(owner_email,action,target_id,created_at)
                              VALUES (?,?,?,?)""", [
                (owner, "/templates/save", None, "2026-12-01T00:00:00") for _ in range(101)] + [
                (owner, "/contacts/add", None, "2026-12-01T00:00:00"),
                (owner, "custom%action", None, "2026-12-01T00:00:00"),
                ("other@example.test", "/templates/save", None, "2026-12-01T00:00:00")])
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            markup = server.audit_page(owner, search="模板", page_number=2)
            self.assertIn("符合条件 101 条 · 第 2/2 页", markup)
            self.assertEqual(markup.count("保存模板</td>"), 1)
            self.assertNotIn("添加联系人</td>", markup)
            self.assertIn('href="/audit?q=%E6%A8%A1%E6%9D%BF&amp;page=1"', markup)
            self.assertIn("第 2/2 页", server.audit_page(owner, search="模板", page_number=999))
            self.assertIn("符合条件 1 条", server.audit_page(owner, search="%"))
            self.assertEqual(server.AUDIT_LABELS["team_disable"], "停用子账户")
        finally:
            server.DB_PATH = old_path

    def test_task_pagination_keeps_filters_and_bounds_page(self):
        owner = "owner@example.test"
        with core.connect(self.db_path) as db:
            db.executemany("""INSERT INTO batches(owner_email,name,state,created_at,source_kind)
                              VALUES (?,'分页面任务','draft','2026-12-01T00:00:00','upload')""",
                           [(owner,)] * 101)
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            markup = server.tasks_page(owner, source="upload", search="分页面", page_number=2)
            self.assertIn("共 101 条 · 第 2/2 页", markup)
            self.assertIn("source=upload&amp;state=&amp;q=%E5%88%86%E9%A1%B5%E9%9D%A2&amp;page=1", markup)
            self.assertEqual(markup.count('class="task-row-actions"'), 1)
            bounded = server.tasks_page(owner, page_number=999)
            self.assertIn("第 2/2 页", bounded)
        finally:
            server.DB_PATH = old_path

    def test_suppression_blocks_import_and_pending_mail(self):
        core.add_suppression(self.db_path, "blocked@example.com")
        with self.assertRaises(ValueError):
            core.create_draft(self.db_path, "不可导入", [(2, "blocked@example.com", "主题", "正文")])
        batch_id = core.create_draft(self.db_path, "等待发送", [(2, "buyer@example.com", "主题", "正文")])
        local = (core.utcnow() + dt.timedelta(hours=8, minutes=2)).strftime("%Y-%m-%dT%H:%M")
        core.schedule_batch(self.db_path, batch_id, local, 60)
        core.add_suppression(self.db_path, "BUYER@example.com")
        with mock.patch.object(core, "_smtp_submit") as submit:
            self.assertFalse(core.dispatch_one(self.db_path, SETTINGS))
            submit.assert_not_called()
        with core.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT status FROM messages WHERE batch_id=?", (batch_id,)).fetchone()["status"], "suppressed")

    def test_suppression_list_paginates_filtered_addresses(self):
        owner = "sender@example.test"
        with core.connect(self.db_path) as db:
            db.executemany("""INSERT INTO suppressions(owner_email,recipient_email,reason,created_at)
                              VALUES (?,?,?,?)""", [
                (owner, "blocked{:03d}@example.test".format(i), "手动添加", "2026-12-01T00:00:00")
                for i in range(201)] + [
                ("another@example.test", "blocked-other@example.test", "手动添加", "2026-12-01T00:00:00")])
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            markup = server.suppressions_page(owner, search="blocked", page_number=2)
            self.assertIn("符合条件 201 个 · 第 2/2 页", markup)
            self.assertIn("blocked200@example.test", markup)
            self.assertNotIn("blocked000@example.test", markup)
            self.assertNotIn("blocked-other@example.test", markup)
            self.assertIn('href="/suppressions?q=blocked&amp;page=1"', markup)
            self.assertIn("第 2/2 页", server.suppressions_page(owner, page_number=999))
        finally:
            server.DB_PATH = old_path

    def test_export_values_cannot_become_spreadsheet_formulas(self):
        self.assertEqual(server.csv_safe("=HYPERLINK(\"bad\")"), "'=HYPERLINK(\"bad\")")
        self.assertEqual(server.csv_safe("报价"), "报价")

    def test_imap_reply_is_correlated_by_message_id(self):
        batch_id = core.create_draft(self.db_path, "回复识别", [(2, "buyer@example.com", "报价", "正文")])
        with core.connect(self.db_path) as db:
            db.execute("UPDATE messages SET status='submitted',submitted_at=?,message_id=? WHERE batch_id=?",
                       (core.iso(core.utcnow()), "<sent-123@example.com>", batch_id))

        class FakeImap:
            def login(self, *_):
                return "OK", []

            def select(self, *_args, **_kwargs):
                return "OK", []

            def uid(self, command, *_args):
                if command == "SEARCH":
                    return "OK", [b"15"]
                raw = ("From: buyer@example.com\r\nTo: sender@example.com\r\n"
                       "Subject: Re: 报价\r\nIn-Reply-To: <sent-123@example.com>\r\n\r\n谢谢").encode("utf-8")
                return "OK", [(b"15 (RFC822)", raw)]

            def logout(self):
                return "BYE", []

        imap_settings = {"IMAP_HOST": "imap.example.com", "IMAP_USER": "sender@example.com", "IMAP_PASSWORD": "test"}
        with mock.patch.object(core.imaplib, "IMAP4_SSL", return_value=FakeImap()):
            self.assertEqual(core.poll_imap(self.db_path, imap_settings), 1)
            with core.connect(self.db_path) as db:
                db.execute("DELETE FROM imap_state")
            self.assertEqual(core.poll_imap(self.db_path, imap_settings), 1)
        with core.connect(self.db_path) as db:
            self.assertTrue(db.execute("SELECT replied_at FROM messages WHERE batch_id=?", (batch_id,)).fetchone()["replied_at"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM delivery_events WHERE kind='reply'").fetchone()[0], 1)

    def test_imap_permanent_bounce_blocks_only_confirmed_recipient(self):
        owner = "sender@example.com"
        core.save_contact(self.db_path, owner, {"email": "buyer@example.com"})
        sent = core.create_draft(self.db_path, "已发", [(1, "buyer@example.com", "主题", "正文")], owner)
        queued = core.create_draft(self.db_path, "待发", [(1, "buyer@example.com", "主题", "正文")], owner)
        other = core.create_draft(self.db_path, "其他账号", [(1, "buyer@example.com", "主题", "正文")], "other@example.com")
        core.schedule_batch(self.db_path, queued, "now", 60)
        core.schedule_batch(self.db_path, other, "now", 60)
        with core.connect(self.db_path) as db:
            db.execute("UPDATE messages SET status='submitted',submitted_at=?,message_id=? WHERE batch_id=?",
                       (core.iso(core.utcnow()), "<sent-bounce@example.com>", sent))

        class FakeImap:
            def login(self, *_):
                return "OK", []

            def select(self, *_args, **_kwargs):
                return "OK", []

            def uid(self, command, *_args):
                if command == "SEARCH":
                    return "OK", [b"21"]
                raw = ("From: mailer-daemon@example.com\r\n"
                       "References: <sent-bounce@example.com>\r\n"
                       "Content-Type: multipart/report; report-type=delivery-status; boundary=x\r\n\r\n"
                       "--x\r\nContent-Type: text/plain\r\n\r\nFailed\r\n"
                       "--x\r\nContent-Type: message/delivery-status\r\n\r\n"
                       "Final-Recipient: rfc822; buyer@example.com\r\nAction: failed\r\n"
                       "Status: 5.1.1\r\n\r\n--x--\r\n").encode()
                return "OK", [(b"21 (RFC822)", raw)]

            def logout(self):
                return "BYE", []

        settings = {"IMAP_HOST": "imap.example.com", "IMAP_USER": owner, "IMAP_PASSWORD": "test"}
        with mock.patch.object(core.imaplib, "IMAP4_SSL", return_value=FakeImap()):
            self.assertEqual(core.poll_imap(self.db_path, settings, owner), 1)
            with core.connect(self.db_path) as db:
                db.execute("DELETE FROM imap_state")
            self.assertEqual(core.poll_imap(self.db_path, settings, owner), 1)
        with core.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT status FROM contacts WHERE owner_email=?", (owner,)).fetchone()[0], "invalid")
            self.assertEqual(db.execute("SELECT status FROM messages WHERE batch_id=?", (queued,)).fetchone()[0], "suppressed")
            self.assertEqual(db.execute("SELECT status FROM messages WHERE batch_id=?", (other,)).fetchone()[0], "queued")
            self.assertEqual(db.execute("SELECT count(*) FROM suppressions WHERE owner_email=?", (owner,)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_events WHERE kind='bounce'").fetchone()[0], 1)

    def test_imap_temporary_or_weakly_matched_bounce_does_not_block(self):
        def feedback(status, references=""):
            raw = ("From: mailer-daemon@example.com\r\n" + references +
                   "Content-Type: multipart/report; boundary=x\r\n\r\n"
                   "--x\r\nContent-Type: message/delivery-status\r\n\r\n"
                   "Final-Recipient: rfc822; buyer@example.com\r\nAction: failed\r\n"
                   "Status: " + status + "\r\n\r\n--x--\r\n")
            return raw.encode()

        owner = "sender@example.com"
        core.save_contact(self.db_path, owner, {"email": "buyer@example.com"})
        sent = core.create_draft(self.db_path, "已发", [(1, "buyer@example.com", "主题", "正文")], owner)
        with core.connect(self.db_path) as db:
            db.execute("UPDATE messages SET status='submitted',submitted_at=?,message_id=? WHERE batch_id=?",
                       (core.iso(core.utcnow()), "<sent-weak@example.com>", sent))

        class FakeImap:
            def login(self, *_): return "OK", []
            def select(self, *_args, **_kwargs): return "OK", []
            def uid(self, command, *_args):
                if command == "SEARCH": return "OK", [b"31 32"]
                uid = _args[0]
                raw = (feedback("4.2.2", "References: <sent-weak@example.com>\r\n") if uid == "31"
                       else feedback("5.1.1"))
                return "OK", [(b"RFC822", raw)]
            def logout(self): return "BYE", []

        settings = {"IMAP_HOST": "imap.example.com", "IMAP_USER": owner, "IMAP_PASSWORD": "test"}
        with mock.patch.object(core.imaplib, "IMAP4_SSL", return_value=FakeImap()):
            self.assertEqual(core.poll_imap(self.db_path, settings, owner), 2)
        with core.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT status FROM contacts WHERE owner_email=?", (owner,)).fetchone()[0], "subscribed")
            self.assertEqual(db.execute("SELECT count(*) FROM suppressions").fetchone()[0], 0)

    def test_smtp_submission_uses_tls_and_one_recipient(self):
        class FakeSmtp:
            def __init__(self):
                self.tls = False
                self.login_args = None
                self.to_addrs = None

            def ehlo(self):
                return 250, b"hello"

            def starttls(self, **_kwargs):
                self.tls = True

            def login(self, *args):
                self.login_args = args

            def send_message(self, message, from_addr, to_addrs):
                self.to_addrs = to_addrs
                self.asserted_message = message
                return {}

            def quit(self):
                return 221, b"bye"

        fake = FakeSmtp()
        row = {"recipient_email": "buyer@example.com", "subject": "报价", "body": "完整正文"}
        with mock.patch.object(core.smtplib, "SMTP", return_value=fake):
            message_id = core._smtp_submit(row, SETTINGS)
        self.assertTrue(fake.tls)
        self.assertEqual(fake.login_args, ("sender@example.test", "test-secret"))
        self.assertEqual(fake.to_addrs, ["buyer@example.com"])
        self.assertEqual(fake.asserted_message["Message-ID"], message_id)

    def test_per_mailbox_credentials_are_encrypted_and_isolated(self):
        key = Fernet.generate_key().decode("ascii")
        core.save_mailbox_auth(self.db_path, "alice@example.com", "alice-secret", "imap-secret", key)
        with core.connect(self.db_path) as db:
            ciphertext = db.execute("SELECT smtp_password_enc FROM mailbox_auth WHERE owner_email='alice@example.com'").fetchone()[0]
            self.assertNotIn("alice-secret", ciphertext)
        settings = dict(SETTINGS, CREDENTIAL_KEY=key)
        account = core.mailbox_settings(self.db_path, "alice@example.com", settings)
        self.assertEqual(account["SMTP_USER"], "alice@example.com")
        self.assertEqual(account["SMTP_FROM"], "alice@example.com")
        self.assertEqual(account["SMTP_PASSWORD"], "alice-secret")
        self.assertIsNone(core.mailbox_settings(self.db_path, "bob@example.com", settings))

        alice_batch = core.create_draft(self.db_path, "Alice", [(2, "buyer@example.com", "A", "A")], "alice@example.com")
        old_path = server.DB_PATH
        server.DB_PATH = self.db_path
        try:
            self.assertIsNone(server.batch_page(alice_batch, user="bob@example.com"))
            self.assertIsNotNone(server.batch_page(alice_batch, user="alice@example.com"))
        finally:
            server.DB_PATH = old_path
        core.revoke_mailbox_auth(self.db_path, "alice@example.com")
        self.assertIsNone(core.mailbox_settings(self.db_path, "alice@example.com", settings))

    def test_existing_v1_database_is_migrated(self):
        old_path = os.path.join(self.temp.name, "old.sqlite3")
        with sqlite3.connect(old_path, factory=core.ClosingConnection) as db:
            db.execute("CREATE TABLE batches (id INTEGER PRIMARY KEY,name TEXT NOT NULL,state TEXT NOT NULL,created_at TEXT NOT NULL,start_at TEXT,interval_seconds INTEGER)")
            db.execute("INSERT INTO batches(id,name,state,created_at) VALUES (1,'旧批次','draft','2026-11-10T00:00:00+00:00')")
            db.execute("CREATE TABLE suppressions (recipient_email TEXT PRIMARY KEY,reason TEXT NOT NULL,created_at TEXT NOT NULL)")
            db.execute("INSERT INTO suppressions VALUES ('blocked@example.com','旧名单','2026-11-10T00:00:00+00:00')")
        core.init_db(old_path)
        with core.connect(old_path) as db:
            self.assertEqual(db.execute("SELECT owner_email FROM batches WHERE id=1").fetchone()[0], "__legacy_admin__")
            self.assertEqual(db.execute("SELECT reply_to FROM batches WHERE id=1").fetchone()[0], "")
            self.assertEqual(db.execute("SELECT ab_mode FROM batches WHERE id=1").fetchone()[0], 0)
            self.assertIsNone(db.execute("SELECT hourly_limit FROM batches WHERE id=1").fetchone()[0])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM automation_rules").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM automation_runs").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT owner_email FROM suppressions").fetchone()[0], "*")

    def test_reply_address_is_same_domain_and_used_in_submitted_message(self):
        batch = core.create_draft(self.db_path, "回复测试", [(1, "buyer@example.com", "报价", "正文")])
        for invalid in ("other@outside.test", "bad\r\nBcc:attacker@example.test", "bad,one@example.test"):
            with self.assertRaisesRegex(ValueError, "回复地址"):
                core.schedule_batch(self.db_path, batch, "now", 60, reply_to=invalid,
                                    sender_email="sender@example.test")
        with core.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT state FROM batches WHERE id=?", (batch,)).fetchone()[0], "draft")
        core.schedule_batch(self.db_path, batch, "now", 60, reply_to="REPLIES@example.test",
                            sender_email="sender@example.test")
        with core.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT reply_to FROM batches WHERE id=?", (batch,)).fetchone()[0],
                             "replies@example.test")
        with mock.patch.object(core.smtplib, "SMTP") as smtp_class:
            smtp_class.return_value.send_message.return_value = {}
            self.assertTrue(core.dispatch_one(self.db_path, SETTINGS))
        message = smtp_class.return_value.send_message.call_args[0][0]
        self.assertEqual(message["From"], "sender@example.test")
        self.assertEqual(message["Reply-To"], "replies@example.test")

    def test_verified_sender_rotation_is_persisted_and_uses_one_smtp_login(self):
        owner, alias = "sender@example.test", "sales@example.test"
        with core.connect(self.db_path) as db:
            db.execute("INSERT INTO sender_aliases(owner_email,alias_email,verified_at) VALUES (?,?,?)",
                       (owner, alias, core.iso(core.utcnow())))
        batch = core.create_draft(self.db_path, "轮换", [(1, "a@example.com", "A", "A"),
                                                         (2, "b@example.com", "B", "B"),
                                                         (3, "c@example.com", "C", "C")], owner)
        with self.assertRaisesRegex(ValueError, "代发验证"):
            core.schedule_batch(self.db_path, batch, "now", 60, sender_email=owner,
                                sender_emails=[owner, "unverified@example.test"])
        with self.assertRaisesRegex(ValueError, "回复地址"):
            core.schedule_batch(self.db_path, batch, "now", 60, sender_email=owner,
                                sender_emails=[owner, "sales@other.test"], reply_to="reply@example.test")
        core.schedule_batch(self.db_path, batch, "now", 60, sender_email=owner,
                            sender_emails=[owner, alias], reply_to="reply@example.test")
        with core.connect(self.db_path) as db:
            senders = [row[0] for row in db.execute("SELECT sender_email FROM messages WHERE batch_id=? ORDER BY row_number", (batch,))]
            self.assertEqual(senders, [owner, alias, owner])
        row = {"sender_email": alias, "recipient_email": "b@example.com", "subject": "B", "body": "B"}
        with mock.patch.object(core.smtplib, "SMTP") as smtp_class:
            smtp_class.return_value.send_message.return_value = {}
            core._smtp_submit(row, SETTINGS)
            self.assertEqual(smtp_class.return_value.send_message.call_args[1]["from_addr"], alias)
            smtp_class.return_value.login.assert_called_once_with(owner, "test-secret")
        core.remove_sender_alias(self.db_path, owner, alias)
        with core.connect(self.db_path) as db:
            self.assertEqual(db.execute("SELECT state FROM batches WHERE id=?", (batch,)).fetchone()[0], "paused")

    def test_worker_uses_each_mailbox_authorization(self):
        key = Fernet.generate_key().decode("ascii")
        settings = dict(SETTINGS, CREDENTIAL_KEY=key, MIN_INTERVAL_SECONDS="60")
        for owner in ("alice@example.com", "bob@example.com"):
            core.save_mailbox_auth(self.db_path, owner, owner + "-secret", "", key)
            batch_id = core.create_draft(self.db_path, owner, [(2, "buyer@example.com", "报价", "正文")], owner)
            local = (core.utcnow() + dt.timedelta(hours=8, minutes=2)).strftime("%Y-%m-%dT%H:%M")
            core.schedule_batch(self.db_path, batch_id, local, 60)
        with core.connect(self.db_path) as db:
            db.execute("UPDATE messages SET next_attempt_at=?", (core.iso(core.utcnow() - dt.timedelta(seconds=5)),))
        used = []

        def fake_submit(row, account):
            used.append((row["owner_email"], account["SMTP_USER"], account["SMTP_PASSWORD"]))
            return "<{}@example.com>".format(row["owner_email"].split("@")[0])

        with mock.patch.object(core, "_smtp_submit", side_effect=fake_submit):
            self.assertTrue(core.dispatch_one(self.db_path, settings))
            self.assertTrue(core.dispatch_one(self.db_path, settings))
        self.assertEqual(used, [
            ("alice@example.com", "alice@example.com", "alice@example.com-secret"),
            ("bob@example.com", "bob@example.com", "bob@example.com-secret"),
        ])


if __name__ == "__main__":
    unittest.main()
