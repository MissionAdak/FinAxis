import os
import re
import csv
import io
import json
import math
import time
import calendar
import secrets
import smtplib
from email.message import EmailMessage
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, quote
import urllib.request
from itsdangerous import URLSafeTimedSerializer, SignatureExpired, BadTimeSignature
from flask import Flask, render_template, redirect, url_for, request, flash, session, Response, jsonify
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError
from models import (
    db, User, Transaction, BudgetCategory, Account, Investment,
    PortfolioHistory, Goal, GoalTransaction, Notification,
    RecurringBill, Loan, FxRateCache
)

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'finaxis-secure-production-key-2024')
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('SQLALCHEMY_DATABASE_URI', 'sqlite:///users.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
IS_PRODUCTION = (os.environ.get('FLASK_ENV') == 'production') or bool(os.environ.get('RENDER'))
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
if IS_PRODUCTION:
    app.config['SESSION_COOKIE_SECURE'] = True
app.config['PERMANENT_SESSION_LIFETIME'] = 2592000

db.init_app(app)

reset_serializer = URLSafeTimedSerializer(app.config['SECRET_KEY'])
failed_login_attempts = {}
_SCHEMA_MIGRATED = False


def _migrate_table_columns(table_name, migrations):
    cols_rows = db.session.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    if not cols_rows:
        return False
    col_names = {row[1] for row in cols_rows}
    for col_name, col_def in migrations:
        if col_name not in col_names:
            db.session.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}"))
            db.session.commit()
    return True


def _seed_fx_rate_cache():
    existing_codes = {r.currency_code for r in FxRateCache.query.all()}
    added = False
    for code, rate in FALLBACK_FX_RATES.items():
        if code not in existing_codes:
            db.session.add(FxRateCache(currency_code=code, rate_from_usd=float(rate)))
            added = True
    if added:
        db.session.commit()


PERF_INDEX_STATEMENTS = (
    "CREATE INDEX IF NOT EXISTS idx_txn_user_type_date ON transactions (user_id, txn_type, date)",
    "CREATE INDEX IF NOT EXISTS idx_txn_user_date ON transactions (user_id, date)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_txn_idempotency_key ON transactions (idempotency_key)",
    "CREATE INDEX IF NOT EXISTS idx_budget_user_period ON budget_categories (user_id, period)",
    "CREATE INDEX IF NOT EXISTS idx_notif_user_read ON notifications (user_id, is_read)",
    "CREATE INDEX IF NOT EXISTS idx_notif_user_dedup ON notifications (user_id, dedup_key)",
    "CREATE INDEX IF NOT EXISTS idx_users_quick_capture_token ON users (quick_capture_token)",
)


def _ensure_performance_indexes():
    for stmt in PERF_INDEX_STATEMENTS:
        db.session.execute(text(stmt))
    db.session.commit()


def ensure_schema_migrations():
    global _SCHEMA_MIGRATED
    if _SCHEMA_MIGRATED:
        return
    try:
        user_migrations = [
            ('cibil_override', 'INTEGER'),
            ('alert_budget_enabled', SQL_BOOL_DEFAULT_1),
            ('alert_anomaly_enabled', SQL_BOOL_DEFAULT_1),
            ('alert_goal_enabled', SQL_BOOL_DEFAULT_1),
            ('alert_investment_enabled', SQL_BOOL_DEFAULT_1),
            ('quick_capture_token', 'VARCHAR(64)'),
            ('default_quick_account_id', 'INTEGER'),
            ('auto_budget_small_expenses', SQL_BOOL_DEFAULT_1),
        ]
        if not _migrate_table_columns('users', user_migrations):
            return
        _migrate_table_columns('transactions', [
            ('to_account_id', 'INTEGER'),
            ('idempotency_key', 'VARCHAR(80)'),
        ])
        for pref_col in (
            'alert_budget_enabled', 'alert_anomaly_enabled', 'alert_goal_enabled',
            'alert_investment_enabled', 'auto_budget_small_expenses'
        ):
            db.session.execute(text(f"UPDATE users SET {pref_col} = 1 WHERE {pref_col} IS NULL"))
        db.session.execute(
            text("UPDATE users SET business_name = :new_name WHERE business_name = :old_name"),
            {'new_name': 'FinAxis Enterprise Holdings', 'old_name': 'FinSight Enterprise Holdings'}
        )
        db.session.commit()
        for model_cls in (Notification, RecurringBill, Loan, FxRateCache):
            model_cls.__table__.create(db.engine, checkfirst=True)
        _ensure_performance_indexes()
        _seed_fx_rate_cache()
        _SCHEMA_MIGRATED = True
    except Exception:
        db.session.rollback()

SQL_BOOL_DEFAULT_1 = 'BOOLEAN DEFAULT 1'
PAY_CREDIT_CARD = 'Credit Card'
PAY_BANK_TRANSFER = 'Bank Transfer'
ASSET_MUTUAL_FUND = 'Mutual Fund'
CAT_SAVINGS_GOALS = 'Savings & Goals'
CAT_CAFE_COFFEE = 'Cafe & Coffee'
CAT_FOOD_DINING = 'Food & Dining'
CAT_SNACKS_STREET = 'Snacks & Street Food'
CAT_LOCAL_COMMUTE = 'Local Commute & Auto'
CAT_FREELANCE = 'Freelance / Consulting'
CAT_LOAN_EMI = 'Loan & EMI'
HTTP_NOT_FOUND = 'Not Found'
LBL_INV_PORTFOLIO = 'Investment Portfolio'
LBL_CURRENT_VALUE = 'Current Value'
LBL_NO_DATA_YET = 'No Data Yet'
LBL_RECURRING_BILLS = 'Recurring Bills'
LBL_MONTHLY_BUDGETS = 'Monthly Budgets'
LBL_SMART_COPILOT = 'Smart Copilot'
TPL_COPILOT = 'copilot.html'
NOTE_TRANSFERS_EXCLUDED = 'Transfers excluded'
RE_NON_ALNUM = r'[^a-z0-9]+'
BUDGET_DATACENTER_CAP = 'Annual Datacenter Hardware Cap'
BUDGET_STOREFRONT_RENOVATION = 'Storefront Annual Renovation'
BUDGET_VACATION_TRAVEL = 'Annual Vacation & Travel Fund'
FMT_MONTH_LABEL = '%b %Y'
RE_YEAR_MONTH = r'^\d{4}-\d{2}$'
RE_YEAR_ONLY = r'^\d{4}$'
STATUS_INCREASED = 'Increased'
STATUS_DECREASED = 'Decreased'
STATUS_UNCHANGED = 'Unchanged'
STATUS_AT_RISK = 'At Risk'
STATUS_ON_TRACK = 'On Track'
CLS_DELTA_GOOD = 'delta-pill-good'
CLS_DELTA_BAD = 'delta-pill-bad'
PRESET_LAST_TWO = 'last_two'
ERR_GOAL_NOT_FOUND = 'Financial goal not found or unauthorized access.'
ERR_INV_NOT_FOUND = 'Investment holding not found or unauthorized access.'
TPL_LOGIN = 'login.html'
TPL_FORGOT_PW = 'forgot_password.html'
TPL_RESET_PW = 'reset_password.html'
CHART_PALETTE = [
    '#1a56db', '#f97316', '#10b981', '#6366f1', '#ec4899',
    '#8b5cf6', '#14b8a6', '#f59e0b', '#06b6d4', '#64748b'
]
DEFAULT_EXPENSE_CATEGORIES = [
    CAT_CAFE_COFFEE, CAT_FOOD_DINING, CAT_SNACKS_STREET, 'Groceries',
    CAT_LOCAL_COMMUTE, 'Shopping', 'Housing & Rent', 'Transportation',
    'Utilities', 'Entertainment', 'Healthcare', CAT_SAVINGS_GOALS, 'Other'
]
DEFAULT_INCOME_CATEGORIES = [
    'Salary', CAT_FREELANCE, 'Business Sales',
    'Investments / Dividends', 'Gift / Bonus', 'Other'
]
VALID_ACCOUNT_TYPES = ('Bank', PAY_CREDIT_CARD, 'Wallet', 'Cash')
VALID_BUDGET_PERIODS = ('Monthly', 'Yearly')
VALID_TXN_TYPES = ('income', 'expense', 'transfer')
REGULAR_TXN_TYPES = ('income', 'expense')
VALID_BILL_FREQUENCIES = ('Monthly', 'Quarterly', 'Yearly')
VALID_LOAN_TYPES = ('Home', 'Education', 'Car', 'Personal', 'Business', 'Other')
CAT_ACCOUNT_TRANSFER = 'Account Transfer'
FALLBACK_FX_RATES = {
    'USD': 1.0,
    'EUR': 0.92,
    'GBP': 0.79,
    'INR': 84.50,
    'JPY': 153.0,
    'AUD': 1.54,
    'CAD': 1.40,
    'CHF': 0.88,
    'CNY': 7.24,
    'HKD': 7.78,
    'NZD': 1.69,
    'SGD': 1.34,
    'SEK': 10.90,
    'KRW': 1395.0,
    'NOK': 11.05,
    'MXN': 20.30,
    'BRL': 5.80,
    'ZAR': 18.10,
    'AED': 3.67,
    'SAR': 3.75,
}
VALID_ASSET_TYPES = ('Equity', ASSET_MUTUAL_FUND, 'ETF', 'Debt', 'Bond', 'Gold', 'Cash', 'Other')
VALID_GOAL_TYPES = ('Home', 'Retirement', 'Travel', 'Education', 'Emergency', 'Major Purchase', 'Other')
PUBLIC_SIGNUP_ROLES = ('user', 'shop_owner')
MONTH_NAMES = [
    'January', 'February', 'March', 'April', 'May', 'June',
    'July', 'August', 'September', 'October', 'November', 'December'
]
MONTH_SHORT_NAMES = [
    'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
    'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'
]


def get_period_keys():
    now = datetime.now()
    pm_year = now.year if now.month > 1 else now.year - 1
    pm_month = now.month - 1 if now.month > 1 else 12
    cur_m = f'{now.year:04d}-{now.month:02d}'
    prev_m = f'{pm_year:04d}-{pm_month:02d}'
    cur_y = f'{now.year:04d}'
    prev_y = f'{now.year - 1:04d}'
    return {
        'now': now,
        'today_str': now.strftime('%Y-%m-%d'),
        'current_month_key': cur_m,
        'current_year_key': cur_y,
        'prev_month_key': prev_m,
        'prev_year_key': prev_y,
        'current_month_label': datetime(now.year, now.month, 1).strftime(FMT_MONTH_LABEL),
        'prev_month_label': datetime(pm_year, pm_month, 1).strftime(FMT_MONTH_LABEL)
    }


def is_future_txn(txn, today_str=None):
    cutoff = today_str or datetime.now().strftime('%Y-%m-%d')
    return bool(txn.date and txn.date > cutoff)


def _query_grouped_expense_spends(user_id, prefix, cutoff):
    cat_expr = func.trim(func.lower(Transaction.category))
    rows = db.session.query(
        cat_expr,
        func.coalesce(func.sum(Transaction.amount), 0.0)
    ).filter(
        Transaction.user_id == user_id,
        Transaction.txn_type == 'expense',
        Transaction.date.like(f'{prefix}%'),
        Transaction.date <= cutoff
    ).group_by(cat_expr).all()
    return {row[0]: round(float(row[1] or 0.0), 2) for row in rows if row[0]}


def compute_all_budget_spends(user_id, budgets, month_key=None, year_key=None, today_str=None):
    if not budgets:
        return {}
    keys = get_period_keys()
    m_key = month_key or keys['current_month_key']
    y_key = year_key or keys['current_year_key']
    cutoff = today_str or keys['today_str']

    has_monthly = any(b.period != 'Yearly' for b in budgets)
    has_yearly = any(b.period == 'Yearly' for b in budgets)
    monthly_map = _query_grouped_expense_spends(user_id, m_key, cutoff) if has_monthly else {}
    yearly_map = _query_grouped_expense_spends(user_id, y_key, cutoff) if has_yearly else {}

    result = {}
    for b in budgets:
        norm_name = (b.name or '').strip().lower()
        lookup = yearly_map if b.period == 'Yearly' else monthly_map
        result[b.id] = lookup.get(norm_name, 0.0)
    return result


def compute_budget_spent(user_id, budget, month_key=None, year_key=None, today_str=None):
    keys = get_period_keys()
    m_key = month_key or keys['current_month_key']
    y_key = year_key or keys['current_year_key']
    cutoff = today_str or keys['today_str']
    prefix = y_key if budget.period == 'Yearly' else m_key

    total = db.session.query(func.coalesce(func.sum(Transaction.amount), 0.0)).filter(
        Transaction.user_id == user_id,
        Transaction.txn_type == 'expense',
        func.trim(func.lower(Transaction.category)) == budget.name.strip().lower(),
        Transaction.date.like(f'{prefix}%'),
        Transaction.date <= cutoff
    ).scalar()
    return round(float(total or 0.0), 2)


def build_live_budget_item(budget, spent):
    allocated = round(float(budget.allocated or 0.0), 2)
    spent_val = round(float(spent or 0.0), 2)
    pct = round((spent_val / allocated) * 100, 1) if allocated > 0 else 0.0
    remaining = round(allocated - spent_val, 2)
    thresh = budget.alert_threshold or 80
    if pct > 100:
        status, status_class = 'Over Budget', 'status-danger'
    elif pct >= thresh:
        status, status_class = 'Near Limit', 'status-warning'
    else:
        status, status_class = 'Healthy', 'status-success'
    return {
        'id': budget.id,
        'name': budget.name,
        'allocated': allocated,
        'spent': spent_val,
        'period': budget.period,
        'alert_threshold': thresh,
        'percentage': pct,
        'remaining': remaining,
        'status': status,
        'status_class': status_class,
        'is_alert': pct >= thresh,
        'is_over': pct > 100
    }


def compute_pct_change(current_val, prev_val, prev_label):
    if prev_val > 0:
        delta = round(((current_val - prev_val) / prev_val) * 100, 1)
        sign = '+' if delta >= 0 else ''
        return {
            'pct': delta,
            'text': f'{sign}{delta}% vs {prev_label}',
            'has_prev': True,
            'is_positive': delta >= 0
        }
    return {
        'pct': None,
        'text': f'No prior data ({prev_label})',
        'has_prev': False,
        'is_positive': True
    }


def sync_budget_spent_cache(user_id, category):
    matched = BudgetCategory.query.filter(
        BudgetCategory.user_id == user_id,
        func.trim(func.lower(BudgetCategory.name)) == category.strip().lower()
    ).all()
    for b in matched:
        b.spent = compute_budget_spent(user_id, b)

CURRENCIES = {
    'USD': {'code': 'USD', 'symbol': '$', 'name': 'US Dollar'},
    'EUR': {'code': 'EUR', 'symbol': '€', 'name': 'Euro'},
    'GBP': {'code': 'GBP', 'symbol': '£', 'name': 'British Pound'},
    'INR': {'code': 'INR', 'symbol': '₹', 'name': 'Indian Rupee'},
    'JPY': {'code': 'JPY', 'symbol': '¥', 'name': 'Japanese Yen'},
    'AUD': {'code': 'AUD', 'symbol': 'A$', 'name': 'Australian Dollar'},
    'CAD': {'code': 'CAD', 'symbol': 'C$', 'name': 'Canadian Dollar'},
    'CHF': {'code': 'CHF', 'symbol': 'CHF', 'name': 'Swiss Franc'},
    'CNY': {'code': 'CNY', 'symbol': '¥', 'name': 'Chinese Yuan'},
    'HKD': {'code': 'HKD', 'symbol': 'HK$', 'name': 'Hong Kong Dollar'},
    'NZD': {'code': 'NZD', 'symbol': 'NZ$', 'name': 'New Zealand Dollar'},
    'SGD': {'code': 'SGD', 'symbol': 'S$', 'name': 'Singapore Dollar'},
    'SEK': {'code': 'SEK', 'symbol': 'kr', 'name': 'Swedish Krona'},
    'KRW': {'code': 'KRW', 'symbol': '₩', 'name': 'South Korean Won'},
    'NOK': {'code': 'NOK', 'symbol': 'kr', 'name': 'Norwegian Krone'},
    'MXN': {'code': 'MXN', 'symbol': 'MX$', 'name': 'Mexican Peso'},
    'BRL': {'code': 'BRL', 'symbol': 'R$', 'name': 'Brazilian Real'},
    'ZAR': {'code': 'ZAR', 'symbol': 'R', 'name': 'South African Rand'},
    'AED': {'code': 'AED', 'symbol': 'د.إ', 'name': 'UAE Dirham'},
    'SAR': {'code': 'SAR', 'symbol': '﷼', 'name': 'Saudi Riyal'}
}

COUNTRIES = [
    'India', 'United States', 'United Kingdom', 'Germany', 'France',
    'Canada', 'Australia', 'Japan', 'China', 'United Arab Emirates',
    'Saudi Arabia', 'Singapore', 'Switzerland', 'New Zealand',
    'Hong Kong', 'Sweden', 'South Korea', 'Norway', 'Mexico',
    'Brazil', 'South Africa', 'Other'
]

login_manager = LoginManager(app)
login_manager.login_view = 'login'
login_manager.login_message = 'Please sign in to access your FinAxis workspace.'
login_manager.login_message_category = 'info'


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


def get_user_currency_info():
    code = 'INR'
    if current_user is not None and getattr(current_user, 'is_authenticated', False) and current_user.currency:
        code = current_user.currency
    curr = CURRENCIES.get(code, {'code': code, 'symbol': code, 'name': code})
    return curr['code'], curr['symbol']


def format_money(amount):
    if amount is None:
        amount = 0.0
    _, symbol = get_user_currency_info()
    is_neg = amount < 0
    val_str = f"{abs(amount):,.2f}"
    return f"-{symbol}{val_str}" if is_neg else f"{symbol}{val_str}"


def parse_finite_float(val_str, default=None):
    if val_str is None:
        return default
    text = str(val_str).strip()
    if not text:
        return default
    try:
        val = float(text)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return val


def validate_iso_date(date_str):
    if not date_str or not re.match(r'^\d{4}-\d{2}-\d{2}$', date_str):
        return False
    try:
        datetime.strptime(date_str, '%Y-%m-%d')
        return True
    except ValueError:
        return False


def is_safe_redirect_url(target):
    if not target or not isinstance(target, str):
        return False
    if target.startswith('//') or '\\' in target:
        return False
    parsed = urlparse(target)
    return parsed.netloc == '' and parsed.scheme == '' and target.startswith('/')


def sanitize_csv_cell(value):
    if value is None:
        return ''
    text = str(value)
    if text and text[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + text
    return text


def check_sufficient_balance(account, amount):
    if account is None or account.account_type == PAY_CREDIT_CARD:
        return True, None
    if round(account.balance - amount, 2) < 0.0:
        msg = (
            f'Insufficient balance in {account.name} '
            f'(Available: {format_money(account.balance)}, Needed: {format_money(amount)}). '
            f'Choose another account or add funds first.'
        )
        return False, msg
    return True, None


def _extract_request_csrf_token():
    token = request.form.get('csrf_token') or request.headers.get('X-CSRF-Token')
    if token:
        return token
    if request.is_json:
        body = request.get_json(silent=True) or {}
        if isinstance(body, dict):
            return body.get('csrf_token')
    return None


@app.before_request
def csrf_protect():
    ensure_schema_migrations()
    if 'csrf_token' not in session:
        session['csrf_token'] = secrets.token_hex(32)
    if request.method != 'POST':
        return None

    parts = request.path.split('/')
    if len(parts) >= 3 and parts[1] == 'q' and not _lookup_quick_token_user(parts[2]):
        return (HTTP_NOT_FOUND, 404)

    token = _extract_request_csrf_token()
    if not token or token != session.get('csrf_token'):
        if request.is_json or request.path.endswith('/scan') or request.path == '/scan-receipt':
            return jsonify({'saved': False, 'error': 'Security verification token invalid or expired.'}), 403
        flash('Security verification token invalid or expired. Please submit the form again.', 'danger')
        return redirect(request.referrer or url_for('dashboard'))
    return None


@app.after_request
def apply_security_and_cache_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    response.headers.setdefault('Permissions-Policy', 'geolocation=(), microphone=(), camera=()')

    if request.path.startswith('/static/'):
        response.headers['Cache-Control'] = 'public, max-age=86400'
    elif current_user.is_authenticated:
        response.headers['Cache-Control'] = 'no-store'

    if request.method == 'POST' and current_user.is_authenticated:
        session['notif_sync_dirty'] = True
    return response


@app.route('/healthz')
def healthz():
    return jsonify({'status': 'ok', 'app': 'FinAxis'}), 200


def _collect_budget_alerts(user):
    keys = get_period_keys()
    budgets = list(user.budgets)
    spends = compute_all_budget_spends(user.id, budgets, keys['current_month_key'], keys['current_year_key'], keys['today_str'])
    alerts = []
    for b in budgets:
        item = build_live_budget_item(b, spends.get(b.id, 0.0))
        if item['is_alert']:
            alerts.append({
                'id': item['id'],
                'category': item['name'],
                'period': item['period'],
                'spent': item['spent'],
                'allocated': item['allocated'],
                'remaining': item['remaining'],
                'over_by': round(max(item['spent'] - item['allocated'], 0.0), 2),
                'pct': item['percentage'],
                'is_over': item['is_over'],
                'thresh': item['alert_threshold']
            })
    return alerts


def _collect_investment_alerts(user):
    alerts = []
    for inv in user.investments:
        if inv.return_pct >= 25.0:
            alerts.append({
                'title': f'{inv.asset_name} Growing Strong',
                'desc': f'Up +{inv.return_pct}% since you bought it.',
                'is_gain': True
            })
        elif inv.return_pct <= -10.0:
            alerts.append({
                'title': f'{inv.asset_name} Price Drop',
                'desc': f'Down {inv.return_pct}% from your buy price.',
                'is_gain': False
            })
        elif abs(inv.day_change_pct) >= 3.0:
            alerts.append({
                'title': f'{inv.asset_name} Big Move Today',
                'desc': f'Changed {inv.day_change_pct:+.1f}% since yesterday.',
                'is_gain': inv.day_change_pct > 0
            })
    return alerts


def _collect_goal_alerts(user):
    alerts = []
    for g in user.goals:
        if g.computed_status == STATUS_AT_RISK:
            alerts.append({
                'title': f'Goal Needs Attention: {g.goal_name}',
                'desc': f'Behind target date ({g.target_date}). Try saving {format_money(g.recommended_monthly_saving)}/mo.',
                'is_risk': True
            })
        elif g.progress_pct >= 100.0:
            alerts.append({
                'title': f'Goal Reached: {g.goal_name}',
                'desc': f'You saved your full target of {format_money(g.target_amount)}!',
                'is_risk': False
            })
        elif 75.0 <= g.progress_pct < 80.0:
            alerts.append({
                'title': f'Almost There: {g.goal_name}',
                'desc': f'{g.progress_pct}% of your savings target reached.',
                'is_risk': False
            })
    return alerts


def _compute_sidebar_summary(user):
    keys = get_period_keys()
    now_prefix = keys['current_month_key']
    cutoff = keys['today_str']
    m_in = round(sum(
        t.amount for t in user.transactions
        if t.txn_type == 'income' and t.date and t.date.startswith(now_prefix) and t.date <= cutoff
    ), 2)
    m_out = round(sum(
        t.amount for t in user.transactions
        if t.txn_type == 'expense' and t.date and t.date.startswith(now_prefix) and t.date <= cutoff
    ), 2)
    monthly_budgets = [b for b in user.budgets if b.period == 'Monthly']
    tot_alloc = round(sum(b.allocated for b in monthly_budgets), 2)
    spends = compute_all_budget_spends(user.id, monthly_budgets, now_prefix, keys['current_year_key'], cutoff)
    tot_sp = round(sum(spends.get(b.id, 0.0) for b in monthly_budgets), 2)
    b_pct = round((tot_sp / tot_alloc * 100), 1) if tot_alloc > 0 else 0.0
    return {
        'month_label': keys['current_month_label'],
        'income': m_in,
        'expense': m_out,
        'savings': round(m_in - m_out, 2),
        'budget_pct': min(b_pct, 100.0),
        'raw_budget_pct': b_pct,
        'allocated': tot_alloc,
        'spent': tot_sp
    }


def _build_expense_category_options(user):
    options = []
    seen = set()
    if user and user.is_authenticated:
        for b in user.budgets:
            low = b.name.strip().lower()
            if low and low not in seen:
                seen.add(low)
                options.append(b.name.strip())
    for name in DEFAULT_EXPENSE_CATEGORIES:
        low = name.lower()
        if low not in seen:
            seen.add(low)
            options.append(name)
    return options


def _compute_sidebar_portfolio(user):
    inv_list = list(user.investments)
    total_val = round(sum(i.current_value for i in inv_list), 2)
    total_inv = round(sum(i.invested_value for i in inv_list), 2)
    ret_val = round(total_val - total_inv, 2)
    ret_pct = round((ret_val / total_inv) * 100.0, 2) if total_inv > 0 else 0.0
    return {
        'total_value': total_val,
        'total_invested': total_inv,
        'return_value': ret_val,
        'return_pct': ret_pct,
        'holdings_count': len(inv_list)
    }


def _should_sync_notifications_now():
    if request.endpoint in ('notifications', 'insights'):
        return True
    if session.get('notif_sync_dirty'):
        return True
    last_sync = float(session.get('last_notif_sync') or 0.0)
    return (time.time() - last_sync) >= 60.0


@app.context_processor
def inject_global_context():
    if 'csrf_token' not in session:
        session['csrf_token'] = secrets.token_hex(32)
    if request.endpoint in ('quick_capture_public_page', 'quick_capture_public_add', 'quick_capture_public_scan'):
        return {'csrf_token': session['csrf_token']}

    code, symbol = get_user_currency_info()
    theme = current_user.theme if (current_user.is_authenticated and current_user.theme) else 'light'

    budget_alerts = []
    investment_alerts = []
    goal_alerts = []
    navbar_notifications = []
    unread_notif_count = 0
    sidebar_portfolio = {
        'total_value': 0.0,
        'total_invested': 0.0,
        'return_value': 0.0,
        'return_pct': 0.0,
        'holdings_count': 0
    }
    sidebar_summary = {
        'month_label': get_period_keys()['current_month_label'],
        'income': 0.0,
        'expense': 0.0,
        'savings': 0.0,
        'budget_pct': 0.0,
        'raw_budget_pct': 0.0,
        'allocated': 0.0,
        'spent': 0.0
    }

    if current_user.is_authenticated and request.endpoint not in ('static', 'healthz'):
        budget_alerts = _collect_budget_alerts(current_user)
        investment_alerts = _collect_investment_alerts(current_user)
        goal_alerts = _collect_goal_alerts(current_user)
        sidebar_summary = _compute_sidebar_summary(current_user)
        sidebar_portfolio = _compute_sidebar_portfolio(current_user)
        if _should_sync_notifications_now():
            _sync_user_notifications(current_user)
            session['last_notif_sync'] = time.time()
            session['notif_sync_dirty'] = False
        unread_q = Notification.query.filter_by(
            user_id=current_user.id,
            is_read=False
        ).order_by(Notification.created_at.desc(), Notification.id.desc())
        unread_notif_count = unread_q.count()
        navbar_notifications = unread_q.limit(6).all()

    total_notif_count = unread_notif_count

    return {
        'CURRENCIES': CURRENCIES,
        'COUNTRIES': COUNTRIES,
        'currency_code': code,
        'currency_symbol': symbol,
        'format_money': format_money,
        'user_theme': theme,
        'budget_alerts': budget_alerts,
        'investment_alerts': investment_alerts,
        'goal_alerts': goal_alerts,
        'navbar_notifications': navbar_notifications,
        'unread_notif_count': unread_notif_count,
        'total_notif_count': total_notif_count,
        'sidebar_summary': sidebar_summary,
        'sidebar_portfolio': sidebar_portfolio,
        'expense_category_options': _build_expense_category_options(current_user),
        'income_category_options': DEFAULT_INCOME_CATEGORIES,
        'today_iso': datetime.now().strftime('%Y-%m-%d'),
        'is_production': bool(os.environ.get('FLASK_ENV') == 'production' or os.environ.get('RENDER')),
        'csrf_token': session['csrf_token']
    }


def is_login_rate_limited(key):
    now_ts = datetime.now().timestamp()
    attempts = [t for t in failed_login_attempts.get(key, []) if now_ts - t < 60]
    failed_login_attempts[key] = attempts
    return len(attempts) >= 5


def record_failed_login(key):
    now_ts = datetime.now().timestamp()
    failed_login_attempts.setdefault(key, []).append(now_ts)


def clear_failed_logins(key):
    failed_login_attempts.pop(key, None)


def validate_email_format(email):
    if not email or len(email) > 120:
        return False
    pattern = r'^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$'
    if not re.match(pattern, email):
        return False
    parts = email.split('@')
    if len(parts) != 2:
        return False
    domain = parts[1]
    if '..' in domain or '.' not in domain:
        return False
    tld = domain.split('.')[-1]
    return len(tld) >= 2


def _validate_india_phone(clean):
    digits = clean
    if digits.startswith('+91'):
        digits = digits[3:]
    elif digits.startswith('91') and len(digits) == 12:
        digits = digits[2:]
    elif digits.startswith('0') and len(digits) == 11:
        digits = digits[1:]
    if re.match(r'^[6-9]\d{9}$', digits):
        return True, f"+91 {digits[:5]} {digits[5:]}"
    return False, None


def _validate_intl_phone(clean):
    num_only = re.sub(r'[^\d]', '', clean)
    if 7 <= len(num_only) <= 15:
        formatted = clean if clean.startswith('+') else f"+{num_only}"
        return True, formatted
    return False, None


def validate_phone(phone, country='India'):
    if not phone:
        return False, None
    clean = re.sub(r'[\s\-\(\)\.]', '', phone)
    if country == 'India':
        return _validate_india_phone(clean)
    return _validate_intl_phone(clean)


def get_last_6_months():
    now = datetime.now()
    months = []
    for i in range(5, -1, -1):
        year = now.year
        month = now.month - i
        while month <= 0:
            month += 12
            year -= 1
        key = f"{year:04d}-{month:02d}"
        label = datetime(year, month, 1).strftime(FMT_MONTH_LABEL)
        short_label = datetime(year, month, 1).strftime('%b')
        months.append({'key': key, 'label': label, 'short_label': short_label})
    return months


def get_multi_year_months():
    now = datetime.now()
    months = []
    for yr in (now.year - 1, now.year):
        end_m = 12 if yr < now.year else now.month
        for mo in range(1, end_m + 1):
            key = f'{yr:04d}-{mo:02d}'
            label = datetime(yr, mo, 1).strftime(FMT_MONTH_LABEL)
            short_label = datetime(yr, mo, 1).strftime('%b')
            months.append({
                'key': key,
                'year': yr,
                'month': mo,
                'label': label,
                'short_label': short_label
            })
    return months


def _clamp_seed_day(mo_key, day):
    now = datetime.now()
    cur_key = now.strftime('%Y-%m')
    d = min(day, now.day) if mo_key == cur_key else day
    return f'{mo_key}-{max(d, 1):02d}'


def _build_admin_month_txns(user, m, idx, primary_acc, credit_acc, wallet_acc):
    mo_key = m['key']
    factor = 0.78 + ((idx % 12) * 0.025) + (0.08 if m['year'] == datetime.now().year else 0.0)
    txns = [
        Transaction(user_id=user.id, account_id=primary_acc.id, title='Enterprise Platform Licensing', category='Platform Revenue', amount=round(1850000.0 * factor, 2), txn_type='income', payment_mode=PAY_BANK_TRANSFER, date=_clamp_seed_day(mo_key, 5), status='Completed', notes=f"{m['label']} Corporate SaaS invoicing"),
        Transaction(user_id=user.id, account_id=primary_acc.id, title='Merchant Processing Volume Fees', category='Transaction Fees', amount=round(784500.0 * factor, 2), txn_type='income', payment_mode=PAY_BANK_TRANSFER, date=_clamp_seed_day(mo_key, 15), status='Completed', notes=f"{m['label']} Network settlement"),
        Transaction(user_id=user.id, account_id=credit_acc.id, title='AWS Cloud Hosting Infrastructure', category='Cloud Infrastructure & SaaS', amount=round(245000.0 * factor, 2), txn_type='expense', payment_mode=PAY_CREDIT_CARD, date=_clamp_seed_day(mo_key, 10), status='Completed', notes=f"{m['label']} Cloud & DB servers"),
        Transaction(user_id=user.id, account_id=primary_acc.id, title='Engineering & Dev Payroll', category='Platform Engineering & Payroll', amount=round(650000.0 * factor, 2), txn_type='expense', payment_mode=PAY_BANK_TRANSFER, date=_clamp_seed_day(mo_key, 24), status='Completed', notes=f"{m['label']} Monthly payroll"),
        Transaction(user_id=user.id, account_id=wallet_acc.id, title='Security Compliance Audit Review', category='Regulatory & Security Compliance', amount=round(165000.0 * factor, 2), txn_type='expense', payment_mode=PAY_BANK_TRANSFER, date=_clamp_seed_day(mo_key, 18), status='Completed', notes=f"{m['label']} Compliance review")
    ]
    if m['month'] in (4, 10):
        txns.append(
            Transaction(user_id=user.id, account_id=primary_acc.id, title='Datacenter Server Upgrade', category=BUDGET_DATACENTER_CAP, amount=round(1450000.0 * factor, 2), txn_type='expense', payment_mode=PAY_BANK_TRANSFER, date=_clamp_seed_day(mo_key, 12), status='Completed', notes=f"{m['label']} Hardware expansion")
        )
    return txns


def _build_shop_month_txns(user, m, idx, primary_acc, wallet_acc):
    mo_key = m['key']
    factor = 0.80 + ((idx % 12) * 0.022) + (0.07 if m['year'] == datetime.now().year else 0.0)
    txns = [
        Transaction(user_id=user.id, account_id=primary_acc.id, title='Storefront Register Settlement', category='Retail Sales', amount=round(468000.0 * factor, 2), txn_type='income', payment_mode='UPI', date=_clamp_seed_day(mo_key, 4), status='Completed', notes=f"{m['label']} Counter POS sales"),
        Transaction(user_id=user.id, account_id=primary_acc.id, title='Online Delivery Marketplace Sales', category='E-Commerce', amount=round(184000.0 * factor, 2), txn_type='income', payment_mode=PAY_BANK_TRANSFER, date=_clamp_seed_day(mo_key, 16), status='Completed', notes=f"{m['label']} Online orders payout"),
        Transaction(user_id=user.id, account_id=primary_acc.id, title='FMCG Goods Wholesale Delivery', category='Inventory Restock & Wholesale', amount=round(215000.0 * factor, 2), txn_type='expense', payment_mode=PAY_BANK_TRANSFER, date=_clamp_seed_day(mo_key, 8), status='Completed', notes=f"{m['label']} Supplier invoice"),
        Transaction(user_id=user.id, account_id=wallet_acc.id, title='Store Lease & Electricity Bill', category='Storefront Lease & Utilities', amount=round(82000.0 * factor, 2), txn_type='expense', payment_mode='UPI', date=_clamp_seed_day(mo_key, 12), status='Completed', notes=f"{m['label']} Rent and utility bill"),
        Transaction(user_id=user.id, account_id=primary_acc.id, title='Floor Associates Wages', category='Retail Staff Wages & Overtime', amount=round(118000.0 * factor, 2), txn_type='expense', payment_mode=PAY_BANK_TRANSFER, date=_clamp_seed_day(mo_key, 22), status='Completed', notes=f"{m['label']} Staff wages")
    ]
    if m['month'] in (3, 9):
        txns.append(
            Transaction(user_id=user.id, account_id=primary_acc.id, title='Storefront Display & Lighting Refresh', category=BUDGET_STOREFRONT_RENOVATION, amount=round(420000.0 * factor, 2), txn_type='expense', payment_mode=PAY_BANK_TRANSFER, date=_clamp_seed_day(mo_key, 14), status='Completed', notes=f"{m['label']} Annual store upgrade")
        )
    return txns


def _build_personal_month_txns(user, m, idx, primary_acc, credit_acc, wallet_acc):
    base_income = (user.total_income / 12.0) if (user.total_income and user.total_income > 0) else 85000.0
    mo_key = m['key']
    factor = 0.84 + ((idx % 12) * 0.015) + (0.06 if m['year'] == datetime.now().year else 0.0)
    txns = [
        Transaction(user_id=user.id, account_id=primary_acc.id, title='Primary Monthly Salary', category='Salary', amount=round(base_income * factor, 2), txn_type='income', payment_mode=PAY_BANK_TRANSFER, date=_clamp_seed_day(mo_key, 1), status='Completed', notes=f"{m['label']} Monthly salary deposit"),
        Transaction(user_id=user.id, account_id=primary_acc.id, title='Advisory Consulting Retainer', category=CAT_FREELANCE, amount=round(base_income * 0.22 * factor, 2), txn_type='income', payment_mode='UPI', date=_clamp_seed_day(mo_key, 14), status='Completed', notes=f"{m['label']} Consulting payment"),
        Transaction(user_id=user.id, account_id=primary_acc.id, title='Apartment Monthly Rent', category='Housing & Rent / EMI', amount=round(base_income * 0.29, 2), txn_type='expense', payment_mode=PAY_BANK_TRANSFER, date=_clamp_seed_day(mo_key, 3), status='Completed', notes=f"{m['label']} Monthly rent payment"),
        Transaction(user_id=user.id, account_id=credit_acc.id, title='Supermarket & Household Supplies', category='Groceries & Household Goods', amount=round(base_income * 0.14 * factor, 2), txn_type='expense', payment_mode=PAY_CREDIT_CARD, date=_clamp_seed_day(mo_key, 10), status='Completed', notes=f"{m['label']} Groceries and essentials"),
        Transaction(user_id=user.id, account_id=wallet_acc.id, title='Fiber Internet & Mobile Plan', category='Utilities, Mobile & Internet', amount=round(base_income * 0.06, 2), txn_type='expense', payment_mode='UPI', date=_clamp_seed_day(mo_key, 16), status='Completed', notes=f"{m['label']} Monthly bills"),
        Transaction(user_id=user.id, account_id=wallet_acc.id, title='Fuel & Daily Commute', category='Transportation & Auto Fuel', amount=round(base_income * 0.08 * factor, 2), txn_type='expense', payment_mode='UPI', date=_clamp_seed_day(mo_key, 19), status='Completed', notes=f"{m['label']} Commute and fuel"),
        Transaction(user_id=user.id, account_id=primary_acc.id, title='Index Fund Monthly SIP', category='Savings, SIPs & Mutual Funds', amount=round(base_income * 0.20, 2), txn_type='expense', payment_mode=PAY_BANK_TRANSFER, date=_clamp_seed_day(mo_key, 21), status='Completed', notes=f"{m['label']} Mutual fund SIP")
    ]
    if m['month'] in (5, 10):
        txns.append(
            Transaction(user_id=user.id, account_id=credit_acc.id, title='Family Trip Flights & Hotel', category=BUDGET_VACATION_TRAVEL, amount=round(base_income * 0.52, 2), txn_type='expense', payment_mode=PAY_CREDIT_CARD, date=_clamp_seed_day(mo_key, 12), status='Completed', notes=f"{m['label']} Annual holiday booking")
        )
    return txns


def _seed_admin_ledger(user, months, primary_acc, credit_acc, wallet_acc):
    budgets = [
        BudgetCategory(user_id=user.id, name='Cloud Infrastructure & SaaS', allocated=450000.0, spent=0.0, period='Monthly', alert_threshold=80),
        BudgetCategory(user_id=user.id, name='Platform Engineering & Payroll', allocated=850000.0, spent=0.0, period='Monthly', alert_threshold=85),
        BudgetCategory(user_id=user.id, name='Regulatory & Security Compliance', allocated=250000.0, spent=0.0, period='Monthly', alert_threshold=80),
        BudgetCategory(user_id=user.id, name='Enterprise Merchant Acquisition', allocated=350000.0, spent=0.0, period='Monthly', alert_threshold=80),
        BudgetCategory(user_id=user.id, name='Corporate Facilities & Utilities', allocated=300000.0, spent=0.0, period='Monthly', alert_threshold=80),
        BudgetCategory(user_id=user.id, name=BUDGET_DATACENTER_CAP, allocated=4500000.0, spent=0.0, period='Yearly', alert_threshold=75)
    ]
    txns = []
    for idx, m in enumerate(months):
        txns.extend(_build_admin_month_txns(user, m, idx, primary_acc, credit_acc, wallet_acc))
    return budgets, txns


def _seed_shop_ledger(user, months, primary_acc, wallet_acc):
    budgets = [
        BudgetCategory(user_id=user.id, name='Inventory Restock & Wholesale', allocated=380000.0, spent=0.0, period='Monthly', alert_threshold=80),
        BudgetCategory(user_id=user.id, name='Storefront Lease & Utilities', allocated=120000.0, spent=0.0, period='Monthly', alert_threshold=85),
        BudgetCategory(user_id=user.id, name='Retail Staff Wages & Overtime', allocated=160000.0, spent=0.0, period='Monthly', alert_threshold=80),
        BudgetCategory(user_id=user.id, name='POS Terminals & Merchant Fees', allocated=65000.0, spent=0.0, period='Monthly', alert_threshold=80),
        BudgetCategory(user_id=user.id, name='Local Promotional Campaigns', allocated=50000.0, spent=0.0, period='Monthly', alert_threshold=80),
        BudgetCategory(user_id=user.id, name=BUDGET_STOREFRONT_RENOVATION, allocated=1500000.0, spent=0.0, period='Yearly', alert_threshold=70)
    ]
    txns = []
    for idx, m in enumerate(months):
        txns.extend(_build_shop_month_txns(user, m, idx, primary_acc, wallet_acc))
    return budgets, txns


def _seed_personal_ledger(user, months, primary_acc, credit_acc, wallet_acc):
    base_income = (user.total_income / 12.0) if (user.total_income and user.total_income > 0) else 85000.0
    budgets = [
        BudgetCategory(user_id=user.id, name='Housing & Rent / EMI', allocated=round(base_income * 0.32, 0), spent=0.0, period='Monthly', alert_threshold=85),
        BudgetCategory(user_id=user.id, name='Groceries & Household Goods', allocated=round(base_income * 0.18, 0), spent=0.0, period='Monthly', alert_threshold=80),
        BudgetCategory(user_id=user.id, name='Utilities, Mobile & Internet', allocated=round(base_income * 0.08, 0), spent=0.0, period='Monthly', alert_threshold=80),
        BudgetCategory(user_id=user.id, name='Transportation & Auto Fuel', allocated=round(base_income * 0.10, 0), spent=0.0, period='Monthly', alert_threshold=80),
        BudgetCategory(user_id=user.id, name='Savings, SIPs & Mutual Funds', allocated=round(base_income * 0.25, 0), spent=0.0, period='Monthly', alert_threshold=90),
        BudgetCategory(user_id=user.id, name=BUDGET_VACATION_TRAVEL, allocated=round(base_income * 1.5, 0), spent=0.0, period='Yearly', alert_threshold=75)
    ]
    txns = []
    for idx, m in enumerate(months):
        txns.extend(_build_personal_month_txns(user, m, idx, primary_acc, credit_acc, wallet_acc))
    return budgets, txns


def seed_user_financial_profile(user):
    months = get_multi_year_months()

    accounts = [
        Account(user_id=user.id, name='Primary Checking Account', account_type='Bank', balance=350000.0),
        Account(user_id=user.id, name='High-Yield Savings', account_type='Bank', balance=750000.0),
        Account(user_id=user.id, name='Corporate Credit Card', account_type=PAY_CREDIT_CARD, balance=-35000.0),
        Account(user_id=user.id, name='Mobile UPI & Digital Wallet', account_type='Wallet', balance=25000.0),
        Account(user_id=user.id, name='Petty Cash Reserve', account_type='Cash', balance=10000.0)
    ]
    for acc in accounts:
        db.session.add(acc)
    db.session.commit()

    primary_acc = accounts[0]
    credit_acc = accounts[2]
    wallet_acc = accounts[3]

    if user.role == 'admin':
        budgets, txns = _seed_admin_ledger(user, months, primary_acc, credit_acc, wallet_acc)
    elif user.role == 'shop_owner':
        budgets, txns = _seed_shop_ledger(user, months, primary_acc, wallet_acc)
    else:
        budgets, txns = _seed_personal_ledger(user, months, primary_acc, credit_acc, wallet_acc)

    for b in budgets:
        db.session.add(b)
    for t in txns:
        db.session.add(t)
    db.session.commit()

    for b in budgets:
        b.spent = compute_budget_spent(user.id, b)
    db.session.commit()

    seed_user_investments_and_goals(user)


def _build_month_txns_for_role(user, m, idx, primary_acc, credit_acc, wallet_acc):
    if user.role == 'admin':
        return _build_admin_month_txns(user, m, idx, primary_acc, credit_acc, wallet_acc)
    if user.role == 'shop_owner':
        return _build_shop_month_txns(user, m, idx, primary_acc, wallet_acc)
    return _build_personal_month_txns(user, m, idx, primary_acc, credit_acc, wallet_acc)


def _backfill_demo_yearly_budget_txn(user, primary_acc, credit_acc):
    keys = get_period_keys()
    cur_y = keys['current_year_key']
    cutoff = keys['today_str']
    role_yearly_specs = {
        'admin': (BUDGET_DATACENTER_CAP, 'Datacenter Server Upgrade', 1450000.0, PAY_BANK_TRANSFER, primary_acc.id, 'Annual hardware expansion'),
        'shop_owner': (BUDGET_STOREFRONT_RENOVATION, 'Storefront Display & Lighting Refresh', 420000.0, PAY_BANK_TRANSFER, primary_acc.id, 'Annual store upgrade'),
        'user': (BUDGET_VACATION_TRAVEL, 'Family Trip Flights & Hotel', round(((user.total_income or 1020000.0) / 12.0) * 0.52, 2), PAY_CREDIT_CARD, credit_acc.id, 'Annual holiday booking'),
    }
    spec = role_yearly_specs.get(user.role)
    if not spec:
        return False
    cat_name, title, amt, pay_mode, acc_id, note = spec
    yearly_budget = BudgetCategory.query.filter(
        BudgetCategory.user_id == user.id,
        BudgetCategory.period == 'Yearly',
        func.trim(func.lower(BudgetCategory.name)) == cat_name.lower()
    ).first()
    if not yearly_budget:
        return False
    existing_spent = compute_budget_spent(user.id, yearly_budget, keys['current_month_key'], cur_y, cutoff)
    if existing_spent > 0:
        return False
    target_mo = f'{cur_y}-{min(keys["now"].month, 5):02d}'
    db.session.add(Transaction(
        user_id=user.id,
        account_id=acc_id,
        title=title,
        category=cat_name,
        amount=amt,
        txn_type='expense',
        payment_mode=pay_mode,
        date=_clamp_seed_day(target_mo, 12),
        status='Completed',
        notes=note
    ))
    return True


def _seed_missing_multi_year_months(user, existing_txns, primary_acc, credit_acc, wallet_acc):
    existing_years = {t.date[:4] for t in existing_txns if t.date and len(t.date) >= 4}
    if len(existing_years) >= 2:
        return False
    existing_months = {t.date[:7] for t in existing_txns if t.date and len(t.date) >= 7}
    changed = False
    for idx, m in enumerate(get_multi_year_months()):
        if m['key'] not in existing_months:
            for t in _build_month_txns_for_role(user, m, idx, primary_acc, credit_acc, wallet_acc):
                db.session.add(t)
                changed = True
    return changed


def ensure_multi_year_demo_history(user):
    accounts = Account.query.filter_by(user_id=user.id).order_by(Account.id.asc()).all()
    if not accounts:
        return
    primary_acc = accounts[0]
    credit_acc = next((a for a in accounts if a.account_type == PAY_CREDIT_CARD), primary_acc)
    wallet_acc = next((a for a in accounts if a.account_type == 'Wallet'), primary_acc)

    existing_txns = Transaction.query.filter_by(user_id=user.id).all()
    changed = _seed_missing_multi_year_months(user, existing_txns, primary_acc, credit_acc, wallet_acc)
    if _backfill_demo_yearly_budget_txn(user, primary_acc, credit_acc):
        changed = True

    if not changed:
        return
    db.session.commit()
    for b in BudgetCategory.query.filter_by(user_id=user.id).all():
        b.spent = compute_budget_spent(user.id, b)
    db.session.commit()


def seed_user_investments_and_goals(user):
    if Investment.query.filter_by(user_id=user.id).first() or Goal.query.filter_by(user_id=user.id).first():
        return

    is_usd = (user.currency == 'USD')
    if is_usd:
        holdings_spec = [
            ('Apple Inc.', 'AAPL', 'Equity', 25.0, 185.00, 228.50, 1.4, '2026-05-15', 'Core consumer tech holding'),
            ('Microsoft Corp.', 'MSFT', 'Equity', 20.0, 340.00, 425.00, 0.8, '2026-06-10', 'Cloud and AI enterprise infrastructure'),
            ('Vanguard S&P 500 ETF', 'VOO', 'ETF', 45.0, 410.00, 512.00, 0.4, '2026-04-20', 'Broad US large-cap passive index'),
            ('Fidelity Contrafund', 'FCNTX', ASSET_MUTUAL_FUND, 150.0, 18.50, 24.20, -0.2, '2026-03-12', 'Active large-cap growth fund'),
            ('US Treasury 10Y Benchmark', 'US10Y', 'Bond', 10.0, 980.00, 1025.00, 0.1, '2026-02-18', 'Fixed income sovereign capital preservation'),
            ('SPDR Gold Shares', 'GLD', 'Gold', 30.0, 195.00, 242.00, 0.6, '2026-01-25', 'Inflation hedge and precious metal reserve'),
            ('High-Yield Dollar Cash Reserve', 'CASH-USD', 'Cash', 1.0, 5000.00, 5000.00, 0.0, '2026-01-01', 'Emergency liquidity buffer')
        ]
    else:
        holdings_spec = [
            ('HDFC Bank Ltd.', 'HDFCBANK', 'Equity', 120.0, 1480.00, 1720.00, 1.4, '2026-05-12', 'Private sector banking anchor holding'),
            ('Reliance Industries Ltd.', 'RELIANCE', 'Equity', 65.0, 2650.00, 2980.00, 0.9, '2026-06-05', 'Conglomerate energy retail and telecom'),
            ('ICICI Prudential Bluechip Fund', 'ICICIBLUE', ASSET_MUTUAL_FUND, 1500.0, 82.50, 108.20, 0.5, '2026-03-15', 'Large-cap equity systematic SIP fund'),
            ('SBI Balanced Advantage Fund', 'SBIBALADV', ASSET_MUTUAL_FUND, 2200.0, 38.00, 47.60, -0.3, '2026-04-10', 'Dynamic asset allocation balanced fund'),
            ('Nippon India Growth Fund', 'NIPPONGROW', ASSET_MUTUAL_FUND, 180.0, 280.00, 365.00, 1.1, '2026-02-20', 'Mid-cap growth wealth compounder'),
            ('HDFC Corporate Bond Debt Fund', 'HDFCCORP', 'Debt', 3500.0, 24.50, 27.80, 0.05, '2026-01-18', 'AAA-rated corporate debt fixed income'),
            ('Sovereign Gold Bond 2026 Series', 'SGB2026', 'Gold', 25.0, 6200.00, 7650.00, 0.7, '2026-01-10', 'RBI sovereign gold bond with 2.5% coupon'),
            ('Liquid Bank Cash Reserve', 'CASH-INR', 'Cash', 1.0, 125000.00, 125000.00, 0.0, '2026-01-01', 'Liquid short-term emergency buffer')
        ]

    for h in holdings_spec:
        inv = Investment(
            user_id=user.id,
            asset_name=h[0],
            ticker=h[1],
            asset_type=h[2],
            quantity=h[3],
            purchase_price=h[4],
            current_price=h[5],
            day_change_pct=h[6],
            purchase_date=h[7],
            notes=h[8]
        )
        db.session.add(inv)
    db.session.commit()

    seeded_invs = Investment.query.filter_by(user_id=user.id).all()
    total_inv = round(sum(i.invested_value for i in seeded_invs), 2)
    total_cur = round(sum(i.current_value for i in seeded_invs), 2)
    real_ret_pct = round(((total_cur - total_inv) / total_inv) * 100.0, 2) if total_inv > 0 else 0.0
    weighted_bench = _compute_weighted_expected_return(seeded_invs)

    history_scales = [
        ('2026-06-01', 0.88, 0.15),
        ('2026-07-01', 0.90, 0.30),
        ('2026-08-01', 0.92, 0.45),
        ('2026-09-01', 0.95, 0.62),
        ('2026-10-01', 0.97, 0.80),
        ('2026-11-01', 0.99, 0.92),
        (datetime.now().strftime('%Y-%m-%d'), 1.00, 1.00)
    ]

    for dt_str, inv_scale, ret_scale in history_scales:
        snap_inv = round(total_inv * inv_scale, 2)
        snap_ret = round(real_ret_pct * ret_scale, 2)
        snap_val = round(snap_inv * (1.0 + (snap_ret / 100.0)), 2) if ret_scale < 1.0 else total_cur
        snap_bench = round(weighted_bench * ret_scale, 2)
        ph = PortfolioHistory(
            user_id=user.id,
            date=dt_str,
            invested_total=snap_inv,
            portfolio_value=snap_val,
            portfolio_return_pct=snap_ret,
            benchmark_return_pct=snap_bench
        )
        db.session.add(ph)

    if is_usd:
        goals_spec = [
            ('Buy a Home', 'Home', 450000.0, 145000.0, '2030-12-31', 9.5, [
                (15000.0, '2026-09-15', 'Q3 savings transfer towards down payment'),
                (18000.0, '2026-10-20', 'Annual performance bonus allocation'),
                (12000.0, '2026-11-10', 'Monthly systematic goal contribution')
            ]),
            ('Retirement Corpus', 'Retirement', 1200000.0, 280000.0, '2045-06-30', 11.0, [
                (8500.0, '2026-08-30', '401k IRA monthly contribution'),
                (9200.0, '2026-09-30', 'Index SIP automated allocation'),
                (9500.0, '2026-10-31', 'Retirement portfolio rebalancing sum')
            ]),
            ('Europe Family Vacation', 'Travel', 15000.0, 11200.0, '2027-08-15', 7.5, [
                (2500.0, '2026-09-05', 'Flight tickets savings deposit'),
                (3200.0, '2026-10-12', 'Hotel booking reserve fund')
            ]),
            ('Higher Education Reserve', 'Education', 120000.0, 52000.0, '2032-05-31', 10.5, [
                (4500.0, '2026-08-14', 'College 529 plan deposit'),
                (5000.0, '2026-10-18', 'Academic semester fund allocation')
            ])
        ]
    else:
        goals_spec = [
            ('Buy a Dream Home', 'Home', 8500000.0, 2850000.0, '2030-12-31', 9.5, [
                (350000.0, '2026-09-15', 'Down payment fixed deposit allocation'),
                (450000.0, '2026-10-20', 'Diwali festive bonus contribution'),
                (150000.0, '2026-11-10', 'Monthly systematic housing fund SIP')
            ]),
            ('Retirement Freedom Corpus', 'Retirement', 25000000.0, 6200000.0, '2045-06-30', 11.0, [
                (120000.0, '2026-08-30', 'NPS and PPF annual allocation'),
                (150000.0, '2026-09-30', 'Equity mutual fund retirement SIP'),
                (150000.0, '2026-10-31', 'Monthly index compounder deposit')
            ]),
            ('Europe Family Vacation', 'Travel', 650000.0, 480000.0, '2027-08-15', 7.5, [
                (75000.0, '2026-09-05', 'Flight booking installment savings'),
                (95000.0, '2026-10-12', 'Hotel reservation advance fund')
            ]),
            ('Child Higher Education Fund', 'Education', 3500000.0, 1450000.0, '2032-05-31', 10.5, [
                (85000.0, '2026-08-14', 'Children education hybrid fund deposit'),
                (95000.0, '2026-10-18', 'Target maturity debt fund contribution')
            ])
        ]

    for g in goals_spec:
        goal = Goal(
            user_id=user.id,
            goal_name=g[0],
            goal_type=g[1],
            target_amount=g[2],
            current_amount=g[3],
            target_date=g[4],
            expected_return_rate=g[5],
            status=STATUS_ON_TRACK
        )
        db.session.add(goal)
        db.session.flush()
        goal.status = goal.computed_status

        for txn in g[6]:
            gt = GoalTransaction(
                goal_id=goal.id,
                amount=txn[0],
                date=txn[1],
                notes=txn[2]
            )
            db.session.add(gt)

    db.session.commit()


def init_seed_demo_accounts():
    ensure_schema_migrations()
    demo_specs = [
        {
            'fullname': 'Sarah Vance',
            'email': 'admin@finance.com',
            'seed_secret': os.environ.get('DEMO_ADMIN_SECRET', 'admin123'),
            'role': 'admin',
            'business': 'FinAxis Enterprise Holdings',
            'age': 36,
            'phone': '+91 98201 44521',
            'country': 'India',
            'currency': 'INR',
            'theme': 'light',
            'address': 'Level 14, Cyber City, Phase II, Gurugram, Haryana',
            'total_income': 3500000.0,
            'income_sources': 'Enterprise Platform SaaS, Merchant Processing Fees',
            'financial_preferences': 'Aggressive Growth, SOC2 Compliance, Multi-Entity Consolidation'
        },
        {
            'fullname': 'Marcus Hayes',
            'email': 'shop@metrostore.com',
            'seed_secret': os.environ.get('DEMO_SHOP_SECRET', 'shop123'),
            'role': 'shop_owner',
            'business': 'Metro Mart Superstore & Retail',
            'age': 42,
            'phone': '+91 98450 12890',
            'country': 'India',
            'currency': 'INR',
            'theme': 'light',
            'address': 'Shop #12-14, Commercial Market, Indiranagar, Bengaluru, Karnataka',
            'total_income': 1850000.0,
            'income_sources': 'Storefront POS Sales, Online Delivery Orders',
            'financial_preferences': 'Cashflow Maximization, Inventory Cost Reduction'
        },
        {
            'fullname': 'Elena Rostova',
            'email': 'user@personal.com',
            'seed_secret': os.environ.get('DEMO_USER_SECRET', 'user123'),
            'role': 'user',
            'business': None,
            'age': 29,
            'phone': '+1 415 555 2671',
            'country': 'United States',
            'currency': 'USD',
            'theme': 'light',
            'address': 'Apt 402, Highline Residency, Bandra West, Mumbai, Maharashtra',
            'total_income': 120000.0,
            'income_sources': 'Corporate Salary, Advisory Consulting',
            'financial_preferences': 'Index Funds SIP, Emergency Fund 6-Months, Debt Free'
        }
    ]

    for spec in demo_specs:
        existing = User.query.filter_by(email=spec['email']).first()
        if not existing:
            user = User(
                fullname=spec['fullname'],
                email=spec['email'],
                password=generate_password_hash(spec['seed_secret']),
                role=spec['role'],
                business_name=spec['business'],
                age=spec['age'],
                phone=spec['phone'],
                country=spec['country'],
                currency=spec['currency'],
                theme=spec['theme'],
                address=spec['address'],
                total_income=spec['total_income'],
                income_sources=spec['income_sources'],
                financial_preferences=spec['financial_preferences']
            )
            db.session.add(user)
            db.session.commit()
            seed_user_financial_profile(user)
        else:
            ensure_multi_year_demo_history(existing)
            seed_user_investments_and_goals(existing)


def _build_expense_donut(transactions):
    expense_by_cat = {}
    for t in transactions:
        if t.txn_type == 'expense':
            expense_by_cat[t.category] = expense_by_cat.get(t.category, 0.0) + t.amount

    donut_labels = list(expense_by_cat.keys())
    donut_data = [round(expense_by_cat[k], 2) for k in donut_labels]
    donut_colors = [CHART_PALETTE[i % len(CHART_PALETTE)] for i in range(len(donut_labels))]

    donut_items = []
    tot_exp = sum(donut_data)
    for idx, name in enumerate(donut_labels):
        val = donut_data[idx]
        pct = round((val / tot_exp * 100), 1) if tot_exp > 0 else 0
        donut_items.append({'name': name, 'amount': val, 'pct': pct, 'color': donut_colors[idx]})

    donut_items.sort(key=lambda x: x['amount'], reverse=True)
    return donut_labels, donut_data, donut_colors, donut_items


def _build_monthly_trends(transactions, today_str=None):
    cutoff = today_str or datetime.now().strftime('%Y-%m-%d')
    months = get_last_6_months()
    income_by_month = {m['key']: 0.0 for m in months}
    expense_by_month = {m['key']: 0.0 for m in months}

    for t in transactions:
        if not t.date or t.date > cutoff:
            continue
        mo_key = t.date[:7]
        if mo_key in income_by_month and t.txn_type == 'income':
            income_by_month[mo_key] += t.amount
        elif mo_key in expense_by_month and t.txn_type == 'expense':
            expense_by_month[mo_key] += t.amount

    trend_labels = [m['short_label'] for m in months]
    trend_income = [round(income_by_month[m['key']], 2) for m in months]
    trend_expense = [round(expense_by_month[m['key']], 2) for m in months]
    return trend_labels, trend_income, trend_expense


@app.route('/')
def index():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    return render_template('landing.html', page_title='FinAxis — Modern Personal & Business Finance')


@app.route('/welcome')
def welcome_landing():
    return render_template('landing.html', page_title='FinAxis — Modern Personal & Business Finance')


def _format_month_label(ym_key):
    try:
        return datetime.strptime(ym_key, '%Y-%m').strftime(FMT_MONTH_LABEL)
    except ValueError:
        return ym_key


def _resolve_period_scope(all_txns, default_period='month'):
    keys = get_period_keys()
    cutoff = keys['today_str']
    period = request.args.get('period', default_period).strip().lower()
    if period not in ('month', 'year', 'all'):
        period = default_period

    year_param = request.args.get('year', '').strip()
    month_param = request.args.get('month', '').strip()
    target_month = month_param if re.match(RE_YEAR_MONTH, month_param) else keys['current_month_key']
    target_year = year_param if re.match(RE_YEAR_ONLY, year_param) else keys['current_year_key']

    actual_all = [t for t in all_txns if not is_future_txn(t, cutoff)]
    if period == 'month':
        scoped_all = [t for t in all_txns if t.date and t.date.startswith(target_month)]
        scoped_actual = [t for t in actual_all if t.date and t.date.startswith(target_month)]
        m_label = _format_month_label(target_month)
        period_label = f'This Month — {m_label}' if target_month == keys['current_month_key'] else m_label
    elif period == 'year':
        scoped_all = [t for t in all_txns if t.date and t.date.startswith(target_year)]
        scoped_actual = [t for t in actual_all if t.date and t.date.startswith(target_year)]
        period_label = f'This Year — {target_year}' if target_year == keys['current_year_key'] else f'Year {target_year}'
    else:
        scoped_all = all_txns
        scoped_actual = actual_all
        period_label = 'All Time'

    return {
        'keys': keys,
        'period': period,
        'target_month': target_month,
        'target_year': target_year,
        'period_label': period_label,
        'scoped_all': scoped_all,
        'scoped_actual': scoped_actual,
        'actual_all': actual_all
    }


def _apply_date_filters_to_query(query, year_filter, month_filter, keys):
    active_date = False
    if month_filter == 'this_month':
        return query.filter(Transaction.date.like(f"{keys['current_month_key']}%")), True
    if month_filter == 'last_month':
        return query.filter(Transaction.date.like(f"{keys['prev_month_key']}%")), True
    if re.match(RE_YEAR_MONTH, month_filter):
        return query.filter(Transaction.date.like(f'{month_filter}%')), True

    if re.match(RE_YEAR_ONLY, year_filter) and re.match(r'^(0[1-9]|1[0-2])$', month_filter):
        return query.filter(Transaction.date.like(f'{year_filter}-{month_filter}%')), True
    if re.match(RE_YEAR_ONLY, year_filter):
        return query.filter(Transaction.date.like(f'{year_filter}%')), True
    if re.match(r'^(0[1-9]|1[0-2])$', month_filter):
        return query.filter(Transaction.date.like(f'____-{month_filter}-%')), True
    return query, active_date


def _build_filtered_ledger(user_id, txn_type):
    keys = get_period_keys()
    cutoff = keys['today_str']
    query = Transaction.query.filter_by(user_id=user_id, txn_type=txn_type)

    search = request.args.get('q', '').strip()
    cat_filter = request.args.get('category', '').strip()
    mode_filter = request.args.get('mode', '').strip()
    year_filter = request.args.get('year', '').strip()
    month_filter = request.args.get('month', '').strip()

    if search:
        query = query.filter((Transaction.title.ilike(f'%{search}%')) | (Transaction.notes.ilike(f'%{search}%')))
    if cat_filter:
        query = query.filter_by(category=cat_filter)
    if mode_filter:
        query = query.filter_by(payment_mode=mode_filter)

    query, date_filtered = _apply_date_filters_to_query(query, year_filter, month_filter, keys)
    transactions = query.order_by(Transaction.date.desc(), Transaction.id.desc()).all()

    all_txns = Transaction.query.filter_by(user_id=user_id, txn_type=txn_type).all()
    actual_txns = [t for t in all_txns if not is_future_txn(t, cutoff)]

    this_month_txns = [t for t in actual_txns if t.date and t.date.startswith(keys['current_month_key'])]
    prev_month_txns = [t for t in actual_txns if t.date and t.date.startswith(keys['prev_month_key'])]
    this_year_txns = [t for t in actual_txns if t.date and t.date.startswith(keys['current_year_key'])]

    this_month_total = round(sum(t.amount for t in this_month_txns), 2)
    prev_month_total = round(sum(t.amount for t in prev_month_txns), 2)
    this_year_total = round(sum(t.amount for t in this_year_txns), 2)
    all_time_total = round(sum(t.amount for t in actual_txns), 2)
    elapsed_months = max(keys['now'].month, 1)
    this_year_monthly_avg = round(this_year_total / elapsed_months, 2)
    month_delta = compute_pct_change(this_month_total, prev_month_total, keys['prev_month_label'])

    filtered_total = round(sum(t.amount for t in transactions), 2)
    year_set = {t.date[:4] for t in all_txns if t.date and len(t.date) >= 4}
    year_set.add(keys['current_year_key'])
    year_options = sorted(year_set, reverse=True)
    month_num_options = [
        {'value': f'{idx:02d}', 'label': MONTH_NAMES[idx - 1]}
        for idx in range(1, 13)
    ]

    return {
        'transactions': transactions,
        'filtered_total': filtered_total,
        'this_month_total': this_month_total,
        'this_month_count': len(this_month_txns),
        'month_delta': month_delta,
        'current_month_label': keys['current_month_label'],
        'this_year_total': this_year_total,
        'this_year_monthly_avg': this_year_monthly_avg,
        'current_year_key': keys['current_year_key'],
        'all_time_total': all_time_total,
        'all_time_count': len(actual_txns),
        'categories': sorted({t.category for t in all_txns}),
        'payment_modes': sorted({t.payment_mode for t in all_txns if t.payment_mode}),
        'year_options': year_options,
        'month_num_options': month_num_options,
        'search': search,
        'selected_category': cat_filter,
        'selected_mode': mode_filter,
        'selected_year': year_filter,
        'selected_month': month_filter,
        'is_filtered': bool(search or cat_filter or mode_filter or date_filtered),
        'accounts': Account.query.filter_by(user_id=user_id).all()
    }


def _compute_dashboard_comparisons(period, keys, actual_all, total_income, total_expense):
    if period == 'month':
        prev_prefix = keys['prev_month_key']
        prev_label = keys['prev_month_label']
    elif period == 'year':
        prev_prefix = keys['prev_year_key']
        prev_label = keys['prev_year_key']
    else:
        return None, None

    prev_in = round(sum(t.amount for t in actual_all if t.txn_type == 'income' and t.date and t.date.startswith(prev_prefix)), 2)
    prev_out = round(sum(t.amount for t in actual_all if t.txn_type == 'expense' and t.date and t.date.startswith(prev_prefix)), 2)
    return (
        compute_pct_change(total_income, prev_in, prev_label),
        compute_pct_change(total_expense, prev_out, prev_label)
    )


def _compute_dashboard_budget_kpi(user_id, budgets, period, keys):
    use_yearly = (period == 'year') and any(b.period == 'Yearly' for b in budgets)
    if use_yearly:
        target_budgets = [b for b in budgets if b.period == 'Yearly']
        scope_label = f"Yearly-Specific Budgets ({keys['current_year_key']})"
    else:
        target_budgets = [b for b in budgets if b.period == 'Monthly']
        scope_label = f"Monthly Budgets ({keys['current_month_label']})"

    total_allocated = round(sum(b.allocated for b in target_budgets), 2)
    spends = compute_all_budget_spends(user_id, target_budgets, keys['current_month_key'], keys['current_year_key'], keys['today_str'])
    total_spent = round(sum(spends.get(b.id, 0.0) for b in target_budgets), 2)
    utilization = round((total_spent / total_allocated * 100), 1) if total_allocated > 0 else 0.0
    variance = round(total_allocated - total_spent, 2)
    return total_allocated, total_spent, utilization, variance, scope_label, use_yearly


@app.route('/dashboard')
@login_required
def dashboard():
    all_transactions = Transaction.query.filter_by(user_id=current_user.id).order_by(Transaction.date.desc(), Transaction.id.desc()).all()
    scope = _resolve_period_scope(all_transactions, default_period='month')
    keys = scope['keys']
    period = scope['period']
    scoped_actual = scope['scoped_actual']
    scoped_all = scope['scoped_all']

    budgets = list(current_user.budgets)
    accounts = list(current_user.accounts)

    income_txns = [t for t in scoped_actual if t.txn_type == 'income']
    expense_txns = [t for t in scoped_actual if t.txn_type == 'expense']
    total_income = round(sum(t.amount for t in income_txns), 2)
    total_expense = round(sum(t.amount for t in expense_txns), 2)
    net_profit = round(total_income - total_expense, 2)
    operating_margin = round((net_profit / total_income * 100), 1) if total_income > 0 else 0.0
    spend_pct = round((total_expense / total_income * 100), 1) if total_income > 0 else 0.0

    income_delta, expense_delta = _compute_dashboard_comparisons(period, keys, scope['actual_all'], total_income, total_expense)
    total_allocated, total_budget_spent, budget_utilization, budget_variance, budget_scope_label, is_yearly_budget_scope = _compute_dashboard_budget_kpi(
        current_user.id, budgets, period, keys
    )

    donut_labels, donut_data, donut_colors, donut_items = _build_expense_donut(scoped_actual)
    trend_labels, trend_income, trend_expense = _build_monthly_trends(all_transactions, keys['today_str'])
    mom_comparison = _build_month_comparison(current_user.id, keys['current_month_key'], keys['prev_month_key'])
    wealth_plan = _build_savings_and_wealth_plan(current_user, mom_comparison)
    health_scores = _compute_financial_health_profile(current_user)

    return render_template(
        'dashboard.html',
        active_page='dashboard',
        page_title='Dashboard',
        period=period,
        period_label=scope['period_label'],
        quick_spend_presets=_build_quick_spend_presets(current_user.currency or 'INR'),
        current_month_label=keys['current_month_label'],
        current_year_key=keys['current_year_key'],
        transactions=[t for t in scoped_all if t.txn_type != 'transfer'][:8],
        income_count=len(income_txns),
        expense_count=len(expense_txns),
        spend_pct=spend_pct,
        income_delta=income_delta,
        expense_delta=expense_delta,
        budgets=budgets,
        accounts=accounts,
        total_income=total_income,
        total_expense=total_expense,
        net_profit=net_profit,
        operating_margin=operating_margin,
        total_allocated=total_allocated,
        total_budget_spent=total_budget_spent,
        budget_utilization=budget_utilization,
        budget_variance=budget_variance,
        budget_scope_label=budget_scope_label,
        is_yearly_budget_scope=is_yearly_budget_scope,
        donut_labels=donut_labels,
        donut_data=donut_data,
        donut_colors=donut_colors,
        donut_items=donut_items,
        trend_labels=trend_labels,
        trend_income=trend_income,
        trend_expense=trend_expense,
        mom_comparison=mom_comparison,
        wealth_plan=wealth_plan,
        health_scores=health_scores
    )


@app.route('/expenses')
@login_required
def expenses():
    data = _build_filtered_ledger(current_user.id, 'expense')
    keys = get_period_keys()
    cutoff = keys['today_str']
    month_key = keys['current_month_key']
    this_month_income = round(float(db.session.query(func.coalesce(func.sum(Transaction.amount), 0.0)).filter(
        Transaction.user_id == current_user.id,
        Transaction.txn_type == 'income',
        Transaction.date.like(f'{month_key}%'),
        Transaction.date <= cutoff
    ).scalar() or 0.0), 2)
    this_month_remaining = round(this_month_income - data['this_month_total'], 2)

    monthly_budgets = BudgetCategory.query.filter_by(user_id=current_user.id, period='Monthly').all()
    monthly_budget_allocated = round(sum(b.allocated for b in monthly_budgets), 2)
    monthly_budget_spent = round(sum(
        compute_budget_spent(current_user.id, b, month_key, keys['current_year_key'], cutoff)
        for b in monthly_budgets
    ), 2)
    monthly_budget_remaining = round(monthly_budget_allocated - monthly_budget_spent, 2)

    return render_template(
        'expenses.html',
        active_page='expenses',
        page_title='Expenses',
        this_month_income=this_month_income,
        this_month_remaining=this_month_remaining,
        monthly_budget_allocated=monthly_budget_allocated,
        monthly_budget_spent=monthly_budget_spent,
        monthly_budget_remaining=monthly_budget_remaining,
        **data
    )


@app.route('/income')
@login_required
def income():
    data = _build_filtered_ledger(current_user.id, 'income')
    return render_template(
        'income.html',
        active_page='income',
        page_title='Income',
        **data
    )


@app.route('/budgets')
@login_required
def budgets():
    keys = get_period_keys()
    cutoff = keys['today_str']
    selected_month = request.args.get('month', '').strip()
    if not re.match(RE_YEAR_MONTH, selected_month):
        selected_month = keys['current_month_key']
    selected_year = request.args.get('year', '').strip()
    if not re.match(RE_YEAR_ONLY, selected_year):
        selected_year = keys['current_year_key']
    active_tab = request.args.get('tab', 'monthly').strip().lower()
    if active_tab not in ('monthly', 'yearly'):
        active_tab = 'monthly'

    budgets_list = BudgetCategory.query.filter_by(user_id=current_user.id).all()
    all_txns = Transaction.query.filter_by(user_id=current_user.id).all()
    actual_txns = [t for t in all_txns if not is_future_txn(t, cutoff)]

    monthly_budgets = []
    yearly_budgets = []
    spends_map = compute_all_budget_spends(current_user.id, budgets_list, selected_month, selected_year, cutoff)
    for b in budgets_list:
        item = build_live_budget_item(b, spends_map.get(b.id, 0.0))
        if b.period == 'Monthly':
            monthly_budgets.append(item)
        else:
            yearly_budgets.append(item)

    total_monthly_allocated = round(sum(b['allocated'] for b in monthly_budgets), 2)
    total_monthly_spent = round(sum(b['spent'] for b in monthly_budgets), 2)
    monthly_pct = round((total_monthly_spent / total_monthly_allocated * 100), 1) if total_monthly_allocated > 0 else 0.0

    total_yearly_allocated = round(sum(b['allocated'] for b in yearly_budgets), 2)
    total_yearly_spent = round(sum(b['spent'] for b in yearly_budgets), 2)
    yearly_pct = round((total_yearly_spent / total_yearly_allocated * 100), 1) if total_yearly_allocated > 0 else 0.0
    annualized_monthly_budget = round(total_monthly_allocated * 12.0, 2)

    monthly_income = round(sum(t.amount for t in actual_txns if t.txn_type == 'income' and t.date.startswith(selected_month)), 2)
    yearly_income = round(sum(t.amount for t in actual_txns if t.txn_type == 'income' and t.date.startswith(selected_year)), 2)
    monthly_total_expenses = round(sum(t.amount for t in actual_txns if t.txn_type == 'expense' and t.date.startswith(selected_month)), 2)
    yearly_total_expenses = round(sum(t.amount for t in actual_txns if t.txn_type == 'expense' and t.date.startswith(selected_year)), 2)
    monthly_net_savings = round(monthly_income - monthly_total_expenses, 2)
    yearly_net_savings = round(yearly_income - yearly_total_expenses, 2)

    month_set = {t.date[:7] for t in all_txns if t.date and len(t.date) >= 7}
    month_set.update([keys['current_month_key'], selected_month])
    available_months = [{'key': mk, 'label': _format_month_label(mk)} for mk in sorted(month_set, reverse=True)]

    year_set = {t.date[:4] for t in all_txns if t.date and len(t.date) >= 4}
    year_set.update([keys['current_year_key'], selected_year])
    available_years = sorted(year_set, reverse=True)

    return render_template(
        'budgets.html',
        active_page='budgets',
        page_title='Budgets',
        active_tab=active_tab,
        selected_month=selected_month,
        selected_month_label=_format_month_label(selected_month),
        selected_year=selected_year,
        available_months=available_months,
        available_years=available_years,
        monthly_budgets=monthly_budgets,
        yearly_budgets=yearly_budgets,
        total_monthly_allocated=total_monthly_allocated,
        total_monthly_spent=total_monthly_spent,
        monthly_pct=monthly_pct,
        total_yearly_allocated=total_yearly_allocated,
        total_yearly_spent=total_yearly_spent,
        total_yearly_budget_spent=total_yearly_spent,
        yearly_pct=yearly_pct,
        annualized_monthly_budget=annualized_monthly_budget,
        monthly_income=monthly_income,
        yearly_income=yearly_income,
        monthly_total_expenses=monthly_total_expenses,
        yearly_total_expenses=yearly_total_expenses,
        monthly_net_savings=monthly_net_savings,
        yearly_net_savings=yearly_net_savings
    )


def _parse_budget_inputs():
    name = request.form.get('name', '').strip()
    allocated = parse_finite_float(request.form.get('allocated', ''))
    period = request.form.get('period', 'Monthly').strip()
    threshold_str = request.form.get('alert_threshold', '80').strip()

    try:
        threshold = int(threshold_str) if threshold_str else 80
    except ValueError:
        return None, 'Alert threshold must be a whole number between 1 and 100.'

    if not name:
        return None, 'Budget category name is required.'
    if allocated is None or allocated <= 0:
        return None, 'Budget limit must be a valid positive number.'
    if period not in VALID_BUDGET_PERIODS:
        return None, 'Budget period must be Monthly or Yearly.'
    if not (1 <= threshold <= 100):
        return None, 'Alert threshold must be between 1% and 100%.'

    return {
        'name': name,
        'allocated': round(allocated, 2),
        'period': period,
        'threshold': threshold
    }, None


@app.route('/add-budget', methods=['POST'])
@login_required
def add_budget():
    parsed, err = _parse_budget_inputs()
    if err or not parsed:
        flash(err or 'Unable to save budget.', 'danger')
        return redirect(url_for('budgets'))

    existing = BudgetCategory.query.filter(
        BudgetCategory.user_id == current_user.id,
        func.lower(BudgetCategory.name) == parsed['name'].lower(),
        BudgetCategory.period == parsed['period']
    ).first()
    if existing:
        existing.allocated = parsed['allocated']
        existing.alert_threshold = parsed['threshold']
        existing.spent = compute_budget_spent(current_user.id, existing)
        flash(f'Budget for "{parsed["name"]}" ({parsed["period"]}) updated successfully.', 'success')
    else:
        new_b = BudgetCategory(
            user_id=current_user.id,
            name=parsed['name'],
            allocated=parsed['allocated'],
            spent=0.0,
            period=parsed['period'],
            alert_threshold=parsed['threshold']
        )
        new_b.spent = compute_budget_spent(current_user.id, new_b)
        db.session.add(new_b)
        flash(f'New {parsed["period"]} budget "{parsed["name"]}" created.', 'success')

    db.session.commit()
    return redirect(url_for('budgets'))


@app.route('/edit-budget/<int:budget_id>', methods=['POST'])
@login_required
def edit_budget(budget_id):
    budget = BudgetCategory.query.filter_by(id=budget_id, user_id=current_user.id).first()
    if not budget:
        flash('Budget category not found.', 'danger')
        return redirect(url_for('budgets'))

    parsed, err = _parse_budget_inputs()
    if err or not parsed:
        flash(err or 'Unable to update budget.', 'danger')
        return redirect(url_for('budgets'))

    budget.name = parsed['name']
    budget.allocated = parsed['allocated']
    budget.period = parsed['period']
    budget.alert_threshold = parsed['threshold']
    budget.spent = compute_budget_spent(current_user.id, budget)

    db.session.commit()
    flash(f'Budget "{budget.name}" updated successfully.', 'success')
    return redirect(url_for('budgets'))


@app.route('/delete-budget/<int:budget_id>', methods=['POST'])
@login_required
def delete_budget(budget_id):
    b = BudgetCategory.query.filter_by(id=budget_id, user_id=current_user.id).first()
    if b:
        db.session.delete(b)
        db.session.commit()
        flash('Budget category removed.', 'info')
    return redirect(url_for('budgets'))


def _build_history_monthly_rows(selected_year, actual_txns, all_txns, current_month_key):
    rows = []
    for m_idx in range(1, 13):
        mo_key = f'{selected_year}-{m_idx:02d}'
        m_actual = [t for t in actual_txns if t.txn_type in REGULAR_TXN_TYPES and t.date and t.date.startswith(mo_key)]
        m_display = [t for t in all_txns if t.txn_type in REGULAR_TXN_TYPES and t.date and t.date.startswith(mo_key)]
        m_in = round(sum(t.amount for t in m_actual if t.txn_type == 'income'), 2)
        m_out = round(sum(t.amount for t in m_actual if t.txn_type == 'expense'), 2)
        m_save = round(m_in - m_out, 2)
        m_rate = round((m_save / m_in * 100), 1) if m_in > 0 else 0.0
        rows.append({
            'month_num': f'{m_idx:02d}',
            'month_key': mo_key,
            'month_label': f'{MONTH_NAMES[m_idx - 1]} {selected_year}',
            'short_label': MONTH_SHORT_NAMES[m_idx - 1],
            'is_current': mo_key == current_month_key,
            'income': m_in,
            'expense': m_out,
            'savings': m_save,
            'savings_rate': m_rate,
            'count': len(m_actual),
            'txns': m_display
        })
    return rows


@app.route('/history')
@login_required
def history():
    keys = get_period_keys()
    cutoff = keys['today_str']
    all_txns = Transaction.query.filter_by(user_id=current_user.id).order_by(Transaction.date.desc(), Transaction.id.desc()).all()
    actual_txns = [t for t in all_txns if not is_future_txn(t, cutoff)]

    all_time_income = round(sum(t.amount for t in actual_txns if t.txn_type == 'income'), 2)
    all_time_expense = round(sum(t.amount for t in actual_txns if t.txn_type == 'expense'), 2)
    all_time_savings = round(all_time_income - all_time_expense, 2)
    all_time_rate = round((all_time_savings / all_time_income * 100), 1) if all_time_income > 0 else 0.0

    year_set = {t.date[:4] for t in actual_txns if t.date and len(t.date) >= 4}
    year_set.add(keys['current_year_key'])
    years_desc = sorted(year_set, reverse=True)
    years_asc = sorted(year_set)

    year_cards = []
    for yr in years_desc:
        y_txns = [t for t in actual_txns if t.date and t.date.startswith(yr)]
        y_in = round(sum(t.amount for t in y_txns if t.txn_type == 'income'), 2)
        y_out = round(sum(t.amount for t in y_txns if t.txn_type == 'expense'), 2)
        y_save = round(y_in - y_out, 2)
        y_rate = round((y_save / y_in * 100), 1) if y_in > 0 else 0.0
        year_cards.append({
            'year': yr,
            'income': y_in,
            'expense': y_out,
            'savings': y_save,
            'savings_rate': y_rate,
            'count': len(y_txns)
        })

    years_span_label = f'{years_asc[0]} – {years_asc[-1]}' if len(years_asc) > 1 else years_asc[0]
    best_saving_year = max(year_cards, key=lambda item: item['savings']) if year_cards else None

    year_map = {c['year']: c for c in year_cards}
    yoy_labels = years_asc
    yoy_income = [year_map[y]['income'] for y in years_asc]
    yoy_expense = [year_map[y]['expense'] for y in years_asc]

    req_year = request.args.get('year', '').strip()
    selected_year = req_year if req_year in year_set else keys['current_year_key']
    monthly_rows = _build_history_monthly_rows(selected_year, actual_txns, all_txns, keys['current_month_key'])

    return render_template(
        'history.html',
        active_page='history',
        page_title='Financial History',
        all_time_income=all_time_income,
        all_time_expense=all_time_expense,
        all_time_savings=all_time_savings,
        all_time_rate=all_time_rate,
        years_count=len(years_asc),
        years_span_label=years_span_label,
        best_saving_year=best_saving_year,
        year_cards=year_cards,
        selected_year=selected_year,
        yoy_labels=yoy_labels,
        yoy_income=yoy_income,
        yoy_expense=yoy_expense,
        monthly_rows=monthly_rows,
        m_labels=[r['short_label'] for r in monthly_rows],
        m_income=[r['income'] for r in monthly_rows],
        m_expense=[r['expense'] for r in monthly_rows],
        m_savings=[r['savings'] for r in monthly_rows]
    )


def _shift_month_key(ym_key, delta_months):
    year, month = int(ym_key[:4]), int(ym_key[5:7])
    total = (year * 12 + (month - 1)) + delta_months
    new_year, new_month_zero = divmod(total, 12)
    return f'{new_year:04d}-{new_month_zero + 1:02d}'


def _is_valid_month_key(val):
    if not val or not re.match(RE_YEAR_MONTH, val):
        return False
    month_num = int(val[5:7])
    return 1 <= month_num <= 12


def _get_available_month_keys(user_id):
    keys = get_period_keys()
    cutoff = keys['today_str']
    txns = Transaction.query.filter(
        Transaction.user_id == user_id,
        Transaction.date <= cutoff
    ).all()
    month_set = {
        t.date[:7] for t in txns
        if t.date and len(t.date) >= 7 and _is_valid_month_key(t.date[:7])
    }
    month_set.update([
        keys['current_month_key'],
        keys['prev_month_key'],
        _shift_month_key(keys['current_month_key'], -2)
    ])
    return [
        {'key': mk, 'label': _format_month_label(mk)}
        for mk in sorted(month_set, reverse=True)
    ]


def _classify_category_movement(amt_a, amt_b):
    diff = round(amt_a - amt_b, 2)
    if amt_b == 0 and amt_a > 0:
        return diff, None, 'New'
    if amt_a == 0 and amt_b > 0:
        return diff, -100.0, 'Stopped'
    if diff == 0:
        return 0.0, 0.0, STATUS_UNCHANGED
    pct = round((diff / amt_b) * 100, 1) if amt_b > 0 else None
    status = STATUS_INCREASED if diff > 0 else STATUS_DECREASED
    return diff, pct, status


def _build_category_deltas(txns_a, txns_b, txn_type):
    map_a = {}
    map_b = {}
    for t in txns_a:
        if t.txn_type == txn_type:
            map_a[t.category] = round(map_a.get(t.category, 0.0) + t.amount, 2)
    for t in txns_b:
        if t.txn_type == txn_type:
            map_b[t.category] = round(map_b.get(t.category, 0.0) + t.amount, 2)

    all_cats = sorted(set(map_a.keys()) | set(map_b.keys()))
    rows = []
    for cat in all_cats:
        amt_a = round(map_a.get(cat, 0.0), 2)
        amt_b = round(map_b.get(cat, 0.0), 2)
        diff, pct_change, status = _classify_category_movement(amt_a, amt_b)
        is_good = (diff <= 0) if txn_type == 'expense' else (diff >= 0)
        rows.append({
            'name': cat,
            'amount_a': amt_a,
            'amount_b': amt_b,
            'diff': diff,
            'abs_diff': round(abs(diff), 2),
            'pct_change': pct_change,
            'status': status,
            'is_good': is_good
        })
    rows.sort(key=lambda r: (r['abs_diff'], r['amount_a']), reverse=True)
    return rows


def _build_month_comparison(user_id, month_a, month_b):
    keys = get_period_keys()
    cutoff = keys['today_str']
    month_a_label = _format_month_label(month_a)
    month_b_label = _format_month_label(month_b)

    txns_a = Transaction.query.filter(
        Transaction.user_id == user_id,
        Transaction.date.like(f'{month_a}%'),
        Transaction.date <= cutoff
    ).all()
    txns_b = Transaction.query.filter(
        Transaction.user_id == user_id,
        Transaction.date.like(f'{month_b}%'),
        Transaction.date <= cutoff
    ).all()

    income_a = round(sum(t.amount for t in txns_a if t.txn_type == 'income'), 2)
    income_b = round(sum(t.amount for t in txns_b if t.txn_type == 'income'), 2)
    income_diff = round(income_a - income_b, 2)
    income_pct = compute_pct_change(income_a, income_b, month_b_label)

    expense_a = round(sum(t.amount for t in txns_a if t.txn_type == 'expense'), 2)
    expense_b = round(sum(t.amount for t in txns_b if t.txn_type == 'expense'), 2)
    expense_diff = round(expense_a - expense_b, 2)
    expense_pct = compute_pct_change(expense_a, expense_b, month_b_label)

    savings_a = round(income_a - expense_a, 2)
    savings_b = round(income_b - expense_b, 2)
    savings_diff = round(savings_a - savings_b, 2)
    savings_pct = compute_pct_change(savings_a, savings_b, month_b_label)

    savings_rate_a = round((savings_a / income_a) * 100, 1) if income_a > 0 else 0.0
    savings_rate_b = round((savings_b / income_b) * 100, 1) if income_b > 0 else 0.0
    savings_rate_diff = round(savings_rate_a - savings_rate_b, 1)

    expense_categories = _build_category_deltas(txns_a, txns_b, 'expense')
    income_changes = _build_category_deltas(txns_a, txns_b, 'income')
    top_expense_increases = sorted(
        [c for c in expense_categories if c['diff'] > 0],
        key=lambda c: c['diff'],
        reverse=True
    )
    top_expense_decreases = sorted(
        [c for c in expense_categories if c['diff'] < 0],
        key=lambda c: c['diff']
    )

    chart_cats = sorted(
        expense_categories,
        key=lambda c: max(c['amount_a'], c['amount_b']),
        reverse=True
    )[:8]

    return {
        'month_a': month_a,
        'month_b': month_b,
        'month_a_label': month_a_label,
        'month_b_label': month_b_label,
        'is_month_a_in_progress': month_a == keys['current_month_key'],
        'has_data_a': len(txns_a) > 0,
        'has_data_b': len(txns_b) > 0,
        'txn_count_a': len(txns_a),
        'txn_count_b': len(txns_b),
        'income_a': income_a,
        'income_b': income_b,
        'income_diff': income_diff,
        'income_pct': income_pct,
        'income_is_good': income_diff >= 0,
        'expense_a': expense_a,
        'expense_b': expense_b,
        'expense_diff': expense_diff,
        'expense_pct': expense_pct,
        'expense_is_good': expense_diff <= 0,
        'savings_a': savings_a,
        'savings_b': savings_b,
        'savings_diff': savings_diff,
        'savings_pct': savings_pct,
        'savings_is_good': savings_diff >= 0,
        'savings_rate_a': savings_rate_a,
        'savings_rate_b': savings_rate_b,
        'savings_rate_diff': savings_rate_diff,
        'expense_categories': expense_categories,
        'income_changes': income_changes,
        'top_expense_increases': top_expense_increases,
        'top_expense_decreases': top_expense_decreases,
        'chart_labels': [c['name'] for c in chart_cats],
        'chart_month_a_vals': [c['amount_a'] for c in chart_cats],
        'chart_month_b_vals': [c['amount_b'] for c in chart_cats]
    }


def _build_budget_saving_tips(user_id, month_a, seen_cats):
    tips = []
    extra_potential = 0.0
    monthly_budgets = BudgetCategory.query.filter_by(user_id=user_id, period='Monthly').all()
    year_key = month_a[:4]
    for b in monthly_budgets:
        live_spent = compute_budget_spent(user_id, b, month_key=month_a, year_key=year_key)
        item = build_live_budget_item(b, live_spent)
        cat_key = b.name.strip().lower()
        if item['is_over']:
            overage = round(item['spent'] - item['allocated'], 2)
            incremental = round(max(overage - seen_cats.get(cat_key, 0.0), 0.0), 2)
            extra_potential = round(extra_potential + incremental, 2)
            tips.append({
                'category': b.name,
                'kind': 'over_budget',
                'badge': 'Over Budget',
                'title': f'{b.name} is {format_money(overage)} over your monthly limit',
                'detail': (
                    f'You spent {format_money(item["spent"])} against a {format_money(item["allocated"])} limit. '
                    f'Staying within this budget saves {format_money(overage)}/month.'
                ),
                'potential': overage
            })
        elif item['is_alert']:
            tips.append({
                'category': b.name,
                'kind': 'near_limit',
                'badge': 'Near Limit',
                'title': f'{b.name} has used {item["percentage"]}% of its budget',
                'detail': (
                    f'Only {format_money(item["remaining"])} left out of {format_money(item["allocated"])}. '
                    f'Pausing non-essential purchases here keeps you on budget.'
                ),
                'potential': 0.0
            })
    return tips, extra_potential


def _collect_saving_tips(user, comparison):
    tips = []
    seen_cats = {}
    total_potential = 0.0
    base_label = comparison['month_b_label']

    for cat in comparison['top_expense_increases'][:3]:
        diff = cat['diff']
        pct = cat['pct_change']
        pct_text = f' (+{pct}%)' if pct is not None else ' (new spending)'
        tips.append({
            'category': cat['name'],
            'kind': 'spike',
            'badge': 'Spending Spike',
            'title': f'{cat["name"]} rose by {format_money(diff)}{pct_text}',
            'detail': (
                f'Your {cat["name"]} spending went from {format_money(cat["amount_b"])} in {base_label} '
                f'to {format_money(cat["amount_a"])}. Bringing it back to {base_label} levels saves '
                f'{format_money(diff)}/month.'
            ),
            'potential': diff
        })
        seen_cats[cat['name'].strip().lower()] = diff
        total_potential = round(total_potential + diff, 2)

    budget_tips, budget_extra = _build_budget_saving_tips(user.id, comparison['month_a'], seen_cats)
    tips.extend(budget_tips)
    total_potential = round(total_potential + budget_extra, 2)

    if not tips and comparison['top_expense_decreases']:
        best_cut = comparison['top_expense_decreases'][0]
        tips.append({
            'category': best_cut['name'],
            'kind': 'win',
            'badge': 'Great Cut',
            'title': f'You cut {best_cut["name"]} by {format_money(best_cut["abs_diff"])}',
            'detail': (
                f'Great spending discipline! {best_cut["name"]} dropped from {format_money(best_cut["amount_b"])} '
                f'to {format_money(best_cut["amount_a"])} compared to {base_label}.'
            ),
            'potential': 0.0
        })

    return tips, total_potential


def _build_surplus_split(current_surplus, has_goals, total_goal_sip):
    if current_surplus <= 0:
        return {
            'goals_amount': 0.0,
            'investments_amount': 0.0,
            'emergency_buffer_amount': 0.0,
            'goals_pct': 0.0,
            'investments_pct': 0.0,
            'buffer_pct': 0.0
        }

    buffer_amt = round(current_surplus * 0.10, 2)
    deployable = round(current_surplus - buffer_amt, 2)
    if has_goals:
        goal_target_share = round(deployable * 0.60, 2)
        if total_goal_sip > 0 and goal_target_share > total_goal_sip:
            goals_amt = round(total_goal_sip, 2)
        else:
            goals_amt = goal_target_share
        invest_amt = round(max(deployable - goals_amt, 0.0), 2)
    else:
        goals_amt = 0.0
        invest_amt = deployable

    goals_pct = round((goals_amt / current_surplus) * 100, 1)
    invest_pct = round((invest_amt / current_surplus) * 100, 1)
    buffer_pct = round(max(100.0 - goals_pct - invest_pct, 0.0), 1)
    return {
        'goals_amount': goals_amt,
        'investments_amount': invest_amt,
        'emergency_buffer_amount': buffer_amt,
        'goals_pct': goals_pct,
        'investments_pct': invest_pct,
        'buffer_pct': buffer_pct
    }


def _estimate_goal_months_saved(goal, base_monthly, extra_monthly):
    rem = goal.remaining_amount
    if rem <= 0 or base_monthly <= 0 or extra_monthly <= 0:
        return 0.0
    base_months = rem / base_monthly
    boosted_months = rem / (base_monthly + extra_monthly)
    return round(max(base_months - boosted_months, 0.0), 1)


def _build_goal_allocation_plan(active_goals, goals_budget, extra_savings):
    sorted_goals = sorted(
        active_goals,
        key=lambda g: (0 if g.computed_status == STATUS_AT_RISK else 1, g.target_date or '9999-12-31')
    )
    total_sip = round(sum(g.recommended_monthly_saving for g in sorted_goals), 2)
    pool = round(max(goals_budget, 0.0), 2)
    items = []
    allocated_total = 0.0

    for idx, g in enumerate(sorted_goals):
        needed = round(g.recommended_monthly_saving, 2)
        suggested = round(min(pool, needed), 2) if pool > 0 else 0.0
        pool = round(max(pool - suggested, 0.0), 2)
        allocated_total = round(allocated_total + suggested, 2)
        gap = round(max(needed - suggested, 0.0), 2)
        pace = suggested if suggested > 0 else needed
        months_saved = _estimate_goal_months_saved(g, pace, extra_savings) if idx == 0 else 0.0
        items.append({
            'id': g.id,
            'name': g.goal_name,
            'goal_type': g.goal_type,
            'status': g.computed_status,
            'is_at_risk': g.computed_status == STATUS_AT_RISK,
            'progress_pct': g.progress_pct,
            'remaining_amount': g.remaining_amount,
            'target_date': g.target_date,
            'time_left_label': g.time_left_label,
            'recommended_sip': needed,
            'suggested_monthly': suggested,
            'gap_amount': gap,
            'is_covered': gap <= 0.01,
            'months_saved_with_tips': months_saved
        })

    return {
        'goals': items,
        'total_recommended_sip': total_sip,
        'allocated_total': allocated_total,
        'coverage_gap': round(max(total_sip - allocated_total, 0.0), 2)
    }


def _build_investment_allocation_plan(user_investments, invest_budget):
    total_val = round(sum(i.current_value for i in user_investments), 2)
    if not user_investments:
        starter_specs = [
            ('Emergency Cash Buffer', 30.0, 'Build 3 to 6 months of safe, liquid cash first'),
            (ASSET_MUTUAL_FUND, 50.0, 'Start a diversified index or mutual fund SIP for long-term growth'),
            ('Gold', 20.0, 'Add steady diversification to balance stock market swings')
        ]
        starter_items = [
            {
                'asset_type': name,
                'current_pct': 0.0,
                'target_pct': pct,
                'gap_pct': pct,
                'suggested_monthly': round(invest_budget * (pct / 100.0), 2),
                'reason': desc
            }
            for name, pct, desc in starter_specs
        ]
        return {
            'picks': starter_items,
            'has_investments': False,
            'is_rebalance': False,
            'invest_budget': invest_budget,
            'total_portfolio_value': 0.0
        }

    breakdown = _build_allocation_breakdown(user_investments, total_val)
    underweight = [b for b in breakdown if b['hint'] == 'Underweight']
    if underweight:
        total_gap = sum(abs(b['diff']) for b in underweight)
        items = []
        for b in underweight:
            weight = abs(b['diff']) / total_gap if total_gap > 0 else (1.0 / len(underweight))
            items.append({
                'asset_type': b['type'],
                'current_pct': b['share_pct'],
                'target_pct': b['target_pct'],
                'gap_pct': round(abs(b['diff']), 1),
                'suggested_monthly': round(invest_budget * weight, 2),
                'reason': f'Currently {b["share_pct"]}% of your portfolio vs. {b["target_pct"]}% target mix'
            })
        return {
            'picks': items,
            'has_investments': True,
            'is_rebalance': True,
            'invest_budget': invest_budget,
            'total_portfolio_value': total_val
        }

    balanced_specs = [
        ('Equity', 45.0, 'Keep compounding long-term growth in your balanced portfolio'),
        (ASSET_MUTUAL_FUND, 35.0, 'Continue steady monthly mutual fund contributions'),
        ('Gold', 20.0, 'Maintain downside cushion alongside growth holdings')
    ]
    balanced_items = [
        {
            'asset_type': name,
            'current_pct': next((b['share_pct'] for b in breakdown if b['type'] == name), 0.0),
            'target_pct': pct,
            'gap_pct': 0.0,
            'suggested_monthly': round(invest_budget * (pct / 100.0), 2),
            'reason': desc
        }
        for name, pct, desc in balanced_specs
    ]
    return {
        'picks': balanced_items,
        'has_investments': True,
        'is_rebalance': False,
        'invest_budget': invest_budget,
        'total_portfolio_value': total_val
    }


def _build_dashboard_moves(comparison, saving_tips, goal_plan, investment_plan, is_deficit, deficit_amount):
    if is_deficit:
        move_one = {
            'tag': 'Priority Trim',
            'tag_class': CLS_DELTA_BAD,
            'title': f'Close your {format_money(deficit_amount)} monthly gap first',
            'detail': (
                saving_tips[0]['detail'] if saving_tips
                else 'Review your largest spending categories before committing new money to investments.'
            )
        }
    elif saving_tips:
        first_tip = saving_tips[0]
        move_one = {
            'tag': first_tip['badge'],
            'tag_class': CLS_DELTA_GOOD if first_tip['kind'] == 'win' else CLS_DELTA_BAD,
            'title': first_tip['title'],
            'detail': first_tip['detail']
        }
    else:
        move_one = {
            'tag': 'Steady Spending',
            'tag_class': CLS_DELTA_GOOD,
            'title': 'Your monthly spending is well under control',
            'detail': f'Compare {comparison["month_a_label"]} against earlier months to spot seasonal patterns.'
        }

    if is_deficit:
        move_two = {
            'tag': 'Protect Goals',
            'tag_class': 'delta-pill-neutral',
            'title': 'Pause new investments until monthly cashflow is positive',
            'detail': 'Once expenses are back below income, redirect your monthly surplus into goals and investments.'
        }
    elif goal_plan['goals']:
        top_goal = goal_plan['goals'][0]
        move_two = {
            'tag': 'Top Goal Priority' if top_goal['is_at_risk'] else 'Goal Move',
            'tag_class': CLS_DELTA_BAD if top_goal['is_at_risk'] else CLS_DELTA_GOOD,
            'title': f'Put {format_money(top_goal["suggested_monthly"])} toward {top_goal["name"]}',
            'detail': (
                f'Target date {top_goal["target_date"]} ({top_goal["time_left_label"]}) — '
                f'recommended SIP is {format_money(top_goal["recommended_sip"])}/month.'
            )
        }
    else:
        top_inv = investment_plan['picks'][0]
        move_two = {
            'tag': 'Wealth Move',
            'tag_class': CLS_DELTA_GOOD,
            'title': f'Invest {format_money(top_inv["suggested_monthly"])} into {top_inv["asset_type"]}',
            'detail': top_inv['reason']
        }
    return [move_one, move_two]


def _build_savings_and_wealth_plan(user, comparison):
    saving_tips, total_savings_potential = _collect_saving_tips(user, comparison)
    current_surplus = round(max(comparison['savings_a'], 0.0), 2)
    potential_surplus = round(current_surplus + total_savings_potential, 2)
    is_deficit = comparison['savings_a'] < 0
    deficit_amount = round(abs(comparison['savings_a']), 2) if is_deficit else 0.0

    all_goals = Goal.query.filter_by(user_id=user.id).all()
    active_goals = [g for g in all_goals if (g.current_amount or 0.0) < (g.target_amount or 0.0)]
    user_investments = Investment.query.filter_by(user_id=user.id).all()
    total_goal_sip = round(sum(g.recommended_monthly_saving for g in active_goals), 2)

    surplus_split = _build_surplus_split(current_surplus, bool(active_goals), total_goal_sip)
    goal_plan = _build_goal_allocation_plan(active_goals, surplus_split['goals_amount'], total_savings_potential)
    investment_plan = _build_investment_allocation_plan(user_investments, surplus_split['investments_amount'])
    dashboard_moves = _build_dashboard_moves(
        comparison, saving_tips, goal_plan, investment_plan, is_deficit, deficit_amount
    )

    return {
        'saving_tips': saving_tips,
        'total_savings_potential': total_savings_potential,
        'current_surplus': current_surplus,
        'potential_surplus': potential_surplus,
        'is_deficit': is_deficit,
        'deficit_amount': deficit_amount,
        'surplus_split': surplus_split,
        'goal_plan': goal_plan,
        'investment_plan': investment_plan,
        'dashboard_moves': dashboard_moves
    }


def _resolve_compare_months(keys):
    cur_m = keys['current_month_key']
    prev_m = keys['prev_month_key']
    prev_prev_m = _shift_month_key(cur_m, -2)

    preset = request.args.get('preset', '').strip().lower()
    req_a = request.args.get('month_a', '').strip()
    req_b = request.args.get('month_b', '').strip()

    if preset == PRESET_LAST_TWO:
        return prev_m, prev_prev_m, PRESET_LAST_TWO
    if _is_valid_month_key(req_a) and _is_valid_month_key(req_b):
        if req_a == cur_m and req_b == prev_m:
            return req_a, req_b, 'current'
        if req_a == prev_m and req_b == prev_prev_m:
            return req_a, req_b, PRESET_LAST_TWO
        return req_a, req_b, 'custom'
    return cur_m, prev_m, 'current'


@app.route('/compare')
@login_required
def compare():
    keys = get_period_keys()
    month_a, month_b, active_preset = _resolve_compare_months(keys)
    available_months = _get_available_month_keys(current_user.id)
    avail_keys = {m['key'] for m in available_months}
    for extra_key in (month_a, month_b):
        if extra_key not in avail_keys:
            available_months.append({'key': extra_key, 'label': _format_month_label(extra_key)})
    available_months.sort(key=lambda m: m['key'], reverse=True)

    comparison = _build_month_comparison(current_user.id, month_a, month_b)
    plan = _build_savings_and_wealth_plan(current_user, comparison)

    return render_template(
        'compare.html',
        active_page='compare',
        page_title='Compare & Save',
        active_preset=active_preset,
        available_months=available_months,
        comparison=comparison,
        plan=plan
    )


@app.route('/accounts')
@login_required
def accounts():
    accounts_list = Account.query.filter_by(user_id=current_user.id).all()
    total_balance = round(sum(a.balance for a in accounts_list), 2)
    bank_balance = round(sum(a.balance for a in accounts_list if a.account_type == 'Bank'), 2)
    card_balance = round(sum(a.balance for a in accounts_list if a.account_type == PAY_CREDIT_CARD), 2)
    wallet_balance = round(sum(a.balance for a in accounts_list if a.account_type in ['Wallet', 'Cash']), 2)
    transfers = Transaction.query.filter_by(
        user_id=current_user.id, txn_type='transfer'
    ).order_by(Transaction.date.desc(), Transaction.id.desc()).limit(25).all()
    account_map = {a.id: a for a in accounts_list}

    return render_template(
        'accounts.html',
        active_page='accounts',
        page_title='Accounts & Wallets',
        accounts=accounts_list,
        account_map=account_map,
        transfers=transfers,
        today_str=datetime.now().strftime('%Y-%m-%d'),
        total_balance=total_balance,
        bank_balance=bank_balance,
        card_balance=card_balance,
        wallet_balance=wallet_balance
    )


def _validate_transfer_inputs(user_id):
    from_id = _parse_optional_int(request.form.get('from_account_id', '').strip())
    to_id = _parse_optional_int(request.form.get('to_account_id', '').strip())
    amount = parse_finite_float(request.form.get('amount', '').strip())
    date_val = request.form.get('date', datetime.now().strftime('%Y-%m-%d')).strip()
    notes = request.form.get('notes', '').strip()

    if not from_id or not to_id:
        return None, 'Please select both source and destination accounts.'
    if from_id == to_id:
        return None, 'Source and destination accounts must be different.'
    if amount is None or amount <= 0:
        return None, 'Transfer amount must be a valid number greater than zero.'
    if not validate_iso_date(date_val):
        return None, 'Please enter a valid transfer date (YYYY-MM-DD).'

    from_acc = Account.query.filter_by(id=from_id, user_id=user_id).first()
    to_acc = Account.query.filter_by(id=to_id, user_id=user_id).first()
    if not from_acc or not to_acc:
        return None, 'One or both selected accounts could not be found.'

    ok, err_msg = check_sufficient_balance(from_acc, amount)
    if not ok:
        return None, err_msg

    return {
        'from_acc': from_acc,
        'to_acc': to_acc,
        'amount': round(amount, 2),
        'date': date_val,
        'notes': notes,
    }, None


@app.route('/transfer', methods=['POST'])
@login_required
def transfer_funds():
    parsed, err = _validate_transfer_inputs(current_user.id)
    if err or not parsed:
        flash(err or 'Unable to complete transfer.', 'danger')
        return redirect(url_for('accounts'))

    from_acc = parsed['from_acc']
    to_acc = parsed['to_acc']
    amt = parsed['amount']

    from_acc.balance = round(from_acc.balance - amt, 2)
    to_acc.balance = round(to_acc.balance + amt, 2)

    txn = Transaction(
        user_id=current_user.id,
        account_id=from_acc.id,
        to_account_id=to_acc.id,
        title=f'Transfer: {from_acc.name} -> {to_acc.name}',
        category=CAT_ACCOUNT_TRANSFER,
        amount=amt,
        txn_type='transfer',
        payment_mode=PAY_BANK_TRANSFER,
        date=parsed['date'],
        status='Completed',
        notes=parsed['notes'] or f'Moved from {from_acc.name} to {to_acc.name}'
    )
    db.session.add(txn)
    db.session.commit()
    flash(f'Transferred {format_money(amt)} from {from_acc.name} to {to_acc.name}.', 'success')
    return redirect(url_for('accounts'))


@app.route('/add-account', methods=['POST'])
@login_required
def add_account():
    name = request.form.get('name', '').strip()
    account_type = request.form.get('account_type', 'Bank').strip()
    balance_str = request.form.get('balance', '0').strip()

    if not name:
        flash('Account name is required.', 'danger')
        return redirect(url_for('accounts'))

    if account_type not in VALID_ACCOUNT_TYPES:
        flash('Please choose a valid account type (Bank, Credit Card, Wallet, or Cash).', 'danger')
        return redirect(url_for('accounts'))

    balance = parse_finite_float(balance_str, default=0.0)
    if balance is None:
        flash('Please enter a valid number for the starting balance.', 'danger')
        return redirect(url_for('accounts'))

    if account_type != PAY_CREDIT_CARD and balance < 0:
        flash('Only Credit Card accounts can start with a negative balance.', 'danger')
        return redirect(url_for('accounts'))

    new_acc = Account(
        user_id=current_user.id,
        name=name,
        account_type=account_type,
        balance=round(balance, 2)
    )
    db.session.add(new_acc)
    db.session.commit()
    flash(f'Account "{name}" ({account_type}) added successfully.', 'success')
    return redirect(url_for('accounts'))


@app.route('/delete-account/<int:account_id>', methods=['POST'])
@login_required
def delete_account(account_id):
    acc = Account.query.filter_by(id=account_id, user_id=current_user.id).first()
    if acc:
        Transaction.query.filter_by(user_id=current_user.id, account_id=acc.id).update({'account_id': None})
        Transaction.query.filter_by(user_id=current_user.id, to_account_id=acc.id).update({'to_account_id': None})
        RecurringBill.query.filter_by(user_id=current_user.id, account_id=acc.id).update({'account_id': None})
        Loan.query.filter_by(user_id=current_user.id, account_id=acc.id).update({'account_id': None})
        if current_user.default_quick_account_id == acc.id:
            current_user.default_quick_account_id = None
        db.session.delete(acc)
        db.session.commit()
        flash(f'Account "{acc.name}" removed.', 'info')
    return redirect(url_for('accounts'))


@app.route('/categories')
@login_required
def categories():
    all_txns = Transaction.query.filter_by(user_id=current_user.id, txn_type='expense').all()
    scope = _resolve_period_scope(all_txns, default_period='month')
    expenses_list = scope['scoped_actual']
    total_spent = round(sum(t.amount for t in expenses_list), 2)

    cat_stats = {}
    for t in expenses_list:
        if t.category not in cat_stats:
            cat_stats[t.category] = {'count': 0, 'total': 0.0, 'modes': set()}
        cat_stats[t.category]['count'] += 1
        cat_stats[t.category]['total'] += t.amount
        if t.payment_mode:
            cat_stats[t.category]['modes'].add(t.payment_mode)

    cat_rows = []
    for idx, (cat_name, data) in enumerate(cat_stats.items()):
        pct = round((data['total'] / total_spent * 100), 1) if total_spent > 0 else 0.0
        avg_txn = round(data['total'] / data['count'], 2) if data['count'] > 0 else 0.0
        cat_rows.append({
            'name': cat_name,
            'count': data['count'],
            'total': round(data['total'], 2),
            'pct': pct,
            'avg': avg_txn,
            'modes': ', '.join(sorted(data['modes'])),
            'color': CHART_PALETTE[idx % len(CHART_PALETTE)]
        })

    cat_rows.sort(key=lambda x: x['total'], reverse=True)

    return render_template(
        'categories.html',
        active_page='categories',
        page_title='Categories',
        period=scope['period'],
        period_label=scope['period_label'],
        target_year=scope['target_year'],
        target_month=scope['target_month'],
        categories=cat_rows,
        total_spent=total_spent,
        total_txns=len(expenses_list)
    )


def _build_weekly_digest(user, all_txns):
    today_dt = datetime.now().date()
    start_dt = today_dt - timedelta(days=6)
    start_str = start_dt.strftime('%Y-%m-%d')
    today_str = today_dt.strftime('%Y-%m-%d')
    soon_7_str = (today_dt + timedelta(days=7)).strftime('%Y-%m-%d')

    week_txns = [
        t for t in all_txns
        if t.txn_type in REGULAR_TXN_TYPES and t.date and start_str <= t.date <= today_str
    ]
    w_in = round(sum(t.amount for t in week_txns if t.txn_type == 'income'), 2)
    w_out = round(sum(t.amount for t in week_txns if t.txn_type == 'expense'), 2)
    w_net = round(w_in - w_out, 2)

    cat_totals = {}
    for t in week_txns:
        if t.txn_type == 'expense':
            cat_totals[t.category] = cat_totals.get(t.category, 0.0) + t.amount
    top_cat, top_amt = (None, 0.0)
    if cat_totals:
        top_cat, top_amt = max(cat_totals.items(), key=lambda x: x[1])
        top_amt = round(top_amt, 2)

    upcoming_bills = [
        b for b in user.recurring_bills
        if b.is_active and b.next_due_date and b.next_due_date <= soon_7_str
    ]
    upcoming_bills.sort(key=lambda b: b.next_due_date)
    unread_alerts = Notification.query.filter_by(user_id=user.id, is_read=False).count()

    return {
        'start_date': start_str,
        'end_date': today_str,
        'income': w_in,
        'expense': w_out,
        'net_cashflow': w_net,
        'top_category': top_cat or 'No expenses yet',
        'top_category_amount': top_amt,
        'txn_count': len(week_txns),
        'recent_txns': week_txns[:10],
        'upcoming_bills': upcoming_bills,
        'upcoming_bills_total': round(sum(b.amount for b in upcoming_bills), 2),
        'unread_alerts_count': unread_alerts,
    }


@app.route('/reports')
@login_required
def reports():
    view_mode = request.args.get('view', 'standard').strip().lower()
    if view_mode not in ('standard', 'digest'):
        view_mode = 'standard'
    all_txns = Transaction.query.filter_by(user_id=current_user.id).order_by(Transaction.date.desc()).all()
    weekly_digest = _build_weekly_digest(current_user, all_txns)
    scope = _resolve_period_scope(all_txns, default_period='month')
    keys = scope['keys']
    transactions = scope['scoped_actual']
    raw_budgets = BudgetCategory.query.filter_by(user_id=current_user.id).all()
    spends_map = compute_all_budget_spends(current_user.id, raw_budgets, scope['target_month'], scope['target_year'], keys['today_str'])
    live_budgets = [
        build_live_budget_item(b, spends_map.get(b.id, 0.0))
        for b in raw_budgets
    ]

    total_income = round(sum(t.amount for t in transactions if t.txn_type == 'income'), 2)
    total_expense = round(sum(t.amount for t in transactions if t.txn_type == 'expense'), 2)
    net_profit = round(total_income - total_expense, 2)
    operating_margin = round((net_profit / total_income * 100), 1) if total_income > 0 else 0.0

    cat_breakdown = {}
    bucket_totals = {'needs': 0.0, 'wants': 0.0, 'savings': 0.0}
    for t in transactions:
        if t.txn_type == 'expense':
            cat_breakdown[t.category] = cat_breakdown.get(t.category, 0.0) + t.amount
            bucket_totals[_classify_expense_bucket(t.category)] += t.amount

    essential_expenses = round(bucket_totals['needs'], 2)
    discretionary_expenses = round(bucket_totals['wants'], 2)
    savings_outflows = round(bucket_totals['savings'], 2)
    after_essential_balance = round(total_income - essential_expenses, 2)

    bucket_labels = {'needs': 'Essential / Operating', 'wants': 'Discretionary / Lifestyle', 'savings': 'Savings & Goal Deposits'}
    expense_category_rows = [
        {
            'name': cat_name,
            'amount': round(amt, 2),
            'pct': round((amt / total_expense) * 100.0, 1) if total_expense > 0 else 0.0,
            'bucket_label': bucket_labels[_classify_expense_bucket(cat_name)]
        }
        for cat_name, amt in sorted(cat_breakdown.items(), key=lambda x: x[1], reverse=True)
    ]

    target_budget_period = 'Yearly' if (scope['period'] == 'year' and any(b['period'] == 'Yearly' for b in live_budgets)) else 'Monthly'
    scoped_budgets = [b for b in live_budgets if b['period'] == target_budget_period] or live_budgets
    report_budget_allocated = round(sum(b['allocated'] for b in scoped_budgets), 2)
    report_budget_spent = round(sum(b['spent'] for b in scoped_budgets), 2)
    report_budget_remaining = round(report_budget_allocated - report_budget_spent, 2)

    top_expense_cat = expense_category_rows[0]['name'] if expense_category_rows else None
    top_expense_amt = expense_category_rows[0]['amount'] if expense_category_rows else 0.0

    if net_profit >= 0:
        verdict_part1 = (
            f"In {scope['period_label']}, you earned {format_money(total_income)}, "
            f"spent {format_money(total_expense)}, and saved {format_money(net_profit)} "
            f"({operating_margin}% of your income)."
        )
    else:
        verdict_part1 = (
            f"In {scope['period_label']}, you earned {format_money(total_income)} and "
            f"spent {format_money(total_expense)}, leaving a shortfall of {format_money(abs(net_profit))}."
        )
    if top_expense_cat:
        verdict_part2 = f" Your biggest expense was {top_expense_cat} ({format_money(top_expense_amt)})."
    else:
        verdict_part2 = " No expenses were recorded during this period."
    monthly_verdict = verdict_part1 + verdict_part2

    saving_score = _compute_saving_score(current_user, keys)

    return render_template(
        'reports.html',
        active_page='reports',
        page_title='Financial Reports',
        period=scope['period'],
        period_label=scope['period_label'],
        target_year=scope['target_year'],
        target_month=scope['target_month'],
        transactions=transactions,
        budgets=live_budgets,
        total_income=total_income,
        total_expense=total_expense,
        net_profit=net_profit,
        operating_margin=operating_margin,
        essential_expenses=essential_expenses,
        discretionary_expenses=discretionary_expenses,
        savings_outflows=savings_outflows,
        after_essential_balance=after_essential_balance,
        expense_category_rows=expense_category_rows,
        cat_breakdown=cat_breakdown,
        report_budget_allocated=report_budget_allocated,
        report_budget_spent=report_budget_spent,
        report_budget_remaining=report_budget_remaining,
        monthly_verdict=monthly_verdict,
        saving_score=saving_score,
        view_mode=view_mode,
        weekly_digest=weekly_digest,
        today_date=datetime.now().strftime('%B %d, %Y')
    )


@app.route('/export/csv')
@login_required
def export_csv():
    all_txns = Transaction.query.filter_by(user_id=current_user.id).order_by(Transaction.date.desc()).all()
    scope = _resolve_period_scope(all_txns, default_period='all')
    transactions = scope['scoped_all']

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Date', 'Title', 'Category', 'Type', 'Amount', 'Payment Mode', 'Status', 'Notes'])

    for t in transactions:
        writer.writerow([
            sanitize_csv_cell(t.date),
            sanitize_csv_cell(t.title),
            sanitize_csv_cell(t.category),
            sanitize_csv_cell(t.txn_type.capitalize()),
            f"{t.amount:.2f}",
            sanitize_csv_cell(t.payment_mode or ''),
            sanitize_csv_cell(t.status or 'Completed'),
            sanitize_csv_cell(t.notes or '')
        ])

    output.seek(0)
    suffix_map = {'year': scope['target_year'], 'month': scope['target_month']}
    suffix = suffix_map.get(scope['period'], 'AllTime')
    filename = f"FinAxis_{suffix}_{current_user.fullname.replace(' ', '_')}_{datetime.now().strftime('%Y%m%d')}.csv"
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment;filename={filename}"}
    )


def _classify_allocation_hint(diff):
    if diff > 3.0:
        return 'Overweight'
    if diff < -3.0:
        return 'Underweight'
    return 'Balanced'


def _build_allocation_breakdown(inv_list, total_portfolio_value):
    allocation_map = {}
    for i in inv_list:
        allocation_map[i.asset_type] = allocation_map.get(i.asset_type, 0.0) + i.current_value

    target_alloc_map = {
        'Equity': 45.0,
        ASSET_MUTUAL_FUND: 25.0,
        'ETF': 10.0,
        'Debt': 10.0,
        'Bond': 10.0,
        'Gold': 5.0,
        'Cash': 5.0,
        'Other': 5.0
    }
    breakdown = []
    for asset_type, val in sorted(allocation_map.items(), key=lambda x: x[1], reverse=True):
        share_pct = round((val / total_portfolio_value) * 100, 1) if total_portfolio_value > 0 else 0.0
        tgt_pct = target_alloc_map.get(asset_type, 10.0)
        diff = round(share_pct - tgt_pct, 1)
        breakdown.append({
            'type': asset_type,
            'value': round(val, 2),
            'share_pct': share_pct,
            'target_pct': tgt_pct,
            'diff': diff,
            'hint': _classify_allocation_hint(diff)
        })
    return breakdown


def _determine_risk_profile(allocation_breakdown):
    growth_pct = sum(
        item['share_pct'] for item in allocation_breakdown
        if item['type'] in ['Equity', ASSET_MUTUAL_FUND, 'ETF']
    )
    if growth_pct >= 65.0:
        return 'Aggressive'
    if growth_pct >= 35.0:
        return 'Moderate'
    return 'Conservative'


def _build_investment_txns_history(inv_list, user_id):
    txns_history = []
    for inv in inv_list:
        txns_history.append({
            'date': inv.purchase_date,
            'type': 'Purchase',
            'instrument': inv.asset_name,
            'category': inv.asset_type,
            'quantity': inv.quantity,
            'price': inv.purchase_price,
            'total': inv.invested_value,
            'notes': inv.notes or 'Initial portfolio asset acquisition'
        })
    for g in Goal.query.filter_by(user_id=user_id).all():
        for ct in g.contributions:
            txns_history.append({
                'date': ct.date,
                'type': 'Goal Contribution',
                'instrument': g.goal_name,
                'category': f"Goal: {g.goal_type}",
                'quantity': 1.0,
                'price': ct.amount,
                'total': ct.amount,
                'notes': ct.notes or f"Contribution to {g.goal_name}"
            })
    txns_history.sort(key=lambda x: x['date'], reverse=True)
    return txns_history


def _compute_weighted_expected_return(inv_list):
    total_val = sum(i.current_value for i in inv_list)
    if total_val <= 0:
        return 0.0
    weighted = sum(i.current_value * i.expected_annual_rate for i in inv_list) / total_val
    return round(weighted, 2)


def _record_portfolio_snapshot(user_id, inv_id):
    all_inv = Investment.query.filter_by(user_id=user_id).all()
    tot_val = round(sum(i.current_value for i in all_inv), 2)
    tot_inv = round(sum(i.invested_value for i in all_inv), 2)
    ret_pct = round(((tot_val - tot_inv) / tot_inv) * 100, 2) if tot_inv > 0 else 0.0
    bench_pct = _compute_weighted_expected_return(all_inv)
    ph = PortfolioHistory(
        user_id=user_id,
        investment_id=inv_id,
        date=datetime.now().strftime('%Y-%m-%d'),
        invested_total=tot_inv,
        portfolio_value=tot_val,
        portfolio_return_pct=ret_pct,
        benchmark_return_pct=bench_pct
    )
    db.session.add(ph)
    db.session.commit()


def _build_live_portfolio_chart_series(user_id, inv_list, total_portfolio_value, overall_return_pct):
    if not inv_list:
        return [], [], [], [], None, None

    weighted_bench = _compute_weighted_expected_return(inv_list)
    today_str = datetime.now().strftime('%Y-%m-%d')
    history_records = PortfolioHistory.query.filter_by(user_id=user_id).order_by(
        PortfolioHistory.date.asc(), PortfolioHistory.id.asc()
    ).all()

    labels = [h.date for h in history_records]
    port_returns = [round(float(h.portfolio_return_pct or 0.0), 2) for h in history_records]
    bench_returns = [round(float(h.benchmark_return_pct or 0.0), 2) for h in history_records]
    values = [round(float(h.portfolio_value or 0.0), 2) for h in history_records]

    if not labels:
        labels = [today_str]
        port_returns = [overall_return_pct]
        bench_returns = [weighted_bench]
        values = [total_portfolio_value]
    elif labels[-1] == today_str:
        port_returns[-1] = overall_return_pct
        bench_returns[-1] = weighted_bench
        values[-1] = total_portfolio_value
    elif (
        port_returns[-1] != overall_return_pct
        or values[-1] != total_portfolio_value
        or bench_returns[-1] != weighted_bench
    ):
        labels.append(today_str)
        port_returns.append(overall_return_pct)
        bench_returns.append(weighted_bench)
        values.append(total_portfolio_value)

    latest_bench = bench_returns[-1] if bench_returns else weighted_bench
    alpha = round(overall_return_pct - latest_bench, 2)
    return labels, port_returns, bench_returns, values, latest_bench, alpha


@app.route('/investments')
@login_required
def investments():
    active_tab = request.args.get('tab', 'overview')
    inv_list = Investment.query.filter_by(user_id=current_user.id).order_by(Investment.created_at.desc()).all()

    total_portfolio_value = round(sum(i.current_value for i in inv_list), 2)
    total_invested = round(sum(i.invested_value for i in inv_list), 2)
    overall_return = round(total_portfolio_value - total_invested, 2)
    overall_return_pct = round((overall_return / total_invested) * 100, 2) if total_invested > 0 else 0.0
    today_change_value = round(sum(i.day_change_value for i in inv_list), 2)
    today_change_pct = round((today_change_value / total_portfolio_value) * 100, 2) if total_portfolio_value > 0 else 0.0

    allocation_breakdown = _build_allocation_breakdown(inv_list, total_portfolio_value)
    chart_labels, chart_portfolio_returns, chart_benchmark_returns, chart_values, latest_bench, portfolio_alpha = (
        _build_live_portfolio_chart_series(current_user.id, inv_list, total_portfolio_value, overall_return_pct)
    )

    top_holdings = sorted(inv_list, key=lambda x: x.current_value, reverse=True)[:5]
    all_user_goals = Goal.query.filter_by(user_id=current_user.id).order_by(Goal.target_date.asc()).all()
    user_goals = all_user_goals[:4]
    risk_profile = _determine_risk_profile(allocation_breakdown) if inv_list else 'Not Set'

    top_gainer = max(inv_list, key=lambda x: x.return_pct) if inv_list else None
    top_laggard = min(inv_list, key=lambda x: x.return_pct) if inv_list else None
    txns_history = _build_investment_txns_history(inv_list, current_user.id)

    total_est_1yr_gain = round(sum(i.est_1yr_gain for i in inv_list), 2)
    total_est_1yr_value = round(total_portfolio_value + total_est_1yr_gain, 2)
    goal_linker_options = [
        {
            'id': g.id,
            'name': g.goal_name,
            'target': round(float(g.target_amount or 0.0), 2),
            'saved': round(float(g.current_amount or 0.0), 2),
            'remaining': g.remaining_amount
        }
        for g in all_user_goals
        if g.remaining_amount > 0
    ]
    beginner_roadmap = _build_beginner_investment_roadmap(current_user, allocation_breakdown)

    return render_template(
        'investments.html',
        page_title=LBL_INV_PORTFOLIO,
        active_page='investments',
        active_tab=active_tab,
        investments=inv_list,
        has_perf_history=bool(inv_list and chart_labels),
        total_portfolio_value=total_portfolio_value,
        total_invested=total_invested,
        overall_return=overall_return,
        overall_return_pct=overall_return_pct,
        today_change_value=today_change_value,
        today_change_pct=today_change_pct,
        total_est_1yr_gain=total_est_1yr_gain,
        total_est_1yr_value=total_est_1yr_value,
        allocation_breakdown=allocation_breakdown,
        top_holdings=top_holdings,
        goals_summary=user_goals,
        goal_linker_options=goal_linker_options,
        beginner_roadmap=beginner_roadmap,
        chart_labels=chart_labels,
        chart_portfolio_returns=chart_portfolio_returns,
        chart_benchmark_returns=chart_benchmark_returns,
        chart_values=chart_values,
        latest_bench=latest_bench,
        risk_profile=risk_profile,
        portfolio_alpha=portfolio_alpha,
        top_gainer=top_gainer,
        top_laggard=top_laggard,
        txns_history=txns_history,
        today_date=datetime.now().strftime('%Y-%m-%d')
    )


def _validate_investment_numbers(qty_str, buy_str, curr_str, day_str, default_curr=None):
    qty = parse_finite_float(qty_str)
    buy_price = parse_finite_float(buy_str)
    if curr_str.strip() == '' and default_curr is not None:
        curr_price = default_curr if default_curr > 0 else buy_price
    else:
        curr_price = parse_finite_float(curr_str, default=buy_price)
    day_pct = parse_finite_float(day_str, default=0.0)

    if qty is None or buy_price is None or curr_price is None or day_pct is None:
        return None, 'Please enter valid numbers for your investment.'
    if qty <= 0 or buy_price <= 0 or curr_price <= 0:
        return None, 'Quantity, buy price, and current price must be positive numbers.'
    if not (-100.0 <= day_pct <= 1000.0):
        return None, 'Daily change percentage must be between -100% and 1000%.'

    return (qty, round(buy_price, 2), round(curr_price, 2), round(day_pct, 2)), None


@app.route('/add-investment', methods=['POST'])
@login_required
def add_investment():
    asset_name = request.form.get('asset_name', '').strip()
    ticker = request.form.get('ticker', '').strip().upper()
    asset_type = request.form.get('asset_type', 'Equity').strip()
    qty_str = request.form.get('quantity', '').strip()
    buy_str = request.form.get('purchase_price', '').strip()
    curr_str = request.form.get('current_price', '').strip()
    day_str = request.form.get('day_change_pct', '0').strip()
    p_date = request.form.get('purchase_date', datetime.now().strftime('%Y-%m-%d')).strip()
    notes = request.form.get('notes', '').strip()

    if not asset_name:
        flash('Investment name is required.', 'danger')
        return redirect(url_for('investments', tab='holdings'))
    if asset_type not in VALID_ASSET_TYPES:
        flash('Please select a valid investment type.', 'danger')
        return redirect(url_for('investments', tab='holdings'))
    if not validate_iso_date(p_date):
        flash('Please enter a valid purchase date (YYYY-MM-DD).', 'danger')
        return redirect(url_for('investments', tab='holdings'))

    nums, err = _validate_investment_numbers(qty_str, buy_str, curr_str, day_str, default_curr=0.0)
    if err or not nums:
        flash(err or 'Invalid investment details.', 'danger')
        return redirect(url_for('investments', tab='holdings'))

    qty, buy_price, curr_price, day_pct = nums
    inv = Investment(
        user_id=current_user.id,
        asset_name=asset_name,
        ticker=ticker if ticker else None,
        asset_type=asset_type,
        quantity=qty,
        purchase_price=buy_price,
        current_price=curr_price,
        day_change_pct=day_pct,
        purchase_date=p_date,
        notes=notes if notes else None
    )
    db.session.add(inv)
    db.session.commit()
    _record_portfolio_snapshot(current_user.id, inv.id)
    flash(f'Investment "{asset_name}" added to your portfolio!', 'success')
    return redirect(url_for('investments', tab='holdings'))


@app.route('/edit-investment/<int:inv_id>', methods=['POST'])
@login_required
def edit_investment(inv_id):
    inv = db.session.get(Investment, inv_id)
    if not inv or inv.user_id != current_user.id:
        flash(ERR_INV_NOT_FOUND, 'danger')
        return redirect(url_for('investments', tab='holdings'))

    qty_str = request.form.get('quantity', str(inv.quantity)).strip()
    buy_str = request.form.get('purchase_price', str(inv.purchase_price)).strip()
    curr_str = request.form.get('current_price', str(inv.current_price)).strip()
    day_str = request.form.get('day_change_pct', str(inv.day_change_pct or 0.0)).strip()
    notes = request.form.get('notes', inv.notes or '').strip()

    nums, err = _validate_investment_numbers(qty_str, buy_str, curr_str, day_str)
    if err or not nums:
        flash(err or 'Invalid investment details.', 'danger')
        return redirect(url_for('investments', tab='holdings'))

    qty, buy_price, curr_price, day_pct = nums
    inv.quantity = qty
    inv.purchase_price = buy_price
    inv.current_price = curr_price
    inv.day_change_pct = day_pct
    inv.notes = notes if notes else None
    db.session.commit()
    _record_portfolio_snapshot(current_user.id, inv.id)
    flash(f'Investment "{inv.asset_name}" updated successfully!', 'success')
    return redirect(url_for('investments', tab='holdings'))


@app.route('/delete-investment/<int:inv_id>', methods=['POST'])
@login_required
def delete_investment(inv_id):
    inv = db.session.get(Investment, inv_id)
    if not inv or inv.user_id != current_user.id:
        flash(ERR_INV_NOT_FOUND, 'danger')
        return redirect(url_for('investments', tab='holdings'))

    name = inv.asset_name
    PortfolioHistory.query.filter_by(user_id=current_user.id, investment_id=inv.id).update({'investment_id': None})
    db.session.delete(inv)
    db.session.commit()
    _record_portfolio_snapshot(current_user.id, None)
    flash(f'Investment "{name}" removed from your portfolio.', 'success')
    return redirect(url_for('investments', tab='holdings'))


@app.route('/export/investments-csv')
@login_required
def export_investments_csv():
    holdings = Investment.query.filter_by(user_id=current_user.id).order_by(Investment.asset_type.asc(), Investment.asset_name.asc()).all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        'Instrument', 'Ticker', 'Asset Type', 'Quantity', 'Avg Purchase Price',
        'Current Price', 'Invested Value', LBL_CURRENT_VALUE, 'Absolute Return',
        'Return %', 'Day Change %', 'Purchase Date', 'Notes'
    ])

    for h in holdings:
        writer.writerow([
            sanitize_csv_cell(h.asset_name),
            sanitize_csv_cell(h.ticker or ''),
            sanitize_csv_cell(h.asset_type),
            h.quantity,
            h.purchase_price,
            h.current_price,
            h.invested_value,
            h.current_value,
            h.absolute_return,
            f"{h.return_pct}%",
            f"{h.day_change_pct}%",
            sanitize_csv_cell(h.purchase_date),
            sanitize_csv_cell(h.notes or '')
        ])

    output.seek(0)
    filename = f"FinAxis_Holdings_{current_user.fullname.replace(' ', '_')}_{datetime.now().strftime('%Y%m%d')}.csv"
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment;filename={filename}"}
    )


@app.route('/goals')
@login_required
def goals():
    user_goals = Goal.query.filter_by(user_id=current_user.id).order_by(Goal.target_date.asc()).all()
    for g in user_goals:
        new_status = g.computed_status
        if g.status != new_status:
            g.status = new_status
    db.session.commit()

    active_goals_count = len(user_goals)
    total_target = round(sum(g.target_amount for g in user_goals), 2)
    total_saved = round(sum(g.current_amount for g in user_goals), 2)
    overall_progress = round((total_saved / total_target) * 100, 1) if total_target > 0 else 0.0

    user_accounts = Account.query.filter_by(user_id=current_user.id).order_by(Account.name.asc()).all()
    goal_names = [g.goal_name for g in user_goals]
    goal_saved_amounts = [g.current_amount for g in user_goals]
    goal_target_amounts = [g.target_amount for g in user_goals]

    keys = get_period_keys()
    cashflow = _get_recent_month_cashflow(current_user, keys)
    user_monthly_savings = round(cashflow['savings'], 2)
    top_expense_category = cashflow['top_expense_category']
    top_expense_amount = cashflow['top_expense_amount']

    return render_template(
        'goals.html',
        page_title='Financial Goal Planning',
        active_page='goals',
        goals=user_goals,
        active_goals_count=active_goals_count,
        total_target=total_target,
        total_saved=total_saved,
        overall_progress=overall_progress,
        accounts=user_accounts,
        goal_names=goal_names,
        goal_saved_amounts=goal_saved_amounts,
        goal_target_amounts=goal_target_amounts,
        user_monthly_savings=user_monthly_savings,
        top_expense_category=top_expense_category,
        top_expense_amount=top_expense_amount,
        today_date=datetime.now().strftime('%Y-%m-%d')
    )


def _resolve_and_check_account(user_id, account_id_str, amount):
    acc_id = _parse_optional_int(account_id_str)
    if not acc_id:
        return None, None
    acc = Account.query.filter_by(id=acc_id, user_id=user_id).first()
    if not acc:
        return None, None
    ok, err_msg = check_sufficient_balance(acc, amount)
    if not ok:
        return None, err_msg
    return acc, None


def _record_goal_deposit_transaction(user_id, goal_id, title, amount, date_val, notes, acc):
    linked_account_id = None
    if acc is not None:
        acc.balance = round(acc.balance - amount, 2)
        linked_account_id = acc.id

    txn = Transaction(
        user_id=user_id,
        account_id=linked_account_id,
        title=title,
        category=CAT_SAVINGS_GOALS,
        amount=amount,
        txn_type='expense',
        payment_mode=PAY_BANK_TRANSFER,
        date=date_val,
        status='Completed',
        notes=notes
    )
    db.session.add(txn)
    _apply_budget_expense(user_id, CAT_SAVINGS_GOALS)
    db.session.flush()

    gt = GoalTransaction(
        goal_id=goal_id,
        transaction_id=txn.id,
        amount=amount,
        date=date_val,
        notes=notes
    )
    db.session.add(gt)


def _validate_goal_fields(goal_name, goal_type, target_str, curr_str, target_date, return_str):
    if not goal_name:
        return None, 'Please enter a name for your goal.'
    if goal_type not in VALID_GOAL_TYPES:
        return None, 'Please choose a valid goal category.'
    if not validate_iso_date(target_date):
        return None, 'Please choose a valid target date (YYYY-MM-DD).'

    target_amount = parse_finite_float(target_str)
    current_amount = parse_finite_float(curr_str, default=0.0)
    expected_return_rate = parse_finite_float(return_str, default=10.0)

    if target_amount is None or current_amount is None or expected_return_rate is None:
        return None, 'Please enter valid numbers for your goal amounts.'
    if target_amount <= 0:
        return None, 'Target amount must be greater than zero.'
    if current_amount < 0:
        return None, 'Saved amount cannot be negative.'
    if not (0.0 <= expected_return_rate <= 100.0):
        return None, 'Expected yearly return rate must be between 0% and 100%.'

    return {
        'goal_name': goal_name,
        'goal_type': goal_type,
        'target_amount': round(target_amount, 2),
        'current_amount': round(current_amount, 2),
        'target_date': target_date,
        'expected_return_rate': round(expected_return_rate, 2)
    }, None


@app.route('/add-goal', methods=['POST'])
@login_required
def add_goal():
    parsed, err = _validate_goal_fields(
        request.form.get('goal_name', '').strip(),
        request.form.get('goal_type', 'Other').strip(),
        request.form.get('target_amount', '').strip(),
        request.form.get('current_amount', '0').strip(),
        request.form.get('target_date', '').strip(),
        request.form.get('expected_return_rate', '10.0').strip()
    )
    if err or not parsed:
        flash(err or 'Unable to create goal.', 'danger')
        return redirect(url_for('goals'))

    account_id_str = request.form.get('account_id', '').strip()
    linked_acc = None
    if parsed['current_amount'] > 0:
        linked_acc, bal_err = _resolve_and_check_account(current_user.id, account_id_str, parsed['current_amount'])
        if bal_err:
            flash(bal_err, 'danger')
            return redirect(url_for('goals'))

    g = Goal(
        user_id=current_user.id,
        goal_name=parsed['goal_name'],
        goal_type=parsed['goal_type'],
        target_amount=parsed['target_amount'],
        current_amount=parsed['current_amount'],
        target_date=parsed['target_date'],
        expected_return_rate=parsed['expected_return_rate'],
        status=STATUS_ON_TRACK
    )
    db.session.add(g)
    db.session.flush()
    g.status = g.computed_status

    if parsed['current_amount'] > 0:
        today = datetime.now().strftime('%Y-%m-%d')
        _record_goal_deposit_transaction(
            user_id=current_user.id,
            goal_id=g.id,
            title=f'Goal Initial Deposit: {parsed["goal_name"]}',
            amount=parsed['current_amount'],
            date_val=today,
            notes='Initial goal contribution',
            acc=linked_acc
        )

    db.session.commit()
    flash(f'Savings goal "{parsed["goal_name"]}" created successfully!', 'success')
    return redirect(url_for('goals'))


@app.route('/edit-goal/<int:goal_id>', methods=['POST'])
@login_required
def edit_goal(goal_id):
    goal = db.session.get(Goal, goal_id)
    if not goal or goal.user_id != current_user.id:
        flash(ERR_GOAL_NOT_FOUND, 'danger')
        return redirect(url_for('goals'))

    parsed, err = _validate_goal_fields(
        request.form.get('goal_name', goal.goal_name).strip(),
        request.form.get('goal_type', goal.goal_type).strip(),
        request.form.get('target_amount', str(goal.target_amount)).strip(),
        request.form.get('current_amount', str(goal.current_amount)).strip(),
        request.form.get('target_date', goal.target_date).strip(),
        request.form.get('expected_return_rate', str(goal.expected_return_rate)).strip()
    )
    if err or not parsed:
        flash(err or 'Unable to update goal.', 'danger')
        return redirect(url_for('goals'))

    goal.goal_name = parsed['goal_name']
    goal.goal_type = parsed['goal_type']
    goal.target_amount = parsed['target_amount']
    goal.current_amount = parsed['current_amount']
    goal.target_date = parsed['target_date']
    goal.expected_return_rate = parsed['expected_return_rate']
    goal.status = goal.computed_status
    db.session.commit()
    flash(f'Goal "{goal.goal_name}" updated successfully.', 'success')
    return redirect(url_for('goals'))


@app.route('/contribute-goal/<int:goal_id>', methods=['POST'])
@login_required
def contribute_goal(goal_id):
    goal = db.session.get(Goal, goal_id)
    if not goal or goal.user_id != current_user.id:
        flash(ERR_GOAL_NOT_FOUND, 'danger')
        return redirect(url_for('goals'))

    if goal.current_amount >= goal.target_amount:
        flash('This goal is already 100% funded!', 'info')
        return redirect(url_for('goals'))

    amount = parse_finite_float(request.form.get('amount', '').strip())
    date_val = request.form.get('date', datetime.now().strftime('%Y-%m-%d')).strip()
    notes = request.form.get('notes', '').strip()
    account_id_str = request.form.get('account_id', '').strip()

    if amount is None or amount <= 0:
        flash('Deposit amount must be a valid number greater than zero.', 'danger')
        return redirect(url_for('goals'))
    if not validate_iso_date(date_val):
        flash('Please choose a valid deposit date (YYYY-MM-DD).', 'danger')
        return redirect(url_for('goals'))

    amount = round(amount, 2)
    remaining = round(goal.remaining_amount, 2)
    if amount > remaining:
        flash(
            f'Deposit exceeds the remaining target for "{goal.goal_name}". '
            f'You only need {format_money(remaining)} more to reach 100%.',
            'danger'
        )
        return redirect(url_for('goals'))

    linked_acc, bal_err = _resolve_and_check_account(current_user.id, account_id_str, amount)
    if bal_err:
        flash(bal_err, 'danger')
        return redirect(url_for('goals'))

    goal.current_amount = round(goal.current_amount + amount, 2)
    goal.status = goal.computed_status

    _record_goal_deposit_transaction(
        user_id=current_user.id,
        goal_id=goal.id,
        title=f'Goal Contribution: {goal.goal_name}',
        amount=amount,
        date_val=date_val,
        notes=notes or f'Contribution to {goal.goal_name}',
        acc=linked_acc
    )

    db.session.commit()
    flash(f'Added {format_money(amount)} to "{goal.goal_name}" and recorded it in your transactions!', 'success')
    return redirect(url_for('goals'))


@app.route('/delete-goal/<int:goal_id>', methods=['POST'])
@login_required
def delete_goal(goal_id):
    goal = db.session.get(Goal, goal_id)
    if not goal or goal.user_id != current_user.id:
        flash(ERR_GOAL_NOT_FOUND, 'danger')
        return redirect(url_for('goals'))

    name = goal.goal_name
    for gt in goal.contributions:
        gt.transaction_id = None
    db.session.flush()
    db.session.delete(goal)
    db.session.commit()
    flash(f'Savings goal "{name}" deleted successfully.', 'success')
    return redirect(url_for('goals'))


def _classify_score_band(score):
    if score >= 80:
        return 'Excellent', 'score-excellent'
    if score >= 60:
        return 'Good', 'score-good'
    if score >= 40:
        return 'Fair', 'score-fair'
    return 'Needs Work', 'score-needs-work'


def _classify_cibil_band(score):
    if score >= 750:
        return 'Excellent', 'score-excellent', '#10b981'
    if score >= 650:
        return 'Good', 'score-good', '#2563eb'
    if score >= 550:
        return 'Fair', 'score-fair', '#f59e0b'
    return 'Poor', 'score-needs-work', '#ef4444'


def _get_recent_month_cashflow(user, keys=None):
    keys = keys or get_period_keys()
    cutoff = keys['today_str']
    actual_txns = [
        t for t in user.transactions
        if t.date and t.date <= cutoff
    ]
    target_month = keys['current_month_key']
    month_txns = [t for t in actual_txns if t.date.startswith(target_month)]
    if not month_txns and actual_txns:
        month_keys = sorted({t.date[:7] for t in actual_txns if len(t.date) >= 7}, reverse=True)
        if month_keys:
            target_month = month_keys[0]
            month_txns = [t for t in actual_txns if t.date.startswith(target_month)]

    m_in = round(sum(t.amount for t in month_txns if t.txn_type == 'income'), 2)
    m_out = round(sum(t.amount for t in month_txns if t.txn_type == 'expense'), 2)
    savings = round(m_in - m_out, 2)
    savings_rate = round((savings / m_in) * 100, 1) if m_in > 0 else 0.0

    cat_totals = {}
    for t in month_txns:
        if t.txn_type == 'expense':
            cat_totals[t.category] = cat_totals.get(t.category, 0.0) + t.amount
    top_cat = None
    top_amt = 0.0
    if cat_totals:
        top_cat, top_amt = max(cat_totals.items(), key=lambda x: x[1])
        top_amt = round(top_amt, 2)

    return {
        'month_key': target_month,
        'month_label': _format_month_label(target_month),
        'income': m_in,
        'expense': m_out,
        'savings': savings,
        'savings_rate': savings_rate,
        'top_expense_category': top_cat or 'discretionary spending',
        'top_expense_amount': top_amt
    }


def _get_avg_monthly_expense(user, keys=None):
    keys = keys or get_period_keys()
    cutoff = keys['today_str']
    expense_by_month = {}
    for t in user.transactions:
        if t.txn_type == 'expense' and t.date and t.date <= cutoff and len(t.date) >= 7:
            mk = t.date[:7]
            expense_by_month[mk] = expense_by_month.get(mk, 0.0) + t.amount
    if not expense_by_month:
        return 0.0
    recent_months = sorted(expense_by_month.keys(), reverse=True)[:3]
    avg_val = sum(expense_by_month[m] for m in recent_months) / len(recent_months)
    return round(avg_val, 2)


def _score_savings_rate_pts(m_in, savings_rate, max_pts=50, mid_pts=38):
    if m_in <= 0 or savings_rate <= 0:
        return 0
    if savings_rate >= 30.0:
        return max_pts
    if savings_rate >= 20.0:
        pts = mid_pts + int(round(((savings_rate - 20.0) / 10.0) * (max_pts - mid_pts)))
    else:
        pts = int(round((savings_rate / 20.0) * mid_pts))
    return max(0, min(max_pts, pts))


def _score_budget_discipline(user, month_key, keys):
    monthly_budgets = [b for b in user.budgets if b.period == 'Monthly']
    if not monthly_budgets:
        return 0, 0, 0, [], "No monthly budgets set yet — create budgets to unlock up to 30 pts."
    under_count = 0
    over_names = []
    spends_map = compute_all_budget_spends(user.id, monthly_budgets, month_key, keys['current_year_key'], keys['today_str'])
    for b in monthly_budgets:
        if spends_map.get(b.id, 0.0) <= b.allocated:
            under_count += 1
        else:
            over_names.append(b.name)
    pts = int(round((under_count / len(monthly_budgets)) * 30.0))
    detail = f"{under_count} of {len(monthly_budgets)} monthly budgets stayed under limit."
    return pts, under_count, len(monthly_budgets), over_names, detail


def _score_goal_progress(goals_list):
    if not goals_list:
        return 0, 0, "No savings goals yet — start a goal to build steady momentum."
    on_track_count = sum(1 for g in goals_list if g.computed_status in (STATUS_ON_TRACK, 'Completed'))
    funded_count = sum(1 for g in goals_list if (g.current_amount or 0.0) > 0)
    avg_prog = sum(g.progress_pct for g in goals_list) / len(goals_list)
    base_g = 6 if funded_count > 0 else 2
    prog_g = int(round(min(avg_prog / 50.0, 1.0) * 8.0))
    track_g = int(round((on_track_count / len(goals_list)) * 6.0))
    pts = max(0, min(20, base_g + prog_g + track_g))
    detail = f"{on_track_count} of {len(goals_list)} goals on track ({round(avg_prog, 1)}% avg funded)."
    return pts, on_track_count, detail


def _build_saving_tips(savings_rate, month_label, over_names, budgets_total, goals_total, on_track_count):
    tips = []
    if savings_rate < 20.0:
        tips.append(f"Aim to save at least 20% of your monthly income (currently {savings_rate}% in {month_label}).")
    else:
        tips.append(f"Great habit! You saved {savings_rate}% of your income in {month_label} — automate part of it into a goal or SIP.")

    if over_names:
        tips.append(f"Trim spending in {over_names[0]} to bring all monthly budgets back under 100%.")
    elif budgets_total == 0:
        tips.append("Set monthly spending limits on your top 3 expense categories on the Budgets page.")
    elif goals_total == 0 or on_track_count < goals_total:
        tips.append("Add a small monthly deposit toward your savings goals to keep every goal on track.")
    else:
        tips.append("All monthly budgets and goals are healthy — consider nudging your savings rate toward 30%.")
    return tips[:2]


def _compute_saving_score(user, keys=None):
    keys = keys or get_period_keys()
    cf = _get_recent_month_cashflow(user, keys)
    m_in = cf['income']
    m_out = cf['expense']
    savings_rate = cf['savings_rate']

    savings_pts = _score_savings_rate_pts(m_in, savings_rate, max_pts=50, mid_pts=38)
    budget_pts, under_count, budgets_total, over_names, budget_detail = _score_budget_discipline(user, cf['month_key'], keys)
    goals_list = list(user.goals)
    goal_pts, on_track_count, goal_detail = _score_goal_progress(goals_list)

    score = max(0, min(100, savings_pts + budget_pts + goal_pts))
    label, color_class = _classify_score_band(score)
    tips = _build_saving_tips(savings_rate, cf['month_label'], over_names, budgets_total, len(goals_list), on_track_count)

    return {
        'score': score,
        'label': label,
        'color_class': color_class,
        'month_label': cf['month_label'],
        'savings_rate': savings_rate,
        'monthly_income': m_in,
        'monthly_expense': m_out,
        'monthly_savings': cf['savings'],
        'budgets_under': under_count,
        'budgets_total': budgets_total,
        'goals_on_track': on_track_count,
        'goals_total': len(goals_list),
        'factors': [
            {
                'name': 'Monthly Savings Rate',
                'points': savings_pts,
                'max_points': 50,
                'pct': round((savings_pts / 50.0) * 100, 1),
                'detail': f"Saved {savings_rate}% ({format_money(cf['savings'])}) in {cf['month_label']}."
            },
            {
                'name': 'Budget Discipline',
                'points': budget_pts,
                'max_points': 30,
                'pct': round((budget_pts / 30.0) * 100, 1),
                'detail': budget_detail
            },
            {
                'name': 'Active Goal Progress',
                'points': goal_pts,
                'max_points': 20,
                'pct': round((goal_pts / 20.0) * 100, 1),
                'detail': goal_detail
            }
        ],
        'tips': tips
    }


def _score_investment_mix(inv_list, allocation_breakdown):
    if not inv_list:
        return 0, "Add your first holding to evaluate your asset mix balance."
    severe = [b for b in allocation_breakdown if abs(b['diff']) > 15.0]
    moderate = [b for b in allocation_breakdown if 3.0 < abs(b['diff']) <= 15.0]
    pts = max(0, min(30, 30 - (len(severe) * 8) - (len(moderate) * 3)))
    if not severe and not moderate:
        return pts, "Every asset class sits cleanly near its target share."
    return pts, f"{len(severe)} severely & {len(moderate)} mildly off-target classes."


def _score_return_tier(overall_return_pct):
    if overall_return_pct >= 10.0:
        return 15
    if overall_return_pct >= 5.0:
        return 12
    if overall_return_pct >= 0.0:
        return 9
    if overall_return_pct > -5.0:
        return 5
    return 2


def _score_months_covered_tier(months_covered):
    if months_covered >= 12.0:
        return 15
    if months_covered >= 6.0:
        return 12
    if months_covered >= 3.0:
        return 9
    if months_covered >= 1.0:
        return 6
    return 3


def _score_investment_growth(inv_list, total_val, overall_return_pct, avg_monthly_exp):
    if not inv_list:
        return 0, "Start a small monthly SIP to put your savings to work."
    ret_sub = _score_return_tier(overall_return_pct)
    if avg_monthly_exp > 0:
        months_covered = round(total_val / avg_monthly_exp, 1)
    else:
        months_covered = 6.0 if total_val > 0 else 0.0
    size_sub = _score_months_covered_tier(months_covered)
    pts = max(0, min(30, ret_sub + size_sub))
    detail = f"{overall_return_pct:+.1f}% overall return • portfolio equals {months_covered} mos of expenses."
    return pts, detail


def _build_investment_tips(inv_list, distinct_count, underweight_cats, overall_return_pct):
    tips = []
    if distinct_count < 3:
        tips.append("Spread your money across at least 3 asset types (such as Mutual Funds, Debt, and Gold) to lower risk.")
    elif underweight_cats:
        tips.append(f"Consider adding your next contribution to {underweight_cats[0]} to bring your asset mix closer to target.")
    else:
        tips.append(f"Nice diversification across {distinct_count} asset classes — review your mix every 6 months.")

    if not inv_list:
        tips.append("Use the Plan & Calculator tab on Investments to preview how even a small SIP grows over 12–60 months.")
    elif overall_return_pct < 0:
        tips.append("Stay patient during dips and avoid putting all your money into a single volatile stock.")
    else:
        tips.append("Keep investing steadily every month to grow your portfolio beyond 12 months of living expenses.")
    return tips[:2]


def _compute_investment_score(user, keys=None):
    keys = keys or get_period_keys()
    inv_list = list(user.investments)
    total_val = round(sum(i.current_value for i in inv_list), 2)
    total_inv = round(sum(i.invested_value for i in inv_list), 2)
    overall_return_pct = round(((total_val - total_inv) / total_inv) * 100, 2) if total_inv > 0 else 0.0
    allocation_breakdown = _build_allocation_breakdown(inv_list, total_val)

    normalized_classes = {('Debt' if i.asset_type == 'Bond' else i.asset_type) for i in inv_list}
    distinct_count = len(normalized_classes)
    div_pts = {0: 0, 1: 12, 2: 22, 3: 30, 4: 36}.get(distinct_count, 40)

    underweight_cats = [b['type'] for b in allocation_breakdown if b['hint'] == 'Underweight']
    mix_pts, mix_detail = _score_investment_mix(inv_list, allocation_breakdown)
    avg_monthly_exp = _get_avg_monthly_expense(user, keys)
    growth_pts, growth_detail = _score_investment_growth(inv_list, total_val, overall_return_pct, avg_monthly_exp)

    score = max(0, min(100, div_pts + mix_pts + growth_pts))
    label, color_class = _classify_score_band(score)
    tips = _build_investment_tips(inv_list, distinct_count, underweight_cats, overall_return_pct)

    return {
        'score': score,
        'label': label,
        'color_class': color_class,
        'distinct_classes': distinct_count,
        'total_portfolio_value': total_val,
        'overall_return_pct': overall_return_pct,
        'factors': [
            {
                'name': 'Portfolio Diversification',
                'points': div_pts,
                'max_points': 40,
                'pct': round((div_pts / 40.0) * 100, 1),
                'detail': f"Invested across {distinct_count} distinct asset {'class' if distinct_count == 1 else 'classes'}."
            },
            {
                'name': 'Target Mix Balance',
                'points': mix_pts,
                'max_points': 30,
                'pct': round((mix_pts / 30.0) * 100, 1),
                'detail': mix_detail
            },
            {
                'name': 'Active Wealth Building & Returns',
                'points': growth_pts,
                'max_points': 30,
                'pct': round((growth_pts / 30.0) * 100, 1),
                'detail': growth_detail
            }
        ],
        'tips': tips
    }


def _score_cibil_credit_card(user, monthly_income):
    cc_accounts = [a for a in user.accounts if a.account_type == PAY_CREDIT_CARD]
    cc_used = round(sum(abs(min(a.balance, 0.0)) for a in cc_accounts), 2)
    default_limit = 50000.0 if (user.currency or 'INR') == 'INR' else 3000.0
    per_card_limit = max(monthly_income * 2.0, default_limit)
    total_limit = round(per_card_limit * len(cc_accounts), 2) if cc_accounts else 0.0
    utilization_pct = round((cc_used / total_limit) * 100, 1) if total_limit > 0 else 0.0

    if not cc_accounts:
        return 25, utilization_pct, cc_used, 0, "No credit card accounts linked — low debt exposure."
    if cc_used <= 0:
        return 75, utilization_pct, cc_used, len(cc_accounts), "0% credit utilization — zero unpaid credit card balance."

    bands = [
        (15.0, 65, f"Very healthy {utilization_pct}% credit utilization ({format_money(cc_used)} used)."),
        (30.0, 45, f"Healthy {utilization_pct}% credit utilization (under the 30% rule)."),
        (50.0, 10, f"Moderate {utilization_pct}% utilization — try to keep card usage below 30%."),
        (75.0, -35, f"High {utilization_pct}% utilization — paying down your card will boost CIBIL."),
    ]
    for ceiling, pts, detail in bands:
        if utilization_pct <= ceiling:
            return pts, utilization_pct, cc_used, len(cc_accounts), detail
    return -85, utilization_pct, cc_used, len(cc_accounts), f"Very high {utilization_pct}% utilization — reduce card balances promptly."


def _score_cibil_discipline(saving_data):
    b_total = saving_data['budgets_total']
    b_under = saving_data['budgets_under']
    b_ratio = (b_under / b_total) if b_total > 0 else 0.65
    budget_adj = max(-25, min(40, int(round((b_ratio - 0.35) * 62.0))))

    s_rate = saving_data['savings_rate']
    if s_rate >= 20.0:
        flow_adj = 35
    elif s_rate >= 10.0:
        flow_adj = 25
    elif s_rate >= 0.0:
        flow_adj = 12
    else:
        flow_adj = -35

    disc_adj = budget_adj + flow_adj
    if b_total > 0:
        detail = f"{b_under}/{b_total} monthly budgets on target • {s_rate}% monthly savings rate."
    else:
        detail = f"{s_rate}% monthly savings rate."
    return budget_adj, disc_adj, detail


def _score_cibil_buffer(user, avg_monthly_exp):
    liquid_accounts = round(sum(max(a.balance, 0.0) for a in user.accounts if a.account_type != PAY_CREDIT_CARD), 2)
    inv_total = round(sum(i.current_value for i in user.investments), 2)
    total_reserves = round(liquid_accounts + inv_total, 2)
    if avg_monthly_exp > 0:
        buffer_months = round(total_reserves / avg_monthly_exp, 1)
    else:
        buffer_months = 6.0 if total_reserves > 0 else 0.0

    if buffer_months >= 6.0:
        buf_adj = 55
    elif buffer_months >= 3.0:
        buf_adj = 38
    elif buffer_months >= 1.0:
        buf_adj = 20
    elif total_reserves > 0:
        buf_adj = 5
    else:
        buf_adj = -25

    detail = f"{format_money(total_reserves)} in cash & investments (~{buffer_months} mos of expenses)."
    return buf_adj, buffer_months, total_reserves, detail


def _score_monthly_flow_delta(m_in, m_out):
    if m_in <= 0:
        return -20 if m_out > 0 else 10
    sr = ((m_in - m_out) / m_in) * 100.0
    if sr >= 20.0:
        return 35
    if sr >= 10.0:
        return 22
    if sr >= 0.0:
        return 8
    return -30


def _user_has_financial_activity(user, cutoff):
    has_txn = any(t.date and t.date <= cutoff for t in user.transactions)
    return bool(has_txn or user.accounts or user.budgets or user.investments or user.goals)


def _build_cibil_history(user, keys, base_score_without_flow, active_score):
    cutoff = keys['today_str']
    monthly_in = {}
    monthly_out = {}
    for t in user.transactions:
        if not t.date or t.date > cutoff or len(t.date) < 7:
            continue
        mk = t.date[:7]
        if t.txn_type == 'income':
            monthly_in[mk] = monthly_in.get(mk, 0.0) + t.amount
        elif t.txn_type == 'expense':
            monthly_out[mk] = monthly_out.get(mk, 0.0) + t.amount

    labels = []
    raw_scores = []
    for m in get_last_6_months():
        mk = m['key']
        m_in = monthly_in.get(mk, 0.0)
        m_out = monthly_out.get(mk, 0.0)
        if m_in <= 0 and m_out <= 0:
            continue
        labels.append(m['label'])
        m_flow = _score_monthly_flow_delta(m_in, m_out)
        raw_scores.append(max(300, min(900, int(round(base_score_without_flow + m_flow)))))

    if not raw_scores:
        return [], []
    offset = active_score - raw_scores[-1]
    history = [max(300, min(900, int(round(v + offset)))) for v in raw_scores]
    history[-1] = active_score
    return labels, history


def _build_cibil_tips(cc_count, utilization_pct, buffer_months):
    tips = []
    if cc_count > 0 and utilization_pct > 30.0:
        tips.append(f"Bring credit card usage under 30% (currently {utilization_pct}%) for the fastest score boost.")
    else:
        tips.append("Keep credit card utilization under 30% and pay full statement balances on time each month.")
    if buffer_months < 3.0:
        tips.append("Build at least 3 months of liquid emergency savings so unexpected bills never cause missed payments.")
    else:
        tips.append("Your emergency reserve provides a strong cushion — avoid unnecessary hard credit inquiries.")
    return tips[:2]


def _compute_cibil_score(user, saving_data=None, keys=None):
    keys = keys or get_period_keys()
    saving_data = saving_data or _compute_saving_score(user, keys)
    is_override = (user.cibil_override is not None and 300 <= user.cibil_override <= 900)
    has_activity = _user_has_financial_activity(user, keys['today_str'])

    if not has_activity and not is_override:
        return {
            'has_data': False,
            'score': None,
            'estimated_score': None,
            'is_override': False,
            'cibil_override': None,
            'band_label': LBL_NO_DATA_YET,
            'band_class': 'score-fair',
            'band_color': '#64748b',
            'utilization_pct': 0.0,
            'cc_used': 0.0,
            'cc_count': 0,
            'buffer_months': 0.0,
            'total_reserves': 0.0,
            'factors': [],
            'labels': [],
            'history': [],
            'tips': [
                'Add an account or log your first transactions so FinAxis can estimate your credit health from real data.',
                'Already know your actual CIBIL score? Enter it directly above to track it here.'
            ]
        }

    avg_monthly_exp = _get_avg_monthly_expense(user, keys)
    cc_adj, utilization_pct, cc_used, cc_count, cc_detail = _score_cibil_credit_card(user, saving_data['monthly_income'])
    budget_adj, disc_adj, disc_detail = _score_cibil_discipline(saving_data)
    buf_adj, buffer_months, total_reserves, buf_detail = _score_cibil_buffer(user, avg_monthly_exp)

    estimated_score = max(300, min(900, int(round(680 + cc_adj + disc_adj + buf_adj))))
    active_score = int(user.cibil_override) if is_override else estimated_score
    band_label, band_class, band_color = _classify_cibil_band(active_score)

    cibil_labels, cibil_history = _build_cibil_history(
        user, keys, 680 + cc_adj + budget_adj + buf_adj, active_score
    )
    credit_tips = _build_cibil_tips(cc_count, utilization_pct, buffer_months)

    return {
        'has_data': True,
        'score': active_score,
        'estimated_score': estimated_score,
        'is_override': is_override,
        'cibil_override': user.cibil_override,
        'band_label': band_label,
        'band_class': band_class,
        'band_color': band_color,
        'utilization_pct': utilization_pct,
        'cc_used': cc_used,
        'cc_count': cc_count,
        'buffer_months': buffer_months,
        'total_reserves': total_reserves,
        'factors': [
            {
                'name': 'Credit Card Utilization',
                'impact': f'{cc_adj:+d} pts',
                'is_positive': cc_adj >= 0,
                'detail': cc_detail
            },
            {
                'name': 'Spending & Budget Consistency',
                'impact': f'{disc_adj:+d} pts',
                'is_positive': disc_adj >= 0,
                'detail': disc_detail
            },
            {
                'name': 'Emergency & Asset Buffer',
                'impact': f'{buf_adj:+d} pts',
                'is_positive': buf_adj >= 0,
                'detail': buf_detail
            }
        ],
        'labels': cibil_labels,
        'history': cibil_history,
        'tips': credit_tips
    }


def _score_overall_goal_pillar(goals_list):
    if not goals_list:
        return 0
    on_track = sum(1 for g in goals_list if g.computed_status in (STATUS_ON_TRACK, 'Completed'))
    avg_prog = sum(g.progress_pct for g in goals_list) / len(goals_list)
    funded = sum(1 for g in goals_list if (g.current_amount or 0.0) > 0)
    base_pts = 4 if funded > 0 else 1
    prog_pts = int(round(min(avg_prog / 50.0, 1.0) * 6.0))
    track_pts = int(round((on_track / len(goals_list)) * 5.0))
    return max(0, min(15, base_pts + prog_pts + track_pts))


def _score_overall_credit_pillar(cibil):
    if not cibil.get('has_data') or cibil.get('score') is None:
        return 0
    cibil_norm = max(0.0, min(1.0, (cibil['score'] - 300.0) / 600.0))
    if cibil['buffer_months'] >= 3.0:
        buf_sub = 4
    elif cibil['buffer_months'] >= 1.0:
        buf_sub = 2
    else:
        buf_sub = 0
    return max(0, min(10, int(round(cibil_norm * 6.0)) + buf_sub))


def _classify_overall_grade(overall_score):
    if overall_score >= 90:
        return 'A+', 'Excellent', 'score-excellent'
    if overall_score >= 80:
        return 'A', 'Excellent', 'score-excellent'
    if overall_score >= 70:
        return 'B', 'Strong', 'score-good'
    if overall_score >= 55:
        return 'C', 'Steady', 'score-fair'
    return 'D', 'Needs Attention', 'score-needs-work'


def _build_overall_top_actions(p_savings, p_budget, p_invest, p_goals, p_credit, sr):
    specs = [
        (p_budget, 25, 2, 10, 'Apply recommended budgets or trim over-limit categories',
         'Bringing every spending category under a monthly cap boosts Budget Control directly.',
         'Open Smart Insights', url_for('insights')),
        (p_savings, 30, 2, 12, f'Lift your monthly savings rate toward 20%–30% (currently {sr}%)',
         'Review top spending spikes on Compare & Save and keep more of each paycheck.',
         'Compare & Save', url_for('compare')),
        (p_invest, 20, 2, 8, 'Diversify & rebalance underweight investment categories',
         'Spreading investments across Equity/Mutual Funds, Debt, and Gold improves stability.',
         'Plan Investments', url_for('investments', tab='planner')),
        (p_goals, 15, 2, 7, 'Fund an active savings goal every month',
         'Consistent monthly goal deposits raise Goal Momentum and keep target dates on track.',
         'Plan a Goal', url_for('goals')),
        (p_credit, 10, 1, 5, 'Keep credit card utilization under 30% & maintain 3+ months reserve',
         'Lower credit usage and liquid emergency cash strengthen Credit & Cashflow Stability.',
         'Check Accounts', url_for('accounts')),
    ]
    actions = [
        {
            'points_gain': max(min_g, min(max_g, cap - val)),
            'title': title,
            'detail': detail,
            'action_label': label,
            'action_url': target_url
        }
        for val, cap, min_g, max_g, title, detail, label, target_url in specs
        if val < cap
    ]
    actions.sort(key=lambda x: x['points_gain'], reverse=True)
    if not actions:
        actions.append({
            'points_gain': 0,
            'title': 'All 5 financial health pillars are maxed out — keep up the momentum!',
            'detail': 'Review your Smart Insights monthly to catch any unusual spending spikes early.',
            'action_label': 'View Smart Insights',
            'action_url': url_for('insights')
        })
    return actions[:3]


def _compute_overall_financial_health_score(user, saving=None, investment=None, cibil=None, keys=None):
    keys = keys or get_period_keys()
    saving = saving or _compute_saving_score(user, keys)
    investment = investment or _compute_investment_score(user, keys)
    cibil = cibil or _compute_cibil_score(user, saving, keys)

    sr = saving['savings_rate']
    has_activity = _user_has_financial_activity(user, keys['today_str'])
    p_savings = _score_savings_rate_pts(saving['monthly_income'], sr, max_pts=30, mid_pts=22)

    b_total = saving['budgets_total']
    b_under = saving['budgets_under']
    p_budget = max(0, min(25, int(round((b_under / b_total) * 25.0)))) if b_total > 0 else 0
    p_invest = max(0, min(20, int(round(investment['score'] * 0.20))))
    p_goals = _score_overall_goal_pillar(list(user.goals))
    p_credit = _score_overall_credit_pillar(cibil)

    overall_score = max(0, min(100, p_savings + p_budget + p_invest + p_goals + p_credit))
    if has_activity:
        grade, status_label, color_class = _classify_overall_grade(overall_score)
    else:
        grade, status_label, color_class = 'N/A', LBL_NO_DATA_YET, 'score-fair'

    budget_detail = f"{b_under}/{b_total} monthly budgets within limit" if b_total else "No monthly budgets set yet"
    credit_detail = f"CIBIL {cibil['score']} • {cibil['buffer_months']} mos reserve" if cibil.get('has_data') else "No credit or account data yet"
    pillars = [
        {'name': 'Savings Rate', 'points': p_savings, 'max_points': 30, 'pct': round((p_savings / 30.0) * 100, 1), 'detail': f"{sr}% saved in {saving['month_label']}"},
        {'name': 'Budget Control', 'points': p_budget, 'max_points': 25, 'pct': round((p_budget / 25.0) * 100, 1), 'detail': budget_detail},
        {'name': 'Investment Readiness', 'points': p_invest, 'max_points': 20, 'pct': round((p_invest / 20.0) * 100, 1), 'detail': f"{investment['distinct_classes']} asset classes • Score {investment['score']}/100"},
        {'name': 'Goal Momentum', 'points': p_goals, 'max_points': 15, 'pct': round((p_goals / 15.0) * 100, 1), 'detail': f"{saving['goals_on_track']}/{saving['goals_total']} goals on track"},
        {'name': 'Credit & Stability', 'points': p_credit, 'max_points': 10, 'pct': round((p_credit / 10.0) * 100, 1), 'detail': credit_detail}
    ]
    top_actions = _build_overall_top_actions(p_savings, p_budget, p_invest, p_goals, p_credit, sr)

    return {
        'has_data': has_activity,
        'score': overall_score,
        'grade': grade,
        'status_label': status_label,
        'color_class': color_class,
        'pillars': pillars,
        'pillar_labels': [p['name'] for p in pillars],
        'pillar_pcts': [p['pct'] for p in pillars],
        'pillar_points': [p['points'] for p in pillars],
        'pillar_max': [p['max_points'] for p in pillars],
        'top_actions': top_actions
    }


def _compute_financial_health_profile(user):
    keys = get_period_keys()
    saving = _compute_saving_score(user, keys)
    investment = _compute_investment_score(user, keys)
    cibil = _compute_cibil_score(user, saving, keys)
    overall = _compute_overall_financial_health_score(user, saving, investment, cibil, keys)
    return {
        'overall': overall,
        'saving': saving,
        'investment': investment,
        'cibil': cibil
    }


def _compute_roadmap_safety(user, avg_monthly_exp):
    liquid_cash = round(sum(max(a.balance, 0.0) for a in user.accounts if a.account_type != PAY_CREDIT_CARD), 2)
    three_month_target = round(avg_monthly_exp * 3.0, 2)
    if avg_monthly_exp > 0:
        months_covered = round(liquid_cash / avg_monthly_exp, 1)
    else:
        months_covered = 3.0 if liquid_cash > 0 else 0.0
    safety_ok = (liquid_cash >= three_month_target) if three_month_target > 0 else (liquid_cash > 0)
    safety_gap = round(max(three_month_target - liquid_cash, 0.0), 2)
    if three_month_target > 0:
        safety_pct = min(round((liquid_cash / three_month_target) * 100, 1), 100.0)
    else:
        safety_pct = 100.0 if liquid_cash > 0 else 0.0
    return liquid_cash, three_month_target, months_covered, safety_ok, safety_gap, safety_pct


def _build_beginner_investment_roadmap(user, allocation_breakdown):
    keys = get_period_keys()
    cf = _get_recent_month_cashflow(user, keys)
    avg_monthly_exp = _get_avg_monthly_expense(user, keys)
    liquid_cash, three_month_target, months_covered, safety_ok, safety_gap, safety_pct = _compute_roadmap_safety(
        user, avg_monthly_exp
    )

    monthly_surplus = round(max(cf['savings'], 0.0), 2)
    invest_share = 0.60 if safety_ok else 0.35
    recommended_monthly = round(monthly_surplus * invest_share, 2) if monthly_surplus > 0 else 0.0

    underweight_types = [b['type'] for b in allocation_breakdown if b['hint'] == 'Underweight']
    uw_set = set(underweight_types)
    debt_pct = 25 if safety_ok else 40
    gold_pct = 15
    growth_pct = 60 if safety_ok else 45

    suggested_split = [
        {
            'bucket': 'Safe / Debt & Liquid Funds',
            'pct': debt_pct,
            'amount': round(recommended_monthly * (debt_pct / 100.0), 2),
            'expected_rate': '7.5% p.a.',
            'is_underweight': bool(uw_set & {'Debt', 'Bond', 'Cash'}),
            'reason': 'Protects your emergency cushion with steady, low-volatility returns.'
        },
        {
            'bucket': 'Gold (Inflation Shield)',
            'pct': gold_pct,
            'amount': round(recommended_monthly * (gold_pct / 100.0), 2),
            'expected_rate': '9% p.a.',
            'is_underweight': ('Gold' in uw_set),
            'reason': 'Balances stock market swings and guards against rising prices.'
        },
        {
            'bucket': 'Growth (Mutual Funds & Equity)',
            'pct': growth_pct,
            'amount': round(recommended_monthly * (growth_pct / 100.0), 2),
            'expected_rate': '12% p.a.',
            'is_underweight': bool(uw_set & {'Equity', ASSET_MUTUAL_FUND, 'ETF'}),
            'reason': 'Long-term wealth engine through diversified index funds and quality stocks.'
        }
    ]

    return {
        'month_label': cf['month_label'],
        'liquid_cash': liquid_cash,
        'avg_monthly_expense': avg_monthly_exp,
        'three_month_target': three_month_target,
        'months_covered': months_covered,
        'safety_ok': safety_ok,
        'safety_gap': safety_gap,
        'safety_pct': safety_pct,
        'monthly_surplus': monthly_surplus,
        'recommended_monthly': recommended_monthly,
        'underweight_types': underweight_types,
        'suggested_split': suggested_split
    }


def _flash_budget_threshold_alerts(user_id, category):
    if not category:
        return
    keys = get_period_keys()
    user = db.session.get(User, user_id)
    pref_budget = True if (user is None or user.alert_budget_enabled is None) else bool(user.alert_budget_enabled)
    matched = BudgetCategory.query.filter(
        BudgetCategory.user_id == user_id,
        func.trim(func.lower(BudgetCategory.name)) == category.strip().lower()
    ).all()
    notif_changed = False
    for b in matched:
        spent = compute_budget_spent(user_id, b, keys['current_month_key'], keys['current_year_key'], keys['today_str'])
        item = build_live_budget_item(b, spent)
        if item['is_over']:
            over_by = round(spent - b.allocated, 2)
            msg = f'Budget Alert: You exceeded your "{b.name}" budget by {format_money(over_by)} ({item["percentage"]}% used)!'
            flash(msg, 'danger')
            if pref_budget:
                dkey = f"budget-over-{b.id}-{keys['current_month_key']}"
                _upsert_notification(
                    user_id, dkey, 'budget', 'danger',
                    f'Budget Exceeded: {b.name}',
                    f'Spent {format_money(spent)} vs. {format_money(b.allocated)} limit (over by {format_money(over_by)}, {item["percentage"]}% used).',
                    url_for('budgets'),
                    force_unread=True
                )
                notif_changed = True
        elif item['is_alert']:
            msg = f'Budget Warning: "{b.name}" has reached {item["percentage"]}% of your {format_money(b.allocated)} limit ({format_money(item["remaining"])} remaining).'
            flash(msg, 'warning')
            if pref_budget:
                dkey = f"budget-warn-{b.id}-{keys['current_month_key']}"
                _upsert_notification(
                    user_id, dkey, 'budget', 'warning',
                    f'Budget Near Limit: {b.name}',
                    f'Used {item["percentage"]}% of your {format_money(b.allocated)} limit ({format_money(item["remaining"])} remaining).',
                    url_for('budgets'),
                    force_unread=True
                )
                notif_changed = True
    if notif_changed:
        db.session.commit()


# ==========================================================================
# Milestone 3: Spending Pattern Analysis, Budget Recommendations & Alerts
# ==========================================================================

NEEDS_KEYWORDS = (
    'rent', 'housing', 'grocer', 'utilit', 'electric', 'water', 'internet',
    'bill', 'health', 'medical', 'insur', 'payroll', 'salary', 'wage', 'lease',
    'inventory', 'compliance', 'tax', 'education', 'tuition', 'transport',
    'fuel', 'commute', 'cloud', 'infrastructure', 'supplier', 'wholesale',
    'software', 'saas', 'emi', 'loan', 'maintenance'
)
SAVINGS_KEYWORDS = ('saving', 'goal', 'invest', 'sip', 'emergency', 'deposit')


def _classify_expense_bucket(category_name):
    low = (category_name or '').strip().lower()
    if any(k in low for k in SAVINGS_KEYWORDS):
        return 'savings'
    if any(k in low for k in NEEDS_KEYWORDS):
        return 'needs'
    return 'wants'


def _find_category_spike_anomalies(active_cats, active_month, active_month_label, prior_3, cat_month_totals):
    anomalies = []
    for cat in active_cats:
        cur_tot = round(cat_month_totals.get((cat, active_month), 0.0), 2)
        prior_vals = [
            cat_month_totals.get((cat, pm), 0.0)
            for pm in prior_3
            if cat_month_totals.get((cat, pm), 0.0) > 0
        ]
        if not prior_vals:
            continue
        baseline_avg = round(sum(prior_vals) / len(prior_vals), 2)
        if baseline_avg <= 0 or cur_tot < baseline_avg * 1.25:
            continue
        excess = round(cur_tot - baseline_avg, 2)
        excess_pct = round(((cur_tot - baseline_avg) / baseline_avg) * 100.0, 1)
        anomalies.append({
            'kind': 'category_spike',
            'category': cat,
            'title': f'{cat} Spending Spike',
            'current_amount': cur_tot,
            'baseline_amount': baseline_avg,
            'excess_amount': excess,
            'excess_pct': excess_pct,
            'date': active_month,
            'detail': f'Spent {format_money(cur_tot)} in {active_month_label} vs. 3-month avg of {format_money(baseline_avg)} (+{excess_pct}%).'
        })
    return anomalies


def _find_large_txn_anomalies(txns_6m, active_month, cat_txns_6m):
    anomalies = []
    seen = set()
    active_txns = [t for t in txns_6m if t.date[:7] == active_month]
    for t in active_txns:
        hist = cat_txns_6m.get(t.category, [])
        if len(hist) < 3:
            continue
        cat_avg_txn = sum(x.amount for x in hist) / len(hist)
        if cat_avg_txn <= 0 or t.amount < cat_avg_txn * 2.0:
            continue
        sig = (t.category.lower(), t.title.strip().lower(), round(t.amount, 2))
        if sig in seen:
            continue
        seen.add(sig)
        excess = round(t.amount - cat_avg_txn, 2)
        excess_pct = round(((t.amount - cat_avg_txn) / cat_avg_txn) * 100.0, 1)
        anomalies.append({
            'kind': 'large_txn',
            'category': t.category,
            'title': f'Unusually Large Expense: {t.title}',
            'current_amount': round(t.amount, 2),
            'baseline_amount': round(cat_avg_txn, 2),
            'excess_amount': excess,
            'excess_pct': excess_pct,
            'date': t.date,
            'detail': f'{format_money(t.amount)} on {t.date} is {round(t.amount / cat_avg_txn, 1)}x your typical {t.category} transaction ({format_money(cat_avg_txn)}).'
        })
    return anomalies


def _compute_weekday_weekend_stats(txns_6m):
    dow_labels = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
    dow_totals = [0.0] * 7
    dow_counts = [0] * 7
    for t in txns_6m:
        try:
            wd = datetime.strptime(t.date[:10], '%Y-%m-%d').weekday()
            dow_totals[wd] += t.amount
            dow_counts[wd] += 1
        except ValueError:
            continue

    dow_totals = [round(v, 2) for v in dow_totals]
    total_exp = round(sum(dow_totals), 2)
    weekday_total = round(sum(dow_totals[:5]), 2)
    weekend_total = round(sum(dow_totals[5:]), 2)
    weekday_count = sum(dow_counts[:5])
    weekend_count = sum(dow_counts[5:])

    if total_exp > 0:
        peak_idx = max(range(7), key=lambda idx: dow_totals[idx])
        peak_day = dow_labels[peak_idx]
        peak_day_amount = dow_totals[peak_idx]
    else:
        peak_day = 'No data yet'
        peak_day_amount = 0.0

    return {
        'dow_labels': dow_labels,
        'dow_totals': dow_totals,
        'total_6m_expense': total_exp,
        'weekday_total': weekday_total,
        'weekend_total': weekend_total,
        'weekday_share_pct': round((weekday_total / total_exp) * 100, 1) if total_exp > 0 else 0.0,
        'weekend_share_pct': round((weekend_total / total_exp) * 100, 1) if total_exp > 0 else 0.0,
        'weekday_avg_txn': round(weekday_total / weekday_count, 2) if weekday_count > 0 else 0.0,
        'weekend_avg_txn': round(weekend_total / weekend_count, 2) if weekend_count > 0 else 0.0,
        'peak_day': peak_day,
        'peak_day_amount': peak_day_amount
    }


def _add_txn_to_amount_cluster(clusters, txn):
    for cl in clusters:
        cl_avg = sum(cl['amounts']) / len(cl['amounts'])
        if cl_avg > 0 and abs(txn.amount - cl_avg) / cl_avg <= 0.10:
            cl['amounts'].append(txn.amount)
            cl['months'].add(txn.date[:7])
            return
    clusters.append({
        'title': f'{txn.category} (Recurring)',
        'category': txn.category,
        'amounts': [txn.amount],
        'months': {txn.date[:7]}
    })


def _collect_title_recurring(txns_6m):
    title_groups = {}
    for t in txns_6m:
        norm_title = re.sub(r'\s+', ' ', (t.title or '').strip().lower())
        if not norm_title:
            continue
        grp = title_groups.setdefault(norm_title, {
            'title': t.title.strip(),
            'category': t.category,
            'amounts': [],
            'months': set()
        })
        grp['amounts'].append(t.amount)
        grp['months'].add(t.date[:7])

    items = []
    matched_titles = set()
    for norm_t, grp in title_groups.items():
        if len(grp['months']) >= 2:
            avg_amt = round(sum(grp['amounts']) / len(grp['amounts']), 2)
            items.append({
                'title': grp['title'],
                'category': grp['category'],
                'avg_amount': avg_amt,
                'months_seen': len(grp['months']),
                'estimated_annual_cost': round(avg_amt * 12.0, 2)
            })
            matched_titles.add(norm_t)
    return items, matched_titles


def _detect_recurring_expenses(txns_6m):
    recurring_items, matched_titles = _collect_title_recurring(txns_6m)
    unmatched = [
        t for t in txns_6m
        if re.sub(r'\s+', ' ', (t.title or '').strip().lower()) not in matched_titles
    ]
    cat_clusters = {}
    for t in unmatched:
        clusters = cat_clusters.setdefault(t.category, [])
        _add_txn_to_amount_cluster(clusters, t)

    for clusters in cat_clusters.values():
        for cl in clusters:
            if len(cl['months']) >= 2:
                avg_amt = round(sum(cl['amounts']) / len(cl['amounts']), 2)
                recurring_items.append({
                    'title': cl['title'],
                    'category': cl['category'],
                    'avg_amount': avg_amt,
                    'months_seen': len(cl['months']),
                    'estimated_annual_cost': round(avg_amt * 12.0, 2)
                })

    recurring_items.sort(key=lambda x: x['avg_amount'], reverse=True)
    monthly_total = round(sum(r['avg_amount'] for r in recurring_items), 2)
    return recurring_items, monthly_total


def _compute_bucket_and_mode_mix(txns_6m, total_6m_exp):
    n_months = max(len({t.date[:7] for t in txns_6m}), 1)
    bucket_totals = {'needs': 0.0, 'wants': 0.0, 'savings': 0.0}
    mode_map = {}
    for t in txns_6m:
        bucket = _classify_expense_bucket(t.category)
        bucket_totals[bucket] += t.amount
        pm = (t.payment_mode or 'Other').strip() or 'Other'
        entry = mode_map.setdefault(pm, {'mode': pm, 'amount': 0.0, 'count': 0})
        entry['amount'] += t.amount
        entry['count'] += 1

    payment_modes = []
    for entry in sorted(mode_map.values(), key=lambda x: x['amount'], reverse=True):
        amt = round(entry['amount'], 2)
        payment_modes.append({
            'mode': entry['mode'],
            'amount': amt,
            'count': entry['count'],
            'pct': round((amt / total_6m_exp) * 100.0, 1) if total_6m_exp > 0 else 0.0
        })

    return {
        'avg_monthly_needs': round(bucket_totals['needs'] / n_months, 2),
        'avg_monthly_wants': round(bucket_totals['wants'] / n_months, 2),
        'avg_monthly_goal_deposits': round(bucket_totals['savings'] / n_months, 2),
        'payment_modes': payment_modes
    }


def _resolve_active_expense_month(txns_6m, current_month_key):
    if any(t.date[:7] == current_month_key for t in txns_6m) or not txns_6m:
        return current_month_key
    months_with_exp = sorted({t.date[:7] for t in txns_6m}, reverse=True)
    return months_with_exp[0] if months_with_exp else current_month_key


def _analyze_spending_patterns(user):
    keys = get_period_keys()
    cutoff = keys['today_str']
    month_set_6 = {m['key'] for m in get_last_6_months()}

    all_actual_expenses = [
        t for t in user.transactions
        if t.txn_type == 'expense' and t.date and t.date <= cutoff and len(t.date) >= 7
    ]
    txns_6m = [t for t in all_actual_expenses if t.date[:7] in month_set_6]
    active_month = _resolve_active_expense_month(txns_6m, keys['current_month_key'])
    active_month_label = _format_month_label(active_month)
    prior_3 = [_shift_month_key(active_month, -1), _shift_month_key(active_month, -2), _shift_month_key(active_month, -3)]

    cat_month_totals = {}
    cat_txns_6m = {}
    for t in all_actual_expenses:
        mk = t.date[:7]
        cat_month_totals[(t.category, mk)] = cat_month_totals.get((t.category, mk), 0.0) + t.amount
    for t in txns_6m:
        cat_txns_6m.setdefault(t.category, []).append(t)

    active_cats = sorted({t.category for t in txns_6m if t.date[:7] == active_month})
    anomalies = (
        _find_category_spike_anomalies(active_cats, active_month, active_month_label, prior_3, cat_month_totals)
        + _find_large_txn_anomalies(txns_6m, active_month, cat_txns_6m)
    )
    anomalies.sort(key=lambda x: x['excess_amount'], reverse=True)

    dow_stats = _compute_weekday_weekend_stats(txns_6m)
    recurring_items, monthly_recurring_total = _detect_recurring_expenses(txns_6m)
    mix_stats = _compute_bucket_and_mode_mix(txns_6m, dow_stats['total_6m_expense'])

    result = {
        'active_month': active_month,
        'active_month_label': active_month_label,
        'prior_3_months': prior_3,
        'cat_month_totals': cat_month_totals,
        'txns_6m': txns_6m,
        'anomalies': anomalies,
        'recurring_items': recurring_items,
        'monthly_recurring_total': monthly_recurring_total,
    }
    result.update(dow_stats)
    result.update(mix_stats)
    return result


def _compute_avg_monthly_income_6m(user, cutoff):
    month_set_6 = {m['key'] for m in get_last_6_months()}
    inc_by_month = {}
    for t in user.transactions:
        if t.txn_type != 'income' or not t.date or t.date > cutoff or len(t.date) < 7:
            continue
        mk = t.date[:7]
        if mk in month_set_6:
            inc_by_month[mk] = inc_by_month.get(mk, 0.0) + t.amount
    if inc_by_month:
        return round(sum(inc_by_month.values()) / len(inc_by_month), 2)
    return round((user.total_income or 0.0) / 12.0, 2)


def _build_50_30_20_coaching(avg_monthly_income, needs_pct, wants_pct, savings_pct):
    if avg_monthly_income <= 0:
        return "Log your monthly income (or update Yearly Income in Settings) so FinAxis can compare your spending against the 50/30/20 rule."
    if wants_pct > 30.0:
        trim_wants = round(((wants_pct - 30.0) / 100.0) * avg_monthly_income, 2)
        return f"Your Wants are at {wants_pct}% (above the 30% target). Shifting {format_money(trim_wants)}/mo from Wants to Savings brings you right to the 50/30/20 balance."
    if needs_pct > 55.0:
        return f"Your fixed Needs take {needs_pct}% of income (target 50%). Look for recurring bills or subscriptions to trim so your savings stay above 20%."
    if savings_pct >= 20.0:
        return f"Great balance! You save {savings_pct}% of your income (beating the 20% benchmark) while keeping Needs ({needs_pct}%) and Wants ({wants_pct}%) healthy."
    need_save = round(((20.0 - savings_pct) / 100.0) * avg_monthly_income, 2)
    return f"You're saving {savings_pct}% right now. Setting aside {format_money(need_save)} more each month will hit the recommended 20% savings benchmark."


def _build_50_30_20_benchmark(user, patterns, cutoff):
    avg_monthly_income = _compute_avg_monthly_income_6m(user, cutoff)
    avg_needs = patterns['avg_monthly_needs']
    avg_wants = patterns['avg_monthly_wants']
    avg_savings = round(max(avg_monthly_income - avg_needs - avg_wants, 0.0), 2)

    if avg_monthly_income > 0:
        needs_pct = round(min((avg_needs / avg_monthly_income) * 100.0, 100.0), 1)
        wants_pct = round(min((avg_wants / avg_monthly_income) * 100.0, 100.0), 1)
        savings_pct = round(max((avg_savings / avg_monthly_income) * 100.0, 0.0), 1)
    else:
        tot_exp = avg_needs + avg_wants + patterns['avg_monthly_goal_deposits']
        if tot_exp > 0:
            needs_pct = round((avg_needs / tot_exp) * 100.0, 1)
            wants_pct = round((avg_wants / tot_exp) * 100.0, 1)
            savings_pct = round((patterns['avg_monthly_goal_deposits'] / tot_exp) * 100.0, 1)
        else:
            needs_pct, wants_pct, savings_pct = 0.0, 0.0, 0.0

    return {
        'avg_monthly_income': avg_monthly_income,
        'needs_amount': avg_needs,
        'wants_amount': avg_wants,
        'savings_amount': avg_savings,
        'actual_split': [needs_pct, wants_pct, savings_pct],
        'target_split': [50.0, 30.0, 20.0],
        'needs_pct': needs_pct,
        'wants_pct': wants_pct,
        'savings_pct': savings_pct,
        'coaching': _build_50_30_20_coaching(avg_monthly_income, needs_pct, wants_pct, savings_pct)
    }


def _get_budget_recent_spends(budget_name, recent_3_months, cat_month_totals):
    m_spends = [cat_month_totals.get((budget_name, mk), 0.0) for mk in recent_3_months]
    if sum(m_spends) > 0:
        return m_spends
    low_b = budget_name.strip().lower()
    return [
        sum(val for (c, mk_k), val in cat_month_totals.items() if mk_k == mk and c.strip().lower() == low_b)
        for mk in recent_3_months
    ]


def _evaluate_existing_budget_rec(budget, recent_3_months, cat_month_totals):
    if budget.period != 'Monthly' or budget.allocated <= 0:
        return None
    m_spends = _get_budget_recent_spends(budget.name, recent_3_months, cat_month_totals)
    active_vals = [v for v in m_spends if v > 0]
    if not active_vals:
        return None
    avg_3m = round(sum(active_vals) / len(active_vals), 2)
    over_months = sum(1 for v in m_spends if v > budget.allocated * 1.15)
    under_months = sum(1 for v in m_spends if v < budget.allocated * 0.60)

    if over_months >= 2:
        suggested = max(100.0, float(round(avg_3m * 0.92, -1)))
        return {
            'category': budget.name,
            'action_type': 'adjust_over',
            'badge': 'Consistently Over',
            'badge_class': 'pill-at-risk',
            'current_limit': budget.allocated,
            'avg_spend': avg_3m,
            'suggested_limit': suggested,
            'reason': f'Spending exceeded your {format_money(budget.allocated)} limit by >15% in {over_months} recent months (avg {format_money(avg_3m)}). Aim for {format_money(suggested)} to trim ~8% realistically.'
        }
    if under_months >= 2 and budget.allocated > avg_3m * 1.35:
        suggested = max(100.0, float(round(avg_3m * 1.15, -1)))
        freed = round(max(budget.allocated - suggested, 0.0), 2)
        if freed >= 10.0:
            return {
                'category': budget.name,
                'action_type': 'trim_unused',
                'badge': 'Free Up Cash',
                'badge_class': 'pill-completed',
                'current_limit': budget.allocated,
                'avg_spend': avg_3m,
                'suggested_limit': suggested,
                'reason': f'You consistently spend under 60% of your {format_money(budget.allocated)} limit (avg {format_money(avg_3m)}). Lowering to {format_money(suggested)} frees {format_money(freed)}/mo for Savings & Goals.'
            }
    return None


def _build_existing_budget_recs(existing_budgets, recent_3_months, cat_month_totals):
    recs = []
    for b in existing_budgets:
        rec = _evaluate_existing_budget_rec(b, recent_3_months, cat_month_totals)
        if rec:
            recs.append(rec)
    return recs


def _collect_unbudgeted_recent_60_cats(user, budgeted_lower, cutoff):
    cutoff_dt = datetime.strptime(cutoff, '%Y-%m-%d')
    start_60_str = (cutoff_dt - timedelta(days=60)).strftime('%Y-%m-%d')
    recent_60_cats = {}
    for t in user.transactions:
        if t.txn_type != 'expense' or not t.date or not (start_60_str <= t.date <= cutoff):
            continue
        cat_clean = t.category.strip()
        if cat_clean.lower() == CAT_SAVINGS_GOALS.lower() or cat_clean.lower() in budgeted_lower:
            continue
        recent_60_cats.setdefault(cat_clean, []).append(t.amount)
    return recent_60_cats


def _build_unbudgeted_category_recs(user, budgeted_lower, recent_3_months, cat_month_totals, cutoff):
    recent_60_cats = _collect_unbudgeted_recent_60_cats(user, budgeted_lower, cutoff)
    recs = []
    for cat_name, amounts in sorted(recent_60_cats.items(), key=lambda x: sum(x[1]), reverse=True):
        m_vals = [
            cat_month_totals.get((cat_name, mk), 0.0)
            for mk in recent_3_months
            if cat_month_totals.get((cat_name, mk), 0.0) > 0
        ]
        avg_3m = round(sum(m_vals) / len(m_vals), 2) if m_vals else round(sum(amounts) / 2.0, 2)
        if avg_3m <= 0:
            continue
        suggested = max(100.0, float(round(avg_3m * 0.95, -1)))
        recs.append({
            'category': cat_name,
            'action_type': 'create_new',
            'badge': 'No Budget Yet',
            'badge_class': 'pill-on-track',
            'current_limit': None,
            'avg_spend': avg_3m,
            'suggested_limit': suggested,
            'reason': f'Active spending category over the last 60 days (avg {format_money(avg_3m)}/mo) with no monthly cap. Setting {format_money(suggested)} trims ~5% automatically.'
        })
    return recs


def _generate_budget_recommendations(user, patterns):
    cutoff = get_period_keys()['today_str']
    benchmark = _build_50_30_20_benchmark(user, patterns, cutoff)
    recent_3_months = [
        patterns['active_month'],
        _shift_month_key(patterns['active_month'], -1),
        _shift_month_key(patterns['active_month'], -2)
    ]
    cat_month_totals = patterns['cat_month_totals']
    existing_budgets = BudgetCategory.query.filter_by(user_id=user.id).all()
    budgeted_lower = {b.name.strip().lower() for b in existing_budgets}

    recommendations = (
        _build_existing_budget_recs(existing_budgets, recent_3_months, cat_month_totals)
        + _build_unbudgeted_category_recs(user, budgeted_lower, recent_3_months, cat_month_totals, cutoff)
    )
    return {
        'benchmark': benchmark,
        'recommendations': recommendations
    }


def _upsert_notification(user_id, dedup_key, category, severity, title, message, action_url=None, force_unread=False):
    existing = Notification.query.filter_by(user_id=user_id, dedup_key=dedup_key).first()
    if existing:
        changed = False
        if existing.title != title:
            existing.title = title
            changed = True
        if existing.message != message:
            existing.message = message
            changed = True
        if existing.severity != severity:
            existing.severity = severity
            changed = True
        if force_unread and existing.is_read:
            existing.is_read = False
            existing.created_at = datetime.now(timezone.utc)
            changed = True
        return changed

    n = Notification(
        user_id=user_id,
        dedup_key=dedup_key,
        category=category,
        severity=severity,
        title=title[:160],
        message=message[:350],
        action_url=action_url,
        is_read=False
    )
    db.session.add(n)
    return True


def _sync_budget_notifications(user, cur_month):
    changed = False
    for a in _collect_budget_alerts(user):
        kind = 'over' if a['is_over'] else 'warn'
        dkey = f"budget-{kind}-{a['id']}-{cur_month}"
        if a['is_over']:
            title = f"Budget Exceeded: {a['category']}"
            msg = f"Spent {format_money(a['spent'])} vs. {format_money(a['allocated'])} limit (over by {format_money(a['over_by'])}, {a['pct']}% used)."
            sev = 'danger'
        else:
            title = f"Budget Near Limit: {a['category']}"
            msg = f"Used {a['pct']}% of your {format_money(a['allocated'])} limit ({format_money(a['remaining'])} left)."
            sev = 'warning'
        if _upsert_notification(user.id, dkey, 'budget', sev, title, msg, url_for('budgets')):
            changed = True
    return changed


def _sync_anomaly_notifications(user):
    changed = False
    patterns = _analyze_spending_patterns(user)
    for an in patterns['anomalies'][:4]:
        slug = re.sub(RE_NON_ALNUM, '-', an['category'].lower()).strip('-') or 'cat'
        dkey = f"anomaly-{slug}-{an['kind']}-{patterns['active_month']}"
        if _upsert_notification(user.id, dkey, 'anomaly', 'warning', an['title'], an['detail'], url_for('insights')):
            changed = True
    return changed


def _sync_goal_notifications(user, cur_month):
    changed = False
    for g in user.goals:
        if g.computed_status == STATUS_AT_RISK:
            dkey = f"goal-risk-{g.id}-{cur_month}"
            msg = f"Behind target date ({g.target_date}). Try saving {format_money(g.recommended_monthly_saving)}/mo."
            if _upsert_notification(user.id, dkey, 'goal', 'warning', f'Goal Needs Attention: {g.goal_name}', msg, url_for('goals')):
                changed = True
        elif g.progress_pct >= 100.0:
            dkey = f"goal-done-{g.id}-{cur_month}"
            msg = f"Congratulations! You saved your full target of {format_money(g.target_amount)}."
            if _upsert_notification(user.id, dkey, 'goal', 'success', f'Goal Reached: {g.goal_name}', msg, url_for('goals')):
                changed = True
    return changed


def _sync_investment_notifications(user, cur_month):
    changed = False
    inv_url = url_for('investments')
    for inv in user.investments:
        if inv.return_pct <= -10.0:
            if _upsert_notification(user.id, f"inv-drop-{inv.id}-{cur_month}", 'investment', 'danger', f'{inv.asset_name} Price Drop', f'Down {inv.return_pct}% from your buy price.', inv_url):
                changed = True
        elif inv.return_pct >= 25.0:
            if _upsert_notification(user.id, f"inv-gain-{inv.id}-{cur_month}", 'investment', 'success', f'{inv.asset_name} Growing Strong', f'Up +{inv.return_pct}% since you bought it.', inv_url):
                changed = True
        elif abs(inv.day_change_pct or 0.0) >= 3.0:
            if _upsert_notification(user.id, f"inv-move-{inv.id}-{cur_month}", 'investment', 'info', f'{inv.asset_name} Big Move Today', f'Changed {inv.day_change_pct:+.1f}% since yesterday.', inv_url):
                changed = True
    return changed


def _sync_bill_notifications(user):
    changed = False
    today = datetime.now().date()
    soon_cutoff = (today + timedelta(days=3)).strftime('%Y-%m-%d')
    today_str = today.strftime('%Y-%m-%d')
    bills_url = url_for('bills')
    for bill in user.recurring_bills:
        if not bill.is_active or not bill.next_due_date or bill.next_due_date > soon_cutoff:
            continue
        is_overdue = bill.next_due_date < today_str
        sev = 'danger' if is_overdue else 'warning'
        prefix = 'Bill Overdue' if is_overdue else 'Bill Due Soon'
        title = f'{prefix}: {bill.title}'
        msg = f'{format_money(bill.amount)} ({bill.frequency}) due on {bill.next_due_date}.'
        dkey = f'bill-due-{bill.id}-{bill.next_due_date}'
        if _upsert_notification(user.id, dkey, 'budget', sev, title, msg, bills_url):
            changed = True
    return changed


def _is_alert_enabled(flag_val):
    return True if flag_val is None else bool(flag_val)


def _sync_user_notifications(user):
    if not user or not user.is_authenticated:
        return
    cur_month = get_period_keys()['current_month_key']
    changed = False

    if _is_alert_enabled(user.alert_budget_enabled):
        changed = _sync_budget_notifications(user, cur_month) or changed
        changed = _sync_bill_notifications(user) or changed
    if _is_alert_enabled(user.alert_anomaly_enabled):
        changed = _sync_anomaly_notifications(user) or changed
    if _is_alert_enabled(user.alert_goal_enabled):
        changed = _sync_goal_notifications(user, cur_month) or changed
    if _is_alert_enabled(user.alert_investment_enabled):
        changed = _sync_investment_notifications(user, cur_month) or changed

    if changed:
        db.session.commit()


@app.route('/insights')
@login_required
def insights():
    patterns = _analyze_spending_patterns(current_user)
    budget_recs = _generate_budget_recommendations(current_user, patterns)
    tracked_bill_titles = {b.title.strip().lower() for b in current_user.recurring_bills}
    return render_template(
        'insights.html',
        active_page='insights',
        page_title='Smart Insights',
        patterns=patterns,
        benchmark=budget_recs['benchmark'],
        recommendations=budget_recs['recommendations'],
        tracked_bill_titles=tracked_bill_titles
    )


@app.route('/insights/apply-budget', methods=['POST'])
@login_required
def apply_recommended_budget():
    name = request.form.get('name', '').strip()
    allocated = parse_finite_float(request.form.get('allocated', '').strip())
    period = request.form.get('period', 'Monthly').strip() or 'Monthly'
    thresh_raw = parse_finite_float(request.form.get('alert_threshold', '80').strip(), default=80.0)

    if not name:
        flash('Budget category name is required.', 'danger')
        return redirect(url_for('insights'))
    if allocated is None or allocated <= 0:
        flash('Budget limit must be a positive number.', 'danger')
        return redirect(url_for('insights'))
    if period not in VALID_BUDGET_PERIODS:
        period = 'Monthly'
    thresh = int(max(1, min(100, round(thresh_raw if thresh_raw is not None else 80))))
    allocated = round(allocated, 2)

    existing = BudgetCategory.query.filter(
        BudgetCategory.user_id == current_user.id,
        func.lower(BudgetCategory.name) == name.lower(),
        BudgetCategory.period == period
    ).first()

    if existing:
        existing.allocated = allocated
        existing.alert_threshold = thresh
        db.session.flush()
        existing.spent = compute_budget_spent(current_user.id, existing)
        db.session.commit()
        flash(f'Updated "{existing.name}" {period} budget to {format_money(allocated)} (live spent: {format_money(existing.spent)}).', 'success')
    else:
        new_b = BudgetCategory(
            user_id=current_user.id,
            name=name,
            allocated=allocated,
            spent=0.0,
            period=period,
            alert_threshold=thresh
        )
        db.session.add(new_b)
        db.session.flush()
        new_b.spent = compute_budget_spent(current_user.id, new_b)
        db.session.commit()
        flash(f'Created "{new_b.name}" {period} budget at {format_money(allocated)} (live spent: {format_money(new_b.spent)}).', 'success')

    return redirect(url_for('insights'))


def _filter_notifications_list(all_notifs, active_filter):
    predicates = {
        'unread': lambda n: not n.is_read,
        'critical': lambda n: n.severity in ('danger', 'warning'),
    }
    pred = predicates.get(active_filter)
    if pred is not None:
        return list(filter(pred, all_notifs))
    if active_filter in ('budget', 'anomaly', 'goal', 'investment'):
        return [n for n in all_notifs if n.category == active_filter]
    return all_notifs


def _count_notifications(all_notifs):
    counts = {
        'all': len(all_notifs),
        'unread': 0,
        'read': 0,
        'critical': 0,
        'budget': 0,
        'anomaly': 0,
        'goal': 0,
        'investment': 0
    }
    for n in all_notifs:
        counts['read' if n.is_read else 'unread'] += 1
        if n.severity in ('danger', 'warning'):
            counts['critical'] += 1
        if n.category in counts:
            counts[n.category] += 1
    return counts


@app.route('/notifications')
@login_required
def notifications():
    _sync_user_notifications(current_user)
    active_filter = request.args.get('filter', 'all').strip().lower()
    if active_filter not in ('all', 'unread', 'critical', 'budget', 'anomaly', 'goal', 'investment'):
        active_filter = 'all'

    all_notifs = Notification.query.filter_by(user_id=current_user.id).order_by(
        Notification.is_read.asc(),
        Notification.created_at.desc(),
        Notification.id.desc()
    ).all()

    return render_template(
        'notifications.html',
        active_page='notifications',
        page_title='Notifications & Alerts',
        notifications=_filter_notifications_list(all_notifs, active_filter),
        active_filter=active_filter,
        counts=_count_notifications(all_notifs)
    )


@app.route('/notifications/<int:notif_id>/read', methods=['POST'])
@login_required
def mark_notification_read(notif_id):
    notif = Notification.query.filter_by(id=notif_id, user_id=current_user.id).first()
    if not notif:
        flash('Notification not found.', 'danger')
        return redirect(url_for('notifications'))
    notif.is_read = True
    db.session.commit()
    next_url = request.form.get('next', '').strip()
    if is_safe_redirect_url(next_url):
        return redirect(next_url)
    return redirect(url_for('notifications'))


@app.route('/notifications/mark-all-read', methods=['POST'])
@login_required
def mark_all_notifications_read():
    Notification.query.filter_by(user_id=current_user.id, is_read=False).update({'is_read': True})
    db.session.commit()
    flash('All notifications marked as read.', 'success')
    next_url = request.form.get('next', '').strip()
    if is_safe_redirect_url(next_url):
        return redirect(next_url)
    return redirect(url_for('notifications'))


@app.route('/notifications/clear-read', methods=['POST'])
@login_required
def clear_read_notifications():
    deleted = Notification.query.filter_by(user_id=current_user.id, is_read=True).delete()
    db.session.commit()
    flash(f'Cleared {deleted} read {"notification" if deleted == 1 else "notifications"}.', 'info')
    return redirect(url_for('notifications'))


@app.route('/health')
@login_required
def health():
    profile = _compute_financial_health_profile(current_user)
    return render_template(
        'health.html',
        active_page='health',
        page_title='Financial Health & CIBIL',
        health=profile
    )


@app.route('/health/cibil', methods=['POST'])
@login_required
def update_cibil():
    action = request.form.get('action', '').strip().lower()
    score_str = request.form.get('cibil_score', '').strip()

    if action == 'reset' or score_str == '':
        current_user.cibil_override = None
        db.session.commit()
        flash('Reset to FinAxis live estimated CIBIL score.', 'info')
        return redirect(url_for('health'))

    parsed = parse_finite_float(score_str)
    if parsed is None or parsed != int(parsed) or not (300 <= int(parsed) <= 900):
        flash('Please enter a valid whole-number CIBIL score between 300 and 900.', 'danger')
        return redirect(url_for('health'))

    current_user.cibil_override = int(parsed)
    db.session.commit()
    flash(f'Saved your actual CIBIL score ({current_user.cibil_override} / 900).', 'success')
    return redirect(url_for('health'))


def _build_settings_fx_context(user_currency):
    _seed_fx_rate_cache()
    rows = FxRateCache.query.order_by(FxRateCache.currency_code.asc()).all()
    rate_map = {r.currency_code: float(r.rate_from_usd) for r in rows}
    user_rate_usd = rate_map.get(user_currency, FALLBACK_FX_RATES.get(user_currency, 1.0))
    if user_rate_usd <= 0:
        user_rate_usd = 1.0

    fx_items = []
    latest_ts = None
    for r in rows:
        if r.currency_code not in CURRENCIES:
            continue
        if r.updated_at and (latest_ts is None or r.updated_at > latest_ts):
            latest_ts = r.updated_at
        per_unit_user = round(r.rate_from_usd / user_rate_usd, 4)
        fx_items.append({
            'code': r.currency_code,
            'symbol': CURRENCIES[r.currency_code]['symbol'],
            'name': CURRENCIES[r.currency_code]['name'],
            'rate_from_usd': round(float(r.rate_from_usd), 4),
            'per_user_currency': per_unit_user,
        })
    last_updated = latest_ts.strftime('%Y-%m-%d %H:%M UTC') if latest_ts else 'Built-in fallback'
    return fx_items, last_updated


@app.route('/settings')
@login_required
def settings():
    active_tab = request.args.get('tab', 'appearance').strip().lower()
    if active_tab not in ('appearance', 'profile', 'security', 'alerts'):
        active_tab = 'appearance'
    fx_items, fx_last_updated = _build_settings_fx_context(current_user.currency or 'INR')
    user_accounts = Account.query.filter_by(user_id=current_user.id).order_by(Account.name.asc()).all()
    quick_capture_url = (
        url_for('quick_capture_public_page', token=current_user.quick_capture_token, _external=True)
        if current_user.quick_capture_token else None
    )
    return render_template(
        'settings.html',
        active_page='settings',
        page_title='Settings',
        active_tab=active_tab,
        user=current_user,
        user_accounts=user_accounts,
        quick_capture_url=quick_capture_url,
        fx_items=fx_items,
        fx_last_updated=fx_last_updated
    )


@app.route('/settings/quick-capture', methods=['POST'])
@login_required
def update_quick_capture_settings():
    acc_id = _parse_optional_int(request.form.get('default_quick_account_id', '').strip())
    if acc_id:
        acc = Account.query.filter_by(id=acc_id, user_id=current_user.id).first()
        current_user.default_quick_account_id = acc.id if acc else None
    else:
        current_user.default_quick_account_id = None
    current_user.auto_budget_small_expenses = ('auto_budget_small_expenses' in request.form)
    db.session.commit()
    flash('Quick Capture & Auto-Budget preferences saved!', 'success')
    return redirect(url_for('settings', tab='profile'))


@app.route('/settings/quick-token', methods=['POST'])
@login_required
def manage_quick_capture_token():
    action = request.form.get('action', 'generate').strip().lower()
    if action == 'revoke':
        current_user.quick_capture_token = None
        db.session.commit()
        flash('Your no-login Quick Capture link has been revoked immediately.', 'info')
        return redirect(url_for('settings', tab='profile'))

    if action in ('generate', 'regenerate'):
        current_user.quick_capture_token = secrets.token_urlsafe(24)
        db.session.commit()
        verb = 'regenerated' if action == 'regenerate' else 'generated'
        flash(f'Your private write-only Quick Capture link has been {verb}!', 'success')
    return redirect(url_for('settings', tab='profile'))


@app.route('/settings/alerts', methods=['POST'])
@login_required
def update_alert_preferences():
    current_user.alert_budget_enabled = ('alert_budget_enabled' in request.form)
    current_user.alert_anomaly_enabled = ('alert_anomaly_enabled' in request.form)
    current_user.alert_goal_enabled = ('alert_goal_enabled' in request.form)
    current_user.alert_investment_enabled = ('alert_investment_enabled' in request.form)
    db.session.commit()
    flash('Alert & notification preferences updated!', 'success')
    return redirect(url_for('settings', tab='alerts'))


def _validate_profile_contact(fullname, email, phone, country, user_id):
    if not fullname:
        return 'Full name is required.', None
    if not email or not validate_email_format(email):
        return 'Valid email address is required.', None
    if User.query.filter(User.email == email, User.id != user_id).first():
        return 'This email address is already in use by another account.', None

    is_valid_phone, formatted_phone = validate_phone(phone, country)
    if not is_valid_phone:
        if country == 'India':
            return 'Please enter a valid 10-digit Indian phone number starting with 6, 7, 8, or 9.', None
        return 'Please enter a valid international phone number (7 to 15 digits).', None
    return None, formatted_phone


def _parse_profile_age(age_str, default_age):
    if not age_str:
        return default_age, None
    try:
        val = int(age_str)
        if 18 <= val <= 110:
            return val, None
        return default_age, 'Age must be between 18 and 110.'
    except ValueError:
        return default_age, 'Invalid numeric age.'


def _parse_profile_income(income_str, default_income):
    if not income_str:
        return default_income
    val = parse_finite_float(income_str)
    if val is None or val < 0:
        return default_income
    return round(val, 2)


@app.route('/settings/profile', methods=['POST'])
@login_required
def update_profile():
    fullname = request.form.get('fullname', '').strip()
    email = request.form.get('email', '').strip().lower()
    phone = request.form.get('phone', '').strip()
    country = request.form.get('country', 'India').strip()
    currency = request.form.get('currency', 'INR').strip()
    address = request.form.get('address', '').strip()
    age_str = request.form.get('age', '').strip()
    biz_name = request.form.get('business_name', '').strip()
    income_str = request.form.get('total_income', '0').strip()
    income_sources = request.form.get('income_sources', '').strip()
    financial_preferences = request.form.get('financial_preferences', '').strip()

    contact_err, formatted_phone = _validate_profile_contact(fullname, email, phone, country, current_user.id)
    if contact_err:
        flash(contact_err, 'danger')
        return redirect(url_for('settings'))

    age, age_err = _parse_profile_age(age_str, current_user.age)
    if age_err:
        flash(age_err, 'danger')
        return redirect(url_for('settings'))

    current_user.fullname = fullname
    current_user.email = email
    current_user.phone = formatted_phone
    current_user.country = country
    if currency in CURRENCIES:
        current_user.currency = currency
    current_user.address = address
    current_user.age = age
    current_user.business_name = biz_name if biz_name else None
    current_user.total_income = _parse_profile_income(income_str, current_user.total_income)
    current_user.income_sources = income_sources
    current_user.financial_preferences = financial_preferences

    db.session.commit()
    flash('Your profile and financial preferences have been updated.', 'success')
    return redirect(url_for('settings'))


@app.route('/settings/security', methods=['POST'])
@login_required
def update_security():
    current_pw = request.form.get('current_password', '')
    new_pw = request.form.get('new_password', '')
    confirm_pw = request.form.get('confirm_password', '')

    if not check_password_hash(current_user.password, current_pw):
        flash('The current password entered is incorrect.', 'danger')
        return redirect(url_for('settings'))

    if len(new_pw) < 8:
        flash('New password must be at least 8 characters long.', 'danger')
        return redirect(url_for('settings'))

    if new_pw != confirm_pw:
        flash('New passwords do not match.', 'danger')
        return redirect(url_for('settings'))

    current_user.password = generate_password_hash(new_pw)
    db.session.commit()
    flash('Your password has been changed successfully.', 'success')
    return redirect(url_for('settings'))


@app.route('/settings/theme', methods=['POST'])
@login_required
def update_theme():
    theme = request.form.get('theme', 'light').strip()
    if theme in ['light', 'dark']:
        current_user.theme = theme
        db.session.commit()
        flash(f'Theme changed to {theme.capitalize()} Mode.', 'success')
    return redirect(url_for('settings'))


@app.route('/toggle-theme', methods=['POST'])
@login_required
def toggle_theme():
    current_user.theme = 'dark' if current_user.theme == 'light' else 'light'
    db.session.commit()
    return redirect(request.referrer or url_for('dashboard'))


def _parse_optional_int(val_str):
    if not val_str:
        return None
    try:
        return int(val_str)
    except ValueError:
        return None


def _apply_budget_expense(user_id, category):
    db.session.flush()
    sync_budget_spent_cache(user_id, category)


def _apply_transaction_side_effects(user_id, account_id, category, txn_type, amount):
    if account_id:
        acc = Account.query.filter_by(id=account_id, user_id=user_id).first()
        if acc:
            delta = amount if txn_type == 'income' else -amount
            acc.balance = round(acc.balance + delta, 2)

    if txn_type == 'expense':
        _apply_budget_expense(user_id, category)


def _adjust_account_balance(user_id, account_id, delta):
    if not account_id:
        return
    acc = Account.query.filter_by(id=account_id, user_id=user_id).first()
    if acc:
        acc.balance = round(acc.balance + delta, 2)


def _revert_transaction_side_effects(user_id, txn):
    if txn.txn_type == 'transfer':
        _adjust_account_balance(user_id, txn.account_id, txn.amount)
        _adjust_account_balance(user_id, txn.to_account_id, -txn.amount)
        return
    delta = -txn.amount if txn.txn_type == 'income' else txn.amount
    _adjust_account_balance(user_id, txn.account_id, delta)


def _check_same_account_edit(user_id, account_id, old_delta, new_delta):
    acc = Account.query.filter_by(id=account_id, user_id=user_id).first()
    if not acc or acc.account_type == PAY_CREDIT_CARD:
        return None
    projected = round(acc.balance - old_delta + new_delta, 2)
    if projected < 0.0:
        return (
            f'Insufficient balance in {acc.name} for this update '
            f'(Available after change would be {format_money(projected)}). '
            f'Choose another account or adjust the amount.'
        )
    return None


def _check_old_account_detach(user_id, account_id, old_delta):
    if not account_id:
        return None
    old_acc = Account.query.filter_by(id=account_id, user_id=user_id).first()
    if not old_acc or old_acc.account_type == PAY_CREDIT_CARD:
        return None
    if round(old_acc.balance - old_delta, 2) < 0.0:
        return (
            f'Cannot change account on {old_acc.name} because funds from this income '
            f'have already been spent (Available: {format_money(old_acc.balance)}).'
        )
    return None


def _simulate_edit_account_balances(user_id, txn, new_account_id, new_type, new_amount):
    old_delta = txn.amount if txn.txn_type == 'income' else -txn.amount
    new_delta = new_amount if new_type == 'income' else -new_amount

    if txn.account_id and txn.account_id == new_account_id:
        return _check_same_account_edit(user_id, txn.account_id, old_delta, new_delta)

    detach_err = _check_old_account_detach(user_id, txn.account_id, old_delta)
    if detach_err:
        return detach_err

    if new_account_id and new_type == 'expense':
        new_acc = Account.query.filter_by(id=new_account_id, user_id=user_id).first()
        ok, err_msg = check_sufficient_balance(new_acc, new_amount)
        if not ok:
            return err_msg
    return None


def _parse_transaction_form():
    title = request.form.get('title', '').strip()
    category = request.form.get('category', '').strip()
    amount = parse_finite_float(request.form.get('amount', '').strip())
    txn_type = request.form.get('txn_type', 'expense').strip().lower()
    payment_mode = request.form.get('payment_mode', 'UPI').strip()
    account_id = _parse_optional_int(request.form.get('account_id', '').strip())
    date_val = request.form.get('date', datetime.now().strftime('%Y-%m-%d')).strip()
    notes = request.form.get('notes', '').strip()

    if txn_type not in REGULAR_TXN_TYPES:
        return None, 'Transaction type must be expense or income.'
    if amount is None or amount <= 0:
        return None, 'Amount must be a valid number greater than zero.'
    if not title or not category:
        return None, 'Description and category are required.'
    if not payment_mode:
        return None, 'Payment method is required.'
    if not validate_iso_date(date_val):
        return None, 'Please enter a valid transaction date (YYYY-MM-DD).'

    return {
        'title': title,
        'category': category,
        'amount': round(amount, 2),
        'txn_type': txn_type,
        'payment_mode': payment_mode,
        'account_id': account_id,
        'date': date_val,
        'notes': notes
    }, None


@app.route('/add-transaction', methods=['POST'])
@login_required
def add_transaction():
    parsed, err = _parse_transaction_form()
    if err or not parsed:
        flash(err or 'Unable to save transaction.', 'danger')
        return redirect(request.referrer or url_for('dashboard'))

    linked_acc = None
    if parsed['account_id']:
        linked_acc = Account.query.filter_by(id=parsed['account_id'], user_id=current_user.id).first()
        if not linked_acc:
            parsed['account_id'] = None
        elif parsed['txn_type'] == 'expense':
            ok, bal_err = check_sufficient_balance(linked_acc, parsed['amount'])
            if not ok:
                flash(bal_err, 'danger')
                return redirect(request.referrer or url_for('dashboard'))

    new_txn = Transaction(
        user_id=current_user.id,
        account_id=parsed['account_id'],
        title=parsed['title'],
        category=parsed['category'],
        amount=parsed['amount'],
        txn_type=parsed['txn_type'],
        payment_mode=parsed['payment_mode'],
        date=parsed['date'],
        status='Completed',
        notes=parsed['notes']
    )
    db.session.add(new_txn)
    _apply_transaction_side_effects(
        current_user.id,
        parsed['account_id'],
        parsed['category'],
        parsed['txn_type'],
        parsed['amount']
    )

    db.session.commit()
    label = 'Income' if parsed['txn_type'] == 'income' else 'Expense'
    flash(f'{label} "{parsed["title"]}" ({format_money(parsed["amount"])}) saved!', 'success')
    if parsed['txn_type'] == 'expense':
        _flash_budget_threshold_alerts(current_user.id, parsed['category'])
    return redirect(request.referrer or url_for('dashboard'))


@app.route('/edit-transaction/<int:txn_id>', methods=['POST'])
@login_required
def edit_transaction(txn_id):
    txn = Transaction.query.filter_by(id=txn_id, user_id=current_user.id).first()
    if not txn:
        flash('Transaction not found.', 'danger')
        return redirect(request.referrer or url_for('dashboard'))
    if txn.txn_type == 'transfer':
        flash('Account transfers cannot be edited as income or expense. Delete and re-create the transfer on Accounts.', 'warning')
        return redirect(request.referrer or url_for('accounts'))

    parsed, err = _parse_transaction_form()
    if err or not parsed:
        flash(err or 'Unable to update transaction.', 'danger')
        return redirect(request.referrer or url_for('dashboard'))

    if parsed['account_id']:
        acc = Account.query.filter_by(id=parsed['account_id'], user_id=current_user.id).first()
        if not acc:
            parsed['account_id'] = None

    sim_err = _simulate_edit_account_balances(
        current_user.id, txn, parsed['account_id'], parsed['txn_type'], parsed['amount']
    )
    if sim_err:
        flash(sim_err, 'danger')
        return redirect(request.referrer or url_for('dashboard'))

    old_category = txn.category
    _revert_transaction_side_effects(current_user.id, txn)

    txn.title = parsed['title']
    txn.category = parsed['category']
    txn.amount = parsed['amount']
    txn.txn_type = parsed['txn_type']
    txn.payment_mode = parsed['payment_mode']
    txn.account_id = parsed['account_id']
    txn.date = parsed['date']
    txn.notes = parsed['notes']

    _apply_transaction_side_effects(
        current_user.id,
        parsed['account_id'],
        parsed['category'],
        parsed['txn_type'],
        parsed['amount']
    )
    db.session.flush()
    sync_budget_spent_cache(current_user.id, old_category)
    sync_budget_spent_cache(current_user.id, parsed['category'])

    db.session.commit()
    flash(f'Transaction "{txn.title}" updated successfully.', 'success')
    if parsed['txn_type'] == 'expense':
        _flash_budget_threshold_alerts(current_user.id, parsed['category'])
    return redirect(request.referrer or url_for('dashboard'))


def _can_reverse_txn_on_delete(user_id, txn):
    if txn.txn_type == 'income' and txn.account_id:
        acc = Account.query.filter_by(id=txn.account_id, user_id=user_id).first()
        if acc and acc.account_type != PAY_CREDIT_CARD and round(acc.balance - txn.amount, 2) < 0.0:
            return (
                f'Cannot delete this income because funds from {acc.name} have already been spent '
                f'(Available: {format_money(acc.balance)}, Income: {format_money(txn.amount)}).'
            )
    if txn.txn_type == 'transfer' and txn.to_account_id:
        to_acc = Account.query.filter_by(id=txn.to_account_id, user_id=user_id).first()
        if to_acc and to_acc.account_type != PAY_CREDIT_CARD and round(to_acc.balance - txn.amount, 2) < 0.0:
            return (
                f'Cannot reverse this transfer because {to_acc.name} no longer has enough balance '
                f'(Available: {format_money(to_acc.balance)}, Transfer: {format_money(txn.amount)}).'
            )
    return None


@app.route('/delete-transaction/<int:txn_id>', methods=['POST'])
@login_required
def delete_transaction(txn_id):
    txn = Transaction.query.filter_by(id=txn_id, user_id=current_user.id).first()
    if not txn:
        return redirect(request.referrer or url_for('dashboard'))

    guard_err = _can_reverse_txn_on_delete(current_user.id, txn)
    if guard_err:
        flash(guard_err, 'danger')
        return redirect(request.referrer or url_for('dashboard'))

    linked_gts = GoalTransaction.query.filter_by(transaction_id=txn.id).all()
    for gt in linked_gts:
        goal = db.session.get(Goal, gt.goal_id)
        if goal and goal.user_id == current_user.id:
            goal.current_amount = round(max(0.0, goal.current_amount - gt.amount), 2)
            goal.status = goal.computed_status
        db.session.delete(gt)

    deleted_category = txn.category
    _revert_transaction_side_effects(current_user.id, txn)
    db.session.delete(txn)
    db.session.flush()
    sync_budget_spent_cache(current_user.id, deleted_category)
    db.session.commit()
    flash('Transaction deleted.', 'info')
    return redirect(request.referrer or url_for('dashboard'))


def _validate_reg_contact(fullname, email, phone, country):
    if not fullname:
        return 'Full name is required.', phone
    if not email:
        return 'Email address is required.', phone
    if not validate_email_format(email):
        return 'Please enter a valid email address format (e.g. name@company.com).', phone
    if not phone:
        return 'Phone number is required.', phone

    is_valid_phone, formatted_phone = validate_phone(phone, country)
    if not is_valid_phone:
        if country == 'India':
            return 'Please enter a valid 10-digit Indian phone number starting with 6, 7, 8, or 9.', phone
        return 'Please enter a valid international phone number (7 to 15 digits).', phone
    return None, (formatted_phone if formatted_phone is not None else phone)


def _validate_reg_credentials(address, role, business_name, password, confirm_password, email):
    if not address:
        return 'Residential / Business address is required.'
    if role not in PUBLIC_SIGNUP_ROLES:
        return 'Public registration is only available for Standard User and Shop Owner accounts.'
    if role == 'shop_owner' and not business_name:
        return 'Shop or business name is required for Shop Owner accounts.'
    if len(password) < 8:
        return 'Password must be at least 8 characters long.'
    if password != confirm_password:
        return 'Passwords do not match.'
    if User.query.filter_by(email=email).first():
        return 'An account with this email is already registered.'
    return None


def _parse_reg_age_and_income(age_str, income_str):
    age = None
    if age_str:
        try:
            age = int(age_str)
            if age < 18 or age > 110:
                return None, 0.0, 'Age must be between 18 and 110 years.'
        except ValueError:
            return None, 0.0, 'Please enter a valid numeric age.'

    total_income = 0.0
    if income_str:
        parsed_inc = parse_finite_float(income_str)
        if parsed_inc is None:
            return age, 0.0, 'Please enter a valid numeric total income amount.'
        if parsed_inc < 0:
            return age, 0.0, 'Total income cannot be negative.'
        total_income = round(parsed_inc, 2)
    return age, total_income, None


@app.route('/register', methods=['GET', 'POST'])
def register():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))

    if request.method == 'POST':
        fullname = request.form.get('fullname', '').strip()
        email = request.form.get('email', '').strip().lower()
        role = request.form.get('role', 'user').strip()
        business_name = request.form.get('business_name', '').strip()
        country = request.form.get('country', 'India').strip()
        currency = request.form.get('currency', 'INR').strip()
        age_str = request.form.get('age', '').strip()
        phone = request.form.get('phone', '').strip()
        address = request.form.get('address', '').strip()
        income_str = request.form.get('total_income', '0').strip()
        password = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')

        error, phone = _validate_reg_contact(fullname, email, phone, country)
        if not error:
            error = _validate_reg_credentials(address, role, business_name, password, confirm_password, email)

        age, total_income = None, 0.0
        if not error:
            age, total_income, error = _parse_reg_age_and_income(age_str, income_str)

        if currency not in CURRENCIES:
            currency = 'INR'

        if error:
            flash(error, 'danger')
            return render_template(
                'register.html',
                fullname=fullname,
                email=email,
                selected_role=role,
                business_name=business_name,
                country=country,
                currency=currency,
                age=age_str,
                phone=phone,
                address=address,
                total_income=income_str
            )

        new_user = User(
            fullname=fullname,
            email=email,
            password=generate_password_hash(password),
            role=role,
            business_name=business_name if business_name else None,
            country=country,
            currency=currency,
            theme='light',
            age=age,
            phone=phone,
            address=address,
            total_income=total_income
        )
        db.session.add(new_user)
        db.session.commit()

        flash('Your FinAxis account has been registered successfully! You may now sign in.', 'success')
        return redirect(url_for('login'))

    return render_template(
        'register.html',
        fullname='',
        email='',
        selected_role='user',
        business_name='',
        country='India',
        currency='INR',
        age='',
        phone='',
        address='',
        total_income=''
    )


def _authenticate_login(email, password, role, client_key):
    if is_login_rate_limited(client_key):
        return None, 'Too many failed sign-in attempts. For your security, please wait 60 seconds before trying again.'
    if not email or not validate_email_format(email):
        return None, 'Please enter a valid email address format (e.g. name@company.com).'
    if not password:
        return None, 'Password is required.'

    user = User.query.filter_by(email=email).first()
    if not user or not check_password_hash(user.password, password):
        record_failed_login(client_key)
        return None, 'Invalid email or password combination. Please try again.'

    if user.role != role:
        record_failed_login(client_key)
        role_labels = {'admin': 'Administrator', 'shop_owner': 'Shop Owner', 'user': 'Standard User'}
        selected_label = role_labels.get(role, role)
        return None, f'Account role mismatch: Your account is registered as "{user.role_title}", not "{selected_label}". Please select the correct login type.'

    return user, None


@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))

    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        role = request.form.get('role', 'user').strip()
        remember_me = 'remember_me' in request.form

        client_key = request.remote_addr or email
        user, error = _authenticate_login(email, password, role, client_key)
        if error or not user:
            flash(error or 'Unable to sign in.', 'danger')
            return render_template(TPL_LOGIN, email=email, selected_role=role)

        clear_failed_logins(client_key)
        login_user(user, remember=remember_me)
        next_page = request.args.get('next') or request.form.get('next')
        if is_safe_redirect_url(next_page):
            return redirect(next_page)
        return redirect(url_for('dashboard'))

    return render_template(TPL_LOGIN, email='', selected_role='user')


def send_email_optional(to_email, subject, body_text):
    host = os.environ.get('SMTP_HOST', '').strip()
    user = os.environ.get('SMTP_USER', '').strip()
    password = os.environ.get('SMTP_PASS', '').strip()
    if not host or not user or not password:
        return False

    try:
        port = int(os.environ.get('SMTP_PORT', '587').strip() or '587')
    except ValueError:
        port = 587
    from_addr = os.environ.get('SMTP_FROM', user).strip() or user

    try:
        msg = EmailMessage()
        msg['Subject'] = subject
        msg['From'] = from_addr
        msg['To'] = to_email
        msg.set_content(body_text)
        with smtplib.SMTP(host, port, timeout=5) as server:
            server.starttls()
            server.login(user, password)
            server.send_message(msg)
        return True
    except Exception:
        return False


@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))

    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        if not email or not validate_email_format(email):
            flash('Please enter a valid email address format.', 'danger')
            return render_template(TPL_FORGOT_PW, email=email, reset_url=None)

        user = User.query.filter_by(email=email).first()
        if user:
            token = reset_serializer.dumps(user.email, salt='fintech-password-reset')
            reset_url = url_for('reset_password', token=token, _external=True)
            email_sent = send_email_optional(
                user.email,
                'FinAxis Password Reset',
                f'Hello {user.fullname},\n\nReset your FinAxis password using this link (valid for 1 hour):\n{reset_url}\n'
            )
            if email_sent:
                flash('Password reset link has been sent to your email address.', 'success')
            else:
                flash(f'Password reset token generated. Verification link: {reset_url}', 'info')
            return render_template(TPL_FORGOT_PW, email=email, reset_url=reset_url)
        flash('If an account is associated with this email, a reset verification token has been issued.', 'info')
        return render_template(TPL_FORGOT_PW, email=email, reset_url=None)

    return render_template(TPL_FORGOT_PW, email='', reset_url=None)


@app.route('/reset-password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))

    try:
        email = reset_serializer.loads(token, salt='fintech-password-reset', max_age=3600)
    except (SignatureExpired, BadTimeSignature):
        flash('The password reset link has expired or is invalid. Please request a new one.', 'danger')
        return redirect(url_for('forgot_password'))

    user = User.query.filter_by(email=email).first()
    if not user:
        flash('Invalid password reset request.', 'danger')
        return redirect(url_for('forgot_password'))

    if request.method == 'POST':
        password = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')

        if len(password) < 8:
            flash('New password must be at least 8 characters long.', 'danger')
            return render_template(TPL_RESET_PW, token=token, email=email)

        if password != confirm_password:
            flash('Passwords do not match.', 'danger')
            return render_template(TPL_RESET_PW, token=token, email=email)

        user.password = generate_password_hash(password)
        db.session.commit()
        flash('Your password has been reset successfully. Please sign in with your new credentials.', 'success')
        return redirect(url_for('login'))

    return render_template(TPL_RESET_PW, token=token, email=email)


@app.route('/logout')
@login_required
def logout():
    logout_user()
    flash('You have been securely logged out of FinAxis.', 'success')
    return redirect(url_for('login'))


# ==========================================================================
# Milestone 4: Bulk CSV Import, Recurring Bills & Loans/EMI Tracker
# ==========================================================================

CSV_MAX_BYTES = 2 * 1024 * 1024
CSV_DATE_FORMATS = (
    '%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y', '%m/%d/%Y',
    '%Y/%m/%d', '%d %b %Y', '%d %B %Y', '%b %d, %Y', '%d-%b-%Y'
)
CSV_EXPENSE_CATEGORY_RULES = (
    (CAT_CAFE_COFFEE, ('coffee', 'cafe', 'starbucks', 'ccd', 'third wave', 'blue tokai', 'chai', 'tea', 'latte', 'espresso', 'bakery')),
    (CAT_SNACKS_STREET, ('snack', 'vada pav', 'samosa', 'ice cream', 'juice', 'pastry', 'chips', 'street food')),
    (CAT_FOOD_DINING, ('lunch', 'dinner', 'breakfast', 'restaurant', 'zomato', 'swiggy', 'mcdonald', 'domino', 'kfc', 'pizza', 'burger', 'biryani', 'meal', 'dining', 'ubereats', 'doordash', 'food')),
    ('Groceries', ('grocery', 'grocer', 'supermarket', 'mart', 'blinkit', 'zepto', 'instamart', 'bigbasket', 'whole foods', 'trader joe', 'costco', 'walmart', 'dmart')),
    (CAT_LOCAL_COMMUTE, ('auto', 'rickshaw', 'uber', 'ola', 'rapido', 'metro', 'bus', 'local train', 'cab', 'parking')),
    ('Shopping', ('shopping', 'amazon', 'flipkart', 'myntra', 'zara', 'h&m', 'ajio', 'nykaa', 'clothes', 'shoes', 'mall', 'store', 'purchase', 'product', 'ikea', 'apple store', 'target', 'shop', 'clothing', 'apparel', 'electronics')),
    ('Housing & Rent', ('rent', 'lease', 'landlord', 'apartment', 'mortgage', 'society', 'maintenance')),
    ('Utilities', ('electric', 'electricity', 'water', 'gas', 'broadband', 'fiber', 'internet', 'jio', 'airtel', 'verizon', 'comcast', 'mobile', 'recharge', 'utility', 'power', 'phone bill')),
    ('Transportation', ('lyft', 'fuel', 'petrol', 'diesel', 'shell', 'toll', 'rail', 'train', 'flight', 'airline', 'transit')),
    ('Healthcare', ('pharmacy', 'hospital', 'clinic', 'doctor', 'apollo', 'medplus', 'cvs', 'walgreens', 'health', 'dental', 'diagnostic', 'medical', 'insurance')),
    ('Entertainment', ('netflix', 'spotify', 'prime', 'hotstar', 'disney', 'cinema', 'movie', 'theatre', 'steam', 'playstation', 'xbox', 'youtube', 'concert', 'gaming')),
    (CAT_SAVINGS_GOALS, ('sip', 'mutual fund', 'zerodha', 'groww', 'vanguard', 'fidelity', 'ppf', 'nps', 'savings', 'rd ', 'fd ', 'deposit')),
)
CSV_INCOME_CATEGORY_RULES = (
    ('Salary', ('salary', 'payroll', 'wages', 'paycheck', 'stipend')),
    (CAT_FREELANCE, ('freelance', 'consulting', 'invoice', 'retainer', 'client', 'upwork', 'fiverr')),
    ('Investments / Dividends', ('dividend', 'interest', 'coupon', 'redemption', 'maturity', 'yield')),
    ('Business Sales', ('pos', 'settlement', 'stripe', 'razorpay', 'square', 'sales', 'merchant', 'storefront')),
    ('Gift / Bonus', ('bonus', 'cashback', 'refund', 'reward', 'gift')),
)


def _normalize_import_title(title):
    return re.sub(r'\s+', ' ', (title or '').strip().lower())


def _parse_flexible_date(raw):
    text_val = (raw or '').strip()
    if not text_val:
        return None
    if re.match(r'^\d{4}-\d{2}-\d{2}', text_val):
        cand = text_val[:10]
        return cand if validate_iso_date(cand) else None
    for fmt in CSV_DATE_FORMATS:
        try:
            return datetime.strptime(text_val, fmt).strftime('%Y-%m-%d')
        except ValueError:
            continue
    return None


def _parse_csv_amount(raw):
    text_val = (raw or '').strip()
    if not text_val:
        return None
    neg = False
    if text_val.startswith('(') and text_val.endswith(')'):
        neg = True
        text_val = text_val[1:-1].strip()
    cleaned = re.sub(r'[^\d.\-+]', '', text_val)
    if not cleaned:
        return None
    val = parse_finite_float(cleaned)
    if val is None:
        return None
    return -abs(val) if neg else val


def _find_csv_col(norm_headers, aliases):
    for alias in aliases:
        for orig, norm in norm_headers:
            if norm == alias:
                return orig
    for alias in aliases:
        for orig, norm in norm_headers:
            if alias in norm:
                return orig
    return None


def _detect_csv_columns(fieldnames):
    norm_headers = [(h, re.sub(RE_NON_ALNUM, ' ', (h or '').strip().lower()).strip()) for h in (fieldnames or [])]
    return {
        'date': _find_csv_col(norm_headers, ('date', 'txn date', 'transaction date', 'value date', 'posting date')),
        'title': _find_csv_col(norm_headers, ('description', 'title', 'narration', 'particulars', 'merchant', 'details', 'memo', 'remarks')),
        'amount': _find_csv_col(norm_headers, ('amount', 'amt', 'value', 'transaction amount', 'inr', 'usd')),
        'debit': _find_csv_col(norm_headers, ('debit', 'withdrawal', 'dr', 'outflow', 'paid', 'debit amount')),
        'credit': _find_csv_col(norm_headers, ('credit', 'deposit', 'cr', 'inflow', 'received', 'credit amount')),
        'type': _find_csv_col(norm_headers, ('type', 'txn type', 'dr cr', 'cr dr', 'direction')),
        'category': _find_csv_col(norm_headers, ('category', 'tag', 'group')),
        'mode': _find_csv_col(norm_headers, ('payment mode', 'payment_mode', 'mode', 'method', 'channel')),
    }


def _match_user_category(low_title, user_categories):
    for cat in user_categories:
        tokens = [w for w in re.split(RE_NON_ALNUM, cat.lower()) if len(w) >= 4]
        if any(tok in low_title for tok in tokens):
            return cat
    return None


def _auto_categorize_row(title, txn_type, user_categories):
    low = (title or '').strip().lower()
    if txn_type == 'income':
        for cat, keywords in CSV_INCOME_CATEGORY_RULES:
            if any(k in low for k in keywords):
                return cat
        return 'Other'

    matched_user = _match_user_category(low, user_categories)
    if matched_user:
        return matched_user
    for cat, keywords in CSV_EXPENSE_CATEGORY_RULES:
        if any(k in low for k in keywords):
            return cat
    if any(k in low for k in NEEDS_KEYWORDS):
        return 'Utilities'
    return 'Other'


def _infer_csv_amount_and_type(row, col_map):
    debit_val = _parse_csv_amount(row.get(col_map['debit'], '')) if col_map['debit'] else None
    credit_val = _parse_csv_amount(row.get(col_map['credit'], '')) if col_map['credit'] else None
    if credit_val and abs(credit_val) > 0:
        return round(abs(credit_val), 2), 'income'
    if debit_val and abs(debit_val) > 0:
        return round(abs(debit_val), 2), 'expense'

    raw_amt = _parse_csv_amount(row.get(col_map['amount'], '')) if col_map['amount'] else None
    if raw_amt is None or raw_amt == 0:
        return None, None

    raw_type = (row.get(col_map['type'], '') if col_map['type'] else '').strip().lower()
    if raw_type in ('income', 'credit', 'cr', 'deposit', 'inflow'):
        return round(abs(raw_amt), 2), 'income'
    if raw_type in ('expense', 'debit', 'dr', 'withdrawal', 'outflow'):
        return round(abs(raw_amt), 2), 'expense'
    return round(abs(raw_amt), 2), ('expense' if raw_amt < 0 else 'income')


def _parse_single_csv_row(raw_row, col_map, existing_keys, user_categories, next_idx):
    iso_date = _parse_flexible_date(raw_row.get(col_map['date'], ''))
    amt, txn_type = _infer_csv_amount_and_type(raw_row, col_map)
    title = (raw_row.get(col_map['title'], '') if col_map['title'] else '').strip() or 'Imported Bank Entry'
    if not iso_date or amt is None or amt <= 0 or txn_type not in REGULAR_TXN_TYPES:
        return None

    raw_cat = (raw_row.get(col_map['category'], '') if col_map['category'] else '').strip()
    category = raw_cat if raw_cat else _auto_categorize_row(title, txn_type, user_categories)
    raw_mode = (raw_row.get(col_map['mode'], '') if col_map['mode'] else '').strip()
    payment_mode = raw_mode[:50] if raw_mode else PAY_BANK_TRANSFER
    dup_key = (iso_date, amt, _normalize_import_title(title))
    return {
        'row_idx': next_idx,
        'date': iso_date,
        'title': title[:150],
        'category': category[:80],
        'amount': amt,
        'txn_type': txn_type,
        'payment_mode': payment_mode,
        'is_duplicate': dup_key in existing_keys,
        'auto_categorized': not bool(raw_cat),
    }


def _parse_csv_statement_text(text_content, user):
    reader = csv.DictReader(io.StringIO(text_content.lstrip('\ufeff')))
    if not reader.fieldnames:
        return None, 'The uploaded CSV file is empty or missing column headers.'

    col_map = _detect_csv_columns(reader.fieldnames)
    if not col_map['date'] or not (col_map['amount'] or col_map['debit'] or col_map['credit']):
        return None, 'Could not find Date and Amount (or Debit/Credit) columns in the CSV header.'

    existing_keys = {
        (t.date, round(float(t.amount or 0.0), 2), _normalize_import_title(t.title))
        for t in Transaction.query.filter_by(user_id=user.id).all()
    }
    user_categories = _build_expense_category_options(user)

    rows = []
    skipped_invalid = 0
    for idx, raw_row in enumerate(reader):
        if idx >= 500:
            break
        parsed_row = _parse_single_csv_row(raw_row, col_map, existing_keys, user_categories, len(rows))
        if parsed_row is None:
            skipped_invalid += 1
        else:
            rows.append(parsed_row)

    if not rows:
        return None, 'No valid transaction rows could be parsed from this CSV file.'

    dup_count = sum(1 for r in rows if r['is_duplicate'])
    return {
        'rows': rows,
        'total_parsed': len(rows),
        'ready_count': len(rows) - dup_count,
        'duplicate_count': dup_count,
        'skipped_invalid': skipped_invalid,
        'detected_columns': {k: v for k, v in col_map.items() if v},
    }, None


def _validate_commit_rows(raw_rows, selected_indices):
    selected_set = set(selected_indices)
    valid_rows = []
    for item in raw_rows:
        if str(item.get('row_idx', '')) not in selected_set:
            continue
        iso_date = (item.get('date') or '').strip()
        title = (item.get('title') or '').strip()[:150]
        category = (item.get('category') or '').strip()[:80]
        txn_type = (item.get('txn_type') or '').strip().lower()
        amt = parse_finite_float(item.get('amount'))
        mode = (item.get('payment_mode') or PAY_BANK_TRANSFER).strip()[:50] or PAY_BANK_TRANSFER
        if not validate_iso_date(iso_date) or not title or not category:
            continue
        if txn_type not in REGULAR_TXN_TYPES or amt is None or amt <= 0:
            continue
        valid_rows.append({
            'date': iso_date,
            'title': title,
            'category': category,
            'txn_type': txn_type,
            'amount': round(amt, 2),
            'payment_mode': mode,
        })
    return valid_rows


@app.route('/import')
@login_required
def import_csv_page():
    accounts_list = Account.query.filter_by(user_id=current_user.id).all()
    return render_template(
        'import_csv.html',
        active_page='import',
        page_title='Import Bank / UPI CSV',
        accounts=accounts_list,
        preview=None,
        selected_account_id=None
    )


@app.route('/import/preview', methods=['POST'])
@login_required
def import_csv_preview():
    accounts_list = Account.query.filter_by(user_id=current_user.id).all()
    selected_account_id = _parse_optional_int(request.form.get('account_id', '').strip())
    uploaded = request.files.get('csv_file')

    if not uploaded or not uploaded.filename:
        flash('Please choose a CSV statement file to preview.', 'danger')
        return redirect(url_for('import_csv_page'))

    raw_bytes = uploaded.read(CSV_MAX_BYTES + 1)
    if len(raw_bytes) > CSV_MAX_BYTES:
        flash('CSV file exceeds the 2 MB limit. Please upload a smaller statement.', 'danger')
        return redirect(url_for('import_csv_page'))

    try:
        text_content = raw_bytes.decode('utf-8-sig')
    except UnicodeDecodeError:
        text_content = raw_bytes.decode('latin-1', errors='replace')

    preview, err = _parse_csv_statement_text(text_content, current_user)
    if err or not preview:
        flash(err or 'Unable to read the CSV statement.', 'danger')
        return redirect(url_for('import_csv_page'))

    return render_template(
        'import_csv.html',
        active_page='import',
        page_title='Import Bank / UPI CSV',
        accounts=accounts_list,
        preview=preview,
        selected_account_id=selected_account_id,
        rows_json=json.dumps(preview['rows'])
    )


def _persist_imported_rows(user_id, account_id, linked_acc, valid_rows, net_delta):
    affected_expense_cats = set()
    income_count = 0
    expense_count = 0
    for r in valid_rows:
        db.session.add(Transaction(
            user_id=user_id,
            account_id=account_id,
            title=r['title'],
            category=r['category'],
            amount=r['amount'],
            txn_type=r['txn_type'],
            payment_mode=r['payment_mode'],
            date=r['date'],
            status='Completed',
            notes='Imported via CSV Statement'
        ))
        if r['txn_type'] == 'income':
            income_count += 1
        else:
            expense_count += 1
            affected_expense_cats.add(r['category'])

    if linked_acc:
        linked_acc.balance = round(linked_acc.balance + net_delta, 2)

    db.session.flush()
    for cat in affected_expense_cats:
        sync_budget_spent_cache(user_id, cat)
    db.session.commit()
    for cat in affected_expense_cats:
        _flash_budget_threshold_alerts(user_id, cat)
    return income_count, expense_count


@app.route('/import/commit', methods=['POST'])
@login_required
def import_csv_commit():
    raw_json = request.form.get('rows_json', '[]')
    selected_indices = request.form.getlist('selected_rows')
    account_id = _parse_optional_int(request.form.get('account_id', '').strip())

    try:
        raw_rows = json.loads(raw_json)
        raw_rows = raw_rows if isinstance(raw_rows, list) else []
    except ValueError:
        raw_rows = []

    valid_rows = _validate_commit_rows(raw_rows, selected_indices)
    if not valid_rows:
        flash('No valid transactions were selected for import.', 'warning')
        return redirect(url_for('import_csv_page'))

    linked_acc = Account.query.filter_by(id=account_id, user_id=current_user.id).first() if account_id else None
    account_id = linked_acc.id if linked_acc else None

    net_delta = round(sum(r['amount'] if r['txn_type'] == 'income' else -r['amount'] for r in valid_rows), 2)
    if linked_acc and net_delta < 0:
        ok, err_msg = check_sufficient_balance(linked_acc, abs(net_delta))
        if not ok:
            flash(err_msg, 'danger')
            return redirect(url_for('import_csv_page'))

    income_count, expense_count = _persist_imported_rows(
        current_user.id, account_id, linked_acc, valid_rows, net_delta
    )
    flash(f'Imported {len(valid_rows)} transactions ({income_count} income, {expense_count} expenses) successfully!', 'success')
    return redirect(url_for('dashboard'))


def _add_months_to_date(base_date, months_to_add, target_day):
    total_months = (base_date.year * 12 + (base_date.month - 1)) + months_to_add
    year = total_months // 12
    month = (total_months % 12) + 1
    max_day = calendar.monthrange(year, month)[1]
    day = max(1, min(int(target_day), max_day))
    return datetime(year, month, day).date()


def _compute_initial_due_date(due_day, provided_date=''):
    if provided_date and validate_iso_date(provided_date):
        return provided_date
    today = datetime.now().date()
    day = max(1, min(int(due_day), 28))
    candidate = datetime(today.year, today.month, day).date()
    if candidate < today:
        candidate = _add_months_to_date(today, 1, day)
    return candidate.strftime('%Y-%m-%d')


def _advance_due_date(current_due_str, due_day, frequency):
    months_step = {'Monthly': 1, 'Quarterly': 3, 'Yearly': 12}.get(frequency, 1)
    try:
        base_dt = datetime.strptime(current_due_str, '%Y-%m-%d').date()
    except ValueError:
        base_dt = datetime.now().date()
    next_dt = _add_months_to_date(base_dt, months_step, due_day)
    return next_dt.strftime('%Y-%m-%d')


def _build_bills_calendar(bills_list, today_dt):
    year, month = today_dt.year, today_dt.month
    first_weekday, days_in_month = calendar.monthrange(year, month)
    cur_ym = f'{year:04d}-{month:02d}'

    bills_by_day = {}
    for b in bills_list:
        if not b.is_active:
            continue
        if b.next_due_date and b.next_due_date.startswith(cur_ym):
            day_num = int(b.next_due_date[8:10])
        elif b.frequency == 'Monthly':
            day_num = max(1, min(b.due_day, days_in_month))
        else:
            continue
        bills_by_day.setdefault(day_num, []).append(b)

    cells = [{'day': None, 'is_today': False, 'bills': []} for _ in range(first_weekday)]
    for day_num in range(1, days_in_month + 1):
        cells.append({
            'day': day_num,
            'is_today': day_num == today_dt.day,
            'bills': bills_by_day.get(day_num, [])
        })
    return cells


def _parse_bill_form_inputs(user_id):
    title = request.form.get('title', '').strip()
    category = request.form.get('category', '').strip() or 'Utilities'
    amount = parse_finite_float(request.form.get('amount', '').strip())
    payment_mode = request.form.get('payment_mode', 'UPI').strip() or 'UPI'
    account_id = _parse_optional_int(request.form.get('account_id', '').strip())
    frequency = request.form.get('frequency', 'Monthly').strip() or 'Monthly'
    next_due_raw = request.form.get('next_due_date', '').strip()
    notes = request.form.get('notes', '').strip()

    try:
        due_day = int(request.form.get('due_day', '1').strip() or '1')
    except ValueError:
        return None, 'Due day must be a whole number between 1 and 28.'

    if not title:
        return None, 'Bill title is required.'
    if amount is None or amount <= 0:
        return None, 'Bill amount must be a valid positive number.'
    if not (1 <= due_day <= 28):
        return None, 'Due day must be between 1 and 28.'
    if frequency not in VALID_BILL_FREQUENCIES:
        return None, 'Frequency must be Monthly, Quarterly, or Yearly.'
    if account_id:
        acc = Account.query.filter_by(id=account_id, user_id=user_id).first()
        if not acc:
            account_id = None

    return {
        'title': title[:150],
        'category': category[:80],
        'amount': round(amount, 2),
        'payment_mode': payment_mode[:50],
        'account_id': account_id,
        'due_day': due_day,
        'frequency': frequency,
        'next_due_date': _compute_initial_due_date(due_day, next_due_raw),
        'notes': notes[:250],
    }, None


@app.route('/bills')
@login_required
def bills():
    today_dt = datetime.now().date()
    today_str = today_dt.strftime('%Y-%m-%d')
    soon_7_str = (today_dt + timedelta(days=7)).strftime('%Y-%m-%d')
    cur_month_key = today_dt.strftime('%Y-%m')

    bills_list = RecurringBill.query.filter_by(user_id=current_user.id).order_by(
        RecurringBill.is_active.desc(), RecurringBill.next_due_date.asc(), RecurringBill.id.desc()
    ).all()
    accounts_list = Account.query.filter_by(user_id=current_user.id).all()

    active_bills = [b for b in bills_list if b.is_active]
    monthly_fixed_total = round(sum(b.monthly_equivalent for b in active_bills), 2)
    annual_fixed_total = round(sum(b.annual_equivalent for b in active_bills), 2)

    due_soon_bills = [b for b in active_bills if b.next_due_date and b.next_due_date <= soon_7_str]
    due_soon_total = round(sum(b.amount for b in due_soon_bills), 2)

    paid_this_month_bills = [
        b for b in bills_list
        if b.last_paid_date and b.last_paid_date.startswith(cur_month_key)
    ]
    paid_this_month_total = round(sum(b.amount for b in paid_this_month_bills), 2)

    calendar_cells = _build_bills_calendar(bills_list, today_dt)
    return render_template(
        'bills.html',
        active_page='bills',
        page_title=LBL_RECURRING_BILLS,
        bills=bills_list,
        accounts=accounts_list,
        today_str=today_str,
        soon_7_str=soon_7_str,
        cur_month_label=today_dt.strftime('%B %Y'),
        monthly_fixed_total=monthly_fixed_total,
        annual_fixed_total=annual_fixed_total,
        due_soon_count=len(due_soon_bills),
        due_soon_total=due_soon_total,
        paid_this_month_count=len(paid_this_month_bills),
        paid_this_month_total=paid_this_month_total,
        upcoming_bills=active_bills[:8],
        calendar_cells=calendar_cells
    )


@app.route('/add-bill', methods=['POST'])
@login_required
def add_bill():
    parsed, err = _parse_bill_form_inputs(current_user.id)
    if err or not parsed:
        flash(err or 'Unable to add recurring bill.', 'danger')
        return redirect(request.referrer or url_for('bills'))

    new_bill = RecurringBill(
        user_id=current_user.id,
        title=parsed['title'],
        category=parsed['category'],
        amount=parsed['amount'],
        payment_mode=parsed['payment_mode'],
        account_id=parsed['account_id'],
        due_day=parsed['due_day'],
        frequency=parsed['frequency'],
        next_due_date=parsed['next_due_date'],
        is_active=True,
        notes=parsed['notes']
    )
    db.session.add(new_bill)
    db.session.commit()
    flash(f'Recurring bill "{new_bill.title}" ({new_bill.frequency}) added — next due {new_bill.next_due_date}.', 'success')
    return redirect(url_for('bills'))


@app.route('/bills/<int:bill_id>/pay', methods=['POST'])
@login_required
def pay_recurring_bill(bill_id):
    bill = RecurringBill.query.filter_by(id=bill_id, user_id=current_user.id).first()
    if not bill:
        flash('Recurring bill not found.', 'danger')
        return redirect(url_for('bills'))

    linked_acc = None
    if bill.account_id:
        linked_acc = Account.query.filter_by(id=bill.account_id, user_id=current_user.id).first()
        if linked_acc:
            ok, err_msg = check_sufficient_balance(linked_acc, bill.amount)
            if not ok:
                flash(err_msg, 'danger')
                return redirect(url_for('bills'))

    today_str = datetime.now().strftime('%Y-%m-%d')
    txn = Transaction(
        user_id=current_user.id,
        account_id=linked_acc.id if linked_acc else None,
        title=bill.title,
        category=bill.category,
        amount=round(bill.amount, 2),
        txn_type='expense',
        payment_mode=bill.payment_mode or 'UPI',
        date=today_str,
        status='Completed',
        notes=f'Scheduled {bill.frequency} bill payment'
    )
    db.session.add(txn)
    _apply_transaction_side_effects(
        current_user.id,
        linked_acc.id if linked_acc else None,
        bill.category,
        'expense',
        round(bill.amount, 2)
    )

    bill.last_paid_date = today_str
    bill.next_due_date = _advance_due_date(bill.next_due_date, bill.due_day, bill.frequency)
    db.session.commit()
    _flash_budget_threshold_alerts(current_user.id, bill.category)
    flash(f'Marked "{bill.title}" as paid ({format_money(bill.amount)}). Next due date: {bill.next_due_date}.', 'success')
    return redirect(url_for('bills'))


@app.route('/bills/<int:bill_id>/toggle', methods=['POST'])
@login_required
def toggle_recurring_bill(bill_id):
    bill = RecurringBill.query.filter_by(id=bill_id, user_id=current_user.id).first()
    if not bill:
        flash('Recurring bill not found.', 'danger')
        return redirect(url_for('bills'))

    bill.is_active = not bool(bill.is_active)
    db.session.commit()
    state_label = 'resumed' if bill.is_active else 'paused'
    flash(f'Bill "{bill.title}" {state_label}.', 'info')
    return redirect(url_for('bills'))


@app.route('/delete-bill/<int:bill_id>', methods=['POST'])
@login_required
def delete_recurring_bill(bill_id):
    bill = RecurringBill.query.filter_by(id=bill_id, user_id=current_user.id).first()
    if bill:
        title = bill.title
        db.session.delete(bill)
        db.session.commit()
        flash(f'Recurring bill "{title}" removed.', 'info')
    return redirect(url_for('bills'))


def _effective_loan_emi(loan):
    if loan.emi_amount and loan.emi_amount > 0:
        return round(float(loan.emi_amount), 2)
    return loan.calculated_emi


def _sort_debt_items(items, strategy):
    if strategy == 'snowball':
        return sorted(items, key=lambda x: (x['balance'], -x['rate']))
    if strategy == 'avalanche':
        return sorted(items, key=lambda x: (-x['rate'], x['balance']))
    return items


def _allocate_extra_debt_pool(items, strategy, freed_pool):
    if strategy == 'baseline' or freed_pool <= 0.01:
        return
    for it in _sort_debt_items(items, strategy):
        if it['balance'] <= 0.01 or freed_pool <= 0.01:
            continue
        extra_applied = min(it['balance'], freed_pool)
        it['balance'] = max(0.0, it['balance'] - extra_applied)
        freed_pool -= extra_applied


def _apply_one_debt_month(items, strategy, extra_monthly):
    month_interest = 0.0
    freed_pool = max(0.0, float(extra_monthly or 0.0))
    rollover = (strategy != 'baseline')

    for it in items:
        if it['balance'] <= 0.01:
            if rollover:
                freed_pool += it['emi']
            continue
        interest = it['balance'] * (it['rate'] / 1200.0)
        month_interest += interest
        due_total = it['balance'] + interest
        pay = min(due_total, it['emi'])
        it['balance'] = max(0.0, it['balance'] - max(0.0, pay - interest))
        if rollover and it['emi'] > due_total:
            freed_pool += (it['emi'] - due_total)

    _allocate_extra_debt_pool(items, strategy, freed_pool)
    return month_interest


def _simulate_debt_strategy(active_loans, strategy='baseline', extra_monthly=0.0):
    if not active_loans:
        return {'months': 0, 'total_interest': 0.0, 'series': []}

    items = [
        {
            'balance': max(0.0, float(ln.remaining_balance or 0.0)),
            'rate': max(0.0, float(ln.interest_rate or 0.0)),
            'emi': max(1.0, _effective_loan_emi(ln)),
        }
        for ln in active_loans
        if (ln.remaining_balance or 0.0) > 0.01
    ]
    if not items:
        return {'months': 0, 'total_interest': 0.0, 'series': []}

    series = [round(sum(x['balance'] for x in items), 2)]
    total_interest = 0.0
    months = 0
    max_months = 360

    while months < max_months and any(x['balance'] > 0.01 for x in items):
        total_interest += _apply_one_debt_month(items, strategy, extra_monthly)
        months += 1
        series.append(round(sum(x['balance'] for x in items), 2))

    return {
        'months': months,
        'total_interest': round(total_interest, 2),
        'series': series,
    }


def _build_debt_payoff_comparison(active_loans, extra_monthly):
    if not active_loans:
        return {
            'has_data': False,
            'extra_monthly': 0.0,
            'baseline': {'months': 0, 'total_interest': 0.0},
            'snowball': {'months': 0, 'total_interest': 0.0, 'months_saved': 0, 'interest_saved': 0.0},
            'avalanche': {'months': 0, 'total_interest': 0.0, 'months_saved': 0, 'interest_saved': 0.0},
            'chart_labels': [],
            'snowball_series': [],
            'avalanche_series': [],
            'baseline_series': [],
        }

    base = _simulate_debt_strategy(active_loans, 'baseline', 0.0)
    snow = _simulate_debt_strategy(active_loans, 'snowball', extra_monthly)
    aval = _simulate_debt_strategy(active_loans, 'avalanche', extra_monthly)

    max_len = max(len(base['series']), len(snow['series']), len(aval['series']))
    step = max(1, (max_len - 1) // 24)
    sample_idx = list(range(0, max_len, step))
    if sample_idx[-1] != max_len - 1:
        sample_idx.append(max_len - 1)

    def _pick(ser, idx):
        return ser[idx] if idx < len(ser) else 0.0

    return {
        'has_data': True,
        'extra_monthly': round(extra_monthly, 2),
        'baseline': {'months': base['months'], 'total_interest': base['total_interest']},
        'snowball': {
            'months': snow['months'],
            'total_interest': snow['total_interest'],
            'months_saved': max(0, base['months'] - snow['months']),
            'interest_saved': round(max(0.0, base['total_interest'] - snow['total_interest']), 2),
        },
        'avalanche': {
            'months': aval['months'],
            'total_interest': aval['total_interest'],
            'months_saved': max(0, base['months'] - aval['months']),
            'interest_saved': round(max(0.0, base['total_interest'] - aval['total_interest']), 2),
        },
        'chart_labels': [f'Mo {i}' for i in sample_idx],
        'baseline_series': [_pick(base['series'], i) for i in sample_idx],
        'snowball_series': [_pick(snow['series'], i) for i in sample_idx],
        'avalanche_series': [_pick(aval['series'], i) for i in sample_idx],
    }


def _validate_loan_numbers(principal, remaining, rate, emi_val, tenure, due_day):
    if principal is None or principal <= 0:
        return 'Principal amount must be greater than zero.'
    if remaining is None or remaining < 0:
        return 'Remaining balance must be zero or positive.'
    if rate is None or not (0.0 <= rate <= 100.0):
        return 'Interest rate must be between 0% and 100%.'
    if not (1 <= tenure <= 480) or not (1 <= due_day <= 28):
        return 'Tenure must be 1–480 months and due day 1–28.'
    if emi_val is None or emi_val < 0:
        return 'EMI amount must be zero or positive.'
    return None


def _parse_loan_form_inputs(user_id):
    loan_name = request.form.get('loan_name', '').strip()
    loan_type = request.form.get('loan_type', 'Personal').strip() or 'Personal'
    principal = parse_finite_float(request.form.get('principal_amount', '').strip())
    rem_raw = request.form.get('remaining_balance', '').strip()
    remaining = parse_finite_float(rem_raw) if rem_raw else principal
    rate = parse_finite_float(request.form.get('interest_rate', '0').strip(), default=0.0)
    emi_raw = request.form.get('emi_amount', '').strip()
    emi_val = parse_finite_float(emi_raw, default=0.0) if emi_raw else 0.0
    start_date = request.form.get('start_date', datetime.now().strftime('%Y-%m-%d')).strip()
    account_id = _parse_optional_int(request.form.get('account_id', '').strip())
    notes = request.form.get('notes', '').strip()

    try:
        tenure = int(request.form.get('tenure_months', '12').strip() or '12')
        due_day = int(request.form.get('due_day', '5').strip() or '5')
    except ValueError:
        return None, 'Tenure and EMI due day must be whole numbers.'

    if not loan_name:
        return None, 'Loan name is required.'
    if loan_type not in VALID_LOAN_TYPES:
        return None, 'Please choose a valid loan type.'
    num_err = _validate_loan_numbers(principal, remaining, rate, emi_val, tenure, due_day)
    if num_err:
        return None, num_err
    if not validate_iso_date(start_date):
        return None, 'Please enter a valid start date (YYYY-MM-DD).'

    if account_id and not Account.query.filter_by(id=account_id, user_id=user_id).first():
        account_id = None

    return {
        'loan_name': loan_name[:150],
        'loan_type': loan_type,
        'principal_amount': round(principal, 2),
        'remaining_balance': round(min(remaining, principal), 2),
        'interest_rate': round(rate, 2),
        'tenure_months': tenure,
        'emi_amount': round(emi_val, 2),
        'start_date': start_date,
        'due_day': due_day,
        'account_id': account_id,
        'notes': notes[:250],
    }, None


@app.route('/loans')
@login_required
def loans():
    loans_list = Loan.query.filter_by(user_id=current_user.id).order_by(
        Loan.remaining_balance.desc(), Loan.id.desc()
    ).all()
    accounts_list = Account.query.filter_by(user_id=current_user.id).all()
    active_loans = [ln for ln in loans_list if (ln.remaining_balance or 0.0) > 0.01]

    total_outstanding = round(sum(ln.remaining_balance for ln in active_loans), 2)
    total_monthly_emi = round(sum(_effective_loan_emi(ln) for ln in active_loans), 2)
    weighted_rate = (
        round(sum(ln.remaining_balance * ln.interest_rate for ln in active_loans) / total_outstanding, 2)
        if total_outstanding > 0 else 0.0
    )

    extra_param = parse_finite_float(request.args.get('extra', '').strip())
    if extra_param is not None and extra_param >= 0:
        sim_extra = round(extra_param, 2)
    else:
        sim_extra = round(max(total_monthly_emi * 0.15, 100.0), 2) if total_monthly_emi > 0 else 0.0

    payoff_sim = _build_debt_payoff_comparison(active_loans, sim_extra)
    base_months = payoff_sim['baseline']['months']
    if active_loans and base_months > 0:
        debt_free_dt = _add_months_to_date(datetime.now().date(), base_months, 1)
        debt_free_label = debt_free_dt.strftime(FMT_MONTH_LABEL)
    elif loans_list:
        debt_free_label = 'Debt Free!'
    else:
        debt_free_label = 'No Active Loans'

    js_loans_payload = [
        {
            'name': ln.loan_name,
            'balance': round(float(ln.remaining_balance or 0.0), 2),
            'rate': round(float(ln.interest_rate or 0.0), 2),
            'emi': _effective_loan_emi(ln),
        }
        for ln in active_loans
    ]

    return render_template(
        'loans.html',
        active_page='loans',
        page_title='Loans & EMI Tracker',
        loans=loans_list,
        active_loans_count=len(active_loans),
        accounts=accounts_list,
        today_str=datetime.now().strftime('%Y-%m-%d'),
        total_outstanding=total_outstanding,
        total_monthly_emi=total_monthly_emi,
        weighted_rate=weighted_rate,
        debt_free_label=debt_free_label,
        base_months=base_months,
        payoff_sim=payoff_sim,
        js_loans_payload=js_loans_payload,
        loan_types=VALID_LOAN_TYPES
    )


@app.route('/add-loan', methods=['POST'])
@login_required
def add_loan():
    parsed, err = _parse_loan_form_inputs(current_user.id)
    if err or not parsed:
        flash(err or 'Unable to add loan.', 'danger')
        return redirect(url_for('loans'))

    loan = Loan(
        user_id=current_user.id,
        loan_name=parsed['loan_name'],
        loan_type=parsed['loan_type'],
        principal_amount=parsed['principal_amount'],
        remaining_balance=parsed['remaining_balance'],
        interest_rate=parsed['interest_rate'],
        tenure_months=parsed['tenure_months'],
        emi_amount=parsed['emi_amount'],
        start_date=parsed['start_date'],
        due_day=parsed['due_day'],
        account_id=parsed['account_id'],
        notes=parsed['notes']
    )
    if loan.emi_amount <= 0:
        loan.emi_amount = loan.calculated_emi
    db.session.add(loan)
    db.session.commit()
    flash(f'Loan "{loan.loan_name}" added (Monthly EMI: {format_money(loan.emi_amount)}).', 'success')
    return redirect(url_for('loans'))


@app.route('/loans/<int:loan_id>/pay-emi', methods=['POST'])
@login_required
def pay_loan_emi(loan_id):
    loan = Loan.query.filter_by(id=loan_id, user_id=current_user.id).first()
    if not loan:
        flash('Loan not found.', 'danger')
        return redirect(url_for('loans'))
    if (loan.remaining_balance or 0.0) <= 0.0:
        flash(f'"{loan.loan_name}" is already fully paid off!', 'info')
        return redirect(url_for('loans'))

    default_emi = _effective_loan_emi(loan)
    emi_raw = request.form.get('emi_payment', '').strip()
    extra_raw = request.form.get('extra_prepayment', '0').strip()
    emi_payment = parse_finite_float(emi_raw, default=default_emi) if emi_raw else default_emi
    extra_prepay = parse_finite_float(extra_raw, default=0.0)
    date_val = request.form.get('date', datetime.now().strftime('%Y-%m-%d')).strip()
    acc_id = _parse_optional_int(request.form.get('account_id', '').strip()) or loan.account_id

    if emi_payment is None or extra_prepay is None or emi_payment < 0 or extra_prepay < 0 or (emi_payment + extra_prepay) <= 0:
        flash('Payment amount must be a valid positive number.', 'danger')
        return redirect(url_for('loans'))
    if not validate_iso_date(date_val):
        date_val = datetime.now().strftime('%Y-%m-%d')

    monthly_interest = round(loan.remaining_balance * (loan.interest_rate / 1200.0), 2)
    max_payoff = round(loan.remaining_balance + monthly_interest, 2)
    cash_outflow = round(min(emi_payment + extra_prepay, max_payoff), 2)
    principal_reduction = round(min(loan.remaining_balance, max(0.0, cash_outflow - monthly_interest)), 2)

    linked_acc = Account.query.filter_by(id=acc_id, user_id=current_user.id).first() if acc_id else None
    if linked_acc:
        ok, err_msg = check_sufficient_balance(linked_acc, cash_outflow)
        if not ok:
            flash(err_msg, 'danger')
            return redirect(url_for('loans'))

    txn = Transaction(
        user_id=current_user.id,
        account_id=linked_acc.id if linked_acc else None,
        title=f'{loan.loan_name} EMI Payment',
        category=CAT_LOAN_EMI,
        amount=cash_outflow,
        txn_type='expense',
        payment_mode=PAY_BANK_TRANSFER,
        date=date_val,
        status='Completed',
        notes=f'Interest: {format_money(monthly_interest)}, Principal: {format_money(principal_reduction)}'
    )
    db.session.add(txn)
    _apply_transaction_side_effects(
        current_user.id,
        linked_acc.id if linked_acc else None,
        CAT_LOAN_EMI,
        'expense',
        cash_outflow
    )

    loan.remaining_balance = round(max(0.0, loan.remaining_balance - principal_reduction), 2)
    db.session.commit()
    _flash_budget_threshold_alerts(current_user.id, CAT_LOAN_EMI)
    flash(
        f'Recorded {format_money(cash_outflow)} for "{loan.loan_name}" '
        f'(Interest: {format_money(monthly_interest)}, Principal: {format_money(principal_reduction)}). '
        f'Remaining: {format_money(loan.remaining_balance)}.',
        'success'
    )
    return redirect(url_for('loans'))


@app.route('/delete-loan/<int:loan_id>', methods=['POST'])
@login_required
def delete_loan(loan_id):
    loan = Loan.query.filter_by(id=loan_id, user_id=current_user.id).first()
    if loan:
        name = loan.loan_name
        db.session.delete(loan)
        db.session.commit()
        flash(f'Loan "{name}" removed.', 'info')
    return redirect(url_for('loans'))


# ==========================================================================
# Milestone 4 (Part 2): Offline Copilot, Tax/GST, Live Sync & Weekly Digest
# ==========================================================================

COPILOT_SAMPLE_QUESTIONS = (
    'How much did I spend this month?',
    'What is my top expense category?',
    'How are my monthly budgets doing?',
    'What recurring bills are due soon?',
    'What is my total loan debt and monthly EMI?',
    'What is my financial health and CIBIL score?',
    'How much is safe to spend right now?',
    'How is my investment portfolio performing?',
)
NLP_INCOME_HINTS = (
    'received', 'earned', 'salary', 'credited', 'deposited', 'got paid',
    'bonus', 'dividend', 'refund', 'cashback', 'income', 'freelance payout', 'stipend'
)
NLP_PAYMENT_PATTERNS = (
    (PAY_CREDIT_CARD, ('credit card', 'cc', 'visa', 'mastercard', 'amex')),
    ('Debit Card', ('debit card', 'atm card')),
    (PAY_BANK_TRANSFER, ('bank transfer', 'neft', 'imps', 'rtgs', 'wire', 'netbanking', 'bank')),
    ('UPI', ('upi', 'gpay', 'google pay', 'phonepe', 'paytm', 'bhim')),
    ('Cash', ('cash', 'in hand')),
    ('Wallet', ('wallet', 'paypal', 'venmo')),
)


def _nlp_detect_txn_type(low_text):
    if any(k in low_text for k in NLP_INCOME_HINTS):
        return 'income'
    return 'expense'


def _nlp_extract_amount(text):
    cleaned = re.sub(r'\b\d{4}-\d{2}-\d{2}\b', ' ', text)
    cleaned = re.sub(r'\b\d+\s+days?\s+ago\b', ' ', cleaned, flags=re.I)
    m = re.search(r'(\d+(?:,\d+)*(?:\.\d{1,2})?)', cleaned)
    if not m:
        return None
    val = parse_finite_float(m.group(1).replace(',', ''))
    return round(val, 2) if (val is not None and val > 0) else None


def _nlp_extract_date(low_text):
    today = datetime.now().date()
    iso_m = re.search(r'\b(\d{4}-\d{2}-\d{2})\b', low_text)
    if iso_m and validate_iso_date(iso_m.group(1)):
        return iso_m.group(1)
    if 'yesterday' in low_text:
        return (today - timedelta(days=1)).strftime('%Y-%m-%d')
    days_m = re.search(r'\b(\d{1,2})\s+days?\s+ago\b', low_text)
    if days_m:
        return (today - timedelta(days=int(days_m.group(1)))).strftime('%Y-%m-%d')
    if 'last week' in low_text:
        return (today - timedelta(days=7)).strftime('%Y-%m-%d')
    return today.strftime('%Y-%m-%d')


def _nlp_extract_payment_mode(low_text, txn_type):
    for mode, keywords in NLP_PAYMENT_PATTERNS:
        if any(k in low_text for k in keywords):
            return mode
    return PAY_BANK_TRANSFER if txn_type == 'income' else 'UPI'


def _nlp_extract_title(raw_text, fallback_cat):
    s = raw_text.strip()
    s = re.sub(r'\b\d{4}-\d{2}-\d{2}\b', '', s)
    s = re.sub(r'\b(?:via|by|using|through|with)\s+(?:credit card|debit card|bank transfer|upi|gpay|google pay|phonepe|paytm|cash|wallet|netbanking|neft|imps|rtgs|bank)\b', '', s, flags=re.I)
    s = re.sub(r'\b(?:today|yesterday|last week|\d{1,2}\s+days?\s+ago)\b', '', s, flags=re.I)
    s = re.sub(r'^\s*(?:i\s+)?(?:paid|spent|bought|purchased|received|earned|got|logged|added)\b', '', s, flags=re.I)
    s = re.sub(r'[₹$€£]', ' ', s)
    s = re.sub(r'\b(?:rs\.?|inr|usd)\b', ' ', s, flags=re.I)
    s = re.sub(r'\b\d+(?:,\d+)*(?:\.\d{1,2})?\b', ' ', s)
    s = re.sub(r'\b(?:for|on|from|at|to|of|a|an|the|my|in)\b', ' ', s, flags=re.I)
    s = re.sub(r'[^a-zA-Z0-9&/\- ]+', ' ', s)
    s = re.sub(r'\s+', ' ', s).strip()
    return s.title()[:150] if len(s) >= 2 else fallback_cat


def _parse_natural_transaction(sentence, user):
    raw = (sentence or '').strip()
    if not raw:
        return None, 'Please type a short sentence describing your transaction.'
    low = raw.lower()
    amount = _nlp_extract_amount(raw)
    if amount is None:
        return None, 'Could not find a valid amount in your sentence (example: "Paid 650 for electricity bill via UPI").'

    txn_type = _nlp_detect_txn_type(low)
    iso_date = _nlp_extract_date(low)
    payment_mode = _nlp_extract_payment_mode(low, txn_type)
    user_cats = _build_expense_category_options(user)
    category = _auto_categorize_row(raw, txn_type, user_cats)
    title = _nlp_extract_title(raw, category)

    return {
        'raw_text': raw,
        'title': title,
        'category': category,
        'amount': amount,
        'txn_type': txn_type,
        'payment_mode': payment_mode,
        'date': iso_date,
    }, None


def _qa_health_and_cibil(user):
    profile = _compute_financial_health_profile(user)
    ov = profile['overall']
    cib = profile['cibil']
    cibil_text = f"{cib['score']}/900 ({cib['band_label']})" if cib['has_data'] else 'No CIBIL estimate yet'
    return {
        'topic': 'Financial Health & CIBIL',
        'answer': (
            f"Your Overall Financial Health Score is {ov['score']}/100 (Grade {ov['grade']} — {ov['status_label']}). "
            f"Saving Score: {profile['saving']['score']}/100, Investment Score: {profile['investment']['score']}/100, "
            f"CIBIL: {cibil_text}."
        ),
        'metrics': [
            {'label': 'Overall Health', 'value': f"{ov['score']}/100 ({ov['grade']})"},
            {'label': 'Saving Score', 'value': f"{profile['saving']['score']}/100"},
            {'label': 'CIBIL Score', 'value': cibil_text},
        ],
        'action_label': 'Open Health & CIBIL',
        'action_url': url_for('health'),
    }


def _qa_loans_and_emi(user):
    active_loans = [ln for ln in user.loans if (ln.remaining_balance or 0.0) > 0.01]
    if not active_loans:
        return {
            'topic': 'Loans & EMI',
            'answer': 'You currently have no active loans or outstanding debt recorded in FinAxis.',
            'metrics': [{'label': 'Outstanding Debt', 'value': format_money(0.0)}],
            'action_label': 'Open Loans & EMI',
            'action_url': url_for('loans'),
        }
    total_debt = round(sum(ln.remaining_balance for ln in active_loans), 2)
    total_emi = round(sum(_effective_loan_emi(ln) for ln in active_loans), 2)
    sim = _simulate_debt_strategy(active_loans, 'baseline', 0.0)
    return {
        'topic': 'Loans & EMI',
        'answer': (
            f"You have {len(active_loans)} active loan(s) with {format_money(total_debt)} remaining "
            f"and a combined monthly EMI of {format_money(total_emi)} (~{sim['months']} months remaining at current EMI)."
        ),
        'metrics': [
            {'label': 'Total Debt', 'value': format_money(total_debt)},
            {'label': 'Monthly EMI', 'value': format_money(total_emi)},
            {'label': 'Est. Remaining', 'value': f"{sim['months']} mos"},
        ],
        'action_label': 'Open Loans & EMI',
        'action_url': url_for('loans'),
    }


def _qa_recurring_bills(user):
    active = [b for b in user.recurring_bills if b.is_active]
    if not active:
        return {
            'topic': LBL_RECURRING_BILLS,
            'answer': 'You have no active recurring bills scheduled yet. You can add bills manually or click Track Bill on Smart Insights.',
            'metrics': [{'label': 'Monthly Fixed Bills', 'value': format_money(0.0)}],
            'action_label': 'Open Recurring Bills',
            'action_url': url_for('bills'),
        }
    soon_cutoff = (datetime.now().date() + timedelta(days=7)).strftime('%Y-%m-%d')
    monthly_tot = round(sum(b.monthly_equivalent for b in active), 2)
    due_soon = [b for b in active if b.next_due_date and b.next_due_date <= soon_cutoff]
    due_amt = round(sum(b.amount for b in due_soon), 2)
    names = ', '.join(f"{b.title} ({b.next_due_date})" for b in due_soon[:3])
    extra = f" Due within 7 days: {names}." if due_soon else ' No bills are due in the next 7 days.'
    return {
        'topic': LBL_RECURRING_BILLS,
        'answer': f"You have {len(active)} active recurring bill(s) totaling {format_money(monthly_tot)}/month.{extra}",
        'metrics': [
            {'label': 'Monthly Fixed', 'value': format_money(monthly_tot)},
            {'label': 'Due in 7 Days', 'value': f"{len(due_soon)} ({format_money(due_amt)})"},
        ],
        'action_label': 'Open Recurring Bills',
        'action_url': url_for('bills'),
    }


def _qa_goals(user):
    goals_list = user.goals
    if not goals_list:
        return {
            'topic': 'Savings Goals',
            'answer': 'You have not created any savings goals yet. Use the Purchase Planner on the Goals page to set your first target.',
            'metrics': [{'label': 'Active Goals', 'value': '0'}],
            'action_label': 'Open Goals',
            'action_url': url_for('goals'),
        }
    tot_saved = round(sum(g.current_amount or 0.0 for g in goals_list), 2)
    tot_target = round(sum(g.target_amount or 0.0 for g in goals_list), 2)
    pct = round((tot_saved / tot_target) * 100.0, 1) if tot_target > 0 else 0.0
    return {
        'topic': 'Savings Goals',
        'answer': f"Across {len(goals_list)} goal(s), you have saved {format_money(tot_saved)} out of {format_money(tot_target)} ({pct}% funded).",
        'metrics': [
            {'label': 'Saved So Far', 'value': format_money(tot_saved)},
            {'label': 'Total Target', 'value': format_money(tot_target)},
            {'label': 'Progress', 'value': f'{pct}%'},
        ],
        'action_label': 'Open Goals',
        'action_url': url_for('goals'),
    }


def _qa_investments(user):
    invs = user.investments
    if not invs:
        return {
            'topic': LBL_INV_PORTFOLIO,
            'answer': 'You have no investment holdings recorded yet. Add your stocks, mutual funds, gold, or ETFs to track real returns.',
            'metrics': [{'label': 'Portfolio Value', 'value': format_money(0.0)}],
            'action_label': 'Open Investments',
            'action_url': url_for('investments'),
        }
    val = round(sum(i.current_value for i in invs), 2)
    cost = round(sum(i.invested_value for i in invs), 2)
    gain = round(val - cost, 2)
    pct = round((gain / cost) * 100.0, 2) if cost > 0 else 0.0
    return {
        'topic': LBL_INV_PORTFOLIO,
        'answer': f"Your {len(invs)} investment holding(s) are worth {format_money(val)} (Invested: {format_money(cost)}, P&L: {format_money(gain)} / {pct:+.2f}%).",
        'metrics': [
            {'label': LBL_CURRENT_VALUE, 'value': format_money(val)},
            {'label': 'Total Gain/Loss', 'value': f"{format_money(gain)} ({pct:+.1f}%)"},
        ],
        'action_label': 'Open Investments',
        'action_url': url_for('investments'),
    }


def _qa_budgets(user, keys):
    monthly_b = [b for b in user.budgets if b.period == 'Monthly']
    if not monthly_b:
        return {
            'topic': LBL_MONTHLY_BUDGETS,
            'answer': 'No monthly budgets are configured yet. Create category limits on Budgets or apply recommendations on Smart Insights.',
            'metrics': [{'label': LBL_MONTHLY_BUDGETS, 'value': '0'}],
            'action_label': 'Open Budgets',
            'action_url': url_for('budgets'),
        }
    spends_map = compute_all_budget_spends(user.id, monthly_b, keys['current_month_key'], keys['current_year_key'], keys['today_str'])
    items = [build_live_budget_item(b, spends_map.get(b.id, 0.0)) for b in monthly_b]
    alloc = round(sum(i['allocated'] for i in items), 2)
    spent = round(sum(i['spent'] for i in items), 2)
    rem = round(alloc - spent, 2)
    over = [i['name'] for i in items if i['spent'] > i['allocated']]
    over_note = f" Over budget: {', '.join(over)}." if over else ' All monthly budgets are within limit.'
    return {
        'topic': LBL_MONTHLY_BUDGETS,
        'answer': f"In {keys['current_month_label']}, you spent {format_money(spent)} of {format_money(alloc)} budgeted ({format_money(rem)} remaining).{over_note}",
        'metrics': [
            {'label': 'Budget Spent', 'value': format_money(spent)},
            {'label': 'Budget Limit', 'value': format_money(alloc)},
            {'label': 'Remaining', 'value': format_money(rem)},
        ],
        'action_label': 'Open Budgets',
        'action_url': url_for('budgets'),
    }


def _qa_safe_to_spend(user):
    liquid = round(sum(a.balance for a in user.accounts if a.account_type != PAY_CREDIT_CARD), 2)
    card_due = round(sum(abs(a.balance) for a in user.accounts if a.account_type == PAY_CREDIT_CARD and a.balance < 0), 2)
    soon_cutoff = (datetime.now().date() + timedelta(days=7)).strftime('%Y-%m-%d')
    due_bills = round(sum(b.amount for b in user.recurring_bills if b.is_active and b.next_due_date and b.next_due_date <= soon_cutoff), 2)
    safe = round(max(0.0, liquid - due_bills - card_due), 2)
    return {
        'topic': 'Safe-to-Spend & Balances',
        'answer': (
            f"Your liquid bank/wallet/cash balance is {format_money(liquid)}. "
            f"After reserving {format_money(due_bills)} for bills due within 7 days and {format_money(card_due)} for credit card dues, "
            f"your safe-to-spend buffer is {format_money(safe)}."
        ),
        'metrics': [
            {'label': 'Liquid Balance', 'value': format_money(liquid)},
            {'label': '7-Day Bills + Cards', 'value': format_money(round(due_bills + card_due, 2))},
            {'label': 'Safe to Spend', 'value': format_money(safe)},
        ],
        'action_label': 'Open Accounts',
        'action_url': url_for('accounts'),
    }


def _qa_top_expense_category(scoped, label):
    cat_sums = {}
    for t in scoped:
        if t.txn_type == 'expense':
            cat_sums[t.category] = cat_sums.get(t.category, 0.0) + t.amount
    if not cat_sums:
        return {
            'topic': 'Top Spending Category',
            'answer': f'No expenses recorded for {label} yet.',
            'metrics': [{'label': 'Top Category', 'value': 'None yet'}],
            'action_label': 'Open Categories',
            'action_url': url_for('categories'),
        }
    top_cat, top_val = max(cat_sums.items(), key=lambda x: x[1])
    return {
        'topic': 'Top Spending Category',
        'answer': f"Your biggest expense category in {label} is {top_cat} at {format_money(round(top_val, 2))}.",
        'metrics': [
            {'label': 'Top Category', 'value': top_cat},
            {'label': 'Spent', 'value': format_money(round(top_val, 2))},
        ],
        'action_label': 'Open Categories',
        'action_url': url_for('categories'),
    }


def _qa_category_or_cashflow(user, low_q, keys):
    cutoff = keys['today_str']
    actual = [t for t in user.transactions if t.txn_type in REGULAR_TXN_TYPES and t.date and t.date <= cutoff]
    use_year = any(w in low_q for w in ('year', 'yearly', 'annual', 'ytd'))
    prefix = keys['current_year_key'] if use_year else keys['current_month_key']
    label = f"Year {keys['current_year_key']}" if use_year else keys['current_month_label']
    scoped = [t for t in actual if t.date.startswith(prefix)]

    if any(w in low_q for w in ('top', 'biggest', 'highest', 'most', 'largest')):
        return _qa_top_expense_category(scoped, label)

    # Check if user asked about a specific expense category
    distinct_cats = sorted({t.category for t in actual if t.txn_type == 'expense'})
    matched_cat = next((c for c in distinct_cats if c.lower() in low_q), None)
    if matched_cat:
        m_val = round(sum(t.amount for t in actual if t.txn_type == 'expense' and t.category == matched_cat and t.date.startswith(keys['current_month_key'])), 2)
        y_val = round(sum(t.amount for t in actual if t.txn_type == 'expense' and t.category == matched_cat and t.date.startswith(keys['current_year_key'])), 2)
        return {
            'topic': f'Category Spend: {matched_cat}',
            'answer': f"You spent {format_money(m_val)} on {matched_cat} in {keys['current_month_label']} and {format_money(y_val)} in {keys['current_year_key']}.",
            'metrics': [
                {'label': keys['current_month_label'], 'value': format_money(m_val)},
                {'label': f"Year {keys['current_year_key']}", 'value': format_money(y_val)},
            ],
            'action_label': 'View Expenses',
            'action_url': url_for('expenses', category=matched_cat),
        }

    tot_in = round(sum(t.amount for t in scoped if t.txn_type == 'income'), 2)
    tot_out = round(sum(t.amount for t in scoped if t.txn_type == 'expense'), 2)
    net = round(tot_in - tot_out, 2)
    rate = round((net / tot_in) * 100.0, 1) if tot_in > 0 else 0.0
    return {
        'topic': f'Cashflow Summary ({label})',
        'answer': (
            f"In {label}, you earned {format_money(tot_in)}, spent {format_money(tot_out)}, "
            f"and saved {format_money(net)} ({rate}% savings rate). Transfers are excluded from these totals."
        ),
        'metrics': [
            {'label': 'Income', 'value': format_money(tot_in)},
            {'label': 'Expenses', 'value': format_money(tot_out)},
            {'label': 'Net Saved', 'value': f'{format_money(net)} ({rate}%)'},
        ],
        'action_label': 'Open Dashboard',
        'action_url': url_for('dashboard', period='year' if use_year else 'month'),
    }


def _answer_copilot_question(question, user):
    q = (question or '').strip()
    if not q:
        return None
    low = q.lower()
    keys = get_period_keys()

    if any(w in low for w in ('cibil', 'credit score', 'health score', 'saving score', 'investment score')):
        return _qa_health_and_cibil(user)
    if any(w in low for w in ('loan', 'debt', 'emi', 'payoff', 'owe')):
        return _qa_loans_and_emi(user)
    if any(w in low for w in ('bill', 'upcoming', 'due', 'subscription', 'fixed')):
        return _qa_recurring_bills(user)
    if any(w in low for w in ('goal', 'target', 'dream', 'milestone')):
        return _qa_goals(user)
    if any(w in low for w in ('invest', 'portfolio', 'stock', 'mutual fund', 'holding', 'etf')):
        return _qa_investments(user)
    if any(w in low for w in ('budget', 'limit', 'overspent', 'cap')):
        return _qa_budgets(user, keys)
    if any(w in low for w in ('safe to spend', 'safe', 'balance', 'account', 'cash', 'bank', 'wallet')):
        return _qa_safe_to_spend(user)
    return _qa_category_or_cashflow(user, low, keys)


@app.route('/copilot')
@login_required
def copilot():
    accounts_list = Account.query.filter_by(user_id=current_user.id).all()
    return render_template(
        TPL_COPILOT,
        active_page='copilot',
        page_title=LBL_SMART_COPILOT,
        accounts=accounts_list,
        sample_questions=COPILOT_SAMPLE_QUESTIONS,
        parsed_txn=None,
        qa_question='',
        qa_result=None
    )


@app.route('/copilot/parse-transaction', methods=['POST'])
@login_required
def copilot_parse_transaction():
    sentence = request.form.get('sentence', '').strip()
    parsed, err = _parse_natural_transaction(sentence, current_user)
    if err:
        flash(err, 'warning')
    accounts_list = Account.query.filter_by(user_id=current_user.id).all()
    return render_template(
        TPL_COPILOT,
        active_page='copilot',
        page_title=LBL_SMART_COPILOT,
        accounts=accounts_list,
        sample_questions=COPILOT_SAMPLE_QUESTIONS,
        parsed_txn=parsed,
        sentence_input=sentence,
        qa_question='',
        qa_result=None
    )


@app.route('/copilot/ask', methods=['POST'])
@login_required
def copilot_ask():
    question = request.form.get('question', '').strip()
    qa_result = _answer_copilot_question(question, current_user)
    if not qa_result:
        flash('Please enter a question about your finances.', 'warning')
    accounts_list = Account.query.filter_by(user_id=current_user.id).all()
    return render_template(
        TPL_COPILOT,
        active_page='copilot',
        page_title=LBL_SMART_COPILOT,
        accounts=accounts_list,
        sample_questions=COPILOT_SAMPLE_QUESTIONS,
        parsed_txn=None,
        sentence_input='',
        qa_question=question,
        qa_result=qa_result
    )


VALID_GST_RATES = (5.0, 12.0, 18.0, 28.0)
NON_ITC_KEYWORDS = ('payroll', 'salary', 'wage', 'wages', 'tax', 'compliance', 'penalty', 'fine')
NEW_TAX_SLABS = (
    (400000.0, 0.0),
    (800000.0, 0.05),
    (1200000.0, 0.10),
    (1600000.0, 0.15),
    (2000000.0, 0.20),
    (2400000.0, 0.25),
    (float('inf'), 0.30),
)
OLD_TAX_SLABS = (
    (250000.0, 0.0),
    (500000.0, 0.05),
    (1000000.0, 0.20),
    (float('inf'), 0.30),
)


def _compute_progressive_slab_tax(taxable_income, slabs):
    if taxable_income <= 0:
        return 0.0
    tax = 0.0
    prev_limit = 0.0
    for upper, rate in slabs:
        if taxable_income <= prev_limit:
            break
        slab_amt = min(taxable_income, upper) - prev_limit
        tax += slab_amt * rate
        prev_limit = upper
    return round(tax, 2)


def _compute_personal_tax_comparison(gross_income, ded_80c, ded_80d, ded_hra_loan):
    gross = max(0.0, round(float(gross_income or 0.0), 2))
    c_80c = max(0.0, min(150000.0, round(float(ded_80c or 0.0), 2)))
    c_80d = max(0.0, min(100000.0, round(float(ded_80d or 0.0), 2)))
    c_hra = max(0.0, round(float(ded_hra_loan or 0.0), 2))

    # New Regime (FY 2026-27): 75,000 std deduction + 87A rebate up to 12L taxable
    new_std = min(75000.0, gross)
    new_taxable = round(max(0.0, gross - new_std), 2)
    new_raw = _compute_progressive_slab_tax(new_taxable, NEW_TAX_SLABS)
    new_rebate = min(new_raw, 60000.0) if new_taxable <= 1200000.0 else 0.0
    new_after_rebate = round(max(0.0, new_raw - new_rebate), 2)
    if new_taxable > 1200000.0 and new_after_rebate > (new_taxable - 1200000.0):
        new_after_rebate = round(new_taxable - 1200000.0, 2)
    new_cess = round(new_after_rebate * 0.04, 2)
    new_total = round(new_after_rebate + new_cess, 2)

    # Old Regime: 50,000 std deduction + 80C/80D/HRA + 87A rebate up to 5L taxable
    old_std = min(50000.0, gross)
    old_total_ded = round(old_std + c_80c + c_80d + c_hra, 2)
    old_taxable = round(max(0.0, gross - old_total_ded), 2)
    old_raw = _compute_progressive_slab_tax(old_taxable, OLD_TAX_SLABS)
    old_rebate = min(old_raw, 12500.0) if old_taxable <= 500000.0 else 0.0
    old_after_rebate = round(max(0.0, old_raw - old_rebate), 2)
    old_cess = round(old_after_rebate * 0.04, 2)
    old_total = round(old_after_rebate + old_cess, 2)

    savings_diff = round(abs(old_total - new_total), 2)
    if new_total < old_total:
        recommended = 'New Tax Regime'
    elif old_total < new_total:
        recommended = 'Old Tax Regime'
    else:
        recommended = 'Both Regimes Equal'

    return {
        'gross_income': gross,
        'ded_80c': c_80c,
        'ded_80d': c_80d,
        'ded_hra_loan': c_hra,
        'recommended': recommended,
        'tax_savings': savings_diff,
        'new': {
            'std_deduction': round(new_std, 2),
            'total_deductions': round(new_std, 2),
            'taxable_income': new_taxable,
            'slab_tax': new_raw,
            'rebate': round(new_rebate, 2),
            'cess': new_cess,
            'total_tax': new_total,
            'effective_rate': round((new_total / gross) * 100.0, 2) if gross > 0 else 0.0,
        },
        'old': {
            'std_deduction': round(old_std, 2),
            'total_deductions': old_total_ded,
            'taxable_income': old_taxable,
            'slab_tax': old_raw,
            'rebate': round(old_rebate, 2),
            'cess': old_cess,
            'total_tax': old_total,
            'effective_rate': round((old_total / gross) * 100.0, 2) if gross > 0 else 0.0,
        },
    }


def _is_itc_eligible_expense(txn):
    low = f'{txn.category or ""} {txn.title or ""}'.lower()
    return not any(k in low for k in NON_ITC_KEYWORDS)


def _compute_gst_period_summary(txns, gst_rate):
    sales = round(sum(t.amount for t in txns if t.txn_type == 'income'), 2)
    total_exp = round(sum(t.amount for t in txns if t.txn_type == 'expense'), 2)
    itc_exp = round(sum(t.amount for t in txns if t.txn_type == 'expense' and _is_itc_eligible_expense(t)), 2)
    output_gst = round(sales * (gst_rate / 100.0), 2)
    input_itc = round(itc_exp * (gst_rate / 100.0), 2)
    net_payable = round(max(0.0, output_gst - input_itc), 2)
    itc_credit = round(max(0.0, input_itc - output_gst), 2)
    return {
        'sales': sales,
        'total_expenses': total_exp,
        'itc_eligible_expenses': itc_exp,
        'output_gst': output_gst,
        'input_itc': input_itc,
        'net_payable': net_payable,
        'itc_credit': itc_credit,
    }


def _build_business_gst_report(user, gst_rate, keys):
    cutoff = keys['today_str']
    cur_y = keys['current_year_key']
    cur_m = keys['current_month_key']
    actual_txns = [
        t for t in user.transactions
        if t.txn_type in REGULAR_TXN_TYPES and t.date and t.date <= cutoff
    ]
    month_txns = [t for t in actual_txns if t.date.startswith(cur_m)]
    year_txns = [t for t in actual_txns if t.date.startswith(cur_y)]

    monthly_rows = []
    for m_idx in range(1, 13):
        mk = f'{cur_y}-{m_idx:02d}'
        m_list = [t for t in year_txns if t.date.startswith(mk)]
        if not m_list:
            continue
        row = _compute_gst_period_summary(m_list, gst_rate)
        row['month_key'] = mk
        row['month_label'] = _format_month_label(mk)
        monthly_rows.append(row)

    return {
        'gst_rate': gst_rate,
        'current_month_label': keys['current_month_label'],
        'current_year': cur_y,
        'monthly': _compute_gst_period_summary(month_txns, gst_rate),
        'yearly': _compute_gst_period_summary(year_txns, gst_rate),
        'monthly_rows': monthly_rows,
    }


def _resolve_gst_rate_param():
    raw = parse_finite_float(request.args.get('gst_rate', '18').strip(), default=18.0)
    return raw if raw in VALID_GST_RATES else 18.0


@app.route('/tax')
@login_required
def tax_estimator():
    keys = get_period_keys()
    cutoff = keys['today_str']
    is_business = current_user.role in ('shop_owner', 'admin')

    if is_business:
        gst_rate = _resolve_gst_rate_param()
        gst_report = _build_business_gst_report(current_user, gst_rate, keys)
        return render_template(
            'tax.html',
            active_page='tax',
            page_title='Tax & GST Estimator',
            is_business=True,
            gst_report=gst_report,
            valid_gst_rates=VALID_GST_RATES,
            personal_tax=None,
            ytd_income=0.0
        )

    ytd_income = round(sum(
        t.amount for t in current_user.transactions
        if t.txn_type == 'income' and t.date and t.date <= cutoff and t.date.startswith(keys['current_year_key'])
    ), 2)
    gross_raw = request.args.get('gross_income', '').strip()
    gross_in = parse_finite_float(gross_raw) if gross_raw else ytd_income
    if gross_in is None or gross_in < 0:
        gross_in = ytd_income
    ded_80c = parse_finite_float(request.args.get('ded_80c', '0').strip(), default=0.0) or 0.0
    ded_80d = parse_finite_float(request.args.get('ded_80d', '0').strip(), default=0.0) or 0.0
    ded_hra = parse_finite_float(request.args.get('ded_hra_loan', '0').strip(), default=0.0) or 0.0
    personal_tax = _compute_personal_tax_comparison(gross_in, ded_80c, ded_80d, ded_hra)

    return render_template(
        'tax.html',
        active_page='tax',
        page_title='Tax & GST Estimator',
        is_business=False,
        gst_report=None,
        valid_gst_rates=VALID_GST_RATES,
        personal_tax=personal_tax,
        ytd_income=ytd_income,
        current_year=keys['current_year_key']
    )


@app.route('/export/gst-csv')
@login_required
def export_gst_csv():
    if current_user.role not in ('shop_owner', 'admin'):
        flash('GST CSV export is available for Shop Owner and Admin accounts.', 'warning')
        return redirect(url_for('tax_estimator'))

    keys = get_period_keys()
    gst_rate = _resolve_gst_rate_param()
    gst_report = _build_business_gst_report(current_user, gst_rate, keys)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        'Month', 'Recorded Sales', 'ITC-Eligible Expenses', 'GST Slab (%)',
        'Output GST', 'Input Tax Credit (ITC)', 'Net GST Payable', 'Carry-Forward ITC'
    ])
    for row in gst_report['monthly_rows']:
        writer.writerow([
            sanitize_csv_cell(row['month_label']),
            f"{row['sales']:.2f}",
            f"{row['itc_eligible_expenses']:.2f}",
            f"{gst_rate:.0f}%",
            f"{row['output_gst']:.2f}",
            f"{row['input_itc']:.2f}",
            f"{row['net_payable']:.2f}",
            f"{row['itc_credit']:.2f}",
        ])
    yr = gst_report['yearly']
    writer.writerow([
        sanitize_csv_cell(f"TOTAL {gst_report['current_year']}"),
        f"{yr['sales']:.2f}",
        f"{yr['itc_eligible_expenses']:.2f}",
        f"{gst_rate:.0f}%",
        f"{yr['output_gst']:.2f}",
        f"{yr['input_itc']:.2f}",
        f"{yr['net_payable']:.2f}",
        f"{yr['itc_credit']:.2f}",
    ])

    output.seek(0)
    filename = f"FinAxis_GST_{gst_report['current_year']}_{int(gst_rate)}pct.csv"
    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename={filename}'}
    )


HTTP_USER_AGENT = 'FinAxis/1.0 (+https://github.com/MissionAdak/FinAxis)'


def _fetch_json_url(url, timeout=5):
    try:
        req = urllib.request.Request(url, headers={'User-Agent': HTTP_USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read().decode('utf-8', errors='replace')
            return json.loads(payload)
    except Exception:
        return None


def _fetch_mfapi_price(scheme_code):
    data = _fetch_json_url(f'https://api.mfapi.in/mf/{quote(scheme_code)}/latest')
    if not isinstance(data, dict):
        return None, None
    entries = data.get('data') or []
    if not entries:
        return None, None
    latest_nav = parse_finite_float(entries[0].get('nav'))
    if latest_nav is None or latest_nav <= 0:
        return None, None
    day_chg = 0.0
    if len(entries) >= 2:
        prev_nav = parse_finite_float(entries[1].get('nav'))
        if prev_nav and prev_nav > 0:
            day_chg = round(((latest_nav - prev_nav) / prev_nav) * 100.0, 2)
    return round(latest_nav, 2), day_chg


def _fetch_yahoo_price(symbol):
    url = f'https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol)}?range=5d&interval=1d'
    data = _fetch_json_url(url)
    if not isinstance(data, dict):
        return None, None
    results = (data.get('chart') or {}).get('result') or []
    if not results:
        return None, None
    meta = results[0].get('meta') or {}
    price = parse_finite_float(meta.get('regularMarketPrice'))
    if price is None or price <= 0:
        return None, None
    prev_close = parse_finite_float(meta.get('chartPreviousClose') or meta.get('previousClose'))
    day_chg = round(((price - prev_close) / prev_close) * 100.0, 2) if (prev_close and prev_close > 0) else 0.0
    return round(price, 2), day_chg


def _fetch_holding_live_price(inv, currency):
    ticker = (inv.ticker or '').strip()
    if not ticker:
        return None, None
    if inv.asset_type == ASSET_MUTUAL_FUND and ticker.isdigit():
        return _fetch_mfapi_price(ticker)
    if inv.asset_type not in ('Equity', 'ETF', 'Gold'):
        return None, None

    candidates = [f'{ticker}.NS', ticker] if (currency == 'INR' and '.' not in ticker) else [ticker]
    for sym in candidates:
        price, chg = _fetch_yahoo_price(sym)
        if price is not None:
            return price, chg
    return None, None


@app.route('/investments/refresh-prices', methods=['POST'])
@login_required
def refresh_investment_prices():
    inv_list = Investment.query.filter_by(user_id=current_user.id).all()
    if not inv_list:
        flash('Add at least one investment holding with a ticker symbol to refresh live prices.', 'info')
        return redirect(url_for('investments'))

    currency = current_user.currency or 'INR'
    updated = 0
    unchanged = 0
    for inv in inv_list:
        price, day_chg = _fetch_holding_live_price(inv, currency)
        if price is not None and price > 0:
            inv.current_price = price
            if day_chg is not None:
                inv.day_change_pct = day_chg
            updated += 1
        else:
            unchanged += 1

    if updated > 0:
        db.session.commit()
        _record_portfolio_snapshot(current_user.id, None)
        flash(f'Updated {updated} holdings ({unchanged} unchanged or offline).', 'success')
    else:
        flash(f'Updated 0 holdings ({unchanged} unchanged or offline).', 'info')
    return redirect(url_for('investments'))


@app.route('/settings/sync-fx', methods=['POST'])
@login_required
def sync_fx_rates():
    data = _fetch_json_url('https://open.er-api.com/v6/latest/USD')
    rates = data.get('rates') if isinstance(data, dict) else None
    if not isinstance(rates, dict):
        _seed_fx_rate_cache()
        flash('Could not reach live FX service — using cached offline exchange rates.', 'info')
        return redirect(url_for('settings', tab='profile'))

    now_utc = datetime.now(timezone.utc)
    synced = 0
    for code in CURRENCIES:
        val = parse_finite_float(rates.get(code))
        if val is None or val <= 0:
            continue
        row = FxRateCache.query.filter_by(currency_code=code).first()
        if row:
            row.rate_from_usd = round(val, 6)
            row.updated_at = now_utc
        else:
            db.session.add(FxRateCache(currency_code=code, rate_from_usd=round(val, 6), updated_at=now_utc))
        synced += 1

    db.session.commit()
    flash(f'Synced live FX rates for {synced} currencies.', 'success')
    return redirect(url_for('settings', tab='profile'))


# ==========================================================================
# Milestone 4 (Final): Real PDF & Excel (.xlsx) Financial Reports & Boot
# ==========================================================================

EXCEL_HEADER_FILL_HEX = '1E3A8A'
EXCEL_NUM_FMT = '#,##0.00'
EXCEL_PCT_FMT = '0.0"%"'


def _xml_escape_pdf(text_val):
    return str(text_val or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def _format_pdf_money(amount, currency_code, currency_symbol):
    val = float(amount or 0.0)
    is_neg = val < 0
    try:
        currency_symbol.encode('latin-1')
        prefix = currency_symbol
    except UnicodeEncodeError:
        prefix = f'{currency_code} '
    formatted = f'{prefix}{abs(val):,.2f}'
    return f'-{formatted}' if is_neg else formatted


def _safe_report_filename(ext, user, scope):
    suffix_map = {'year': scope['target_year'], 'month': scope['target_month']}
    period_slug = suffix_map.get(scope['period'], 'AllTime')
    safe_name = re.sub(r'[^A-Za-z0-9_-]+', '_', (user.fullname or 'User').strip()).strip('_') or 'User'
    today_tag = datetime.now().strftime('%Y%m%d')
    return f'FinAxis_Report_{period_slug}_{safe_name}_{today_tag}.{ext}'


def _collect_export_report_data(user):
    all_txns = Transaction.query.filter_by(user_id=user.id).order_by(Transaction.date.desc(), Transaction.id.desc()).all()
    scope = _resolve_period_scope(all_txns, default_period='month')
    keys = scope['keys']
    txns = [t for t in scope['scoped_actual'] if t.txn_type in REGULAR_TXN_TYPES]

    total_income = round(sum(t.amount for t in txns if t.txn_type == 'income'), 2)
    total_expense = round(sum(t.amount for t in txns if t.txn_type == 'expense'), 2)
    net_savings = round(total_income - total_expense, 2)
    savings_rate = round((net_savings / total_income) * 100.0, 1) if total_income > 0 else 0.0

    cat_totals = {}
    buckets = {'needs': 0.0, 'wants': 0.0, 'savings': 0.0}
    for t in txns:
        if t.txn_type == 'expense':
            cat_totals[t.category] = cat_totals.get(t.category, 0.0) + t.amount
            buckets[_classify_expense_bucket(t.category)] += t.amount

    top_cats = [
        {
            'name': name,
            'amount': round(amt, 2),
            'pct': round((amt / total_expense) * 100.0, 1) if total_expense > 0 else 0.0,
        }
        for name, amt in sorted(cat_totals.items(), key=lambda x: x[1], reverse=True)
    ]

    raw_budgets = BudgetCategory.query.filter_by(user_id=user.id).all()
    spends_map = compute_all_budget_spends(user.id, raw_budgets, scope['target_month'], scope['target_year'], keys['today_str'])
    live_budgets = [build_live_budget_item(b, spends_map.get(b.id, 0.0)) for b in raw_budgets]

    health = _compute_financial_health_profile(user)
    invs = list(user.investments)
    port_val = round(sum(i.current_value for i in invs), 2)
    port_inv = round(sum(i.invested_value for i in invs), 2)
    port_gain = round(port_val - port_inv, 2)
    port_pct = round((port_gain / port_inv) * 100.0, 2) if port_inv > 0 else 0.0

    active_loans = [ln for ln in user.loans if (ln.remaining_balance or 0.0) > 0.01]
    total_debt = round(sum(ln.remaining_balance for ln in active_loans), 2)
    total_emi = round(sum(_effective_loan_emi(ln) for ln in active_loans), 2)

    curr_code, curr_sym = get_user_currency_info()
    top_note = (
        f" Top expense category: {top_cats[0]['name']} ({_format_pdf_money(top_cats[0]['amount'], curr_code, curr_sym)})."
        if top_cats else ' No expenses were recorded during this period.'
    )
    verdict = (
        f"During {scope['period_label']}, total income was {_format_pdf_money(total_income, curr_code, curr_sym)}, "
        f"total expenses were {_format_pdf_money(total_expense, curr_code, curr_sym)}, and net savings reached "
        f"{_format_pdf_money(net_savings, curr_code, curr_sym)} ({savings_rate}% savings rate).{top_note}"
    )

    return {
        'user': user,
        'scope': scope,
        'txns': txns,
        'total_income': total_income,
        'total_expense': total_expense,
        'net_savings': net_savings,
        'savings_rate': savings_rate,
        'essential': round(buckets['needs'], 2),
        'discretionary': round(buckets['wants'], 2),
        'savings_outflows': round(buckets['savings'], 2),
        'top_cats': top_cats,
        'live_budgets': live_budgets,
        'health': health,
        'investments': invs,
        'port_val': port_val,
        'port_inv': port_inv,
        'port_gain': port_gain,
        'port_pct': port_pct,
        'goals': list(user.goals),
        'bills': [b for b in user.recurring_bills if b.is_active],
        'loans': list(user.loans),
        'total_debt': total_debt,
        'total_emi': total_emi,
        'curr_code': curr_code,
        'curr_sym': curr_sym,
        'verdict': verdict,
        'generated_on': datetime.now().strftime('%B %d, %Y'),
    }


def _style_excel_header(ws, headers):
    from openpyxl.styles import Font, PatternFill, Alignment
    ws.append(headers)
    header_fill = PatternFill(start_color=EXCEL_HEADER_FILL_HEX, end_color=EXCEL_HEADER_FILL_HEX, fill_type='solid')
    header_font = Font(color='FFFFFF', bold=True, size=11)
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='left', vertical='center')
    ws.freeze_panes = 'A2'
    ws.row_dimensions[1].height = 24


def _autofit_excel_columns(ws):
    from openpyxl.utils import get_column_letter
    for col_idx, col_cells in enumerate(ws.columns, start=1):
        max_len = max((len(str(c.value or '')) for c in col_cells), default=10)
        ws.column_dimensions[get_column_letter(col_idx)].width = min(max(max_len + 4, 12), 44)


def _build_excel_summary_sheet(wb, data):
    ws = wb.active
    ws.title = 'Executive Summary'
    _style_excel_header(ws, ['Metric', 'Value', 'Notes'])
    cib = data['health']['cibil']
    cib_val = f"{cib['score']} / 900 ({cib['band_label']})" if cib['has_data'] else LBL_NO_DATA_YET
    ov = data['health']['overall']
    rows = [
        ('Account Holder', sanitize_csv_cell(data['user'].business_name or data['user'].fullname), data['user'].role_title),
        ('Report Period', data['scope']['period_label'], f"Generated on {data['generated_on']}"),
        ('Currency', f"{data['curr_code']} ({data['curr_sym']})", 'All figures in account currency'),
        ('Total Income', data['total_income'], NOTE_TRANSFERS_EXCLUDED),
        ('Total Expenses', data['total_expense'], NOTE_TRANSFERS_EXCLUDED),
        ('Net Savings / Profit', data['net_savings'], 'Income minus expenses'),
        ('Savings Rate (%)', data['savings_rate'], 'Net savings divided by total income'),
        ('Essential / Operating Expenses', data['essential'], 'Fixed & core needs'),
        ('Discretionary / Lifestyle Expenses', data['discretionary'], 'Lifestyle & variable wants'),
        ('Savings & Goal Outflows', data['savings_outflows'], 'SIPs, savings & goal deposits'),
        ('Overall Financial Health Score', f"{ov['score']} / 100 (Grade {ov['grade']})", ov['status_label']),
        ('CIBIL Credit Score', cib_val, 'Live FinAxis estimate or user override'),
        ('Investment Portfolio Value', data['port_val'], f"Return: {data['port_pct']:+.2f}%"),
        ('Total Outstanding Loan Debt', data['total_debt'], f"Monthly EMI: {data['total_emi']:.2f}"),
    ]
    for metric, val, note in rows:
        ws.append([metric, val, note])
        if isinstance(val, (int, float)):
            ws.cell(row=ws.max_row, column=2).number_format = EXCEL_PCT_FMT if '(%)' in metric else EXCEL_NUM_FMT
    _autofit_excel_columns(ws)


def _build_excel_transactions_sheet(wb, data):
    ws = wb.create_sheet('Transactions')
    _style_excel_header(ws, ['Date', 'Title', 'Category', 'Type', 'Amount', 'Payment Mode', 'Notes'])
    for t in data['txns']:
        ws.append([
            sanitize_csv_cell(t.date),
            sanitize_csv_cell(t.title),
            sanitize_csv_cell(t.category),
            sanitize_csv_cell(t.txn_type.capitalize()),
            round(float(t.amount or 0.0), 2),
            sanitize_csv_cell(t.payment_mode or ''),
            sanitize_csv_cell(t.notes or ''),
        ])
        ws.cell(row=ws.max_row, column=5).number_format = EXCEL_NUM_FMT
    _autofit_excel_columns(ws)


def _build_excel_budgets_sheet(wb, data):
    ws = wb.create_sheet('Budgets')
    _style_excel_header(ws, ['Category', 'Period', 'Allocated', 'Live Spent', 'Remaining', 'Usage (%)', 'Status'])
    for b in data['live_budgets']:
        ws.append([
            sanitize_csv_cell(b['name']),
            sanitize_csv_cell(b['period']),
            b['allocated'],
            b['spent'],
            b['remaining'],
            b['percentage'],
            sanitize_csv_cell(b['status']),
        ])
        for col_i in (3, 4, 5):
            ws.cell(row=ws.max_row, column=col_i).number_format = EXCEL_NUM_FMT
        ws.cell(row=ws.max_row, column=6).number_format = EXCEL_PCT_FMT
    _autofit_excel_columns(ws)


def _build_excel_wealth_sheet(wb, data):
    ws = wb.create_sheet('Investments & Goals')
    _style_excel_header(ws, ['Section', 'Name', 'Category / Type', 'Invested / Saved', 'Current / Target', 'Gain / Remaining', 'Return / Progress (%)', 'Status'])
    for inv in data['investments']:
        ws.append([
            'Investment',
            sanitize_csv_cell(inv.asset_name),
            sanitize_csv_cell(inv.asset_type),
            inv.invested_value,
            inv.current_value,
            inv.absolute_return,
            inv.return_pct,
            sanitize_csv_cell(inv.ticker or 'Holding'),
        ])
        for col_i in (4, 5, 6):
            ws.cell(row=ws.max_row, column=col_i).number_format = EXCEL_NUM_FMT
        ws.cell(row=ws.max_row, column=7).number_format = EXCEL_PCT_FMT
    for g in data['goals']:
        ws.append([
            'Goal',
            sanitize_csv_cell(g.goal_name),
            sanitize_csv_cell(g.goal_type),
            round(float(g.current_amount or 0.0), 2),
            round(float(g.target_amount or 0.0), 2),
            g.remaining_amount,
            g.progress_pct,
            sanitize_csv_cell(g.computed_status),
        ])
        for col_i in (4, 5, 6):
            ws.cell(row=ws.max_row, column=col_i).number_format = EXCEL_NUM_FMT
        ws.cell(row=ws.max_row, column=7).number_format = EXCEL_PCT_FMT
    _autofit_excel_columns(ws)


def _build_excel_obligations_sheet(wb, data):
    ws = wb.create_sheet('Bills & Loans')
    _style_excel_header(ws, ['Kind', 'Name', 'Category / Type', 'Amount / Balance', 'Monthly EMI / Freq', 'Rate (%) / Due', 'Next Due / Payoff (%)'])
    for b in data['bills']:
        ws.append([
            'Recurring Bill',
            sanitize_csv_cell(b.title),
            sanitize_csv_cell(b.category),
            round(float(b.amount or 0.0), 2),
            sanitize_csv_cell(b.frequency),
            f'Day {b.due_day}',
            sanitize_csv_cell(b.next_due_date),
        ])
        ws.cell(row=ws.max_row, column=4).number_format = EXCEL_NUM_FMT
    for ln in data['loans']:
        ws.append([
            'Loan',
            sanitize_csv_cell(ln.loan_name),
            sanitize_csv_cell(ln.loan_type),
            round(float(ln.remaining_balance or 0.0), 2),
            _effective_loan_emi(ln),
            round(float(ln.interest_rate or 0.0), 2),
            f'{ln.payoff_pct}% paid',
        ])
        ws.cell(row=ws.max_row, column=4).number_format = EXCEL_NUM_FMT
        ws.cell(row=ws.max_row, column=5).number_format = EXCEL_NUM_FMT
        ws.cell(row=ws.max_row, column=6).number_format = EXCEL_PCT_FMT
    _autofit_excel_columns(ws)


@app.route('/export/report-excel')
@login_required
def export_report_excel():
    import openpyxl
    data = _collect_export_report_data(current_user)
    wb = openpyxl.Workbook()
    _build_excel_summary_sheet(wb, data)
    _build_excel_transactions_sheet(wb, data)
    _build_excel_budgets_sheet(wb, data)
    _build_excel_wealth_sheet(wb, data)
    _build_excel_obligations_sheet(wb, data)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = _safe_report_filename('xlsx', current_user, data['scope'])
    return Response(
        buf.getvalue(),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': f'attachment; filename={filename}'}
    )


def _make_pdf_table(rows, col_widths):
    from reportlab.lib import colors
    from reportlab.platypus import Table, TableStyle
    tbl = Table(rows, colWidths=col_widths, repeatRows=1)
    tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1E3A8A')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 9),
        ('FONTSIZE', (0, 1), (-1, -1), 8.5),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#CBD5E1')),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ('RIGHTPADDING', (0, 0), (-1, -1), 6),
    ]))
    return tbl


def _append_pdf_header_and_summary(story, data, styles):
    from reportlab.lib import colors
    from reportlab.platypus import Paragraph, Spacer, Table, TableStyle

    def fmt_m(val):
        return _format_pdf_money(val, data['curr_code'], data['curr_sym'])

    banner = Table([
        [f"FinAxis Executive Financial Report  |  {data['scope']['period_label']}"],
        [f"Account Holder: {data['user'].business_name or data['user'].fullname} ({data['user'].role_title})   |   Currency: {data['curr_code']}   |   Generated: {data['generated_on']}"],
    ], colWidths=[520])
    banner.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#1E3A8A')),
        ('TEXTCOLOR', (0, 0), (-1, -1), colors.white),
        ('FONTNAME', (0, 0), (0, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (0, 0), 13),
        ('FONTSIZE', (0, 1), (0, 1), 8.5),
        ('TOPPADDING', (0, 0), (-1, -1), 7),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 7),
        ('LEFTPADDING', (0, 0), (-1, -1), 10),
    ]))
    story.append(banner)
    story.append(Spacer(1, 10))
    story.append(Paragraph(_xml_escape_pdf(data['verdict']), styles['Normal']))
    story.append(Spacer(1, 10))

    kpi_rows = [
        ['Financial Summary Metric', 'Amount / Value', 'Notes'],
        ['Total Income', fmt_m(data['total_income']), NOTE_TRANSFERS_EXCLUDED],
        ['Total Expenses', fmt_m(data['total_expense']), NOTE_TRANSFERS_EXCLUDED],
        ['Net Savings / Profit', fmt_m(data['net_savings']), f"{data['savings_rate']}% savings rate"],
        ['Essential / Operating Outflows', fmt_m(data['essential']), 'Core fixed & need categories'],
        ['Discretionary / Lifestyle Outflows', fmt_m(data['discretionary']), 'Variable lifestyle spending'],
        ['Savings & Goal Outflows', fmt_m(data['savings_outflows']), 'SIPs & goal deposits'],
    ]
    story.append(_make_pdf_table(kpi_rows, [210, 130, 180]))
    story.append(Spacer(1, 12))


def _append_pdf_health_and_budgets(story, data, styles):
    from reportlab.platypus import Paragraph, Spacer

    def fmt_m(val):
        return _format_pdf_money(val, data['curr_code'], data['curr_sym'])

    ov = data['health']['overall']
    cib = data['health']['cibil']
    cib_str = f"{cib['score']} / 900 ({cib['band_label']})" if cib['has_data'] else LBL_NO_DATA_YET

    story.append(Paragraph(
        f"<b>Financial Health &amp; CIBIL Snapshot</b> — Overall: {ov['score']}/100 (Grade {_xml_escape_pdf(ov['grade'])}) | CIBIL: {_xml_escape_pdf(cib_str)}",
        styles['Heading3']
    ))
    pillar_rows = [['Health Pillar', 'Points Earned', 'Max Points', 'Completion']]
    for p in ov['pillars']:
        pillar_rows.append([p['name'], str(p['points']), str(p['max_points']), f"{p['pct']}%"])
    story.append(_make_pdf_table(pillar_rows, [210, 100, 100, 110]))
    story.append(Spacer(1, 12))

    story.append(Paragraph('<b>Top Expense Categories &amp; Live Budget Status</b>', styles['Heading3']))
    cat_rows = [['Expense Category', 'Spent', 'Share of Spending']]
    for c in data['top_cats'][:8]:
        cat_rows.append([c['name'][:45], fmt_m(c['amount']), f"{c['pct']}%"])
    if len(cat_rows) == 1:
        cat_rows.append(['No expenses recorded in this period.', fmt_m(0.0), '0.0%'])
    story.append(_make_pdf_table(cat_rows, [260, 140, 120]))
    story.append(Spacer(1, 8))

    bud_rows = [['Budget Category', 'Period', 'Spent', 'Limit', 'Status']]
    for b in data['live_budgets'][:10]:
        bud_rows.append([b['name'][:34], b['period'], fmt_m(b['spent']), fmt_m(b['allocated']), f"{b['status']} ({b['percentage']}%)"])
    if len(bud_rows) == 1:
        bud_rows.append(['No budgets configured yet.', '-', fmt_m(0.0), fmt_m(0.0), '-'])
    story.append(_make_pdf_table(bud_rows, [160, 65, 95, 95, 105]))
    story.append(Spacer(1, 12))


def _append_pdf_wealth_and_goals(story, data, styles):
    from reportlab.platypus import Paragraph, Spacer

    def fmt_m(val):
        return _format_pdf_money(val, data['curr_code'], data['curr_sym'])

    story.append(Paragraph(
        f"<b>Portfolio &amp; Savings Goals Summary</b> — Portfolio: {_xml_escape_pdf(fmt_m(data['port_val']))} ({data['port_pct']:+.2f}%) | Outstanding Debt: {_xml_escape_pdf(fmt_m(data['total_debt']))}",
        styles['Heading3']
    ))
    inv_rows = [['Holding', 'Type', 'Invested', LBL_CURRENT_VALUE, 'Return']]
    for inv in data['investments'][:8]:
        inv_rows.append([inv.asset_name[:32], inv.asset_type, fmt_m(inv.invested_value), fmt_m(inv.current_value), f"{inv.return_pct:+.1f}%"])
    if len(inv_rows) == 1:
        inv_rows.append(['No investments recorded yet.', '-', fmt_m(0.0), fmt_m(0.0), '0.0%'])
    story.append(_make_pdf_table(inv_rows, [175, 85, 95, 95, 70]))
    story.append(Spacer(1, 8))

    goal_rows = [['Savings Goal', 'Saved', 'Target', 'Progress', 'Status']]
    for g in data['goals'][:8]:
        goal_rows.append([g.goal_name[:34], fmt_m(g.current_amount), fmt_m(g.target_amount), f"{g.progress_pct}%", g.computed_status])
    if len(goal_rows) == 1:
        goal_rows.append(['No savings goals added yet.', fmt_m(0.0), fmt_m(0.0), '0.0%', '-'])
    story.append(_make_pdf_table(goal_rows, [175, 95, 95, 70, 85]))


@app.route('/export/report-pdf')
@login_required
def export_report_pdf():
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate

    data = _collect_export_report_data(current_user)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=46, rightMargin=46, topMargin=36, bottomMargin=36)
    styles = getSampleStyleSheet()
    story = []
    _append_pdf_header_and_summary(story, data, styles)
    _append_pdf_health_and_budgets(story, data, styles)
    _append_pdf_wealth_and_goals(story, data, styles)
    doc.build(story)

    buf.seek(0)
    filename = _safe_report_filename('pdf', current_user, data['scope'])
    return Response(
        buf.getvalue(),
        mimetype='application/pdf',
        headers={'Content-Disposition': f'attachment; filename={filename}'}
    )


# ==========================================================================
# Small Everyday Expenses, No-Login Quick Capture (/q/<token>) & Receipt OCR
# ==========================================================================

quick_capture_attempts = {}
QUICK_RATE_MAX = 20
QUICK_RATE_WINDOW_SEC = 60

KNOWN_RECEIPT_MERCHANTS = (
    ('starbucks coffee', 'Starbucks Coffee'),
    ('starbucks', 'Starbucks'),
    ('third wave', 'Third Wave Coffee'),
    ('blue tokai', 'Blue Tokai Coffee'),
    ('cafe coffee day', 'Cafe Coffee Day'),
    ('ccd', 'Cafe Coffee Day'),
    ('zara india', 'Zara India'),
    ('zara', 'Zara'),
    ('h&m', 'H&M'),
    ('amazon', 'Amazon'),
    ('flipkart', 'Flipkart'),
    ('myntra', 'Myntra'),
    ('ajio', 'Ajio'),
    ('nykaa', 'Nykaa'),
    ('zomato', 'Zomato'),
    ('swiggy', 'Swiggy'),
    ('mcdonald', "McDonald's"),
    ('domino', "Domino's Pizza"),
    ('kfc', 'KFC'),
    ('dmart', 'DMart'),
    ('blinkit', 'Blinkit'),
    ('zepto', 'Zepto'),
    ('instamart', 'Swiggy Instamart'),
    ('bigbasket', 'BigBasket'),
    ('uber', 'Uber'),
    ('ola', 'Ola'),
    ('rapido', 'Rapido'),
    ('walmart', 'Walmart'),
    ('costco', 'Costco'),
    ('target', 'Target'),
    ('whole foods', 'Whole Foods'),
)
RECEIPT_TOTAL_KEYWORDS = (
    'grand total', 'net payable', 'total payable', 'amount paid',
    'paid successfully', 'bill total', 'final total', 'total amount',
    'paid to', 'total'
)
RECEIPT_HEADER_SKIP = (
    'tax invoice', 'invoice', 'receipt', 'cash memo', 'bill no', 'date',
    'time', 'gstin', 'gst', 'welcome', 'thank you', 'paid successfully',
    'payment successful', 'transaction id', 'utr', 'order id'
)
RECEIPT_UPI_HINTS = ('gpay', 'google pay', 'phonepe', 'paytm', 'upi', 'utr', 'bhim')
RECEIPT_CARD_HINTS = ('visa', 'mastercard', 'amex', 'rupay', 'credit card', 'debit card', 'card')


def _lookup_quick_token_user(token):
    cleaned = (token or '').strip()
    if not cleaned or len(cleaned) < 16:
        return None
    return User.query.filter_by(quick_capture_token=cleaned).first()


def _is_quick_capture_rate_limited(ip_addr, token):
    key = f'{ip_addr}:{token}'
    now_ts = time.time()
    recent = [ts for ts in quick_capture_attempts.get(key, []) if (now_ts - ts) < QUICK_RATE_WINDOW_SEC]
    if len(recent) >= QUICK_RATE_MAX:
        quick_capture_attempts[key] = recent
        return True
    recent.append(now_ts)
    quick_capture_attempts[key] = recent
    return False


def _format_money_for_user(amount, user):
    val = float(amount or 0.0)
    code = (user.currency if user and user.currency else 'INR')
    sym = CURRENCIES.get(code, {'symbol': code})['symbol']
    return f'-{sym}{abs(val):,.2f}' if val < 0 else f'{sym}{abs(val):,.2f}'


def _build_quick_spend_presets(currency_code):
    code = (currency_code or 'INR').upper()
    if code == 'INR':
        amounts = (150.0, 250.0, 80.0, 120.0, 999.0, 500.0)
    elif code in ('JPY', 'KRW'):
        amounts = (500.0, 1000.0, 300.0, 800.0, 3000.0, 2000.0)
    else:
        amounts = (5.0, 15.0, 4.0, 12.0, 40.0, 25.0)
    return [
        {'label': 'Coffee', 'title': 'Coffee & Cafe', 'category': CAT_CAFE_COFFEE, 'amount': amounts[0], 'mode': 'UPI'},
        {'label': 'Lunch', 'title': 'Quick Lunch', 'category': CAT_FOOD_DINING, 'amount': amounts[1], 'mode': 'UPI'},
        {'label': 'Snacks', 'title': 'Snacks & Tea', 'category': CAT_SNACKS_STREET, 'amount': amounts[2], 'mode': 'UPI'},
        {'label': 'Auto/Cab', 'title': 'Auto / Cab Ride', 'category': CAT_LOCAL_COMMUTE, 'amount': amounts[3], 'mode': 'UPI'},
        {'label': 'Shopping', 'title': 'Everyday Shopping', 'category': 'Shopping', 'amount': amounts[4], 'mode': PAY_CREDIT_CARD},
        {'label': 'Groceries', 'title': 'Quick Groceries', 'category': 'Groceries', 'amount': amounts[5], 'mode': 'UPI'},
    ]


_ACCOUNT_UNSPECIFIED = object()
RECEIPT_CURRENCY_MAP = {
    '₹': 'INR',
    'rs': 'INR',
    'rs.': 'INR',
    'inr': 'INR',
    '$': 'USD',
    'usd': 'USD',
    '€': 'EUR',
    'eur': 'EUR',
    '£': 'GBP',
    'gbp': 'GBP',
}


def _receipt_strip_noise(line):
    s = re.sub(r'\b\d{1,4}[-/]\d{1,2}[-/]\d{2,4}\b', ' ', line)
    s = re.sub(r'\b\d{10,}\b', ' ', s)
    s = re.sub(r'\b(?:inv|invoice|order|utr|ref|txn|gstin|bill\s*no)[\s:#-]*[a-z0-9-]+\b', ' ', s, flags=re.I)
    s = re.sub(r'\b\d+(?:\.\d+)?\s*%', ' ', s)
    return s


def _extract_currency_amounts_from_line(cleaned_line):
    found = []
    for m in re.finditer(r'(₹|rs\.?|inr|\$|usd|€|eur|£|gbp)\s*(\d+(?:,\d+)*(?:\.\d{1,2})?)', cleaned_line, flags=re.I):
        curr_code = RECEIPT_CURRENCY_MAP.get(m.group(1).strip().lower())
        val = parse_finite_float(m.group(2).replace(',', ''))
        if val is not None and 0.5 <= val <= 10000000.0:
            found.append((round(val, 2), curr_code))
    return found


def _extract_plain_amounts_from_line(cleaned_line, decimal_only=False):
    pattern = r'\b(\d+(?:,\d+)*\.\d{2})\b' if decimal_only else r'\b(\d+(?:,\d+)*(?:\.\d{1,2})?)\b'
    found = []
    for m in re.finditer(pattern, cleaned_line):
        val = parse_finite_float(m.group(1).replace(',', ''))
        if val is not None and 0.5 <= val <= 10000000.0:
            found.append(round(val, 2))
    return found


def _find_total_keyword_amount(lines):
    for kw in RECEIPT_TOTAL_KEYWORDS:
        for line in reversed(lines):
            low = line.lower()
            if kw not in low or (kw == 'total' and 'sub' in low):
                continue
            cleaned = _receipt_strip_noise(line)
            curr_vals = _extract_currency_amounts_from_line(cleaned)
            if curr_vals:
                return curr_vals[-1]
            plain_vals = _extract_plain_amounts_from_line(cleaned)
            if plain_vals:
                return plain_vals[-1], None
    return None, None


def _receipt_extract_amount(lines):
    kw_amount, kw_currency = _find_total_keyword_amount(lines)
    if kw_amount is not None:
        return kw_amount, kw_currency, True

    curr_vals = []
    for line in lines:
        curr_vals.extend(_extract_currency_amounts_from_line(_receipt_strip_noise(line)))
    if curr_vals:
        best_amt, best_curr = max(curr_vals, key=lambda pair: pair[0])
        return best_amt, best_curr, False

    dec_vals = []
    for line in lines:
        dec_vals.extend(_extract_plain_amounts_from_line(_receipt_strip_noise(line), decimal_only=True))
    if dec_vals:
        return max(dec_vals), None, False
    return None, None, False


def _receipt_extract_merchant(lines, full_text):
    low = full_text.lower()
    for needle, display_name in KNOWN_RECEIPT_MERCHANTS:
        if needle in low:
            return display_name, True

    paid_to_m = re.search(r'\bpaid\s+to\s+([a-z][a-z0-9 &\'-]{1,40})', full_text, flags=re.I)
    if paid_to_m:
        cand = re.sub(r'\b(?:via|using|on|at|rs|inr|upi)\b.*$', '', paid_to_m.group(1), flags=re.I).strip()
        if len(cand) >= 2:
            return cand.title()[:80], True

    for line in lines[:5]:
        cleaned = re.sub(r'[^A-Za-z0-9 &\'-]+', ' ', line).strip()
        low_c = cleaned.lower()
        alpha_count = sum(1 for ch in cleaned if ch.isalpha())
        if alpha_count >= 3 and not any(sk in low_c for sk in RECEIPT_HEADER_SKIP):
            return cleaned[:80], True
    return 'Receipt Purchase', False


def _receipt_extract_category(full_text, user):
    low = full_text.lower()
    if user is not None:
        budget_names = [b.name.strip() for b in user.budgets if b.name and b.name.strip()]
        matched_budget = _match_user_category(low, budget_names)
        if matched_budget:
            return matched_budget
    for cat, keywords in CSV_EXPENSE_CATEGORY_RULES:
        if any(k in low for k in keywords):
            return cat
    return 'Other'


def _receipt_extract_payment_mode(low_text):
    if any(k in low_text for k in RECEIPT_UPI_HINTS):
        return 'UPI'
    if any(k in low_text for k in RECEIPT_CARD_HINTS):
        return PAY_CREDIT_CARD
    if any(k in low_text for k in ('bank transfer', 'neft', 'imps', 'rtgs', 'netbanking')):
        return PAY_BANK_TRANSFER
    if 'cash' in low_text:
        return 'Cash'
    return 'UPI'


def _receipt_extract_date(full_text):
    today = datetime.now().date()
    earliest = today - timedelta(days=730)
    patterns = (
        (r'\b(\d{4}-\d{2}-\d{2})\b', ('%Y-%m-%d',)),
        (r'\b(\d{1,2}/\d{1,2}/\d{4})\b', ('%d/%m/%Y', '%m/%d/%Y')),
        (r'\b(\d{1,2}-\d{1,2}-\d{4})\b', ('%d-%m-%Y', '%m-%d-%Y')),
        (r'\b(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})\b', ('%d %b %Y', '%d %B %Y')),
    )
    for regex, fmts in patterns:
        m = re.search(regex, full_text)
        if not m:
            continue
        for fmt in fmts:
            try:
                parsed_dt = datetime.strptime(m.group(1), fmt).date()
                if earliest <= parsed_dt <= today:
                    return parsed_dt.strftime('%Y-%m-%d')
            except ValueError:
                continue
    return today.strftime('%Y-%m-%d')


def parse_receipt_text(ocr_text, user=None):
    raw = (ocr_text or '').strip()
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    today_str = datetime.now().strftime('%Y-%m-%d')
    if not lines:
        return {
            'amount': None,
            'currency': None,
            'currency_mismatch': False,
            'title': 'Receipt Purchase',
            'category': 'Other',
            'payment_mode': 'UPI',
            'date': today_str,
            'confidence': 'low',
        }

    amount, detected_currency, is_strong_amount = _receipt_extract_amount(lines)
    title, matched_merchant = _receipt_extract_merchant(lines, raw)
    category = _receipt_extract_category(raw, user)
    payment_mode = _receipt_extract_payment_mode(raw.lower())
    date_val = _receipt_extract_date(raw)

    user_currency = (user.currency or 'INR').upper() if user is not None else None
    currency_mismatch = bool(detected_currency and user_currency and detected_currency != user_currency)

    if amount is None or amount <= 0:
        confidence = 'low'
    elif is_strong_amount and (matched_merchant or category != 'Other') and not currency_mismatch:
        confidence = 'high'
    else:
        confidence = 'medium'

    return {
        'amount': amount,
        'currency': detected_currency,
        'currency_mismatch': currency_mismatch,
        'title': title,
        'category': category,
        'payment_mode': payment_mode,
        'date': date_val,
        'confidence': confidence,
    }


def _starter_monthly_budget_limit(amount, currency_code):
    if (currency_code or 'INR').upper() == 'INR':
        return float(max(round(amount * 5.0, -2), 2000.0))
    return float(max(round(amount * 5.0, -1), 100.0))


def _sync_or_autocreate_quick_budget(user, category, amount, flash_alerts=False):
    norm = category.strip().lower()
    matched = BudgetCategory.query.filter(
        BudgetCategory.user_id == user.id,
        BudgetCategory.period == 'Monthly',
        func.trim(func.lower(BudgetCategory.name)) == norm
    ).first()

    auto_created = False
    if not matched and _is_alert_enabled(user.auto_budget_small_expenses):
        starter = _starter_monthly_budget_limit(amount, user.currency)
        matched = BudgetCategory(
            user_id=user.id,
            name=category[:100],
            allocated=starter,
            spent=0.0,
            period='Monthly',
            alert_threshold=80
        )
        db.session.add(matched)
        db.session.flush()
        auto_created = True

    sync_budget_spent_cache(user.id, category)
    if not matched:
        return None

    keys = get_period_keys()
    live_spent = compute_budget_spent(user.id, matched, keys['current_month_key'], keys['current_year_key'], keys['today_str'])
    matched.spent = live_spent
    item = build_live_budget_item(matched, live_spent)

    if item['is_alert']:
        kind = 'over' if item['is_over'] else 'warn'
        dkey = f"budget-{kind}-{item['id']}-{keys['current_month_key']}"
        if item['is_over']:
            over_by = round(item['spent'] - item['allocated'], 2)
            msg = f"Budget Alert: You exceeded your \"{item['name']}\" budget by {_format_money_for_user(over_by, user)} ({item['percentage']}% used)!"
            _upsert_notification(user.id, dkey, 'budget', 'danger', f"Budget Exceeded: {item['name']}", msg, '/budgets', force_unread=True)
            if flash_alerts:
                flash(msg, 'danger')
        else:
            msg = f"Budget Warning: \"{item['name']}\" reached {item['percentage']}% ({_format_money_for_user(item['remaining'], user)} left)."
            _upsert_notification(user.id, dkey, 'budget', 'warning', f"Budget Near Limit: {item['name']}", msg, '/budgets', force_unread=True)
            if flash_alerts:
                flash(msg, 'warning')

    return {
        'name': item['name'],
        'spent': item['spent'],
        'allocated': item['allocated'],
        'remaining': item['remaining'],
        'percentage': item['percentage'],
        'status': item['status'],
        'status_class': item['status_class'],
        'auto_created': auto_created,
    }


def _parse_quick_account_param(mapping, key='account_id'):
    if key not in mapping or mapping.get(key) is None:
        return _ACCOUNT_UNSPECIFIED
    raw = str(mapping.get(key)).strip()
    if raw == '':
        return None
    return _parse_optional_int(raw)


def _resolve_quick_expense_account(user, account_id):
    target_acc_id = user.default_quick_account_id if account_id is _ACCOUNT_UNSPECIFIED else account_id
    if not target_acc_id:
        return None
    return Account.query.filter_by(id=target_acc_id, user_id=user.id).first()


def _deduct_quick_account_atomic(user_id, linked_acc, amount):
    if not linked_acc:
        return None, None
    query = db.session.query(Account).filter(
        Account.id == linked_acc.id,
        Account.user_id == user_id
    )
    if linked_acc.account_type != PAY_CREDIT_CARD:
        query = query.filter(Account.balance >= amount)
    updated = query.update(
        {Account.balance: func.round(Account.balance - amount, 2)},
        synchronize_session=False
    )
    if updated == 0:
        return None, f'Insufficient balance in {linked_acc.name} — saved expense without deducting account balance.'
    db.session.expire(linked_acc)
    return linked_acc.id, None


def _build_quick_commit_response(user, txn, budget_info, account_warning, is_public, duplicate_retry=False):
    txn_dict = {
        'id': txn.id,
        'title': txn.title,
        'category': txn.category,
        'amount': txn.amount,
        'formatted_amount': _format_money_for_user(txn.amount, user),
        'payment_mode': txn.payment_mode,
        'date': txn.date,
    }
    if is_public:
        return {
            'saved': True,
            'duplicate_retry': duplicate_retry,
            'confirmation': 'Expense recorded to your ledger.',
            'transaction': txn_dict,
        }
    return {
        'saved': True,
        'duplicate_retry': duplicate_retry,
        'account_warning': account_warning,
        'transaction': txn_dict,
        'budget': budget_info,
    }


def _build_idempotency_key(user_id, capture_id):
    cleaned = (capture_id or '').strip()
    if not cleaned:
        return None
    safe_part = re.sub(r'[^A-Za-z0-9_-]+', '', cleaned)[:64]
    return f'u{user_id}:{safe_part}' if safe_part else None


def _lookup_idempotent_txn(user_id, idem_key):
    if not idem_key:
        return None
    return Transaction.query.filter_by(user_id=user_id, idempotency_key=idem_key).first()


def _normalize_quick_expense_fields(parsed_data):
    raw_date = (parsed_data.get('date') or '').strip()
    date_val = raw_date if validate_iso_date(raw_date) else datetime.now().strftime('%Y-%m-%d')
    return {
        'title': (parsed_data.get('title') or '').strip()[:150] or 'Quick Expense',
        'category': (parsed_data.get('category') or '').strip()[:80] or 'Other',
        'payment_mode': (parsed_data.get('payment_mode') or 'UPI').strip()[:50] or 'UPI',
        'date': date_val,
        'notes': (parsed_data.get('notes') or 'Logged via Quick Capture').strip()[:250],
    }


def _commit_quick_expense(
    user,
    parsed_data,
    account_id=_ACCOUNT_UNSPECIFIED,
    flash_alerts=False,
    is_public=False,
    capture_id=None
):
    amount = parse_finite_float(parsed_data.get('amount'))
    if amount is None or amount <= 0:
        return {'saved': False, 'error': 'Expense amount must be greater than zero.'}

    idem_key = _build_idempotency_key(user.id, capture_id)
    existing = _lookup_idempotent_txn(user.id, idem_key)
    if existing:
        return _build_quick_commit_response(user, existing, None, None, is_public, duplicate_retry=True)

    amount = round(amount, 2)
    fields = _normalize_quick_expense_fields(parsed_data)
    linked_acc = _resolve_quick_expense_account(user, account_id)
    applied_acc_id, account_warning = _deduct_quick_account_atomic(user.id, linked_acc, amount)

    txn = Transaction(
        user_id=user.id,
        account_id=applied_acc_id,
        idempotency_key=idem_key,
        title=fields['title'],
        category=fields['category'],
        amount=amount,
        txn_type='expense',
        payment_mode=fields['payment_mode'],
        date=fields['date'],
        status='Completed',
        notes=fields['notes']
    )
    try:
        db.session.add(txn)
        db.session.flush()
        budget_info = _sync_or_autocreate_quick_budget(
            user, fields['category'], amount, flash_alerts=(flash_alerts and not is_public)
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing = _lookup_idempotent_txn(user.id, idem_key)
        if existing:
            return _build_quick_commit_response(user, existing, None, None, is_public, duplicate_retry=True)
        return {'saved': False, 'error': 'Unable to save expense due to a concurrent update.'}

    return _build_quick_commit_response(user, txn, budget_info, account_warning, is_public)


def _build_scan_review_reason(parsed, user):
    if parsed.get('currency_mismatch'):
        return (
            f"Receipt currency ({parsed.get('currency')}) differs from your account currency "
            f"({user.currency or 'INR'}) — please review and confirm the amount before saving."
        )
    if parsed['confidence'] == 'low':
        return 'Could not detect a clear total amount — please review or enter manually.'
    return 'Please review the scanned fields and tap Save Expense.'


def _handle_receipt_scan_request(user, flash_alerts=False, is_public=False, allow_account_override=True):
    payload = request.get_json(silent=True) if request.is_json else request.form
    payload = payload or {}
    ocr_text = (payload.get('ocr_text') or '').strip()
    auto_raw = payload.get('auto_save', False)
    auto_save = auto_raw if isinstance(auto_raw, bool) else str(auto_raw).strip().lower() in ('1', 'true', 'yes', 'on')
    capture_id = (payload.get('capture_id') or '').strip()
    acc_choice = _parse_quick_account_param(payload) if allow_account_override else _ACCOUNT_UNSPECIFIED

    parsed = parse_receipt_text(ocr_text, user)
    if parsed['confidence'] == 'high' and auto_save:
        parsed['notes'] = 'Auto-logged from Receipt / Bill Photo Scan'
        res = _commit_quick_expense(
            user,
            parsed,
            account_id=acc_choice,
            flash_alerts=flash_alerts,
            is_public=is_public,
            capture_id=capture_id
        )
        res['parsed'] = parsed
        return jsonify(res), 200

    return jsonify({'saved': False, 'parsed': parsed, 'reason': _build_scan_review_reason(parsed, user)}), 200


@app.route('/quick-add')
@login_required
def quick_add_page():
    accounts_list = Account.query.filter_by(user_id=current_user.id).order_by(Account.name.asc()).all()
    presets = _build_quick_spend_presets(current_user.currency or 'INR')
    return render_template(
        'quick_add.html',
        active_page='quick_add',
        page_title='Quick Add & Receipt Scan',
        accounts=accounts_list,
        presets=presets,
        default_account_id=current_user.default_quick_account_id,
        today_str=datetime.now().strftime('%Y-%m-%d')
    )


@app.route('/quick-add/save', methods=['POST'])
@login_required
def quick_add_save():
    acc_choice = _parse_quick_account_param(request.form)
    parsed = {
        'title': request.form.get('title', '').strip(),
        'category': request.form.get('category', '').strip(),
        'amount': request.form.get('amount', '').strip(),
        'payment_mode': request.form.get('payment_mode', 'UPI').strip(),
        'date': request.form.get('date', datetime.now().strftime('%Y-%m-%d')).strip(),
        'notes': request.form.get('notes', 'Logged via Quick Add').strip(),
    }
    res = _commit_quick_expense(current_user, parsed, account_id=acc_choice, flash_alerts=True, is_public=False)
    if not res.get('saved'):
        flash(res.get('error') or 'Unable to save quick expense.', 'danger')
    else:
        txn = res['transaction']
        budget_note = ''
        if res.get('budget') and res['budget'].get('auto_created'):
            budget_note = f" (Started monthly budget for {res['budget']['name']})"
        flash(f"Saved {txn['title']} — {txn['formatted_amount']} under {txn['category']}{budget_note}.", 'success')
        if res.get('account_warning'):
            flash(res['account_warning'], 'warning')

    next_target = request.form.get('next', '').strip()
    if is_safe_redirect_url(next_target):
        return redirect(next_target)
    return redirect(url_for('quick_add_page'))


@app.route('/scan-receipt', methods=['POST'])
@login_required
def scan_receipt():
    return _handle_receipt_scan_request(current_user, flash_alerts=False, is_public=False, allow_account_override=True)


def _render_public_quick_page(token_user, token, result=None, error_msg=None):
    code = token_user.currency or 'INR'
    sym = CURRENCIES.get(code, {'symbol': code})['symbol']
    categories = list(DEFAULT_EXPENSE_CATEGORIES)
    presets = _build_quick_spend_presets(code)
    return render_template(
        'quick_capture_public.html',
        token=token,
        owner_first_name=(token_user.fullname or 'FinAxis').split()[0],
        user_theme=token_user.theme or 'light',
        currency_code=code,
        currency_symbol=sym,
        categories=categories,
        presets=presets,
        today_str=datetime.now().strftime('%Y-%m-%d'),
        result=result,
        error_msg=error_msg,
        format_user_money=lambda v: _format_money_for_user(v, token_user)
    )


@app.route('/q/<token>', methods=['GET'])
def quick_capture_public_page(token):
    token_user = _lookup_quick_token_user(token)
    if not token_user:
        return (HTTP_NOT_FOUND, 404)
    return _render_public_quick_page(token_user, token)


@app.route('/q/<token>/add', methods=['POST'])
def quick_capture_public_add(token):
    token_user = _lookup_quick_token_user(token)
    if not token_user:
        return (HTTP_NOT_FOUND, 404)
    if _is_quick_capture_rate_limited(request.remote_addr or 'local', token):
        return ('Too Many Requests', 429)

    parsed = {
        'title': request.form.get('title', '').strip(),
        'category': request.form.get('category', '').strip(),
        'amount': request.form.get('amount', '').strip(),
        'payment_mode': request.form.get('payment_mode', 'UPI').strip(),
        'date': request.form.get('date', datetime.now().strftime('%Y-%m-%d')).strip(),
        'notes': request.form.get('notes', 'Logged via Quick Capture Link').strip(),
    }
    capture_id = request.form.get('capture_id', '').strip()
    res = _commit_quick_expense(
        token_user,
        parsed,
        account_id=_ACCOUNT_UNSPECIFIED,
        flash_alerts=False,
        is_public=True,
        capture_id=capture_id
    )
    if not res.get('saved'):
        return _render_public_quick_page(token_user, token, result=None, error_msg=res.get('error')), 400
    return _render_public_quick_page(token_user, token, result=res, error_msg=None), 200


@app.route('/q/<token>/scan', methods=['POST'])
def quick_capture_public_scan(token):
    token_user = _lookup_quick_token_user(token)
    if not token_user:
        return jsonify({'saved': False, 'error': HTTP_NOT_FOUND}), 404
    if _is_quick_capture_rate_limited(request.remote_addr or 'local', token):
        return jsonify({'saved': False, 'error': 'Rate limit exceeded. Please wait a minute.'}), 429
    return _handle_receipt_scan_request(token_user, flash_alerts=False, is_public=True, allow_account_override=False)


def _bootstrap_app_database():
    with app.app_context():
        db.create_all()
        ensure_schema_migrations()
        init_seed_demo_accounts()


if not os.environ.get('FINAXIS_SKIP_BOOT'):
    try:
        _bootstrap_app_database()
    except Exception:
        pass


if __name__ == '__main__':
    _bootstrap_app_database()
    debug_mode = os.environ.get('FLASK_DEBUG', '0').strip().lower() in ('1', 'true', 'yes')
    port = int(os.environ.get('PORT', '5000'))
    print(" * FinAxis Platform Initialized (Multi-Currency & Multi-Month Seeded).")
    app.run(debug=debug_mode, port=port)
