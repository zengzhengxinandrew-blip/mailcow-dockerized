"""Account-scoped images for HTML mail templates."""

import logging
import os
import re
import secrets
from html.parser import HTMLParser
from urllib.parse import unquote, urlparse

from core import connect, iso, utcnow


IMAGE_ID = re.compile(r"^[0-9a-f]{32}$")
IMAGE_PATH = re.compile(r"(?:^|/)media/([0-9a-f]{32})(?:$|[/?#])")
FORMATS = {
    "image/jpeg": (".jpg", lambda data: data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")),
    "image/png": (".png", lambda data: data.startswith(b"\x89PNG\r\n\x1a\n") and data.endswith(b"IEND\xaeB`\x82")),
    "image/gif": (".gif", lambda data: data.startswith((b"GIF87a", b"GIF89a")) and data.endswith(b";")),
}


def limits(settings):
    try:
        values = (int(settings.get("IMAGE_MAX_BYTES", 2 * 1024 * 1024)),
                  int(settings.get("IMAGE_MAX_COUNT", 100)),
                  int(settings.get("IMAGE_TOTAL_BYTES", 100 * 1024 * 1024)))
    except (TypeError, ValueError):
        raise ValueError("图片额度配置无效")
    if any(value < 1 for value in values) or values[0] > 5 * 1024 * 1024:
        raise ValueError("图片额度必须为正数，单张上限不得超过 5 MB")
    return values


def image_dir(db_path):
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "images")


def image_file(db_path, image_id, mime):
    if not IMAGE_ID.fullmatch(image_id) or mime not in FORMATS:
        raise ValueError("图片编号或格式无效")
    return os.path.join(image_dir(db_path), image_id + FORMATS[mime][0])


def public_url(image_id, settings):
    base = settings.get("OAUTH_BASE_URL", "").rstrip("/")
    parsed = urlparse(base)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or
            parsed.path or parsed.query or parsed.fragment):
        raise ValueError("请先配置 HTTPS 网站地址，才能上传邮件图片")
    return base + settings.get("URL_PREFIX", "").rstrip("/") + "/media/" + image_id


def usage(db_path, owner):
    with connect(db_path) as db:
        row = db.execute("SELECT count(*) AS count,COALESCE(sum(size_bytes),0) AS bytes FROM template_images WHERE owner_email=?",
                         (owner,)).fetchone()
    return dict(row)


def list_images(db_path, owner):
    with connect(db_path) as db:
        rows = db.execute("SELECT id,filename,mime,size_bytes,created_at FROM template_images WHERE owner_email=? ORDER BY created_at DESC,id DESC",
                          (owner,)).fetchall()
    return [dict(row) for row in rows]


def upload(db_path, owner, filename, data, settings):
    max_bytes, max_count, max_total = limits(settings)
    if not data or len(data) > max_bytes:
        raise ValueError("图片为空或超过单张上传上限")
    extension = os.path.splitext(str(filename or ""))[-1].lower()
    mime = next((kind for kind, (suffix, check) in FORMATS.items()
                 if check(data) and extension in (suffix, ".jpeg" if suffix == ".jpg" else suffix)), None)
    if not mime:
        raise ValueError("只接受内容与扩展名一致的 JPG、PNG 或 GIF 图片")
    image_id = secrets.token_hex(16)
    url = public_url(image_id, settings)
    os.makedirs(image_dir(db_path), mode=0o700, exist_ok=True)
    path = image_file(db_path, image_id, mime)
    written = False
    try:
        with connect(db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT count(*) AS count,COALESCE(sum(size_bytes),0) AS bytes FROM template_images WHERE owner_email=?",
                             (owner,)).fetchone()
            if row["count"] >= max_count:
                raise ValueError("图片数量已达到本账户上限")
            if row["bytes"] + len(data) > max_total:
                raise ValueError("图片总容量将超过本账户上限")
            with open(path, "xb") as stream:
                written = True
                stream.write(data)
            safe_name = os.path.basename(filename.replace("\\", "/"))
            safe_name = "".join(char for char in safe_name if char.isprintable())[:180]
            db.execute("INSERT INTO template_images(id,owner_email,filename,mime,size_bytes,created_at) VALUES (?,?,?,?,?,?)",
                       (image_id, owner, safe_name, mime, len(data), iso(utcnow())))
    except Exception:
        if written:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
        raise
    return {"id": image_id, "url": url, "bytes": len(data)}


def get_public_image(db_path, image_id):
    if not IMAGE_ID.fullmatch(image_id):
        return None
    with connect(db_path) as db:
        row = db.execute("SELECT mime FROM template_images WHERE id=?", (image_id,)).fetchone()
    if not row:
        return None
    try:
        with open(image_file(db_path, image_id, row["mime"]), "rb") as stream:
            return row["mime"], stream.read()
    except FileNotFoundError:
        return None


class _Images(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ids = set()
        self.invalid_address = False

    def handle_starttag(self, tag, attrs):
        if tag != "img":
            return
        source = dict(attrs).get("src") or ""
        path = urlparse(source).path
        match = IMAGE_PATH.search(unquote(path).lower())
        if match:
            if "%" in path or match.group(1) not in source:
                self.invalid_address = True
            self.ids.add(match.group(1))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)


def validate_owned_images(db, owner, body_html):
    parser = _Images()
    parser.feed(body_html or "")
    if parser.invalid_address or any(image_id not in body_html for image_id in parser.ids):
        raise ValueError("请使用图片库提供的原始图片地址")
    if not parser.ids:
        return
    query = "SELECT id FROM template_images WHERE owner_email=? AND id IN ({})".format(
        ",".join("?" for _ in parser.ids))
    found = db.execute(query, (owner, *parser.ids)).fetchall()
    if {row["id"] for row in found} != parser.ids:
        raise ValueError("正文引用了不存在或其他账户的图片")


def delete(db_path, owner, image_id):
    if not IMAGE_ID.fullmatch(image_id):
        raise ValueError("图片编号无效")
    staged_path = None
    try:
        with connect(db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT mime FROM template_images WHERE id=? AND owner_email=?", (image_id, owner)).fetchone()
            if not row:
                raise ValueError("图片不存在或无权删除")
            used_template = db.execute("""SELECT 1 FROM template_versions v JOIN templates t ON t.id=v.template_id
                                          WHERE t.owner_email=? AND instr(v.body_html,?)>0 LIMIT 1""", (owner, image_id)).fetchone()
            used_message = db.execute("""SELECT 1 FROM messages m JOIN batches b ON b.id=m.batch_id
                                         WHERE b.owner_email=? AND instr(m.body_html,?)>0 LIMIT 1""", (owner, image_id)).fetchone()
            if used_template or used_message:
                raise ValueError("图片仍被模板历史版本或发送任务使用，不能永久删除")
            path = image_file(db_path, image_id, row["mime"])
            candidate = path + ".deleting-" + secrets.token_hex(8)
            try:
                os.replace(path, candidate)
                staged_path = candidate
            except FileNotFoundError:
                pass
            db.execute("DELETE FROM template_images WHERE id=? AND owner_email=?", (image_id, owner))
    except Exception:
        if staged_path:
            os.replace(staged_path, path)
        raise
    if staged_path:
        try:
            os.unlink(staged_path)
        except OSError:
            logging.exception("Deleted image left a staged file: %s", staged_path)
