"""Account-scoped, immutable attachments for template versions."""

import mimetypes
import os
import secrets

from core import connect, iso, utcnow


MAX_FILE_BYTES = 15 * 1024 * 1024
MAX_TEMPLATE_BYTES = 20 * 1024 * 1024
MAX_TEMPLATE_FILES = 5
MAX_ACCOUNT_FILES = 100
MAX_ACCOUNT_BYTES = 100 * 1024 * 1024
ALLOWED_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".txt", ".pdf",
    ".doc", ".docx", ".xls", ".xlsx", ".csv", ".ppt", ".pptx",
    ".pps", ".ppsx", ".htm", ".html", ".zip", ".rar", ".gz", ".bz2", ".ics", ".mp4", ".mp3",
}


def upload(db_path, owner, filename, content):
    name = os.path.basename(str(filename or "").replace("\\", "/"))
    suffix = os.path.splitext(name)[1].lower()
    if suffix not in ALLOWED_EXTENSIONS or not name or len(name) > 180 or any(not char.isprintable() for char in name):
        raise ValueError("附件类型或文件名不受支持")
    if not content or len(content) > MAX_FILE_BYTES:
        raise ValueError("单个附件不能为空或超过 15 MB")
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    item_id = secrets.token_hex(16)
    with connect(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        usage = db.execute("SELECT count(*) AS files,COALESCE(sum(size_bytes),0) AS bytes "
                           "FROM template_attachments WHERE owner_email=?", (owner,)).fetchone()
        if usage["files"] >= MAX_ACCOUNT_FILES or usage["bytes"] + len(content) > MAX_ACCOUNT_BYTES:
            raise ValueError("本账户附件库已达到 100 个文件或 100 MB 上限")
        db.execute("INSERT INTO template_attachments(id,owner_email,filename,mime,size_bytes,content,created_at) "
                   "VALUES (?,?,?,?,?,?,?)", (item_id, owner, name, mime, len(content), content, iso(utcnow())))
    return {"id": item_id, "filename": name, "size_bytes": len(content)}


def list_attachments(db_path, owner):
    with connect(db_path) as db:
        rows = db.execute("SELECT id,filename,size_bytes,created_at FROM template_attachments WHERE owner_email=? "
                          "ORDER BY created_at DESC,id DESC", (owner,)).fetchall()
    return [dict(row) for row in rows]


def version_attachment_ids(db_path, owner, template_id, version):
    with connect(db_path) as db:
        rows = db.execute("""SELECT a.id FROM template_version_attachments va
                             JOIN template_attachments a ON a.id=va.attachment_id
                             JOIN templates t ON t.id=va.template_id
                             WHERE t.owner_email=? AND va.template_id=? AND va.version=?""",
                          (owner, template_id, version)).fetchall()
    return [row["id"] for row in rows]


def validate_attachments(db, owner, item_ids):
    ids = list(dict.fromkeys(item_ids or ()))
    if len(ids) > MAX_TEMPLATE_FILES or any(len(item) != 32 or any(char not in "0123456789abcdef" for char in item)
                                           for item in ids):
        raise ValueError("每个模板最多附带 5 个文件")
    if not ids:
        return ids
    rows = db.execute("SELECT id,size_bytes FROM template_attachments WHERE owner_email=? AND id IN ({})".format(
                      ",".join("?" for _ in ids)), (owner, *ids)).fetchall()
    if len(rows) != len(ids):
        raise ValueError("附件不存在或不属于当前账号")
    if sum(row["size_bytes"] for row in rows) > MAX_TEMPLATE_BYTES:
        raise ValueError("模板附件合计不能超过 20 MB")
    return ids


def version_attachments(db_path, owner, template_id, version):
    if not template_id or not version:
        return []
    with connect(db_path) as db:
        rows = db.execute("""SELECT a.filename,a.mime,a.content FROM template_version_attachments va
                             JOIN template_attachments a ON a.id=va.attachment_id
                             JOIN templates t ON t.id=va.template_id
                             WHERE t.owner_email=? AND va.template_id=? AND va.version=?
                             ORDER BY a.filename,a.id""", (owner, template_id, version)).fetchall()
    return [dict(row) for row in rows]


def delete(db_path, owner, item_id):
    with connect(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT 1 FROM template_attachments WHERE id=? AND owner_email=?", (item_id, owner)).fetchone()
        if not row:
            raise ValueError("附件不存在或无权删除")
        used = db.execute("SELECT 1 FROM template_version_attachments WHERE attachment_id=? LIMIT 1", (item_id,)).fetchone()
        if used:
            raise ValueError("附件仍被模板历史版本使用，不能永久删除")
        db.execute("DELETE FROM template_attachments WHERE id=? AND owner_email=?", (item_id, owner))
