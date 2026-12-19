# -*- coding: utf-8 -*-
"""
Qbix Centre — Complete Web Application
Runs on Railway. Serves both the public website and the management app.
Data stored in PostgreSQL on Railway.
v2 — office detail pages, agreement status, contrast improvements
"""

import json
import os
import re
import secrets
import smtplib
import threading
import time
import urllib.parse
import urllib.request
import pyotp
import base64 as _b64
from email import encoders as _encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime, timedelta, date as datetime_date
from functools import wraps
from pathlib import Path
import psycopg2
from psycopg2.extras import RealDictCursor
import tempfile

from flask import (Flask, render_template, request, jsonify, redirect,
                   url_for, session, flash, send_file, abort)
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from dotenv import load_dotenv
import qbo_sync

try:
    import cloudinary
    import cloudinary.uploader
    import cloudinary.api
    _cloudinary_available = True
except ImportError:
    _cloudinary_available = False

load_dotenv()

# ── App setup ────────────────────────────────────────────────────────────────
app = Flask(__name__, static_folder='static', static_url_path='/static')
app.secret_key = os.environ.get('SECRET_KEY', secrets.token_hex(32))
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)

# ── Paths ─────────────────────────────────────────────────────────────────────
BASE_DIR  = Path(__file__).parent
BACKUP_DIR = BASE_DIR / 'backups'

# ── Config from environment ───────────────────────────────────────────────────
# ADMIN_USERNAME / ADMIN_PASSWORD_HASH are no longer used — admin auth is now
# phone + SMS 2FA against records in DB.users (managed in the Admin tab).
# ADMIN_PHONE is only consulted on first deploy to bootstrap the initial user
# record (see load_data()).
ADMIN_EMAIL         = os.environ.get('ADMIN_EMAIL', 'qbixcentre@outlook.com')
ADMIN_PHONE         = os.environ.get('ADMIN_PHONE', '4787379107')
APP_URL             = os.environ.get('APP_URL', 'http://localhost:5000')
CARD_FEE_PCT        = 2.9 # credit card processing fee passed on to members paying by card (percent)
ANTHROPIC_API_KEY   = os.environ.get('ANTHROPIC_API_KEY', '')
GA_MEASUREMENT_ID   = os.environ.get('GA_MEASUREMENT_ID', '')

# Twilio SMS config
TWILIO_ACCOUNT_SID  = os.environ.get('TWILIO_ACCOUNT_SID', '')
TWILIO_AUTH_TOKEN   = os.environ.get('TWILIO_AUTH_TOKEN', '')
TWILIO_PHONE_NUMBER = os.environ.get('TWILIO_PHONE_NUMBER', '')

# TOTP secret for 2FA (generated once and stored in env)
TOTP_SECRET = os.environ.get('TOTP_SECRET', pyotp.random_base32())

# ── SMTP email config (Microsoft 365) ────────────────────────────────────────
SMTP_EMAIL    = os.environ.get('SMTP_EMAIL', '')
SMTP_PASSWORD = os.environ.get('SMTP_PASSWORD', '')
SMTP_HOST     = 'smtp.office365.com'
SMTP_PORT     = 465

# ── Microsoft Graph API email (preferred — works through cloud firewalls) ─────
# Register an app in Azure AD, grant Mail.Send application permission,
# and add these three values as Railway environment variables.
AZURE_TENANT_ID     = os.environ.get('AZURE_TENANT_ID', '')
AZURE_CLIENT_ID     = os.environ.get('AZURE_CLIENT_ID', '')
AZURE_CLIENT_SECRET = os.environ.get('AZURE_CLIENT_SECRET', '')

# ── Cloudinary config ────────────────────────────────────────────────────────
if _cloudinary_available:
    cloudinary.config(
        cloud_name = os.environ.get('CLOUDINARY_CLOUD_NAME', ''),
        api_key    = os.environ.get('CLOUDINARY_API_KEY', ''),
        api_secret = os.environ.get('CLOUDINARY_API_SECRET', ''),
        secure     = True
    )

# Serializer for signed tokens (onboarding links, booking tokens)
serializer = URLSafeTimedSerializer(app.secret_key)

# Booking tokens, 2FA codes, and onboarding tokens all used to live in
# module-level dicts. That broke under multiple gunicorn workers / dyno
# restarts (a token issued on worker A would 401 on worker B). Everything
# is now persisted in the JSONB blob via the helpers below.

def _bt_get(data, token):
    """Return a booking-token entry (with `expires` as datetime) if it exists
    and hasn't expired; None otherwise. Reads from data['_bookingTokens']."""
    if not token: return None
    rec = (data.get('_bookingTokens') or {}).get(token)
    if not rec: return None
    try:
        expires = datetime.fromisoformat(str(rec.get('expires','')))
    except (ValueError, TypeError):
        return None
    if datetime.now() > expires:
        return None
    out = dict(rec)
    out['expires'] = expires
    return out

def _bt_set(data, token, entry):
    """Stamp a booking-token entry into data. Caller must save_data(data).
    Also lazily prunes expired tokens so the blob doesn't grow forever."""
    store = data.setdefault('_bookingTokens', {})
    rec = dict(entry)
    exp = rec.get('expires')
    if isinstance(exp, datetime):
        rec['expires'] = exp.isoformat()
    store[token] = rec
    _bt_prune(data)

def _bt_del(data, token):
    """Remove a booking token. Caller must save_data(data)."""
    if not token: return
    store = data.get('_bookingTokens') or {}
    store.pop(token, None)

def _bt_prune(data):
    """Drop expired booking tokens from data['_bookingTokens'] in place."""
    store = data.get('_bookingTokens') or {}
    if not store: return
    now_iso = datetime.now().isoformat()
    for k in [k for k, v in list(store.items()) if str(v.get('expires','')) < now_iso]:
        store.pop(k, None)

def _p2fa_get(data, sid):
    """Return a pending-2FA entry (with `expires` as datetime) or None."""
    if not sid: return None
    rec = (data.get('_pending2fa') or {}).get(sid)
    if not rec: return None
    try:
        expires = datetime.fromisoformat(str(rec.get('expires','')))
    except (ValueError, TypeError):
        return None
    if datetime.now() > expires:
        return None
    out = dict(rec)
    out['expires'] = expires
    return out

def _p2fa_set(data, sid, entry):
    """Stamp a pending-2FA entry into data. Caller must save_data(data)."""
    store = data.setdefault('_pending2fa', {})
    rec = dict(entry)
    exp = rec.get('expires')
    if isinstance(exp, datetime):
        rec['expires'] = exp.isoformat()
    store[sid] = rec
    _p2fa_prune(data)

def _p2fa_del(data, sid):
    """Remove a pending-2FA entry. Caller must save_data(data)."""
    if not sid: return
    store = data.get('_pending2fa') or {}
    store.pop(sid, None)

def _p2fa_prune(data):
    """Drop expired pending-2FA entries from data['_pending2fa'] in place."""
    store = data.get('_pending2fa') or {}
    if not store: return
    now_iso = datetime.now().isoformat()
    for k in [k for k, v in list(store.items()) if str(v.get('expires','')) < now_iso]:
        store.pop(k, None)

def _ot_get(data, token):
    """Return an onboarding-token entry (with `expires` as datetime) or None."""
    if not token: return None
    rec = (data.get('_onboardTokens') or {}).get(token)
    if not rec: return None
    try:
        expires = datetime.fromisoformat(str(rec.get('expires','')))
    except (ValueError, TypeError):
        return None
    if datetime.now() > expires:
        return None
    out = dict(rec)
    out['expires'] = expires
    return out

def _ot_set(data, token, entry):
    """Stamp an onboarding-token entry into data. Caller must save_data(data)."""
    store = data.setdefault('_onboardTokens', {})
    rec = dict(entry)
    exp = rec.get('expires')
    if isinstance(exp, datetime):
        rec['expires'] = exp.isoformat()
    store[token] = rec
    _ot_prune(data)

def _ot_del(data, token):
    """Remove an onboarding token. Caller must save_data(data)."""
    if not token: return
    store = data.get('_onboardTokens') or {}
    store.pop(token, None)

def _ot_prune(data):
    """Drop expired onboarding tokens from data['_onboardTokens'] in place."""
    store = data.get('_onboardTokens') or {}
    if not store: return
    now_iso = datetime.now().isoformat()
    for k in [k for k, v in list(store.items()) if str(v.get('expires','')) < now_iso]:
        store.pop(k, None)

# ── Microsoft Graph API email helpers ────────────────────────────────────────

_graph_token_cache = {'token': '', 'expires': 0.0}

def _graph_token():
    """Return a cached OAuth2 client-credentials token for the Graph API.
    Fetches a fresh one when the cached token is within 60 s of expiry."""
    import time
    if _graph_token_cache['token'] and time.time() < _graph_token_cache['expires'] - 60:
        return _graph_token_cache['token']
    body = urllib.parse.urlencode({
        'grant_type':    'client_credentials',
        'client_id':     AZURE_CLIENT_ID,
        'client_secret': AZURE_CLIENT_SECRET,
        'scope':         'https://graph.microsoft.com/.default',
    }).encode()
    url = f'https://login.microsoftonline.com/{AZURE_TENANT_ID}/oauth2/v2.0/token'
    req = urllib.request.Request(url, data=body,
                                  headers={'Content-Type': 'application/x-www-form-urlencoded'})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read())
    _graph_token_cache['token']   = data['access_token']
    _graph_token_cache['expires'] = time.time() + int(data.get('expires_in', 3600))
    return _graph_token_cache['token']


def _send_via_graph(to_email, to_name, subject, body_html, attachment=None):
    """Send one email via Microsoft Graph API (HTTPS — never blocked by firewalls).
    attachment = {'name': str, 'data': base64-str, 'type': mime-type-str} or None.
    Returns (True, None) on success or (False, error_string) on failure."""
    try:
        token   = _graph_token()
        message = {
            'subject': subject,
            'body':    {'contentType': 'HTML',
                        'content':     _email_html_wrapper(subject, body_html)},
            'toRecipients': [{'emailAddress': {
                'address': to_email,
                'name':    to_name or to_email,
            }}],
        }
        if attachment:
            message['attachments'] = [{
                '@odata.type':  '#microsoft.graph.fileAttachment',
                'name':         attachment.get('name', 'attachment'),
                'contentType':  attachment.get('type', 'application/octet-stream'),
                'contentBytes': attachment['data'],   # already base64
            }]
        payload = json.dumps({'message': message, 'saveToSentItems': True}).encode()
        url = f'https://graph.microsoft.com/v1.0/users/{SMTP_EMAIL}/sendMail'
        req = urllib.request.Request(url, data=payload, headers={
            'Authorization': f'Bearer {token}',
            'Content-Type':  'application/json',
        })
        with urllib.request.urlopen(req, timeout=20) as resp:
            pass  # 202 Accepted = queued successfully
        app.logger.info('_send_via_graph: sent to=%s subject=%r', to_email, subject)
        return True, None
    except urllib.error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')[:400]
        app.logger.error('_send_via_graph HTTP %s to=%s: %s', exc.code, to_email, body)
        if exc.code in (401, 403):
            # Force a fresh token on the next attempt
            _graph_token_cache['token'] = ''
        return False, f'Graph API error {exc.code}: {body}'
    except Exception as exc:
        app.logger.error('_send_via_graph error to=%s: %s', to_email, exc)
        return False, str(exc)


def _send_via_graph_with_retry(to_email, to_name, subject, body_html,
                                attachment=None, retries=2):
    """Wraps _send_via_graph with up to `retries` extra attempts on failure."""
    import time as _time
    for attempt in range(retries + 1):
        ok, err = _send_via_graph(to_email, to_name, subject, body_html, attachment)
        if ok:
            return ok, err
        app.logger.warning('_send_via_graph attempt %d/%d failed: %s',
                           attempt + 1, retries + 1, err)
        if attempt < retries:
            _time.sleep(2)   # brief pause before retry
    return False, err


def _graph_configured():
    return bool(AZURE_TENANT_ID and AZURE_CLIENT_ID and AZURE_CLIENT_SECRET and SMTP_EMAIL)


# ── Email sending (Graph API preferred; SMTP fallback) ────────────────────────

def _email_html_wrapper(subject, body_html):
    """Wrap body_html in a clean, branded email shell."""
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{subject}</title></head>
<body style="margin:0;padding:0;background:#f4f4f5;font-family:Arial,sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0" style="background:#f4f4f5;padding:32px 0;">
    <tr><td align="center">
      <table width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;background:#ffffff;border-radius:8px;overflow:hidden;box-shadow:0 2px 8px rgba(0,0,0,.08);">
        <!-- Header -->
        <tr><td style="background:#1a1a2e;padding:24px 32px;">
          <span style="color:#ffffff;font-size:22px;font-weight:bold;letter-spacing:.5px;">Qbix Centre</span>
          <span style="color:#a0aec0;font-size:13px;margin-left:12px;">Macon, GA</span>
        </td></tr>
        <!-- Body -->
        <tr><td style="padding:32px;color:#1a202c;font-size:15px;line-height:1.7;">
          {body_html}
        </td></tr>
        <!-- Footer -->
        <tr><td style="background:#f8fafc;padding:20px 32px;border-top:1px solid #e2e8f0;">
          <p style="margin:0;font-size:12px;color:#718096;">
            Qbix Centre &mdash; 500A Northside Crossing, Macon GA 31210<br>
            <a href="https://www.qbixcentre.com" style="color:#2563eb;text-decoration:none;">www.qbixcentre.com</a>
            &nbsp;&middot;&nbsp;
            <a href="mailto:info@qbixcentre.com" style="color:#2563eb;text-decoration:none;">info@qbixcentre.com</a>
          </p>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""


def send_email(to_email, to_name, subject, body_html):
    """Send an HTML email. Prefers Graph API when Azure credentials are set;
    falls back to SMTP. Returns True on success, False on failure."""
    if not to_email:
        return False
    # ── Graph API path (HTTPS — works even when SMTP ports are blocked) ───────
    if _graph_configured():
        ok, _ = _send_via_graph_with_retry(to_email, to_name, subject, body_html)
        return ok
    # ── SMTP fallback ─────────────────────────────────────────────────────────
    if not SMTP_EMAIL or not SMTP_PASSWORD:
        app.logger.warning('send_email: neither Graph API nor SMTP configured — skipping')
        return False
    try:
        msg = MIMEMultipart('alternative')
        msg['Subject'] = subject
        msg['From']    = f'Qbix Centre <{SMTP_EMAIL}>'
        msg['To']      = f'{to_name} <{to_email}>' if to_name else to_email
        msg['Reply-To'] = SMTP_EMAIL
        msg.attach(MIMEText(_email_html_wrapper(subject, body_html), 'html'))
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15) as smtp:
            smtp.ehlo()
            smtp.login(SMTP_EMAIL, SMTP_PASSWORD)
            smtp.sendmail(SMTP_EMAIL, to_email, msg.as_string())
        app.logger.info('send_email (SMTP): sent to=%s subject=%r', to_email, subject)
        return True
    except Exception as exc:
        app.logger.error('send_email (SMTP) error to=%s: %s', to_email, exc)
        return False


def send_email_async(to_email, to_name, subject, body_html):
    """Fire-and-forget wrapper — sends in a daemon thread so it never blocks."""
    threading.Thread(
        target=send_email,
        args=(to_email, to_name, subject, body_html),
        daemon=True
    ).start()


def _send_notify_email(to_email, to_name, subject, body_html, attachment=None):
    """Send an HTML email with an optional file attachment.
    Prefers Graph API; falls back to SMTP.
    Returns (True, None) on success or (False, error_string) on failure."""
    if not to_email:
        return False, 'No recipient address'
    # ── Graph API path ────────────────────────────────────────────────────────
    if _graph_configured():
        return _send_via_graph_with_retry(to_email, to_name, subject, body_html, attachment)
    # ── SMTP fallback ─────────────────────────────────────────────────────────
    if not SMTP_EMAIL or not SMTP_PASSWORD:
        return False, 'Neither Graph API nor SMTP configured'
    try:
        msg = MIMEMultipart('mixed')
        msg['Subject'] = subject
        msg['From']    = f'Qbix Centre <{SMTP_EMAIL}>'
        msg['To']      = f'{to_name} <{to_email}>' if to_name else to_email
        msg['Reply-To'] = SMTP_EMAIL

        # HTML body
        alt = MIMEMultipart('alternative')
        alt.attach(MIMEText(_email_html_wrapper(subject, body_html), 'html'))
        msg.attach(alt)

        # Optional attachment
        if attachment:
            raw = _b64.b64decode(attachment['data'])
            maintype, subtype = (attachment.get('type') or 'application/octet-stream').split('/', 1)
            part = MIMEBase(maintype, subtype)
            part.set_payload(raw)
            _encoders.encode_base64(part)
            part.add_header('Content-Disposition', 'attachment',
                            filename=attachment.get('name', 'attachment'))
            msg.attach(part)

        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15) as smtp:
            smtp.ehlo()
            smtp.login(SMTP_EMAIL, SMTP_PASSWORD)
            smtp.sendmail(SMTP_EMAIL, to_email, msg.as_string())

        app.logger.info('_send_notify_email: sent to=%s subject=%r', to_email, subject)
        return True, None
    except Exception as exc:
        app.logger.error('_send_notify_email error to=%s: %s', to_email, exc)
        return False, str(exc)

# ── Newsletter prompt defaults ───────────────────────────────────────────────
# These are the starting point. Once a deploy seeds them into DB.newsletterSettings,
# the admin can edit them in the Newsletter Settings panel and saves are persistent.
# Editing here only affects fresh deploys / "Reset to Default" clicks.
#
# Available placeholders in prompts (substituted before sending to Claude):
#   {wordCount}        target word count for this draft
#   {customNotes}      free-text notes the admin entered for this issue (may be empty)
#   {context}          rolling Qbix stats line (occupied/vacant/active members/month)
#   {seoKeywords}      comma-separated SEO keyword list (5)
#   {month}            current month + year, e.g. "April 2026"
#   {memberCount}      active member count
#   {vacantCount}      vacant office count
# Spotlight-only:
#   {member}           selected member account name
#   {featuredOccupant} the person being profiled
#   {tenure}           rounded tenure, e.g. "4+ years"
#   {offices}          comma-separated office numbers under this member
#   {occupants}        formatted "Sarah (Office 22), Mark (Office 25)" string
#   {intake}           the member's freeform intake response (paste-in)
NEWSLETTER_DEFAULTS = {
    'monthlyUpdate': {
        'wordCount': 220,
        'prompt': (
            'Write a warm, friendly, professional monthly newsletter for Qbix Centre, '
            'a coworking space in Macon, Georgia. Target ~{wordCount} words.\n\n'
            'Manager notes for this issue: {customNotes}\n\n'
            'Background context (weave in lightly only where natural — do not pad with '
            'marketing language): {context}\n\n'
            'Structure: a warm 1-2 sentence opener, a 1-2 paragraph community/news '
            'snapshot, and a friendly closing. Naturally weave 1-2 SEO keywords from '
            'this list where they fit organically — do not force them: {seoKeywords}.\n\n'
            'Hard rules:\n'
            '- Stay close to {wordCount} words.\n'
            '- Do not invent details not provided.\n'
            '- Avoid marketing puffery: "embodies", "valued member", "passionate about", '
            '"thriving community", "amazing".\n'
            '- HTML for email: <p>, <strong>, <ul>/<li> only. No markdown.\n'
        ),
    },
    'memberSpotlight': {
        'wordCount': 250,
        'prompt': (
            'Write a Member Spotlight for the Qbix Centre newsletter.\n\n'
            'Subject of the spotlight: {featuredOccupant} of {member}.\n'
            'Tenure at Qbix: {tenure}.\n'
            'Office(s): {offices}.\n'
            'Other occupants under this member: {occupants}.\n\n'
            'Member intake response (use these as the member\'s own words — do not '
            'paraphrase or embellish):\n'
            '{intake}\n\n'
            'Manager notes: {customNotes}\n\n'
            'Output structure:\n'
            '1. A 2-3 sentence intro naming {featuredOccupant}, their role, and what '
            'their company does (pull from the intake).\n'
            '2. A short, scannable section reflecting the intake answers. If the intake '
            'uses topic labels (Fun Fact, Fuel, The Why, etc.) keep them as section '
            'headers; otherwise weave the answers naturally.\n'
            '3. A 1-2 sentence "where to find them" line naming {featuredOccupant}\'s '
            'office, then any other occupants by first name with their offices '
            '(e.g. "joined in the office by Sarah and Mark in 22 and 25").\n'
            '4. A one-sentence closing inviting members to say hi or help with the Ask '
            'if one was given.\n\n'
            'Hard rules:\n'
            '- Target ~{wordCount} words.\n'
            '- Do not invent details not in the intake. If a topic is missing, omit that line.\n'
            '- Do NOT use generic praise: "embodies", "standout member", "collaborative '
            'spirit", "valued member", "professionalism", "willing to engage", '
            '"integral part of our community", "dedicated professional", "amazing work", '
            '"passionate about", "thrives".\n'
            '- Do NOT pad with Qbix marketing language. Mention Qbix only where the '
            'intake itself references it.\n'
            '- HTML for email: <p>, <strong>, <ul>/<li> only. No markdown.\n'
        ),
    },
    'community': {
        'wordCount': 220,
        'prompt': (
            'Write a warm community-focused newsletter for Qbix Centre about local '
            'north Macon business news and happenings relevant to our professional '
            'tenant community. Target ~{wordCount} words.\n\n'
            'Manager notes on what to cover: {customNotes}\n\n'
            'Background context: {context}\n\n'
            'Structure: 3-4 short paragraphs touching on themes like local business, '
            'networking, professional growth, or community.\n\n'
            'Hard rules:\n'
            '- Tone: conversational, neighbor-to-neighbor, like a community insider '
            'sharing news.\n'
            '- Stay close to {wordCount} words.\n'
            '- Avoid marketing puffery and corporate-speak.\n'
            '- HTML for email: <p>, <strong>, <ul>/<li> only. No markdown.\n'
        ),
    },
    'availability': {
        'wordCount': 200,
        'prompt': (
            'Write a friendly availability/promotional newsletter for Qbix Centre. '
            'Target ~{wordCount} words.\n\n'
            'Currently {vacantCount} office(s) vacant. Manager notes: {customNotes}\n\n'
            'Background context: {context}\n\n'
            'Structure: 2-3 paragraphs highlighting available office space and '
            'membership options. Include a clear, friendly call to action to schedule '
            'a tour.\n\n'
            'Hard rules:\n'
            '- Tone: welcoming and professional, not pushy.\n'
            '- Stay close to {wordCount} words.\n'
            '- HTML for email: <p>, <strong>, <ul>/<li> only. No markdown.\n'
        ),
    },
    'spotlightIntakeEmail': {
        'subject': 'Member Spotlight in our next Qbix Centre newsletter — a few quick questions',
        'body': (
            'Hi {firstName},\n\n'
            'I\'d love to feature you in our next Qbix Centre newsletter as the Member '
            'Spotlight! Could you share a few quick answers so we can introduce the '
            'Qbix community to you in a more personal way?\n\n'
            '* The Basics: Your name, role, and what your company does in one sentence.\n'
            '* The Fun Fact: Something most people wouldn\'t guess about you.\n'
            '* The Fuel: What energizes you outside of work.\n'
            '* The Why: Why you chose Qbix Centre as your professional home.\n'
            '* The Switch: If you could open a different kind of business, what would it be?\n'
            '* The Ask: Something the Qbix community could help you with — a referral, '
            'expertise, or an introduction.\n\n'
            'Reply when you have a few minutes — no rush. Thank you!\n\n'
            'Rocky Davidson\n'
            'Qbix Centre'
        ),
    },
}

# ── Default data ──────────────────────────────────────────────────────────────
DEFAULT_DATA = {
    "offices": [
        {"id":"o1","num":"11","status":"Occupied","member":"HighBar Accounting","tenantStart":"9/1/2025","sqft":103,"dormer":None,"listDues":None},
        {"id":"o2","num":"12","status":"Occupied","member":"Pinnacle Accounting","tenantStart":"9/1/2025","sqft":139,"dormer":None,"listDues":None},
        {"id":"o3","num":"13","status":"Occupied","member":"Retail 1","tenantStart":"12/11/2018","sqft":196,"dormer":None,"listDues":None},
        {"id":"o4","num":"14","status":"Occupied","member":"Pinnacle Accounting","tenantStart":"9/1/2025","sqft":147,"dormer":None,"listDues":None},
        {"id":"o5","num":"15","status":"Occupied","member":"Pinnacle Accounting","tenantStart":"9/1/2025","sqft":150,"dormer":None,"listDues":None},
        {"id":"o6","num":"16","status":"Occupied","member":"Biren Patel Engineering","tenantStart":"6/8/2019","sqft":245,"dormer":None,"listDues":None},
        {"id":"o7","num":"17","status":"Occupied","member":"Biren Patel Engineering","tenantStart":"6/8/2019","sqft":196,"dormer":None,"listDues":None},
        {"id":"o8","num":"18","status":"Occupied","member":"Pettis Group","tenantStart":"12/1/2022","sqft":209,"dormer":None,"listDues":None},
        {"id":"o9","num":"19","status":"Occupied","member":"HighBar Accounting","tenantStart":"9/1/2025","sqft":176,"dormer":None,"listDues":None},
        {"id":"o10","num":"19A","status":"Occupied","member":"Preferred Provider Network","tenantStart":"9/2/2025","sqft":140,"dormer":None,"listDues":None},
        {"id":"o11","num":"19B","status":"Vacant","member":"","tenantStart":"","sqft":140,"dormer":None,"listDues":725},
        {"id":"o12","num":"21","status":"Occupied","member":"Gilbert Gomez CPA","tenantStart":"9/2/2025","sqft":90,"dormer":31,"listDues":None},
        {"id":"o13","num":"22","status":"Occupied","member":"McLendon Law","tenantStart":"10/1/2021","sqft":90,"dormer":31,"listDues":None},
        {"id":"o14","num":"23","status":"Occupied","member":"NAG Enterprise Group, LLC","tenantStart":"6/1/2025","sqft":99,"dormer":None,"listDues":None},
        {"id":"o15","num":"24","status":"Occupied","member":"HTNB Corp","tenantStart":"5/10/2025","sqft":90,"dormer":31,"listDues":None},
        {"id":"o16","num":"25","status":"Occupied","member":"McLendon Law","tenantStart":"10/1/2021","sqft":87,"dormer":None,"listDues":None},
        {"id":"o17","num":"26","status":"Vacant","member":"","tenantStart":"","sqft":87,"dormer":None,"listDues":500},
        {"id":"o18","num":"27","status":"Occupied","member":"Care Forth","tenantStart":"5/1/2021","sqft":87,"dormer":None,"listDues":None},
        {"id":"o19","num":"28","status":"Occupied","member":"Joshua David Nicholson","tenantStart":"10/1/2022","sqft":87,"dormer":None,"listDues":None},
        {"id":"o20","num":"29A","status":"Occupied","member":"Larry Fouche","tenantStart":"10/1/2025","sqft":142,"dormer":None,"listDues":None},
        {"id":"o21","num":"29B","status":"Vacant","member":"","tenantStart":"","sqft":158,"dormer":None,"listDues":725},
        {"id":"o22","num":"31","status":"Occupied","member":"Preferred Provider Network","tenantStart":"9/2/2025","sqft":139,"dormer":None,"listDues":None},
        {"id":"o23","num":"32","status":"Occupied","member":"National Youth Advocate Program","tenantStart":"5/1/2025","sqft":144,"dormer":None,"listDues":None},
        {"id":"o24","num":"33","status":"Occupied","member":"Wilson PC","tenantStart":"7/1/2023","sqft":161,"dormer":None,"listDues":None},
        {"id":"o25","num":"34","status":"Occupied","member":"Ram Bay","tenantStart":"10/1/2024","sqft":189,"dormer":None,"listDues":None},
        {"id":"o26","num":"35","status":"Occupied","member":"Rid A Critter","tenantStart":"2/1/2026","sqft":81,"dormer":None,"listDues":None},
        {"id":"o27","num":"36","status":"Occupied","member":"Ram Bay","tenantStart":"10/1/2024","sqft":136,"dormer":None,"listDues":None},
    ],
    "members": [],
    "occupants": [],
    "waitlist": [],
    "bookings": [],
    "templates": [
        {"id":"t1","name":"Power Outage","subject":"Power Outage Notice — Qbix Centre","body":"Dear {name},\n\nPlease be advised that Qbix Centre is currently experiencing a power outage. We are working to restore power as quickly as possible.\n\nWe apologize for any inconvenience and will keep you updated.\n\nThank you for your patience,\nQbix Centre Management"},
        {"id":"t2","name":"Monthly Dues Reminder","subject":"Monthly Dues Reminder — Qbix Centre","body":"Dear {name},\n\nThis is a friendly reminder that your monthly dues of {dues} are due. Please arrange payment at your earliest convenience.\n\nThank you,\nQbix Centre Management"},
        {"id":"t3","name":"Building Maintenance","subject":"Planned Maintenance Notice — Qbix Centre","body":"Dear {name},\n\nWe wanted to notify you that Qbix Centre will be undergoing scheduled maintenance. During this time, some services may be temporarily unavailable.\n\nBest regards,\nQbix Centre Management"},
        {"id":"t4","name":"General Notice","subject":"Important Notice from Qbix Centre","body":"Dear {name},\n\n[Your message here]\n\nBest regards,\nQbix Centre Management"},
        {"id":"t5","name":"Welcome Email","subject":"Welcome to Qbix Centre!","body":"Dear {name},\n\nWelcome to Qbix Centre! We are thrilled to have you as a member of our community.\n\nYour office is ready and waiting for you at 500A Northside Crossing, Macon, GA 31210. If you have any questions as you get settled in, don't hesitate to reach out — we're here to help.\n\nA few things to keep in mind:\n- Building access is available during our posted business hours\n- Conference room bookings can be made through the member portal at qbixcentre.com/book\n- Please review the house rules posted in common areas\n\nWe look forward to seeing you thrive here. Welcome aboard!\n\nWarm regards,\nRocky Davidson\nQbix Centre\n(478) 394-0417\ninfo@qbixcentre.com"},
    ],
    "lastBackup": "",
    "newsletter": [],
    "leadSources": [
        "Drive-by / Signage",
        "Facebook",
        "Nextdoor",
        "Referral from Member",
        "Google Search",
        "Website",
        "Other"
    ],
    # Admin users — login by phone + SMS 2FA. Bootstrap on first deploy from
    # the ADMIN_PHONE env var (see load_data()). All users are full-rights
    # admins; there is no booking-only tier (occupants book on the public
    # /book flow with their own phone-based auth).
    "users": [],
    # Public-facing contact info — phone, email, address. Edited from the
    # Marketing tab. Templates pull from `site_info` (injected via context
    # processor below); the agreement reads from data['siteInfo'] directly.
    # Use the `phone_digits` filter for tel: links — strips non-digits.
    "siteInfo": {
        "phone":   "(478) 216-2876",
        "email":   "qbixcentre@outlook.com",
        "address": "500A Northside Crossing, Macon, GA 31210",
    },
}


# ── Default editable documents ───────────────────────────────────────────────
# House Rules and the Membership Agreement body are editable from the admin
# Members tab → Documents section. Both are stored as HTML in the DB so the
# Quill rich-text editor can round-trip them. These constants are the seed
# values used when the DB has no saved version.

DEFAULT_HOUSE_RULES_HTML = """
<p><em>These rules may be updated as needed.</em></p>
<p>Qbix Centre is a coworking space &mdash; a quiet, professional environment for productive work, and a chance to widen your circle of acquaintances and business contacts. Above all, it is a workplace, and these house rules apply to everyone. Members who repeatedly disregard these rules may have their access revoked.</p>

<h2>1. Offices and Shared Spaces</h2>
<h3>Using and caring for the space</h3>
<ul>
  <li>Each office or workstation includes a desk, chair, storage area, and wireless or wired internet access.</li>
  <li>Members have access 24 hours a day, 7 days a week.</li>
  <li>Treat the property with care. Damage caused by negligence is the member&rsquo;s responsibility &mdash; replacement or repayment is required.</li>
  <li>Do not bring your own furniture or hang posters on the walls without first checking with management. If you have an idea for an improvement, we&rsquo;d love to hear it.</li>
  <li>We set the temperature for the comfort of most members. Personal heaters are not permitted. Heating and cooling are reduced after normal business hours and on weekends to conserve energy.</li>
  <li>Pets are not allowed in the workspace.</li>
</ul>
<h3>Conference Room</h3>
<ul>
  <li>One conference room is available, intended for business meetings, longer phone calls, and video conferences.</li>
  <li>Furniture stays in the conference room at all times.</li>
  <li>Reserve the conference room through the online booking system at qbixcentre.com.</li>
  <li>If the conference room is open and unbooked, members may use it on a first-come, first-served basis.</li>
</ul>
<h3>Kitchenette</h3>
<ul>
  <li>All members may use the kitchenette.</li>
  <li>Label any food or drinks you store in the cupboards or refrigerator with your name.</li>
  <li>Keep the kitchenette clean and tidy after use.</li>
  <li>Personal food remaining in the refrigerator on Friday evening will be discarded.</li>
  <li>Drinks in the refrigerator and Keurig coffee are complimentary for on-site use.</li>
</ul>

<h2>2. Noise</h2>
<ul>
  <li>Coworking is a shared environment. Keep voices low and minimize avoidable noise.</li>
  <li><em>Phone calls</em> &mdash; Adjust your volume when speaking on the phone. If a call might disturb others, take it in your private office or the conference room. Headphones are highly recommended.</li>
  <li>Set your cell phone to vibrate when in shared spaces.</li>
  <li><em>Visitors</em> &mdash; Visitors are welcome but are subject to the same rules. Bring private guests to the conference room or your office.</li>
</ul>

<h2>3. Cleanliness</h2>
<ul>
  <li>Each member is responsible for keeping their own desk and the common areas clean. Tidy up before you leave for the day, and recycle whenever possible.</li>
  <li>Cleaning supplies are stored in designated locations.</li>
  <li>A cleaning service comes in each weekend and has access to all offices. If you&rsquo;d prefer your office not be cleaned, leave your trash bin outside your office door on Friday evening.</li>
</ul>

<h2>4. Internet</h2>
<ul>
  <li>Free Wi-Fi and wired ethernet are available in every office. Ask management for the password.</li>
  <li>Wired ethernet typically delivers the fastest speeds &mdash; we recommend it for video calls and large transfers.</li>
  <li>Do not download torrents or other illegal files.</li>
  <li>Be considerate with bandwidth.</li>
</ul>

<h2>5. Printing</h2>
<ul>
  <li>Printer use is included, subject to any overage charges in your membership terms.</li>
  <li>You may install the printer drivers on your own computer using the instructions posted near the printer.</li>
</ul>

<h2>6. Smoking and Vaping</h2>
<p>Smoking, vaping, and e-cigarettes are not permitted anywhere on the property.</p>

<h2>7. Document Destruction</h2>
<p>A document shredder is available for sensitive documents. Please use it only for that purpose.</p>

<h2>8. Scents and Sensitivities</h2>
<p>Out of respect for members with allergies and sensitivities, please do not burn candles, incense, or other strongly scented products in the workspace.</p>
"""


# Agreement body — the clauses that go between the member-summary table and
# the signature page in the generated agreement. {{placeholders}} are filled
# in at render time with member-specific values:
#   {{member_name}}      member or company name
#   {{office_str}}       e.g. "Office 19A, Office 19B" (or "TBD")
#   {{dues_str}}         e.g. "$725/month"
#   {{deposit_str}}      e.g. "$725"
#   {{term_start_str}}   e.g. "September 1, 2025"
#   {{term_end_str}}     e.g. "February 28, 2026"
#   {{conf_hours}}       e.g. "6"
#   {{proration_clause}} expanded to a <li> with proration details if applicable, else empty
#   {{setup_fee_clause}} expanded to a <li> with setup fee text, or empty if waived
DEFAULT_AGREEMENT_BODY_HTML = """
<h2 class="sec-head"><span class="sec-num">1.</span> MEMBERSHIP &amp; FEES</h2>
<ul class="clauses">
  <li>Monthly membership fee of <strong>{{dues_str}}</strong> is due on the 1st of each month via auto-draft through Bill.com. Payments received after the 5th are considered late.</li>
  {{proration_clause}}
  <li>A refundable deposit of <strong>{{deposit_str}}</strong> is required prior to move-in and will be returned, less normal wear and tear and cost of unreturned keys, upon conclusion of the membership.</li>
  {{setup_fee_clause}}
  <li>The initial term of this Agreement is six (6) full calendar months, from <strong>{{term_start_str}}</strong> through <strong>{{term_end_str}}</strong>. This Agreement automatically renews for successive six (6) month periods at the then-current rate unless the Member provides written notice of non-renewal at least thirty (30) days prior to the end of the then-current term. Failure to provide timely notice results in automatic renewal and the Member's obligation for the full succeeding term.</li>
  <li>A non-refundable background check fee of $35 per cardholder is required prior to access being granted.</li>
  <li>Additional key/fob holders: $150/month plus $35 background check fee. Both keyholders must be from the same company.</li>
</ul>
<h2 class="sec-head"><span class="sec-num">2.</span> ACCESS &amp; USE</h2>
<ul class="clauses">
  <li>Members receive 24/7 access via card key/fob and a personal access code. Access codes are strictly confidential and must not be shared. Card replacement fee: $35.</li>
  <li>The conference room may be reserved online at qbixcentre.com at least 24 hours in advance. Each membership includes <strong>{{conf_hours}} hours/month</strong> at no charge; additional time is billed at $25/hour.</li>
  <li>The workspace is for lawful, professional business purposes only. Sleeping, cooking meals, or personal activities on the premises are not permitted.</li>
  <li>Members are responsible for safeguarding their own confidential information and must respect the privacy and confidentiality of fellow members.</li>
</ul>
<h2 class="sec-head"><span class="sec-num">3.</span> AMENITIES &amp; OVERAGE CHARGES</h2>
<ul class="clauses">
  <li>Included: High-speed Wi-Fi/Ethernet (AT&amp;T Gigabit Fiber), furnished workstations, kitchenette with Starbucks coffee and beverages, full-color laser printer/scanner, conference room, free parking, and janitorial service.</li>
  <li>Monthly printing allowances: 200 black &amp; white pages; 100 color pages. Overages: $0.10/page B&amp;W; $0.20/page color.</li>
  <li>Conference room overages: $25/hour, billed monthly.</li>
  <li>Mail handling is included with all private office memberships.</li>
</ul>
<h2 class="sec-head"><span class="sec-num">4.</span> CONDUCT &amp; RESPONSIBILITIES</h2>
<ul class="clauses">
  <li>Members shall conduct themselves in a professional, courteous, and cooperative manner at all times. Disruptive behavior or harassment may result in immediate termination.</li>
  <li>Noise: Use headphones for audio; avoid speakerphone calls or amplified sound in common areas.</li>
  <li>Cleanliness: Wash dishes immediately after use. Label food and beverages; unlabeled items discarded weekly. Clear personal items from common areas daily.</li>
  <li>Safety: No hazardous materials, open flames, smoking, or pets anywhere on the premises.</li>
  <li>Members are fully responsible for their own conduct and that of any guests. Damages must be reported immediately and paid in full.</li>
  <li>Prohibited: pyramid schemes, harassment, unauthorized use of others' information, theft, or display of inappropriate content.</li>
</ul>
<h2 class="sec-head"><span class="sec-num">5.</span> INSURANCE &amp; LIABILITY</h2>
<ul class="clauses">
  <li>Qbix Centre does not provide insurance for members' personal property or business assets. Members are strongly encouraged to obtain appropriate coverage.</li>
  <li>RoseAn Properties, LLC and affiliates shall not be liable for theft, loss, damage, or injury to persons or property on the premises, to the maximum extent permitted by law.</li>
  <li>Member agrees to indemnify and hold harmless RoseAn Properties, LLC and Qbix Centre from all claims, damages, or expenses (including attorneys' fees) arising from Member's use of the premises.</li>
</ul>
<h2 class="sec-head"><span class="sec-num">6.</span> TERMINATION</h2>
<ul class="clauses">
  <li>By Member: Written notice of non-renewal must be provided at least thirty (30) days prior to the end of the then-current six (6) month term. Notice after this deadline will not prevent automatic renewal; Member remains responsible for dues for the full succeeding term.</li>
  <li>By Management: Qbix Centre may terminate any membership immediately and without refund for violation of this Agreement or the House Guidelines.</li>
  <li>Upon termination, Member must return all keys, remove all personal property within 48 hours, and leave their office in clean condition.</li>
</ul>
<h2 class="sec-head"><span class="sec-num">7.</span> GENERAL PROVISIONS</h2>
<ul class="clauses">
  <li>Not a Lease: This Agreement grants a revocable license to use shared workspace and does not create a tenancy, leasehold interest, or any real property right.</li>
  <li>Force Majeure: Services may be suspended without liability for events beyond management's reasonable control.</li>
  <li>Modifications: House Guidelines and policies may be updated at any time. Members will be notified of material changes by email.</li>
  <li>Authority: The person signing represents that they have full authority to bind themselves and/or their company.</li>
  <li>Promotional Use: Member consents to Qbix Centre publishing their business name in directories. Written consent required for photos identifying individual members.</li>
  <li>Governing Law: This Agreement is governed by the laws of the State of Georgia.</li>
  <li>Entire Agreement: This Agreement, together with the House Guidelines, constitutes the entire agreement between the parties.</li>
</ul>
<h2 class="sec-head"><span class="sec-num">8.</span> HOUSE GUIDELINES</h2>
<p style="font-size:9.5pt;line-height:1.6;margin-top:8px">Qbix Centre maintains a separate House Guidelines document governing day-to-day conduct, use of common areas, equipment, noise, and cleanliness. By signing this Agreement, Member acknowledges that they have received, read, and agree to abide by the House Guidelines in their current form. Member acknowledges that the House Guidelines are subject to change at the sole discretion of the Manager, and that continued use of the premises constitutes acceptance of any updated guidelines.</p>
"""


# ── Database helpers ─────────────────────────────────────────────────────────
_data_lock = threading.Lock()
DATABASE_URL = os.environ.get('DATABASE_URL', '')
# Railway uses postgres:// but psycopg2 needs postgresql://
if DATABASE_URL.startswith('postgres://'):
    DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql://', 1)

def get_conn():
    """Get a PostgreSQL connection."""
    return psycopg2.connect(DATABASE_URL)

# Login/code-request counters; see "Login protection" below generate_code().
AUTH_EVENTS_DDL = """
    CREATE TABLE IF NOT EXISTS qbix_auth_events (
        id         SERIAL PRIMARY KEY,
        key        VARCHAR(200) NOT NULL,
        created_at TIMESTAMP NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS qbix_auth_events_key_time
        ON qbix_auth_events (key, created_at);
"""

def init_db():
    """Create the data table if it doesn't exist and seed with DEFAULT_DATA."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS qbix_store (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    data JSONB NOT NULL,
                    updated_at TIMESTAMP DEFAULT NOW()
                )
            """)
            # Analytics table
            cur.execute("""
                CREATE TABLE IF NOT EXISTS qbix_pageviews (
                    id SERIAL PRIMARY KEY,
                    path VARCHAR(255) NOT NULL,
                    visited_at TIMESTAMP DEFAULT NOW(),
                    referrer VARCHAR(500),
                    user_agent VARCHAR(500)
                )
            """)
            # Login/code-request counters (rate limits, wrong-code caps). Kept
            # out of qbix_store so attack traffic never rewrites the main blob.
            cur.execute(AUTH_EVENTS_DDL)
            # Check if data exists
            cur.execute("SELECT COUNT(*) FROM qbix_store WHERE id = 1")
            count = cur.fetchone()[0]
            if count == 0:
                # Seed with default data
                cur.execute(
                    "INSERT INTO qbix_store (id, data) VALUES (1, %s)",
                    (json.dumps(DEFAULT_DATA),)
                )
        conn.commit()
    print("[DB] Database initialized")

def load_data():
    """Load data from PostgreSQL."""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT data FROM qbix_store WHERE id = 1")
                row = cur.fetchone()
                if row:
                    d = row[0] if isinstance(row[0], dict) else json.loads(row[0])
                else:
                    d = json.loads(json.dumps(DEFAULT_DATA))
        # Migrate: ensure new fields exist
        d.setdefault('bookings', [])
        # Backfill resource fields on bookings created before multi-resource
        # support — every legacy booking is the conference room.
        # Also zero-pad start/end times: legacy records used "7:00" but the
        # new 15-min picker emits "07:00", and conflict checks compare strings
        # — mismatched padding sorts wrong (e.g. "08:00" < "7:00").
        for b in d.get('bookings', []):
            b.setdefault('resourceType', 'conference_room')
            b.setdefault('resourceId',   'conference_room')
            for k in ('start', 'end'):
                v = b.get(k, '')
                if v and ':' in v and len(v.split(':')[0]) == 1:
                    b[k] = '0' + v
        d.setdefault('newsletter', [])
        d.setdefault('leadSources', [
            'Drive-by / Signage', 'Facebook', 'Nextdoor',
            'Referral from Member', 'Google Search', 'Website', 'Other'
        ])
        # Backfill any default templates that don't exist yet in the DB.
        d.setdefault('templates', [])
        existing_tpl_ids = {t['id'] for t in d['templates']}
        for tpl in DEFAULT_DATA['templates']:
            if tpl['id'] not in existing_tpl_ids:
                d['templates'].append(tpl)
        # Editable documents — seed with built-in defaults the first time the
        # admin opens them. Both keys store HTML produced/consumed by the
        # Quill editor on the Members → Documents panel.
        d.setdefault('houseRulesHtml',    DEFAULT_HOUSE_RULES_HTML)
        d.setdefault('agreementBodyHtml', DEFAULT_AGREEMENT_BODY_HTML)
        # Public-facing contact info — phone, email, address. Edited from
        # the Marketing tab.
        d.setdefault('siteInfo',          dict(DEFAULT_DATA['siteInfo']))
        # Backfill missing inner keys without clobbering admin edits.
        for _k, _v in DEFAULT_DATA['siteInfo'].items():
            d['siteInfo'].setdefault(_k, _v)
        def _split_name(full):
            parts = (full or '').strip().split()
            if not parts:
                return '', ''
            return parts[0], (parts[-1] if len(parts) > 1 else '')

        for m in d.get('members', []):
            m.setdefault('attachments', [])
            m.setdefault('discount', 0)
            m.setdefault('agreementSent', '')
            m.setdefault('agreementSigned', '')
            # Backfill first/last name from full name if not yet set
            if 'firstName' not in m:
                m['firstName'], m['lastName'] = _split_name(m.get('name', ''))
            m.setdefault('lastName', '')
            # Migrate agreementStatus — infer from existing fields
            if 'agreementStatus' not in m:
                if m.get('attachments'):
                    m['agreementStatus'] = 'Received'
                elif m.get('agreementSigned'):
                    m['agreementStatus'] = 'Received'
                elif m.get('agreementSent'):
                    m['agreementStatus'] = 'Sent'
                else:
                    m['agreementStatus'] = 'Pending'
        for o in d.get('offices', []):
            o.setdefault('confHours', 6)
        for p in d.get('occupants', []):
            p.setdefault('dlAttachment', None)
            p.setdefault('birthday', '')   # ISO YYYY-MM-DD, empty if unknown
            # Backfill first/last name from full name if not yet set
            if 'firstName' not in p:
                p['firstName'], p['lastName'] = _split_name(p.get('name', ''))
            p.setdefault('lastName', '')
        # Admin users — bootstrap the first record from ADMIN_PHONE on first
        # deploy so we don't lock anyone out. Subsequent users (backup phone,
        # second admin) are added through the Admin tab → Users panel.
        # Exactly one user holds isPrimary=True at any time. The primary admin
        # cannot be deleted or deactivated through the UI; the role must be
        # transferred to another Active user first ("Make Primary" button).
        d.setdefault('users', [])
        if not d['users'] and ADMIN_PHONE:
            d['users'].append({
                'id':        '_u' + secrets.token_hex(6),
                'name':      'Rocky Davidson',
                'phone':     ADMIN_PHONE,
                'status':    'Active',
                'isPrimary': True,
                'dateAdded': datetime.now().strftime('%Y-%m-%d'),
            })
        # Backfill isPrimary on existing user records and ensure exactly one
        # primary. If none yet, promote the user matching ADMIN_PHONE; failing
        # that, the first Active user; failing that, the first user.
        for u in d['users']:
            u.setdefault('isPrimary', False)
        if d['users'] and not any(u.get('isPrimary') for u in d['users']):
            admin_norm = ''.join(filter(str.isdigit, ADMIN_PHONE or ''))[-10:]
            promote = (
                next((u for u in d['users']
                      if ''.join(filter(str.isdigit, u.get('phone',''))).endswith(admin_norm)
                      and u.get('status') == 'Active'), None)
                or next((u for u in d['users'] if u.get('status') == 'Active'), None)
                or d['users'][0]
            )
            promote['isPrimary'] = True
        # Newsletter settings — editable prompt templates and word counts per type,
        # plus the Spotlight intake-email template. Backfill any missing keys from
        # NEWSLETTER_DEFAULTS so adding a new type later picks up its default.
        ns = d.setdefault('newsletterSettings', {})
        for key, default in NEWSLETTER_DEFAULTS.items():
            existing = ns.setdefault(key, {})
            for sub_key, sub_val in default.items():
                existing.setdefault(sub_key, sub_val)
        # Migrate: marketingSettings
        ms = d.setdefault('marketingSettings', {})
        ms.setdefault('gbpHealth', {
            'lastPosted': '', 'lastReplied': '',
            'reviewCount': 8, 'rating': 4.5
        })
        ms.setdefault('marketingAlerts', [])
        ms.setdefault('facebookTracker', {'history': []})
        ms.setdefault('nextdoorTracker', {'history': []})
        ms.setdefault('seoKeywords', [
            'north Macon office space', 'Northside Crossing',
            'private office Macon GA', 'flexible office membership',
            'coworking Macon', 'north Macon coworking', 'furnished office Macon'
        ])
        ms.setdefault('newsletterCategories', [
            'Monthly Update', 'Member Spotlight', 'Community', 'Availability'
        ])
        # Booking settings — admin-editable in phase 5. Defaults set here so the
        # overage gate has values to read against on the very first deploy.
        bs = d.setdefault('bookingSettings', {})
        bs.setdefault('overageRatePerHour', 25)
        bs.setdefault('overageWarningMessage',
            'This booking will put you over your included hours for the month. '
            'By confirming, you agree to incur additional charges at the rate above.')
        # SMS templates — admin-editable in the Booking Settings panel.
        # Variables: {space} {date} {start} {end} {member}
        bs.setdefault('smsConfirmationTemplate',
            'Qbix Centre: {space} booking confirmed for {date} {start}-{end}. '
            '500A Northside Crossing, Macon GA. See you then!')
        bs.setdefault('smsReminderTemplate',
            'Qbix Centre reminder: You have the {space} tomorrow {date} at {start}. '
            '500A Northside Crossing, Macon GA.')
        bs.setdefault('smsEditTemplate',
            'Qbix Centre: Your booking has been updated. {space} on {date} from {start}-{end}.')
        bs.setdefault('smsCancelTemplate',
            'Qbix Centre: Your booking has been cancelled. {space} on {date} {start}-{end}.')
        # Disclosure shown on the /book flow before a member confirms.
        bs.setdefault('optInDisclosure',
            'By booking, you agree to receive SMS text messages from Qbix Centre about '
            'your booking (confirmation, 24-hour reminder, edits, and cancellations). '
            'Message and data rates may apply. Reply STOP to opt out, HELP for help.')
        # SMS Messaging section of /privacy. Stored as raw HTML so the admin can
        # tweak wording (carrier-required STOP/HELP language stays in the default).
        bs.setdefault('privacySmsHtml',
            '<p>By providing your mobile phone number on our website booking or login '
            'forms, you consent to receive SMS text messages from Qbix Centre for the '
            'purposes of account verification and membership-related communications. '
            'Consent is collected via our website forms, where you are informed of SMS '
            'messaging before submitting your phone number. No messages are sent prior '
            'to that submission.</p>'
            '<p>Message frequency: 1&ndash;3 messages per booking session (verification '
            'code plus booking confirmation). Message and data rates may apply. You may '
            'opt out at any time by replying STOP to any message. Reply HELP for '
            'assistance. You will not receive further messages after opting out.</p>')
        return d
    except Exception as e:
        print(f"[DB ERROR] load_data: {e}")
        return json.loads(json.dumps(DEFAULT_DATA))

def save_data(data):
    """Save data to PostgreSQL."""
    with _data_lock:
        try:
            with get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE qbix_store SET data = %s, updated_at = NOW() WHERE id = 1",
                        (json.dumps(data),)
                    )
                conn.commit()
        except Exception as e:
            print(f"[DB ERROR] save_data: {e}")

def get_db():
    return load_data()

def track_pageview(path):
    """Record a page visit to the analytics table."""
    try:
        # Skip admin, static, health routes and bots
        skip = ['/admin', '/static', '/health', '/favicon', '/book/slots',
                '/book/my-bookings', '/book/verify', '/book/create',
                '/book/cancel', '/book/request-code']
        if any(path.startswith(s) for s in skip):
            return
        referrer = request.referrer or ''
        ua = request.user_agent.string or ''
        # Skip obvious bots
        bot_keywords = ['bot', 'crawler', 'spider', 'slurp', 'bingpreview', 'facebookexternalhit']
        if any(k in ua.lower() for k in bot_keywords):
            return
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO qbix_pageviews (path, referrer, user_agent) VALUES (%s, %s, %s)",
                    (path[:255], referrer[:500], ua[:500])
                )
            conn.commit()
    except Exception as e:
        print(f"[ANALYTICS] track error: {e}")

# Initialize database on startup
if DATABASE_URL:
    try:
        init_db()
    except Exception as e:
        print(f"[DB] Init failed: {e}")
else:
    print("[DB] No DATABASE_URL set — running without database")

def net_dues(member):
    return max(0, (member.get('dues') or 0) - (member.get('discount') or 0))

def offices_for(data, name):
    return [o['num'] for o in data['offices'] if o.get('member') == name]

def hours_included(data, member_name):
    """Sum confHours across all offices held by this member (default 6 per office)."""
    return sum(int(o.get('confHours') or 6) for o in data['offices'] if o.get('member') == member_name)


# ── Booking resource helpers ──────────────────────────────────────────────────
# A "resource" is anything members can book. Today: the conference room (always)
# plus any office whose status == 'Vacant'. Each booking carries resourceId so
# we can scope availability and conflict checks per resource.
CONFERENCE_ROOM_ID    = 'conference_room'
CONFERENCE_ROOM_LABEL = 'Conference Room'

def get_bookable_resources(data):
    """Return list of bookable resources: conference room + vacant offices.
    Each item: {id, type, label, floorplan?}. Used by the calendar resource
    picker (which shows a "Click to See Floor Plan" link when present) and to
    validate resourceId on booking create/edit.

    Conference Room floorplan: there's no floorplan field on bookingSettings,
    so we look up an office record whose num matches "Conference Room"
    (case-insensitive, trimmed) and reuse its floorplan. Rocky created such
    an office and marked it Occupied specifically so the office-form floorplan
    upload would be available for it. That same office is then filtered out
    of the dropdown below so it never appears as a duplicate option, even if
    its status is later switched to Vacant."""
    def _is_conf_office(o):
        return (o.get('num', '') or '').strip().lower() == \
               CONFERENCE_ROOM_LABEL.lower()

    conf_office = next((o for o in data.get('offices', []) if _is_conf_office(o)),
                       None)
    bs = data.get('bookingSettings', {}) or {}
    conf_fp = (conf_office.get('floorplan') if conf_office else None) \
              or bs.get('conferenceRoomFloorplan') or None

    resources = [{
        'id':        CONFERENCE_ROOM_ID,
        'type':      'conference_room',
        'label':     CONFERENCE_ROOM_LABEL,
        'floorplan': conf_fp,
    }]
    for o in data.get('offices', []):
        if _is_conf_office(o):
            # Skip the floorplan-holder office so it doesn't show up as a
            # duplicate "Conference Room" entry in the picker.
            continue
        if o.get('status') == 'Vacant':
            resources.append({
                'id':        o['id'],
                'type':      'office',
                'label':     f"Office {o.get('num', '')}".strip(),
                'floorplan': o.get('floorplan') or None,
            })
    return resources

def resource_label(data, resource_id):
    """Look up the human-readable label for a resourceId (for SMS templates,
    confirmation messages, admin views)."""
    if resource_id == CONFERENCE_ROOM_ID:
        return CONFERENCE_ROOM_LABEL
    for o in data.get('offices', []):
        if o.get('id') == resource_id:
            return f"Office {o.get('num', '')}".strip()
    return resource_id  # fallback — shouldn't happen for valid IDs

def _booking_duration_hours(b):
    """Compute booking duration in hours from start/end HH:MM strings.
    Returns 0 on parse error so a malformed record can't blow up totals."""
    try:
        sh, sm = (int(x) for x in b.get('start', '0:0').split(':'))
        eh, em = (int(x) for x in b.get('end',   '0:0').split(':'))
        minutes = (eh * 60 + em) - (sh * 60 + sm)
        return max(0, minutes) / 60.0
    except (ValueError, AttributeError):
        return 0.0

def _booking_billed_to(b):
    """Resolve which member account a booking's hours roll up to. Bookings
    made by occupants stamp `parentMember` (the company / member name); old
    bookings without that field fall back to `memberName` so their hours
    don't get lost when accounting changed."""
    return (b.get('parentMember') or b.get('memberName') or '')

def get_member_hours_used(data, member_name, year, month):
    """Sum confirmed booking hours billed to this member in the given month,
    across all resources (conference room + offices both draw from the same
    bucket). Occupants' bookings under this member roll up here via the
    parentMember field. Returns a float (e.g. 4.25 for 4h 15m)."""
    total = 0.0
    for b in data.get('bookings', []):
        if (_booking_billed_to(b) == member_name
                and b.get('year')   == year
                and b.get('month')  == month
                and b.get('status') != 'cancelled'):
            total += _booking_duration_hours(b)
    return total


# ── IndexNow helper ──────────────────────────────────────────────────────────
INDEXNOW_KEY = '12a5fb7e1c2143cd93db267462ec654c'

def ping_indexnow(urls):
    """Notify Bing IndexNow of new or updated URLs. urls is a list of full URLs."""
    try:
        payload = json.dumps({
            'host': 'www.qbixcentre.com',
            'key': INDEXNOW_KEY,
            'keyLocation': f'https://www.qbixcentre.com/{INDEXNOW_KEY}.txt',
            'urlList': urls
        }).encode('utf-8')
        req = urllib.request.Request(
            'https://api.indexnow.org/IndexNow',
            data=payload,
            headers={'Content-Type': 'application/json; charset=utf-8'},
            method='POST'
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            print(f"[IndexNow] Pinged {len(urls)} URL(s) — status {resp.status}")
    except Exception as e:
        print(f"[IndexNow] Ping failed: {e}")

# ── SMS helper (Twilio) ───────────────────────────────────────────────────────
def send_sms(to_phone, message):
    """Send SMS via Twilio. Phone number should be 10 digits, e.g. 4787379107.
    Empty messages are silently skipped — admin can blank an SMS template in
    the Booking Settings panel to disable that message entirely."""
    if not message or not str(message).strip():
        return False
    if not TWILIO_ACCOUNT_SID or not TWILIO_AUTH_TOKEN or not TWILIO_PHONE_NUMBER:
        print(f"[SMS] Twilio not configured — would send to {to_phone}: {message}")
        return False

    # Normalize phone to E.164 format
    digits = ''.join(filter(str.isdigit, str(to_phone)))
    if len(digits) == 10:
        to_e164 = f'+1{digits}'
    elif len(digits) == 11 and digits.startswith('1'):
        to_e164 = f'+{digits}'
    else:
        to_e164 = f'+{digits}'

    try:
        from twilio.rest import Client
        client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
        client.messages.create(
            body=message,
            from_=TWILIO_PHONE_NUMBER,
            to=to_e164
        )
        print(f"[SMS] Sent to {to_e164}")
        return True
    except Exception as e:
        print(f"[SMS ERROR] {e}")
        return False


# ── Auth helpers ──────────────────────────────────────────────────────────────
ADMIN_SESSION_TIMEOUT = 60 * 60  # 1 hour in seconds

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get('admin_authenticated'):
            return redirect(url_for('admin_login'))
        # Check inactivity timeout — if last activity was more than 1 hour ago,
        # expire the session and send back to login.
        last_active = session.get('last_active')
        now = datetime.utcnow().timestamp()
        if last_active and (now - last_active) > ADMIN_SESSION_TIMEOUT:
            session.clear()
            return redirect(url_for('admin_login') + '?reason=timeout')
        # Refresh last active timestamp on every authenticated request.
        session['last_active'] = now
        return f(*args, **kwargs)
    return decorated

def generate_code():
    return str(secrets.randbelow(900000) + 100000)  # 6-digit


# ── Login protection: rate limits, wrong-code caps, audit log ───────────────
# Every SMS code request and every wrong code is recorded as a row in
# qbix_auth_events (key, created_at). Limits are checked with one atomic
# INSERT + COUNT, so they hold across both gunicorn workers. If the database
# is unreachable the checks fail open (log and allow) rather than locking
# everyone out.
CODE_SENDS_PER_MINUTE   = 1    # per phone, per purpose (admin / book)
CODE_SENDS_PER_HOUR     = 5    # per phone, per purpose
CODE_SENDS_PER_IP_HOUR  = 20   # per visitor IP, admin + booking combined (backstop;
                               # the per-phone limits are the main control)
MAX_WRONG_CODES         = 5    # wrong guesses allowed per code
_auth_table_ready = False

def _client_ip():
    """Visitor IP. Railway's edge overwrites X-Real-IP with the client's
    address on every request (caller-supplied copies are replaced), and
    Railway recommends it for rate limiting. X-Forwarded-For can include
    proxy hops, so it is not used."""
    return (request.headers.get('X-Real-IP') or request.remote_addr or '').strip()[:64]

def _auth_event(key, window_seconds):
    """Record one event for `key` and return how many events `key` now has
    within the last `window_seconds` (including this one). Returns 0 if the
    database is unavailable (fail open)."""
    global _auth_table_ready
    if not DATABASE_URL:
        return 0
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                if not _auth_table_ready:
                    cur.execute(AUTH_EVENTS_DDL)
                    _auth_table_ready = True
                cur.execute("INSERT INTO qbix_auth_events (key) VALUES (%s)", (key[:200],))
                cur.execute(
                    "SELECT COUNT(*) FROM qbix_auth_events "
                    "WHERE key = %s AND created_at > NOW() - make_interval(secs => %s)",
                    (key[:200], window_seconds))
                n = cur.fetchone()[0]
                if secrets.randbelow(50) == 0:   # occasional cleanup
                    cur.execute("DELETE FROM qbix_auth_events "
                                "WHERE created_at < NOW() - INTERVAL '2 days'")
            conn.commit()
        return n
    except Exception as e:
        print(f'[AUTH] rate-limit store error (allowing): {e}', flush=True)
        return 0

def _auth_count(key, window_seconds):
    """Count events for `key` in the window without recording one."""
    if not DATABASE_URL:
        return 0
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM qbix_auth_events "
                    "WHERE key = %s AND created_at > NOW() - make_interval(secs => %s)",
                    (key[:200], window_seconds))
                return cur.fetchone()[0]
    except Exception as e:
        print(f'[AUTH] rate-limit store error (allowing): {e}', flush=True)
        return 0

def _code_send_blocked(purpose, phone):
    """Count a code request for this phone + visitor IP and return True if
    it is over any limit (in which case no SMS should be sent)."""
    ip = _client_ip()
    per_ip   = _auth_event(f'sms:ip:{ip}', 3600)
    per_min  = _auth_event(f'sms:{purpose}:{phone}:m', 60)
    per_hour = _auth_event(f'sms:{purpose}:{phone}:h', 3600)
    blocked = (per_min > CODE_SENDS_PER_MINUTE or per_hour > CODE_SENDS_PER_HOUR
               or per_ip > CODE_SENDS_PER_IP_HOUR)
    if blocked:
        print(f'[AUTH] {purpose} code request BLOCKED phone=..{phone[-4:]} ip={ip} '
              f'(minute={per_min} hour={per_hour} ip_hour={per_ip})', flush=True)
    return blocked

def _too_many_wrong_codes(sid):
    return _auth_count(f'wrong:{sid}', 900) >= MAX_WRONG_CODES

def _record_wrong_code(purpose, sid, phone):
    n = _auth_event(f'wrong:{sid}', 900)
    print(f'[AUTH] {purpose} wrong code #{n} phone=..{(phone or "")[-4:]} ip={_client_ip()}', flush=True)
    return n


# ── Template context ─────────────────────────────────────────────────────────
@app.context_processor
def inject_globals():
    # site_info — public-facing contact info from the DB (admin edits it on
    # the Marketing tab). Falls back to the DEFAULT_DATA values if the key
    # is missing. Templates can reference {{ site_info.phone }},
    # {{ site_info.email }}, {{ site_info.address }} anywhere.
    try:
        _data = get_db()
        _si = _data.get('siteInfo') or DEFAULT_DATA['siteInfo']
    except Exception:
        _si = DEFAULT_DATA['siteInfo']
    return {'now': datetime.now(), 'site_info': _si, 'ga_id': GA_MEASUREMENT_ID}


# Strip non-digit characters from a string — used to build tel: links from a
# formatted phone number (e.g. "(478) 216-2876" → "4782162876").
@app.template_filter('phone_digits')
def phone_digits(s):
    return re.sub(r'\D', '', s or '')


@app.template_filter('cl_optimize')
def cloudinary_optimize(url, width=None):
    """Inject Cloudinary delivery optimizations into an upload URL.

    Adds f_auto (auto-pick WebP/AVIF for modern browsers, fall back to JPEG/PNG)
    and q_auto (Cloudinary picks the best quality for filesize trade-off). When
    a width is supplied, also resizes via w_<n>,c_limit so images that fit a
    smaller layout aren't shipped at their original 4MB upload resolution.

    The transformation is inserted as a SEPARATE chain right after /upload/,
    so any existing inline transformations on the URL (e.g. ar_16:9,c_fill)
    are preserved and applied in sequence.

    Returns the URL unchanged if it's not a Cloudinary upload URL.
    """
    if not url or 'cloudinary.com' not in url or '/upload/' not in url:
        return url
    parts = url.split('/upload/', 1)
    if len(parts) != 2:
        return url
    transforms = ['f_auto', 'q_auto']
    if width:
        transforms.append('w_' + str(width))
        transforms.append('c_limit')  # never upscale beyond the original
    return parts[0] + '/upload/' + ','.join(transforms) + '/' + parts[1]


# ── Health check ──────────────────────────────────────────────────────────────
@app.route('/health')
def health():
    return jsonify({'ok': True, 'time': datetime.now().isoformat()})


def extract_youtube_id(url):
    """Pull the 11-char video ID out of any common YouTube URL format."""
    if not url:
        return ''
    m = re.search(r'(?:youtu\.be/|youtube\.com/(?:watch\?v=|embed/|shorts/))([A-Za-z0-9_-]{11})', url)
    return m.group(1) if m else ''


# ══════════════════════════════════════════════════════════════════════════════
# SEO HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def get_site_settings(page_key):
    """Return page_title, page_desc, page_h1 for a public page, falling back to defaults."""
    defaults = {
        'home': {
            'title': 'Private Office & Coworking Space in North Macon, GA | Qbix Centre',
            'description': 'Furnished private offices and coworking space at Northside Crossing in north Macon, GA. 24/7 access, AT&T Gigabit fiber, Starbucks coffee, conference room included. No long-term lease.',
            'h1': 'Your Professional Home in North Macon, Georgia',
        },
        'offices': {
            'title': 'Private Office Space for Rent in North Macon, GA | Qbix Centre',
            'description': "Browse available furnished offices at Qbix Centre — north Macon's flexible office membership community. Private, lockable offices from $575/mo. Schedule a tour today.",
            'h1': 'Office Space in North Macon, GA',
        },
        'amenities': {
            'title': 'Office Amenities & Included Features | Qbix Centre Macon GA',
            'description': 'Every furnished office at Qbix Centre includes AT&T Gigabit fiber, Starbucks coffee, conference room access, 24/7 entry, free parking, and janitorial service — all included.',
            'h1': 'Everything Included with Your Qbix Membership',
        },
        'news': {
            'title': 'News & Updates from Qbix Centre | North Macon Coworking',
            'description': "Stay up to date with Qbix Centre — announcements, member spotlights, and community news from north Macon's premier coworking and private office community.",
            'h1': 'Qbix Centre News & Updates',
        },
        'contact': {
            'title': 'Contact Qbix Centre | Schedule a Tour | North Macon Office Space',
            'description': 'Ready to see Qbix Centre in person? Schedule a tour at 500A Northside Crossing, Macon GA 31210. Call (478) 216-2876 or send a message — we respond within one business day.',
            'h1': 'Get in Touch with Qbix Centre',
        },
        'memberships': {
            'title': 'Memberships | Qbix Centre Macon GA',
            'description': 'Flexible office membership plans at Qbix Centre — private offices and coworking space in north Macon, GA without a long-term lease.',
            'h1': 'Membership Plans',
        },
    }
    db = get_db()
    saved = db.get('siteSettings', {}).get(page_key, {})
    d = defaults.get(page_key, {})
    return {
        'page_title': saved.get('title') or d.get('title', ''),
        'page_desc':  saved.get('description') or d.get('description', ''),
        'page_h1':    saved.get('h1') or d.get('h1', ''),
    }



# ══════════════════════════════════════════════════════════════════════════════
# SCHEDULED POST PUBLISHER
# Runs in a background thread every 60 seconds.
# Any post with scheduledFor <= now and draft=True gets published automatically.
# ══════════════════════════════════════════════════════════════════════════════

def _publish_scheduled_posts():
    """Check for scheduled posts whose publish time has arrived and publish them."""
    while True:
        try:
            now_iso = datetime.now().isoformat()
            data = get_db()
            changed = False
            for post in data.get('newsletter', []):
                scheduled = post.get('scheduledFor')
                if scheduled and post.get('draft') and scheduled <= now_iso:
                    post['draft'] = False
                    post['date'] = scheduled  # use scheduled time as publish date
                    post.pop('scheduledFor', None)
                    changed = True
            if changed:
                save_data(data)
        except Exception:
            pass  # never crash the thread
        time.sleep(60)

# Start the scheduler thread once (not in debug reloader child process)
if not os.environ.get('WERKZEUG_RUN_MAIN'):
    _sched_thread = threading.Thread(target=_publish_scheduled_posts, daemon=True)
    _sched_thread.start()

# ══════════════════════════════════════════════════════════════════════════════
# PUBLIC WEBSITE ROUTES
# ══════════════════════════════════════════════════════════════════════════════

@app.route('/robots.txt')
def robots_txt():
    lines = [
        'User-agent: *',
        'Allow: /',
        'Disallow: /admin',
        'Disallow: /admin/',
        '',
        f'Sitemap: {APP_URL}/sitemap.xml',
    ]
    return '\n'.join(lines), 200, {'Content-Type': 'text/plain'}

@app.route('/12a5fb7e1c2143cd93db267462ec654c.txt')
def indexnow_key():
    return '12a5fb7e1c2143cd93db267462ec654c', 200, {'Content-Type': 'text/plain'}

@app.route('/sitemap.xml')
def sitemap():
    data = get_db()
    today = datetime_date.today().isoformat()

    # Static pages
    urls = [
        {'loc': APP_URL + '/',            'priority': '1.0', 'changefreq': 'weekly',  'lastmod': today},
        {'loc': APP_URL + '/memberships', 'priority': '0.9', 'changefreq': 'monthly', 'lastmod': today},
        {'loc': APP_URL + '/news',        'priority': '0.7', 'changefreq': 'weekly',  'lastmod': today},
        {'loc': APP_URL + '/contact',     'priority': '0.8', 'changefreq': 'monthly', 'lastmod': today},
        {'loc': APP_URL + '/book',        'priority': '0.6', 'changefreq': 'monthly', 'lastmod': today},
    ]

    # Vacant office detail pages
    for o in data.get('offices', []):
        if o.get('status') == 'Vacant':
            urls.append({
                'loc': APP_URL + f'/offices/{o["id"]}',
                'priority': '0.9',
                'changefreq': 'weekly',
                'lastmod': today,
            })

    # Published news posts
    for p in data.get('newsletter', []):
        if not p.get('draft') and p.get('id'):
            lastmod = p.get('date', today)[:10] if p.get('date') else today
            urls.append({
                'loc': APP_URL + f'/news/{p["id"]}',
                'priority': '0.6',
                'changefreq': 'never',
                'lastmod': lastmod,
            })

    xml = ['<?xml version="1.0" encoding="UTF-8"?>']
    xml.append('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">')
    for u in urls:
        xml.append('  <url>')
        xml.append(f'    <loc>{u["loc"]}</loc>')
        xml.append(f'    <lastmod>{u["lastmod"]}</lastmod>')
        xml.append(f'    <changefreq>{u["changefreq"]}</changefreq>')
        xml.append(f'    <priority>{u["priority"]}</priority>')
        xml.append('  </url>')
    xml.append('</urlset>')
    return '\n'.join(xml), 200, {'Content-Type': 'application/xml'}

@app.route('/')
def home():
    track_pageview('/')
    data = get_db()
    vacant        = [o for o in data['offices'] if o['status'] == 'Vacant']
    home_gallery  = data.get('homeGallery', [])
    site_amenities = data.get('siteAmenities') or [
        'Fully Furnished Offices',
        '24/7 Access',
        'Wired & Wireless Internet',
        'Sit/Stand Ergonomic Desks',
        '6 Hours Conference Room/Month per Office',
        'Unlimited Water & Coffee',
        'Free Document Scanning & Printing',
        'Free Janitorial Services & Document Destruction',
        'Mail Handling',
        'Free Parking',
    ]
    posts = sorted(
        [p for p in data.get('posts', []) if not p.get('draft', False)],
        key=lambda p: p.get('date', ''), reverse=True
    )[:3]
    # OG image — use first home gallery photo, else first vacant office photo
    og_image = ''
    if home_gallery:
        og_image = home_gallery[0].get('url','')
    elif vacant and vacant[0].get('photos'):
        og_image = vacant[0]['photos'][0].get('url','')
    page_content = data.get('pageContent', {})
    video_url = page_content.get('video-url') or 'https://youtu.be/7sFBn4oMl9c'
    video_youtube_id = extract_youtube_id(video_url)
    return render_template('public/home.html',
        **get_site_settings('home'),
        vacant=vacant, site_amenities=site_amenities,
        home_gallery=home_gallery, posts=posts,
        canonical_url=APP_URL+'/',
        og_image=og_image,
        ga_id=GA_MEASUREMENT_ID,
        page_content=page_content,
        video_url=video_url,
        video_youtube_id=video_youtube_id,
        attraction_photos=data.get('attractionPhotos', []),
        attraction_tiles=data.get('attractionTiles', []))

@app.route('/offices')
def offices_page():
    return redirect('/#offices')

@app.route('/offices/<office_id>')
def office_detail(office_id):
    track_pageview(f'/offices/{office_id}')
    data = get_db()
    office = next((o for o in data['offices'] if o['id'] == office_id), None)
    if not office:
        abort(404)
    # Only show vacant offices publicly; redirect occupied ones back to offices list
    if office.get('status') != 'Vacant':
        return redirect('/#offices')
    # Get next/prev vacant offices for navigation
    vacant = [o for o in data['offices'] if o['status'] == 'Vacant']
    idx = next((i for i, o in enumerate(vacant) if o['id'] == office_id), 0)
    prev_office = vacant[idx - 1] if idx > 0 else None
    next_office = vacant[idx + 1] if idx + 1 < len(vacant) else None
    og_image = office['photos'][0]['url'] if office.get('photos') else ''
    og_title = f'Office {office["num"]} — {office.get("sqft","")} sq ft | Qbix Centre Macon GA'
    og_desc  = office.get('description') or f'Private furnished office {office["num"]} at Qbix Centre, north Macon GA. {office.get("sqft","")} sq ft, ${office.get("listDues","")}/mo.'
    return render_template('public/office_detail.html', office=office,
                           prev_office=prev_office, next_office=next_office,
                           canonical_url=APP_URL+f'/offices/{office_id}',
                           og_image=og_image, og_title=og_title, og_desc=og_desc,
                           ga_id=GA_MEASUREMENT_ID)

@app.route('/amenities')
def amenities():
    return redirect('/#amenities')

@app.route('/memberships')
def memberships():
    track_pageview('/memberships')
    try:
        data = get_db()
        pc   = data.get('pageContent') or {}
    except Exception:
        pc   = {}
    return render_template('public/memberships.html',
                           page_title   = 'Memberships | Qbix Centre Macon GA',
                           page_desc    = 'Flexible office membership plans at Qbix Centre — private offices and coworking space in north Macon, GA without a long-term lease.',
                           canonical_url= APP_URL + '/memberships',
                           ga_id        = GA_MEASUREMENT_ID,
                           mbr_hero_sub = pc.get('mbr-hero-sub') or '',
                           mbr_heading  = pc.get('mbr-cs-heading') or 'Memberships',
                           mbr_body     = pc.get('mbr-cs-body') or '')

# While on, contact form messages are still saved for the dashboard, but no
# text/email alert goes to the admin and no auto-reply goes out. On unless the
# Railway variable CONTACT_ALERTS_PAUSED is set to 0.
CONTACT_ALERTS_PAUSED = os.environ.get('CONTACT_ALERTS_PAUSED', '1').strip() != '0'
CONTACT_FORM_SALT = 'contact-form'
CONTACT_FORM_MIN_SECONDS = 3
CONTACT_FORM_MAX_AGE = 7 * 24 * 3600  # a tab left open up to a week still works

@app.route('/contact')
def contact():
    track_pageview('/contact')
    # Signed, server-side timestamp for the spam time check (see contact_submit).
    form_token = serializer.dumps('contact', salt=CONTACT_FORM_SALT)
    return render_template('public/contact.html', **get_site_settings('contact'),
                           form_token=form_token,
                           canonical_url=APP_URL+'/contact', ga_id=GA_MEASUREMENT_ID)

@app.route('/privacy')
def privacy():
    track_pageview('/privacy')
    data = get_db()
    privacy_sms_html = data.get('bookingSettings', {}).get('privacySmsHtml', '')
    return render_template('public/privacy.html',
                           privacy_sms_html=privacy_sms_html,
                           page_title='Privacy Policy | Qbix Centre Macon GA',
                           page_desc='Read the Qbix Centre privacy policy covering how we collect, use, and protect your personal information.',
                           ga_id=GA_MEASUREMENT_ID)

@app.route('/sms-optin')
def sms_optin():
    track_pageview('/sms-optin')
    return render_template('public/sms_optin.html', ga_id=GA_MEASUREMENT_ID)

def _contact_drop(reason):
    """Silently discard a contact submission judged to be spam. The sender
    sees the normal thank-you; the reason goes to the Railway log."""
    print(f'[CONTACT] dropped: {reason} ip={request.headers.get("X-Forwarded-For", request.remote_addr)}', flush=True)
    flash('Thank you! We will be in touch shortly.', 'success')
    return redirect(url_for('contact'))

@app.route('/contact', methods=['POST'])
def contact_submit():
    # ── Spam guards ─────────────────────────────────────────────────────────
    # 1) Honeypot: the public form has a hidden "website" field that real
    #    visitors never see. If it's filled in, this is a bot — pretend the
    #    submission worked but drop it on the floor.
    if (request.form.get('website') or '').strip():
        return _contact_drop('honeypot')

    # 2) Time check: the GET /contact page embeds a token signed with
    #    SECRET_KEY that carries the server's page-load time. A submission
    #    with no token, a forged one, or one sent less than ~3 seconds after
    #    the page loaded is a bot. Bots that POST straight to /contact without
    #    loading the page have no token, so they are caught here too.
    form_token = (request.form.get('_ft') or '').strip()
    if not form_token:
        return _contact_drop('no form token')
    try:
        _, signed_at = serializer.loads(form_token, salt=CONTACT_FORM_SALT,
                                        max_age=CONTACT_FORM_MAX_AGE,
                                        return_timestamp=True)
    except SignatureExpired:
        # Probably a real person who left the tab open for a long time.
        flash('This form expired. Please send your message again.', 'error')
        return redirect(url_for('contact'))
    except BadSignature:
        return _contact_drop('bad form token')
    elapsed = (datetime.now(signed_at.tzinfo) - signed_at).total_seconds()
    if elapsed < CONTACT_FORM_MIN_SECONDS:
        return _contact_drop(f'too fast ({elapsed:.1f}s)')

    # 2b) Required fields: the browser enforces these, so a submission
    #     missing any of them did not come from the real form.
    if not (request.form.get('name') or '').strip():
        return _contact_drop('no name')
    if not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', (request.form.get('email') or '').strip()):
        return _contact_drop('bad email')
    if not (request.form.get('message') or '').strip():
        return _contact_drop('no message')

    # 3) Phone format: optional field, but if the visitor enters anything in
    #    it, it must contain exactly 10 digits (US format). Bots often dump
    #    junk text into the phone slot or use foreign numbers; this catches
    #    those without rejecting visitors who leave phone blank.
    phone_raw = (request.form.get('phone') or '').strip()
    if phone_raw:
        phone_digits_only = re.sub(r'\D', '', phone_raw)
        if len(phone_digits_only) != 10:
            return _contact_drop('bad phone')

    name    = request.form.get('name', '').strip()
    email   = request.form.get('email', '').strip()
    phone   = request.form.get('phone', '').strip()
    subject = request.form.get('subject', '').strip()
    message = request.form.get('message', '').strip()

    # Store message in database
    data = get_db()
    data.setdefault('contact_messages', [])
    import secrets as _sec
    msg_entry = {
        'id': '_' + _sec.token_hex(4),
        'name': name,
        'email': email,
        'phone': phone,
        'subject': subject,
        'message': message,
        'date': datetime.now().isoformat(),
        'read': False,
    }
    data['contact_messages'].insert(0, msg_entry)
    save_data(data)

    if CONTACT_ALERTS_PAUSED:
        # Message is saved for the dashboard; no text or email alert to admin.
        print(f'[CONTACT] saved, alerts paused: name={name!r} ip={_client_ip()}', flush=True)
        flash('Thank you! We will be in touch shortly.', 'success')
        return redirect(url_for('contact'))

    # SMS notification to admin
    sms_text = f'New Qbix website message from {name}: {message[:100]}'
    send_sms(ADMIN_PHONE, sms_text)

    # Email alert to admin with full message details
    phone_display = phone if phone else 'not provided'
    admin_body = (
        f'<p>A new message was submitted through the Qbix Centre contact form.</p>'
        f'<table style="border-collapse:collapse;width:100%;">'
        f'<tr><td style="padding:8px;border:1px solid #e2e8f0;font-weight:bold;width:120px;">Name</td>'
        f'<td style="padding:8px;border:1px solid #e2e8f0;">{name}</td></tr>'
        f'<tr><td style="padding:8px;border:1px solid #e2e8f0;font-weight:bold;">Email</td>'
        f'<td style="padding:8px;border:1px solid #e2e8f0;"><a href="mailto:{email}">{email}</a></td></tr>'
        f'<tr><td style="padding:8px;border:1px solid #e2e8f0;font-weight:bold;">Phone</td>'
        f'<td style="padding:8px;border:1px solid #e2e8f0;">{phone_display}</td></tr>'
        f'<tr><td style="padding:8px;border:1px solid #e2e8f0;font-weight:bold;">Subject</td>'
        f'<td style="padding:8px;border:1px solid #e2e8f0;">{subject}</td></tr>'
        f'<tr><td style="padding:8px;border:1px solid #e2e8f0;font-weight:bold;">Message</td>'
        f'<td style="padding:8px;border:1px solid #e2e8f0;">{message}</td></tr>'
        f'</table>'
        f'<p style="margin-top:16px;"><a href="{APP_URL}/admin" '
        f'style="background:#1a1a2e;color:#fff;padding:10px 20px;border-radius:6px;text-decoration:none;">'
        f'View in Dashboard</a></p>'
    )
    send_email_async(ADMIN_EMAIL, 'Qbix Centre Admin',
                     f'New contact message from {name}', admin_body)

    # Auto-reply to the submitter
    if email:
        reply_body = (
            f'<p>Hi {name},</p>'
            f'<p>Thanks for reaching out to Qbix Centre! We received your message and will get back to you shortly.</p>'
            f'<p>In the meantime, feel free to explore our website at '
            f'<a href="https://www.qbixcentre.com">www.qbixcentre.com</a> '
            f'or give us a call at (478) 216-2876.</p>'
            f'<p>We look forward to connecting with you!</p>'
            f'<p>— The Qbix Centre Team</p>'
        )
        send_email_async(email, name, 'We received your message — Qbix Centre', reply_body)

    flash('Thank you! We will be in touch shortly.', 'success')
    return redirect(url_for('contact'))

@app.route('/admin/api/site-settings', methods=['GET', 'POST'])
@login_required
def api_site_settings():
    db = get_db()
    if request.method == 'GET':
        return jsonify(db.get('siteSettings', {}))
    data = request.get_json(force=True)
    db['siteSettings'] = data
    save_data(db)
    return jsonify({'ok': True})


@app.route('/admin/api/site-info', methods=['GET', 'POST'])
@login_required
def api_site_info():
    """Public-facing contact info (phone / email / address) edited from the
    Marketing tab. Templates and the agreement read from the same source."""
    db = get_db()
    if request.method == 'GET':
        return jsonify(db.get('siteInfo', dict(DEFAULT_DATA['siteInfo'])))
    payload = request.get_json(force=True) or {}
    # Whitelist fields so the admin form can't drop unrelated keys into the
    # blob. Strip whitespace and fall back to existing values for blanks.
    current = db.get('siteInfo') or dict(DEFAULT_DATA['siteInfo'])
    new = {
        'phone':   (payload.get('phone',   current.get('phone',   ''))   or '').strip(),
        'email':   (payload.get('email',   current.get('email',   ''))   or '').strip(),
        'address': (payload.get('address', current.get('address', '')) or '').strip(),
    }
    db['siteInfo'] = new
    save_data(db)
    return jsonify({'ok': True, 'siteInfo': new})

@app.route('/admin/api/home-gallery', methods=['GET', 'POST'])
@login_required
def api_home_gallery():
    db = get_db()
    if request.method == 'GET':
        return jsonify({'ok': True, 'photos': db.get('homeGallery', [])})
    data = request.get_json(force=True)
    db['homeGallery'] = data.get('photos', [])
    save_data(db)
    return jsonify({'ok': True})

@app.route('/admin/api/site-amenities', methods=['GET', 'POST'])
@login_required
def api_site_amenities():
    db = get_db()
    if request.method == 'GET':
        return jsonify({'ok': True, 'amenities': db.get('siteAmenities', [])})
    data = request.get_json(force=True)
    db['siteAmenities'] = data.get('amenities', [])
    save_data(db)
    return jsonify({'ok': True})


@app.route('/admin/api/contact-messages')
@login_required
def get_contact_messages():
    data = get_db()
    return jsonify({'ok': True, 'messages': data.get('contact_messages', [])})

@app.route('/admin/api/contact-messages/<msg_id>/read', methods=['POST'])
@login_required
def mark_message_read(msg_id):
    data = get_db()
    msg = next((m for m in data.get('contact_messages', []) if m['id'] == msg_id), None)
    if msg:
        msg['read'] = True
        save_data(data)
    return jsonify({'ok': True})

@app.route('/admin/api/contact-messages/bulk-delete', methods=['POST'])
@login_required
def bulk_delete_contact_messages():
    """Delete several contact messages in one read + one save, so the
    dashboard's "Delete selected" can't race itself with N separate saves."""
    ids = set((request.get_json(silent=True) or {}).get('ids') or [])
    if not ids:
        return jsonify({'ok': False, 'error': 'No messages selected.'}), 400
    data = get_db()
    before = len(data.get('contact_messages', []))
    data['contact_messages'] = [m for m in data.get('contact_messages', []) if m.get('id') not in ids]
    deleted = before - len(data['contact_messages'])
    save_data(data)
    return jsonify({'ok': True, 'deleted': deleted})

@app.route('/admin/api/contact-messages/<msg_id>/delete', methods=['POST'])
@login_required
def delete_contact_message(msg_id):
    data = get_db()
    data['contact_messages'] = [m for m in data.get('contact_messages', []) if m['id'] != msg_id]
    save_data(data)
    return jsonify({'ok': True})

@app.route('/news')
def news():
    track_pageview('/news')
    data = get_db()
    posts = sorted(data.get('newsletter', []), key=lambda x: x.get('date',''), reverse=True)
    # Only show published (not draft) posts
    posts = [p for p in posts if not p.get('draft')]
    cat_filter = request.args.get('category', '')
    categories = sorted(set(p.get('category','') for p in posts if p.get('category')))
    if cat_filter:
        posts = [p for p in posts if p.get('category') == cat_filter]
    return render_template('public/news.html', **get_site_settings('news'),
                           posts=posts, categories=categories,
                           cat_filter=cat_filter,
                           canonical_url=APP_URL+'/news',
                           ga_id=GA_MEASUREMENT_ID)

@app.route('/news/<post_id>')
def news_post(post_id):
    data = get_db()
    posts = sorted(data.get('newsletter', []), key=lambda x: x.get('date',''), reverse=True)
    post = next((p for p in posts if p['id'] == post_id), None)
    if not post:
        abort(404)
    idx = posts.index(post)
    prev_post = posts[idx + 1] if idx + 1 < len(posts) else None
    next_post = posts[idx - 1] if idx > 0 else None
    og_image = post.get('heroPhoto',{}).get('url','') if post.get('heroPhoto') else ''
    og_desc  = post.get('body','')[:160].replace('<','').replace('>','') if post.get('body') else ''
    return render_template('public/news_post.html', post=post,
                           prev_post=prev_post, next_post=next_post,
                           canonical_url=APP_URL+f'/news/{post_id}',
                           og_image=og_image, og_title=post.get('subject',''),
                           og_desc=og_desc,
                           ga_id=GA_MEASUREMENT_ID)


# ══════════════════════════════════════════════════════════════════════════════
# ONBOARDING FLOW (public — for prospective members)
# ══════════════════════════════════════════════════════════════════════════════

@app.route('/onboard')
def onboard_home():
    track_pageview('/onboard')
    """Landing page linked from website — general interest form."""
    return render_template('public/onboard_home.html', noindex=True, ga_id=GA_MEASUREMENT_ID)

@app.route('/onboard/<token>')
def onboard(token):
    """Personalized onboarding link sent by admin."""
    data = get_db()
    info = _ot_get(data, token)   # filters expired
    if not info:
        return render_template('public/onboard_expired.html', noindex=True)
    return render_template('public/onboard.html', token=token, info=info, noindex=True, ga_id=GA_MEASUREMENT_ID)

@app.route('/onboard/<token>/submit', methods=['POST'])
def onboard_submit(token):
    data = get_db()
    if not _ot_get(data, token):
        return jsonify({'ok': False, 'error': 'Link expired'}), 400

    form = request.form

    # Create pending member
    member_id = '_' + secrets.token_hex(4)
    member = {
        'id':        member_id,
        'name':      form.get('company') or form.get('firstName') + ' ' + form.get('lastName'),
        'status':    'Pending',
        'start':     form.get('startDate', ''),
        'end':       '',
        'dues':      0,
        'discount':  0,
        'deposit':   0,
        'notes':     form.get('notes', ''),
        'email':     form.get('email', ''),
        'phone':     form.get('phone', ''),
        'address':   form.get('address', ''),
        'city':      form.get('city', ''),
        'state':     form.get('state', ''),
        'zip':       form.get('zip', ''),
        'website':   form.get('website', ''),
        'attachments':      [],
        'agreementSent':    '',
        'agreementSigned':  '',
        'emergencyName':    form.get('emergencyName', ''),
        'emergencyPhone':   form.get('emergencyPhone', ''),
        'emergencyRel':     form.get('emergencyRel', ''),
        'onboardedAt':      datetime.now().isoformat(),
    }
    data['members'].append(member)

    # Create pending occupant
    occ_id = '_' + secrets.token_hex(4)
    occupant = {
        'id':          occ_id,
        'name':        form.get('firstName', '') + ' ' + form.get('lastName', ''),
        'company':     member['name'],
        'phone':       form.get('phone', ''),
        'email':       form.get('email', ''),
        'office':      '',
        'endDate':     '',
        'status':      'Pending',
        'dlAttachment': None,
    }
    data['occupants'].append(occupant)
    save_data(data)

    # Notify admin
    send_email_async(
        ADMIN_EMAIL, 'Qbix Centre Admin',
        f'New onboarding submission: {member["name"]}',
        f'<p>A new prospect has completed the onboarding form.</p>'
        f'<p><b>Name:</b> {occupant["name"]}<br>'
        f'<b>Company:</b> {member["name"]}<br>'
        f'<b>Email:</b> {member["email"]}<br>'
        f'<b>Phone:</b> {member["phone"]}</p>'
        f'<p><a href="{APP_URL}/admin" '
        f'style="background:#1a1a2e;color:#fff;padding:10px 20px;border-radius:6px;text-decoration:none;">'
        f'Review in Dashboard</a></p>'
    )

    # Welcome email to the new member
    if member.get('email'):
        welcome_body = (
            f'<p>Hi {occupant["name"]},</p>'
            f'<p>Thanks for completing your Qbix Centre application! We have received your information and '
            f'our team will review it and be in touch soon to get you all set up.</p>'
            f'<p>Here is a quick look at what to expect next:</p>'
            f'<ul>'
            f'<li>We will review your application and confirm your membership details.</li>'
            f'<li>You will receive your membership agreement to sign.</li>'
            f'<li>Once active, you can book the conference room online anytime at '
            f'<a href="{APP_URL}/book">{APP_URL}/book</a>.</li>'
            f'</ul>'
            f'<p>Questions? Reply to this email or call us at (478) 216-2876.</p>'
            f'<p>We look forward to welcoming you to Qbix Centre!</p>'
            f'<p>— The Qbix Centre Team</p>'
        )
        send_email_async(member['email'], occupant['name'],
                         'Welcome to Qbix Centre — Application Received', welcome_body)

    _ot_del(data, token)
    save_data(data)
    return jsonify({'ok': True})


# ══════════════════════════════════════════════════════════════════════════════
# CONFERENCE ROOM BOOKING (member-facing)
# ══════════════════════════════════════════════════════════════════════════════

@app.route('/book')
def book_home():
    data = get_db()
    bs   = data.get('bookingSettings', {})
    return render_template('public/book_home.html',
        opt_in_disclosure=bs.get('optInDisclosure', ''),
        page_title='Book a Conference Room | Qbix Centre Macon GA',
        page_desc='Reserve the Qbix Centre conference room online. Members can book by the hour — 24/7 access, no hassle.',
        ga_id=GA_MEASUREMENT_ID)

# ── Emergency pause for all sign-ins ────────────────────────────────────────
# While AUTH_PAUSED is on, the admin login and booking sign-in accept nothing:
# no SMS codes are sent and no codes are verified. Sessions that are already
# signed in keep working. It is ON unless the Railway variable AUTH_PAUSED is
# set to 0 (or this default is changed back in code).
AUTH_PAUSED = os.environ.get('AUTH_PAUSED', '1').strip() != '0'
_AUTH_PAUSED_ENDPOINTS = {'book_request_code', 'book_verify', 'admin_login', 'admin_2fa'}

@app.before_request
def _auth_pause_guard():
    if not AUTH_PAUSED or request.endpoint not in _AUTH_PAUSED_ENDPOINTS:
        return None
    if request.endpoint in ('book_request_code', 'book_verify'):
        print(f'[AUTH] paused: refused {request.endpoint} ip={_client_ip()}', flush=True)
        return jsonify({'ok': False, 'error': 'Online booking sign-in is temporarily '
                        'unavailable. Please try again later.'})
    if request.endpoint == 'admin_login' and session.get('admin_authenticated'):
        return None   # already signed in: go on to the dashboard as usual
    if request.method == 'POST' or request.endpoint == 'admin_2fa':
        print(f'[AUTH] paused: refused {request.endpoint} {request.method} ip={_client_ip()}', flush=True)
        session.pop('admin_2fa_sid', None); session.pop('admin_2fa_decoy', None)
        return redirect(url_for('admin_login'))
    flash('Admin sign-in is temporarily paused.', 'error')
    return None

@app.route('/book/request-code', methods=['POST'])
def book_request_code():
    """Phone-number entry point. We look up the phone in OCCUPANTS only
    (members are companies, not booking entities — see 'Occupants vs members'
    in QBIX_HANDOFF.md). If found, we text a 6-digit code, stash a server-side
    pending entry, and return a session id. The client then POSTs that id +
    the code to /book/verify to receive a booking token."""
    raw_phone = (request.get_json(silent=True) or {}).get('phone', '')
    phone     = _normalize_phone(raw_phone)
    if not phone:
        return jsonify({'ok': False, 'error': 'Please enter a valid 10-digit phone number.'})

    # Rate limit before anything else, so repeated requests can neither
    # trigger texts nor be used to probe which numbers are on file.
    if _code_send_blocked('book', phone):
        return jsonify({'ok': False, 'error': 'Too many code requests. '
                        'Please wait a few minutes and try again.'})

    data     = get_db()
    occupant = _member_by_phone(data, phone)
    if not occupant:
        # Phone not on file → not a member. Send the user to the Memberships
        # page so they can learn about plans instead of seeing a dead-end error.
        return jsonify({'ok': False, 'notMember': True,
                        'redirect': '/memberships',
                        'error': 'No membership found for that number.'})

    # The calendar finds the member account by an exact name match on the
    # occupant's company. Catch a mismatch here instead of texting a code and
    # then silently bouncing them back to sign-in.
    parent_name = (occupant.get('_phone_parent_member') or '').strip()
    if not parent_name or not any(m.get('name') == parent_name for m in data.get('members', [])):
        print(f'[BOOK] Occupant {occupant.get("name","")!r} ({phone[-4:]}) has company '
              f'{parent_name!r} with no matching member account', flush=True)
        return jsonify({'ok': False,
                        'error': 'Your booking account isn\u2019t fully set up yet. '
                                 'Please call (478) 216-2876 and we\u2019ll fix it right away.'})

    # Issue a session id, stash code + occupant identity in the pending2fa
    # store so /book/verify can finalize.
    code = generate_code()
    sid  = secrets.token_urlsafe(16)
    _p2fa_set(data, sid, {
        'code':         code,
        'expires':      datetime.now() + timedelta(minutes=10),
        'purpose':      'book',
        'phone':        phone,
        'email':        occupant.get('_phone_member_email', ''),
        'name':         occupant.get('_phone_member_name', ''),
        'parentMember': occupant.get('_phone_parent_member', ''),
    })
    save_data(data)

    send_sms(phone, f'Qbix Centre booking code: {code}. Expires in 10 minutes.')
    print(f'[AUTH] book code sent phone=..{phone[-4:]} ip={_client_ip()}', flush=True)
    return jsonify({'ok': True, 'sid': sid, 'phoneTail': phone[-4:]})

@app.route('/book/verify', methods=['POST'])
def book_verify():
    # Accept either {sid, code} (new flow) or the legacy {token, code} payload
    # so older client builds during deploy don't 500.
    body = request.get_json(silent=True) or {}
    sid  = body.get('sid') or body.get('token', '')
    code = (body.get('code') or '').strip()

    data  = get_db()
    entry = _p2fa_get(data, sid)   # already filters out expired entries
    # Unknown/expired sid: nothing to delete, and no save_data here, so
    # junk requests can't make the app rewrite the main data blob.
    if not entry or entry.get('purpose') != 'book':
        return jsonify({'ok': False, 'error': 'Invalid or expired session.'})
    if _too_many_wrong_codes(sid):
        return jsonify({'ok': False, 'error': 'Too many incorrect codes. '
                        'Please request a new code.'})
    if not secrets.compare_digest(str(entry['code']), code):
        n = _record_wrong_code('book', sid, entry.get('phone'))
        if n >= MAX_WRONG_CODES:
            return jsonify({'ok': False, 'error': 'Too many incorrect codes. '
                            'Please request a new code.'})
        return jsonify({'ok': False, 'error': 'Incorrect code.'})
    print(f'[AUTH] book sign-in OK name={entry.get("name","")!r} '
          f'phone=..{(entry.get("phone") or "")[-4:]} ip={_client_ip()}', flush=True)

    # Issue booking session token. Carry parentMember so /book/slots etc. can
    # roll hours up to the right member account without re-deriving from the
    # occupant on every call.
    booking_token = secrets.token_urlsafe(32)
    _bt_set(data, booking_token, {
        'email':        entry.get('email', ''),
        'name':         entry.get('name', ''),
        'parentMember': entry.get('parentMember', ''),
        'expires':      datetime.now() + timedelta(hours=2),
    })
    _p2fa_del(data, sid)
    save_data(data)
    return jsonify({'ok': True, 'bookingToken': booking_token})

@app.route('/book/calendar')
def book_calendar():
    bt = request.args.get('token', '')
    data = get_db()
    entry = _bt_get(data, bt)   # filters expired
    if not entry:
        return redirect(url_for('book_home'))
    # Sessions are now created by occupant lookup, so the parent member name
    # is stamped on the token. We look up the member record by that name to
    # compute included hours; occupants without a valid parent member can't
    # book (their hours bucket would be undefined).
    parent_name = (entry.get('parentMember') or '').strip()
    member = next((m for m in data['members']
                   if m.get('name') == parent_name), None) if parent_name else None
    if not member:
        print(f'[BOOK] Calendar bounce: no member account named {parent_name!r} '
              f'for {entry.get("name","")!r}', flush=True)
        return redirect(url_for('book_home'))

    included  = hours_included(data, member['name'])
    resources = get_bookable_resources(data)
    bs        = data.get('bookingSettings', {})
    # Booking window: conference room = this month + 2; offices = this month + 1.
    # next1_dt = first day of next month; next2_dt = first day of month after that.
    now       = datetime.now()
    next1_dt  = (now.replace(day=1) + timedelta(days=32)).replace(day=1)
    next2_dt  = (next1_dt + timedelta(days=32)).replace(day=1)
    return render_template('public/book_calendar.html',
        token=bt,
        member_name=entry['name'],
        member_email=entry.get('email', ''),
        included_hours=included,
        resources=resources,
        min_year=now.year,        min_month=now.month,
        max_year=next1_dt.year,   max_month=next1_dt.month,
        conf_max_year=next2_dt.year, conf_max_month=next2_dt.month,
        opt_in_disclosure=bs.get('optInDisclosure', ''),
        noindex=True,
        ga_id=GA_MEASUREMENT_ID)

@app.route('/book/slots')
def book_slots():
    """Return booked slots for a given month plus the signed-in member's
    per-month hours usage. Optional ?resource_id=... filters slots to a single
    resource (used by phase-2 UI). Hours-used totals span ALL resources since
    conference room and office bookings share one monthly bucket."""
    bt = request.args.get('token', '')
    data  = get_db()
    entry = _bt_get(data, bt)
    if not entry:
        return jsonify({'ok': False}), 401

    year  = int(request.args.get('year',  datetime.now().year))
    month = int(request.args.get('month', datetime.now().month))
    resource_filter = request.args.get('resource_id', '').strip()

    slots = [b for b in data.get('bookings', [])
             if b.get('year') == year and b.get('month') == month
             and b.get('status') != 'cancelled'
             and (not resource_filter or b.get('resourceId') == resource_filter)]

    # Hours/limits live on the parent member account (the company). All
    # occupants share that bucket; the token carries `parentMember` so we
    # don't have to re-derive it from the occupant record on every call.
    parent_member  = (entry.get('parentMember') or '').strip()
    hours_used     = get_member_hours_used(data, parent_member, year, month) if parent_member else 0.0
    hours_inc      = hours_included(data, parent_member) if parent_member else 0
    bs             = data.get('bookingSettings', {})
    overage_rate   = bs.get('overageRatePerHour', 25)

    return jsonify({
        'ok':            True,
        'slots':         slots,
        'hoursUsed':     round(hours_used, 2),
        'hoursIncluded': hours_inc,
        'overageRate':   overage_rate,
    })

@app.route('/book/my-bookings')
def book_my_bookings():
    """Return ALL of the signed-in member's upcoming (today-and-later)
    bookings across every resource in a single round trip. Used by the
    member calendar's "My Upcoming Bookings" panel so it doesn't need to
    pull two months of all-resource data and filter client-side."""
    bt = request.args.get('token', '')
    data  = get_db()
    entry = _bt_get(data, bt)
    if not entry:
        return jsonify({'ok': False}), 401

    member_name  = (entry.get('name', '') or '').strip().lower()
    member_email = (entry.get('email', '') or '').strip().lower()
    parent_member = (entry.get('parentMember', '') or '').strip().lower()
    today_iso  = datetime.now().date().isoformat()

    def _is_mine(b):
        if not b: return False
        bn = (b.get('memberName',  '') or '').strip().lower()
        be = (b.get('memberEmail', '') or '').strip().lower()
        bp = (b.get('parentMember', '') or '').strip().lower()
        # Match by occupant identity first; also match legacy / member-level
        # bookings that share this occupant's parent member account so old
        # admin-created bookings (memberName=company) still show up.
        if parent_member and (bp == parent_member or bn == parent_member): return True
        if member_name  and bn == member_name:  return True
        if member_email and be == member_email: return True
        return False

    mine = [b for b in data.get('bookings', [])
            if b.get('status') != 'cancelled'
            and (b.get('date') or '') >= today_iso
            and _is_mine(b)]
    mine.sort(key=lambda b: (b.get('date',''), b.get('start','')))
    # Cap at a reasonable number for display.
    return jsonify({'ok': True, 'bookings': mine[:20]})

@app.route('/book/create', methods=['POST'])
def book_create():
    bt = request.json.get('token', '')
    data = get_db()
    entry = _bt_get(data, bt)
    if not entry:
        return jsonify({'ok': False, 'error': 'Session expired'}), 401
    # Sessions are issued only to occupants now. The parent member account
    # (occupant.company) is stamped on the token; we look it up here so we
    # can credit hours, enforce limits, and build the confirmation SMS.
    parent_name = (entry.get('parentMember') or '').strip()
    member = next((m for m in data['members']
                   if m.get('name') == parent_name), None) if parent_name else None
    if not member:
        return jsonify({'ok': False, 'error': 'Member account not found'}), 400

    occupant_name  = entry.get('name', '')   # who actually booked

    date_str       = request.json.get('date', '')    # YYYY-MM-DD
    start_time     = request.json.get('start', '')   # HH:MM
    end_time       = request.json.get('end', '')     # HH:MM
    title          = request.json.get('title', 'Meeting')
    # Resource defaults to conference room when caller omits it (preserves
    # phase-1 UI behavior). Validated against the bookable list below.
    resource_id    = (request.json.get('resourceId') or CONFERENCE_ROOM_ID).strip()
    accept_overage = bool(request.json.get('acceptOverage', False))

    try:
        dt = datetime.strptime(date_str, '%Y-%m-%d')
    except ValueError:
        return jsonify({'ok': False, 'error': 'Invalid date'}), 400

    # Validate resource exists and is currently bookable.
    bookable = get_bookable_resources(data)
    chosen   = next((r for r in bookable if r['id'] == resource_id), None)
    if not chosen:
        return jsonify({'ok': False, 'error': 'That space is not available for booking.'}), 400

    # Check for conflicts — only against bookings on the SAME resource.
    for b in data.get('bookings', []):
        if (b.get('date') == date_str
                and b.get('status') != 'cancelled'
                and b.get('resourceId') == resource_id
                and not (end_time <= b.get('start','') or start_time >= b.get('end',''))):
            return jsonify({'ok': False, 'error': 'That time slot is already booked.'})

    # Overage gate — month-scoped accounting. Conference room + office hours
    # share one bucket. If this booking pushes the member over their monthly
    # included hours and the caller hasn't accepted overage, return an
    # overage payload so the UI can show the warning modal.
    booking_hours = _booking_duration_hours({'start': start_time, 'end': end_time})
    hours_used    = get_member_hours_used(data, member['name'], dt.year, dt.month)
    hours_inc     = hours_included(data, member['name'])
    bs            = data.get('bookingSettings', {})
    overage_rate  = float(bs.get('overageRatePerHour', 25))
    hours_after   = hours_used + booking_hours
    hours_over    = max(0.0, hours_after - hours_inc)
    overage_charge = round(hours_over * overage_rate, 2)

    if hours_over > 0 and not accept_overage:
        return jsonify({
            'ok':                    False,
            'overage':               True,
            'hoursThisBooking':      round(booking_hours, 2),
            'hoursUsed':             round(hours_used, 2),
            'hoursIncluded':         hours_inc,
            'hoursOver':             round(hours_over, 2),
            'overageRate':           overage_rate,
            'overageCharge':         overage_charge,
            'overageWarningMessage': bs.get('overageWarningMessage', ''),
        })

    booking_id = '_' + secrets.token_hex(4)
    booking = {
        'id':           booking_id,
        # Booker (occupant) is recorded under memberName/memberEmail so the
        # member calendar's "My Upcoming Bookings" filter still works for them.
        'memberName':   occupant_name,
        'memberEmail':  entry.get('email', ''),
        # parentMember = the member account this booking's hours roll up to.
        'parentMember': member['name'],
        'resourceType': chosen['type'],
        'resourceId':   chosen['id'],
        'date':         date_str,
        'year':         dt.year,
        'month':        dt.month,
        'start':        start_time,
        'end':          end_time,
        'title':        title,
        'status':       'confirmed',
        'createdAt':    datetime.now().isoformat(),
    }
    # Stamp overage detail when this booking caused (any part of) the overage,
    # so admin can see what was charged.
    if hours_over > 0:
        booking['overageHours']  = round(hours_over, 2)
        booking['overageRate']   = overage_rate
        booking['overageCharge'] = overage_charge
    data.setdefault('bookings', []).append(booking)
    save_data(data)

    res_label = chosen['label']

    # Confirmation SMS goes to the occupant who actually made the booking,
    # not the parent member. _member_phone falls back across both, but with
    # an occupant email match first this resolves to the occupant's phone.
    sms_phone = _member_phone(data, entry.get('email',''), occupant_name)
    sms_ctx   = _booking_sms_ctx(data, booking, override_label=res_label)
    if sms_phone:
        send_sms(sms_phone, render_sms_template(
            bs.get('smsConfirmationTemplate', ''), sms_ctx))

    # Booking confirmation email to the occupant
    occupant_email = entry.get('email', '')
    if occupant_email:
        try:
            booking_date_fmt = datetime.strptime(date_str, '%Y-%m-%d').strftime('%A, %B %-d, %Y')
        except Exception:
            booking_date_fmt = date_str
        confirm_body = (
            f'<p>Hi {occupant_name},</p>'
            f'<p>Your booking at Qbix Centre is confirmed. Here are the details:</p>'
            f'<table style="border-collapse:collapse;width:100%;max-width:480px;">'
            f'<tr><td style="padding:8px;border:1px solid #e2e8f0;font-weight:bold;width:120px;">Space</td>'
            f'<td style="padding:8px;border:1px solid #e2e8f0;">{res_label}</td></tr>'
            f'<tr><td style="padding:8px;border:1px solid #e2e8f0;font-weight:bold;">Date</td>'
            f'<td style="padding:8px;border:1px solid #e2e8f0;">{booking_date_fmt}</td></tr>'
            f'<tr><td style="padding:8px;border:1px solid #e2e8f0;font-weight:bold;">Time</td>'
            f'<td style="padding:8px;border:1px solid #e2e8f0;">{start_time} – {end_time}</td></tr>'
            f'</table>'
            f'<p>Need to make a change? Visit '
            f'<a href="{APP_URL}/book">your bookings page</a> to edit or cancel.</p>'
            f'<p>See you then!</p>'
            f'<p>— The Qbix Centre Team</p>'
        )
        send_email_async(occupant_email, occupant_name,
                         f'Booking confirmed — {res_label} on {booking_date_fmt}',
                         confirm_body)

    # Schedule reminder (24h before) in background thread
    def send_reminder():
        try:
            booking_dt = datetime.strptime(f'{date_str} {start_time}', '%Y-%m-%d %H:%M')
            reminder_dt = booking_dt - timedelta(hours=24)
            wait = (reminder_dt - datetime.now()).total_seconds()
            if wait > 0:
                time.sleep(wait)
            if sms_phone:
                # Re-read settings at fire time so a template edit between book
                # time and reminder time takes effect.
                latest    = get_db()
                latest_bs = latest.get('bookingSettings', {})
                send_sms(sms_phone, render_sms_template(
                    latest_bs.get('smsReminderTemplate', ''), sms_ctx))
        except Exception as e:
            print(f'Reminder error: {e}')

    threading.Thread(target=send_reminder, daemon=True).start()

    return jsonify({'ok': True, 'booking': booking})

@app.route('/book/cancel', methods=['POST'])
def book_cancel():
    bt = request.json.get('token', '')
    data = get_db()
    entry = _bt_get(data, bt)
    if not entry:
        return jsonify({'ok': False}), 401

    booking_id = request.json.get('bookingId', '')
    booking = next((b for b in data.get('bookings', [])
                    if b['id'] == booking_id
                    and b['memberEmail'].lower() == entry['email'].lower()), None)
    if not booking:
        return jsonify({'ok': False, 'error': 'Booking not found'}), 404

    booking['status'] = 'cancelled'
    save_data(data)
    return jsonify({'ok': True})

@app.route('/book/edit', methods=['POST'])
def book_edit():
    """Member-initiated edit of a future booking. Same conflict + overage gate
    as /book/create, but excludes the booking being edited from the checks."""
    bt = request.json.get('token', '')
    data = get_db()
    entry = _bt_get(data, bt)
    if not entry:
        return jsonify({'ok': False, 'error': 'Session expired'}), 401

    booking_id = request.json.get('bookingId', '')
    booking = next((b for b in data.get('bookings', [])
                    if b['id'] == booking_id
                    and b.get('memberEmail','').lower() == entry['email'].lower()
                    and b.get('status') != 'cancelled'), None)
    if not booking:
        return jsonify({'ok': False, 'error': 'Booking not found'}), 404

    # Only future bookings can be edited.
    try:
        existing_dt = datetime.strptime(f"{booking['date']} {booking['start']}", '%Y-%m-%d %H:%M')
        if existing_dt < datetime.now():
            return jsonify({'ok': False, 'error': 'Cannot edit past bookings'}), 400
    except (ValueError, KeyError):
        pass

    new_date  = request.json.get('date',  booking['date'])
    new_start = request.json.get('start', booking['start'])
    new_end   = request.json.get('end',   booking['end'])
    new_title = request.json.get('title', booking.get('title', 'Meeting'))
    new_res   = (request.json.get('resourceId') or booking.get('resourceId') or CONFERENCE_ROOM_ID).strip()
    accept_overage = bool(request.json.get('acceptOverage', False))

    return _apply_booking_edit(data, booking, new_date, new_start, new_end,
                               new_title, new_res, accept_overage,
                               sms_kind='member-edit')

def _apply_booking_edit(data, booking, new_date, new_start, new_end, new_title,
                        new_res, accept_overage, sms_kind):
    """Shared edit logic for both /book/edit (member) and /admin/api/booking-edit
    (admin). Returns a Flask response. Also called by admin-edit so behavior is
    identical except for sms_kind which controls the message template."""
    try:
        dt = datetime.strptime(new_date, '%Y-%m-%d')
    except ValueError:
        return jsonify({'ok': False, 'error': 'Invalid date'}), 400

    # Validate resource exists and is currently bookable.
    bookable = get_bookable_resources(data)
    chosen   = next((r for r in bookable if r['id'] == new_res), None)
    if not chosen:
        return jsonify({'ok': False, 'error': 'That space is not available for booking.'}), 400

    # Conflict check, excluding the booking being edited.
    for b in data.get('bookings', []):
        if (b['id'] != booking['id']
                and b.get('date') == new_date
                and b.get('status') != 'cancelled'
                and b.get('resourceId') == new_res
                and not (new_end <= b.get('start','') or new_start >= b.get('end',''))):
            return jsonify({'ok': False, 'error': 'That time slot is already booked.'})

    # Overage check — exclude this booking from "hours used" since we're replacing it.
    # Hours roll up to the parent member account; occupants without parentMember
    # (legacy bookings) fall back to their own memberName so totals stay correct.
    billed_to     = _booking_billed_to(booking)
    booking_hours = _booking_duration_hours({'start': new_start, 'end': new_end})
    other_used = sum(
        _booking_duration_hours(b) for b in data.get('bookings', [])
        if _booking_billed_to(b) == billed_to
        and b.get('year')   == dt.year
        and b.get('month')  == dt.month
        and b.get('status') != 'cancelled'
        and b['id'] != booking['id']
    )
    hours_inc      = hours_included(data, billed_to)
    bs             = data.get('bookingSettings', {})
    overage_rate   = float(bs.get('overageRatePerHour', 25))
    hours_after    = other_used + booking_hours
    hours_over     = max(0.0, hours_after - hours_inc)
    overage_charge = round(hours_over * overage_rate, 2)

    if hours_over > 0 and not accept_overage:
        return jsonify({
            'ok':                    False,
            'overage':               True,
            'hoursThisBooking':      round(booking_hours, 2),
            'hoursUsed':             round(other_used, 2),
            'hoursIncluded':         hours_inc,
            'hoursOver':             round(hours_over, 2),
            'overageRate':           overage_rate,
            'overageCharge':         overage_charge,
            'overageWarningMessage': bs.get('overageWarningMessage', ''),
        })

    # Apply the edit.
    booking['resourceType'] = chosen['type']
    booking['resourceId']   = chosen['id']
    booking['date']         = new_date
    booking['year']         = dt.year
    booking['month']        = dt.month
    booking['start']        = new_start
    booking['end']          = new_end
    booking['title']        = new_title
    booking['updatedAt']    = datetime.now().isoformat()
    if hours_over > 0:
        booking['overageHours']  = round(hours_over, 2)
        booking['overageRate']   = overage_rate
        booking['overageCharge'] = overage_charge
    else:
        booking.pop('overageHours',  None)
        booking.pop('overageRate',   None)
        booking.pop('overageCharge', None)
    save_data(data)

    # Send "your booking has been updated" SMS to the member, using the
    # admin-editable edit template against the *new* values (not stale).
    phone = _member_phone(data, booking.get('memberEmail',''), booking.get('memberName',''))
    if phone:
        ctx = _booking_sms_ctx(data, booking,
                               override_label=chosen['label'],
                               override_date=new_date,
                               override_start=new_start,
                               override_end=new_end)
        send_sms(phone, render_sms_template(
            bs.get('smsEditTemplate', ''), ctx))
    return jsonify({'ok': True, 'booking': booking})

def render_sms_template(tmpl, ctx):
    """Substitute {var} placeholders in an admin-editable SMS template. Falls
    back to the literal template string if a variable is missing so a typo'd
    template still sends *something* rather than nothing."""
    if not tmpl:
        return ''
    try:
        return tmpl.format(**ctx)
    except (KeyError, IndexError, ValueError):
        return tmpl

def _booking_sms_ctx(data, booking, override_label=None, override_date=None,
                     override_start=None, override_end=None):
    """Build the substitution dict for a booking SMS. Accepts overrides so the
    edit-confirmation can use the *new* values rather than the stale stamped
    ones on the booking row."""
    label = override_label or resource_label(data, booking.get('resourceId', CONFERENCE_ROOM_ID))
    return {
        'space':  label,
        'date':   override_date  or booking.get('date',  ''),
        'start':  override_start or booking.get('start', ''),
        'end':    override_end   or booking.get('end',   ''),
        'member': booking.get('memberName', ''),
    }

def _normalize_phone(p):
    """Reduce any phone string (with dashes, parens, +1 country code, etc.)
    down to a 10-digit string for comparison. Returns '' if fewer than 10
    digits are present."""
    digits = ''.join(filter(str.isdigit, str(p or '')))
    if len(digits) >= 11 and digits.startswith('1'):
        digits = digits[1:]
    return digits if len(digits) == 10 else ''

def _member_by_phone(data, phone):
    """Look up an active OCCUPANT by phone number. Members (companies) are
    intentionally NOT matched here — bookings always flow through occupants
    so that monthly hour limits stay attached to the parent member account.
    Returns the occupant record dict augmented with:
      _phone_member_name   — occupant's own name (booked under)
      _phone_member_email  — occupant's email
      _phone_parent_member — the member account name to credit hours against
    None if no match."""
    digits = _normalize_phone(phone)
    if not digits:
        return None
    for o in data.get('occupants', []):
        if o.get('status') == 'Active' and _normalize_phone(o.get('phone','')) == digits:
            rec = dict(o)
            rec['_phone_member_name']   = o.get('name','')
            rec['_phone_member_email']  = o.get('email','')
            rec['_phone_parent_member'] = o.get('company','')
            return rec
    return None

def _user_by_phone(data, phone):
    """Look up an Active admin user by phone number. Returns the user dict
    (or None). Used by /admin/login to authenticate by phone + SMS 2FA. Any
    Active user's phone is a valid login — that's how the backup-phone setup
    works (Rocky adds a second user record with his Google Voice number, etc.)."""
    digits = _normalize_phone(phone)
    if not digits:
        return None
    for u in data.get('users', []):
        if u.get('status') == 'Active' and _normalize_phone(u.get('phone', '')) == digits:
            return u
    return None

def _member_phone(data, email, name):
    """Find the SMS-deliverable phone for a member or occupant. Email is checked
    first, then a name match. Returns '' if nothing usable is on file."""
    email = (email or '').lower()
    if email:
        m = next((m for m in data.get('members', [])
                  if m.get('email','').lower() == email), None)
        if m and m.get('phone'):
            return m['phone']
        o = next((o for o in data.get('occupants', [])
                  if o.get('email','').lower() == email), None)
        if o and o.get('phone'):
            return o['phone']
    if name:
        m = next((m for m in data.get('members', []) if m.get('name') == name), None)
        if m and m.get('phone'):
            return m['phone']
        o = next((o for o in data.get('occupants', []) if o.get('name') == name), None)
        if o and o.get('phone'):
            return o['phone']
    return ''


# ══════════════════════════════════════════════════════════════════════════════
# ADMIN LOGIN (2-factor)
# ══════════════════════════════════════════════════════════════════════════════

@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    """Phone-based admin login. Any Active record in DB.users can log in:
    enter phone → we send a 6-digit SMS code → /admin/2fa verifies it.
    Backup phone = just add a second user with that phone in the Admin tab."""
    if session.get('admin_authenticated'):
        return redirect(url_for('admin_dashboard'))

    if request.method == 'POST':
        raw_phone = request.form.get('phone', '')
        phone     = _normalize_phone(raw_phone)
        if not phone:
            flash('Please enter a valid 10-digit phone number.', 'error')
            return render_template('admin/login.html')

        if _code_send_blocked('admin', phone):
            flash('Too many code requests. Please wait a few minutes and try again.', 'error')
            return render_template('admin/login.html')

        data = get_db()
        user = _user_by_phone(data, phone)
        if not user:
            # Respond exactly as for a real admin (go to the code page), so
            # the login page can't be used to find out which phones are
            # admins. No code is sent and no code will ever be accepted.
            print(f'[AUTH] admin login attempt for non-admin phone=..{phone[-4:]} '
                  f'ip={_client_ip()}', flush=True)
            session['admin_2fa_sid']   = 'decoy-' + secrets.token_urlsafe(16)
            session['admin_2fa_tail']  = phone[-4:]
            session['admin_2fa_decoy'] = True
            return redirect(url_for('admin_2fa'))

        # Send a 6-digit SMS code, stash a server-side pending entry, and
        # remember the sid + display tail in the Flask session so /admin/2fa
        # can pick up where we left off.
        code = generate_code()
        sid  = secrets.token_urlsafe(16)
        _p2fa_set(data, sid, {
            'code':    code,
            'expires': datetime.now() + timedelta(minutes=10),
            'purpose': 'admin',
            'phone':   phone,
            'userId':  user.get('id', ''),
            'name':    user.get('name', ''),
        })
        save_data(data)
        session['admin_2fa_sid']  = sid
        session['admin_2fa_tail'] = phone[-4:]    # for "code sent to ###-####" UX
        session.pop('admin_2fa_decoy', None)

        send_sms(phone, f'Qbix Centre admin login code: {code}. Expires in 10 minutes.')
        print(f'[AUTH] admin code sent user={user.get("name","")!r} phone=..{phone[-4:]} '
              f'ip={_client_ip()}', flush=True)
        return redirect(url_for('admin_2fa'))

    return render_template('admin/login.html')

@app.route('/admin/2fa', methods=['GET', 'POST'])
def admin_2fa():
    sid   = session.get('admin_2fa_sid')
    tail  = session.get('admin_2fa_tail', '')
    decoy = bool(session.get('admin_2fa_decoy'))
    if not sid:
        return redirect(url_for('admin_login'))

    if decoy:
        # Non-admin phone: show the same page and the same errors as a real
        # attempt, but never accept a code.
        if request.method == 'POST':
            n = _record_wrong_code('admin-decoy', sid, '')
            if n >= MAX_WRONG_CODES:
                session.pop('admin_2fa_sid', None); session.pop('admin_2fa_decoy', None)
                flash('Too many incorrect codes. Please log in again to get a new code.', 'error')
                return redirect(url_for('admin_login'))
            flash('Incorrect code. Please try again.', 'error')
        return render_template('admin/2fa.html', phone_tail=tail)

    data = get_db()
    if not _p2fa_get(data, sid):
        return redirect(url_for('admin_login'))

    if request.method == 'POST':
        code  = request.form.get('code', '').strip()
        entry = _p2fa_get(data, sid)   # already filters expired

        if not entry or entry.get('purpose') != 'admin':
            flash('Code expired. Please log in again.', 'error')
            return redirect(url_for('admin_login'))

        if _too_many_wrong_codes(sid):
            session.pop('admin_2fa_sid', None)
            flash('Too many incorrect codes. Please log in again to get a new code.', 'error')
            return redirect(url_for('admin_login'))

        if not secrets.compare_digest(str(entry['code']), code):
            n = _record_wrong_code('admin', sid, entry.get('phone'))
            if n >= MAX_WRONG_CODES:
                # Kill this code outright; a new one must be requested
                # (and code requests are rate limited).
                _p2fa_del(data, sid); save_data(data)
                session.pop('admin_2fa_sid', None)
                flash('Too many incorrect codes. Please log in again to get a new code.', 'error')
                return redirect(url_for('admin_login'))
            flash('Incorrect code. Please try again.', 'error')
            return render_template('admin/2fa.html', phone_tail=tail)

        print(f'[AUTH] admin LOGIN OK user={entry.get("name","")!r} '
              f'phone=..{(entry.get("phone") or "")[-4:]} ip={_client_ip()}', flush=True)

        # Success — fully authenticated. Stash who logged in for audit/UX.
        _p2fa_del(data, sid); save_data(data)
        session.pop('admin_2fa_sid',  None)
        session.pop('admin_2fa_tail', None)
        session['admin_authenticated'] = True
        session['admin_login_time']    = datetime.now().isoformat()
        session['admin_user_id']       = entry.get('userId', '')
        session['admin_user_name']     = entry.get('name', '')
        session.permanent = True

        return redirect(url_for('admin_dashboard'))

    return render_template('admin/2fa.html', phone_tail=tail)

@app.route('/admin/logout')
def admin_logout():
    session.clear()
    return redirect(url_for('home'))


# ══════════════════════════════════════════════════════════════════════════════
# ADMIN — MANAGEMENT APP
# ══════════════════════════════════════════════════════════════════════════════

@app.route('/admin')
@login_required
def admin_dashboard():
    data = get_db()
    active  = [m for m in data['members'] if m['status'] == 'Active']
    pending = [m for m in data['members'] if m['status'] == 'Pending']
    occ     = len([o for o in data['offices'] if o['status'] == 'Occupied'])
    vac     = len([o for o in data['offices'] if o['status'] == 'Vacant'])
    gross   = sum((m.get('dues') or 0) for m in active)
    net_rev = sum(net_dues(m) for m in active)
    dep     = sum((m.get('deposit') or 0) for m in active)
    endings = sorted([m for m in data['members'] if m.get('end')],
                     key=lambda m: m['end'])[:5]
    vacant  = [o for o in data['offices'] if o['status'] == 'Vacant']

    # Upcoming bookings (next 7 days)
    today = datetime.now().date()
    upcoming = sorted(
        [b for b in data.get('bookings', [])
         if b.get('status') == 'confirmed'
         and datetime.strptime(b['date'], '%Y-%m-%d').date() >= today],
        key=lambda b: (b['date'], b['start'])
    )[:10]

    return render_template('admin/dashboard.html',
        active=active, pending=pending,
        occ=occ, vac=vac, gross=gross, net_rev=net_rev, dep=dep,
        endings=endings, vacant=vacant, upcoming_bookings=upcoming,
        total=len(data['offices']),
        data=data)

# ── Data API (used by admin JS frontend) ─────────────────────────────────────

@app.route('/admin/api/data')
@login_required
def api_data():
    return jsonify(get_db())

@app.route('/admin/api/save', methods=['POST'])
@login_required
def api_save():
    try:
        data = request.json
        save_data(data)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500

# ── Financial statements (admin only) ────────────────────────────────────────
# Statement data lives in its own table, never in the repo and never in the
# main qbix_store blob (so it is not sent with /admin/api/data or backups).
# The admin page uploads a JSON snapshot exported from QuickBooks.

def _init_financials_table():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS qbix_financials (
                    company VARCHAR(120) PRIMARY KEY,
                    data JSONB NOT NULL,
                    updated_at TIMESTAMP DEFAULT NOW()
                )
            """)
        conn.commit()

def _valid_financials(d):
    if not isinstance(d, dict) or not isinstance(d.get('company'), str):
        return 'Missing company name'
    bs = d.get('balanceSheet')
    if not isinstance(bs, dict) or not isinstance(bs.get('periods'), list) or not isinstance(bs.get('tree'), list):
        return 'Missing balanceSheet.periods / balanceSheet.tree'
    if not isinstance(d.get('incomeStatements'), list) or not d['incomeStatements']:
        return 'Missing incomeStatements'
    return None

@app.route('/admin/financial-statements')
@login_required
def admin_financial_statements():
    return render_template('admin/financial_statements.html')

@app.route('/admin/api/financials', methods=['GET'])
@login_required
def api_financials_get():
    try:
        _init_financials_table()
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT company, data, updated_at FROM qbix_financials ORDER BY company")
                rows = cur.fetchall()
        return jsonify({'ok': True, 'qbo': _qbo_status(), 'companies': [
            {'company': r[0], 'data': r[1], 'uploadedAt': r[2].isoformat() if r[2] else None}
            for r in rows]})
    except Exception as e:
        print(f"[FIN ERROR] get: {e}")
        return jsonify({'ok': False, 'error': 'Could not load financial statements'}), 500

@app.route('/admin/api/financials', methods=['POST'])
@login_required
def api_financials_save():
    try:
        d = request.get_json(silent=True)
        err = _valid_financials(d)
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        _fin_save(d)
        return jsonify({'ok': True, 'company': d['company']})
    except Exception as e:
        print(f"[FIN ERROR] save: {e}")
        return jsonify({'ok': False, 'error': 'Could not save financial statements'}), 500

def _fin_save(d):
    _init_financials_table()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO qbix_financials (company, data, updated_at) VALUES (%s, %s, NOW())
                ON CONFLICT (company) DO UPDATE SET data = EXCLUDED.data, updated_at = NOW()
            """, (d['company'][:120], json.dumps(d)))
        conn.commit()

def _qbo_status():
    st = {'configured': qbo_sync.configured(), 'connected': False}
    if not st['configured']:
        return st
    try:
        qbo_sync.init_tables(get_conn)
        c = qbo_sync.get_connection(get_conn)
        if c:
            st.update(connected=True, company=c['company_name'], realmId=c['realm_id'],
                      refreshExpires=c['refresh_expires_at'].isoformat() if c['refresh_expires_at'] else None)
    except Exception as e:
        print(f"[QBO] status: {e}")
    return st

@app.route('/admin/qbo/connect')
@login_required
def admin_qbo_connect():
    if not qbo_sync.configured():
        return redirect('/admin?page=financials&qbo=not_configured')
    state = secrets.token_urlsafe(24)
    session['qbo_oauth_state'] = state
    return redirect(qbo_sync.auth_url(state))

@app.route('/admin/qbo/callback')
@login_required
def admin_qbo_callback():
    state = session.pop('qbo_oauth_state', None)
    if not state or request.args.get('state') != state:
        return redirect('/admin?page=financials&qbo=bad_state')
    if request.args.get('error'):
        return redirect('/admin?page=financials&qbo=denied')
    code, realm = request.args.get('code'), request.args.get('realmId')
    if not code or not realm:
        return redirect('/admin?page=financials&qbo=missing_code')
    try:
        qbo_sync.init_tables(get_conn)
        qbo_sync.exchange_code(get_conn, code, realm)
        _fin_save(qbo_sync.sync_statements(get_conn))
    except Exception as e:
        print(f"[QBO] callback: {e}")
        return redirect('/admin?page=financials&qbo=error')
    return redirect('/admin?page=financials&qbo=connected')

@app.route('/admin/api/qbo/disconnect', methods=['POST'])
@login_required
def api_qbo_disconnect():
    try:
        qbo_sync.init_tables(get_conn)
        qbo_sync.revoke(get_conn)
        return jsonify({'ok': True})
    except Exception as e:
        print(f"[QBO] disconnect: {e}")
        return jsonify({'ok': False, 'error': 'Could not disconnect QuickBooks'}), 500

@app.route('/admin/api/financials/sync', methods=['POST'])
@login_required
def api_financials_sync():
    try:
        qbo_sync.init_tables(get_conn)
        d = qbo_sync.sync_statements(get_conn)
        _fin_save(d)
        return jsonify({'ok': True, 'company': d['company'], 'syncedAt': d['syncedAt']})
    except qbo_sync.QBOError as e:
        print(f"[QBO] sync: {e}")
        return jsonify({'ok': False, 'error': str(e)[:300]}), 502
    except Exception as e:
        print(f"[QBO] sync error: {e}")
        return jsonify({'ok': False, 'error': 'Sync failed; see server logs'}), 500

@app.route('/admin/api/financials/transactions')
@login_required
def api_financials_transactions():
    acct = request.args.get('account_id', '')
    start, end = request.args.get('start', ''), request.args.get('end', '')
    if not (acct.isdigit() and re.match(r'^\d{4}-\d{2}-\d{2}$', start) and re.match(r'^\d{4}-\d{2}-\d{2}$', end)):
        return jsonify({'ok': False, 'error': 'Bad account or dates'}), 400
    try:
        return jsonify({'ok': True, **qbo_sync.account_transactions(get_conn, acct, start, end)})
    except qbo_sync.QBOError as e:
        return jsonify({'ok': False, 'error': str(e)[:300]}), 502
    except Exception as e:
        print(f"[QBO] transactions: {e}")
        return jsonify({'ok': False, 'error': 'Could not load transactions'}), 500

@app.route('/admin/api/financials/attachments', methods=['POST'])
@login_required
def api_financials_attachments():
    refs = (request.get_json(silent=True) or {}).get('rows') or []
    if not isinstance(refs, list):
        return jsonify({'ok': False, 'error': 'Bad request'}), 400
    refs = [r if isinstance(r, dict) else {} for r in refs[:300]]
    try:
        return jsonify({'ok': True, 'attachments': qbo_sync.transaction_attachments(get_conn, refs)})
    except qbo_sync.QBOError as e:
        return jsonify({'ok': False, 'error': str(e)[:300]}), 502
    except Exception as e:
        print(f"[QBO] attachments: {e}")
        return jsonify({'ok': False, 'error': 'Could not load attachments'}), 500

@app.route('/admin/api/financials/attachment/<att_id>')
@login_required
def api_financials_attachment(att_id):
    if not att_id.isdigit():
        return 'Bad attachment id', 400
    try:
        return redirect(qbo_sync.attachment_download_url(get_conn, att_id))
    except qbo_sync.QBOError as e:
        return str(e)[:300], 502
    except Exception as e:
        print(f"[QBO] attachment download: {e}")
        return 'Could not open attachment', 500

@app.route('/admin/api/backup')
@login_required
def api_backup():
    try:
        data = get_db()
        today = datetime.now().strftime('%Y-%m-%d')
        data['lastBackup'] = today
        save_data(data)
        # Return the data as a downloadable JSON file
        import io
        buf = io.BytesIO(json.dumps(data, indent=2, ensure_ascii=False).encode('utf-8'))
        buf.seek(0)
        return send_file(buf, as_attachment=True,
                        download_name=f'qbix-backup-{today}.json',
                        mimetype='application/json')
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500

@app.route('/admin/api/indexnow-ping', methods=['POST'])
@login_required
def indexnow_ping_all():
    """Ping Bing IndexNow with all public URLs."""
    data = get_db()
    urls = [
        f'{APP_URL}/',
        f'{APP_URL}/memberships',
        f'{APP_URL}/news',
        f'{APP_URL}/contact',
        f'{APP_URL}/book',
    ]
    for o in data.get('offices', []):
        if o.get('status') == 'Vacant':
            urls.append(f'{APP_URL}/offices/{o["id"]}')
    for p in data.get('newsletter', []):
        if not p.get('draft') and p.get('id'):
            urls.append(f'{APP_URL}/news/{p["id"]}')
    ping_indexnow(urls)
    return jsonify({'ok': True, 'pinged': len(urls), 'urls': urls})

@app.route('/admin/api/import-data', methods=['POST'])
@login_required
def import_data():
    """Import JSON data into PostgreSQL — use once to migrate existing data."""
    try:
        data = request.json
        if not data or 'offices' not in data:
            return jsonify({'ok': False, 'error': 'Invalid data format'}), 400
        save_data(data)
        return jsonify({'ok': True, 'message': 'Data imported successfully'})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500

@app.route('/admin/api/marketing-settings', methods=['GET'])
@login_required
def get_marketing_settings():
    data = get_db()
    return jsonify({'ok': True, 'settings': data.get('marketingSettings', {})})

@app.route('/admin/api/marketing-settings', methods=['POST'])
@login_required
def save_marketing_settings():
    data = get_db()
    incoming = request.json or {}
    ms = data.setdefault('marketingSettings', {})
    # Merge top-level keys
    for k, v in incoming.items():
        ms[k] = v
    save_data(data)
    return jsonify({'ok': True})


@app.route('/admin/api/import-photos', methods=['POST'])
@login_required
def import_photos():
    """Import photos from WordPress export into posts and offices."""
    try:
        payload = request.json
        post_updates   = payload.get('post_updates', {})
        office_updates = payload.get('office_updates', {})

        data = get_db()

        post_count = 0
        for title, updates in post_updates.items():
            post = next((p for p in data.get('newsletter', []) if p.get('subject') == title), None)
            if post:
                if 'heroPhoto' in updates:
                    post['heroPhoto'] = updates['heroPhoto']
                if 'galleryPhotos' in updates:
                    post['galleryPhotos'] = updates['galleryPhotos']
                post_count += 1

        office_count = 0
        for num, updates in office_updates.items():
            office = next((o for o in data.get('offices', []) if o.get('num') == num), None)
            if office:
                if 'photos' in updates:
                    office['photos'] = updates['photos']
                if 'heroPhoto' in updates:
                    office['heroPhoto'] = updates['heroPhoto']
                office_count += 1

        save_data(data)
        return jsonify({'ok': True, 'posts': post_count, 'offices': office_count})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500

@app.route('/admin/api/test-sms')
@login_required
def test_sms():
    """Send a test SMS to verify Twilio configuration."""
    cfg = {
        'method':               'Twilio SMS',
        'TWILIO_ACCOUNT_SID':   TWILIO_ACCOUNT_SID[:8]+'...' if TWILIO_ACCOUNT_SID else '(not set)',
        'TWILIO_PHONE_NUMBER':  TWILIO_PHONE_NUMBER or '(not set)',
        'ADMIN_PHONE':          ADMIN_PHONE or '(not set)',
    }
    ok = send_sms(ADMIN_PHONE, 'Qbix Centre test SMS — Twilio is working!')
    return jsonify({
        'ok': ok,
        'config': cfg,
        'message': f'Test SMS sent to {ADMIN_PHONE}! Check your phone.' if ok else 'FAILED: Check Railway Twilio variables.'
    })



@app.route('/admin/api/notify-send', methods=['POST'])
@login_required
def notify_send():
    """Send a composed message from the Notify tab to selected recipients via email."""
    try:
        return _notify_send_inner()
    except Exception as exc:
        app.logger.error('notify_send unhandled error: %s', exc)
        return jsonify({'ok': False, 'error': str(exc)}), 500

def _notify_send_inner():
    payload    = request.get_json(force=True) or {}
    recipients = payload.get('recipients', [])   # [{email, name}, ...]
    subject    = (payload.get('subject') or 'Message from Qbix Centre').strip()
    body_text  = (payload.get('body') or '').strip()
    attachment = payload.get('attachment')        # {name, data (base64), type} or None

    if not recipients:
        return jsonify({'ok': False, 'error': 'No recipients provided'}), 400
    if not body_text:
        return jsonify({'ok': False, 'error': 'Message body is empty'}), 400
    if not _graph_configured() and (not SMTP_EMAIL or not SMTP_PASSWORD):
        return jsonify({'ok': False, 'error': 'Email not configured — check Railway environment variables'}), 500

    # If the body already contains HTML tags (from Quill editor), use it directly;
    # otherwise convert plain-text to simple HTML.
    import re as _re
    if _re.search(r'<[a-zA-Z]', body_text):
        body_html = body_text
    else:
        body_html = '<p>' + body_text.replace('\r\n', '\n').replace('\r', '\n').replace('\n\n', '</p><p>').replace('\n', '<br>') + '</p>'

    sent = 0
    errors = []
    last_error = None
    for r in recipients:
        to_email = (r.get('email') or '').strip()
        to_name  = (r.get('name')  or '').strip()
        if not to_email:
            continue
        # Derive first/last name — use explicit fields if provided,
        # otherwise split from full name.
        name_parts  = to_name.strip().split()
        first_name  = r.get('firstName') or (name_parts[0] if name_parts else '')
        last_name   = r.get('lastName')  or (name_parts[-1] if len(name_parts) > 1 else '')
        # Apply merge fields per recipient
        merged_html = (body_html
            .replace('{first_name}', first_name)
            .replace('{last_name}',  last_name)
            .replace('{name}',       to_name)
            .replace('{company}',    r.get('company', ''))
            .replace('{office}',     r.get('office', ''))
            .replace('{dues}',       str(r.get('dues', ''))))
        ok, err = _send_notify_email(to_email, to_name, subject, merged_html, attachment)
        if ok:
            sent += 1
        else:
            errors.append(to_email)
            if err:
                last_error = err

    if sent == 0 and last_error:
        return jsonify({'ok': False, 'sent': 0, 'error': last_error, 'errors': errors})

    return jsonify({'ok': True, 'sent': sent, 'errors': errors})


@app.route('/admin/api/onboard-link', methods=['POST'])
@login_required
def generate_onboard_link():
    name  = request.json.get('name', '')
    email = request.json.get('email', '')
    token = secrets.token_urlsafe(16)
    data  = get_db()
    _ot_set(data, token, {
        'name':    name,
        'email':   email,
        'expires': datetime.now() + timedelta(days=7),
    })
    save_data(data)
    link = f'{APP_URL}/onboard/{token}'

    # Email the link to the prospect
    if email:
        send_email_async(
            email, name,
            'Welcome to Qbix Centre — Complete Your Application',
            f'<p>Hi {name},</p>'
            f'<p>Thank you for your interest in Qbix Centre! Please click the link below to complete your membership application:</p>'
            f'<p><a href="{link}" style="background:#2563eb;color:#fff;padding:12px 24px;border-radius:6px;text-decoration:none;display:inline-block;">Complete My Application</a></p>'
            f'<p>This link expires in 7 days.</p>'
            f'<p>If you have any questions, reply to this email or call (478) 216-2876.</p>'
            f'<p>We look forward to welcoming you!</p>'
            f'<p>— The Qbix Centre Team</p>',
        )

    return jsonify({'ok': True, 'link': link, 'token': token})

# ── Agreement status update ───────────────────────────────────────────────────

@app.route('/admin/api/update-agreement-status/<member_id>', methods=['POST'])
@login_required
def update_agreement_status(member_id):
    """Update a member's agreement status (Received, Sent, Pending, N/A)."""
    data = get_db()
    member = next((m for m in data['members'] if m['id'] == member_id), None)
    if not member:
        return jsonify({'ok': False, 'error': 'Member not found'}), 404
    payload = request.json or {}
    status = payload.get('agreementStatus', '')
    allowed = ['Pending', 'Sent', 'Received', 'N/A']
    if status not in allowed:
        return jsonify({'ok': False, 'error': f'Invalid status. Must be one of: {allowed}'}), 400
    member['agreementStatus'] = status
    save_data(data)
    return jsonify({'ok': True, 'agreementStatus': status})


# ── Editable documents (House Rules + Membership Agreement body) ─────────────
# Both are stored as HTML in the DB and edited in the admin Members tab via
# Quill. The agreement body uses {{placeholder}} tokens that are filled in by
# generate_agreement at render time. House rules render as-is on /guidelines.

@app.route('/admin/edit/house-rules')
@login_required
def edit_house_rules_page():
    """Standalone editor page for the public House Rules. Loads the current
    HTML from DB server-side (no client-side race) so the editor opens
    pre-populated regardless of how the page was reached."""
    data = get_db()
    initial = data.get('houseRulesHtml') or DEFAULT_HOUSE_RULES_HTML
    return render_template('admin/edit_document.html',
        title='House Rules',
        subtitle='Public document at qbixcentre.com/guidelines — saved edits go live immediately.',
        initial_html=initial,
        save_url='/admin/api/save-house-rules',
        reset_url='/admin/api/reset-house-rules',
        preview_url='/guidelines',
        preview_label='View public page',
        help_html=None,
    )


@app.route('/admin/edit/agreement')
@login_required
def edit_agreement_page():
    """Standalone editor page for the Membership Agreement body clauses
    (sections 1-8). Edits apply the next time you generate an agreement
    for any member."""
    data = get_db()
    initial = data.get('agreementBodyHtml') or DEFAULT_AGREEMENT_BODY_HTML
    help_html = (
        'These are the numbered clauses (1&ndash;8) that appear between the '
        'Member Summary table and the Signature Page on every generated '
        'agreement. Member-specific values are filled in automatically '
        'from these markers &mdash; <strong>leave them in place</strong>: '
        '<code>{{member_name}}</code> '
        '<code>{{office_str}}</code> '
        '<code>{{dues_str}}</code> '
        '<code>{{deposit_str}}</code> '
        '<code>{{term_start_str}}</code> '
        '<code>{{term_end_str}}</code> '
        '<code>{{conf_hours}}</code> '
        '<code>{{member_email}}</code> '
        '<code>{{member_phone}}</code> '
        '<code>{{today_str}}</code> '
        '<code>{{proration_clause}}</code> '
        '<code>{{setup_fee_clause}}</code>'
    )
    return render_template('admin/edit_document.html',
        title='Membership Agreement',
        subtitle='Body clauses (Sections 1-8). Applied next time you click Review &amp; Generate Agreement on a member.',
        initial_html=initial,
        save_url='/admin/api/save-agreement-body',
        reset_url='/admin/api/reset-agreement-body',
        preview_url=None,
        preview_label=None,
        help_html=help_html,
    )


@app.route('/admin/api/save-house-rules', methods=['POST'])
@login_required
def save_house_rules():
    data = get_db()
    html = (request.json or {}).get('html', '')
    if not isinstance(html, str):
        return jsonify({'ok': False, 'error': 'html must be a string'}), 400
    data['houseRulesHtml'] = html
    save_data(data)
    return jsonify({'ok': True})


@app.route('/admin/api/save-agreement-body', methods=['POST'])
@login_required
def save_agreement_body():
    data = get_db()
    html = (request.json or {}).get('html', '')
    if not isinstance(html, str):
        return jsonify({'ok': False, 'error': 'html must be a string'}), 400
    data['agreementBodyHtml'] = html
    save_data(data)
    return jsonify({'ok': True})


@app.route('/admin/api/reset-house-rules', methods=['POST'])
@login_required
def reset_house_rules():
    data = get_db()
    data['houseRulesHtml'] = DEFAULT_HOUSE_RULES_HTML
    save_data(data)
    return jsonify({'ok': True, 'html': DEFAULT_HOUSE_RULES_HTML})


@app.route('/admin/api/reset-agreement-body', methods=['POST'])
@login_required
def reset_agreement_body():
    data = get_db()
    data['agreementBodyHtml'] = DEFAULT_AGREEMENT_BODY_HTML
    save_data(data)
    return jsonify({'ok': True, 'html': DEFAULT_AGREEMENT_BODY_HTML})


@app.route('/guidelines')
def guidelines():
    """Public House Rules page. Renders DB.houseRulesHtml inside a printable
    site-styled wrapper so prospective members can read or print the rules."""
    track_pageview('/guidelines')
    data = get_db()
    rules_html = data.get('houseRulesHtml') or DEFAULT_HOUSE_RULES_HTML
    return render_template('public/guidelines.html',
                           rules_html=rules_html,
                           canonical_url=APP_URL + '/guidelines',
                           ga_id=GA_MEASUREMENT_ID)


# ── Agreement generator ───────────────────────────────────────────────────────

@app.route('/admin/api/generate-agreement/<member_id>')
@login_required
def generate_agreement(member_id):
    """Render membership agreement as styled HTML in a new browser tab."""
    waive_setup_fee = request.args.get('waive_setup_fee', 'false').lower() == 'true'
    waive_bg        = request.args.get('waive_bg',        'false').lower() == 'true'
    data   = get_db()
    member = next((m for m in data['members'] if m['id'] == member_id), None)
    if not member:
        abort(404)
    # Payment method picked on the review screen wins; it's saved on the member.
    pay = (request.args.get('payment') or member.get('paymentMethod') or 'bank').lower()
    member['paymentMethod'] = 'card' if pay == 'card' else 'bank'

    member_offices = [o for o in data['offices'] if o.get('member') == member['name']]
    html = _render_agreement_html(data, member, member_offices,
                                  waive_setup_fee, waive_bg)

    member['agreementSent'] = datetime.now().strftime('%Y-%m-%d')
    save_data(data)
    return html, 200, {'Content-Type': 'text/html; charset=utf-8'}


@app.route('/admin/api/generate-sample-agreement', methods=['POST'])
@login_required
def generate_sample_agreement():
    """Render a SAMPLE membership agreement for a prospect from values typed
    into the Members → Create Sample Agreement form. Uses the same agreement
    wording as the real generator, stamps SAMPLE — NOT FOR SIGNATURE across
    every page, and saves nothing (no member record, no office change)."""
    f    = request.form
    data = get_db()

    def _num(v):
        try:
            return float(str(v).replace('$', '').replace(',', '').strip() or 0)
        except ValueError:
            return 0.0

    # Offices picked on the form, each with the dues typed for it. Real
    # office records are copied (never modified) so size etc. carry over.
    by_id = {o.get('id'): o for o in data.get('offices', [])}
    sample_offices = []
    for oid, dues in zip(f.getlist('office_id'), f.getlist('office_dues')):
        src = by_id.get(oid)
        if not src:
            continue
        sample_offices.append({'num': src.get('num', ''), 'sqft': src.get('sqft'),
                               'listDues': _num(dues), 'discount': 0})

    sample_member = {
        'name':      (f.get('name')  or '').strip() or '_______________',
        'email':     (f.get('email') or '').strip(),
        'phone':     (f.get('phone') or '').strip(),
        'deposit':   int(round(_num(f.get('deposit')))),
        'proration': _num(f.get('proration')),
        'start':     (f.get('start') or '').strip(),
        'paymentMethod': 'card' if f.get('payment') == 'card' else 'bank',
    }
    waive_setup_fee = f.get('waive_setup_fee') == 'true'
    waive_bg        = f.get('waive_bg')        == 'true'
    html = _render_agreement_html(data, sample_member, sample_offices,
                                  waive_setup_fee, waive_bg, sample=True)
    return html, 200, {'Content-Type': 'text/html; charset=utf-8'}


def _render_agreement_html(data, member, member_offices, waive_setup_fee,
                           waive_bg, sample=False):
    """Build the agreement page. Shared by the real generator (values from
    a member record) and the sample generator (values from the form). Reads
    only from `member` and `member_offices`; never writes to the DB. With
    sample=True, adds a SAMPLE watermark on every page."""
    offices        = [o['num'] for o in member_offices]
    office_str     = ', '.join(f'Office {n}' for n in offices) if offices else 'TBD'

    gross_amt     = sum(float(o.get('listDues') or 0) for o in member_offices)
    disc_amt      = sum(float(o.get('discount') or 0) for o in member_offices)
    net_amt       = max(0, gross_amt - disc_amt)
    deposit_amt   = member.get('deposit', 0) or 0
    dues_str      = f'${net_amt:,.0f}/month'
    deposit_str   = f'${deposit_amt:,}'
    proration_amt = float(member.get('proration') or 0)

    from calendar import monthrange
    raw_start = member.get('start', '')
    today_str = datetime.now().strftime('%B %d, %Y')
    pro_str   = ''
    if raw_start:
        try:
            sd = datetime.strptime(raw_start, '%Y-%m-%d')
            if sd.day == 1:
                term_start = sd
            else:
                last_day_of_start = monthrange(sd.year, sd.month)[1]
                pro_end  = sd.replace(day=last_day_of_start)
                pro_str  = sd.strftime('%B %d') + ' \u2013 ' + pro_end.strftime('%B %d, %Y')
                term_start = sd.replace(month=sd.month+1, day=1) if sd.month < 12 else sd.replace(year=sd.year+1, month=1, day=1)
            end_month = term_start.month + 5
            end_year  = term_start.year + (end_month - 1) // 12
            end_month = ((end_month - 1) % 12) + 1
            last_day  = monthrange(end_year, end_month)[1]
            term_end  = datetime(end_year, end_month, last_day)
            term_start_str = term_start.strftime('%B %d, %Y')
            term_end_str   = term_end.strftime('%B %d, %Y')
            start_str      = sd.strftime('%B %d, %Y')
        except Exception:
            term_start_str = '_______________'
            term_end_str   = '_______________'
            start_str      = raw_start
    else:
        term_start_str = '_______________'
        term_end_str   = '_______________'
        start_str      = '_______________'

    conf_hours = len(offices) * 6

    # Site contact info — admin edits these on the Marketing tab. Falls back
    # to the DEFAULT_DATA values if siteInfo is missing for any reason.
    _si        = data.get('siteInfo') or DEFAULT_DATA['siteInfo']
    site_phone = _si.get('phone',   DEFAULT_DATA['siteInfo']['phone'])
    site_addr  = _si.get('address', DEFAULT_DATA['siteInfo']['address'])

    def fld(label, value):
        return f'<tr><td class="fl">{label}</td><td class="fv">{value}</td></tr>'

    def blt(text):
        return f'<li>{text}</li>'

    def sec(num, title):
        return f'<h2 class="sec-head"><span class="sec-num">{num}.</span> {title.upper()}</h2>'

    pro_field  = fld(f'Prorated First Payment ({pro_str})' if pro_str else 'Prorated First Payment', f'${proration_amt:,.0f}') if proration_amt > 0 else ''
    pro_bullet = blt(f'Prorated first payment ({pro_str}): <strong>${proration_amt:,.0f}</strong>, due at signing.') if proration_amt > 0 else ''
    setup_blt  = '' if waive_setup_fee else blt('A one-time setup fee of <strong>$100</strong> is due at signing.')
    # Diagonal "WAIVED" watermark stamped across the background check page
    # when the admin checks the box during agreement review. Empty string
    # otherwise so the f-string interpolation is safe.
    waived_stamp = '<div class="waived-stamp">WAIVED</div>' if waive_bg else ''
    pro_sig    = fld('Prorated First Payment', f'${proration_amt:,.0f}') if proration_amt > 0 else ''
    pro_ach    = fld('Prorated First Draft', f'<strong>${proration_amt:,.0f}</strong>') if proration_amt > 0 else ''

    # Payment method: bank auto-draft (default) or credit card through BILL
    # with a processing fee passed on to the member.
    pay_card   = member.get('paymentMethod') == 'card'
    card_fee   = round(net_amt * CARD_FEE_PCT / 100, 2)
    pay_field  = fld('Payment Method',
                     f'Credit card via BILL (+{CARD_FEE_PCT:g}% fee: ${card_fee:,.2f}/month)' if pay_card
                     else 'Bank auto-draft via BILL')
    mname      = member.get('name', '')
    memail     = member.get('email', '')
    mphone     = member.get('phone', '')
    mbox       = (member.get('mailbox') or '').strip()

    # Emergency contact — prefills from the member record (collected on the
    # public onboarding form and editable from the admin Member form). When
    # any field is missing, that field renders as a blank underline so the
    # member can fill it in by hand at signing.
    ec_name  = (member.get('emergencyName')  or '').strip()
    ec_phone = (member.get('emergencyPhone') or '').strip()
    ec_rel   = (member.get('emergencyRel')   or '').strip()
    def _ec_field(value, label, flex):
        cls = 'sig-field prefilled' if value else 'sig-field'
        return (f'<div style="flex:{flex}">'
                f'<div class="{cls}">{value}</div>'
                f'<div class="sig-label">{label}</div></div>')
    emergency_block = (
        '<h2 class="sec-head" style="margin-top:30px">Emergency Contact</h2>'
        '<div class="sig-row">'
        f'{_ec_field(ec_name,  "Name",         2)}'
        f'{_ec_field(ec_rel,   "Relationship", 1)}'
        f'{_ec_field(ec_phone, "Phone",        1)}'
        '</div>'
    )
    # Members get a mailing address at the building once a mailbox number
    # is assigned. The agreement summary shows the full address; if no
    # mailbox is set yet, we leave the row off so it doesn't appear blank.
    if mbox:
        mailing_addr = (
            f"{mname}<br>500A Northside Crossing, Box {mbox}"
            f"<br>Macon, GA 31210-2377"
        )
        mail_field = f'<tr><td class="fl">Qbix Centre Mailing Address</td><td class="fv">{mailing_addr}</td></tr>'
    else:
        mail_field = ''

    # Render the editable agreement body. We pull the HTML from the DB
    # (admin can edit it on the Members → Documents panel) and substitute
    # {{placeholder}} tokens with member-specific values. Falls back to the
    # built-in default if the saved value is empty for any reason.
    body_template = (data.get('agreementBodyHtml') or '').strip() or DEFAULT_AGREEMENT_BODY_HTML

    # Quill normalizes saved HTML and wraps loose text inside <ul> with its
    # own <li>. Our list-item placeholders ({{proration_clause}} and
    # {{setup_fee_clause}}) expand to '<li>…</li>' or to '' (empty). When
    # Quill has wrapped them as '<li>{{proration_clause}}</li>', plain text
    # substitution produces nested '<li><li>…</li></li>' or empty
    # '<li></li>' — both render as stray bullets in the agreement. Unwrap
    # any single-placeholder <li> or <p> container BEFORE substitution so
    # the resulting list items are clean siblings of the rest of the list.
    for _ph in ('{{proration_clause}}', '{{setup_fee_clause}}'):
        body_template = re.sub(
            r'<li[^>]*>\s*' + re.escape(_ph) + r'\s*</li>',
            _ph, body_template)
        body_template = re.sub(
            r'<p[^>]*>\s*' + re.escape(_ph) + r'\s*</p>',
            _ph, body_template)

    _replacements = {
        '{{member_name}}':      mname,
        '{{office_str}}':       office_str,
        '{{dues_str}}':         dues_str,
        '{{deposit_str}}':      deposit_str,
        '{{term_start_str}}':   term_start_str,
        '{{term_end_str}}':     term_end_str,
        '{{conf_hours}}':       str(conf_hours),
        '{{member_email}}':     memail,
        '{{member_phone}}':     mphone,
        '{{today_str}}':        today_str,
        '{{proration_clause}}': pro_bullet,
        '{{setup_fee_clause}}': setup_blt,
    }
    agreement_body_rendered = body_template
    for _k, _v in _replacements.items():
        agreement_body_rendered = agreement_body_rendered.replace(_k, _v)
    # Card payers: reword the dues clause (the editable body says "via
    # auto-draft through Bill.com") so it names the card and the fee.
    if pay_card:
        agreement_body_rendered = re.sub(
            r'via\s+auto-draft\s+through\s+Bill\.com',
            f'by credit card through BILL, plus a {CARD_FEE_PCT:g}% card processing fee',
            agreement_body_rendered, flags=re.I)

    # Final sweep: strip any truly-empty <li></li> Quill may have left as
    # artifacts (e.g., when a member taps Enter inside a bullet list and
    # then deletes the text — Quill keeps the empty bullet structurally).
    agreement_body_rendered = re.sub(
        r'<li[^>]*>\s*</li>', '', agreement_body_rendered)

    # Payment authorization page — bank auto-draft (existing wording) or, for
    # card payers, BILL's example authorization reworded for card charges, with a
    # generic amount (whatever the Membership Agreement requires) plus the fee. Card numbers are entered on the BILL site, never on paper.
    if pay_card:
        _contact = ' &bull; '.join(x for x in (memail, mphone) if x)
        auth_page = f"""<!-- Card authorization -->
  <div class="page-break">
    <div class="sec-title">CREDIT CARD PAYMENT AUTHORIZATION</div>
    <div class="sec-sub">BILL on behalf of RoseAn Properties, LLC &bull; Card details are entered securely on the BILL website</div>
    <h2 class="sec-head">Authorization</h2>
    <p style="font-size:9.5pt;line-height:1.6;margin-top:6px">I hereby authorize BILL, on behalf of RoseAn Properties, LLC, to initiate charges to the credit card(s) that I enter, or enable RoseAn Properties, LLC to enter, on the BILL web site in order to pay amounts that I owe to RoseAn Properties, LLC in accordance with instructions entered by RoseAn Properties, LLC on the BILL web site and, if necessary, to initiate adjustments for any transactions charged or credited in error. I represent that I have authority to bind the organization that owns the credit card(s), and to authorize all transactions to the credit card(s) that are initiated through BILL. I acknowledge that transactions initiated to the credit card(s) must comply with the provisions of US law. The amount of charge(s) or method of determining amount of charge(s) is all amounts due under my Qbix Centre Membership Agreement, as it may be renewed or amended from time to time, plus a card processing fee of {CARD_FEE_PCT:g}% of each charge, and the date(s) and/or frequency of charge(s) are recurring, on or about the first business day of each month, and as other amounts become due under the Membership Agreement.</p>
    <p style="font-size:9.5pt;line-height:1.6;margin-top:8px">This authorization will remain in effect until the organization notifies BILL in writing to cancel it in such time as to afford BILL reasonable opportunity to act on it. I understand that BILL may request proof of authorization.</p>
    <div class="sig-row"><div style="flex:2"><div class="sig-field prefilled">{mname}</div><div class="sig-label">Customer Name</div></div><div style="flex:2"><div class="sig-field{' prefilled' if _contact else ''}">{_contact}</div><div class="sig-label">Customer Contact Information</div></div></div>
    <div class="sig-row"><div style="flex:2"><div class="sig-field"></div><div class="sig-label">Signature</div></div><div style="flex:1"><div class="sig-field"></div><div class="sig-label">Date</div></div></div>
  </div>
"""
    else:
        auth_page = f"""  <!-- Auto-Draft -->
  <div class="page-break">
    <div class="sec-title">AUTO-DRAFT AUTHORIZATION</div>
    <div class="sec-sub">Bill.com, Inc. on behalf of RoseAn Properties, LLC &bull; Required for all memberships</div>
    <h2 class="sec-head">Banking Information</h2>
    <div class="sig-row"><div style="flex:2"><div class="sig-field prefilled">{mname}</div><div class="sig-label">Account Holder Name</div></div><div style="flex:2"><div class="sig-field"></div><div class="sig-label">Bank Name</div></div></div>
    <div class="sig-row"><div style="flex:1"><div class="sig-field"></div><div class="sig-label">Account Number</div></div><div style="flex:1"><div class="sig-field"></div><div class="sig-label">Routing Number</div></div></div>
    <p style="font-size:9pt;color:#666;margin-top:10px;font-style:italic">(Attach a voided check if preferred.)</p>
    <p style="font-size:9pt;color:#555;margin-top:10px">Drafts process on or about the first business day of each month.</p>
    <h2 class="sec-head" style="margin-top:20px">Authorization</h2>
    <p style="font-size:9.5pt;line-height:1.6;margin-top:6px">I hereby authorize Bill.com, Inc., on behalf of RoseAn Properties, LLC, to initiate entries to the bank accounts that I enter, or enable RoseAn Properties, LLC to enter, on the Bill.com, Inc. web site in order to pay amounts that I owe to RoseAn Properties, LLC in accordance with instructions entered by RoseAn Properties, LLC on the Bill.com web site and, if necessary, to initiate adjustments for any transactions credited or debited in error. I represent that I have authority to bind the member that owns the bank accounts, and to authorize all transactions to the bank accounts that are initiated through Bill.com, Inc. I acknowledge that transactions initiated to the bank accounts must comply with the provisions of U.S. law. This authorization will remain in effect until the member notifies Bill.com, Inc. in writing to cancel it in such time as to afford Bill.com, Inc. and the bank reasonable opportunity to act on it.</p>
    <div class="sig-row"><div style="flex:2"><div class="sig-field"></div><div class="sig-label">Account Holder Signature</div></div><div style="flex:1"><div class="sig-field"></div><div class="sig-label">Date</div></div></div>
    <div class="sig-row"><div style="flex:2"><div class="sig-field prefilled">{mname}</div><div class="sig-label">Print Name</div></div></div>
  </div>
"""

    # SAMPLE watermark — position:fixed so Edge/Chrome repeat it on every
    # printed page of the PDF. Only rendered for sample agreements.
    sample_mark = ('<div class="sample-mark"><div><div class="sm1">SAMPLE</div>'
                   '<div class="sm2">NOT FOR SIGNATURE</div></div></div>'
                   if sample else '')
    doc_title = ('SAMPLE &ndash; ' if sample else '') + 'Qbix Centre Membership Agreement'

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>{doc_title}</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=Playfair+Display:wght@700&family=Inter:wght@400;500;600;700&display=swap');
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:'Inter',Arial,sans-serif;font-size:10.5pt;color:#222;background:#e8e8e8;padding:30px 20px}}
.page{{background:#fff;max-width:800px;margin:0 auto;padding:60px 70px;box-shadow:0 2px 20px rgba(0,0,0,.15)}}
.hdr{{text-align:center;border-bottom:3px solid #1a2744;padding-bottom:20px;margin-bottom:24px}}
.hdr-title{{font-family:'Playfair Display',serif;font-size:26pt;color:#1a2744}}
.hdr-sub{{font-size:11pt;color:#555;margin-top:4px}}
.hdr-addr{{font-size:9pt;color:#888;margin-top:6px}}
.hdr-date{{font-size:9pt;color:#888;margin-top:4px;font-style:italic}}
.summary{{background:#f7f9fc;border:1px solid #d0d8e8;border-radius:6px;padding:18px 22px;margin-bottom:28px}}
.summary-title{{font-size:8pt;text-transform:uppercase;letter-spacing:.1em;color:#1a2744;font-weight:700;margin-bottom:12px}}
table.fields{{width:100%;border-collapse:collapse}}
.fl{{padding:5px 0;color:#555;font-size:9.5pt;width:55%}}
.fv{{padding:5px 0;color:#222;font-size:9.5pt;text-align:right;font-weight:500}}
/* Section heads & bullet lists — also target raw h2/ul inside the editable
   agreement body so styling survives Quill's HTML normalization (Quill
   strips the .sec-head and .clauses classes when the admin edits and
   saves through the WYSIWYG, but it keeps the h2/ul/li tags themselves). */
.sec-head, .agreement-body h2{{font-size:9pt;font-weight:700;text-transform:uppercase;letter-spacing:.08em;color:#1a2744;border-bottom:1.5px solid #1a2744;padding-bottom:4px;margin:24px 0 10px}}
.sec-num{{color:#d4a843}}
ul.clauses, .agreement-body ul{{padding-left:18px;margin:0}}
ul.clauses li, .agreement-body ul li{{margin-bottom:7px;line-height:1.55;font-size:9.5pt}}
.agreement-body p{{font-size:9.5pt;line-height:1.55;margin:8px 0}}
.page-break{{border-top:2px solid #1a2744;margin-top:48px;padding-top:32px}}
.sec-title{{text-align:center;font-size:14pt;font-weight:700;color:#1a2744;margin-bottom:6px}}
.sec-sub{{text-align:center;font-size:9pt;color:#888;margin-bottom:24px;font-style:italic}}
.sig-row{{display:flex;gap:40px;margin-top:20px}}
.sig-field{{flex:1;border-bottom:1px solid #aaa;min-height:26px;padding-bottom:2px}}
.sig-label{{font-size:8pt;color:#888;margin-top:4px}}
.prefilled{{color:#333;font-size:10pt}}
/* Diagonal "WAIVED" watermark stamped across the Background Check page when
   the admin waives the background check during agreement review. The
   parent container needs position:relative so the absolute-positioned mark
   centers within the page-break section. */
.waived-stamp{{position:absolute;top:50%;left:50%;transform:translate(-50%,-50%) rotate(-22deg);font-family:'Inter',Arial,sans-serif;font-size:96pt;font-weight:900;color:rgba(217,38,38,0.18);letter-spacing:.05em;pointer-events:none;user-select:none;white-space:nowrap;z-index:5}}
.bg-check-page{{position:relative}}
.sample-mark{{position:fixed;top:0;left:0;right:0;bottom:0;display:flex;align-items:center;justify-content:center;pointer-events:none;user-select:none;z-index:50}}
.sample-mark > div{{transform:rotate(-30deg);text-align:center;font-family:'Inter',Arial,sans-serif;font-weight:900;color:rgba(26,39,68,0.13);line-height:1.05;-webkit-print-color-adjust:exact;print-color-adjust:exact}}
.sample-mark .sm1{{font-size:110pt;letter-spacing:.06em}}
.sample-mark .sm2{{font-size:30pt;letter-spacing:.12em}}
@media print{{
  body{{background:#fff;padding:0}}
  .page{{box-shadow:none;padding:40px 50px;max-width:100%}}
  /* !important required because the on-screen print helper bar carries an
     inline style="display:flex" that would otherwise win over the class
     rule and leave the bar showing in the saved PDF. */
  .no-print{{display:none !important}}
  /* Real page breaks — make the background-check page and auto-draft page
     each start on a fresh sheet of paper. The class also paints a navy
     divider on screen; we strip those visual cues in print so the new
     page starts cleanly. The .no-pb-print modifier opts a section out of
     the page break (used on the signature block, which should flow with
     the agreement clauses, not start a new page). */
  .page-break{{break-before:page;page-break-before:always;border-top:none;margin-top:0;padding-top:0}}
  .page-break.no-pb-print{{break-before:auto;page-break-before:auto;border-top:2px solid #1a2744;margin-top:48px;padding-top:32px}}
  /* Force browsers to print the watermark color even when "background
     graphics" is off — most still respect this on transparent text. */
  .waived-stamp{{-webkit-print-color-adjust:exact;print-color-adjust:exact;color:rgba(217,38,38,0.20)}}
}}
</style>
</head>
<body>
{sample_mark}
<div class="no-print" style="max-width:800px;margin:0 auto 16px;display:flex;gap:12px;align-items:center">
  <button onclick="window.print()" style="background:#1a2744;color:#fff;border:none;border-radius:6px;padding:10px 24px;font-size:13px;font-weight:600;cursor:pointer;font-family:Inter,sans-serif">&#128438;&nbsp; Print / Save as PDF</button>
  <span style="color:#555;font-size:12px">Print dialog &rarr; select &ldquo;Save as PDF&rdquo; as the printer</span>
</div>
<div class="page">
  <div class="hdr">
    <div class="hdr-title">QBIX CENTRE</div>
    <div class="hdr-sub">Membership Agreement</div>
    <div class="hdr-addr">{site_addr} &bull; {site_phone} &bull; qbixcentre.com</div>
    <div class="hdr-date">Agreement Date: {today_str}</div>
  </div>
  <div class="summary">
    <div class="summary-title">Member Summary</div>
    <table class="fields">
      {fld('Member / Company', f'<strong>{mname}</strong>')}
      {fld('Office(s) Assigned', f'<strong>{office_str}</strong>')}
      {fld('Monthly Membership Fee', f'<strong>{dues_str}</strong>')}
      {pay_field}
      {pro_field}
      {fld('Refundable Deposit', deposit_str)}
      {fld('Term Start Date', term_start_str)}
      {fld('Term End Date', term_end_str)}
      {fld('Conference Room Hours Included', f'{conf_hours} hours/month')}
      {fld('Contact Email', memail)}
      {fld('Contact Phone', mphone)}
      {mail_field}
    </table>
  </div>
  <div class="agreement-body">
  {agreement_body_rendered}
  </div>

  <!-- Signature section — flows after Section 8, no forced page break. -->
  <div class="page-break no-pb-print">
    <p style="font-size:9.5pt;line-height:1.6;margin-bottom:20px">By signing below, Member acknowledges that they have read, understand, and agree to all terms and conditions of this Membership Agreement, and acknowledges receipt of and agreement to abide by the Qbix Centre House Guidelines (as may be updated from time to time). Member represents that they have authority to enter into this Agreement on behalf of themselves and/or their company.</p>
    <table class="fields" style="margin-bottom:24px">
      {fld('Office(s) Assigned', office_str)}
      {fld('Monthly Membership Fee', dues_str)}
      {pay_field}
      {pro_sig}
      {fld('Deposit Collected', deposit_str)}
      {fld('Term', f'{term_start_str} &ndash; {term_end_str}')}
    </table>
    {emergency_block}
    <h2 class="sec-head" style="margin-top:30px">Member</h2>
    <div class="sig-row"><div style="flex:2"><div class="sig-field"></div><div class="sig-label">Member Signature</div></div><div style="flex:1"><div class="sig-field"></div><div class="sig-label">Date</div></div></div>
    <div class="sig-row"><div style="flex:2"><div class="sig-field prefilled">{mname}</div><div class="sig-label">Print Name</div></div><div style="flex:1"><div class="sig-field"></div><div class="sig-label">Title / Position</div></div></div>
    <h2 class="sec-head" style="margin-top:36px">Qbix Centre Acceptance</h2>
    <div class="sig-row"><div style="flex:2"><div class="sig-field"></div><div class="sig-label">Authorized Signature</div></div><div style="flex:1"><div class="sig-field"></div><div class="sig-label">Date</div></div></div>
    <div class="sig-row"><div style="flex:2"><div class="sig-field"></div><div class="sig-label">Print Name</div></div><div style="flex:1"><div class="sig-field prefilled">Manager, RoseAn Properties, LLC</div><div class="sig-label">Title</div></div></div>
  </div>

  <!-- Background Check -->
  <div class="page-break bg-check-page">
    {waived_stamp}
    <div class="sec-title">CONFIDENTIAL BACKGROUND CHECK AUTHORIZATION</div>
    <div class="sec-sub">Non-refundable fee: $35 per cardholder &bull; Required prior to access</div>
    <h2 class="sec-head">Applicant Information</h2>
    <div class="sig-row"><div style="flex:1"><div class="sig-field prefilled">{mname}</div><div class="sig-label">Print Full Legal Name</div></div></div>
    <div class="sig-row"><div style="flex:1"><div class="sig-field"></div><div class="sig-label">Former Name(s) &amp; Dates Used</div></div><div style="flex:1"><div class="sig-field"></div><div class="sig-label">Social Security Number</div></div><div style="flex:1"><div class="sig-field"></div><div class="sig-label">Date of Birth</div></div></div>
    <div class="sig-row"><div style="flex:1"><div class="sig-field"></div><div class="sig-label">Current Address (include move-in month/year)</div></div></div>
    <div class="sig-row"><div style="flex:1"><div class="sig-field"></div><div class="sig-label">Previous Address #1</div></div></div>
    <div class="sig-row"><div style="flex:1"><div class="sig-field"></div><div class="sig-label">Previous Address #2</div></div></div>
    <h2 class="sec-head" style="margin-top:20px">Identification Required</h2>
    <p style="font-size:9.5pt;line-height:1.6;margin-top:6px">A legible copy of your current driver\'s license or government-issued photo ID must be attached.</p>
    <h2 class="sec-head" style="margin-top:20px">Authorization Statement</h2>
    <p style="font-size:9.5pt;line-height:1.6;margin-top:6px">I hereby authorize RoseAn Properties, LLC and its designated agents to conduct a comprehensive background investigation including verification of credit history, residential history, employment history, educational background, criminal and civil court records, driving records, and any other public records deemed relevant. A photocopy of this authorization shall be as valid as the original.</p>
    <div class="sig-row"><div style="flex:2"><div class="sig-field"></div><div class="sig-label">Applicant Signature</div></div><div style="flex:1"><div class="sig-field"></div><div class="sig-label">Date</div></div></div>
  </div>

  {auth_page}

</div>
</body>
</html>"""

    return html




# ── Newsletter helpers ───────────────────────────────────────────────────────
# Map the newsletter "type" string the UI sends to the settings key in
# DB.newsletterSettings.
_NL_TYPE_KEY = {
    'Monthly Update':    'monthlyUpdate',
    'Member Spotlight':  'memberSpotlight',
    'Community':         'community',
    'Availability':      'availability',
}

def _format_tenure(start_str):
    """Round a member's start date to a friendly tenure string. Examples:
       '10/1/2021' (5 years) → '4+ years'
       '1/1/2026' (3 months) → 'since January 2026'
       Empty/unparsable      → '' (template will just substitute empty)."""
    if not start_str:
        return ''
    # Try a few common formats: '10/1/2021', '2021-10-01', 'October 1, 2021'.
    fmts = ('%m/%d/%Y', '%-m/%-d/%Y', '%m/%d/%y', '%Y-%m-%d', '%B %d, %Y')
    dt = None
    for f in fmts:
        try:
            dt = datetime.strptime(start_str.strip(), f)
            break
        except ValueError:
            continue
    if not dt:
        return start_str    # let the raw string through if we can't parse
    today = datetime.now()
    years = (today - dt).days / 365.25
    if years < 1:
        return f"since {dt.strftime('%B %Y')}"
    full = int(years)       # round down: 4.6 → 4
    return f"{full}+ year" + ('s' if full != 1 else '')

def _spotlight_context(data, member_name, featured_id):
    """Pull offices + occupants for the selected member, formatted for the prompt.
       Returns (offices_str, occupants_str). occupants_str excludes the featured
       occupant; if there are no others, returns ''."""
    offices = sorted(
        (o.get('num','') for o in data.get('offices', [])
         if o.get('member') == member_name and o.get('num')),
        key=lambda n: (len(n), n)
    )
    offices_str = ', '.join(offices) if offices else ''

    others = []
    for o in data.get('occupants', []):
        if (o.get('company') == member_name
                and o.get('status') == 'Active'
                and o.get('id') != featured_id):
            first = (o.get('name','') or '').split()[0] if o.get('name') else ''
            office = o.get('office','')
            if first and office:
                others.append(f"{first} (Office {office})")
            elif first:
                others.append(first)
    occupants_str = ', '.join(others) if others else ''
    return offices_str, occupants_str


@app.route('/admin/api/newsletter-defaults')
@login_required
def newsletter_defaults():
    """Return NEWSLETTER_DEFAULTS so the dashboard's Reset-to-Default buttons
    can restore one prompt (or all of them) without redeploying."""
    return jsonify({'ok': True, 'defaults': NEWSLETTER_DEFAULTS})


@app.route('/admin/api/generate-newsletter', methods=['POST'])
@login_required
def generate_newsletter():
    if not ANTHROPIC_API_KEY:
        return jsonify({'ok': False, 'error': 'Anthropic API key not configured'}), 400

    data   = get_db()
    active = [m for m in data['members'] if m['status'] == 'Active']
    occ    = len([o for o in data['offices'] if o['status'] == 'Occupied'])
    vac    = len([o for o in data['offices'] if o['status'] == 'Vacant'])
    month  = datetime.now().strftime('%B %Y')

    seo_kws       = data.get('marketingSettings', {}).get('seoKeywords', [])
    seo_sample    = ', '.join(seo_kws[:5]) if seo_kws else ''

    context = (
        f"Qbix Centre is a professional coworking space in Macon, Georgia at 500A "
        f"Northside Crossing. Current stats: {occ} offices occupied, {vac} vacant, "
        f"{len(active)} active members. Month: {month}. Amenities: 24/7 access, "
        f"AT&T Fiber, Starbucks coffee, furnished offices, conference room, free parking."
    )

    req_body     = request.json or {}
    custom_notes = req_body.get('notes', '')
    nl_type      = req_body.get('nlType', 'Monthly Update')
    spotlight    = req_body.get('spotlight', {})  # {memberName, featuredOccupantId, featuredOccupantName, intake}

    # Resolve the editable template + word count for this type, falling back to
    # NEWSLETTER_DEFAULTS so a misconfigured key never 500s the request.
    settings_key = _NL_TYPE_KEY.get(nl_type, 'monthlyUpdate')
    nl_settings  = data.get('newsletterSettings', {}).get(settings_key, {})
    template     = nl_settings.get('prompt', NEWSLETTER_DEFAULTS[settings_key]['prompt'])
    word_count   = nl_settings.get('wordCount', NEWSLETTER_DEFAULTS[settings_key]['wordCount'])

    # Build placeholder map for str.format. Spotlight-only fields default to ''
    # for non-spotlight types; the template just substitutes empty strings.
    placeholders = {
        'wordCount':    word_count,
        'customNotes':  custom_notes or '(none)',
        'context':      context,
        'seoKeywords':  seo_sample,
        'month':        month,
        'memberCount':  len(active),
        'vacantCount':  vac,
        'member':       '',
        'featuredOccupant': '',
        'tenure':       '',
        'offices':      '',
        'occupants':    '',
        'intake':       '',
    }

    if nl_type == 'Member Spotlight':
        member_name  = spotlight.get('memberName', '') or ''
        featured_id  = spotlight.get('featuredOccupantId', '') or ''
        featured_nm  = spotlight.get('featuredOccupantName', '') or ''
        intake_text  = spotlight.get('intake', '') or '(no intake response provided)'

        # Derive tenure from the member record's start date.
        member = next((m for m in data.get('members', [])
                       if m.get('name') == member_name), None)
        tenure_str = _format_tenure(member.get('start', '')) if member else ''
        offices_str, occupants_str = _spotlight_context(data, member_name, featured_id)

        placeholders.update({
            'member':            member_name or '(unknown member)',
            'featuredOccupant':  featured_nm or '(unnamed)',
            'tenure':            tenure_str or '(tenure unknown)',
            'offices':           offices_str or '(none on file)',
            'occupants':         occupants_str or '(no other occupants)',
            'intake':            intake_text,
        })

    # Substitute. We use str.format_map with a SafeDict so any unrecognized
    # placeholder in the user-edited template doesn't blow up the request —
    # it just stays as-is in the prompt.
    class _SafeDict(dict):
        def __missing__(self, k): return '{' + k + '}'
    try:
        prompt = template.format_map(_SafeDict(placeholders))
    except Exception as e:
        return jsonify({'ok': False, 'error': f'Prompt template error: {e}'}), 400

    # Defensive guard: for Member Spotlight, the {intake} placeholder is
    # critical — without it the AI has no way to see the member's answers.
    # If a user edited it out of their template, auto-append the intake to
    # the end of the prompt so the draft stays usable. Same idea for the
    # core spotlight context fields.
    if nl_type == 'Member Spotlight':
        appended = []
        if '{intake}' not in template:
            appended.append(
                "\n\n--- Member's intake response (use as the member's own words; "
                "do not paraphrase) ---\n" + placeholders['intake']
            )
        if '{featuredOccupant}' not in template and placeholders['featuredOccupant']:
            appended.append(
                f"\nFeatured occupant: {placeholders['featuredOccupant']} "
                f"of {placeholders['member']}."
            )
        if '{tenure}' not in template and placeholders['tenure']:
            appended.append(f"\nTenure at Qbix: {placeholders['tenure']}.")
        if '{offices}' not in template and placeholders['offices']:
            appended.append(f"\nOffice(s): {placeholders['offices']}.")
        if '{occupants}' not in template and placeholders['occupants']:
            appended.append(f"\nOther occupants under this member: {placeholders['occupants']}.")
        if appended:
            prompt = prompt + ''.join(appended)

    try:
        import urllib.request
        import json as json_mod

        payload = {
            'model': 'claude-haiku-4-5-20251001',
            'max_tokens': 1000,
            'messages': [{'role': 'user', 'content': prompt}]
        }

        req = urllib.request.Request(
            'https://api.anthropic.com/v1/messages',
            data=json_mod.dumps(payload).encode(),
            headers={
                'Content-Type': 'application/json',
                'x-api-key': ANTHROPIC_API_KEY,
                'anthropic-version': '2023-06-01',
            }
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json_mod.loads(resp.read())
            draft = result['content'][0]['text']
            draft = draft.strip()
            if draft.startswith('```'):
                draft = draft.split('\n', 1)[-1]
            if draft.endswith('```'):
                draft = draft.rsplit('```', 1)[0]
            draft = draft.strip()
            return jsonify({'ok': True, 'draft': draft})

    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8', errors='replace')
        return jsonify({'ok': False, 'error': f'Anthropic HTTP {e.code}: {body[:400]}'}), 500
    except Exception as e:
        import traceback
        return jsonify({'ok': False, 'error': str(e), 'detail': traceback.format_exc()[-600:]}), 500

@app.route('/admin/api/generate-social-posts', methods=['POST'])
@login_required
def generate_social_posts():
    """Generate Google, Facebook, and Nextdoor posts from newsletter content."""
    if not ANTHROPIC_API_KEY:
        return jsonify({'ok': False, 'error': 'Anthropic API key not configured'}), 400

    body_text = request.json.get('body', '')  # newsletter body (HTML or plain)
    subject   = request.json.get('subject', '')

    # Strip HTML tags for cleaner AI input
    import re
    clean_body = re.sub(r'<[^>]+>', ' ', body_text)
    clean_body = re.sub(r'\s+', ' ', clean_body).strip()[:2000]

    prompt = f"""You are a social media writer for Qbix Centre, a professional coworking space at 500A Northside Crossing in north Macon, GA.

Given this newsletter content:
Subject: {subject}
Body: {clean_body}

Write THREE platform-specific posts. Return ONLY valid JSON with this exact structure (no markdown fences):
{{
  "google": "...",
  "facebook": "...",
  "nextdoor": "..."
}}

Rules:
- google: 150-300 words. Professional tone. Include north Macon / Northside Crossing keywords naturally. End with a call to action (e.g. "Contact us to schedule a tour"). No hashtags.
- facebook: 40-80 words. Warm, conversational. Include a referral hook like "Know someone who needs office space in north Macon?" Add 2-3 hashtags at the end (#QbixCentre #MaconGA #NorthMacon).
- nextdoor: 40-70 words. Neighbor-to-neighbor tone. Community framing. No hashtags. Never feel like an ad. Something a real neighbor would write.

Do not invent facts not in the newsletter. Return ONLY the JSON object."""

    try:
        import urllib.request
        import json as json_mod

        payload = {
            'model': 'claude-haiku-4-5-20251001',
            'max_tokens': 1000,
            'messages': [{'role': 'user', 'content': prompt}]
        }
        req = urllib.request.Request(
            'https://api.anthropic.com/v1/messages',
            data=json_mod.dumps(payload).encode(),
            headers={
                'Content-Type': 'application/json',
                'x-api-key': ANTHROPIC_API_KEY,
                'anthropic-version': '2023-06-01',
            }
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json_mod.loads(resp.read())
            raw = result['content'][0]['text'].strip()
            # Strip fences if present
            if raw.startswith('```'):
                raw = raw.split('\n', 1)[-1]
            if raw.endswith('```'):
                raw = raw.rsplit('```', 1)[0]
            raw = raw.strip()
            posts = json_mod.loads(raw)
            return jsonify({'ok': True, 'posts': posts})

    except urllib.error.HTTPError as e:
        body_err = e.read().decode('utf-8', errors='replace')
        return jsonify({'ok': False, 'error': f'Anthropic HTTP {e.code}: {body_err[:400]}'}), 500
    except Exception as e:
        import traceback
        return jsonify({'ok': False, 'error': str(e), 'detail': traceback.format_exc()[-600:]}), 500


@app.route('/admin/api/publish-newsletter', methods=['POST'])
@login_required
def publish_newsletter():
    """Save newsletter and optionally email to all active members."""
    data       = get_db()
    subject    = request.json.get('subject', f'Qbix Centre Newsletter — {datetime.now().strftime("%B %Y")}')
    body       = request.json.get('body', '')
    send       = request.json.get('send', False)
    category   = request.json.get('category', 'Monthly Update')
    scheduled  = request.json.get('scheduledFor', None)  # ISO datetime string or None
    hero_photo      = request.json.get('heroPhoto', None)
    gallery_photos  = request.json.get('galleryPhotos', [])

    # Allow the client to supply a postId so the email teaser link and the
    # eventual saved post agree on the URL. Validated to a safe shape and
    # falls back to a server-generated ID when not provided.
    client_post_id = (request.json.get('postId') or '').strip()
    if (client_post_id and client_post_id.startswith('_')
            and 2 <= len(client_post_id) <= 16
            and all(c.isalnum() or c == '_' for c in client_post_id)):
        post_id = client_post_id
    else:
        post_id = '_' + secrets.token_hex(4)

    if scheduled:
        # Save as a scheduled draft — will auto-publish when time arrives
        post = {
            'id':          post_id,
            'subject':     subject,
            'body':        body,
            'category':    category,
            'date':        datetime.now().isoformat(),
            'scheduledFor': scheduled,
            'draft':       True,
            'sent':        False,
        }
        if hero_photo:    post['heroPhoto']     = hero_photo
        if gallery_photos: post['galleryPhotos'] = gallery_photos
        data.setdefault('newsletter', []).append(post)
        save_data(data)
        return jsonify({'ok': True, 'sent': 0, 'postId': post_id, 'scheduled': True})

    post = {
        'id':       post_id,
        'subject':  subject,
        'body':     body,
        'category': category,
        'date':     datetime.now().isoformat(),
        'sent':     send,
        'draft':    False,
    }
    if hero_photo:    post['heroPhoto']     = hero_photo
    if gallery_photos: post['galleryPhotos'] = gallery_photos
    data.setdefault('newsletter', []).append(post)

    # Add marketing action alert: newsletter published → pending GBP post
    ms = data.setdefault('marketingSettings', {})
    alerts = ms.setdefault('marketingAlerts', [])
    alerts = [a for a in alerts if a.get('type') != 'gbp_post_pending']
    alerts.append({
        'id': 'gbp_' + secrets.token_hex(3),
        'type': 'gbp_post_pending',
        'message': f'Newsletter "{subject}" was published — post it to Google Business Profile to keep your profile active.',
        'dismissed': False
    })
    ms['marketingAlerts'] = alerts
    save_data(data)

    # Notify Bing of the new news post
    threading.Thread(
        target=ping_indexnow,
        args=([f'{APP_URL}/news/{post_id}', f'{APP_URL}/news'],),
        daemon=True
    ).start()

    if send:
        active_with_email = [m for m in data['members']
                             if m['status'] == 'Active' and m.get('email')]

        def _send_newsletter_emails(recipients, subj, html_body):
            for m in recipients:
                send_email(m['email'], m['name'], subj, html_body)

        threading.Thread(
            target=_send_newsletter_emails,
            args=(active_with_email, subject, body),
            daemon=True
        ).start()

        return jsonify({'ok': True, 'sent': len(active_with_email), 'postId': post_id})

    return jsonify({'ok': True, 'sent': 0, 'postId': post_id})

@app.route('/admin/api/reschedule-post', methods=['POST'])
@login_required
def reschedule_post():
    """Update or remove the scheduled publish time on an existing draft post."""
    data        = get_db()
    post_id     = request.json.get('postId')
    scheduled   = request.json.get('scheduledFor')  # ISO string or None to unschedule
    post = next((p for p in data.get('newsletter', []) if p['id'] == post_id), None)
    if not post:
        return jsonify({'ok': False, 'error': 'Post not found'}), 404
    if scheduled:
        post['scheduledFor'] = scheduled
        post['draft'] = True
    else:
        # Cancel schedule — revert to plain draft
        post.pop('scheduledFor', None)
    save_data(data)
    return jsonify({'ok': True})

# ── Booking management (admin view) ──────────────────────────────────────────

@app.route('/admin/bookings')
@login_required
def admin_bookings():
    return redirect(url_for('admin_dashboard'))

# ── Booking Settings (admin-editable rate, warning, SMS templates) ───────────

# Whitelist of editable keys + their type (str|float). Anything else posted is
# silently dropped so a stray field can't sneak into the JSON blob.
_BOOKING_SETTINGS_FIELDS = {
    'overageRatePerHour':      'float',
    'overageWarningMessage':   'str',
    'smsConfirmationTemplate': 'str',
    'smsReminderTemplate':     'str',
    'smsEditTemplate':         'str',
    'smsCancelTemplate':       'str',
    'optInDisclosure':         'str',
    'privacySmsHtml':          'str',
}

@app.route('/admin/api/booking-settings', methods=['GET'])
@login_required
def admin_get_booking_settings():
    data = get_db()
    bs   = data.get('bookingSettings', {})
    out  = {k: bs.get(k, '') for k in _BOOKING_SETTINGS_FIELDS}
    return jsonify({'ok': True, 'settings': out})

@app.route('/admin/api/booking-settings', methods=['POST'])
@login_required
def admin_save_booking_settings():
    payload = request.json or {}
    data = get_db()
    bs   = data.setdefault('bookingSettings', {})
    for key, kind in _BOOKING_SETTINGS_FIELDS.items():
        if key not in payload:
            continue
        val = payload[key]
        if kind == 'float':
            try:
                val = float(val)
                if val < 0:
                    return jsonify({'ok': False, 'error': f'{key} cannot be negative'}), 400
            except (TypeError, ValueError):
                return jsonify({'ok': False, 'error': f'{key} must be a number'}), 400
            bs[key] = val
        else:
            bs[key] = (val or '').strip() if isinstance(val, str) else val
    save_data(data)
    return jsonify({'ok': True})

@app.route('/admin/api/booking-cancel', methods=['POST'])
@login_required
def admin_cancel_booking():
    booking_id = request.json.get('bookingId', '')
    data = get_db()
    booking = next((b for b in data.get('bookings', []) if b['id'] == booking_id), None)
    if not booking:
        return jsonify({'ok': False}), 404
    booking['status'] = 'cancelled'
    save_data(data)
    # Notify the member their booking was cancelled — admin-editable template.
    phone = _member_phone(data, booking.get('memberEmail',''), booking.get('memberName',''))
    if phone:
        bs  = data.get('bookingSettings', {})
        ctx = _booking_sms_ctx(data, booking)
        send_sms(phone, render_sms_template(
            bs.get('smsCancelTemplate', ''), ctx))
    return jsonify({'ok': True})

@app.route('/admin/api/bookable-resources')
@login_required
def admin_bookable_resources():
    """Used by the admin Bookings tab to populate the resource picker in the
    Add/Edit Booking modals. Returns the active occupant list (the only people
    bookings can be made for) — bookings always credit hours to the occupant's
    parent member account, so member-direct selection is intentionally absent."""
    data = get_db()
    occupants = sorted([o['name'] for o in data.get('occupants', [])
                        if o.get('status') == 'Active' and o.get('name')])
    return jsonify({
        'ok':        True,
        'resources': get_bookable_resources(data),
        'occupants': occupants,
    })

@app.route('/admin/api/booking-create', methods=['POST'])
@login_required
def admin_create_booking():
    """Admin creates a booking on behalf of an active occupant. Same conflict
    + overage gate as /book/create, but no auth-token check (relies on
    @login_required) and the occupant is chosen from the picker. Hours roll
    up to the occupant's parent member account."""
    occupant_name = request.json.get('memberName', '').strip()
    if not occupant_name:
        return jsonify({'ok': False, 'error': 'Occupant is required'}), 400

    data = get_db()
    # Look up active occupant by name. Members (companies) are not bookable
    # directly — the parent member is derived from occupant.company.
    occ = next((o for o in data.get('occupants', [])
                if o.get('name') == occupant_name and o.get('status') == 'Active'), None)
    if not occ:
        return jsonify({'ok': False, 'error': 'Occupant not found or not active'}), 404

    parent_member_name = (occ.get('company') or '').strip()
    parent_member = next((m for m in data.get('members', [])
                          if m.get('name') == parent_member_name), None) if parent_member_name else None
    if not parent_member:
        return jsonify({'ok': False, 'error':
            f'Occupant "{occupant_name}" is not linked to an active member account.'}), 400

    occupant_email = occ.get('email', '')

    date_str       = request.json.get('date', '')
    start_time     = request.json.get('start', '')
    end_time       = request.json.get('end', '')
    title          = request.json.get('title', 'Meeting')
    resource_id    = (request.json.get('resourceId') or CONFERENCE_ROOM_ID).strip()
    accept_overage = bool(request.json.get('acceptOverage', False))

    try:
        dt = datetime.strptime(date_str, '%Y-%m-%d')
    except ValueError:
        return jsonify({'ok': False, 'error': 'Invalid date'}), 400

    bookable = get_bookable_resources(data)
    chosen   = next((r for r in bookable if r['id'] == resource_id), None)
    if not chosen:
        return jsonify({'ok': False, 'error': 'That space is not available for booking.'}), 400

    # Conflict check on the same resource.
    for b in data.get('bookings', []):
        if (b.get('date') == date_str
                and b.get('status') != 'cancelled'
                and b.get('resourceId') == resource_id
                and not (end_time <= b.get('start','') or start_time >= b.get('end',''))):
            return jsonify({'ok': False, 'error': 'That time slot is already booked.'})

    # Overage check — accounted at the parent-member level (all occupants
    # under one member share the same monthly hour bucket).
    booking_hours  = _booking_duration_hours({'start': start_time, 'end': end_time})
    hours_used     = get_member_hours_used(data, parent_member_name, dt.year, dt.month)
    hours_inc      = hours_included(data, parent_member_name)
    bs             = data.get('bookingSettings', {})
    overage_rate   = float(bs.get('overageRatePerHour', 25))
    hours_after    = hours_used + booking_hours
    hours_over     = max(0.0, hours_after - hours_inc)
    overage_charge = round(hours_over * overage_rate, 2)

    if hours_over > 0 and not accept_overage:
        return jsonify({
            'ok':                    False,
            'overage':               True,
            'hoursThisBooking':      round(booking_hours, 2),
            'hoursUsed':             round(hours_used, 2),
            'hoursIncluded':         hours_inc,
            'hoursOver':             round(hours_over, 2),
            'overageRate':           overage_rate,
            'overageCharge':         overage_charge,
            'overageWarningMessage': bs.get('overageWarningMessage', ''),
        })

    booking_id = '_' + secrets.token_hex(4)
    booking = {
        'id':           booking_id,
        # Booker = occupant. Hours roll up to parentMember.
        'memberName':   occupant_name,
        'memberEmail':  occupant_email,
        'parentMember': parent_member_name,
        'resourceType': chosen['type'],
        'resourceId':   chosen['id'],
        'date':         date_str,
        'year':         dt.year,
        'month':        dt.month,
        'start':        start_time,
        'end':          end_time,
        'title':        title,
        'status':       'confirmed',
        'createdAt':    datetime.now().isoformat(),
        'createdBy':    'admin',
    }
    if hours_over > 0:
        booking['overageHours']  = round(hours_over, 2)
        booking['overageRate']   = overage_rate
        booking['overageCharge'] = overage_charge
    data.setdefault('bookings', []).append(booking)
    save_data(data)

    # Confirmation SMS to the occupant who's actually using the space.
    phone = _member_phone(data, occupant_email, occupant_name)
    if phone:
        ctx = _booking_sms_ctx(data, booking, override_label=chosen['label'])
        send_sms(phone, render_sms_template(
            bs.get('smsConfirmationTemplate', ''), ctx))
    return jsonify({'ok': True, 'booking': booking})

@app.route('/admin/api/booking-edit', methods=['POST'])
@login_required
def admin_edit_booking():
    """Admin edits any booking. Reuses the shared edit logic; identical to
    /book/edit except no member-auth filter on the lookup."""
    booking_id = request.json.get('bookingId', '')
    data = get_db()
    booking = next((b for b in data.get('bookings', [])
                    if b['id'] == booking_id and b.get('status') != 'cancelled'), None)
    if not booking:
        return jsonify({'ok': False, 'error': 'Booking not found'}), 404

    new_date  = request.json.get('date',  booking['date'])
    new_start = request.json.get('start', booking['start'])
    new_end   = request.json.get('end',   booking['end'])
    new_title = request.json.get('title', booking.get('title', 'Meeting'))
    new_res   = (request.json.get('resourceId') or booking.get('resourceId') or CONFERENCE_ROOM_ID).strip()
    accept_overage = bool(request.json.get('acceptOverage', False))

    return _apply_booking_edit(data, booking, new_date, new_start, new_end,
                               new_title, new_res, accept_overage,
                               sms_kind='admin-edit')

# ── Monthly usage email (called by scheduler or manually) ────────────────────

@app.route('/admin/api/send-monthly-usage', methods=['POST'])
@login_required
def send_monthly_usage():
    """Compute per-member usage for a given month and return the rows so the
    admin UI can open Outlook drafts for each. App-side email is disabled
    (Notify → Outlook workflow), so this endpoint no longer sends — it just
    hands back the data the dashboard needs to compose drafts."""
    data  = get_db()
    month = int(request.json.get('month', datetime.now().month))
    year  = int(request.json.get('year',  datetime.now().year))
    month_name = datetime(year, month, 1).strftime('%B %Y')

    rows = []
    for member in data.get('members', []):
        if member.get('status') != 'Active':
            continue
        # Bookings billed to this member account, including any made by occupants
        # under it (those stamp `parentMember`; legacy bookings fall back to
        # `memberName`).
        member_bookings = [
            b for b in data.get('bookings', [])
            if _booking_billed_to(b) == member['name']
            and b.get('year') == year
            and b.get('month') == month
            and b.get('status') != 'cancelled'
        ]
        if not member_bookings:
            continue   # skip members with no usage that month

        total_minutes = 0
        for b in member_bookings:
            try:
                s = datetime.strptime(b['start'], '%H:%M')
                e = datetime.strptime(b['end'],   '%H:%M')
                total_minutes += int((e - s).total_seconds() / 60)
            except Exception:
                pass
        hours_used      = round(total_minutes / 60, 2)
        included        = hours_included(data, member['name'])
        hours_remaining = max(0, included - hours_used)
        hours_over      = max(0, hours_used - included)

        rows.append({
            'memberName':     member['name'],
            'memberEmail':    member.get('email', ''),
            'hoursUsed':      hours_used,
            'hoursIncluded':  included,
            'hoursRemaining': hours_remaining,
            'hoursOver':      hours_over,
            'bookings': [
                {
                    'date':  b['date'],
                    'start': b['start'],
                    'end':   b['end'],
                    'title': b.get('title', 'Meeting'),
                    'space': resource_label(data, b.get('resourceId', 'conference_room')),
                    'bookedBy': b.get('memberName', ''),
                }
                for b in sorted(member_bookings, key=lambda x: (x['date'], x['start']))
            ],
        })

    rows.sort(key=lambda r: r['memberName'].lower())
    return jsonify({
        'ok':        True,
        'month':     month,
        'year':      year,
        'monthName': month_name,
        'rows':      rows,
    })


# ── Analytics API ────────────────────────────────────────────────────────────

@app.route('/admin/api/analytics')
@login_required
def get_analytics():
    """Return GA4 website visit stats. Accepts ?days=7|30|90 and ?channel=X for drill-down."""
    ga_json = os.environ.get('GA_SERVICE_ACCOUNT_JSON', '')
    ga_property = os.environ.get('GA_PROPERTY_ID', '')

    if not ga_json or not ga_property:
        return get_analytics_builtin()

    try:
        from google.analytics.data_v1beta import BetaAnalyticsDataClient
        from google.analytics.data_v1beta.types import (
            RunReportRequest, DateRange, Metric, Dimension, OrderBy,
            FilterExpression, Filter
        )
        from google.oauth2 import service_account

        days    = request.args.get('days', '30')
        channel = request.args.get('channel', '')  # drill-down channel name
        try:
            days_int = int(days)
            if days_int not in (7, 30, 90):
                days_int = 30
        except ValueError:
            days_int = 30

        date_start = f'{days_int}daysAgo'

        creds_dict = json.loads(ga_json)
        creds = service_account.Credentials.from_service_account_info(
            creds_dict,
            scopes=['https://www.googleapis.com/auth/analytics.readonly']
        )
        client = BetaAnalyticsDataClient(credentials=creds)
        property_id = f"properties/{ga_property}"

        # Today's sessions (always fixed)
        today_resp = client.run_report(RunReportRequest(
            property=property_id,
            date_ranges=[DateRange(start_date='today', end_date='today')],
            metrics=[Metric(name='sessions')],
        ))
        today = int(today_resp.rows[0].metric_values[0].value) if today_resp.rows else 0

        # Last 7 days
        week_resp = client.run_report(RunReportRequest(
            property=property_id,
            date_ranges=[DateRange(start_date='7daysAgo', end_date='today')],
            metrics=[Metric(name='sessions')],
        ))
        week = int(week_resp.rows[0].metric_values[0].value) if week_resp.rows else 0

        # Selected range total
        range_resp = client.run_report(RunReportRequest(
            property=property_id,
            date_ranges=[DateRange(start_date=date_start, end_date='today')],
            metrics=[Metric(name='sessions')],
        ))
        range_total = int(range_resp.rows[0].metric_values[0].value) if range_resp.rows else 0

        # Daily sparkline for selected range
        daily_resp = client.run_report(RunReportRequest(
            property=property_id,
            date_ranges=[DateRange(start_date=date_start, end_date='today')],
            dimensions=[Dimension(name='date')],
            metrics=[Metric(name='sessions')],
            order_bys=[OrderBy(dimension=OrderBy.DimensionOrderBy(dimension_name='date'))],
        ))
        daily = []
        for row in daily_resp.rows:
            raw = row.dimension_values[0].value
            day = f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
            daily.append({'day': day, 'views': int(row.metric_values[0].value)})

        # Channel groups OR drill-down sources
        if not channel:
            # Top-level: sessions by channel group
            ch_resp = client.run_report(RunReportRequest(
                property=property_id,
                date_ranges=[DateRange(start_date=date_start, end_date='today')],
                dimensions=[Dimension(name='sessionDefaultChannelGroup')],
                metrics=[Metric(name='sessions')],
                order_bys=[OrderBy(metric=OrderBy.MetricOrderBy(metric_name='sessions'), desc=True)],
            ))
            channels = [
                {'label': row.dimension_values[0].value,
                 'sessions': int(row.metric_values[0].value)}
                for row in ch_resp.rows
            ]
            sources = []
        else:
            # Drill-down: sessions by source within the selected channel
            channels = []
            # Direct has no meaningful source breakdown
            if channel.lower() == 'direct':
                sources = []
            else:
                dim = 'sessionSource'
                src_resp = client.run_report(RunReportRequest(
                    property=property_id,
                    date_ranges=[DateRange(start_date=date_start, end_date='today')],
                    dimensions=[Dimension(name=dim)],
                    metrics=[Metric(name='sessions')],
                    dimension_filter=FilterExpression(
                        filter=Filter(
                            field_name='sessionDefaultChannelGroup',
                            string_filter=Filter.StringFilter(value=channel)
                        )
                    ),
                    order_bys=[OrderBy(metric=OrderBy.MetricOrderBy(metric_name='sessions'), desc=True)],
                    limit=10,
                ))
                sources = [
                    {'label': row.dimension_values[0].value or '(direct)',
                     'sessions': int(row.metric_values[0].value)}
                    for row in src_resp.rows
                ]

        return jsonify({
            'ok': True,
            'source': 'ga4',
            'today': today,
            'week': week,
            'range_total': range_total,
            'days': days_int,
            'daily': daily,
            'channels': channels,
            'sources': sources,
            'channel': channel,
        })

    except Exception as e:
        print(f"[GA4 ERROR] {e}")
        return get_analytics_builtin()


def get_analytics_builtin():
    """Fall back to built-in page tracking."""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                now = datetime.now()
                today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
                week_start  = today_start - timedelta(days=7)
                month_start = today_start - timedelta(days=30)

                cur.execute("SELECT COUNT(*) FROM qbix_pageviews WHERE visited_at >= %s", (today_start,))
                today = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM qbix_pageviews WHERE visited_at >= %s", (week_start,))
                week = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM qbix_pageviews WHERE visited_at >= %s", (month_start,))
                month = cur.fetchone()[0]
                cur.execute("""
                    SELECT DATE(visited_at) as day, COUNT(*) as views
                    FROM qbix_pageviews WHERE visited_at >= %s
                    GROUP BY DATE(visited_at) ORDER BY day
                """, (month_start,))
                daily = [{'day': str(r[0]), 'views': r[1]} for r in cur.fetchall()]
                cur.execute("""
                    SELECT path, COUNT(*) as views FROM qbix_pageviews
                    WHERE visited_at >= %s GROUP BY path ORDER BY views DESC LIMIT 5
                """, (month_start,))
                top_pages = [{'path': r[0], 'views': r[1]} for r in cur.fetchall()]
                cur.execute("SELECT COUNT(*) FROM qbix_pageviews")
                total = cur.fetchone()[0]

        return jsonify({'ok': True, 'source': 'builtin', 'today': today, 'week': week,
                       'month': month, 'total': total, 'daily': daily, 'top_pages': top_pages})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


# ── Search Console API ──────────────────────────────────────────────────────

@app.route('/admin/api/searchconsole')
@login_required
def get_search_console():
    """Return Google Search Console search-analytics for the configured site.
    Accepts ?days=7|28|90. Returns aggregate KPIs plus the top 20 queries by
    impressions in the date range.

    Required env vars:
      - GA_SERVICE_ACCOUNT_JSON: same service account JSON used for GA4
      - SC_SITE_URL: the Search Console property identifier, e.g.
        'sc-domain:qbixcentre.com' for a domain property.
    """
    ga_json = os.environ.get('GA_SERVICE_ACCOUNT_JSON', '')
    sc_site = os.environ.get('SC_SITE_URL', '')

    if not ga_json or not sc_site:
        return jsonify({
            'ok': False,
            'setup': True,
            'error': 'GA_SERVICE_ACCOUNT_JSON or SC_SITE_URL not configured'
        })

    # Parse days parameter (allow 7, 28, 90; default 28 to match Search Console UI)
    days = request.args.get('days', '28')
    try:
        days_int = int(days)
        if days_int not in (7, 28, 90):
            days_int = 28
    except ValueError:
        days_int = 28

    end_date = datetime_date.today()
    start_date = end_date - timedelta(days=days_int)

    try:
        from googleapiclient.discovery import build
        from google.oauth2 import service_account

        creds_dict = json.loads(ga_json)
        creds = service_account.Credentials.from_service_account_info(
            creds_dict,
            scopes=['https://www.googleapis.com/auth/webmasters.readonly']
        )
        # cache_discovery=False keeps gunicorn workers from fighting over the
        # discovery doc cache file in /tmp.
        service = build('searchconsole', 'v1', credentials=creds, cache_discovery=False)

        # Aggregate totals (no dimensions = single row totaling everything)
        totals_resp = service.searchanalytics().query(
            siteUrl=sc_site,
            body={
                'startDate': start_date.isoformat(),
                'endDate':   end_date.isoformat(),
                'rowLimit':  1,
            }
        ).execute()
        totals_rows = totals_resp.get('rows', [])
        if totals_rows:
            tr = totals_rows[0]
            total_clicks      = int(tr.get('clicks', 0))
            total_impressions = int(tr.get('impressions', 0))
            avg_position      = round(float(tr.get('position', 0)), 1)
        else:
            total_clicks      = 0
            total_impressions = 0
            avg_position      = 0.0

        # Top queries — Search Console API doesn't support orderBy, so we
        # fetch up to 100 (default sort is by clicks desc) and re-sort by
        # impressions client-side, then take top 20.
        queries_resp = service.searchanalytics().query(
            siteUrl=sc_site,
            body={
                'startDate':  start_date.isoformat(),
                'endDate':    end_date.isoformat(),
                'dimensions': ['query'],
                'rowLimit':   100,
            }
        ).execute()
        all_queries = []
        for row in queries_resp.get('rows', []):
            keys = row.get('keys') or ['']
            all_queries.append({
                'query':       keys[0],
                'clicks':      int(row.get('clicks', 0)),
                'impressions': int(row.get('impressions', 0)),
                'ctr':         round(float(row.get('ctr', 0)) * 100, 1),
                'position':    round(float(row.get('position', 0)), 1),
            })
        all_queries.sort(key=lambda q: q['impressions'], reverse=True)
        queries = all_queries[:20]

        return jsonify({
            'ok':                True,
            'total_clicks':      total_clicks,
            'total_impressions': total_impressions,
            'avg_position':      avg_position,
            'queries':           queries,
            'start_date':        start_date.isoformat(),
            'end_date':          end_date.isoformat(),
        })
    except Exception as e:
        # Surface helpful messages for the most common Search Console issues
        msg = str(e)
        if '403' in msg or 'permission' in msg.lower():
            msg = ('Service account does not have access to this Search Console property. '
                   'In Search Console, add the service account email as a user of the '
                   '"' + sc_site + '" property.')
        elif '404' in msg:
            msg = ('Search Console property "' + sc_site + '" not found. Check that '
                   'SC_SITE_URL exactly matches a verified property (use sc-domain: prefix '
                   'for domain properties).')
        return jsonify({'ok': False, 'error': msg})


# ── Bing Webmaster API ───────────────────────────────────────────────────────

@app.route('/admin/api/bingsearch')
@login_required
def get_bing_search():
    """Return Bing Webmaster Tools search analytics.
    Requires env var BING_WMT_API_KEY (from Bing Webmaster Tools > Settings > API Access).
    Accepts ?days=7|28|90. Returns KPIs + top 20 queries by impressions.
    """
    api_key = os.environ.get('BING_WMT_API_KEY', '')
    if not api_key:
        return jsonify({'ok': False, 'setup': True,
                        'error': 'BING_WMT_API_KEY not configured'})

    days = request.args.get('days', '28')
    try:
        days_int = int(days)
        if days_int not in (7, 28, 90):
            days_int = 28
    except ValueError:
        days_int = 28

    end_date   = datetime_date.today()
    start_date = end_date - timedelta(days=days_int)
    site_url   = 'https://www.qbixcentre.com/'

    import urllib.parse
    base = 'https://ssl.bing.com/webmaster/api.svc/json'

    try:
        # ── Keyword stats ─────────────────────────────────────────────────────
        params = urllib.parse.urlencode({
            'apikey':     api_key,
            'siteUrl':    site_url,
            'startDate':  start_date.strftime('%Y-%m-%d'),
            'endDate':    end_date.strftime('%Y-%m-%d'),
        })
        kw_url = f'{base}/GetQueryStats?{params}'
        req = urllib.request.Request(kw_url, headers={'Accept': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                kw_data = json.loads(resp.read().decode())
            print(f"[Bing API] Success — sample: {str(kw_data)[:300]}")
        except urllib.error.HTTPError as he:
            body = he.read().decode('utf-8', errors='replace')
            print(f"[Bing API] HTTP {he.code} error: {body}")
            return jsonify({'ok': False, 'error': f'Bing API HTTP {he.code}: {body[:300]}'})

        queries = []
        total_clicks      = 0
        total_impressions = 0

        rows = kw_data.get('d') or []
        print(f"[Bing API] Row count: {len(rows)}, sample: {str(rows[:2])}")

        # Aggregate rows by query (API returns one row per query per day).
        # Filter by date range in Python since the API may return all historical
        # data regardless of the startDate/endDate parameters passed.
        start_str = start_date.strftime('%Y-%m-%d')
        end_str   = end_date.strftime('%Y-%m-%d')

        query_map = {}
        for row in rows:
            q      = row.get('Query', '')
            if not q:
                continue
            # Bing returns date as '/Date(1737705600000-0800)/' — milliseconds
            # since epoch followed by a timezone offset. Strip the offset and
            # parse just the numeric milliseconds portion.
            row_date = row.get('Date', '') or row.get('date', '')
            if row_date:
                if row_date.startswith('/Date('):
                    try:
                        inner = row_date[6:row_date.index(')')]  # e.g. '1737705600000-0800'
                        # Keep only leading digits (drop +/-offset)
                        import re as _re
                        ts_ms = int(_re.match(r'^-?\d+', inner).group())
                        from datetime import datetime as _dt
                        row_date = _dt.utcfromtimestamp(ts_ms / 1000).strftime('%Y-%m-%d')
                    except Exception:
                        row_date = ''
                if row_date and not (start_str <= row_date <= end_str):
                    continue
            clicks      = int(row.get('Clicks', 0))
            impressions = int(row.get('Impressions', 0))
            position    = float(row.get('AvgImpressionPosition', 0))
            if q not in query_map:
                query_map[q] = {'clicks': 0, 'impressions': 0, 'pos_sum': 0, 'pos_count': 0}
            query_map[q]['clicks']      += clicks
            query_map[q]['impressions'] += impressions
            if position > 0:
                query_map[q]['pos_sum']   += position
                query_map[q]['pos_count'] += 1

        for q, agg in query_map.items():
            avg_pos = round(agg['pos_sum'] / agg['pos_count'], 1) if agg['pos_count'] else 0.0
            ctr     = round((agg['clicks'] / agg['impressions'] * 100) if agg['impressions'] else 0, 1)
            queries.append({
                'query':       q,
                'clicks':      agg['clicks'],
                'impressions': agg['impressions'],
                'ctr':         ctr,
                'position':    avg_pos,
            })
            total_clicks      += agg['clicks']
            total_impressions += agg['impressions']

        queries.sort(key=lambda q: q['impressions'], reverse=True)
        avg_position = (round(sum(q['position'] for q in queries if q['position'] > 0) /
                              max(sum(1 for q in queries if q['position'] > 0), 1), 1)
                        if queries else 0.0)

        return jsonify({
            'ok':                True,
            'total_clicks':      total_clicks,
            'total_impressions': total_impressions,
            'avg_position':      avg_position,
            'queries':           queries[:20],
            'start_date':        start_date.isoformat(),
            'end_date':          end_date.isoformat(),
        })

    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})


# ── Setup route (first run only) ─────────────────────────────────────────────

@app.context_processor
def inject_now():
    return {'now': datetime.now()}


# ══════════════════════════════════════════════════════════════════════════════
# CLOUDINARY — Media Library
# ══════════════════════════════════════════════════════════════════════════════

@app.route('/admin/api/media', methods=['GET'])
@login_required
def media_list():
    """Return all assets in the qbix folder from Cloudinary."""
    if not _cloudinary_available:
        return jsonify({'ok': False, 'error': 'Cloudinary not installed'}), 500
    try:
        result = cloudinary.api.resources(
            type='upload',
            prefix='qbix/',
            max_results=200,
            context=True,
            tags=True
        )
        assets = []
        for r in result.get('resources', []):
            ctx = r.get('context', {}).get('custom', {})
            parts = r['public_id'].split('/')
            folder = parts[1] if len(parts) > 1 else 'general'
            assets.append({
                'public_id': r['public_id'],
                'url':       r['secure_url'],
                'width':     r.get('width', 0),
                'height':    r.get('height', 0),
                'bytes':     r.get('bytes', 0),
                'format':    r.get('format', ''),
                'created':   r.get('created_at', ''),
                'alt':       ctx.get('alt', ''),
                'caption':   ctx.get('caption', ''),
                'folder':    folder,
            })
        assets.sort(key=lambda x: x['created'], reverse=True)
        return jsonify({'ok': True, 'assets': assets})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/admin/api/media/upload', methods=['POST'])
@login_required
def media_upload():
    """Upload an image to Cloudinary. Accepts multipart file or base64 data URI."""
    if not _cloudinary_available:
        return jsonify({'ok': False, 'error': 'Cloudinary not installed'}), 500
    try:
        folder  = request.form.get('folder', 'general')
        alt     = request.form.get('alt', '')
        caption = request.form.get('caption', '')

        ctx_parts = []
        if alt:     ctx_parts.append(f'alt={alt}')
        if caption: ctx_parts.append(f'caption={caption}')
        ctx_str = '|'.join(ctx_parts) if ctx_parts else None

        upload_opts = {
            'folder':          f'qbix/{folder}',
            'use_filename':    True,
            'unique_filename': True,
            'overwrite':       False,
            'resource_type':   'image',
            'format':          'webp',
            'transformation':  [{'quality': 'auto', 'fetch_format': 'webp'}],
        }
        if ctx_str:
            upload_opts['context'] = ctx_str

        if 'file' in request.files:
            f = request.files['file']
            result = cloudinary.uploader.upload(f, **upload_opts)
        elif request.is_json and request.json.get('data'):
            j = request.json
            alt     = j.get('alt', alt)
            caption = j.get('caption', caption)
            folder  = j.get('folder', folder)
            upload_opts['folder'] = f'qbix/{folder}'
            ctx_parts = []
            if alt:     ctx_parts.append(f'alt={alt}')
            if caption: ctx_parts.append(f'caption={caption}')
            if ctx_parts:
                upload_opts['context'] = '|'.join(ctx_parts)
            result = cloudinary.uploader.upload(j['data'], **upload_opts)
        else:
            return jsonify({'ok': False, 'error': 'No file provided'}), 400

        ctx = result.get('context', {}).get('custom', {})
        return jsonify({
            'ok':        True,
            'public_id': result['public_id'],
            'url':       result['secure_url'],
            'width':     result.get('width', 0),
            'height':    result.get('height', 0),
            'bytes':     result.get('bytes', 0),
            'format':    result.get('format', 'webp'),
            'alt':       ctx.get('alt', alt),
            'caption':   ctx.get('caption', caption),
            'folder':    folder,
        })
    except Exception as e:
        import traceback
        return jsonify({'ok': False, 'error': str(e), 'detail': traceback.format_exc()[-400:]}), 500


@app.route('/admin/api/media/update', methods=['POST'])
@login_required
def media_update():
    """Update alt text and caption for a Cloudinary asset."""
    if not _cloudinary_available:
        return jsonify({'ok': False, 'error': 'Cloudinary not installed'}), 500
    try:
        public_id = request.json.get('public_id', '')
        alt       = request.json.get('alt', '')
        caption   = request.json.get('caption', '')
        ctx_parts = []
        if alt:     ctx_parts.append(f'alt={alt}')
        if caption: ctx_parts.append(f'caption={caption}')
        ctx_str = '|'.join(ctx_parts) if ctx_parts else 'alt='
        cloudinary.uploader.explicit(public_id, type='upload', context=ctx_str)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/admin/api/media/delete', methods=['POST'])
@login_required
def media_delete():
    """Permanently delete a Cloudinary asset."""
    if not _cloudinary_available:
        return jsonify({'ok': False, 'error': 'Cloudinary not installed'}), 500
    try:
        public_id = request.json.get('public_id', '')
        if not public_id:
            return jsonify({'ok': False, 'error': 'public_id required'}), 400
        cloudinary.uploader.destroy(public_id)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/admin/api/media/suggest-alt', methods=['POST'])
@login_required
def media_suggest_alt():
    """
    Use Claude to suggest alt text for a newly uploaded photo.
    Accepts: { url, public_id, context_type ('office'|'news'), office_info{}, draft_subject, draft_body, seo_keywords[] }
    Returns: { ok, suggested_alt, suggested_caption }
    """
    if not ANTHROPIC_API_KEY:
        return jsonify({'ok': False, 'error': 'Anthropic API key not configured'}), 400
    try:
        import urllib.request as _ureq
        import json as _json
        import re as _re

        body        = request.json or {}
        ctx_type    = body.get('context_type', 'office')   # 'office' or 'news'
        office_info = body.get('office_info', {})           # {num, sqft, dormer, description, status}
        subject     = body.get('draft_subject', '')
        draft_body  = body.get('draft_body', '')
        seo_kws     = body.get('seo_keywords', [])

        kw_str = ', '.join(seo_kws[:5]) if seo_kws else 'north Macon office space, Northside Crossing, private office Macon GA'

        if ctx_type == 'office':
            num   = office_info.get('num', '')
            sqft  = office_info.get('sqft', '')
            dormer = office_info.get('dormer', '')
            desc  = office_info.get('description', '')
            status = office_info.get('status', 'Vacant')
            size_str = f'{sqft} sq ft' if sqft else ''
            if dormer: size_str += f' + {dormer} sq ft dormer'
            prompt = (
                f'Write a concise, SEO-optimised alt text (max 125 characters) for a photo of Office {num} '
                f'at Qbix Centre, a professional coworking space at 500A Northside Crossing in north Macon, GA. '
                + (f'Office size: {size_str}. ' if size_str else '')
                + (f'Description: {desc}. ' if desc else '')
                + f'Status: {status}. '
                f'Naturally include 1-2 of these SEO keywords where they fit: {kw_str}. '
                f'Also write a short caption (max 80 characters) for use under the photo. '
                f'Return ONLY valid JSON: {{"alt": "...", "caption": "..."}} — no markdown, no extra text.'
            )
        else:  # news
            clean = _re.sub(r'<[^>]+>', ' ', draft_body)
            clean = _re.sub(r'\s+', ' ', clean).strip()[:800]
            prompt = (
                f'Write a concise, SEO-optimised alt text (max 125 characters) for a photo used in a '
                f'Qbix Centre newsletter post. '
                f'Post subject: "{subject}". '
                + (f'Post content summary: {clean[:400]}. ' if clean else '')
                + f'Qbix Centre is a professional coworking space in north Macon GA at Northside Crossing. '
                f'Naturally include 1-2 of these SEO keywords: {kw_str}. '
                f'Also write a short caption (max 80 characters). '
                f'Return ONLY valid JSON: {{"alt": "...", "caption": "..."}} — no markdown, no extra text.'
            )

        payload = {
            'model': 'claude-haiku-4-5-20251001',
            'max_tokens': 200,
            'messages': [{'role': 'user', 'content': prompt}]
        }
        req = _ureq.Request(
            'https://api.anthropic.com/v1/messages',
            data=_json.dumps(payload).encode(),
            headers={'Content-Type': 'application/json', 'x-api-key': ANTHROPIC_API_KEY, 'anthropic-version': '2023-06-01'}
        )
        with _ureq.urlopen(req, timeout=20) as resp:
            result = _json.loads(resp.read())
            raw = result['content'][0]['text'].strip()
            raw = raw.replace('```json','').replace('```','').strip()
            parsed = _json.loads(raw)
            return jsonify({'ok': True, 'suggested_alt': parsed.get('alt',''), 'suggested_caption': parsed.get('caption','')})

    except Exception as e:
        import traceback
        return jsonify({'ok': False, 'error': str(e), 'detail': traceback.format_exc()[-300:]}), 500


@app.route('/admin/api/media/update-news-alt', methods=['POST'])
@login_required
def update_news_alt():
    """
    One-shot: update alt text + caption on all news post photos in Cloudinary.
    Reads posts from DB, matches to the provided alt_map, updates Cloudinary metadata.
    """
    if not _cloudinary_available:
        return jsonify({'ok': False, 'error': 'Cloudinary not installed'}), 500
    try:
        alt_map = request.json.get('alt_map', {})
        data    = get_db()
        updated = 0
        errors  = []

        for post in data.get('newsletter', []):
            subject = post.get('subject', '')
            mapping = alt_map.get(subject)
            if not mapping:
                continue

            hero_alt   = mapping.get('heroAlt', '')
            caption    = mapping.get('caption', '')
            gallery_alts = mapping.get('galleryAlts', [])

            # Hero photo
            hero = post.get('heroPhoto')
            if hero and isinstance(hero, dict) and hero.get('public_id'):
                try:
                    ctx = f'alt={hero_alt}'
                    if caption:
                        ctx += f'|caption={caption}'
                    cloudinary.uploader.explicit(hero['public_id'], type='upload', context=ctx)
                    hero['alt'] = hero_alt
                    updated += 1
                except Exception as e:
                    errors.append(f'{subject} hero: {str(e)[:100]}')

            # Gallery photos
            gallery = post.get('galleryPhotos', [])
            for i, photo in enumerate(gallery):
                if not (isinstance(photo, dict) and photo.get('public_id')):
                    continue
                alt = gallery_alts[i] if i < len(gallery_alts) else hero_alt
                try:
                    ctx = f'alt={alt}'
                    if caption:
                        ctx += f'|caption={caption}'
                    cloudinary.uploader.explicit(photo['public_id'], type='upload', context=ctx)
                    photo['alt'] = alt
                    updated += 1
                except Exception as e:
                    errors.append(f'{subject} gallery[{i}]: {str(e)[:100]}')

        save_data(data)
        return jsonify({
            'ok': True,
            'updated': updated,
            'errors': errors,
            'message': f'{updated} news photos updated in Cloudinary. {len(errors)} errors.'
        })
    except Exception as e:
        import traceback
        return jsonify({'ok': False, 'error': str(e), 'detail': traceback.format_exc()[-400:]}), 500


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 8765))
    app.run(host='0.0.0.0', port=port, debug=False)
