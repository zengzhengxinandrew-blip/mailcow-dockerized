import base64
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import core
import image_store
import attachment_store
import template_import


GIF = base64.b64decode("R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs=")
SETTINGS = {"OAUTH_BASE_URL": "https://mail.example.test", "URL_PREFIX": "/bulk",
            "IMAGE_MAX_BYTES": "2097152", "IMAGE_MAX_COUNT": "100", "IMAGE_TOTAL_BYTES": "104857600"}


class TemplateMediaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp.name, "app.sqlite3")
        core.init_db(self.db_path)

    def tearDown(self):
        self.temp.cleanup()

    def test_existing_template_schema_gains_manual_mode(self):
        old_path = os.path.join(self.temp.name, "old.sqlite3")
        db = sqlite3.connect(old_path)
        try:
            db.execute("""CREATE TABLE templates(id INTEGER PRIMARY KEY,owner_email TEXT NOT NULL,name TEXT NOT NULL,
                       created_at TEXT NOT NULL,updated_at TEXT NOT NULL)""")
            db.execute("""CREATE TABLE template_versions(template_id INTEGER NOT NULL,version INTEGER NOT NULL,
                       subject TEXT NOT NULL,body_text TEXT NOT NULL,body_html TEXT NOT NULL DEFAULT '',
                       created_at TEXT NOT NULL,PRIMARY KEY(template_id,version))""")
            db.execute("INSERT INTO templates VALUES (1,'a@example.test','Old','2026-01-01','2026-01-01')")
            db.execute("INSERT INTO template_versions VALUES (1,1,'Subject','旧纯文本','<p>HTML</p>','2026-01-01')")
            db.commit()
        finally:
            db.close()
        core.init_db(old_path)
        with core.connect(old_path) as db:
            columns = [row["name"] for row in db.execute("PRAGMA table_info(template_versions)")]
        self.assertIn("text_mode", columns)
        old = core.get_template(old_path, "a@example.test", 1)
        self.assertEqual((old["body_text"], old["text_mode"]), ("旧纯文本", "manual"))

    def test_plain_text_is_generated_and_manual_copy_is_preserved(self):
        rich = '<h2>您好 {{姓名}}</h2><p>产品信息<br>第二行 <a href="https://example.test">查看详情</a></p><img src="https://example.test/a.gif" alt="产品照片">'
        template_id, _ = core.save_template(self.db_path, "a@example.test", "T", "主题", "错误的旧文本",
                                            rich, text_mode="auto")
        row = core.get_template(self.db_path, "a@example.test", template_id)
        self.assertEqual(row["text_mode"], "auto")
        self.assertIn("您好 {{姓名}}", row["body_text"])
        self.assertIn("查看详情 (https://example.test)", row["body_text"])
        self.assertIn("[图片：产品照片]", row["body_text"])
        self.assertNotIn("错误的旧文本", row["body_text"])
        manual_id, _ = core.save_template(self.db_path, "a@example.test", "M", "主题", "自写纯文本",
                                          "<p>HTML 内容</p>")
        copied_id, _ = core.copy_template(self.db_path, "a@example.test", manual_id, "M copy")
        copied = core.get_template(self.db_path, "a@example.test", copied_id)
        self.assertEqual((copied["body_text"], copied["text_mode"]), ("自写纯文本", "manual"))

    def test_image_quota_owner_and_reference_protection(self):
        settings = dict(SETTINGS, IMAGE_MAX_COUNT="1", IMAGE_TOTAL_BYTES=str(len(GIF)))
        image = image_store.upload(self.db_path, "a@example.test", "photo.gif", GIF, settings)
        self.assertEqual(image_store.usage(self.db_path, "a@example.test"),
                         {"count": 1, "bytes": len(GIF)})
        self.assertEqual(image_store.usage(self.db_path, "b@example.test")["count"], 0)
        self.assertEqual(image_store.get_public_image(self.db_path, image["id"]), ("image/gif", GIF))
        with self.assertRaisesRegex(ValueError, "数量"):
            image_store.upload(self.db_path, "a@example.test", "another.gif", GIF, settings)
        with self.assertRaisesRegex(ValueError, "无权"):
            image_store.delete(self.db_path, "b@example.test", image["id"])
        html = '<p>产品</p><img src="{}" alt="产品图片" width="600">'.format(image["url"])
        with self.assertRaisesRegex(ValueError, "其他账户"):
            core.save_template(self.db_path, "b@example.test", "T", "Subject", "Text", html)
        encoded = html.replace(image["id"], "%{:02x}{}".format(ord(image["id"][0]), image["id"][1:]))
        with self.assertRaisesRegex(ValueError, "原始图片地址"):
            core.save_template(self.db_path, "a@example.test", "T", "Subject", "Text", encoded)
        template_id, _ = core.save_template(self.db_path, "a@example.test", "T", "Subject", "", html,
                                            text_mode="auto")
        core.save_template(self.db_path, "a@example.test", "T", "Subject 2", "New text", template_id=template_id)
        with self.assertRaisesRegex(ValueError, "历史版本"):
            image_store.delete(self.db_path, "a@example.test", image["id"])
        self.assertIsNotNone(image_store.get_public_image(self.db_path, image["id"]))

    def test_unreferenced_delete_releases_quota_and_rejects_spoofed_format(self):
        settings = dict(SETTINGS, IMAGE_MAX_COUNT="1", IMAGE_TOTAL_BYTES=str(len(GIF)))
        with self.assertRaisesRegex(ValueError, "扩展名"):
            image_store.upload(self.db_path, "a@example.test", "fake.png", GIF, settings)
        with self.assertRaisesRegex(ValueError, "单张"):
            image_store.upload(self.db_path, "a@example.test", "large.gif", GIF,
                               dict(settings, IMAGE_MAX_BYTES=str(len(GIF) - 1)))
        with self.assertRaisesRegex(ValueError, "总容量"):
            image_store.upload(self.db_path, "a@example.test", "full.gif", GIF,
                               dict(settings, IMAGE_TOTAL_BYTES=str(len(GIF) - 1)))
        image = image_store.upload(self.db_path, "a@example.test", "real.gif", GIF, settings)
        image_store.delete(self.db_path, "a@example.test", image["id"])
        self.assertEqual(image_store.usage(self.db_path, "a@example.test"), {"count": 0, "bytes": 0})
        self.assertIsNone(image_store.get_public_image(self.db_path, image["id"]))
        image_store.upload(self.db_path, "a@example.test", "again.gif", GIF, settings)

    def test_image_file_is_restored_if_database_delete_rolls_back(self):
        image = image_store.upload(self.db_path, "a@example.test", "photo.gif", GIF, SETTINGS)

        class FailedCommit:
            def __init__(self, path):
                self.db = core.connect(path)

            def __enter__(self):
                return self.db

            def __exit__(self, *_args):
                self.db.rollback()
                self.db.close()
                raise sqlite3.OperationalError("simulated commit failure")

        with mock.patch.object(image_store, "connect", side_effect=FailedCommit):
            with self.assertRaisesRegex(sqlite3.OperationalError, "commit failure"):
                image_store.delete(self.db_path, "a@example.test", image["id"])
        self.assertEqual(image_store.get_public_image(self.db_path, image["id"]), ("image/gif", GIF))
        self.assertEqual(image_store.usage(self.db_path, "a@example.test")["count"], 1)

    def test_generated_plain_text_and_image_are_in_email_alternatives(self):
        image = image_store.upload(self.db_path, "a@example.test", "photo.gif", GIF, SETTINGS)
        rich = '<p>产品介绍</p><img src="{}" alt="产品照片" width="600">'.format(image["url"])
        row = {"recipient_email": "buyer@example.test", "subject": "Hello",
               "body": core.plain_text_from_html(rich), "body_html": rich}
        smtp_settings = {"SMTP_HOST": "smtp.example.test", "SMTP_PORT": "465",
                         "SMTP_USER": "a@example.test", "SMTP_PASSWORD": "secret", "SMTP_FROM": "a@example.test"}
        with mock.patch.object(core.smtplib, "SMTP_SSL") as smtp:
            smtp.return_value.send_message.return_value = {}
            core._smtp_submit(row, smtp_settings)
        message = smtp.return_value.send_message.call_args[0][0]
        plain, html = list(message.iter_parts())
        self.assertEqual((plain.get_content_type(), html.get_content_type()), ("text/plain", "text/html"))
        self.assertIn("[图片：产品照片]", plain.get_content())
        self.assertNotIn(image["url"], plain.get_content())
        self.assertIn(image["url"], html.get_content())

    def test_attachment_is_scoped_versioned_and_sent_as_mime_part(self):
        uploaded = attachment_store.upload(self.db_path, "a@example.test", "brief.txt", b"Hello attachment")
        with self.assertRaisesRegex(ValueError, "不属于当前账号"):
            core.save_template(self.db_path, "b@example.test", "Foreign", "Subject", "Body",
                               attachment_ids=[uploaded["id"]])
        template_id, version = core.save_template(self.db_path, "a@example.test", "T", "Subject", "Body",
                                                  attachment_ids=[uploaded["id"]])
        self.assertEqual(version, 1)
        with self.assertRaisesRegex(ValueError, "历史版本"):
            attachment_store.delete(self.db_path, "a@example.test", uploaded["id"])
        core.save_template(self.db_path, "a@example.test", "T", "Changed", "Changed body",
                           template_id=template_id)
        self.assertEqual(len(attachment_store.version_attachments(self.db_path, "a@example.test", template_id, 2)), 0)
        copied_id, _ = core.copy_template(self.db_path, "a@example.test", template_id, "Copied", version=1)
        attachments = attachment_store.version_attachments(self.db_path, "a@example.test", copied_id, 1)
        self.assertEqual([(item["filename"], item["content"]) for item in attachments],
                         [("brief.txt", b"Hello attachment")])
        row = {"recipient_email": "buyer@example.test", "subject": "Subject", "body": "Body", "body_html": ""}
        smtp_settings = {"SMTP_HOST": "smtp.example.test", "SMTP_PORT": "465",
                         "SMTP_USER": "a@example.test", "SMTP_PASSWORD": "secret", "SMTP_FROM": "a@example.test"}
        with mock.patch.object(core.smtplib, "SMTP_SSL") as smtp:
            smtp.return_value.send_message.return_value = {}
            core._smtp_submit(row, smtp_settings, attachments)
        message = smtp.return_value.send_message.call_args[0][0]
        sent_files = list(message.iter_attachments())
        self.assertEqual(len(sent_files), 1)
        self.assertEqual(sent_files[0].get_filename(), "brief.txt")
        self.assertEqual(sent_files[0].get_payload(decode=True), b"Hello attachment")

    def test_import_file_limits_and_zip_content(self):
        import io
        import zipfile
        self.assertIn("正文", template_import.parse_file("message.txt", "正文".encode())["html"])
        self.assertEqual(template_import.parse_file("message.html", b"<body><h1>Hello</h1></body>")["html"],
                         "<h1>Hello</h1>")
        self.assertEqual(template_import.parse_file("mail.eml", b"Subject: Hello\r\n\r\nBody")["subject"], "Hello")
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("index.html", "<p>ZIP body</p>")
        self.assertIn("ZIP body", template_import.parse_file("message.zip", output.getvalue())["html"])
        with self.assertRaisesRegex(ValueError, "5 MB"):
            template_import.parse_file("message.txt", b"x" * (5 * 1024 * 1024 + 1))
        with self.assertRaisesRegex(ValueError, "ZIP"):
            template_import.parse_file("message.rar", b"RAR")

    def test_web_import_rejects_private_addresses_before_connecting(self):
        addresses = [(2, 1, 6, "", ("127.0.0.1", 443))]
        with mock.patch.object(template_import.socket, "getaddrinfo", return_value=addresses):
            with mock.patch.object(template_import.socket, "create_connection") as connect:
                with self.assertRaisesRegex(ValueError, "内网"):
                    template_import.fetch_url("https://private.example.test/page")
                connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
