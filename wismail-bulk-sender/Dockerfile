FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY core.py server.py reference_templates.py image_store.py attachment_store.py template_import.py oauth_login.py local_accounts.py template_xlsx.py domain_health.py ses_feedback.py static.css editor.js ./
RUN useradd --system --home /app --shell /usr/sbin/nologin wismail \
    && mkdir -p /app/data \
    && chown -R wismail:wismail /app
USER wismail
EXPOSE 8765
CMD ["python", "server.py"]
