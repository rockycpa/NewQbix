# Qbix Centre — CLAUDE.md 

Codebase guide for AI-assisted development. Update this file whenever significant changes are made.

## Project Overview

**Qbix Centre** is a coworking space in Macon, GA (500A Northside Crossing, 31210). This repo is the complete web application — public website + member-facing booking + admin management dashboard — built with Flask and deployed on Railway.

- **Live site:** https://www.qbixcentre.com
- **Deployment:** Railway (auto-deploys from GitHub `main` branch)
- **Database:** PostgreSQL on Railway
- **Image hosting:** Cloudinary
- **SMS:** Twilio (used for booking verification codes and member notifications)
- **AI:** Anthropic API (newsletter generation, social posts, agreement drafting)

---

## Tech Stack

| Layer | Technology |
|---|---|
| Backend | Python / Flask 3.0 |
| Database | PostgreSQL via psycopg2 |
| Frontend | Vanilla JS + CSS (no framework) — single-file templates |
| Hosting | Railway |
| Images | Cloudinary |
| SMS | Twilio |
| AI | Anthropic Claude API |
| Analytics | Google Analytics 4 + Google Search Console API + Microsoft Clarity |
| SEO | IndexNow (Bing), sitemap.xml, structured data (LocalBusiness) |

---

## File Structure

```
NewQbix/
├── app.py                        # Entire Flask backend (~4000+ lines)
├── qbo_sync.py                   # QuickBooks Online OAuth + report sync (stdlib urllib only)
├── requirements.txt              # Python dependencies
├── Procfile                      # Railway: gunicorn app:app
├── railway.toml                  # Railway config
├── .env.example                  # Environment variable template
├── qbix_data.json                # Fallback data (used before DB is seeded)
├── static/
│   └── img/
│       ├── favicon.svg
│       └── logo.jpg
└── templates/
    ├── base.html                 # Shared layout for all public pages
    ├── admin/
    │   ├── dashboard.html        # Main admin SPA (~5000+ lines, all-in-one)
    │   ├── bookings.html         # Admin bookings view
    │   ├── login.html            # Admin login page
    │   ├── 2fa.html              # Admin 2FA page
    │   ├── edit_document.html    # House rules / agreement editor
    │   └── setup.html            # First-run setup
    └── public/
        ├── home.html             # Homepage
        ├── offices.html          # Office listings
        ├── office_detail.html    # Individual office page
        ├── memberships.html      # Membership plans
        ├── amenities.html        # Amenities (redirects to /#amenities)
        ├── contact.html          # Contact form
        ├── privacy.html          # Privacy policy
        ├── guidelines.html       # House rules (public)
        ├── news.html             # News/blog index
        ├── news_post.html        # Individual news post
        ├── book_home.html        # Booking sign-in (phone verification)
        ├── book_calendar.html    # Booking calendar (member only, noindex)
        ├── onboard_home.html     # Onboarding landing
        ├── onboard.html          # Onboarding form (noindex)
        ├── onboard_expired.html  # Expired onboarding link
        └── sms_optin.html        # SMS opt-in disclosure
```

---

## Environment Variables

All secrets are set in Railway's environment (never committed). See `.env.example` for the full list. Key variables:

| Variable | Purpose |
|---|---|
| `SECRET_KEY` | Flask session signing |
| `DATABASE_URL` | PostgreSQL connection string (set by Railway) |
| `ADMIN_EMAIL` | Bootstrap admin email |
| `ADMIN_PHONE` | Bootstrap admin phone (first-run only) |
| `APP_URL` | Full URL e.g. `https://www.qbixcentre.com` |
| `ANTHROPIC_API_KEY` | Claude AI for newsletter/agreement generation |
| `GA_MEASUREMENT_ID` | Google Analytics 4 ID (G-XXXXXXX) |
| `TWILIO_ACCOUNT_SID` | Twilio SMS |
| `TWILIO_AUTH_TOKEN` | Twilio SMS |
| `TWILIO_PHONE_NUMBER` | Twilio sender number |
| `CLOUDINARY_CLOUD_NAME` | Image hosting |
| `CLOUDINARY_API_KEY` | Image hosting |
| `CLOUDINARY_API_SECRET` | Image hosting |
| `GA_PROPERTY_ID` | Google Search Console / Analytics Data API |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Google service account (base64-encoded JSON) |
| `BING_WMT_API_KEY` | Bing Webmaster Tools API |
| `QBO_CLIENT_ID` / `QBO_CLIENT_SECRET` | Intuit developer app keys for the QuickBooks Online sync |
| `QBO_ENVIRONMENT` | `production` (default) or `sandbox` |
| `QBO_REDIRECT_URI` | Optional; defaults to `APP_URL` + `/admin/qbo/callback` (must match the Intuit app) |
| `FIN_YEAR_START_MONTH` | First month of the company's fiscal year for statements (default `1` = January) |
| `TOTP_SECRET` | Admin 2FA (pyotp) |

---

## Key Architecture Decisions

### Single-file admin SPA
`templates/admin/dashboard.html` is a ~5000-line self-contained single-page app. All admin UI tabs (Members, Offices, Bookings, Marketing, Website, Media, etc.) are rendered client-side by JavaScript that fetches data from `/admin/api/*` endpoints. This avoids page reloads and keeps deployment simple.

### No `requests` library — use `urllib.request`
`requests` is not installed. All outbound HTTP calls (IndexNow pings, Bing API, etc.) use `urllib.request` / `urllib.parse` from the standard library.

### PostgreSQL as primary store
All mutable data (members, offices, bookings, news posts, contact messages, settings) lives in PostgreSQL. `qbix_data.json` is a legacy fallback only.

### Admin auth: Phone + SMS 2FA
Admin login uses phone number + SMS verification code (via Twilio) rather than username/password. TOTP (pyotp) is also supported as a second factor. No admin passwords exist.

### Member booking auth: Phone OTP
Members authenticate for booking via a 6-digit SMS code sent to their registered phone. Tokens are stored in the DB with expiry.

### Background threads for non-blocking work
Long-running tasks (IndexNow pings, scheduled newsletter publishing) are dispatched in daemon threads so they don't block the HTTP response.

---

## Public Routes

| Route | Description | Notes |
|---|---|---|
| `/` | Homepage | |
| `/offices` | Office listings | |
| `/offices/<id>` | Office detail page | |
| `/memberships` | Membership plans | |
| `/amenities` | Redirects to `/#amenities` | Not in sitemap |
| `/contact` | Contact form (GET + POST) | |
| `/privacy` | Privacy policy | |
| `/guidelines` | House rules (public) | |
| `/news` | News index | |
| `/news/<post_id>` | Individual post | |
| `/book` | Booking sign-in | |
| `/book/calendar` | Booking calendar | `noindex` |
| `/book/request-code` | POST: send SMS code | |
| `/book/verify` | POST: verify code → token | |
| `/book/slots` | GET: available slots | |
| `/book/create` | POST: create booking | |
| `/book/cancel` | POST: cancel booking | |
| `/book/my-bookings` | Member booking history | |
| `/onboard` | Onboarding landing | |
| `/onboard/<token>` | Onboarding form | `noindex` |
| `/sms-optin` | SMS opt-in page | |
| `/sitemap.xml` | XML sitemap | |
| `/robots.txt` | Robots file | |
| `/12a5fb7e1c2143cd93db267462ec654c.txt` | IndexNow key file | |

---

## Admin Routes

All require login (`@login_required`).

| Route | Description |
|---|---|
| `/admin` | Dashboard (SPA) |
| `/admin/login` | Login page |
| `/admin/2fa` | 2FA verification |
| `/admin/logout` | Logout |
| `/admin/bookings` | Bookings management |
| `/admin/edit/house-rules` | Edit house rules document |
| `/admin/edit/agreement` | Edit membership agreement |
| `/admin/api/data` | GET all DB data (members, offices, etc.) |
| `/admin/api/save` | POST save data changes |
| `/admin/api/backup` | GET download JSON backup |
| `/admin/api/analytics` | GET Google Analytics data |
| `/admin/api/searchconsole` | GET Google Search Console data |
| `/admin/api/bingsearch` | GET Bing Webmaster search queries |
| `/admin/api/indexnow-ping` | POST ping Bing IndexNow |
| `/admin/api/generate-newsletter` | POST AI newsletter draft |
| `/admin/api/publish-newsletter` | POST publish post + ping IndexNow |
| `/admin/api/generate-social-posts` | POST AI social copy |
| `/admin/api/generate-agreement/<id>` | GET member agreement PDF |
| `/admin/api/generate-sample-agreement` | POST sample agreement for a prospect (SAMPLE watermark, saves nothing) |
| `/admin/api/onboard-link` | POST create onboarding link |
| `/admin/api/send-monthly-usage` | POST email usage report |
| `/admin/api/media` | GET media library |
| `/admin/api/media/upload` | POST upload to Cloudinary |
| `/admin/financial-statements` | Drillable balance sheet + income statement (standalone page) |
| `/admin/api/financials` | GET stored statements + QuickBooks status / POST upload a statements JSON snapshot |
| `/admin/qbo/connect`, `/admin/qbo/callback` | QuickBooks OAuth connect flow (state-checked) |
| `/admin/api/financials/sync` | POST pull statements from QuickBooks and store them |
| `/admin/api/financials/transactions` | GET General Ledger lines for one account + date range (live drill-down) |
| `/admin/api/qbo/disconnect` | POST revoke QuickBooks tokens |

---

## SEO & Analytics

### Google
- **GA4:** Script in `base.html` `<head>`, controlled by `GA_MEASUREMENT_ID` env var
- **Search Console:** Data API called from `/admin/api/searchconsole` using service account
- **Structured data:** LocalBusiness JSON-LD on homepage only

### Bing
- **IndexNow key:** `12a5fb7e1c2143cd93db267462ec654c` (served at `/<key>.txt` route)
- **IndexNow pings:** Auto-triggered on newsletter publish; manual "Ping Bing" button on admin Marketing page
- **Bing Webmaster API:** `/admin/api/bingsearch` calls `GetQueryStats` endpoint with `BING_WMT_API_KEY`
- **Sitemap:** `/sitemap.xml` includes home, offices, memberships, contact, privacy, guidelines, news, /news/* posts

### Microsoft Clarity
- **Project ID:** `56b3xzile9`
- Script in `base.html` `<head>` (loads on all public pages)
- Admin dashboard does NOT extend `base.html` so staff sessions are not tracked

### noindex pages
These pages intentionally have `noindex, nofollow`:
- `/book/calendar` (member-only booking)
- `/onboard` and `/onboard/<token>` (private onboarding links)

---

## JavaScript Utilities (dashboard.html)

Key helper functions defined in the admin dashboard:

| Function | Purpose |
|---|---|
| `fmtPhone(p)` | Format 10-digit number as `(478) 394-0417` |
| `esc(s)` | HTML-escape a string |
| `toast(msg, col, dur)` | Show toast notification |
| `openMemberMo(id)` | Open member detail modal (view + edit mode) |
| `renderContactMessages()` | Render contact form submissions |
| `loadBingSearch()` / `setBingDays()` | Bing search query widget |
| `pingIndexNow()` | Trigger IndexNow ping from admin UI |

---

## Deployment

1. Push to `main` branch on GitHub
2. Railway auto-deploys (takes ~2 minutes)
3. No build step — Railway runs `gunicorn app:app` per Procfile
4. Environment variables are set in Railway dashboard (never in code)

### Python packages note
Do NOT add `requests` to requirements — use `urllib.request` instead. All current HTTP calls use stdlib.

---

## Recent Work (May 2026)

- **Email (Microsoft 365 SMTP):** Replaced `send_email` stub with real implementation using `smtplib` + STARTTLS to `smtp.office365.com:587`. Credentials: `SMTP_EMAIL` / `SMTP_PASSWORD` env vars. Async helper `send_email_async` wraps sends in daemon threads so HTTP responses are never blocked. Four active email flows:
  - **Contact form:** Admin alert to `ADMIN_EMAIL` (full message detail table) + auto-reply to submitter
  - **Booking confirmation:** Formatted confirmation email to occupant after successful booking
  - **Onboarding link:** Email to prospect when admin generates an onboard link
  - **Onboarding complete:** Welcome email to new member + admin notification on form submission
  - **Newsletter:** Bulk email to all Active members on publish (background thread)
- **Notify tab Quill rich text editor:** Replaced plain `<textarea>` with Quill 1.3.7 editor (already loaded in dashboard.html). `sendEmailViaApp()` reads `notifyQuill.root.innerHTML` and passes through `_quillHtmlToEmailHtml()` for inline CSS. `loadTemplate()` uses `dangerouslyPasteHTML()`. `saveTemplate()` saves `notifyQuill.root.innerHTML`. Preview renders HTML with merge fields applied. HTML detection in `notify_send` (server-side) skips plain-text conversion when body contains HTML tags.
- **Notify tab error handling:** Wrapped `notify_send` in `_notify_send_inner()` with outer try/except to guarantee JSON responses on unhandled exceptions. JS fetch split into separate try/catch for JSON parse with specific "Server error (status NNN)" toast instead of misleading "Network error".
- **Notify tab email templates:** Templates stored in `DB.templates` (part of main JSON store). Default templates seeded in `DEFAULT_DATA` (Power Outage, Monthly Dues Reminder, Building Maintenance, General Notice, Welcome Email). Backfill in `load_data()` adds any missing default templates to existing DBs. Template chips show a delete ✕ button; clicking a template loads its name into the save field so edits can be saved back under the same name.
- **Memberships page — editable content via admin:** New "Memberships" tab in admin dashboard (nav button + `page-memberships` div). Fields: Hero Subtext, Section Heading, Body Text (Quill rich text editor). Saved to `DB.pageContent` under keys `mbr-hero-sub`, `mbr-cs-heading`, `mbr-cs-body`. Admin JS: `mbrBodyQuill`, `buildMembershipsPage()`, `saveMembershipsContent()`.
- **Memberships page — Jinja2 smart-quote bug fix:** Template previously used `{{ page_content.get('mbr-cs-heading') or 'Coming Soon' }}` where `'` was a Unicode RIGHT SINGLE QUOTATION MARK (U+2019), causing `jinja2.exceptions.TemplateSyntaxError`. Fix: route pre-computes all values in Python (`mbr_heading`, `mbr_body`, `mbr_hero_sub`) and template uses simple `{{ mbr_heading }}` variables with no string literals inside `{{ }}`. **Never use curly/smart quotes inside Jinja2 `{{ }}` expressions.**
- **Memberships route:** `memberships()` wraps `get_db()` in try/except so a DB failure returns the page with empty content rather than a 500. Passes `canonical_url` and `ga_id`.
- **MS Clarity link in Marketing tab:** Added "MS Clarity ↗" anchor next to Bing Webmaster Tools link (no API integration — Clarity has no public data API).
- **Bing SEO optimization:** IndexNow setup, unique meta descriptions on all pages, intentional noindex on member-only pages, Bing Search Queries widget in admin Marketing tab. Removed debug fields (`_debug_sample_row`, `_debug_row_count`) from Bing search API response.
- **Microsoft Clarity:** Added to `base.html` `<head>` (project `wp0905qqxv`)
- **Admin member view:** Emergency contacts now visible in view mode (not just edit mode); phone numbers formatted with `fmtPhone()`
- **Contact messages:** Phone numbers formatted with `fmtPhone()` in the contact messages list
- **Book page title:** Fixed hardcoded short title to use `page_title` variable for proper Bing SEO
- **DKIM:** Enabled for qbixcentre.com via Microsoft 365 security portal after adding two CNAME records to GoDaddy DNS. Emails now cryptographically signed; deliverability confirmed (Gmail inbox, Hotmail junk expected for new domain reputation).

## Booking: occupant ↔ member link (Oct 2026)

- `/book/calendar` finds the member account by an **exact name match** on `occupant.company`. A mismatch used to silently bounce the occupant back to sign-in after a valid code.
- `/book/request-code` now checks the link first, returns a "call us" error, and logs `[BOOK] ... no matching member account` to Railway. `/book/calendar` logs `[BOOK] Calendar bounce` if it still happens.
- Admin: occupant form flags a company with no active member match (warning + confirm on save); Occupants list shows "⚠ no member match"; renaming a member cascades the new name to `occupants.company`, `offices.member` and `bookings.parentMember`.

## Sample agreement (Nov 2026)

- Members tab → **Create Sample Agreement** opens a form (prospect name/email/phone, one or more offices with editable dues, start date, deposit, auto-calculated editable proration, waive setup fee / background check). Generates the agreement in a new tab with "SAMPLE / NOT FOR SIGNATURE" on every printed page; Print / Save as PDF as usual.
- `generate_agreement` and `generate_sample_agreement` both call `_render_agreement_html(data, member, member_offices, waive_setup_fee, waive_bg, sample=False)`, so agreement wording lives in one place. The helper never writes to the DB; only the real route stamps `agreementSent` and saves.

## Financial statements (Nov 2026)

- Admin nav → **Financial Statements** is a dashboard tab (`page-financials`) that loads `/admin/financial-statements?embed=1` in an iframe, so the user stays inside the admin. The same template still works standalone at `/admin/financial-statements`. QuickBooks OAuth leaves the frame (`target="_top"`) and the callback returns to `/admin?page=financials&qbo=<status>`, which reopens the tab.
- **Live QuickBooks sync** (`qbo_sync.py`): the page shows Connect / Sync now / Disconnect. Connecting runs Intuit OAuth (scope `com.intuit.quickbooks.accounting`); tokens live in table `qbix_qbo_tokens` and refresh automatically (refresh tokens rotate; reconnect if unused ~100 days). A sync pulls the Balance Sheet (by month, fiscal YTD), Profit and Loss (by month, YTD and prior full year) and stores the result. The page auto-syncs on open when the last sync is older than 6 hours.
- **Drill-down:** balance sheet → month-end trend per account → that month's transactions; income statement → per-account monthly amounts → transactions for the period (General Ledger report, fetched live).
- **Fiscal year:** statements use `FIN_YEAR_START_MONTH` (default January). If QuickBooks' own fiscal-year setting differs (RoseAn's is set to August), Retained Earnings / Net Income are restated so Net Income is calendar YTD; total equity is unchanged and the page shows a note. Fixing the setting in QuickBooks removes the note.
- **Financial data is never committed (this repo is public).** Statements are stored in table `qbix_financials` (one row per company, JSONB), separate from `qbix_store`, so they are not in `/admin/api/data` or backups. The **Upload data** button remains as a manual fallback using the same JSON shape.
- JSON shape: `{company, basis, fiscalYearStart, source, live?, syncedAt?, note?, balanceSheet: {periods: [month-end ISO dates], tree: [{label, id?, values[], children?}]}, incomeStatements: [{id, label, start, end, netIncome, sections: [{label, amount, children: [{label, id?, amount, values?, own?, children?}]}], monthly: {months[], Income[], "Operating Expenses"[], "Other Expenses"[], "Net Income"[]}}]}`.

## New Member Setup wizard (Nov 2026)

Members → **✨ New Member Setup** (`openNewMemberSetup()` in dashboard.html, `nms*` functions, `#nms-modal`). Four steps: Member → Occupants → Offices & Dues → Review. Records are linked by name, so the wizard sets the links itself: `occupant.company` = member name, and every office an occupant is placed in gets `office.member` = member name, `status='Occupied'`, `tenantStart` = member start. The first occupant is prefilled from the member contact. Deposit defaults to one month's net dues and proration to the partial first month (both editable). Member and occupants save as Pending. It can also finish a Pending member created by the onboarding form instead of duplicating it. When done, it opens the agreement review.
Related: `markAgreementSigned` now also flips that member's Pending occupants to Active. Saving an occupant into an office with no member offers to link the office to the occupant's company.

## Payment method: bank draft or credit card (Nov 2026)

`member.paymentMethod` is `'bank'` (default) or `'card'`, set on the member form, the New Member Setup wizard, or the agreement review screen (which passes `?payment=` to `/admin/api/generate-agreement/<id>` and saves it on the member). The sample agreement has a "Pays by credit card" checkbox. `CARD_FEE_PCT` (app.py and dashboard.html, currently 2.9) is the processing fee passed on to card payers. For card payers, `_render_agreement_html` adds the fee to the summary, rewords the body's "via auto-draft through Bill.com" sentence, and swaps the Auto-Draft page (with bank account/routing fields) for a Credit Card Payment Authorization page (BILL's example authorization with "bank accounts" changed to credit card(s); the amount is generic, i.e. all amounts due under the Membership Agreement plus the fee). Card numbers are never collected on paper; they are entered on the BILL site.

## Contact form spam guards (Dec 2026)

`contact_submit` silently drops spam (the sender still sees the normal thank-you) and logs `[CONTACT] dropped: <reason>` to Railway. In order: honeypot field `website` filled; missing/forged `_ft` token; submitted under 3 s after page load; empty name or message, or malformed email; phone not 10 digits. `_ft` is signed server-side in `GET /contact` with `serializer` (salt `contact-form`, so it depends on `SECRET_KEY` being set and shared by both gunicorn workers) and carries the page-load time; it replaced the old JS `Date.now()` `_t` field, which bots skipped by not sending it. A token older than 7 days gets a visible "form expired, please resend" message instead of a silent drop.

## Login protection (Dec 2026)

After repeated admin and booking codes were requested for the admin's cell overnight, `/admin/login`, `/admin/2fa`, `/book/request-code` and `/book/verify` were hardened. Counters live in table `qbix_auth_events (key, created_at)` (created in `init_db` and lazily by `_auth_event`), **not** in the `qbix_store` blob, so attack traffic never rewrites the main data. Checks fail open (log and allow) if the DB is unreachable.

- **Code sends:** per phone and purpose, max `CODE_SENDS_PER_MINUTE` (1) and `CODE_SENDS_PER_HOUR` (5); per visitor IP, `CODE_SENDS_PER_IP_HOUR` (20) across admin + booking. Checked before the phone lookup, so a blocked request sends nothing and reveals nothing.
- **Wrong codes:** `MAX_WRONG_CODES` (5) per code; then the code is dead and a new one must be requested. Codes compared with `secrets.compare_digest`.
- **No admin-phone leak:** a non-admin phone on `/admin/login` gets the same redirect to the code page (session flag `admin_2fa_decoy`), no SMS, and no code is ever accepted.
- **Visitor IP:** `_client_ip()` uses `X-Real-IP` (Railway's edge overwrites it; X-Forwarded-For can contain proxy hops).
- **Log lines (Railway):** `[AUTH] admin code sent`, `[AUTH] admin LOGIN OK`, `[AUTH] admin wrong code #n`, `[AUTH] admin login attempt for non-admin phone`, `[AUTH] ... code request BLOCKED`, `[AUTH] book code sent`, `[AUTH] book sign-in OK`. Each includes the phone's last 4 digits and the IP.
- `/book/verify` no longer calls `save_data` for unknown session ids.

## Emergency sign-in pause (Dec 2026)

`AUTH_PAUSED` (a `before_request` guard above `/book/request-code`) blocks `/admin/login` POST, `/admin/2fa`, `/book/request-code` and `/book/verify`: no codes sent or accepted, refusals logged as `[AUTH] paused: ...`. Already signed-in sessions keep working. It is **on by default**; set Railway variable `AUTH_PAUSED=0` (or change the default in code) to turn sign-ins back on.

## Contact alerts pause (Dec 2026)

`CONTACT_ALERTS_PAUSED` (near `CONTACT_FORM_SALT`): contact messages are still saved for the dashboard, but no admin SMS, admin email or submitter auto-reply is sent; logged as `[CONTACT] saved, alerts paused`. **On by default**; set Railway variable `CONTACT_ALERTS_PAUSED=0` to turn alerts back on.

## Pending / To-Do

- **DMARC record:** Add TXT record `_dmarc.qbixcentre.com` → `v=DMARC1; p=none; rua=mailto:info@qbixcentre.com` in GoDaddy DNS (improves email deliverability).
- **Duplicate M365 subscription:** A second Microsoft 365 Business Basic subscription was accidentally created. Cancel the duplicate once billing is confirmed stable.
