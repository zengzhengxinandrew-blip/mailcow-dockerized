"""Small, self-contained Wismail bulk send UI.

Run one process only. SMTP credentials remain server-side and are never put in uploads.
"""

import base64
import cgi
import csv
import datetime as dt
import hmac
import html
import http.cookies
import io
import json
import logging
import os
import re
import secrets
import sqlite3
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, urlencode, urlparse

try:
    from http.server import ThreadingHTTPServer
except ImportError:  # Python 3.6 compatibility for local development
    class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
        daemon_threads = True

from cryptography.fernet import Fernet

from core import (AUTOMATION_EVENTS, SCHEDULE_KINDS, MAX_UPLOAD_BYTES, ImapWorker, Worker, ab_click_guidance, add_suppression, cancel_batch, connect, copy_batch, copy_template, create_category, rename_category, delete_category, set_contact_category, merge_contacts, create_draft,
                  create_contact_campaign, engagement_details, failure_details, failure_summary, feedback_details, get_template, import_contacts, import_provider_feedback, init_db, mailbox_settings,
                  parse_contacts_upload, parse_upload, preflight_template, prepare_contact_campaign, render_template, report_data,
                  save_automation_rule, set_automation_rule, delete_automation_rule, save_scheduled_rule,
                  set_scheduled_rule, delete_scheduled_rule, save_template, send_template_test,
                  revoke_mailbox_auth, remove_manual_suppression, remove_sender_alias, verify_sender_alias, save_contact, save_mailbox_auth, schedule_batch,
                  set_batch_state, set_contact_deleted, set_contact_status, reactivate_manual_contact, tracking_base_url, tracking_ready,
                  list_notifications, mark_notification_read, notification_preferences, record_audit_event,
                  record_tracking_event, record_ses_feedback, save_notification_preferences, verify_tracking_token, utcnow, verify_mailbox_auth)
from core import verify_unsubscribe_token
import oauth_login
import local_accounts
import image_store
import attachment_store
import template_import
from reference_templates import REFERENCE_BY_ID, REFERENCE_TEMPLATES
from template_xlsx import build_template
from domain_health import domain_health
from ses_feedback import confirm_sns_subscription, ses_feedback, verify_sns


ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("WISMAIL_DB_PATH", os.path.join(ROOT, "data", "wismail.sqlite3"))
URL_PREFIX = os.getenv("WISMAIL_URL_PREFIX", "").rstrip("/")
ADMIN_USER = os.getenv("WISMAIL_ADMIN_USER", "admin")
ADMIN_PASSWORD = os.getenv("WISMAIL_ADMIN_PASSWORD", "")
CSRF_TOKEN = secrets.token_urlsafe(32)
SETTINGS = {
    "SMTP_HOST": os.getenv("WISMAIL_SMTP_HOST", ""),
    "SMTP_PORT": os.getenv("WISMAIL_SMTP_PORT", "587"),
    "SMTP_USER": os.getenv("WISMAIL_SMTP_USER", ""),
    "SMTP_PASSWORD": os.getenv("WISMAIL_SMTP_PASSWORD", ""),
    "SMTP_FROM": os.getenv("WISMAIL_SMTP_FROM", ""),
    "IMAP_HOST": os.getenv("WISMAIL_IMAP_HOST", ""),
    "IMAP_PORT": os.getenv("WISMAIL_IMAP_PORT", "993"),
    "IMAP_USER": os.getenv("WISMAIL_IMAP_USER", ""),
    "IMAP_PASSWORD": os.getenv("WISMAIL_IMAP_PASSWORD", ""),
    "DAILY_LIMIT": os.getenv("WISMAIL_DAILY_LIMIT", "2000"),
    "HOURLY_LIMIT": os.getenv("WISMAIL_HOURLY_LIMIT", "20"),
    "MIN_INTERVAL_SECONDS": os.getenv("WISMAIL_MIN_INTERVAL_SECONDS", "20"),
    "UTC_OFFSET_HOURS": os.getenv("WISMAIL_UTC_OFFSET_HOURS", "8"),
    "CREDENTIAL_KEY": os.getenv("WISMAIL_CREDENTIAL_KEY", ""),
    "TEAM_ADMIN_EMAIL": os.getenv("WISMAIL_TEAM_ADMIN_EMAIL", "").strip().lower(),
    "OAUTH_BASE_URL": os.getenv("WISMAIL_OAUTH_BASE_URL", ""),
    "TRACKING_BASE_URL": os.getenv("WISMAIL_TRACKING_BASE_URL", ""),
    "DKIM_SELECTOR": os.getenv("WISMAIL_DKIM_SELECTOR", "dkim"),
    "SES_SNS_TOPIC_ARN": os.getenv("WISMAIL_SES_SNS_TOPIC_ARN", ""),
    "OAUTH_CLIENT_ID": os.getenv("WISMAIL_OAUTH_CLIENT_ID", ""),
    "OAUTH_CLIENT_SECRET": os.getenv("WISMAIL_OAUTH_CLIENT_SECRET", ""),
    "OAUTH_REDIRECT_URI": os.getenv("WISMAIL_OAUTH_REDIRECT_URI", ""),
    "SESSION_SECRET": os.getenv("WISMAIL_SESSION_SECRET", ""),
    "URL_PREFIX": URL_PREFIX,
    "IMAGE_MAX_BYTES": os.getenv("WISMAIL_IMAGE_MAX_BYTES", str(2 * 1024 * 1024)),
    "IMAGE_MAX_COUNT": os.getenv("WISMAIL_IMAGE_MAX_COUNT", "100"),
    "IMAGE_TOTAL_BYTES": os.getenv("WISMAIL_IMAGE_TOTAL_BYTES", str(100 * 1024 * 1024)),
}
STATUS = {
    "draft": "待确认", "queued": "待发送", "sending": "发送中",
    "submitted": "已提交发信服务器", "failed": "发送失败",
    "needs_review": "需人工核对", "cancelled": "已取消", "suppressed": "不再联系",
}
STATE = {"draft": "待确认", "active": "发送中", "paused": "已暂停", "completed": "已完成", "cancelled": "已取消"}
CONTACT_STATUS = {"subscribed": "可发送", "unsubscribed": "已退订", "complained": "投诉", "invalid": "无效地址"}
TRACKING_PIXEL = base64.b64decode("R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs=")


def h(value):
    return html.escape(str(value if value is not None else ""), quote=True)


def csv_safe(value):
    """Prevent spreadsheet programs from treating exported text as a formula."""
    if value is None:
        return ""
    text = str(value)
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


def local_time(utc_string):
    if not utc_string:
        return "—"
    value = dt.datetime.strptime(utc_string[:19], "%Y-%m-%dT%H:%M:%S")
    return (value + dt.timedelta(hours=int(SETTINGS["UTC_OFFSET_HOURS"]))).strftime("%Y-%m-%d %H:%M")


def page_window(total, requested, size):
    """Clamp an untrusted page number and return page, page count, and SQL offset."""
    try:
        number = max(1, int(requested))
    except (TypeError, ValueError):
        number = 1
    pages = max(1, (total + size - 1) // size)
    number = min(number, pages)
    return number, pages, (number - 1) * size


def contains_pattern(value):
    """Match literal text in SQLite LIKE, including %, _, and the escape marker."""
    return "%" + str(value).replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


def page(title, content, user=""):
    account_link = ('<span class="top-meta">{}</span><a class="top-account" href="/account">发件授权</a>'
                    '<a class="top-account" href="/logout">退出</a>'.format(h(user))
                    if oauth_login.configured(SETTINGS) and user else
                    '<span class="top-meta">外贸邮件工作台 / V2</span>')
    active = {"发送批次": "/", "邮件任务管理": "/tasks", "域名状态": "/domains", "联系人": "/contacts",
              "邮件模板": "/templates", "创建联系人任务": "/tasks",
              "统计报表": "/reports", "自动化": "/automations", "提醒": "/notifications",
              "操作日志": "/audit", "发件授权": "/account", "子账户": "/team",
              "不再联系名单": "/suppressions"}.get(title, "/tasks")
    def nav_link(href, label):
        current = ' aria-current="page"' if active == href else ''
        return '<a href="{}"{}>{}</a>'.format(href, current, label)
    sidebar = '''<aside class="workspace-sidebar" aria-label="主导航"><div class="sidebar-account">{user}</div>
<nav>{overview}<div class="sidebar-heading">邮件发送</div>
{domains}{contacts}{templates}{tasks}{reports}{automations}
<div class="sidebar-heading">设置中心</div>
{account}{team}{notifications}{audit}{suppressions}</nav></aside>'''.format(
        user=h("本地管理员" if user == "__legacy_admin__" else user), overview=nav_link("/", "概览"),
        domains=nav_link("/domains", "发送域名管理"), contacts=nav_link("/contacts", "联系人分类管理"),
        templates=nav_link("/templates", "邮件模板管理"), tasks=nav_link("/tasks", "邮件任务管理"),
        reports=nav_link("/reports", "邮件发送统计"),
        automations=nav_link("/automations", "触发器与自动化"),
        account=nav_link("/account", "发件授权") if oauth_login.configured(SETTINGS) else "",
        team=nav_link("/team", "子账户") if user == SETTINGS["TEAM_ADMIN_EMAIL"] else "",
        notifications=nav_link("/notifications", "消息提醒"),
        audit=nav_link("/audit", "操作日志"),
        suppressions=nav_link("/suppressions", "不再联系名单")) if user else ""
    if user:
        body = '''<div class="workspace-frame">{sidebar}<div class="workspace-content">
<div class="workspace-breadcrumb"><a href="/">工作台</a><span aria-hidden="true">/</span><span>{breadcrumb_title}</span></div><main class="shell">{content}</main>
<footer class="shell footer">Wismail · 已提交不代表进入客户收件箱</footer></div></div>'''.format(
            sidebar=sidebar, breadcrumb_title=h("概览" if title == "发送批次" else title), content=content)
    else:
        body = '<main class="shell">{}</main><footer class="shell footer">Wismail · 已提交不代表进入客户收件箱</footer>'.format(content)
    markup = '''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title} · Wismail</title>
<link rel="stylesheet" href="/static.css"></head><body class="{body_class}">
<header class="topbar"><div class="shell top-inner"><a class="brand" href="/"><span class="brand-mark">W</span><span>Wismail <small>邮件营销平台</small></span></a><div class="top-actions">{account_link}</div></div></header>
{body}</body></html>'''.format(title=h(title), body=body, account_link=account_link,
                           body_class="workspace-page" if user else "public-page")
    if URL_PREFIX:
        markup = markup.replace('href="/', 'href="' + URL_PREFIX + '/').replace('action="/', 'action="' + URL_PREFIX + '/')
    return markup


def csrf(user="__legacy_admin__"):
    token = oauth_login.csrf_token(user, SETTINGS) if oauth_login.configured(SETTINGS) else CSRF_TOKEN
    return '<input type="hidden" name="csrf" value="{}">'.format(token)


def summaries_for(db, batch_ids):
    if not batch_ids:
        return {}
    placeholders = ",".join("?" for _ in batch_ids)
    rows = db.execute("""SELECT batch_id,COUNT(*) AS total,
        SUM(status='queued') AS queued, SUM(submitted_at IS NOT NULL) AS submitted,
        SUM(opened_at IS NOT NULL) AS opened, SUM(clicked_at IS NOT NULL) AS clicked,
        SUM(status IN ('failed','needs_review')) AS failed,
        SUM(status='suppressed') AS suppressed,
        SUM(status IN ('submitted','failed','needs_review','suppressed','cancelled')) AS processed,
        SUM(replied_at IS NOT NULL) AS replied, SUM(bounced_at IS NOT NULL) AS bounced
        FROM messages WHERE batch_id IN ({}) GROUP BY batch_id""".format(placeholders), batch_ids).fetchall()
    return {row["batch_id"]: dict(row) for row in rows}


def summary_for(db, batch_id):
    return summaries_for(db, [batch_id]).get(batch_id, {
        "total": 0, "queued": 0, "submitted": 0, "opened": 0, "clicked": 0,
        "failed": 0, "suppressed": 0, "processed": 0, "replied": 0, "bounced": 0})


def batch_flow_html(batch, rows):
    counts = {status: sum(row["status"] == status for row in rows)
              for status in ("draft", "queued", "sending", "submitted", "failed",
                             "needs_review", "suppressed", "cancelled")}
    processed = sum(counts[status] for status in ("submitted", "failed", "needs_review", "suppressed", "cancelled"))
    total = len(rows)
    percent = round(100 * processed / total) if total else 0
    latest_submit = max((row["submitted_at"] for row in rows if row["submitted_at"]), default=None)
    state = batch["state"]
    if state == "draft":
        plan = "尚未启动；核对内容后设置发送时间和速度。"
    else:
        plan = "计划起点 {}；每封间隔 {} 秒；当前排队 {} 封，其中待重试 {} 封。".format(
            local_time(batch["start_at"]), batch["interval_seconds"], counts["queued"],
            sum(row["status"] == "queued" and row["attempt_count"] > 0 for row in rows))
    smtp = "已提交 {} 封；失败 {} 封；需人工核对 {} 封；正在提交 {} 封。最近提交：{}。".format(
        counts["submitted"], counts["failed"], counts["needs_review"], counts["sending"],
        local_time(latest_submit))
    feedback = "检测到退信 {} 封、回复 {} 封；观测打开 {} 封、点击 {} 封。".format(
        sum(bool(row["bounced_at"]) for row in rows), sum(bool(row["replied_at"]) for row in rows),
        sum(bool(row["opened_at"]) for row in rows), sum(bool(row["clicked_at"]) for row in rows))
    steps = (("草稿检查", "创建于 {}；共 {} 封。".format(local_time(batch["created_at"]), total)),
             ("计划排队", plan), ("SMTP 提交", smtp), ("后续反馈", feedback))
    current = 0 if state == "draft" else (1 if state == "paused" else (2 if state == "active" else 3))
    items = "".join('''<li class="flow-step {kind}"><span class="flow-number">{number}</span>
<div><strong>{title}</strong><p>{detail}</p></div></li>'''.format(
        kind="current" if index == current else "", number=index + 1, title=title, detail=h(detail))
        for index, (title, detail) in enumerate(steps))
    if state == "completed":
        return '''<section class="panel batch-complete" aria-label="发送完成"><div class="batch-complete-head"><div><div class="eyebrow">发送结果</div><h2>已经发送完成</h2><p>本批次 {total} 封已处理：SMTP 已接受 {submitted} 封，失败或需人工核对 {failed} 封。</p></div><strong>{processed}/{total} · {percent}%</strong></div>
<details><summary>查看详细发送流程</summary><ol class="flow-steps">{items}</ol><p class="muted">退信和回复取决于 IMAP 检测；打开和点击仅在启用跟踪时显示观测值。</p></details></section>'''.format(
            total=total, submitted=counts["submitted"], failed=counts["failed"] + counts["needs_review"],
            processed=processed, percent=percent, items=items)
    return '''<section class="panel batch-flow" aria-label="发送流程"><div class="flow-heading"><div><h2>发送流程</h2><p class="muted">批次状态：{state}。已处理包含提交、失败、需核对、不再联系和取消；提交仅表示发信服务器接受。</p></div>
<strong>{processed}/{total} · {percent}%</strong></div><progress value="{processed}" max="{maximum}">{percent}%</progress>
<ol class="flow-steps">{items}</ol><p class="muted">退信和回复取决于 IMAP 检测；打开和点击仅在启用跟踪时显示观测值。发送时间可能因邮箱和批次限速而晚于计划。</p></section>'''.format(
        state=h(STATE.get(state, state)), processed=processed, total=total, percent=percent,
        maximum=max(total, 1), items=items)


def report_period(start, end):
    today = (utcnow() + dt.timedelta(hours=int(SETTINGS["UTC_OFFSET_HOURS"]))).date()
    if not start and not end:
        return today - dt.timedelta(days=29), today
    try:
        first = dt.datetime.strptime(start, "%Y-%m-%d").date()
        last = dt.datetime.strptime(end, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("请填写完整且有效的起止日期")
    if first > last or (last - first).days >= 366:
        raise ValueError("统计时间范围最多为 366 天")
    return first, last


def report_trend_buckets(first, last, daily_counts, interval="day"):
    """Group the selected daily SMTP totals, including dates without submissions."""
    interval = interval if interval in ("day", "week", "month") else "day"
    buckets = {}
    for offset in range((last - first).days + 1):
        day = first + dt.timedelta(days=offset)
        if interval == "week":
            key = day - dt.timedelta(days=day.weekday())
        elif interval == "month":
            key = day.replace(day=1)
        else:
            key = day
        buckets[key] = buckets.get(key, 0) + daily_counts.get(day.isoformat(), 0)
    rows = list(buckets.items())
    if interval in ("day", "week"):
        rows = rows[-14:]
    return [(key.strftime("%Y-%m") if interval == "month" else key.isoformat(), count)
            for key, count in rows]


def reports_page(user, start="", end="", interval="day"):
    first, last = report_period(start, end)
    interval = interval if interval in ("day", "week", "month") else "day"
    data = report_data(DB_PATH, user, first, last, int(SETTINGS["UTC_OFFSET_HOURS"]))
    failures = failure_summary(DB_PATH, user, first, last, int(SETTINGS["UTC_OFFSET_HOURS"]))
    labels = (("submitted", "SMTP 已接受"), ("opened", "观测到打开"), ("clicked", "观测到点击"),
              ("failed", "发送失败/待核对"), ("bounced", "检测到退信"), ("replied", "检测到回复"))
    summary = ''.join('<div class="stat"><strong>{}</strong><span>{}</span></div>'.format(data["totals"][key], label)
                      for key, label in labels)
    def cells(row):
        return ''.join('<td>{}</td>'.format(row[key]) for key, _ in labels)
    day_rows = ''.join('<tr><td>{}</td>{}</tr>'.format(h(day), cells(row)) for day, row in data["days"])
    daily_counts = {day: row["submitted"] for day, row in data["days"]}
    trend_rows = report_trend_buckets(first, last, daily_counts, interval)
    peak = max((count for _, count in trend_rows), default=0)
    trend = ''.join('''<div class="report-trend-row"><time>{day}</time>
<div class="report-trend-track" role="img" aria-label="{day}，SMTP 已接受 {count} 封">
<span style="width:{width:.1f}%"></span></div><strong>{count}</strong></div>'''.format(
        day=h(day), count=count,
        width=max(2, count * 100 / peak) if count and peak else 0)
        for day, count in trend_rows)
    today = (utcnow() + dt.timedelta(hours=int(SETTINGS["UTC_OFFSET_HOURS"]))).date()
    presets = ''.join('<a href="/reports?start={}&amp;end={}&amp;interval={}">最近 {} 天</a>'.format(
        (today - dt.timedelta(days=days - 1)).isoformat(), today.isoformat(), interval, days)
        for days in (7, 30, 90))
    trend_links = ''.join('<a href="/reports?start={}&amp;end={}&amp;interval={}"{}>{}</a>'.format(
        first.isoformat(), last.isoformat(), kind,
        ' aria-current="page"' if interval == kind else '', label)
        for kind, label in (("day", "按天"), ("week", "按周"), ("month", "按月")))
    trend_title = {"day": "每日提交趋势", "week": "每周提交趋势", "month": "每月提交趋势"}[interval]
    trend_detail = {"day": "所选范围末端最近 14 天", "week": "所选范围末端最近 14 周（周一开始）",
                    "month": "所选范围内的月份"}[interval]
    month_rows = ''.join('<tr><td>{}</td>{}</tr>'.format(h(month), cells(row)) for month, row in data["months"])
    year_rows = ''.join('<tr><td>{}</td>{}</tr>'.format(h(year), cells(row)) for year, row in data["years"])
    device_rows = ''.join('<tr><td>{}</td><td>{}</td><td>{}</td></tr>'.format(
        DEVICE_LABELS[name], counts["opened"], counts["clicked"]) for name, counts in data["devices"])
    batch_rows = ''.join('<tr><td><a class="text-link" href="/batches/{}">{}</a></td>{}</tr>'.format(
        row["id"], h(row["name"]), cells(row)) for row in data["batches"])
    sender_rows = ''.join('<tr><td>{}</td>{}</tr>'.format(h(row["name"]), cells(row)) for row in data["senders"])
    query = 'start={}&amp;end={}'.format(first.isoformat(), last.isoformat())
    failure_rows = ''.join('<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td><a href="/reports/failure-details.csv?{}&amp;kind={}&amp;code={}">导出地址明细</a></td></tr>'.format(
        EVENT_LABELS[row["kind"]], row["smtp_code"] if row["smtp_code"] is not None else "—",
        row["messages"], h(local_time(row["latest_at"])), h(event_suggestion(row["kind"], row["smtp_code"])),
        query, row["kind"], row["smtp_code"] if row["smtp_code"] is not None else "none")
        for row in failures)
    headings = '<tr><th>维度</th>' + ''.join('<th>{}</th>'.format(label) for _, label in labels) + '</tr>'
    content = '''<section class="workspace-page-head"><div><h1>邮件发送统计</h1>
<p class="muted">按日期、发件人和任务查看发送结果。</p></div></section>
<nav class="workspace-section-nav" aria-label="报表页面分区"><a href="#report-overview">日期范围</a><a href="#report-summary">指标概况</a><a href="#report-trend">日期趋势</a><a href="#report-senders">发件人</a><a href="#report-batches">任务</a><a href="#report-failures">失败诊断</a></nav>
<section class="panel" id="report-overview"><h2>统计范围与口径</h2>
<p>以下数字按所选时区内的事件发生日期统计。SMTP 已接受只代表发信服务器收件；退信和回复依赖 IMAP 检测。打开与点击是带签名链接的首次请求，可能来自图片代理或安全扫描，不代表真人阅读。失败是当前仍处于失败或待核对状态、且最后一次尝试落在所选日期内的邮件。</p>
<form method="get" action="/reports" class="report-filter"><label>开始日期<input type="date" name="start" value="{start}" required></label><label>结束日期<input type="date" name="end" value="{end}" required></label><input type="hidden" name="interval" value="{interval}"><button class="button" type="submit">查看报表</button></form>
<nav class="report-presets" aria-label="快速选择统计日期">{presets}</nav>
<p><a class="text-link" href="/reports/export.csv?{query}">导出报表 CSV ↗</a> <button type="button" class="button secondary print-button" onclick="window.print()">打印或保存 PDF</button></p></section>
<section class="stats report-stats" id="report-summary">{summary}</section>
<section class="panel report-table" id="report-trend"><div class="section-heading"><h2>{trend_title}</h2><nav class="automation-filters" aria-label="趋势时间单位">{trend_links}</nav></div><p class="muted">显示{trend_detail}，只统计所选日期，包含没有提交记录的日期；柱长按图中最高值计算。SMTP 接受不代表送达。</p>
<div class="report-trend">{trend}</div></section>
<section class="panel report-table" id="report-days"><h2>按日期</h2><div class="table-wrap"><table><thead>{headings}</thead><tbody>{days}</tbody></table></div></section>
<section class="panel report-table"><h2>按月份</h2><div class="table-wrap"><table><thead>{headings}</thead><tbody>{months}</tbody></table></div></section>
<section class="panel report-table"><h2>按年份</h2><p class="muted">只统计所选日期范围内的事件，跨年查询时每年可能不是完整年度。</p><div class="table-wrap"><table><thead>{headings}</thead><tbody>{years}</tbody></table></div></section>
<section class="panel report-table"><h2>跟踪请求设备类型</h2><p class="muted">按首次打开或点击请求的 User-Agent 粗略识别，不保存原始 User-Agent 或请求 IP。邮箱图片代理和安全扫描可能代替收件人发出请求；“未知”也包含上线前的历史记录。这不是实际阅读设备的准确分布。</p><p><a href="/reports/engagement-details.csv?{query}&amp;kind=opened">导出打开地址明细 CSV</a> · <a href="/reports/engagement-details.csv?{query}&amp;kind=clicked">导出点击地址明细 CSV</a></p><div class="table-wrap"><table><thead><tr><th>设备类型</th><th>观测到打开</th><th>观测到点击</th></tr></thead><tbody>{devices}</tbody></table></div></section>
<section class="panel"><h2>退信与回复地址明细</h2><p class="muted">只包含 IMAP 已检测且能关联到本账号邮件的退信、回复。未检测到不等于对方没有退信或回复；日期按检测时间计算。</p><p><a href="/reports/feedback-details.csv?{query}&amp;kind=bounced">导出退信地址明细 CSV</a> · <a href="/reports/feedback-details.csv?{query}&amp;kind=replied">导出回复地址明细 CSV</a></p></section>
<section class="panel report-table" id="report-senders"><h2>按发件人</h2><div class="table-wrap"><table><thead>{headings}</thead><tbody>{senders}</tbody></table></div></section>
<section class="panel report-table" id="report-batches"><h2>按批次</h2><div class="table-wrap"><table><thead>{headings}</thead><tbody>{batches}</tbody></table></div></section>
<section class="panel report-table" id="report-failures"><h2>失败原因汇总</h2><p class="muted">按记录到的最终失败或需人工核对事件统计，与上方当前失败状态可能不同。返回码无法单独说明完整原因，请到批次的逐封日志核对详情。</p>
<p><a href="/reports/failures.csv?{query}">导出失败原因 CSV</a> · <a href="/reports/failure-details.csv?{query}">导出全部失败地址明细 CSV</a></p><div class="table-wrap"><table><thead><tr><th>事件</th><th>SMTP 返回码</th><th>邮件数</th><th>最近时间</th><th>处理建议</th><th>地址明细</th></tr></thead><tbody>{failures}</tbody></table></div></section>'''.format(
        start=first.isoformat(), end=last.isoformat(), query=query, summary=summary, headings=headings,
        interval=interval, trend_title=trend_title, trend_detail=trend_detail, trend_links=trend_links,
        trend=trend,
        presets=presets,
        days=day_rows or '<tr><td colspan="7">暂无记录</td></tr>',
        months=month_rows or '<tr><td colspan="7">暂无记录</td></tr>',
        years=year_rows or '<tr><td colspan="7">暂无记录</td></tr>',
        devices=device_rows or '<tr><td colspan="3">该日期范围内没有跟踪请求</td></tr>',
        senders=sender_rows or '<tr><td colspan="7">暂无记录</td></tr>',
        batches=batch_rows or '<tr><td colspan="7">暂无记录</td></tr>',
        failures=failure_rows or '<tr><td colspan="6">该日期范围内没有失败事件</td></tr>')
    return page("统计报表", content, user)


EVENT_LABELS = {"attempt": "提交尝试", "submitted": "SMTP 已接受", "open": "观测到打开", "click": "观测到点击", "retry": "等待重试",
                "failed": "发送失败", "needs_review": "需人工核对", "bounce": "检测到退信", "reply": "检测到回复",
                "ses_delivery": "SES 已投递至收件方服务器", "complaint": "SES 投诉"}
DEVICE_LABELS = {"mobile": "手机", "tablet": "平板", "desktop": "电脑", "unknown": "未知"}


def event_suggestion(kind, code):
    if kind == "needs_review":
        return "先核对发件箱及收件状态，避免重复发送。"
    if kind == "retry":
        return "系统将按计划重试；请留意后续记录。"
    if kind == "failed":
        if code == 535:
            return "检查发件授权或应用密码。"
        if code == 550:
            return "核对收件地址和服务器拒收原因。"
        return "查看 SMTP 返回信息，修正后再创建新批次。"
    return ""


def dashboard(error="", user="__legacy_admin__"):
    with connect(DB_PATH) as db:
        batches = db.execute("SELECT * FROM batches WHERE owner_email=? ORDER BY id DESC LIMIT 50", (user,)).fetchall()
        task_counts = db.execute("""SELECT COUNT(*) AS total,
            SUM(source_kind='template') AS template,
            SUM(source_kind='upload') AS upload
            FROM batches WHERE owner_email=?""", (user,)).fetchone()
        summary_rows = db.execute("""SELECT m.batch_id,COUNT(*) AS total,
            SUM(m.status='queued') AS queued, SUM(m.submitted_at IS NOT NULL) AS submitted,
            SUM(m.opened_at IS NOT NULL) AS opened, SUM(m.clicked_at IS NOT NULL) AS clicked,
            SUM(m.status IN ('failed','needs_review')) AS failed,
            SUM(m.status='suppressed') AS suppressed,
            SUM(m.replied_at IS NOT NULL) AS replied, SUM(m.bounced_at IS NOT NULL) AS bounced
            FROM messages m JOIN batches b ON b.id=m.batch_id
            WHERE b.owner_email=? GROUP BY m.batch_id""", (user,)).fetchall()
        batch_summaries = {row["batch_id"]: dict(row) for row in summary_rows}
        suppressions = db.execute("""SELECT recipient_email,created_at FROM suppressions
                                   WHERE owner_email IN (?, '*') ORDER BY created_at DESC LIMIT 10""", (user,)).fetchall()
        suppression_count = db.execute("SELECT COUNT(*) AS n FROM suppressions WHERE owner_email IN (?, '*')", (user,)).fetchone()["n"]
        cards = []
        for batch in batches:
            stats = batch_summaries.get(batch["id"], {"total": 0, "submitted": 0, "failed": 0})
            cards.append('''<a class="batch-row" href="/batches/{id}"><div><span class="batch-name">{name}</span><span class="muted">{source} · 创建于 {created}</span></div><div class="batch-facts"><span class="pill {state}">{state_label}</span><span>{total} 封</span><span>已提交 {submitted}</span><span>失败 {failed}</span></div></a>'''.format(
                id=batch["id"], name=h(batch["name"]), created=local_time(batch["created_at"]),
                source="模板群发" if batch["source_kind"] == "template" else "表格批量发送",
                state=h(batch["state"]), state_label=STATE.get(batch["state"], batch["state"]), **stats))
    alert = '<div class="alert">{}</div>'.format(h(error).replace("\n", "<br>")) if error else ""
    account = mailbox_settings(DB_PATH, user, SETTINGS)
    ready = bool(account and all(account.get(k) for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM")))
    status = '<span class="ready">● 发件账号已配置：{}</span>'.format(h(account["SMTP_FROM"])) if ready else '<span class="not-ready">● 尚未配置发件账号；可先导入预览</span>'
    content = '''<section class="hero dashboard-hero"><div class="hero-copy"><div class="eyebrow">WISMAIL / 工作台</div><h1>邮件发送工作台</h1><p>准备名单与内容，创建发送任务，跟踪每一封邮件的结果。</p>
<div class="hero-actions"><a class="hero-primary" href="#upload">表格批量发送 <span aria-hidden="true">↗</span></a><a class="hero-secondary" href="/campaigns">创建模板群发 <span aria-hidden="true">→</span></a></div></div>
<div class="hero-route" aria-hidden="true"><span>准备内容</span><span>检查邮件</span><span>跟踪结果</span></div></section>
{alert}<section class="overview-metrics" aria-label="发送概况">
<a class="overview-metric" href="/tasks"><span>邮件任务</span><strong>{task_total}</strong><small>查看全部任务 →</small></a>
<a class="overview-metric" href="/tasks?source=template"><span>模板群发</span><strong>{template_total}</strong><small>按模板创建的任务</small></a>
<a class="overview-metric" href="/tasks?source=upload"><span>表格批量发送</span><strong>{upload_total}</strong><small>保留原有上传流程</small></a>
<a class="overview-metric" href="/reports"><span>SMTP 已接受</span><strong>{submitted_total}</strong><small>失败或需核对 {failed_total} 封</small></a>
</section>
<div class="section-heading upload-heading"><div><div class="eyebrow">上传并检查</div><h2>表格批量发送</h2></div><span class="muted">每行一封邮件，检查后再启动</span></div>
<div class="two-col upload-grid"><section class="panel" id="upload"><div class="panel-title"><span class="step">01</span><h2>上传表格并发送</h2></div><p class="muted">每行填写收件邮箱、邮件主题、邮件正文。支持 .xlsx 和 UTF-8 .csv，单批最多 1000 封。</p>
<a class="text-link" href="/template.xlsx">下载 Excel 模板 ↗</a>
<form method="post" action="/upload" enctype="multipart/form-data">{csrf}
<label for="name">批次名称</label><input id="name" name="name" maxlength="120" placeholder="例如：11 月德国客户报价跟进" required>
<label for="file">已填好的邮件文件</label><input id="file" name="file" type="file" accept=".xlsx,.csv" required>
<button class="button" type="submit">上传并检查</button></form></section>
<section class="panel side"><div class="panel-title"><span class="step">02</span><h2>检查后再发送</h2></div><ol class="process"><li>检查邮箱、主题、正文和重复邮件</li><li>逐封预览，设置开始时间与发送间隔</li><li>启动后查看提交、失败、退信和回复</li></ol><div class="config">{status}<small>每日上限 {limit} 封，每小时上限 {hourly} 封，最短发送间隔 {interval} 秒。退信和回复需要配置 IMAP。</small></div></section></div>
<section class="panel overview-actions"><div class="section-heading"><h2>其他常用入口</h2><span class="muted">管理发送前后的工作</span></div>
<div class="overview-links"><a href="/contacts"><strong>管理联系人</strong><span>导入、分类与发送状态</span></a>
<a href="/templates"><strong>管理邮件模板</strong><span>编辑内容与版本</span></a>
<a href="/campaigns"><strong>创建模板群发</strong><span>选择联系人和模板</span></a>
<a href="/tasks"><strong>查看发送任务</strong><span>筛选、跟踪和处理结果</span></a></div></section>
<section class="list-section"><div class="section-heading"><h2>发送批次</h2><span class="muted">最近 50 个</span></div><div class="batch-list">{batches}</div></section>
<section class="panel suppression"><div><div class="eyebrow">发送保护</div><h2>不再联系名单 <small>共 {suppression_count} 个</small></h2><p class="muted">客户要求停止联系时，先将邮箱加入这里。已排队但未发送的邮件也会被跳过。</p></div>
<div><form method="post" action="/suppressions">{csrf}<label for="suppression-email">添加邮箱</label><div class="inline-form"><input id="suppression-email" type="email" name="email" placeholder="buyer@example.com" required><button class="button" type="submit">加入名单</button></div></form><p><a href="/suppressions">查看与管理全部地址</a></p>
<div class="suppression-list">{suppressions}</div></div></section>'''.format(
        alert=alert, csrf=csrf(user), status=status, limit=h(SETTINGS["DAILY_LIMIT"]),
        task_total=task_counts["total"], template_total=task_counts["template"] or 0,
        upload_total=task_counts["upload"] or 0,
        submitted_total=sum(row["submitted"] or 0 for row in summary_rows),
        failed_total=sum(row["failed"] or 0 for row in summary_rows),
        interval=h(SETTINGS["MIN_INTERVAL_SECONDS"]), hourly=h(SETTINGS["HOURLY_LIMIT"]),
        batches="".join(cards) if cards else '<div class="empty">还没有发送批次。下载模板，填好第一批邮件后上传。</div>',
        suppression_count=suppression_count,
        suppressions="".join('<div><span>{}</span><small>{}</small></div>'.format(h(x["recipient_email"]), local_time(x["created_at"])) for x in suppressions) if suppressions else '<p class="muted">名单为空</p>')
    return page("发送批次", content, user)


def tasks_page(user, source="", state="", search="", page_number=1):
    source = source if source in ("upload", "template") else ""
    state = state if state in STATE else ""
    search = str(search or "").strip()[:100]
    where = " FROM batches WHERE owner_email=?"
    params = [user]
    if source:
        where += " AND source_kind=?"
        params.append(source)
    if state:
        where += " AND state=?"
        params.append(state)
    if search:
        where += " AND name LIKE ? ESCAPE '!'"
        params.append(contains_pattern(search))
    with connect(DB_PATH) as db:
        total = db.execute("SELECT COUNT(*)" + where, params).fetchone()[0]
        page_number, pages, offset = page_window(total, page_number, 100)
        batches = db.execute("SELECT *" + where + " ORDER BY id DESC LIMIT 100 OFFSET ?",
                             params + [offset]).fetchall()
        summaries = summaries_for(db, [batch["id"] for batch in batches])
    rows = []
    for batch in batches:
        summary = summaries.get(batch["id"], {})
        total_messages = summary.get("total", 0)
        processed = summary.get("processed", 0) or 0
        percent = round(100 * processed / total_messages) if total_messages else 0
        action = ''
        if batch["state"] in ("active", "paused"):
            operation = "pause" if batch["state"] == "active" else "resume"
            label = "暂停" if operation == "pause" else "继续"
            action = '''<form method="post" action="/batches/{id}/{operation}">{csrf}
<button class="task-inline-action" type="submit" aria-label="{label}任务：{name}">{label}</button></form>'''.format(
                id=batch["id"], operation=operation, csrf=csrf(user),
                label=label, name=h(batch["name"]))
        rows.append('''<tr><td><a href="/batches/{id}">{name}</a></td><td>{source}</td>
<td><span class="pill {state}">{state_label}</span></td><td>{total}</td>
<td><div class="task-progress"><span>{processed}/{total} · {percent}%</span><progress value="{processed}" max="{maximum}">{percent}%</progress></div></td><td>{submitted}</td>
<td>{failed}</td><td>{created}</td><td><div class="task-row-actions"><a href="/batches/{id}">查看详情</a>{action}</div></td></tr>'''.format(
            id=batch["id"], name=h(batch["name"]),
            source="模板群发" if batch["source_kind"] == "template" else "表格批量发送",
            state=h(batch["state"]), state_label=h(STATE.get(batch["state"], batch["state"])),
            total=total_messages, processed=processed, percent=percent, maximum=max(total_messages, 1),
            submitted=summary.get("submitted", 0),
            failed=summary.get("failed", 0), created=local_time(batch["created_at"]),
            action=action))
    source_options = ''.join('<option value="{value}" {selected}>{label}</option>'.format(
        value=value, selected="selected" if source == value else "", label=label)
        for value, label in (("", "全部来源"), ("template", "模板群发"), ("upload", "表格批量发送")))
    state_options = ''.join('<option value="{value}" {selected}>{label}</option>'.format(
        value=value, selected="selected" if state == value else "", label=label)
        for value, label in (("", "全部状态"),) + tuple(STATE.items()))
    def page_link(number, label):
        query = urlencode({"source": source, "state": state, "q": search, "page": number})
        return '<a href="/tasks?{}">{}</a>'.format(h(query), label)
    previous_link = page_link(page_number - 1, "上一页") if page_number > 1 else '<span>上一页</span>'
    next_link = page_link(page_number + 1, "下一页") if page_number < pages else '<span>下一页</span>'
    content = '''<section class="workspace-page-head"><div><h1>邮件任务管理</h1><p class="muted">两种创建方式共用发送队列、账号限额、禁发名单和逐封结果。</p></div>
<div class="workspace-page-actions"><a class="button secondary" href="/#upload">新建表格批量发送</a>
<a class="button" href="/campaigns">创建模板群发</a></div></section>
<section class="panel"><h2>任务列表</h2><form class="task-filter" method="get" action="/tasks">
<label>来源<select name="source">{source_options}</select></label><label>状态<select name="state">{state_options}</select></label>
<label>任务名称<input name="q" value="{search}" placeholder="搜索任务名称"></label><button class="button" type="submit">查询</button></form>
<div class="table-wrap"><table><thead><tr><th>任务名称</th><th>来源</th><th>状态</th><th>总邮件</th><th>已处理进度</th>
<th>已提交</th><th>失败/需核对</th><th>创建时间</th><th>操作</th></tr></thead>
<tbody>{rows}</tbody></table></div><div class="task-pagination"><p class="muted">共 {total} 条 · 第 {page_number}/{pages} 页。已提交仅表示 SMTP 接受。</p>
<nav aria-label="任务列表翻页">{previous_link}{next_link}</nav></div></section>'''.format(
        source_options=source_options, state_options=state_options, search=h(search),
        rows="".join(rows) if rows else '<tr><td colspan="9">暂无符合条件的任务</td></tr>',
        total=total, page_number=page_number, pages=pages,
        previous_link=previous_link, next_link=next_link)
    return page("邮件任务管理", content, user)


def suppressions_page(user, search="", error="", page_number=1):
    search = str(search or "")[:100].strip().lower()
    with connect(DB_PATH) as db:
        count = db.execute("SELECT count(*) FROM suppressions WHERE owner_email IN (?, '*')", (user,)).fetchone()[0]
        filtered_count = db.execute("""SELECT count(*) FROM suppressions
                                       WHERE owner_email IN (?, '*') AND instr(recipient_email,?)>0""",
                                    (user, search)).fetchone()[0]
        page_number, pages, offset = page_window(filtered_count, page_number, 200)
        rows = db.execute("""SELECT owner_email,recipient_email,reason,created_at FROM suppressions
                             WHERE owner_email IN (?, '*') AND instr(recipient_email,?)>0
                             ORDER BY created_at DESC, owner_email, recipient_email LIMIT ? OFFSET ?""",
                          (user, search, 200, offset)).fetchall()
    items = ''.join('''<tr><td>{email}</td><td>{scope}</td><td>{reason}</td><td>{time}</td><td>{action}</td></tr>'''.format(
        email=h(row["recipient_email"]), scope="全局" if row["owner_email"] == "*" else "本账号",
        reason=h(row["reason"]), time=h(local_time(row["created_at"])),
        action=('''<form method="post" action="/suppressions/remove" onsubmit="return confirm('移除手动名单？已禁止发送的联系人及排队邮件不会自动恢复。')">{csrf}<input type="hidden" name="email" value="{email}"><button type="submit">移除手动项</button></form>'''.format(
            csrf=csrf(user), email=h(row["recipient_email"])) if row["owner_email"] == user and row["reason"] == "手动添加" else "不可移除")
    ) for row in rows)
    alert = '<div class="alert">{}</div>'.format(h(error)) if error else ""
    def page_link(number, label):
        return '<a href="/suppressions?{}">{}</a>'.format(h(urlencode({"q": search, "page": number})), label)
    previous_link = page_link(page_number - 1, "上一页") if page_number > 1 else '<span>上一页</span>'
    next_link = page_link(page_number + 1, "下一页") if page_number < pages else '<span>下一页</span>'
    content = '''<section class="workspace-page-head"><div><h1>不再联系名单</h1><p class="muted">本账号及全局共 {count} 个禁发地址。</p></div></section><section class="panel">{alert}
<p class="muted">显示本账号及全局禁发地址。只能移除本账号手动添加的项目；移除后，联系人退订、投诉、无效状态和已拦截的邮件不会自动恢复。</p>
<form method="get" action="/suppressions"><label>搜索邮箱<input name="q" value="{search}"></label><button class="button" type="submit">搜索</button></form>
<p><a href="/suppressions/export.csv">导出全部名单 CSV</a></p></section>
<section class="panel"><div class="table-wrap"><table><thead><tr><th>邮箱</th><th>范围</th><th>原因</th><th>加入时间</th><th>操作</th></tr></thead><tbody>{items}</tbody></table></div>
<div class="task-pagination"><p class="muted">符合条件 {filtered_count} 个 · 第 {page_number}/{pages} 页 · 每页 200 条；导出包含全部。</p>
<nav aria-label="不再联系名单翻页">{previous_link}{next_link}</nav></div></section>'''.format(
        count=count, alert=alert, search=h(search), items=items or '<tr><td colspan="5">没有匹配地址</td></tr>',
        filtered_count=filtered_count, page_number=page_number, pages=pages,
        previous_link=previous_link, next_link=next_link)
    return page("不再联系名单", content, user)


def contacts_page(user, error="", search="", status="", category="", recycle=False, notice="", page_number=1,
                  saved_state=""):
    search = str(search or "").strip()[:100]
    where = " FROM contacts c WHERE c.owner_email=? AND c.deleted_at IS {}".format(
        "NOT NULL" if recycle else "NULL")
    params = [user]
    if search:
        where += " AND (c.email LIKE ? ESCAPE '!' OR c.name LIKE ? ESCAPE '!')"
        params += [contains_pattern(search)] * 2
    if status:
        where += " AND c.status=?"
        params.append(status)
    if category:
        where += " AND EXISTS (SELECT 1 FROM contact_category_links l JOIN contact_categories g ON g.id=l.category_id WHERE l.contact_id=c.id AND g.owner_email=? AND g.name=?)"
        params += [user, category]
    with connect(DB_PATH) as db:
        filtered_count = db.execute("SELECT COUNT(*)" + where, params).fetchone()[0]
        page_number, pages, offset = page_window(filtered_count, page_number, 200)
        rows = db.execute("""SELECT c.*, (SELECT email FROM contacts p WHERE p.id=c.merged_into_contact_id) AS merged_to_email,
                           EXISTS(SELECT 1 FROM suppressions s WHERE s.recipient_email=c.email
                                  AND s.owner_email IN (c.owner_email, '*')) AS suppressed,
                           (SELECT group_concat(g.name, ', ') FROM contact_category_links l JOIN contact_categories g
                            ON g.id=l.category_id WHERE l.contact_id=c.id) AS categories""" + where +
                          " ORDER BY c.id DESC LIMIT 200 OFFSET ?", params + [offset]).fetchall()
        categories = db.execute("""SELECT g.id,g.name,
                                    (SELECT COUNT(*) FROM contact_category_links l JOIN contacts c ON c.id=l.contact_id
                                     WHERE l.category_id=g.id AND c.owner_email=g.owner_email
                                       AND c.deleted_at IS NULL) AS members,
                                    (SELECT COUNT(*) FROM contact_category_links l JOIN contacts c ON c.id=l.contact_id
                                     WHERE l.category_id=g.id AND c.owner_email=g.owner_email
                                       AND c.deleted_at IS NOT NULL) AS archived
                                    FROM contact_categories g
                                   WHERE g.owner_email=? ORDER BY g.name""", (user,)).fetchall()
        totals = db.execute("""SELECT COUNT(*) AS total,
                              SUM(CASE WHEN deleted_at IS NOT NULL THEN 1 ELSE 0 END) AS archived
                              FROM contacts WHERE owner_email=?""", (user,)).fetchone()
        archived_count = totals["archived"] or 0
        count = totals["total"] - archived_count
        feedback_imports = db.execute("""SELECT source_name,row_count,created_at FROM provider_feedback_imports
                                         WHERE owner_email=? ORDER BY id DESC LIMIT 5""", (user,)).fetchall()
    options = ''.join('<option value="{0}" {1}>{0}</option>'.format(h(x["name"]), 'selected' if x["name"] == category else '') for x in categories)
    category_options = ''.join('<option value="{}">{}</option>'.format(x["id"], h(x["name"])) for x in categories)
    contact_options = ''.join('<option value="{}">{}</option>'.format(x["id"], h(x["email"])) for x in rows if not recycle)
    if not contact_options:
        contact_options = '<option value="" selected disabled>暂无可调整联系人，请先添加或导入联系人</option>'
    if not category_options:
        category_options = '<option value="" selected disabled>暂无分类，请先创建分类</option>'
    assign_disabled = ' disabled' if not rows or not categories or recycle else ''
    category_rows = ''.join('''<tr><td>{name}</td><td>{members}{archived}</td><td><form method="post" action="/contacts/categories/rename">{csrf}<input type="hidden" name="id" value="{id}"><input name="name" value="{name}" maxlength="80" required><button type="submit">重命名</button></form><form method="post" action="/contacts/categories/delete">{csrf}<input type="hidden" name="id" value="{id}"><button type="submit" onclick="return confirm('删除分类会移除联系人的这个分类。确定删除？')">删除</button></form></td></tr>'''.format(
        name=h(x["name"]), members=x["members"],
        archived=' <small class="muted">（回收站 {}）</small>'.format(x["archived"]) if x["archived"] else '',
        csrf=csrf(user), id=x["id"]) for x in categories)
    items = []
    for row in rows:
        if recycle and row["merged_into_contact_id"]:
            actions = '已合并至 ' + h(row["merged_to_email"])
        elif recycle:
            actions = '''<form method="post" action="/contacts/restore">{csrf}<input type="hidden" name="id" value="{id}"><button type="submit">恢复到列表</button></form>'''.format(
                csrf=csrf(user), id=row["id"])
        else:
            actions = '''<form method="post" action="/contacts/status">{csrf}<input type="hidden" name="id" value="{id}"><select name="status" aria-label="停止发送原因"><option value="unsubscribed">退订</option><option value="complained">投诉</option><option value="invalid">无效地址</option></select><button type="submit">停止发送</button></form>'''.format(
                csrf=csrf(user), id=row["id"])
            if row["status"] == "unsubscribed" and row["status_reason"] == "手动添加" and not row["suppressed"]:
                actions += '''<form method="post" action="/contacts/reactivate" onsubmit="return confirm('已确认此联系人同意接收邮件？恢复可发送不会恢复已拦截的邮件。')">{csrf}<input type="hidden" name="id" value="{id}"><button type="submit">恢复可发送</button></form>'''.format(
                    csrf=csrf(user), id=row["id"])
            actions += '''<form method="post" action="/contacts/delete">{csrf}<input type="hidden" name="id" value="{id}"><button type="submit">回收</button></form>'''.format(
                csrf=csrf(user), id=row["id"])
        reason = '<small class="contact-status-reason">{}</small>'.format(h(row["status_reason"])) if row["status_reason"] else ''
        items.append('<tr><td>{email}</td><td>{name}</td><td>{categories}</td><td><span class="contact-status">{status}</span>{reason}</td><td><div class="contact-row-actions">{actions}</div></td></tr>'.format(
            email=h(row["email"]), name=h(row["name"]), categories=h(row["categories"] or ""),
            status=h(CONTACT_STATUS.get(row["status"], row["status"])), reason=reason, actions=actions))
    alert = '<div class="alert">{}</div>'.format(h(error)) if error else ''
    success = '<div class="alert">{}</div>'.format(h(notice)) if notice else ''
    save_message = {"active": "联系人已保存，下面是该邮箱的记录。",
                    "archived": "联系人资料已保存，但这个邮箱此前在回收站。点击“恢复到列表”后可在普通列表查看；原有退订、投诉或无效状态会保留。",
                    "merged": "联系人资料已保存，但这个邮箱此前已合并至另一联系人，无法单独恢复；请在回收站查看合并记录。"}.get(saved_state, "")
    save_notice = '<p class="contact-save-notice" role="status">{}</p>'.format(h(save_message)) if save_message else ''
    history = ''.join('<li>{} · {} 条 · {}</li>'.format(h(row["source_name"]), row["row_count"],
                      local_time(row["created_at"])) for row in feedback_imports)
    def contact_page_link(number, label):
        query = urlencode({"q": search, "status": status, "category": category,
                           "recycle": "1" if recycle else "", "page": number})
        return '<a href="/contacts?{}">{}</a>'.format(h(query), label)
    previous_link = contact_page_link(page_number - 1, "上一页") if page_number > 1 else '<span>上一页</span>'
    next_link = contact_page_link(page_number + 1, "下一页") if page_number < pages else '<span>下一页</span>'
    content = '''<section class="workspace-page-head"><div><h1>联系人分类管理</h1>
<p class="muted">联系人列表 {count} 位，回收站 {archived_count} 位。按分类准备受众，并持续维护退订与无效地址状态。</p></div></section>
<nav class="workspace-section-nav" aria-label="联系人页面分区"><a href="#contact-list">联系人列表</a><a href="#contact-categories">分类管理</a><a href="#contact-import">添加与导入</a><a href="#contact-feedback">发送保护</a><a href="#contact-merge">合并联系人</a></nav>
<section class="panel" id="contact-import"><h2>添加与导入</h2>{alert}
<p class="muted">同一邮箱会更新原有资料；如果原记录在回收站，保存后会引导你恢复到列表。移除“不再联系名单”记录不会自动取消已退订状态。</p>
<div class="two-col"><form method="post" action="/contacts/add">{csrf}<h2>添加联系人</h2><label>邮箱</label><input type="email" name="email" required><label>姓名</label><input name="name"><label>分类（逗号分隔）</label><input name="categories"><button class="button" type="submit">保存</button></form>
<form method="post" action="/contacts/import" enctype="multipart/form-data">{csrf}<h2>导入联系人</h2><p>CSV 或 XLSX：邮箱、姓名、性别、生日、手机、地区、分类、变量1至变量10。同一文件的重复邮箱会合并互补资料；相同字段内容冲突时拒绝整份文件。</p><input type="file" name="file" accept=".csv,.xlsx" required><button class="button" type="submit">导入并合并</button></form></div></section>
<section class="panel" id="contact-feedback"><h2>导入投诉与无效地址反馈</h2>{success}<p class="muted">仅上传已核对来源的 UTF-8 CSV。表头为「邮箱,类型」，类型填「投诉」或「无效地址」；整份文件校验通过后才会更新。会停止该账号对这些地址的排队发送，同一文件重复上传不会重复处理。</p>
<form method="post" action="/contacts/feedback/import" enctype="multipart/form-data" onsubmit="return confirm('确认反馈文件来源可信，并停止向其中地址发送？')">{csrf}<label>反馈来源<input name="source_name" maxlength="80" placeholder="例如：邮件服务商后台导出" required></label><label>反馈 CSV<input type="file" name="file" accept=".csv" required></label><button class="button" type="submit">确认并导入</button></form>
<h3>最近导入</h3><ul>{feedback_history}</ul></section>
<section class="panel" id="contact-list"><h2>联系人列表</h2>{save_notice}<form method="get" action="/contacts">{recycle_input}<input name="q" value="{search}" placeholder="搜索邮箱或姓名"><select name="status"><option value="">全部状态</option><option value="subscribed" {subscribed}>可发送</option><option value="unsubscribed" {unsubscribed}>退订</option><option value="complained" {complained}>投诉</option><option value="invalid" {invalid}>无效</option></select><select name="category"><option value="">全部分类</option>{options}</select><button type="submit">筛选</button></form>
<p><a href="/contacts/export.csv">导出全部联系人 CSV</a> · <a href="/contacts?recycle=1#contact-list">回收站（{archived_count}）</a></p><div class="table-wrap"><table class="contact-table"><thead><tr><th>邮箱</th><th>姓名</th><th>分类</th><th>状态</th><th>操作</th></tr></thead><tbody>{items}</tbody></table></div>
<div class="task-pagination"><p class="muted">符合条件 {filtered_count} 人 · 第 {page_number}/{pages} 页</p><nav aria-label="联系人列表翻页">{previous_link}{next_link}</nav></div></section>
<section class="panel" id="contact-categories"><h2>分类管理</h2><p class="muted">联系人数量不含回收站；仍在回收站的成员单独标注。</p><form method="post" action="/contacts/categories/create">{csrf}<label>新分类名称<input name="name" maxlength="80" required></label><button class="button" type="submit">创建分类</button></form>
<div class="table-wrap"><table><thead><tr><th>分类</th><th>联系人</th><th>操作</th></tr></thead><tbody>{category_rows}</tbody></table></div>
<h3>调整联系人分类</h3><p class="muted">下方联系人来自当前筛选结果的当前页（最多 200 人）。移除分类不会改变退订、投诉或无效状态。</p><form method="post" action="/contacts/categories/assign">{csrf}<label>联系人<select name="contact_id" required{assign_disabled}>{contact_options}</select></label><label>分类<select name="category_id" required{assign_disabled}>{category_options}</select></label><label>操作<select name="action"{assign_disabled}><option value="add">添加</option><option value="remove">移除</option></select></label><button class="button" type="submit"{assign_disabled}>保存</button></form></section>
<section class="panel" id="contact-merge"><h2>合并两个邮箱的联系人</h2><p>主联系人保留邮箱与已有资料，空字段从次联系人补齐，分类合并；较严格的退订、投诉或无效状态会保留。次联系人归档并保留原记录，无法直接恢复或自动拆分。</p>
<form method="post" action="/contacts/merge" onsubmit="return confirm('确认将次联系人归档并合并到主联系人？此操作不能自动拆分。')">{csrf}<label>主联系人邮箱<input type="email" name="primary_email" required></label><label>次联系人邮箱<input type="email" name="secondary_email" required></label><button class="button" type="submit">确认合并</button></form></section>'''.format(
        count=count, archived_count=archived_count, alert=alert, success=success, save_notice=save_notice,
        feedback_history=history or '<li>尚无导入记录</li>',
        csrf=csrf(user), search=h(search), options=options,
        recycle_input='<input type="hidden" name="recycle" value="1">' if recycle else '',
        filtered_count=filtered_count, page_number=page_number, pages=pages,
        previous_link=previous_link, next_link=next_link,
        category_options=category_options, contact_options=contact_options,
        assign_disabled=assign_disabled,
        category_rows=category_rows or '<tr><td colspan="3">还没有分类。</td></tr>',
        items=''.join(items) or '<tr><td colspan="5">暂无联系人</td></tr>',
        **{key: 'selected' if status == key else '' for key in ('subscribed', 'unsubscribed', 'complained', 'invalid')})
    return page("联系人", content, user)


def automations_page(user, error="", state=""):
    with connect(DB_PATH) as db:
        rules = db.execute("""SELECT r.*, (SELECT COUNT(*) FROM automation_runs a WHERE a.rule_id=r.id) AS runs
                              FROM automation_rules r WHERE r.owner_email=? ORDER BY r.id DESC""", (user,)).fetchall()
        recent = db.execute("""SELECT a.applied_at,r.event_kind,r.category_name,c.email
                               FROM automation_runs a JOIN automation_rules r ON r.id=a.rule_id
                               JOIN contacts c ON c.id=a.contact_id
                               WHERE r.owner_email=? ORDER BY a.applied_at DESC LIMIT 20""", (user,)).fetchall()
        templates = db.execute("SELECT id,name FROM templates WHERE owner_email=? ORDER BY name,id", (user,)).fetchall()
        categories = db.execute("SELECT name FROM contact_categories WHERE owner_email=? ORDER BY name", (user,)).fetchall()
        scheduled = db.execute("""SELECT r.*, (SELECT COUNT(*) FROM scheduled_runs s WHERE s.rule_id=r.id) AS runs
                                  FROM scheduled_rules r WHERE r.owner_email=? ORDER BY r.id DESC""", (user,)).fetchall()
        scheduled_recent = db.execute("""SELECT s.created_at,s.batch_id,s.detail,c.email FROM scheduled_runs s
                                        JOIN scheduled_rules r ON r.id=s.rule_id JOIN contacts c ON c.id=s.contact_id
                                        WHERE r.owner_email=? ORDER BY s.created_at DESC LIMIT 20""", (user,)).fetchall()
        draft_events = db.execute("""SELECT d.created_at,d.status,d.detail,d.batch_id,c.email
                                     FROM automation_drafts d JOIN automation_rules r ON r.id=d.rule_id
                                     JOIN contacts c ON c.id=d.contact_id WHERE r.owner_email=?
                                     ORDER BY d.created_at DESC LIMIT 20""", (user,)).fetchall()
    state = state if state in ("enabled", "paused") else ""
    rule_count = len(rules) + len(scheduled)
    enabled_count = sum(bool(row["enabled"]) for row in rules) + sum(bool(row["enabled"]) for row in scheduled)
    if state:
        expected = state == "enabled"
        rules = [row for row in rules if bool(row["enabled"]) == expected]
        scheduled = [row for row in scheduled if bool(row["enabled"]) == expected]
    options = ''.join('<option value="{}">{}</option>'.format(kind, h(label))
                      for kind, label in AUTOMATION_EVENTS.items())
    template_names = {row["id"]: row["name"] for row in templates}
    template_options = ''.join('<option value="{}">{}</option>'.format(row["id"], h(row["name"])) for row in templates)
    category_options = ''.join('<option value="{0}">{0}</option>'.format(h(row["name"])) for row in categories)
    schedule_options = ''.join('<option value="{}">{}</option>'.format(kind, h(label)) for kind, label in SCHEDULE_KINDS.items())
    scheduled_rows = ''.join('''<tr><td>{kind}</td><td>{date}</td><td>{category}</td><td>{template}</td><td>{state}</td><td>{runs}</td><td>
<form method="post" action="/automations/scheduled/toggle">{csrf}<input type="hidden" name="id" value="{id}"><input type="hidden" name="enabled" value="{next_state}"><button type="submit">{toggle}</button></form>
<form method="post" action="/automations/scheduled/delete">{csrf}<input type="hidden" name="id" value="{id}"><button type="submit" onclick="return confirm('删除规则不会删除已生成的草稿。确定删除？')">删除</button></form></td></tr>'''.format(
        kind=h(SCHEDULE_KINDS[row["kind"]]), date=h(row["schedule_value"]), category=h(row["target_category"]),
        template=h(template_names.get(row["template_id"], "模板已不存在")),
        state="启用" if row["enabled"] else "暂停", runs=row["runs"], csrf=csrf(user), id=row["id"],
        next_state="0" if row["enabled"] else "1", toggle="暂停" if row["enabled"] else "启用") for row in scheduled)
    scheduled_history = ''.join('<tr><td>{}</td><td>{}</td><td>{}</td></tr>'.format(
        local_time(row["created_at"]), h(row["email"]),
        '<a href="/batches/{}">查看待确认草稿</a>'.format(row["batch_id"]) if row["batch_id"]
        else '未生成：' + h(row["detail"])) for row in scheduled_recent)
    rows = ''.join('''<tr><td>{event}</td><td>{category}</td><td>{template}</td><td>{state}</td><td>{runs}</td><td>
<form method="post" action="/automations/toggle">{csrf}<input type="hidden" name="id" value="{id}"><input type="hidden" name="enabled" value="{next_state}"><button type="submit">{toggle}</button></form>
<form method="post" action="/automations/delete">{csrf}<input type="hidden" name="id" value="{id}"><button type="submit" onclick="return confirm('删除规则不会移除已添加的联系人分类。确定删除？')">删除</button></form></td></tr>'''.format(
        event=h(AUTOMATION_EVENTS[row["event_kind"]]), category=h(row["category_name"]),
        template=h(template_names.get(row["followup_template_id"],
                                      "模板已不存在" if row["followup_template_id"] else "仅分类")),
        state="启用" if row["enabled"] else "暂停", runs=row["runs"], csrf=csrf(user), id=row["id"],
        next_state="0" if row["enabled"] else "1", toggle="暂停" if row["enabled"] else "启用") for row in rules)
    history = ''.join('<tr><td>{}</td><td>{}</td><td>{}</td></tr>'.format(
        local_time(row["applied_at"]), h(AUTOMATION_EVENTS[row["event_kind"]]),
        h(row["email"] + " → " + row["category_name"])) for row in recent)
    draft_rows = ''.join('<tr><td>{}</td><td>{}</td><td>{}</td></tr>'.format(
        local_time(row["created_at"]), h(row["email"]),
        '<a href="/batches/{}">查看待确认草稿</a>'.format(row["batch_id"]) if row["batch_id"]
        else '未生成：' + h(row["detail"])) for row in draft_events)
    alert = '<div class="alert">{}</div>'.format(h(error)) if error else ''
    content = '''<section class="workspace-page-head"><div><h1>触发器与自动化</h1>
<p class="muted">通过行为或日期生成待确认草稿，再由人工核对后启动。</p></div></section>
<nav class="workspace-section-nav" aria-label="自动化页面分区"><a href="#behavior-rules">行为规则</a><a href="#behavior-history">触发记录</a><a href="#scheduled-rules">定时规则</a><a href="#scheduled-history">定时记录</a></nav>
<section class="panel automation-overview"><div><strong>{rule_count}</strong><span>规则总数</span></div><div><strong>{enabled_count}</strong><span>启用中</span></div><div><strong>{paused_count}</strong><span>已暂停</span></div></section>
<nav class="automation-filters" aria-label="规则状态筛选"><a href="/automations" {all_current}>全部</a><a href="/automations?state=enabled" {enabled_current}>启用中</a><a href="/automations?state=paused" {paused_current}>已暂停</a></nav>
<section class="panel" id="behavior-rules"><h2>行为规则</h2>{alert}
<p>新发生的打开、点击、退订或生日事件可以给联系人加分类。打开、点击和生日还能生成使用所选模板的单人待确认草稿；须人工检查并启动，不会自动发送。</p>
<p class="muted">生日按服务器设置的时区每天检查，同一联系人每年每条规则最多生成一次；生日规则必须选择模板。2 月 29 日只在闰年触发。打开和点击可能由代理或安全扫描触发；退订会停止排队邮件，也不能生成后续草稿。</p>
<form method="post" action="/automations/add">{csrf}<div class="campaign-grid"><label>触发行为<select name="event_kind" required>{options}</select></label><label>添加到分类<input name="category_name" maxlength="80" required placeholder="例如：点击过产品邮件"></label><label>后续草稿模板（可选）<select name="followup_template_id"><option value="">不生成草稿</option>{template_options}</select></label></div><button class="button" type="submit">创建规则</button></form></section>
<section class="list-section"><h2>我的规则</h2><div class="table-wrap"><table><thead><tr><th>触发行为</th><th>添加分类</th><th>草稿模板</th><th>状态</th><th>触发次数</th><th>操作</th></tr></thead><tbody>{rows}</tbody></table></div></section>
<section class="list-section"><h2>最近生成的草稿</h2><div class="table-wrap"><table><thead><tr><th>时间</th><th>联系人</th><th>结果</th></tr></thead><tbody>{draft_rows}</tbody></table></div></section>
<section class="list-section" id="behavior-history"><h2>最近触发记录</h2><div class="table-wrap"><table><thead><tr><th>时间</th><th>行为</th><th>联系人与分类</th></tr></thead><tbody>{history}</tbody></table></div></section>
<section class="panel" id="scheduled-rules"><h2>指定日期与循环草稿</h2><p>仅对所选联系人分类生效；指定日期填写 MM-DD（如 01-01），每周填写 1–7（周一为 1），每月填写 1–31。按配置时区检查，短月份不会顺延到月底。规则只生成待确认草稿。</p>
<form method="post" action="/automations/scheduled/add">{csrf}<div class="campaign-grid"><label>类型<select name="kind" required>{schedule_options}</select></label><label>日期数值<input name="schedule_value" required maxlength="5" placeholder="01-01 或 1"></label><label>目标分类<select name="target_category" required>{category_options}</select></label><label>草稿模板<select name="template_id" required>{template_options}</select></label></div><button class="button" type="submit">创建定时规则</button></form></section>
<section class="list-section"><h2>我的定时规则</h2><div class="table-wrap"><table><thead><tr><th>类型</th><th>日期</th><th>目标分类</th><th>模板</th><th>状态</th><th>处理次数</th><th>操作</th></tr></thead><tbody>{scheduled_rows}</tbody></table></div></section>
<section class="list-section" id="scheduled-history"><h2>最近定时草稿</h2><div class="table-wrap"><table><thead><tr><th>时间</th><th>联系人</th><th>结果</th></tr></thead><tbody>{scheduled_history}</tbody></table></div></section>'''.format(
        alert=alert, csrf=csrf(user), options=options, template_options=template_options,
        rule_count=rule_count, enabled_count=enabled_count, paused_count=rule_count - enabled_count,
        all_current='aria-current="page"' if not state else '',
        enabled_current='aria-current="page"' if state == "enabled" else '',
        paused_current='aria-current="page"' if state == "paused" else '',
        schedule_options=schedule_options, category_options=category_options,
        scheduled_rows=scheduled_rows or '<tr><td colspan="7">还没有定时规则。</td></tr>',
        scheduled_history=scheduled_history or '<tr><td colspan="3">还没有定时触发记录。</td></tr>',
        rows=rows or '<tr><td colspan="6">还没有行为规则。</td></tr>', draft_rows=draft_rows or '<tr><td colspan="3">还没有草稿记录。</td></tr>',
        history=history or '<tr><td colspan="3">还没有新行为触发规则。</td></tr>')
    return page("自动化", content, user)


def templates_page(user, error="", selected_id=0, selected_version=None, preview_contact_id=0,
                   precheck=False, search="", page_number=1, reference_id=""):
    if reference_id and selected_id:
        raise ValueError("请选择一个模板")
    reference = REFERENCE_BY_ID.get(reference_id) if reference_id else None
    if reference_id and reference is None:
        raise ValueError("参考模板不存在")
    search = str(search or "").strip()[:100]
    list_params = [user, contains_pattern(search)]
    with connect(DB_PATH) as db:
        template_count = db.execute("SELECT COUNT(*) FROM templates WHERE owner_email=? AND name LIKE ? ESCAPE '!'",
                                    list_params).fetchone()[0]
        page_number, pages, offset = page_window(template_count, page_number, 50)
        templates = db.execute("""SELECT t.*,COALESCE((SELECT MAX(v.version) FROM template_versions v
                                  WHERE v.template_id=t.id),0) AS latest_version
                                  FROM templates t WHERE t.owner_email=? AND t.name LIKE ? ESCAPE '!'
                                  ORDER BY t.updated_at DESC,t.id DESC LIMIT 50 OFFSET ?""",
                               list_params + [offset]).fetchall()
        contacts = db.execute("SELECT id,email,name FROM contacts WHERE owner_email=? AND status='subscribed' AND deleted_at IS NULL ORDER BY id DESC LIMIT 200", (user,)).fetchall()
        categories = db.execute("SELECT name FROM contact_categories WHERE owner_email=? ORDER BY name", (user,)).fetchall()
        versions = db.execute("""SELECT v.version,v.created_at FROM template_versions v
                                 JOIN templates t ON t.id=v.template_id
                                 WHERE v.template_id=? AND t.owner_email=? ORDER BY v.version DESC""",
                              (selected_id, user)).fetchall() if selected_id else []
        tests = db.execute("SELECT status,created_at FROM template_test_logs WHERE template_id=? AND owner_email=? ORDER BY id DESC LIMIT 10", (selected_id, user)).fetchall() if selected_id else []
        contact = db.execute("SELECT * FROM contacts WHERE id=? AND owner_email=?", (preview_contact_id, user)).fetchone() if preview_contact_id else None
    selected = get_template(DB_PATH, user, selected_id, selected_version) if selected_id else None
    draft = selected or reference
    reference_cards = ''.join('''<li class="reference-card"><a href="/templates?reference={id}#template-editor"{current}>
<span class="reference-card-category">{category}</span><strong>{name}</strong><span>{summary}</span>
<small>示例主题：{subject}</small><span class="reference-card-action">使用此模板 <span aria-hidden="true">→</span></span></a></li>'''.format(
        id=h(item["id"]), current=' aria-current="page"' if reference_id == item["id"] else '',
        category=h(item["category"]), name=h(item["name"]), summary=h(item["summary"]),
        subject=h(item["subject"])) for item in REFERENCE_TEMPLATES)
    reference_notice = ('''<div class="reference-notice"><strong>已载入“{name}”参考模板</strong>
<p>请替换【】中的示例信息：{replace}。<code>{{{{姓名}}}}</code> 从联系人资料自动填写；联系人没有姓名时，请删去这个变量。保存后才会加入“我的模板”，当前不会发送邮件。</p></div>'''.format(
        name=h(reference["name"]), replace=h(reference["replace"])) if reference else '')
    list_html = ''.join('<li><a href="/templates?id={id}"{current}><strong>{name} · v{version}</strong></a></li>'.format(
        id=row["id"], name=h(row["name"]), version=h(row["latest_version"]),
        current=' aria-current="page"' if selected_id == row["id"] else '') for row in templates)
    def template_page_link(number, label):
        query = {"q": search, "page": number}
        if selected_id:
            query["id"] = selected_id
        if selected_version is not None:
            query["version"] = selected_version
        return '<a href="/templates?{}">{}</a>'.format(h(urlencode(query)), label)
    previous_link = template_page_link(page_number - 1, "上一页") if page_number > 1 else '<span>上一页</span>'
    next_link = template_page_link(page_number + 1, "下一页") if page_number < pages else '<span>下一页</span>'
    version_html = ''.join('<a href="/templates?id={}&version={}">v{} · {}</a> '.format(selected_id, row["version"], row["version"], local_time(row["created_at"])) for row in versions)
    contact_options = ''.join('<option value="{}" {}>{}</option>'.format(row["id"], 'selected' if preview_contact_id == row["id"] else '', h(row["email"])) for row in contacts)
    category_options = ''.join('<option value="{0}">{0}</option>'.format(h(row["name"])) for row in categories)
    test_logs = ''.join('<li>{} · {}</li>'.format(local_time(row["created_at"]),
                                                h(STATUS.get(row["status"], row["status"]))) for row in tests)
    account = mailbox_settings(DB_PATH, user, SETTINGS)
    test_recipient = account.get("SMTP_FROM", "") if account else (user if "@" in user else "")
    current_version = bool(selected and versions and selected["version"] == versions[0]["version"])
    version_input = ('<input type="hidden" name="version" value="{}">'.format(selected["version"])
                     if selected else '')
    preview = ''
    if selected and contact:
        try:
            subject, text, body_html = render_template(selected, contact)
            frame = ''
            if body_html:
                media_host = urlparse(SETTINGS["OAUTH_BASE_URL"]).netloc
                image_policy = "data: https://{}".format(media_host) if media_host else "data:"
                preview_doc = ('<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
                               'img-src {}; style-src \'unsafe-inline\'; form-action \'none\'; '
                               'base-uri \'none\'">'.format(image_policy) + body_html)
                frame = ('<h3>HTML 效果预览</h3><p class="muted">仅加载本站上传的图片；其他外部图片在预览中不加载。实际邮件显示由收件人的邮箱客户端决定。</p>'
                         '<iframe class="template-preview" title="HTML 效果预览" sandbox="" '
                         'referrerpolicy="no-referrer" loading="lazy" srcdoc="{}"></iframe>').format(h(preview_doc))
            preview = '<section class="panel"><h2>变量预览 · {}</h2><strong>{}</strong><pre>{}</pre>{}<details><summary>HTML 源码预览</summary><pre>{}</pre></details></section>'.format(
                h(contact["email"]), h(subject), h(text), frame, h(body_html))
        except ValueError as exc:
            preview = '<div class="alert">{}</div>'.format(h(exc))
    precheck_html = ''
    if selected and precheck:
        if contact:
            errors, warnings = preflight_template(selected, contact)
            findings = ''.join('<li class="{}">{}</li>'.format(kind, h(message))
                               for kind, messages in (("check-error", errors), ("check-warning", warnings))
                               for message in messages)
            precheck_html = '''<section class="panel template-check" aria-label="模板预检测"><h2>发送前预检测 · v{version}</h2>
<p>本次使用联系人 {email} 展开变量；只检查常见内容问题，不联网检测链接，也不预测送达率。</p>
<ul>{findings}</ul></section>'''.format(
                version=selected["version"], email=h(contact["email"]),
                findings=findings or '<li class="check-pass">本次检查未发现常见问题；发送前仍请核对实际邮件效果。</li>')
        else:
            precheck_html = '<div class="alert">请先选择当前账号下的联系人，再运行模板预检测。</div>'
    copy_form = ''
    if selected:
        copy_form = '''<section class="panel"><h2>复制此版本</h2><p class="muted">以当前显示的 v{version} 创建独立模板；新模板从 v1 开始，不复制历史版本或测试记录。</p>
<form method="post" action="/templates/copy">{csrf}<input type="hidden" name="template_id" value="{id}"><input type="hidden" name="version" value="{version}"><label>新模板名称</label><input name="name" maxlength="120" value="{name}" required><button class="button secondary" type="submit">复制模板</button></form></section>'''.format(
            version=selected["version"], csrf=csrf(user), id=selected_id,
            name=h(selected["name"][:116] + "（副本）"))
    image_limits = image_store.limits(SETTINGS)
    image_usage = image_store.usage(DB_PATH, user)
    image_cards = []
    for item in image_store.list_images(DB_PATH, user):
        try:
            image_url = image_store.public_url(item["id"], SETTINGS)
        except ValueError:
            image_url = ""
        image_cards.append('''<li class="image-card"><img src="{url}" alt="" loading="lazy"><div><strong>{name}</strong><small>{size} KB</small></div><button type="button" class="image-insert" data-image-url="{url}" data-image-name="{name}">插入正文</button>
<form method="post" action="/media/delete">{csrf}<input type="hidden" name="image_id" value="{id}"><button type="submit" class="image-delete">永久删除</button></form></li>'''.format(
            url=h(image_url), name=h(item["filename"]), size=round(item["size_bytes"] / 1024, 1),
            csrf=csrf(user), id=item["id"]))
    image_library = '''<section class="panel image-library"><h2>我的图片库</h2><p class="muted">已用 {count}/{max_count} 张、{used:.1f}/{max_mb:.0f} MB；单张最多 {single_mb:.0f} MB。上传的图片可在正文中重复使用；被模板历史版本或发送任务引用的图片不能永久删除。</p><ul>{cards}</ul></section>'''.format(
        count=image_usage["count"], max_count=image_limits[1], used=image_usage["bytes"] / 1048576,
        max_mb=image_limits[2] / 1048576, single_mb=image_limits[0] / 1048576,
        cards=''.join(image_cards) or '<li class="muted">还没有上传图片。</li>')
    attachments = attachment_store.list_attachments(DB_PATH, user)
    selected_attachments = set(attachment_store.version_attachment_ids(
        DB_PATH, user, selected_id, selected["version"])) if selected else set()
    attachment_options = ''.join(
        '<label class="attachment-choice"><input type="checkbox" name="attachment_id" value="{id}" {checked}> '
        '<span>{name} <small>{size:.1f} MB</small></span></label>'.format(
            id=item["id"], checked='checked' if item["id"] in selected_attachments else '',
            name=h(item["filename"]), size=item["size_bytes"] / 1048576) for item in attachments)
    attachment_library = ''.join(
        '<li><span>{name} · {size:.1f} MB</span><form method="post" action="/attachments/delete">{csrf}'
        '<input type="hidden" name="attachment_id" value="{id}">'
        '<button type="submit" class="attachment-delete">删除未使用附件</button></form></li>'.format(
            name=h(item["filename"]), size=item["size_bytes"] / 1048576,
            csrf=csrf(user), id=item["id"]) for item in attachments)
    alert = '<div class="alert">{}</div>'.format(h(error)) if error else ''
    content = '''<section class="workspace-page-head"><div><h1>邮件模板管理</h1><p class="muted">创建模板、预览变量并管理历史版本。</p></div>
<div class="workspace-page-actions"><a class="button secondary" href="/campaigns">创建模板群发</a></div></section>
<nav class="template-nav" aria-label="模板页面分区"><a href="#reference-gallery">参考模板</a><a href="#template-reference">我的模板</a><a href="#template-editor">模板编辑</a><a href="#template-advanced">高级设置</a></nav>
<section class="panel reference-gallery" id="reference-gallery"><div class="reference-gallery-head"><div><span class="eyebrow">写作起点</span><h2>参考模板</h2></div><p>选择一个场景，进入编辑器改成自己的邮件。示例内容不会自动发送。</p></div><ul class="reference-grid">{reference_cards}</ul></section>
<section class="panel" id="template-reference"><h2>我的模板</h2>{alert}<p>模板按邮箱账号隔离；每次保存产生新版本，已创建的批次保留当时的邮件内容。</p>
<form class="template-list-filter" method="get" action="/templates"><input name="q" value="{search}" placeholder="按模板名称搜索" aria-label="模板名称"><button class="button secondary" type="submit">搜索</button></form>
<ul class="template-list">{list_html}</ul><div class="task-pagination"><p class="muted">符合条件 {template_count} 个 · 第 {page_number}/{pages} 页</p><nav aria-label="模板列表翻页">{previous_link}{next_link}</nav></div>
<p><a href="/templates">新建模板</a> {campaign_link}</p></section>
<section class="panel" id="template-editor"><h2>{heading}</h2>{reference_notice}<form method="post" action="/templates/save" id="template-form" data-editor-default="{editor_default}">{csrf}<input type="hidden" name="id" value="{id}"><label>模板名称</label><input name="name" maxlength="120" value="{name}" required><label>主题</label><input name="subject" maxlength="998" value="{subject}" required><label for="visual-editor">邮件正文</label>
<div class="editor-switch" role="group" aria-label="HTML 编辑方式"><button type="button" data-editor-mode="visual">可视化编辑</button><button type="button" data-editor-mode="source">HTML 源码</button></div>
<div id="visual-panel" hidden><div class="editor-toolbar" role="toolbar" aria-label="文字排版"><button type="button" data-editor-command="formatBlock" data-editor-value="p">正文</button><button type="button" data-editor-command="formatBlock" data-editor-value="h2">标题</button><button type="button" data-editor-command="bold"><strong>加粗</strong></button><button type="button" data-editor-command="italic"><em>斜体</em></button><button type="button" data-editor-command="insertUnorderedList">项目列表</button><button type="button" data-editor-command="insertOrderedList">编号列表</button><button type="button" data-editor-link>插入链接</button><button type="button" id="image-upload-button">上传并插入图片</button><button type="button" id="image-resize-button">调整图片宽度</button><input type="file" id="image-upload-input" accept="image/jpeg,image/png,image/gif" hidden>
<span class="editor-divider" aria-hidden="true"></span><button type="button" data-editor-command="undo">撤销</button><button type="button" data-editor-command="redo">重做</button><button type="button" data-editor-command="removeFormat">清除格式</button><button type="button" data-editor-command="justifyLeft">左对齐</button><button type="button" data-editor-command="justifyCenter">居中</button><button type="button" data-editor-command="justifyRight">右对齐</button><button type="button" data-editor-command="formatBlock" data-editor-value="blockquote">引用</button><button type="button" data-editor-command="insertHorizontalRule">分隔线</button><button type="button" id="editor-table">插入表格</button><button type="button" id="editor-find">查找</button><button type="button" id="editor-preview">预览正文</button><label class="editor-control">字体<select id="editor-font"><option value="">默认</option><option value="Arial">Arial</option><option value="Georgia">Georgia</option><option value="Microsoft YaHei">微软雅黑</option></select></label><label class="editor-control">字号<select id="editor-size"><option value="">默认</option><option value="2">小</option><option value="3">正常</option><option value="4">大</option><option value="5">特大</option></select></label><label class="editor-control">文字色<input type="color" id="editor-color" value="#19354e"></label><label class="editor-control">插入变量<select id="editor-variable"><option value="">选择变量</option><option value="{{{{邮箱}}}}">邮箱</option><option value="{{{{姓名}}}}">姓名</option><option value="{{{{性别}}}}">性别</option><option value="{{{{生日}}}}">生日</option><option value="{{{{手机}}}}">手机</option><option value="{{{{地区}}}}">地区</option><option value="{{{{变量1}}}}">变量1</option><option value="{{{{变量2}}}}">变量2</option><option value="{{{{变量3}}}}">变量3</option><option value="{{{{变量4}}}}">变量4</option><option value="{{{{变量5}}}}">变量5</option><option value="{{{{变量6}}}}">变量6</option><option value="{{{{变量7}}}}">变量7</option><option value="{{{{变量8}}}}">变量8</option><option value="{{{{变量9}}}}">变量9</option><option value="{{{{变量10}}}}">变量10</option></select></label><button type="button" id="editor-symbol">特殊符号</button></div><div id="visual-editor" class="visual-editor" contenteditable="true" role="textbox" aria-label="邮件 HTML 正文" aria-multiline="true" data-placeholder="在这里编写邮件正文…"></div><p id="editor-status" class="muted" role="status" aria-live="polite"></p></div>
<textarea id="body-html" name="body_html" rows="9">{html}</textarea><p class="muted">可视化模式支持基础排版与链接；复杂版式可使用 HTML 源码。旧模板的纯文本内容会保留。</p>
<details class="plain-text-details"><summary>预览或修改纯文本版本</summary><p class="muted">邮件会同时发送 HTML 和纯文本；默认根据正文自动生成。手动修改后，编辑 HTML 不会覆盖纯文本。</p><input type="hidden" id="text-mode" name="text_mode" value="{text_mode}"><div class="plain-text-actions"><button type="button" id="text-edit">手动修改纯文本</button><button type="button" id="text-regenerate">重新从正文生成</button><span id="text-mode-status" role="status"></span></div><textarea id="body-text" name="body_text" rows="7" readonly>{text}</textarea></details>
<details class="editor-extras" id="template-advanced"><summary>高级设置：导入正文与附件</summary><p class="muted">导入会替换当前正文，请先保存未完成的编辑。网页导入仅访问公开的 HTTP/HTTPS 地址，不读取内网。</p><div class="import-row"><input type="url" id="import-url" placeholder="https://example.com/page" aria-label="网页地址"><button type="button" id="import-url-button">从网页导入</button></div><div class="import-row"><input type="file" id="import-file" accept=".txt,.htm,.html,.eml,.zip"><button type="button" id="import-file-button">从文件导入</button></div><p class="muted">支持 TXT、HTML、EML、ZIP，最多 5 MB。RAR 请先转换为 ZIP。</p><p id="import-status" class="muted" role="status" aria-live="polite"></p><div class="import-row"><input type="file" id="attachment-upload" accept=".jpg,.jpeg,.png,.gif,.bmp,.txt,.pdf,.doc,.docx,.xls,.xlsx,.csv,.ppt,.pptx,.pps,.ppsx,.htm,.html,.zip,.rar,.gz,.bz2,.ics,.mp4,.mp3"><button type="button" id="attachment-upload-button">上传附件</button></div><p class="muted">单个附件最多 15 MB；每个模板最多 5 个、合计不超过 20 MB；账户附件库最多 100 个、100 MB。勾选后随当前模板版本发送。</p><div id="attachment-options" class="attachment-options">{attachment_options}</div><p id="attachment-status" class="muted" role="status" aria-live="polite"></p></details>
<p>可用变量：{{{{邮箱}}}}、{{{{姓名}}}}、{{{{性别}}}}、{{{{生日}}}}、{{{{手机}}}}、{{{{地区}}}}、{{{{变量1}}}} 至 {{{{变量10}}}}。缺值时停止创建批次。</p><button class="button" type="submit">保存为新版本</button><button class="button secondary" type="submit" name="return_to" value="list">保存并返回列表</button></form><p>历史版本：{versions}</p></section>
{image_library}<section class="panel attachment-library"><h2>附件库</h2><p class="muted">模板历史版本引用的附件会保留；未使用的附件可删除。</p><ul>{attachment_library}</ul></section>{copy_form}{precheck}{preview}<section class="panel"><h2>预览与创建批次</h2><p>先保存模板，再选一个联系人预览或预检测变量。预检测只针对已保存的当前显示版本；未保存的编辑需先保存。创建批次后仍需在批次页面明确启动发送。</p><form method="get" action="/templates"><input type="hidden" name="id" value="{id}">{version_input}<select name="contact_id"><option value="">选择预览联系人</option>{contacts}</select><button type="submit" {disabled}>预览</button><button type="submit" name="check" value="1" class="button secondary" {disabled}>发送前预检测</button></form><form method="post" action="/campaigns/from-contacts">{csrf}<input type="hidden" name="template_id" value="{id}"><label>批次名称</label><input name="name" maxlength="120" required><label>联系人分类</label><select name="category"><option value="">全部可发送联系人</option>{categories}</select><button class="button" type="submit" {campaign_disabled}>创建待确认批次</button></form>{historic_notice}</section>
<section class="panel"><h2>发送测试</h2><p>这是一次真实 SMTP 提交，只允许发到你自己的发件邮箱。请先核对模板内容和收件邮箱。</p><form method="post" action="/templates/test">{csrf}<input type="hidden" name="template_id" value="{id}">{version_input}<label>测试收件邮箱</label><input type="email" name="recipient" value="{test_recipient}" required><label>用于变量展开的联系人</label><select name="contact_id" required><option value="">请选择</option>{contacts}</select><label><input type="checkbox" name="confirm_test" value="1" required> 我确认发送这一封测试邮件</label><button type="submit" {disabled}>发送测试</button></form><p>最近测试记录：</p><ul>{test_logs}</ul></section><script src="editor.js" defer></script>'''.format(
         alert=alert, reference_cards=reference_cards, reference_notice=reference_notice,
         list_html=list_html or '<li class="muted">没有符合条件的模板。可以清除搜索或新建模板。</li>',
        search=h(search), template_count=template_count, page_number=page_number, pages=pages,
        previous_link=previous_link, next_link=next_link,
         heading='编辑模板' if selected else ('基于参考模板编辑' if reference else '新建模板'), csrf=csrf(user),
        campaign_link=('· <a href="/campaigns?template_id={}">按条件创建任务</a>'.format(selected_id)
                       if current_version else ''),
         id=selected_id or '', editor_default='source' if selected and selected["body_html"] else 'visual',
         text_mode=selected["text_mode"] if selected else 'auto',
         name=h(draft["name"] if draft else ''), subject=h(draft["subject"] if draft else ''),
         text=h(draft.get("body_text", "") if draft else ''), html=h(draft["body_html"] if draft else ''),
        versions=version_html, preview=preview, precheck=precheck_html, copy_form=copy_form,
        image_library=image_library, attachment_options=attachment_options,
        attachment_library=attachment_library or '<li class="muted">还没有上传附件。</li>',
        contacts=contact_options, categories=category_options,
        version_input=version_input, disabled='' if selected else 'disabled',
        campaign_disabled='' if current_version else 'disabled',
        historic_notice=('<p class="muted">当前显示历史版本。若要用此版本创建任务，请先复制为新模板。</p>'
                         if selected and not current_version else ''),
        test_recipient=h(test_recipient), test_logs=test_logs)
    return page("邮件模板", content, user)


def campaigns_page(user, values=None, preview=None, error=""):
    values = values if values is not None else {}
    selected = set(str(value) for value in values.get("template_ids", []))
    with connect(DB_PATH) as db:
        templates = db.execute("""SELECT t.id,t.name,MAX(v.version) AS version FROM templates t
                                  JOIN template_versions v ON v.template_id=t.id
                                  WHERE t.owner_email=? GROUP BY t.id ORDER BY t.id""", (user,)).fetchall()
        categories = db.execute("SELECT name FROM contact_categories WHERE owner_email=? ORDER BY name", (user,)).fetchall()
    template_options = ''.join('<label class="campaign-option"><input type="checkbox" name="template_id" value="{}" {}> {} · v{}</label>'.format(
        row["id"], 'checked' if str(row["id"]) in selected else '', h(row["name"]), row["version"]) for row in templates)
    quick_template_options = ''.join('<option value="{0}" {1}>{2} · v{3}</option>'.format(
        row["id"], 'selected' if str(row["id"]) == str(values.get("quick_template_id", "")) else '',
        h(row["name"]), row["version"]) for row in templates)
    def category_options(key):
        return ''.join('<option value="{0}" {1}>{0}</option>'.format(
            h(row["name"]), 'selected' if row["name"] == values.get(key, "") else '') for row in categories)
    preview_html = ''
    if preview is not None:
        rows = ''.join('<tr><td>{}</td><td>{}</td><td>{}</td></tr>'.format(
            h(item[1]), (h(item[8]) + ' · ' if item[8] else '') + h(item[6]) + ' · v' + h(item[7]),
            h(item[2])) for item in preview[:10])
        preview_html = '''<section class="panel"><h2>筛选预览 · {} 位联系人</h2><p>这里只检查并展示前 10 封，不会排队或发送。创建草稿后请在批次页再核对全部邮件。</p>
<div class="table-wrap"><table><thead><tr><th>收件邮箱</th><th>模板/组</th><th>主题</th></tr></thead><tbody>{}</tbody></table></div></section>'''.format(len(preview), rows)
    alert = '<div class="alert">{}</div>'.format(h(error)) if error else ''
    content = '''<nav class="back"><a href="/">← 返回批次</a></nav>
<section class="panel quick-send"><div class="section-heading"><div><div class="eyebrow">推荐</div><h1>快速发送</h1></div><span class="pill">一步启动</span></div>{alert}
<p>选择一个模板和可选分类，点击“立即发送”即可开始。系统仍会自动排除退订、投诉、无效、回收站和不再联系名单，并使用当前账号已验证的 SMTP 授权。</p>
<form method="post" action="/campaigns"><input type="hidden" name="csrf" value="{csrf_value}"><label>批次名称（可选）</label><input name="quick_name" maxlength="120" value="{quick_name}" placeholder="留空自动生成名称">
<label>邮件模板</label><select name="quick_template_id" required><option value="">请选择模板</option>{quick_templates}</select>
<label>联系人分类（可选）</label><select name="quick_category"><option value="">全部可发送联系人</option>{quick_categories}</select>
<div class="actions"><button class="button" type="submit" name="mode" value="quick">立即发送</button><span class="muted">按服务器最短安全间隔发送，不启用跟踪。</span></div></form></section>
<details class="advanced-campaign"><summary>高级筛选、A/B 对比与预览</summary><section class="panel"><h2>创建联系人任务</h2>{alert}
<p>仅选取当前账号下可发送、未删除且未退订的联系人；同一个邮箱在一个批次中只出现一次。普通多模板任务按下方显示顺序逐封轮流使用，创建时固定模板版本和正文。</p>
<form method="post" action="/campaigns">{csrf}<label>批次名称</label><input name="name" maxlength="120" value="{name}" required>
<h2>邮件模板</h2><p class="muted">选择 1 至 5 个；请先在“邮件模板”中保存模板。</p><div class="campaign-options">{templates}</div>
<label class="campaign-option"><input type="checkbox" name="ab_mode" value="1" {ab_checked}> A/B 对比：恰好选择 2 个模板，将联系人稳定、均衡分配给 A 和 B</label><p class="muted">预览和创建使用同一分组规则。结果仅提供对比建议，不会自动更改发送计划；点击建议需要在启动时启用点击记录。</p>
<h2>联系人条件</h2><div class="campaign-grid"><label>包含分类<select name="include_category"><option value="">不限分类</option>{include_categories}</select></label>
<label>排除分类<select name="exclude_category"><option value="">不排除分类</option>{exclude_categories}</select></label>
<label>邮箱包含字符<input name="email_contains" maxlength="100" value="{email_contains}" placeholder="例如：@example.com"></label>
<label>邮箱不包含字符<input name="email_excludes" maxlength="100" value="{email_excludes}" placeholder="例如：test"></label>
<label>排除最近已提交的联系人（天）<input type="number" name="exclude_sent_days" min="0" max="365" value="{exclude_sent_days}"></label>
<label>最近观测到打开（天，0 为不限）<input type="number" name="opened_days" min="0" max="365" value="{opened_days}"></label>
<label>最近观测到点击（天，0 为不限）<input type="number" name="clicked_days" min="0" max="365" value="{clicked_days}"></label></div>
<p class="muted">系统始终排除退订、投诉、无效、回收站和不再联系名单。这里的“已提交”指 SMTP 接受过该邮箱的邮件，不代表最终投递。</p>
<div class="actions"><button class="button secondary" type="submit" name="mode" value="preview">预览筛选</button><button class="button" type="submit" name="mode" value="create">创建待确认批次</button></div></form></section></details>{preview}'''.format(
        alert=alert, csrf=csrf(user), csrf_value=h(CSRF_TOKEN), quick_name=h(values.get("quick_name", "")),
        quick_templates=quick_template_options or '<option value="">还没有模板，请先创建</option>',
        quick_categories=category_options("quick_category"), name=h(values.get("name", "")), templates=template_options or '<p>还没有模板。请先创建邮件模板。</p>',
        include_categories=category_options("include_category"), exclude_categories=category_options("exclude_category"),
        email_contains=h(values.get("email_contains", "")), email_excludes=h(values.get("email_excludes", "")),
        exclude_sent_days=h(values.get("exclude_sent_days", "0")),
        opened_days=h(values.get("opened_days", "0")), clicked_days=h(values.get("clicked_days", "0")),
        ab_checked='checked' if values.get("ab_mode") == "1" else '', preview=preview_html)
    return page("创建联系人任务", content, user)


def batch_page(batch_id, error="", user="__legacy_admin__"):
    with connect(DB_PATH) as db:
        batch = db.execute("SELECT * FROM batches WHERE id=? AND owner_email=?", (batch_id, user)).fetchone()
        if not batch:
            return None
        rows = db.execute("SELECT * FROM messages WHERE batch_id=? ORDER BY row_number", (batch_id,)).fetchall()
        stats = summary_for(db, batch_id)
        template_stats = db.execute("""SELECT variant,template_name,template_version,COUNT(*) AS total,
               SUM(CASE WHEN submitted_at IS NOT NULL THEN 1 ELSE 0 END) AS submitted,
               SUM(CASE WHEN opened_at IS NOT NULL THEN 1 ELSE 0 END) AS opened,
               SUM(CASE WHEN submitted_at IS NOT NULL AND clicked_at IS NOT NULL THEN 1 ELSE 0 END) AS clicked,
               SUM(CASE WHEN bounced_at IS NOT NULL THEN 1 ELSE 0 END) AS bounced,
               SUM(CASE WHEN replied_at IS NOT NULL THEN 1 ELSE 0 END) AS replied,
               MAX(submitted_at) AS latest_submitted_at
               FROM messages WHERE batch_id=? AND template_id IS NOT NULL
               GROUP BY template_id,template_name,template_version,variant ORDER BY variant,template_id""", (batch_id,)).fetchall()
        events = db.execute("""SELECT e.kind,e.smtp_code,e.observed_at,e.detail,m.row_number
                               FROM delivery_events e JOIN messages m ON m.id=e.message_id
                               WHERE m.batch_id=? ORDER BY e.id DESC LIMIT 30""", (batch_id,)).fetchall()
    alert = '<div class="alert">{}</div>'.format(h(error).replace("\n", "<br>")) if error else ""
    offset = int(SETTINGS["UTC_OFFSET_HOURS"])
    default_time = (utcnow() + dt.timedelta(hours=offset, minutes=5)).strftime("%Y-%m-%dT%H:%M")
    controls = ""
    if batch["state"] == "draft":
        with connect(DB_PATH) as db:
            aliases = db.execute("SELECT alias_email FROM sender_aliases WHERE owner_email=? ORDER BY alias_email", (user,)).fetchall()
        draft_account = mailbox_settings(DB_PATH, user, SETTINGS)
        base_sender = draft_account["SMTP_FROM"] if draft_account else user
        sender_choices = '<label><input type="checkbox" name="sender_email" value="{}" checked> {}</label>'.format(h(base_sender), h(base_sender))
        sender_choices += ''.join('<label><input type="checkbox" name="sender_email" value="{0}"> {0}</label>'.format(h(item["alias_email"])) for item in aliases)
        controls = '''<section class="panel launch"><div><div class="eyebrow">检查完成</div><h2>设置发送计划</h2><p class="muted">启动前请抽查正文、报价与收件人。开始后按顺序逐封发送。</p></div>
<form method="post" action="/batches/{id}/start">{csrf}<div class="form-grid"><div><label for="start">开始时间（UTC{offset:+d}）</label><input type="datetime-local" id="start" name="start" value="{default}"><label><input type="checkbox" name="immediate" value="1"> 立即开始</label></div>
<div><label for="interval">每封间隔（秒）</label><input type="number" id="interval" name="interval" min="{minimum}" max="86400" value="120" required></div></div>
<label for="hourly-limit">本批次每小时上限（可选）</label><input type="number" id="hourly-limit" name="hourly_limit" min="1" max="{max_hourly}" placeholder="留空仅使用邮箱总上限"><p class="muted">按最近 60 分钟已提交的邮件计算；本批次上限和邮箱总上限同时生效。当前邮箱总上限为每小时 {global_hourly} 封。</p>
<label for="reply-to">回复地址（可选）</label><input id="reply-to" type="email" name="reply_to" maxlength="254" placeholder="留空则回复到发件邮箱"><p class="muted">仅可填写与发件邮箱同域的地址。若回复送到其他邮箱，本账号的 IMAP 回复统计可能无法识别。</p>
<label>轮用发件地址（按选择顺序逐封轮换）</label>{sender_choices}<p class="muted">代发地址将在启动前重新验证；所有邮件仍使用当前登录邮箱的 SMTP 授权和限速。回复地址如填写，必须与所有选中发件地址同域。</p>
<p class="muted">仅 HTML 邮件可启用。图片代理与安全扫描也可能触发记录。</p><label><input type="checkbox" name="track_open" value="1"> 记录首次打开请求</label><label><input type="checkbox" name="track_click" value="1"> 记录首次链接点击</label>
<button class="button" type="submit">确认并开始排队</button></form></section>'''.format(
            id=batch_id, csrf=csrf(user), offset=offset, default=default_time,
            minimum=h(SETTINGS["MIN_INTERVAL_SECONDS"]),
            max_hourly=min(int(SETTINGS["HOURLY_LIMIT"]), 1000), global_hourly=h(SETTINGS["HOURLY_LIMIT"]),
            sender_choices=sender_choices)
    elif batch["state"] in ("active", "paused"):
        action = "pause" if batch["state"] == "active" else "resume"
        label = "暂停剩余邮件" if action == "pause" else "继续发送"
        controls = '''<div class="actions"><form method="post" action="/batches/{id}/{action}">{csrf}<button class="button secondary">{label}</button></form>
<form method="post" action="/batches/{id}/cancel">{csrf}<button class="button subtle" onclick="return confirm('取消后，待发送邮件不会再发出。确定取消？')">取消剩余邮件</button></form></div>'''.format(
            id=batch_id, action=action, csrf=csrf(user), label=label)
    copy_controls = '''<section class="panel"><h2>复制为新任务</h2><p class="muted">复制收件人、主题和正文为待确认草稿；不会沿用发送时间、发送状态、回复地址、每小时上限、A/B 模式或跟踪设置。复制时重新检查退订、投诉、无效地址、回收站和不再联系名单；如有禁止发送的地址，复制将被拒绝，可重新筛选联系人创建任务。</p>
<form method="post" action="/batches/{id}/copy">{csrf}<label>新批次名称</label><input name="name" maxlength="120" value="{name}" required><button class="button secondary" type="submit">复制并检查</button></form></section>'''.format(
        id=batch_id, csrf=csrf(user), name=h(batch["name"] + "（副本）"))
    stat_html = "".join('<div class="stat"><strong>{}</strong><span>{}</span></div>'.format(stats[key], label) for key, label in
                        (("total", "总邮件"), ("queued", "待发送"), ("submitted", "已提交"),
                         ("opened", "观测打开"), ("clicked", "观测点击"),
                         ("failed", "失败或待核对"), ("suppressed", "不再联系"),
                         ("bounced", "检测到退信"), ("replied", "检测到回复")))
    row_html = []
    for row in rows:
        status = STATUS.get(row["status"], row["status"])
        flags = []
        if row["bounced_at"]:
            flags.append('<span class="pill failed">退信</span>')
        if row["replied_at"]:
            flags.append('<span class="pill replied">已回复</span>')
        if row["opened_at"]:
            flags.append('<span class="pill replied">观测打开</span>')
        if row["clicked_at"]:
            flags.append('<span class="pill replied">观测点击</span>')
        row_html.append('''<tr><td class="row-no">{no}</td><td><strong>{email}</strong><div class="muted">{subject}</div><div class="muted">发件：{sender}</div>{template}<details><summary>查看正文</summary><pre>{body}</pre></details></td>
<td><span class="pill {raw_status}">{status}</span> {flags}</td><td>{scheduled}</td><td>{submitted}</td><td class="error-text">{error}</td></tr>'''.format(
            no=row["row_number"], email=h(row["recipient_email"]), subject=h(row["subject"]),
            sender=h(row["sender_email"] or user),
            template=('<div class="muted">模板：{} · v{}</div>'.format(h(row["template_name"]), h(row["template_version"]))
                      if row["template_name"] else ''),
            body=h(row["body"]), raw_status=h(row["status"]), status=h(status), flags=" ".join(flags),
            scheduled=local_time(row["scheduled_at"]), submitted=local_time(row["submitted_at"]),
            error=h(row["last_error"] or "—")))
    account = mailbox_settings(DB_PATH, user, SETTINGS)
    tracking_state = (" · 记录打开：{} · 记录点击：{}".format("开" if batch["track_open"] else "关",
                                                      "开" if batch["track_click"] else "关")
                      if batch["state"] != "draft" else "")
    reply_state = (" · 回复地址：{}".format(batch["reply_to"] or "发件邮箱")
                   if batch["state"] != "draft" else "")
    hourly_state = (" · 本批次每小时上限：{}".format(batch["hourly_limit"] or "沿用邮箱总上限")
                    if batch["state"] != "draft" else "")
    event_rows = ''.join('''<tr><td>{time}</td><td>{number}</td><td>{kind}</td><td>{code}</td><td>{detail}</td><td>{suggestion}</td></tr>'''.format(
        time=local_time(item["observed_at"]), number=item["row_number"],
        kind=h(EVENT_LABELS.get(item["kind"], item["kind"])), code=h(item["smtp_code"] or "—"),
        detail=h(item["detail"]), suggestion=h(event_suggestion(item["kind"], item["smtp_code"]))) for item in events)
    template_summary = ''
    if template_stats:
        template_rows = ''
        for item in template_stats:
            click_rate = ("{:.1f}%".format(100 * item["clicked"] / item["submitted"])
                          if batch["track_click"] and item["submitted"] else "—")
            template_rows += '<tr><td>{} · v{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>'.format(
                (h(item["variant"]) + ' · ' if item["variant"] else '') + h(item["template_name"]),
                h(item["template_version"]), item["total"], item["submitted"],
                item["opened"], item["clicked"], click_rate, item["bounced"], item["replied"])
        guidance = ''
        if batch["ab_mode"]:
            latest = max((item["latest_submitted_at"] for item in template_stats if item["latest_submitted_at"]), default=None)
            _, message = ab_click_guidance(template_stats, batch["state"], batch["track_click"], latest)
            guidance = '<p class="muted">{}</p>'.format(h(message))
        intro = ('A/B 提示只比较已提交邮件中的首次点击，使用保守的 95% Wilson 区间，不会自动切换模板。'
                 if batch["ab_mode"] else '')
        template_summary = '''<section class="list-section"><h2>{title}</h2><p class="muted">打开/点击为首次请求观测值，可能包含代理或安全扫描；已提交只代表 SMTP 接受。{intro}</p>{guidance}
<div class="table-wrap"><table><thead><tr><th>模板</th><th>总邮件</th><th>已提交</th><th>观测打开</th><th>观测点击</th><th>观测点击率</th><th>退信</th><th>回复</th></tr></thead><tbody>{rows}</tbody></table></div></section>'''.format(
            title='A/B 对比' if batch["ab_mode"] else '轮用模板结果', intro=intro,
            guidance=guidance, rows=template_rows)
    content = '''<nav class="back"><a href="/">← 返回批次列表</a></nav><section class="batch-head"><div><div class="eyebrow">批次 #{id} · {source} · {state}</div><h1>{name}</h1><p class="muted">创建于 {created} · 发件账号 {sender}{tracking_state}</p></div><a class="text-link" href="/batches/{id}/export.csv">导出明细 CSV ↗</a></section>
{alert}<section class="stats">{stats}</section>{flow}{controls}{copy_controls}{template_summary}<section class="list-section"><div class="section-heading"><h2>逐封结果</h2><span class="muted">已提交表示发信服务器已接受，不代表进入收件箱。</span></div>
<div class="table-wrap"><table><thead><tr><th>行</th><th>邮件</th><th>状态</th><th>计划时间</th><th>提交时间</th><th>原因</th></tr></thead><tbody>{rows}</tbody></table></div></section>
<section class="list-section"><div class="section-heading"><h2>发送日志</h2><a class="text-link" href="/batches/{id}/events.csv">导出全部日志 CSV ↗</a></div><p class="muted">显示最近 30 条；部署此功能后产生的新事件才会记录。SMTP 返回码及建议仅供排查，具体原因以服务器返回信息为准。</p>
<div class="table-wrap"><table><thead><tr><th>时间</th><th>行</th><th>事件</th><th>SMTP 码</th><th>详情</th><th>建议</th></tr></thead><tbody>{events}</tbody></table></div></section>'''.format(
        id=batch_id, state=STATE.get(batch["state"], batch["state"]), name=h(batch["name"]),
        source="模板群发" if batch["source_kind"] == "template" else "表格批量发送",
        created=local_time(batch["created_at"]), sender=h(account["SMTP_FROM"] if account else "未配置"),
        tracking_state=h(tracking_state + reply_state + hourly_state),
        alert=alert, stats=stat_html, flow=batch_flow_html(batch, rows),
        controls=controls, copy_controls=copy_controls,
        template_summary=template_summary, rows="".join(row_html),
        events=event_rows or '<tr><td colspan="6">暂无新日志，既有邮件仍可查看逐封状态。</td></tr>')
    return page(batch["name"], content, user)


def account_page(user, error="", success=False):
    with connect(DB_PATH) as db:
        row = db.execute("SELECT updated_at,imap_password_enc FROM mailbox_auth WHERE owner_email=?", (user,)).fetchone()
        aliases = db.execute("SELECT alias_email,verified_at FROM sender_aliases WHERE owner_email=? ORDER BY alias_email", (user,)).fetchall()
    alert = '<div class="alert">{}</div>'.format(h(error)) if error else ""
    confirmation = '<div class="notice">发件授权已验证并保存。现在可以返回首页启动批次。</div>' if success else ""
    state = ('已配置 · 上次更新 ' + local_time(row["updated_at"])) if row else "尚未配置"
    imap_state = "已开启" if row and row["imap_password_enc"] else "未开启"
    alias_rows = ''.join('''<tr><td>{address}</td><td>{time}</td><td><form method="post" action="/account/aliases/remove">{csrf}
<input type="hidden" name="alias_email" value="{value}"><button type="submit">移除</button></form></td></tr>'''.format(
        address=h(item["alias_email"]), time=local_time(item["verified_at"]), csrf=csrf(user), value=h(item["alias_email"])) for item in aliases)
    content = '''<section class="workspace-page-head"><div><h1>发件账号管理</h1>
<p class="muted">当前登录：{user}。管理当前邮箱的发件授权与代发地址。</p></div>
<div class="workspace-page-actions"><a class="button secondary" href="/domains">查看域名状态</a></div></section>
<nav class="workspace-section-nav" aria-label="发件账号页面分区"><a href="#account-status">授权状态</a><a href="#account-credentials">应用密码</a><a href="#account-aliases">代发地址</a></nav>
{alert}{confirmation}<div class="two-col"><section class="panel" id="account-credentials"><h2>配置应用密码</h2><p class="muted">请输入在邮箱设置中创建的应用密码。Wismail 会先测试登录，不会发送测试邮件；通过后加密保存，供定时任务使用。</p>
<form method="post" action="/account">{csrf}<label for="smtp-password">SMTP 应用密码</label><input id="smtp-password" name="smtp_password" type="password" autocomplete="new-password" required>
<label for="imap-password">IMAP 应用密码（可选）</label><input id="imap-password" name="imap_password" type="password" autocomplete="new-password">
<p class="muted">配置 IMAP 后才能尝试统计回复和退信。部分邮箱可使用同一应用密码。</p><button class="button" type="submit">测试并保存授权</button></form></section>
<section class="panel side" id="account-status"><h2>当前状态</h2><div class="account-state"><div><span>SMTP 发件授权</span><strong>{state}</strong></div><div><span>IMAP 状态同步</span><strong>{imap_state}</strong></div><div><span>SMTP 服务器</span><strong>{smtp_host}:{smtp_port}</strong></div><div><span>IMAP 服务器</span><strong>{imap_host}:{imap_port}</strong></div></div>
<p class="muted">登录 Wismail 的密码只用于网页登录。后台定时发送需要独立的应用密码；该密码不会显示在页面或上传表格中。</p>
<form method="post" action="/account/revoke">{csrf}<button class="button subtle" type="submit" onclick="return confirm('撤销授权后，正在排队的批次会暂停。确定撤销？')">撤销发件授权</button></form></section></div>
<section class="panel" id="account-aliases"><h2>代发地址</h2><p>请先在 Wismail 管理页为当前邮箱授予该地址的代发权限。验证只执行 SMTP MAIL/RCPT 握手，不提交邮件内容；通过的地址暂不参与发送，后续可用于轮换。</p>
<form method="post" action="/account/aliases/add">{csrf}<label>代发邮箱<input type="email" name="alias_email" required></label><button class="button" type="submit">验证并保存</button></form><p class="muted">验证通过后可在待确认批次中勾选轮用。移除地址会暂停仍有该地址待发送邮件的批次。</p>
<div class="table-wrap"><table><thead><tr><th>代发邮箱</th><th>验证时间</th><th>操作</th></tr></thead><tbody>{alias_rows}</tbody></table></div></section>'''.format(
        user=h(user), alert=alert, confirmation=confirmation, csrf=csrf(user), state=h(state),
        alias_rows=alias_rows or '<tr><td colspan="3">尚无代发地址。先在邮箱管理页授予权限，再在这里验证。</td></tr>',
        imap_state=h(imap_state), smtp_host=h(SETTINGS["SMTP_HOST"] or "未配置"),
        smtp_port=h(SETTINGS["SMTP_PORT"]), imap_host=h(SETTINGS["IMAP_HOST"] or "未配置"),
        imap_port=h(SETTINGS["IMAP_PORT"]))
    return page("发件授权", content, user)


def domains_page(user, selected_domain=""):
    if "@" not in user:
        content = '''<section class="workspace-page-head"><div><h1>发送域名管理</h1>
<p class="muted">登录邮箱尚未提供可检查的发件域名。</p></div></section>
<section class="panel"><h2>配置发件身份</h2><p>请使用邮箱账号登录后查看域名解析与跟踪域名状态。</p></section>'''
        return page("域名状态", content, user)
    owner_domain = user.rsplit("@", 1)[1].lower()
    allowed = {owner_domain: user}
    with connect(DB_PATH) as db:
        aliases = db.execute("SELECT alias_email FROM sender_aliases WHERE owner_email=? ORDER BY alias_email",
                             (user,)).fetchall()
    for item in aliases:
        address = item["alias_email"]
        if "@" in address:
            allowed.setdefault(address.rsplit("@", 1)[1].lower(), address)
    selected_domain = str(selected_domain or "").strip().lower()
    selected_domain = selected_domain if selected_domain in allowed else owner_domain
    domain, records = domain_health(allowed[selected_domain], SETTINGS)
    domain_links = ''.join('''<a href="/domains?{query}" {current}>{domain}</a>'''.format(
        query=h(urlencode({"domain": name})), domain=h(name),
        current='aria-current="page"' if name == selected_domain else '')
        for name in allowed)
    detected = sum(state in ("检测到", "证书有效") for _, state, _ in records)
    unresolved = sum(state in ("未检测到", "未配置", "无法验证", "无法查询") for _, state, _ in records)
    rows = ''.join('''<tr><th>{label}</th><td><span class="domain-state {status}">{state}</span></td>
<td>{detail}</td></tr>'''.format(
        label=h(label), state=h(state), detail=h(detail),
        status="found" if state in ("检测到", "证书有效") else "unresolved")
        for label, state, detail in records)
    tracking = SETTINGS["TRACKING_BASE_URL"] or SETTINGS["OAUTH_BASE_URL"] or "未配置"
    content = '''<section class="workspace-page-head"><div><h1>发送域名管理</h1>
<p class="muted">查看当前登录邮箱的公开 DNS 与跟踪域名状态。</p></div>
<div class="workspace-page-actions">{account_action}</div></section>
<nav class="workspace-section-nav" aria-label="可检查的发件域名">{domain_links}</nav>
<p class="muted">这里列出当前邮箱与已验证代发地址的域名。代发地址的 SMTP 验证不等于域名 DNS 已配置或邮件已送达。</p>
<section class="domain-overview" aria-label="域名概况">
<div class="panel"><span>发件域名</span><strong>{domain}</strong><small>当前检查的域名</small></div>
<div class="panel"><span>检测到的项目</span><strong>{detected}</strong><small>仅表示公开记录可被查询</small></div>
<div class="panel"><span>待核对的项目</span><strong>{unresolved}</strong><small>包括未配置与查询失败</small></div></section>
<section class="panel"><h2>解析与连接检查</h2><p class="muted">跟踪链接源：{tracking}。记录检测为只读结果；仍需核对 SPF/DKIM/DMARC 是否与实际发信路径一致。</p>
<div class="table-wrap"><table><thead><tr><th>项目</th><th>状态</th><th>观测值</th></tr></thead><tbody>{rows}</tbody></table></div></section>
<section class="panel"><h2>发信服务器设置</h2><p>SMTP 登录 IP 白名单无法仅凭 DNS 判断。请在邮箱管理页核对发件账号的登录策略和服务器出口 IP；本页不会把它标记为“已通过”。</p></section>'''.format(
        domain=h(domain), domain_links=domain_links, tracking=h(tracking), rows=rows,
        account_action='<a class="button secondary" href="/account">查看发件授权</a>' if oauth_login.configured(SETTINGS) else '',
        detected=detected, unresolved=unresolved)
    return page("域名状态", content, user)


AUDIT_LABELS = {
    "team_invite": "邀请子账户", "team_reset": "重置子账户邀请", "team_disable": "停用子账户",
    "/account": "保存发件授权", "/account/revoke": "撤销发件授权",
    "/account/aliases/add": "添加代发地址", "/account/aliases/remove": "移除代发地址",
    "/suppressions": "添加不再联系地址", "/suppressions/remove": "移除手动不再联系项",
    "/upload": "上传发送批次",
    "/notifications/preferences": "更新提醒设置",
    "/templates/save": "保存模板", "/templates/copy": "复制模板", "/templates/test": "发送模板测试邮件",
    "/campaigns/from-contacts": "创建联系人任务", "/campaigns": "创建联系人任务",
    "/contacts/add": "添加联系人", "/contacts/import": "导入联系人",
    "/contacts/feedback/import": "导入投诉或无效地址反馈", "/contacts/status": "标记联系人状态",
    "/contacts/reactivate": "恢复手动禁发联系人为可发送",
    "/contacts/merge": "合并联系人", "/contacts/delete": "回收联系人",
    "/contacts/restore": "恢复联系人", "/contacts/categories/create": "创建分类",
    "/contacts/categories/rename": "重命名分类", "/contacts/categories/delete": "删除分类",
    "/contacts/categories/assign": "调整联系人分类",
    "/automations/add": "创建自动化规则", "/automations/toggle": "切换自动化规则",
    "/automations/delete": "删除自动化规则", "/automations/scheduled/add": "创建定时规则",
    "/automations/scheduled/toggle": "切换定时规则", "/automations/scheduled/delete": "删除定时规则",
    "batch.start": "启动批次", "batch.pause": "暂停批次", "batch.resume": "继续批次",
    "batch.cancel": "取消批次", "batch.copy": "复制批次",
}


def audit_action(route):
    if route in AUDIT_LABELS:
        return route, None
    match = re.fullmatch(r"/batches/(\d+)/(start|pause|resume|cancel|copy)", route or "")
    return ("batch." + match.group(2), int(match.group(1))) if match else (None, None)


def audit_page(user, search="", page_number=1):
    search = str(search or "").strip()[:80]
    where = " FROM audit_events WHERE owner_email=?"
    params = [user]
    if search:
        matching_actions = [action for action, label in AUDIT_LABELS.items() if search in label]
        where += " AND (action LIKE ? ESCAPE '!'"
        params.append(contains_pattern(search))
        if matching_actions:
            where += " OR action IN ({})".format(",".join("?" for _ in matching_actions))
            params.extend(matching_actions)
        where += ")"
    with connect(DB_PATH) as db:
        total = db.execute("SELECT count(*)" + where, params).fetchone()[0]
        page_number, pages, offset = page_window(total, page_number, 100)
        rows = db.execute("SELECT action,target_id,created_at" + where +
                          " ORDER BY id DESC LIMIT ? OFFSET ?", params + [100, offset]).fetchall()
    items = ''.join('<tr><td>{}</td><td>{}</td><td>{}</td></tr>'.format(
        h(local_time(row["created_at"])), h(AUDIT_LABELS.get(row["action"], row["action"])),
        row["target_id"] if row["target_id"] is not None else "—") for row in rows)
    def page_link(number, label):
        return '<a href="/audit?{}">{}</a>'.format(h(urlencode({"q": search, "page": number})), label)
    previous_link = page_link(page_number - 1, "上一页") if page_number > 1 else '<span>上一页</span>'
    next_link = page_link(page_number + 1, "下一页") if page_number < pages else '<span>下一页</span>'
    content = '''<section class="workspace-page-head"><div><h1>操作日志</h1>
<p class="muted">查看当前账号的操作记录。</p></div></section><section class="panel">
<p class="muted">记录成功操作的时间、动作与关联批次编号；不记录密码、邮件内容或上传文件。历史操作不会回填。</p>
<form method="get" action="/audit" class="template-list-filter"><input type="search" name="q" value="{search}" placeholder="搜索操作，例如模板或联系人" aria-label="搜索操作"><button class="button" type="submit">搜索</button></form>
<div class="table-wrap"><table><thead><tr><th>时间</th><th>操作</th><th>关联批次编号</th></tr></thead><tbody>{items}</tbody></table></div>
<div class="task-pagination"><p class="muted">符合条件 {total} 条 · 第 {page_number}/{pages} 页 · 每页 100 条</p>
<nav aria-label="操作日志翻页">{previous_link}{next_link}</nav></div></section>'''.format(
        search=h(search), items=items or '<tr><td colspan="3">暂无符合条件的操作记录</td></tr>',
        total=total, page_number=page_number, pages=pages,
        previous_link=previous_link, next_link=next_link)
    return page("操作日志", content, user)


def notifications_page(user, unread=False):
    failures, bounces = notification_preferences(DB_PATH, user)
    rows = list_notifications(DB_PATH, user)
    unread_count = sum(not row["read_at"] for row in rows)
    if unread:
        rows = [row for row in rows if not row["read_at"]]
    items = ''.join('''<tr><td>{time}</td><td>{kind}</td><td><a href="/batches/{batch_id}">{batch}</a></td>
<td>{recipient}</td><td>{state}</td><td>{action}</td></tr>'''.format(
        time=h(local_time(row["observed_at"])),
        kind={"failed": "发送失败", "needs_review": "需人工核对", "bounce": "检测到退信"}[row["kind"]],
        batch_id=row["batch_id"], batch=h(row["batch_name"]), recipient=h(row["recipient_email"]),
        state="已读" if row["read_at"] else "未读",
        action="" if row["read_at"] else '<form method="post" action="/notifications/read">{}<input type="hidden" name="id" value="{}"><button type="submit">标为已读</button></form>'.format(csrf(user), row["id"])
    ) for row in rows)
    content = '''<section class="workspace-page-head"><div><h1>消息提醒</h1>
<p class="muted">最近事件中有 {unread_count} 条未读提醒。</p></div></section><section class="panel"><h2>显示设置</h2>
<p class="muted">显示当前账号最近 100 条发送失败、需人工核对和检测到退信的事件。SMTP 已接受不等于送达；退信依赖 IMAP 识别。提醒仅在 Wismail 页面显示。</p>
<form method="post" action="/notifications/preferences">{csrf}<label><input type="checkbox" name="failures" value="1" {failures}>显示发送失败及需核对</label>
<label><input type="checkbox" name="bounces" value="1" {bounces}>显示检测到的退信</label><button class="button" type="submit">保存提醒设置</button></form></section>
<section class="panel"><div class="section-heading"><h2>最近事件</h2><nav class="automation-filters" aria-label="提醒状态筛选"><a href="/notifications" {all_current}>全部</a><a href="/notifications?unread=1" {unread_current}>未读</a></nav></div>
<div class="table-wrap"><table><thead><tr><th>时间</th><th>事件</th><th>批次</th><th>地址</th><th>状态</th><th>操作</th></tr></thead><tbody>{items}</tbody></table></div></section>'''.format(
        csrf=csrf(user), failures="checked" if failures else "", bounces="checked" if bounces else "",
        unread_count=unread_count,
        all_current='aria-current="page"' if not unread else '',
        unread_current='aria-current="page"' if unread else '',
        items=items or ('<tr><td colspan="6">暂无未读提醒</td></tr>' if unread
                        else '<tr><td colspan="6">暂无符合设置的提醒</td></tr>'))
    return page("提醒", content, user)


def team_login_page(nonce, error=""):
    alert = '<div class="alert">{}</div>'.format(h(error)) if error else ''
    content = '''<section class="panel"><h1>Wismail 子账户登录</h1><p>使用管理员创建的独立 Wismail 账号登录。首次使用请先完成邮箱验证。</p>
{alert}<form method="post" action="/team/login"><input type="hidden" name="nonce" value="{nonce}">
<label>邮箱地址</label><input type="email" name="email" autocomplete="username" required>
<label>Wismail 登录密码</label><input type="password" name="password" autocomplete="current-password" required>
<button class="button" type="submit">登录</button></form><p><a href="/team/activate">使用邀请码激活账号</a> · <a href="/login">使用 Wismail 邮箱账号登录</a></p></section>'''.format(
        alert=alert, nonce=h(nonce))
    return page("子账户登录", content)


def team_activate_page(nonce, error=""):
    alert = '<div class="alert">{}</div>'.format(h(error)) if error else ''
    content = '''<section class="panel"><h1>激活 Wismail 子账户</h1><p>输入管理员提供的邀请码，并用你自己的邮箱应用密码验证发件权限。验证只执行 SMTP 登录，不发送邮件。</p>
{alert}<form method="post" action="/team/activate"><input type="hidden" name="nonce" value="{nonce}">
<label>邮箱地址</label><input type="email" name="email" autocomplete="username" required>
<label>邀请码</label><input name="invite_code" autocomplete="off" required>
<label>SMTP 应用密码</label><input type="password" name="smtp_password" autocomplete="new-password" required>
<label>IMAP 应用密码（可选）</label><input type="password" name="imap_password" autocomplete="new-password">
<label>新 Wismail 登录密码（至少 12 位）</label><input type="password" name="password" autocomplete="new-password" required>
<label>再次输入 Wismail 登录密码</label><input type="password" name="password_repeat" autocomplete="new-password" required>
<button class="button" type="submit">验证并激活</button></form><p><a href="/team/login">返回子账户登录</a></p></section>'''.format(
        alert=alert, nonce=h(nonce))
    return page("激活子账户", content)


def team_page(admin_email, message="", invite=None):
    rows = local_accounts.list_accounts(DB_PATH, admin_email)
    alert = '<div class="notice">{}</div>'.format(h(message)) if message else ''
    if invite:
        alert += '<div class="notice">邮箱：{0}<br>一次性邀请码（24 小时有效）：<code>{1}</code><br>请通过安全方式交给该邮箱使用人；此页面关闭后不再显示。</div>'.format(
            h(invite[0]), h(invite[1]))
    items = ''.join('''<tr><td>{email}</td><td>{status}</td><td>{created}</td><td>
<form method="post" action="/team/reset">{csrf}<input type="hidden" name="email" value="{email}"><button type="submit" onclick="return confirm('重置后会暂停该账号的活动任务，确定继续？')">重置邀请</button></form>
<form method="post" action="/team/disable">{csrf}<input type="hidden" name="email" value="{email}"><button type="submit" onclick="return confirm('停用后会暂停该账号的活动任务，确定继续？')">停用</button></form></td></tr>'''.format(
        email=h(row["mailbox_email"]), status="已激活" if row["active"] else "待激活或已停用",
        created=h(row["created_at"][:10]), csrf=csrf(admin_email)) for row in rows)
    content = '''<section class="panel"><h1>独立子账户</h1><p>每个账号只访问自己的联系人、模板、任务与报表，并用自己的邮箱应用密码发信。管理员只能查看账号状态，不能查看子账户内容。</p>
{alert}<h2>创建账号</h2><form method="post" action="/team/create">{csrf}<label>子账户邮箱（与管理员同域）</label>
<input type="email" name="email" required><button class="button" type="submit">生成邀请码</button></form>
<p>请让新用户打开 <a href="/team/activate">子账户激活页</a> 完成邮箱验证并设置独立密码。</p>
<h2>现有账号</h2><div class="table-wrap"><table><thead><tr><th>邮箱</th><th>状态</th><th>创建日期</th><th>操作</th></tr></thead><tbody>{items}</tbody></table></div></section>'''.format(
        alert=alert, csrf=csrf(admin_email), items=items or '<tr><td colspan="4">暂无子账户</td></tr>')
    return page("子账户", content, admin_email)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        # OAuth callback URLs contain short-lived codes; never write them to access logs.
        return

    def _authorized(self):
        value = self.headers.get("Authorization", "")
        if not value.startswith("Basic "):
            return False
        try:
            supplied = base64.b64decode(value[6:], validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return False
        return hmac.compare_digest(supplied, ADMIN_USER + ":" + ADMIN_PASSWORD)

    def _cookie(self, name):
        cookies = http.cookies.SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
            return cookies[name].value if name in cookies else ""
        except http.cookies.CookieError:
            return ""

    def _public_team_page(self, kind, error=""):
        nonce = secrets.token_urlsafe(24)
        cookie = "wismail_team_nonce={}; Path={}/team/; Max-Age=600; HttpOnly; SameSite=Strict{}".format(
            nonce, URL_PREFIX, self._secure_cookie())
        body = team_login_page(nonce, error) if kind == "login" else team_activate_page(nonce, error)
        self._send(400 if error else 200, body, extra={"Set-Cookie": cookie})

    def _valid_public_nonce(self, form):
        supplied = form.getfirst("nonce", "")
        saved = self._cookie("wismail_team_nonce")
        return bool(saved and supplied and hmac.compare_digest(saved, supplied))

    def _send(self, code, body, content_type="text/html; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if not extra or "Cache-Control" not in extra:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if not extra or "Referrer-Policy" not in extra:
            self.send_header("Referrer-Policy", "same-origin")
        if extra:
            for key, value in extra.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _auth_or_401(self):
        if oauth_login.configured(SETTINGS):
            token = self._cookie("wismail_session")
            self.current_user = oauth_login.read_session(token, SETTINGS)
            if self.current_user:
                if SETTINGS["TEAM_ADMIN_EMAIL"] and not local_accounts.oauth_allowed(DB_PATH, self.current_user):
                    self._send(403, "此 Wismail 账号已停用或尚未激活")
                    return False
                self.login_kind = "oauth"
                return True
            self.current_user = (local_accounts.read_session(DB_PATH, token)
                                 if SETTINGS["TEAM_ADMIN_EMAIL"] else None)
            if self.current_user:
                self.login_kind = "local"
                return True
            self._redirect("/login")
            return False
        if self._authorized():
            self.current_user = "__legacy_admin__"
            self.login_kind = "legacy"
            return True
        self._send(401, "需要登录", extra={"WWW-Authenticate": 'Basic realm="Wismail bulk sender"'})
        return False

    def _redirect(self, destination, cookie=None):
        if self.command == "POST" and getattr(self, "current_user", None):
            action, target_id = audit_action(self._route_path())
            if action:
                record_audit_event(DB_PATH, self.current_user, action, target_id)
        if URL_PREFIX and destination.startswith("/") and not destination.startswith(URL_PREFIX + "/"):
            destination = URL_PREFIX + destination
        headers = {"Location": destination}
        if cookie:
            headers["Set-Cookie"] = cookie
        self._send(303, b"", extra=headers)

    def _secure_cookie(self):
        return "; Secure" if SETTINGS["OAUTH_REDIRECT_URI"].startswith("https://") else ""

    def _route_path(self):
        raw_path = urlparse(self.path).path
        if not URL_PREFIX:
            return raw_path
        if raw_path == URL_PREFIX:
            return "/"
        if raw_path.startswith(URL_PREFIX + "/"):
            return raw_path[len(URL_PREFIX):]
        return None

    def do_GET(self):
        path = self._route_path()
        if path is None:
            self._send(404, "页面不存在")
            return
        tracking = re.fullmatch(r"/track/(o|c)/([A-Za-z0-9_-]+\.[0-9a-f]{64})(\.gif)?", path)
        if tracking:
            kind, token, extension = tracking.groups()
            if (kind == "o") != bool(extension):
                self._send(404, "链接无效")
                return
            try:
                message_id, destination = verify_tracking_token(token, kind, SETTINGS["SESSION_SECRET"])
                if not record_tracking_event(DB_PATH, message_id, kind, self.headers.get("User-Agent", "")):
                    raise ValueError("链接无效")
            except ValueError:
                self._send(404, "链接无效")
                return
            if kind == "o":
                self._send(200, TRACKING_PIXEL, "image/gif", {"Referrer-Policy": "no-referrer"})
            else:
                self._send(303, b"", extra={"Location": destination, "Referrer-Policy": "no-referrer"})
            return
        if path == "/unsubscribe":
            token = parse_qs(urlparse(self.path).query).get("token", [""])[0]
            try:
                verify_unsubscribe_token(token, SETTINGS["SESSION_SECRET"])
            except ValueError:
                self._send(400, "Invalid unsubscribe link")
                return
            content = '<section class="panel"><h1>Unsubscribe</h1><p>Confirm to stop receiving bulk emails from this sender.</p><form method="post" action="/unsubscribe"><input type="hidden" name="token" value="{}"><button class="button" type="submit">Confirm unsubscribe</button></form></section>'.format(h(token))
            self._send(200, page("Confirm unsubscribe", content))
            return
        if path == "/static.css":
            with open(os.path.join(ROOT, "static.css"), "rb") as stream:
                self._send(200, stream.read(), "text/css; charset=utf-8")
            return
        media_match = re.fullmatch(r"/media/([0-9a-f]{32})", path)
        if media_match:
            image = image_store.get_public_image(DB_PATH, media_match.group(1))
            if image is None:
                self._send(404, "图片不存在")
            else:
                self._send(200, image[1], image[0], {"Referrer-Policy": "no-referrer",
                                                    "Cache-Control": "public, max-age=31536000, immutable"})
            return
        if SETTINGS["TEAM_ADMIN_EMAIL"] and path in ("/team/login", "/team/activate"):
            self._public_team_page("login" if path == "/team/login" else "activate")
            return
        if oauth_login.configured(SETTINGS) and path == "/login":
            state, cookie = oauth_login.new_state(SETTINGS)
            header = "wismail_oauth_state={}; Path={}/oauth/callback; Max-Age=600; HttpOnly; SameSite=Lax{}".format(
                cookie, URL_PREFIX, self._secure_cookie())
            self._redirect(oauth_login.authorize_url(SETTINGS, state), cookie=header)
            return
        if oauth_login.configured(SETTINGS) and path == "/oauth/callback":
            query = parse_qs(urlparse(self.path).query)
            cookies = http.cookies.SimpleCookie()
            try:
                cookies.load(self.headers.get("Cookie", ""))
                saved_state = cookies["wismail_oauth_state"].value if "wismail_oauth_state" in cookies else ""
            except http.cookies.CookieError:
                saved_state = ""
            state = query.get("state", [""])[0]
            code = query.get("code", [""])[0]
            if not code or not oauth_login.valid_state(state, saved_state, SETTINGS):
                self._send(400, page("登录失败", '<div class="alert">登录请求已失效，请返回重新登录。</div>'))
                return
            try:
                user = oauth_login.exchange_code(SETTINGS, code)
            except Exception:
                self._send(400, page("登录失败", '<div class="alert">邮箱授权失败，请检查 Wismail 登录配置后重试。</div>'))
                return
            if SETTINGS["TEAM_ADMIN_EMAIL"] and not local_accounts.oauth_allowed(DB_PATH, user):
                self._send(403, "此 Wismail 账号已停用或尚未激活")
                return
            session = oauth_login.new_session(user, SETTINGS)
            header = "wismail_session={}; Path={}/; Max-Age=28800; HttpOnly; SameSite=Lax{}".format(
                session, URL_PREFIX, self._secure_cookie())
            self._redirect("/", cookie=header)
            return
        if oauth_login.configured(SETTINGS) and path == "/logout":
            token = self._cookie("wismail_session")
            is_local = bool(SETTINGS["TEAM_ADMIN_EMAIL"] and local_accounts.read_session(DB_PATH, token))
            if is_local:
                local_accounts.revoke_session(DB_PATH, token)
            self._redirect("/team/login" if is_local else "/login",
                           cookie="wismail_session=; Path={}/; Max-Age=0; HttpOnly; SameSite=Lax{}".format(
                               URL_PREFIX, self._secure_cookie()))
            return
        if not self._auth_or_401():
            return
        if path == "/":
            self._send(200, dashboard(user=self.current_user))
        elif path == "/tasks":
            query = parse_qs(urlparse(self.path).query)
            self._send(200, tasks_page(self.current_user, query.get("source", [""])[0],
                                       query.get("state", [""])[0], query.get("q", [""])[0],
                                       query.get("page", ["1"])[0]))
        elif path == "/team" and SETTINGS["TEAM_ADMIN_EMAIL"]:
            if self.login_kind != "oauth" or self.current_user != SETTINGS["TEAM_ADMIN_EMAIL"]:
                self._send(403, "无权管理子账户")
            else:
                self._send(200, team_page(self.current_user))
        elif path == "/suppressions":
            query = parse_qs(urlparse(self.path).query)
            self._send(200, suppressions_page(self.current_user, query.get("q", [""])[0],
                                              page_number=query.get("page", ["1"])[0]))
        elif path == "/suppressions/export.csv":
            with connect(DB_PATH) as db:
                rows = db.execute("""SELECT recipient_email,owner_email,reason,created_at FROM suppressions
                                     WHERE owner_email IN (?, '*') ORDER BY created_at DESC""",
                                  (self.current_user,)).fetchall()
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(["邮箱", "范围", "原因", "加入时间(UTC)"])
            for row in rows:
                writer.writerow([csv_safe(row["recipient_email"]),
                                 "全局" if row["owner_email"] == "*" else "本账号",
                                 csv_safe(row["reason"]), row["created_at"]])
            self._send(200, b"\xef\xbb\xbf" + output.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                       {"Content-Disposition": 'attachment; filename="wismail-suppressions.csv"'})
        elif path == "/automations":
            query = parse_qs(urlparse(self.path).query)
            self._send(200, automations_page(self.current_user, state=query.get("state", [""])[0]))
        elif path == "/campaigns":
            query = parse_qs(urlparse(self.path).query)
            self._send(200, campaigns_page(self.current_user,
                                           {"template_ids": query.get("template_id", [])}))
        elif path in ("/reports", "/reports/export.csv", "/reports/failures.csv", "/reports/failure-details.csv", "/reports/engagement-details.csv", "/reports/feedback-details.csv"):
            query = parse_qs(urlparse(self.path).query)
            try:
                first, last = report_period(query.get("start", [""])[0], query.get("end", [""])[0])
                if path == "/reports":
                    self._send(200, reports_page(self.current_user, first.isoformat(), last.isoformat(),
                                                 query.get("interval", ["day"])[0]))
                elif path == "/reports/export.csv":
                    data = report_data(DB_PATH, self.current_user, first, last, int(SETTINGS["UTC_OFFSET_HOURS"]))
                    output = io.StringIO()
                    writer = csv.writer(output)
                    writer.writerow(["维度", "日期/发件人/批次", "SMTP 已接受", "观测到打开", "观测到点击", "发送失败/待核对", "检测到退信", "检测到回复"])
                    for kind, rows in (("日期", data["days"]), ("月份", data["months"]), ("年份", data["years"])):
                        for label, values in rows:
                            writer.writerow([kind, label] + [values[key] for key in ("submitted", "opened", "clicked", "failed", "bounced", "replied")])
                    for name, counts in data["devices"]:
                        writer.writerow(["跟踪请求设备类型", DEVICE_LABELS[name], "", counts["opened"],
                                         counts["clicked"], "", "", ""])
                    for values in data["senders"]:
                        writer.writerow(["发件人", csv_safe(values["name"])] +
                                        [values[key] for key in ("submitted", "opened", "clicked", "failed", "bounced", "replied")])
                    for values in data["batches"]:
                        writer.writerow(["批次", csv_safe(values["name"])] +
                                        [values[key] for key in ("submitted", "opened", "clicked", "failed", "bounced", "replied")])
                    self._send(200, b"\xef\xbb\xbf" + output.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                               {"Content-Disposition": 'attachment; filename="wismail-reports.csv"'})
                elif path == "/reports/failures.csv":
                    rows = failure_summary(DB_PATH, self.current_user, first, last, int(SETTINGS["UTC_OFFSET_HOURS"]))
                    output = io.StringIO()
                    writer = csv.writer(output)
                    writer.writerow(["事件", "SMTP 返回码", "邮件数", "最近时间(UTC)", "处理建议"])
                    for row in rows:
                        writer.writerow([EVENT_LABELS[row["kind"]], row["smtp_code"] or "", row["messages"],
                                         row["latest_at"], event_suggestion(row["kind"], row["smtp_code"])])
                    self._send(200, b"\xef\xbb\xbf" + output.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                               {"Content-Disposition": 'attachment; filename="wismail-failures.csv"'})
                elif path == "/reports/failure-details.csv":
                    kind = query.get("kind", [""])[0] or None
                    raw_code = query.get("code", [""])[0]
                    if raw_code and raw_code != "none" and not re.fullmatch(r"[1-5][0-9]{2}", raw_code):
                        raise ValueError("SMTP 返回码无效")
                    code = None if not raw_code else "none" if raw_code == "none" else int(raw_code)
                    rows = failure_details(DB_PATH, self.current_user, first, last,
                                           int(SETTINGS["UTC_OFFSET_HOURS"]), kind, code)
                    output = io.StringIO()
                    writer = csv.writer(output)
                    writer.writerow(["事件时间(UTC)", "批次编号", "批次名称", "表格行号", "收件邮箱", "发件邮箱",
                                     "事件", "SMTP 返回码", "详情", "处理建议"])
                    for row in rows:
                        writer.writerow([row["observed_at"], row["batch_id"], csv_safe(row["batch_name"]),
                                         row["row_number"], csv_safe(row["recipient_email"]),
                                         csv_safe(row["sender_email"]), EVENT_LABELS[row["kind"]],
                                         row["smtp_code"] or "", csv_safe(row["detail"]),
                                         csv_safe(event_suggestion(row["kind"], row["smtp_code"]))])
                    self._send(200, b"\xef\xbb\xbf" + output.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                               {"Content-Disposition": 'attachment; filename="wismail-failure-details.csv"'})
                elif path == "/reports/engagement-details.csv":
                    kind = query.get("kind", [""])[0] or None
                    rows = engagement_details(DB_PATH, self.current_user, first, last,
                                              int(SETTINGS["UTC_OFFSET_HOURS"]), kind)
                    output = io.StringIO()
                    writer = csv.writer(output)
                    writer.writerow(["首次请求时间(UTC)", "批次编号", "批次名称", "表格行号", "收件邮箱",
                                     "发件邮箱", "事件", "请求设备类型"])
                    for row in rows:
                        device = row["device"] if row["device"] in DEVICE_LABELS else "unknown"
                        writer.writerow([row["observed_at"], row["batch_id"], csv_safe(row["batch_name"]),
                                         row["row_number"], csv_safe(row["recipient_email"]),
                                         csv_safe(row["sender_email"]), "观测到打开" if row["kind"] == "opened" else "观测到点击",
                                         DEVICE_LABELS[device]])
                    self._send(200, b"\xef\xbb\xbf" + output.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                               {"Content-Disposition": 'attachment; filename="wismail-engagement-details.csv"'})
                else:
                    kind = query.get("kind", [""])[0] or None
                    rows = feedback_details(DB_PATH, self.current_user, first, last,
                                            int(SETTINGS["UTC_OFFSET_HOURS"]), kind)
                    output = io.StringIO()
                    writer = csv.writer(output)
                    writer.writerow(["检测时间(UTC)", "批次编号", "批次名称", "表格行号", "收件邮箱",
                                     "发件邮箱", "事件"])
                    for row in rows:
                        writer.writerow([row["observed_at"], row["batch_id"], csv_safe(row["batch_name"]),
                                         row["row_number"], csv_safe(row["recipient_email"]),
                                         csv_safe(row["sender_email"]),
                                         "检测到退信" if row["kind"] == "bounced" else "检测到回复"])
                    self._send(200, b"\xef\xbb\xbf" + output.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                               {"Content-Disposition": 'attachment; filename="wismail-feedback-details.csv"'})
            except ValueError as exc:
                self._send(400, page("统计报表", '<section class="panel"><h1>日期无效</h1><p>{}</p><a href="/reports">返回统计报表</a></section>'.format(h(exc)), self.current_user))
        elif path == "/templates":
            query = parse_qs(urlparse(self.path).query)
            try:
                body = templates_page(self.current_user,
                                      selected_id=int(query.get("id", ["0"])[0] or "0"),
                                      selected_version=int(query["version"][0]) if query.get("version") else None,
                                      preview_contact_id=int(query.get("contact_id", ["0"])[0] or "0"),
                                      precheck=query.get("check", [""])[0] == "1",
                                      search=query.get("q", [""])[0],
                                       page_number=query.get("page", ["1"])[0],
                                       reference_id=query.get("reference", [""])[0])
            except ValueError:
                self._send(404, "模板不存在")
                return
            self._send(200, body)
        elif path == "/contacts":
            query = parse_qs(urlparse(self.path).query)
            self._send(200, contacts_page(self.current_user, search=query.get("q", [""])[0],
                                          status=query.get("status", [""])[0],
                                          category=query.get("category", [""])[0],
                                          recycle=query.get("recycle", [""])[0] == "1",
                                          page_number=query.get("page", ["1"])[0],
                                          saved_state=query.get("saved", [""])[0]))
        elif path == "/contacts/export.csv":
            with connect(DB_PATH) as db:
                rows = db.execute("""SELECT c.*, (SELECT email FROM contacts p WHERE p.id=c.merged_into_contact_id) AS merged_to_email,
                                     (SELECT group_concat(g.name, ', ') FROM contact_category_links l
                                     JOIN contact_categories g ON g.id=l.category_id WHERE l.contact_id=c.id) AS categories
                                     FROM contacts c WHERE c.owner_email=? ORDER BY c.id""", (self.current_user,)).fetchall()
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(["邮箱", "姓名", "性别", "生日", "手机", "地区", "分类", "状态", "状态原因", "回收时间", "合并至邮箱"] + ["变量{}".format(i) for i in range(1, 11)])
            for row in rows:
                custom = json.loads(row["custom_json"])
                values = [row["email"], row["name"], row["gender"], row["birthday"], row["phone"], row["region"],
                          row["categories"], row["status"], row["status_reason"], row["deleted_at"], row["merged_to_email"]]
                values += [custom.get("custom_" + str(i), "") for i in range(1, 11)]
                writer.writerow([csv_safe(value) for value in values])
            self._send(200, b"\xef\xbb\xbf" + output.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                       {"Content-Disposition": 'attachment; filename="wismail-contacts.csv"'})
        elif path == "/account" and oauth_login.configured(SETTINGS):
            self._send(200, account_page(self.current_user))
        elif path == "/domains":
            query = parse_qs(urlparse(self.path).query)
            self._send(200, domains_page(self.current_user, query.get("domain", [""])[0]))
        elif path == "/audit":
            query = parse_qs(urlparse(self.path).query)
            self._send(200, audit_page(self.current_user, query.get("q", [""])[0],
                                       query.get("page", ["1"])[0]))
        elif path == "/notifications":
            query = parse_qs(urlparse(self.path).query)
            self._send(200, notifications_page(self.current_user, unread=query.get("unread", [""])[0] == "1"))
        elif path == "/editor.js":
            with open(os.path.join(ROOT, "editor.js"), "rb") as stream:
                self._send(200, stream.read(), "text/javascript; charset=utf-8")
        elif path == "/template.xlsx":
            self._send(200, build_template(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                       {"Content-Disposition": 'attachment; filename="wismail-upload-template.xlsx"'})
        else:
            match = re.match(r"^/batches/(\d+)(/export\.csv|/events\.csv)?$", path)
            if not match:
                self._send(404, page("未找到", '<div class="empty">页面不存在。<a href="/">返回首页</a></div>', self.current_user))
                return
            batch_id = int(match.group(1))
            if match.group(2) == "/events.csv":
                with connect(DB_PATH) as db:
                    owned = db.execute("SELECT 1 FROM batches WHERE id=? AND owner_email=?", (batch_id, self.current_user)).fetchone()
                    events = db.execute("""SELECT m.row_number,e.observed_at,e.kind,e.smtp_code,e.detail
                                           FROM delivery_events e JOIN messages m ON m.id=e.message_id
                                           WHERE m.batch_id=? ORDER BY e.id""", (batch_id,)).fetchall() if owned else None
                if events is None:
                    self._send(404, "批次不存在")
                    return
                output = io.StringIO()
                writer = csv.writer(output)
                writer.writerow(["表格行号", "事件时间(UTC)", "事件", "SMTP 返回码", "详情", "建议"])
                for item in events:
                    writer.writerow([item["row_number"], item["observed_at"],
                                     csv_safe(EVENT_LABELS.get(item["kind"], item["kind"])), item["smtp_code"] or "",
                                     csv_safe(item["detail"]), csv_safe(event_suggestion(item["kind"], item["smtp_code"]))])
                self._send(200, b"\xef\xbb\xbf" + output.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                           {"Content-Disposition": 'attachment; filename="wismail-batch-{}-events.csv"'.format(batch_id)})
            elif match.group(2):
                with connect(DB_PATH) as db:
                    batch = db.execute("SELECT id FROM batches WHERE id=? AND owner_email=?", (batch_id, self.current_user)).fetchone()
                    rows = db.execute("""SELECT row_number,recipient_email,subject,template_name,template_version,variant,
                                               status,scheduled_at,submitted_at,opened_at,clicked_at,bounced_at,replied_at,last_error
                                        FROM messages WHERE batch_id=? ORDER BY row_number""", (batch_id,)).fetchall() if batch else None
                if rows is None:
                    self._send(404, "批次不存在")
                    return
                output = io.StringIO()
                writer = csv.writer(output)
                writer.writerow(["表格行号", "收件邮箱", "邮件主题", "模板名称", "模板版本", "A/B组", "状态", "计划时间(UTC)", "提交时间(UTC)", "首次打开请求(UTC)", "首次点击(UTC)", "退信时间(UTC)", "回复时间(UTC)", "原因"])
                for row in rows:
                    writer.writerow([csv_safe(value) for value in row])
                self._send(200, b"\xef\xbb\xbf" + output.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                           {"Content-Disposition": 'attachment; filename="wismail-batch-{}.csv"'.format(batch_id)})
            else:
                rendered = batch_page(batch_id, user=self.current_user)
                self._send(200 if rendered else 404, rendered or "批次不存在")

    def _form(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > attachment_store.MAX_FILE_BYTES + 1024 * 1024:
            raise ValueError("上传请求过大或为空")
        return cgi.FieldStorage(fp=self.rfile, headers=self.headers,
                                environ={"REQUEST_METHOD": "POST", "CONTENT_TYPE": self.headers.get("Content-Type", "")},
                                keep_blank_values=True)

    def do_POST(self):
        if self._route_path() == "/ses/sns":
            if not SETTINGS["SES_SNS_TOPIC_ARN"]:
                self._send(404, "SES 回调未启用")
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > 262144:
                    raise ValueError("SNS 消息大小无效")
                envelope = verify_sns(self.rfile.read(length), SETTINGS["SES_SNS_TOPIC_ARN"])
                if envelope["Type"] == "SubscriptionConfirmation":
                    confirm_sns_subscription(envelope)
                else:
                    try:
                        event = ses_feedback(envelope)
                    except ValueError as exc:
                        # The topic may carry an unrelated or malformed SES
                        # message. Once SNS is verified, acknowledge it so
                        # SNS does not retry a payload we cannot use.
                        logging.warning("Verified SNS notification ignored: %s", exc)
                        event = None
                    if event:
                        record_ses_feedback(DB_PATH, event)
            except ValueError as exc:
                logging.warning("SES SNS notification rejected: %s", exc)
                self._send(400, "SNS 消息无效")
                return
            except OSError:
                self._send(503, "SNS 验证暂时失败")
                return
            self._send(200, "ok")
            return
        if self._route_path() == "/unsubscribe":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > 4096:
                    raise ValueError("Invalid unsubscribe request size")
                one_click_token = parse_qs(urlparse(self.path).query).get("token", [""])[0]
                if one_click_token and self.headers.get("Content-Type", "").split(";", 1)[0].lower() not in (
                        "application/x-www-form-urlencoded", "multipart/form-data"):
                    raise ValueError("Invalid one-click content type")
                form = self._form()
                if one_click_token and form.getfirst("List-Unsubscribe", "") != "One-Click":
                    raise ValueError("Invalid one-click marker")
                token = one_click_token or form.getfirst("token", "")
                owner, recipient = verify_unsubscribe_token(token, SETTINGS["SESSION_SECRET"])
                add_suppression(DB_PATH, recipient, "收件人退订", owner)
                with connect(DB_PATH) as db:
                    row = db.execute("SELECT id FROM contacts WHERE owner_email=? AND email=?", (owner, recipient)).fetchone()
                if row:
                    set_contact_status(DB_PATH, owner, row["id"], "unsubscribed", "收件人退订")
            except (ValueError, KeyError):
                self._send(400, "Invalid unsubscribe link")
                return
            if one_click_token:
                self._send(200, "ok", "text/plain; charset=utf-8")
            else:
                self._send(200, page("Unsubscribed", '<section class="panel"><h1>Unsubscribed</h1><p>This address will no longer receive bulk emails from this sender.</p></section>'))
            return
        if SETTINGS["TEAM_ADMIN_EMAIL"] and self._route_path() in ("/team/login", "/team/activate"):
            kind = "login" if self._route_path() == "/team/login" else "activate"
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > 4096:
                    raise ValueError("请求大小无效")
                form = self._form()
                if not self._valid_public_nonce(form):
                    raise ValueError("页面已过期，请刷新后重试")
                if kind == "login":
                    token = local_accounts.login(DB_PATH, form.getfirst("email", ""),
                                                 form.getfirst("password", ""))
                    cookie = "wismail_session={}; Path={}/; Max-Age=28800; HttpOnly; SameSite=Lax{}".format(
                        token, URL_PREFIX, self._secure_cookie())
                    self._redirect("/", cookie=cookie)
                else:
                    password = form.getfirst("password", "")
                    if password != form.getfirst("password_repeat", ""):
                        raise ValueError("两次输入的 Wismail 密码不一致")
                    local_accounts.activate_account(DB_PATH, form.getfirst("email", ""),
                                                    form.getfirst("invite_code", ""),
                                                    form.getfirst("smtp_password", ""),
                                                    form.getfirst("imap_password", ""), password, SETTINGS)
                    self._send(200, page("激活成功", '<section class="panel"><h1>账号已激活</h1><p>现在可以用独立的 Wismail 密码登录。</p><a href="/team/login">前往登录</a></section>'))
            except Exception as exc:
                logging.warning("Local account %s rejected: %s", kind, type(exc).__name__)
                self._public_team_page(kind, "登录失败，请核对账号和密码" if kind == "login"
                                       else "激活失败，请核对邀请码、邮箱应用密码和新密码")
            return
        if not self._auth_or_401():
            return
        path = self._route_path()
        if path is None:
            self._send(404, "操作不存在")
            return
        try:
            form = self._form()
            expected_csrf = (oauth_login.csrf_token(self.current_user, SETTINGS)
                             if oauth_login.configured(SETTINGS) else CSRF_TOKEN)
            if not hmac.compare_digest(form.getfirst("csrf", ""), expected_csrf):
                self._send(403, "请求校验失败，请刷新页面后重试")
                return
            if path == "/media/upload":
                try:
                    item = form["file"] if "file" in form else None
                    if item is None or not getattr(item, "filename", None):
                        raise ValueError("请选择图片")
                    max_bytes = image_store.limits(SETTINGS)[0]
                    result = image_store.upload(DB_PATH, self.current_user, item.filename,
                                                item.file.read(max_bytes + 1), SETTINGS)
                    self._send(201, json.dumps(result), "application/json; charset=utf-8")
                except ValueError as exc:
                    self._send(400, json.dumps({"error": str(exc)}), "application/json; charset=utf-8")
                except (OSError, sqlite3.Error):
                    logging.exception("Image upload failed")
                    self._send(503, json.dumps({"error": "图片暂时无法保存，请稍后重试"}),
                               "application/json; charset=utf-8")
                return
            if path == "/attachments/upload":
                try:
                    item = form["file"] if "file" in form else None
                    if item is None or not getattr(item, "filename", None):
                        raise ValueError("请选择附件")
                    result = attachment_store.upload(DB_PATH, self.current_user, item.filename,
                                                     item.file.read(attachment_store.MAX_FILE_BYTES + 1))
                    self._send(201, json.dumps(result), "application/json; charset=utf-8")
                except ValueError as exc:
                    self._send(400, json.dumps({"error": str(exc)}), "application/json; charset=utf-8")
                except (OSError, sqlite3.Error):
                    logging.exception("Attachment upload failed")
                    self._send(503, json.dumps({"error": "附件暂时无法保存"}), "application/json; charset=utf-8")
                return
            if path == "/attachments/delete":
                attachment_store.delete(DB_PATH, self.current_user, form.getfirst("attachment_id", ""))
                self._redirect("/templates")
                return
            if path == "/templates/import":
                try:
                    if form.getfirst("source", "") == "url":
                        result = template_import.fetch_url(form.getfirst("url", ""))
                    else:
                        item = form["file"] if "file" in form else None
                        if item is None or not getattr(item, "filename", None):
                            raise ValueError("请选择导入文件")
                        result = template_import.parse_file(item.filename,
                                                            item.file.read(template_import.MAX_IMPORT_BYTES + 1))
                    self._send(200, json.dumps(result), "application/json; charset=utf-8")
                except ValueError as exc:
                    self._send(400, json.dumps({"error": str(exc)}), "application/json; charset=utf-8")
                except (OSError, sqlite3.Error) as exc:
                    logging.warning("Template import failed: %s", type(exc).__name__)
                    self._send(503, json.dumps({"error": "导入失败，请检查文件或网页地址"}),
                               "application/json; charset=utf-8")
                return
            if path == "/media/delete":
                try:
                    image_store.delete(DB_PATH, self.current_user, form.getfirst("image_id", ""))
                except (OSError, sqlite3.Error):
                    logging.exception("Image deletion failed")
                    self._send(503, templates_page(self.current_user, "图片暂时无法删除，请稍后重试"))
                    return
                self._redirect("/templates")
                return
            if path in ("/team/create", "/team/reset", "/team/disable") and SETTINGS["TEAM_ADMIN_EMAIL"]:
                if self.login_kind != "oauth" or self.current_user != SETTINGS["TEAM_ADMIN_EMAIL"]:
                    self._send(403, "无权管理子账户")
                    return
                email = form.getfirst("email", "")
                if path == "/team/create":
                    invite = local_accounts.create_invite(DB_PATH, email, self.current_user)
                    record_audit_event(DB_PATH, self.current_user, "team_invite")
                    self._send(200, team_page(self.current_user, invite=invite))
                elif path == "/team/reset":
                    invite = local_accounts.reset_invite(DB_PATH, email, self.current_user)
                    record_audit_event(DB_PATH, self.current_user, "team_reset")
                    self._send(200, team_page(self.current_user, invite=invite))
                else:
                    local_accounts.disable_account(DB_PATH, email, self.current_user)
                    record_audit_event(DB_PATH, self.current_user, "team_disable")
                    self._send(200, team_page(self.current_user, message="子账户已停用，活动任务已暂停"))
                return
            if path == "/account" and oauth_login.configured(SETTINGS):
                smtp_password = form.getfirst("smtp_password", "")
                imap_password = form.getfirst("imap_password", "")
                if not SETTINGS["CREDENTIAL_KEY"]:
                    raise ValueError("服务器尚未配置凭证加密密钥")
                try:
                    verify_mailbox_auth(self.current_user, smtp_password, imap_password, SETTINGS)
                except Exception:
                    raise ValueError("邮箱授权验证失败，请检查服务器地址和应用密码")
                save_mailbox_auth(DB_PATH, self.current_user, smtp_password, imap_password, SETTINGS["CREDENTIAL_KEY"])
                record_audit_event(DB_PATH, self.current_user, "/account")
                self._send(200, account_page(self.current_user, success=True))
                return
            if path == "/account/revoke" and oauth_login.configured(SETTINGS):
                revoke_mailbox_auth(DB_PATH, self.current_user)
                self._redirect("/account")
                return
            if path == "/account/aliases/add" and oauth_login.configured(SETTINGS):
                try:
                    verify_sender_alias(DB_PATH, self.current_user, form.getfirst("alias_email", ""), SETTINGS)
                except Exception:
                    raise ValueError("代发地址验证失败；请检查 Wismail 代发权限及 SMTP 连接")
                self._redirect("/account")
                return
            if path == "/account/aliases/remove" and oauth_login.configured(SETTINGS):
                remove_sender_alias(DB_PATH, self.current_user, form.getfirst("alias_email", ""))
                self._redirect("/account")
                return
            if path == "/suppressions":
                add_suppression(DB_PATH, form.getfirst("email", ""), owner_email=self.current_user)
                self._redirect("/")
                return
            if path == "/suppressions/remove":
                remove_manual_suppression(DB_PATH, self.current_user, form.getfirst("email", ""))
                self._redirect("/suppressions")
                return
            if path == "/notifications/preferences":
                save_notification_preferences(DB_PATH, self.current_user,
                                              form.getfirst("failures", "") == "1",
                                              form.getfirst("bounces", "") == "1")
                self._redirect("/notifications")
                return
            if path == "/notifications/read":
                mark_notification_read(DB_PATH, self.current_user, int(form.getfirst("id", "0")))
                self._redirect("/notifications")
                return
            if path == "/automations/add":
                save_automation_rule(DB_PATH, self.current_user, form.getfirst("event_kind", ""),
                                     form.getfirst("category_name", ""), form.getfirst("followup_template_id", ""))
                self._redirect("/automations")
                return
            if path == "/automations/toggle":
                set_automation_rule(DB_PATH, self.current_user, int(form.getfirst("id", "0")),
                                    form.getfirst("enabled", "") == "1")
                self._redirect("/automations")
                return
            if path == "/automations/delete":
                delete_automation_rule(DB_PATH, self.current_user, int(form.getfirst("id", "0")))
                self._redirect("/automations")
                return
            if path == "/automations/scheduled/add":
                save_scheduled_rule(DB_PATH, self.current_user, form.getfirst("kind", ""),
                                    form.getfirst("schedule_value", ""), form.getfirst("target_category", ""),
                                    form.getfirst("template_id", ""))
                self._redirect("/automations")
                return
            if path == "/automations/scheduled/toggle":
                set_scheduled_rule(DB_PATH, self.current_user, int(form.getfirst("id", "0")),
                                   form.getfirst("enabled", "") == "1")
                self._redirect("/automations")
                return
            if path == "/automations/scheduled/delete":
                delete_scheduled_rule(DB_PATH, self.current_user, int(form.getfirst("id", "0")))
                self._redirect("/automations")
                return
            if path == "/templates/save":
                template_id, _ = save_template(DB_PATH, self.current_user, form.getfirst("name", ""),
                                               form.getfirst("subject", ""), form.getfirst("body_text", ""),
                                               form.getfirst("body_html", ""), int(form.getfirst("id", "0") or "0"),
                                               form.getfirst("text_mode", "auto"),
                                               attachment_ids=form.getlist("attachment_id"))
                self._redirect("/templates" if form.getfirst("return_to", "") == "list" else
                               "/templates?id={}".format(template_id))
                return
            if path == "/templates/copy":
                template_id, _ = copy_template(DB_PATH, self.current_user,
                                               int(form.getfirst("template_id", "0")),
                                               form.getfirst("name", ""),
                                               int(form.getfirst("version", "0")))
                self._redirect("/templates?id={}".format(template_id))
                return
            if path == "/campaigns/from-contacts":
                batch_id = create_contact_campaign(DB_PATH, self.current_user, form.getfirst("name", ""),
                                                   int(form.getfirst("template_id", "0")), form.getfirst("category", ""))
                self._redirect("/batches/{}".format(batch_id))
                return
            if path == "/campaigns":
                values = {key: form.getfirst(key, "") for key in
                          ("name", "include_category", "exclude_category", "email_contains",
                           "email_excludes", "exclude_sent_days", "opened_days", "clicked_days")}
                values["template_ids"] = form.getlist("template_id")
                values["ab_mode"] = form.getfirst("ab_mode", "")
                values["quick_name"] = form.getfirst("quick_name", "")
                values["quick_template_id"] = form.getfirst("quick_template_id", "")
                values["quick_category"] = form.getfirst("quick_category", "")
                try:
                    mode = form.getfirst("mode", "")
                    if mode == "quick":
                        account = mailbox_settings(DB_PATH, self.current_user, SETTINGS)
                        if not account or not all(account.get(k) for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM")):
                            raise ValueError("请先在“发件账号管理”中配置 SMTP 应用密码")
                        try:
                            quick_template_id = int(values["quick_template_id"])
                        except (TypeError, ValueError):
                            raise ValueError("请选择一个邮件模板")
                        quick_name = values["quick_name"].strip()
                        if not quick_name:
                            quick_name = "快速发送 " + (utcnow() + dt.timedelta(
                                hours=int(SETTINGS["UTC_OFFSET_HOURS"]))).strftime("%Y-%m-%d %H:%M")
                        batch_id = create_contact_campaign(DB_PATH, self.current_user, quick_name,
                                                           quick_template_id, values["quick_category"].strip())
                        schedule_batch(DB_PATH, batch_id, "now", int(SETTINGS["MIN_INTERVAL_SECONDS"]),
                                       int(SETTINGS["UTC_OFFSET_HOURS"]), False, False, "",
                                       account["SMTP_FROM"], None, [account["SMTP_FROM"]])
                        self._redirect("/batches/{}".format(batch_id))
                    elif mode == "preview":
                        messages = prepare_contact_campaign(DB_PATH, self.current_user,
                                                            values["template_ids"], values)
                        self._send(200, campaigns_page(self.current_user, values, messages))
                    elif mode == "create":
                        batch_id = create_contact_campaign(DB_PATH, self.current_user,
                                                           values["name"], values["template_ids"], filters=values)
                        self._redirect("/batches/{}".format(batch_id))
                    else:
                        raise ValueError("请选择预览或创建批次")
                except ValueError as exc:
                    self._send(400, campaigns_page(self.current_user, values, error=str(exc)))
                return
            if path == "/templates/test":
                if form.getfirst("confirm_test", "") != "1":
                    raise ValueError("请明确确认发送测试邮件")
                template_id = int(form.getfirst("template_id", "0"))
                version_text = form.getfirst("version", "")
                version = int(version_text) if version_text else None
                send_template_test(DB_PATH, self.current_user, template_id,
                                   int(form.getfirst("contact_id", "0")), form.getfirst("recipient", ""), SETTINGS,
                                   version)
                self._redirect("/templates?id={}{}".format(template_id,
                               "&version={}".format(version) if version else ""))
                return
            if path == "/contacts/add":
                contact_id = save_contact(DB_PATH, self.current_user,
                                          {key: form.getfirst(key, "") for key in ("email", "name", "categories")},
                                          merge_existing=True)
                with connect(DB_PATH) as db:
                    saved = db.execute("SELECT email,deleted_at,merged_into_contact_id FROM contacts WHERE id=? AND owner_email=?",
                                       (contact_id, self.current_user)).fetchone()
                saved_state = "merged" if saved["merged_into_contact_id"] else "archived" if saved["deleted_at"] else "active"
                query = {"q": saved["email"], "saved": saved_state}
                if saved["deleted_at"]:
                    query["recycle"] = "1"
                self._redirect("/contacts?{}#contact-list".format(urlencode(query)))
                return
            if path == "/contacts/import":
                item = form["file"] if "file" in form else None
                if item is None or not getattr(item, "filename", None):
                    raise ValueError("请选择联系人文件")
                import_contacts(DB_PATH, self.current_user, parse_contacts_upload(item.filename, item.file.read(MAX_UPLOAD_BYTES + 1)))
                self._redirect("/contacts")
                return
            if path == "/contacts/feedback/import":
                item = form["file"] if "file" in form else None
                if item is None or not getattr(item, "filename", None):
                    raise ValueError("请选择反馈 CSV")
                result = import_provider_feedback(DB_PATH, self.current_user,
                                                  form.getfirst("source_name", ""), item.filename,
                                                  item.file.read(MAX_UPLOAD_BYTES + 1))
                notice = ("此文件已导入，无需重复处理" if result is None else
                          "已导入 {} 条反馈，更新 {} 位联系人，停止 {} 封排队邮件".format(*result))
                if result is not None:
                    record_audit_event(DB_PATH, self.current_user, "/contacts/feedback/import")
                self._send(200, contacts_page(self.current_user, notice=notice))
                return
            if path == "/contacts/status":
                set_contact_status(DB_PATH, self.current_user, int(form.getfirst("id", "0")), form.getfirst("status", ""))
                self._redirect("/contacts")
                return
            if path == "/contacts/reactivate":
                contact_id = int(form.getfirst("id", "0"))
                reactivate_manual_contact(DB_PATH, self.current_user, contact_id)
                with connect(DB_PATH) as db:
                    email = db.execute("SELECT email FROM contacts WHERE id=? AND owner_email=?",
                                       (contact_id, self.current_user)).fetchone()["email"]
                self._redirect("/contacts?{}#contact-list".format(urlencode({"q": email})))
                return
            if path == "/contacts/merge":
                merge_contacts(DB_PATH, self.current_user, form.getfirst("primary_email", ""),
                               form.getfirst("secondary_email", ""))
                self._redirect("/contacts")
                return
            if path == "/contacts/categories/create":
                create_category(DB_PATH, self.current_user, form.getfirst("name", ""))
                self._redirect("/contacts")
                return
            if path == "/contacts/categories/rename":
                rename_category(DB_PATH, self.current_user, int(form.getfirst("id", "0")), form.getfirst("name", ""))
                self._redirect("/contacts")
                return
            if path == "/contacts/categories/delete":
                delete_category(DB_PATH, self.current_user, int(form.getfirst("id", "0")))
                self._redirect("/contacts")
                return
            if path == "/contacts/categories/assign":
                action = form.getfirst("action", "")
                if action not in ("add", "remove"):
                    raise ValueError("分类操作无效")
                set_contact_category(DB_PATH, self.current_user, int(form.getfirst("contact_id", "0")),
                                     int(form.getfirst("category_id", "0")), action == "add")
                self._redirect("/contacts")
                return
            if path in ("/contacts/delete", "/contacts/restore"):
                set_contact_deleted(DB_PATH, self.current_user, int(form.getfirst("id", "0")), path.endswith("delete"))
                self._redirect("/contacts")
                return
            if path == "/upload":
                item = form["file"] if "file" in form else None
                if item is None or not getattr(item, "filename", None):
                    raise ValueError("请选择 Excel 或 CSV 文件")
                data = item.file.read(MAX_UPLOAD_BYTES + 1)
                messages = parse_upload(item.filename, data)
                batch_id = create_draft(DB_PATH, form.getfirst("name", ""), messages, self.current_user)
                self._redirect("/batches/{}".format(batch_id))
                return
            match = re.match(r"^/batches/(\d+)/(start|pause|resume|cancel|copy)$", path)
            if not match:
                self._send(404, "操作不存在")
                return
            batch_id, action = int(match.group(1)), match.group(2)
            with connect(DB_PATH) as db:
                owned = db.execute("SELECT 1 FROM batches WHERE id=? AND owner_email=?", (batch_id, self.current_user)).fetchone()
            if not owned:
                self._send(404, "批次不存在")
                return
            if action == "copy":
                new_id = copy_batch(DB_PATH, self.current_user, batch_id, form.getfirst("name", ""))
                self._redirect("/batches/{}".format(new_id))
                return
            if action == "start":
                account = mailbox_settings(DB_PATH, self.current_user, SETTINGS)
                if not account or not all(account.get(k) for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM")):
                    raise ValueError("请先配置此邮箱的 SMTP 发件授权")
                interval = int(form.getfirst("interval", "0"))
                if interval < int(SETTINGS["MIN_INTERVAL_SECONDS"]):
                    raise ValueError("发送间隔小于服务器允许的最短间隔")
                track_open = form.getfirst("track_open", "") == "1"
                track_click = form.getfirst("track_click", "") == "1"
                if (track_open or track_click) and not tracking_ready(SETTINGS):
                    raise ValueError("跟踪需要 HTTPS 网站地址和至少 32 位的签名密钥")
                start = "now" if form.getfirst("immediate", "") == "1" else form.getfirst("start", "")
                hourly_text = form.getfirst("hourly_limit", "").strip()
                if hourly_text:
                    try:
                        hourly_limit = int(hourly_text)
                    except ValueError:
                        raise ValueError("本批次每小时上限须为整数")
                    if hourly_limit > int(SETTINGS["HOURLY_LIMIT"]):
                        raise ValueError("本批次每小时上限不能超过邮箱总上限")
                else:
                    hourly_limit = None
                senders = form.getlist("sender_email") or [account["SMTP_FROM"]]
                if len(senders) > 10:
                    raise ValueError("每批最多选择 10 个发件地址")
                for sender in senders:
                    if sender.lower() != account["SMTP_FROM"].lower():
                        try:
                            verify_sender_alias(DB_PATH, self.current_user, sender, SETTINGS)
                        except Exception:
                            raise ValueError("代发地址验证失败；请检查 Wismail 代发权限")
                schedule_batch(DB_PATH, batch_id, start, interval, int(SETTINGS["UTC_OFFSET_HOURS"]),
                               track_open, track_click, form.getfirst("reply_to", ""), account["SMTP_FROM"], hourly_limit,
                               senders)
            elif action == "pause":
                set_batch_state(DB_PATH, batch_id, "paused")
            elif action == "resume":
                set_batch_state(DB_PATH, batch_id, "active", SETTINGS)
            else:
                cancel_batch(DB_PATH, batch_id)
            self._redirect("/batches/{}".format(batch_id))
        except (ValueError, KeyError) as exc:
            if path.startswith("/team/") and SETTINGS["TEAM_ADMIN_EMAIL"]:
                self._send(400, team_page(self.current_user, message=str(exc)))
                return
            if path in ("/templates/save", "/templates/copy", "/templates/test", "/campaigns/from-contacts",
                        "/media/delete", "/attachments/delete"):
                self._send(400, templates_page(self.current_user, str(exc)))
                return
            if path.startswith("/contacts"):
                self._send(400, contacts_page(self.current_user, str(exc)))
                return
            if path.startswith("/automations"):
                self._send(400, automations_page(self.current_user, str(exc)))
                return
            if path.startswith("/notifications"):
                self._send(400, notifications_page(self.current_user))
                return
            if path.startswith("/suppressions"):
                self._send(400, suppressions_page(self.current_user, error=str(exc)))
                return
            if path.startswith("/account") and oauth_login.configured(SETTINGS):
                self._send(400, account_page(self.current_user, str(exc)))
                return
            if path == "/campaigns":
                self._send(400, campaigns_page(self.current_user, values if "values" in locals() else {}, error=str(exc)))
                return
            match = re.match(r"^/batches/(\d+)/", path)
            rendered = batch_page(int(match.group(1)), str(exc), self.current_user) if match else dashboard(str(exc), self.current_user)
            self._send(400, rendered or dashboard(str(exc), self.current_user))


def main():
    if URL_PREFIX and (not URL_PREFIX.startswith("/") or "//" in URL_PREFIX or "?" in URL_PREFIX):
        raise SystemExit("WISMAIL_URL_PREFIX 必须是以 / 开头的路径，例如 /bulk")
    oauth_keys = ("OAUTH_BASE_URL", "OAUTH_CLIENT_ID", "OAUTH_CLIENT_SECRET", "OAUTH_REDIRECT_URI", "SESSION_SECRET")
    if any(SETTINGS.get(key) for key in oauth_keys):
        if not oauth_login.configured(SETTINGS):
            raise SystemExit("mailcow OAuth2 配置不完整")
        if not SETTINGS["OAUTH_BASE_URL"].startswith("https://") or not SETTINGS["OAUTH_REDIRECT_URI"].startswith("https://"):
            raise SystemExit("OAuth2 地址必须使用 HTTPS")
        if urlparse(SETTINGS["OAUTH_REDIRECT_URI"]).path != URL_PREFIX + "/oauth/callback" or len(SETTINGS["SESSION_SECRET"]) < 32:
            raise SystemExit("OAuth2 回调地址或会话密钥无效")
        if not SETTINGS["CREDENTIAL_KEY"]:
            raise SystemExit("请设置 WISMAIL_CREDENTIAL_KEY")
        try:
            Fernet(SETTINGS["CREDENTIAL_KEY"].encode("ascii"))
        except Exception:
            raise SystemExit("WISMAIL_CREDENTIAL_KEY 格式无效；请使用 Fernet.generate_key() 生成")
    elif not ADMIN_PASSWORD or len(ADMIN_PASSWORD) < 12:
        raise SystemExit("请设置至少 12 位的 WISMAIL_ADMIN_PASSWORD")
    if int(SETTINGS["DAILY_LIMIT"]) < 1 or int(SETTINGS["HOURLY_LIMIT"]) < 1:
        raise SystemExit("发信上限必须为正数")
    if not 20 <= int(SETTINGS["MIN_INTERVAL_SECONDS"]) <= 86400:
        raise SystemExit("最短发送间隔需为 20 秒至 24 小时")
    if SETTINGS["TEAM_ADMIN_EMAIL"] and not oauth_login.configured(SETTINGS):
        raise SystemExit("子账户功能需要 mailcow OAuth2 登录")
    if SETTINGS["TEAM_ADMIN_EMAIL"] and not re.fullmatch(
            r"[^@\s]+@[a-z0-9][a-z0-9.-]+", SETTINGS["TEAM_ADMIN_EMAIL"]):
        raise SystemExit("WISMAIL_TEAM_ADMIN_EMAIL 必须是有效邮箱地址")
    if SETTINGS["TRACKING_BASE_URL"]:
        try:
            tracking_base_url(SETTINGS)
        except ValueError as exc:
            raise SystemExit(str(exc))
    try:
        image_store.limits(SETTINGS)
    except ValueError as exc:
        raise SystemExit(str(exc))
    init_db(DB_PATH)
    if SETTINGS["TEAM_ADMIN_EMAIL"]:
        local_accounts.init_accounts(DB_PATH)
    worker = Worker(DB_PATH, SETTINGS)
    imap_worker = ImapWorker(DB_PATH, SETTINGS)
    worker.start()
    imap_worker.start()
    host = os.getenv("WISMAIL_BIND_HOST", "127.0.0.1")
    port = int(os.getenv("WISMAIL_PORT", "8765"))
    print("Wismail 批量发送模块运行在 http://{}:{}".format(host, port))
    try:
        ThreadingHTTPServer((host, port), Handler).serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        worker.stop_event.set()
        imap_worker.stop_event.set()
        worker.join(timeout=5)
        imap_worker.join(timeout=5)


if __name__ == "__main__":
    main()
