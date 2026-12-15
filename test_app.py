import os
import sys
import re
import glob
import shutil
import subprocess
import tempfile
import io
import json
import time
import html as html_lib
from unittest.mock import patch
from datetime import datetime, timedelta
from sqlalchemy import text
from werkzeug.security import generate_password_hash
from app import (
    app, db, init_seed_demo_accounts, compute_budget_spent,
    compute_all_budget_spends, CURRENCIES, get_period_keys, send_email_optional,
    parse_receipt_text, _commit_quick_expense
)
from models import (
    User, Investment, PortfolioHistory, Goal, GoalTransaction, Account,
    Transaction, BudgetCategory, Notification, RecurringBill, Loan, FxRateCache
)


def _fmt_curr(amount, currency_code):
    sym = CURRENCIES.get(currency_code, {'symbol': currency_code})['symbol']
    return f"-{sym}{abs(amount):,.2f}" if amount < 0 else f"{sym}{abs(amount):,.2f}"

def test_fintech_platform():
    with app.app_context():
        db.create_all()
        init_seed_demo_accounts()

        admin = User.query.filter_by(email='admin@finance.com').first()
        assert admin is not None
        assert len(admin.investments) >= 6
        assert len(admin.goals) >= 4
        assert len(admin.portfolio_history) >= 6

        user = User.query.filter_by(email='user@personal.com').first()
        assert user is not None
        assert user.currency == 'USD'
        assert len(user.investments) >= 6
        assert len(user.goals) >= 4

    with app.test_client() as client:
        resp = client.get('/login')
        assert resp.status_code == 200
        match = re.search(r'name="csrf_token"\s+value="([^"]+)"', resp.get_data(as_text=True))
        assert match is not None
        csrf_token = match.group(1)

        login_resp = client.post('/login', data={
            'csrf_token': csrf_token,
            'email': 'user@personal.com',
            'password': 'user123',
            'role': 'user'
        }, follow_redirects=True)
        assert login_resp.status_code == 200
        assert 'Elena Rostova' in login_resp.get_data(as_text=True)

        inv_resp = client.get('/investments')
        assert inv_resp.status_code == 200
        inv_html = inv_resp.get_data(as_text=True)
        assert '$' in inv_html
        assert 'Total Portfolio Value' in inv_html

        for tab in ['holdings', 'transactions', 'allocation', 'performance', 'planner']:
            r = client.get(f'/investments?tab={tab}')
            assert r.status_code == 200
            html = r.get_data(as_text=True)
            assert '$' in html
            if tab == 'planner':
                assert 'Investment Return Calculator' in html
                assert 'How This Helps Your Goal' in html
                assert 'Your Step-by-Step Investment Plan' in html
            if tab == 'holdings':
                assert 'Est. 1-Yr Projection' in html

        csv_resp = client.get('/export/investments-csv')
        assert csv_resp.status_code == 200
        assert 'text/csv' in csv_resp.content_type

        goals_resp = client.get('/goals')
        assert goals_resp.status_code == 200
        goals_html = goals_resp.get_data(as_text=True)
        assert 'Active Goals' in goals_html
        assert 'Plan a Goal / Purchase' in goals_html
        assert 'Create This Goal Now' in goals_html
        assert '$' in goals_html

        health_resp = client.get('/health')
        assert health_resp.status_code == 200
        health_html = health_resp.get_data(as_text=True)
        assert 'Overall Financial Health Score' in health_html
        assert 'healthPillarsChart' in health_html
        assert 'Grade ' in health_html
        assert 'CIBIL Credit Score' in health_html
        assert 'Saving Score' in health_html
        assert 'Investment Score' in health_html
        assert 'cibilGaugeChart' in health_html
        assert 'cibilTrendChart' in health_html

        h_csrf_match = re.search(r'name="csrf_token"\s+value="([^"]+)"', health_html)
        assert h_csrf_match is not None
        h_csrf = h_csrf_match.group(1)

        bad_cibil = client.post('/health/cibil', data={
            'csrf_token': h_csrf,
            'cibil_score': '999'
        }, follow_redirects=True)
        assert bad_cibil.status_code == 200
        assert 'between 300 and 900' in bad_cibil.get_data(as_text=True)

        set_cibil = client.post('/health/cibil', data={
            'csrf_token': h_csrf,
            'cibil_score': '785'
        }, follow_redirects=True)
        assert set_cibil.status_code == 200
        set_html = set_cibil.get_data(as_text=True)
        assert '785' in set_html
        assert 'Your Real Score' in set_html

        reset_cibil = client.post('/health/cibil', data={
            'csrf_token': h_csrf,
            'action': 'reset',
            'cibil_score': ''
        }, follow_redirects=True)
        assert reset_cibil.status_code == 200
        assert 'FinAxis Estimate' in reset_cibil.get_data(as_text=True)

        dash_resp = client.get('/dashboard')
        assert dash_resp.status_code == 200
        dash_html = dash_resp.get_data(as_text=True)
        assert 'Your FinAxis Money Scores' in dash_html
        assert 'Overall Health' in dash_html
        assert 'FinSight' not in dash_html

        rep_resp = client.get('/reports')
        assert rep_resp.status_code == 200
        rep_html = rep_resp.get_data(as_text=True)
        assert 'Easy Monthly Money Report' in rep_html
        assert 'Monthly Verdict' in rep_html

        # Milestone 3: Smart Insights & Apply Budget
        ins_resp = client.get('/insights')
        assert ins_resp.status_code == 200
        ins_html = ins_resp.get_data(as_text=True)
        assert 'Peak Spending Day' in ins_html
        assert 'dowSpendingChart' in ins_html
        assert 'needsWantsChart' in ins_html
        assert '50 / 30 / 20 Money Split' in ins_html
        assert 'Detected Recurring' in ins_html
        assert 'Personalized Budget Recommendations' in ins_html
        assert 'Payment Mode Insights' in ins_html

        apply_resp = client.post('/insights/apply-budget', data={
            'csrf_token': h_csrf,
            'name': '__TEST_SMART_BUDGET__',
            'allocated': '2500',
            'period': 'Monthly',
            'alert_threshold': '80'
        }, follow_redirects=True)
        assert apply_resp.status_code == 200
        assert '__TEST_SMART_BUDGET__' in apply_resp.get_data(as_text=True)
        with app.app_context():
            u = User.query.filter_by(email='user@personal.com').first()
            nb = BudgetCategory.query.filter_by(user_id=u.id, name='__TEST_SMART_BUDGET__').first()
            assert nb is not None
            assert nb.allocated == 2500.0
            assert nb.spent == compute_budget_spent(u.id, nb)
            nb_id = nb.id

        # Update existing recommended budget
        upd_resp = client.post('/insights/apply-budget', data={
            'csrf_token': h_csrf,
            'name': '__TEST_SMART_BUDGET__',
            'allocated': '3000',
            'period': 'Monthly',
            'alert_threshold': '85'
        }, follow_redirects=True)
        assert upd_resp.status_code == 200
        with app.app_context():
            nb = db.session.get(BudgetCategory, nb_id)
            assert nb is not None
            assert nb.allocated == 3000.0
            assert nb.alert_threshold == 85
            db.session.delete(nb)
            db.session.commit()

        # Milestone 3: Notification Center & User Isolation & Alert Preferences
        with app.app_context():
            u = User.query.filter_by(email='user@personal.com').first()
            admin = User.query.filter_by(email='admin@finance.com').first()
            test_n = Notification(
                user_id=u.id,
                dedup_key='__test_notif_m3__',
                category='anomaly',
                severity='warning',
                title='Test Spending Spike',
                message='Test anomaly alert for automated verification.',
                action_url='/insights',
                is_read=False
            )
            other_n = Notification(
                user_id=admin.id,
                dedup_key='__test_other_user_notif__',
                category='budget',
                severity='danger',
                title='Admin Private Alert',
                message='Should not be accessible by Elena.',
                action_url='/budgets',
                is_read=False
            )
            db.session.add_all([test_n, other_n])
            db.session.commit()
            test_n_id = test_n.id
            other_n_id = other_n.id

        for flt in ['all', 'unread', 'critical', 'budget', 'anomaly', 'goal', 'investment']:
            nr = client.get(f'/notifications?filter={flt}')
            assert nr.status_code == 200
        notif_html = client.get('/notifications?filter=anomaly').get_data(as_text=True)
        assert 'Test Spending Spike' in notif_html
        assert 'Admin Private Alert' not in notif_html

        # Isolation check: cannot mark another user's notification read
        iso_resp = client.post(f'/notifications/{other_n_id}/read', data={
            'csrf_token': h_csrf
        }, follow_redirects=True)
        assert iso_resp.status_code == 200
        with app.app_context():
            chk_other = db.session.get(Notification, other_n_id)
            assert chk_other is not None
            assert chk_other.is_read is False

        # Mark own notification read
        mr_resp = client.post(f'/notifications/{test_n_id}/read', data={
            'csrf_token': h_csrf
        }, follow_redirects=True)
        assert mr_resp.status_code == 200
        with app.app_context():
            chk_own = db.session.get(Notification, test_n_id)
            assert chk_own is not None
            assert chk_own.is_read is True

        # Mark all read + clear read
        all_read = client.post('/notifications/mark-all-read', data={'csrf_token': h_csrf}, follow_redirects=True)
        assert all_read.status_code == 200
        clear_read = client.post('/notifications/clear-read', data={'csrf_token': h_csrf}, follow_redirects=True)
        assert clear_read.status_code == 200
        with app.app_context():
            assert db.session.get(Notification, test_n_id) is None
            other_cleanup = db.session.get(Notification, other_n_id)
            if other_cleanup:
                db.session.delete(other_cleanup)
                db.session.commit()

        # Settings alert preferences (POST /settings/alerts)
        alert_off = client.post('/settings/alerts', data={
            'csrf_token': h_csrf,
            'alert_budget_enabled': '1',
            'alert_goal_enabled': '1'
        }, follow_redirects=True)
        assert alert_off.status_code == 200
        assert 'Alert &amp; Notification Preferences' in alert_off.get_data(as_text=True)
        with app.app_context():
            u = User.query.filter_by(email='user@personal.com').first()
            assert u.alert_budget_enabled is True
            assert u.alert_anomaly_enabled is False
            assert u.alert_goal_enabled is True
            assert u.alert_investment_enabled is False

        # Restore all alert preferences to enabled
        alert_on = client.post('/settings/alerts', data={
            'csrf_token': h_csrf,
            'alert_budget_enabled': '1',
            'alert_anomaly_enabled': '1',
            'alert_goal_enabled': '1',
            'alert_investment_enabled': '1'
        }, follow_redirects=True)
        assert alert_on.status_code == 200

        all_routes = [
            '/dashboard', '/expenses', '/income', '/budgets', '/history',
            '/compare', '/compare?preset=last_two', '/insights', '/accounts',
            '/categories', '/reports', '/reports?view=digest', '/settings',
            '/settings?tab=alerts', '/health', '/notifications',
            '/investments?tab=planner', '/goals',
            '/import', '/bills', '/loans', '/copilot', '/tax', '/quick-add'
        ]
        node_bin = shutil.which('node')
        for route in all_routes:
            r = client.get(route)
            assert r.status_code == 200, f'Route {route} returned {r.status_code}'
            html = r.get_data(as_text=True)
            assert 'FinSight' not in html
            if node_bin:
                scripts = re.findall(r'<script\b(?![^>]*\bsrc=)[^>]*>(.*?)</script>', html, re.S | re.I)
                for idx, s in enumerate(scripts):
                    with tempfile.NamedTemporaryFile('w', suffix='.js', delete=False, encoding='utf-8') as tf:
                        tf.write(s)
                        tname = tf.name
                    try:
                        res = subprocess.run([node_bin, '--check', tname], capture_output=True, text=True)
                        assert res.returncode == 0, f'JS syntax error on {route} script #{idx}: {res.stderr}'
                    finally:
                        os.unlink(tname)

        # Verify zero raw Jinja expressions inside <script> tags across all templates
        for tpl_path in glob.glob('templates/*.html'):
            with open(tpl_path, encoding='utf-8') as f:
                src = f.read()
            for m in re.finditer(r'<script\b[^>]*>(.*?)</script>', src, re.S | re.I):
                body = m.group(1)
                assert '{{' not in body, f'Raw Jinja in <script> of {tpl_path}'
                assert '{%' not in body, f'Raw Jinja in <script> of {tpl_path}'

        # Verify real-time Budget Exceeded alert on expense save, then clean up
        with app.app_context():
            u = User.query.filter_by(email='user@personal.com').first()
            b = BudgetCategory.query.filter_by(user_id=u.id, period='Monthly').first()
            assert b is not None
            b_name = b.name
            over_amt = round(b.allocated + 500.0, 2)

        from datetime import datetime
        today_str = datetime.now().strftime('%Y-%m-%d')
        add_resp = client.post('/add-transaction', data={
            'csrf_token': h_csrf,
            'title': '__TEST_BUDGET_OVER__',
            'category': b_name,
            'amount': str(over_amt),
            'txn_type': 'expense',
            'payment_mode': 'UPI',
            'account_id': '',
            'date': today_str,
            'notes': 'Automated test over-budget check'
        }, follow_redirects=True)
        assert add_resp.status_code == 200
        add_html = add_resp.get_data(as_text=True)
        assert 'Budget Alert: You exceeded your' in add_html
        assert 'budget-alert-strip' in add_html

        with app.app_context():
            tmp_txn = Transaction.query.filter_by(title='__TEST_BUDGET_OVER__').first()
            assert tmp_txn is not None
            tmp_id = tmp_txn.id
            u = User.query.filter_by(email='user@personal.com').first()
            over_notif = Notification.query.filter_by(
                user_id=u.id,
                category='budget',
                severity='danger',
                is_read=False
            ).first()
            assert over_notif is not None, 'Expected persisted unread budget-exceeded Notification'
            over_notif_id = over_notif.id

        del_resp = client.post(f'/delete-transaction/{tmp_id}', data={
            'csrf_token': h_csrf
        }, follow_redirects=True)
        assert del_resp.status_code == 200
        with app.app_context():
            n_del = db.session.get(Notification, over_notif_id)
            if n_del:
                db.session.delete(n_del)
                db.session.commit()


def test_monthly_and_yearly_numeric_parity():
    with app.test_client() as client:
        r = client.get('/login')
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', r.get_data(as_text=True)).group(1)
        lr = client.post('/login', data={
            'csrf_token': csrf,
            'email': 'user@personal.com',
            'password': 'user123',
            'role': 'user'
        }, follow_redirects=True)
        assert lr.status_code == 200
        dash_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', lr.get_data(as_text=True)).group(1)

        today_str = datetime.now().strftime('%Y-%m-%d')
        # Add temporary non-zero current-month income & expense so monthly parity is always non-zero
        client.post('/add-transaction', data={
            'csrf_token': dash_csrf,
            'title': '__TEST_PARITY_INC__',
            'category': 'Salary',
            'amount': '4321.50',
            'txn_type': 'income',
            'payment_mode': 'Bank Transfer',
            'account_id': '',
            'date': today_str,
            'notes': 'Parity test income'
        }, follow_redirects=True)
        client.post('/add-transaction', data={
            'csrf_token': dash_csrf,
            'title': '__TEST_PARITY_EXP__',
            'category': 'Groceries',
            'amount': '789.25',
            'txn_type': 'expense',
            'payment_mode': 'UPI',
            'account_id': '',
            'date': today_str,
            'notes': 'Parity test expense'
        }, follow_redirects=True)

        try:
            with app.app_context():
                u = User.query.filter_by(email='user@personal.com').first()
                keys = get_period_keys()
                cutoff = keys['today_str']
                cur_m = keys['current_month_key']
                cur_y = keys['current_year_key']
                actual = [t for t in u.transactions if t.date and t.date <= cutoff]
                m_in = round(sum(t.amount for t in actual if t.txn_type == 'income' and t.date.startswith(cur_m)), 2)
                m_out = round(sum(t.amount for t in actual if t.txn_type == 'expense' and t.date.startswith(cur_m)), 2)
                y_in = round(sum(t.amount for t in actual if t.txn_type == 'income' and t.date.startswith(cur_y)), 2)
                y_out = round(sum(t.amount for t in actual if t.txn_type == 'expense' and t.date.startswith(cur_y)), 2)
                assert m_in > 0
                assert m_out > 0
                assert y_in > 0
                assert y_out > 0
                fm_in = _fmt_curr(m_in, u.currency)
                fm_out = _fmt_curr(m_out, u.currency)
                fy_in = _fmt_curr(y_in, u.currency)
                fy_out = _fmt_curr(y_out, u.currency)

            dash_m = client.get('/dashboard?period=month').get_data(as_text=True)
            dash_y = client.get('/dashboard?period=year').get_data(as_text=True)
            exp_html = client.get('/expenses').get_data(as_text=True)
            inc_html = client.get('/income').get_data(as_text=True)
            bud_m = client.get('/budgets?tab=monthly').get_data(as_text=True)
            bud_y = client.get('/budgets?tab=yearly').get_data(as_text=True)
            hist_html = client.get('/history').get_data(as_text=True)
            rep_m = client.get('/reports?period=month').get_data(as_text=True)
            rep_y = client.get('/reports?period=year').get_data(as_text=True)

            # Monthly parity across every page + sidebar Monthly Overview
            for label, body in [
                ('/dashboard?period=month', dash_m),
                ('/income', inc_html),
                ('/budgets?tab=monthly', bud_m),
                ('/history', hist_html),
                ('/reports?period=month', rep_m),
            ]:
                assert fm_in in body, f'Monthly income {fm_in} missing on {label}'
            for label, body in [
                ('/dashboard?period=month', dash_m),
                ('/expenses', exp_html),
                ('/budgets?tab=monthly', bud_m),
                ('/history', hist_html),
                ('/reports?period=month', rep_m),
            ]:
                assert fm_out in body, f'Monthly expense {fm_out} missing on {label}'

            # Yearly parity across every page
            for label, body in [
                ('/dashboard?period=year', dash_y),
                ('/income', inc_html),
                ('/budgets?tab=yearly', bud_y),
                ('/history', hist_html),
                ('/reports?period=year', rep_y),
            ]:
                assert fy_in in body, f'Yearly income {fy_in} missing on {label}'
            for label, body in [
                ('/dashboard?period=year', dash_y),
                ('/expenses', exp_html),
                ('/budgets?tab=yearly', bud_y),
                ('/history', hist_html),
                ('/reports?period=year', rep_y),
            ]:
                assert fy_out in body, f'Yearly expense {fy_out} missing on {label}'
        finally:
            with app.app_context():
                for title in ('__TEST_PARITY_INC__', '__TEST_PARITY_EXP__'):
                    t_row = Transaction.query.filter_by(title=title).first()
                    if t_row:
                        db.session.delete(t_row)
                db.session.commit()


def test_yearly_budget_live_spend_and_zero_dummy():
    with app.test_client() as client:
        r = client.get('/login')
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', r.get_data(as_text=True)).group(1)
        lr = client.post('/login', data={
            'csrf_token': csrf,
            'email': 'user@personal.com',
            'password': 'user123',
            'role': 'user'
        }, follow_redirects=True)
        assert lr.status_code == 200
        page_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', lr.get_data(as_text=True)).group(1)

        # Create a dedicated Yearly budget
        add_b = client.post('/add-budget', data={
            'csrf_token': page_csrf,
            'name': '__TEST_YEARLY_CAP__',
            'allocated': '2000',
            'period': 'Yearly',
            'alert_threshold': '80'
        }, follow_redirects=True)
        assert add_b.status_code == 200

        today_str = datetime.now().strftime('%Y-%m-%d')
        txn_id = None
        budget_id = None
        try:
            with app.app_context():
                u = User.query.filter_by(email='user@personal.com').first()
                yb = BudgetCategory.query.filter_by(user_id=u.id, name='__TEST_YEARLY_CAP__', period='Yearly').first()
                assert yb is not None
                budget_id = yb.id
                assert compute_budget_spent(u.id, yb) == 0.0

            # 1) Add expense with surrounding whitespace -> live spend updates to $500.00 (25.0%, $1,500.00 left)
            add_t = client.post('/add-transaction', data={
                'csrf_token': page_csrf,
                'title': '__TEST_YEARLY_EXP__',
                'category': '  __TEST_YEARLY_CAP__  ',
                'amount': '500',
                'txn_type': 'expense',
                'payment_mode': 'UPI',
                'account_id': '',
                'date': today_str,
                'notes': 'Yearly budget live test'
            }, follow_redirects=True)
            assert add_t.status_code == 200

            with app.app_context():
                u = User.query.filter_by(email='user@personal.com').first()
                yb = db.session.get(BudgetCategory, budget_id)
                t_row = Transaction.query.filter_by(title='__TEST_YEARLY_EXP__').first()
                assert t_row is not None
                txn_id = t_row.id
                assert compute_budget_spent(u.id, yb) == 500.0

            by_html = client.get('/budgets?tab=yearly').get_data(as_text=True)
            assert '$500.00' in by_html
            assert '25.0%' in by_html
            assert '$1,500.00 left' in by_html

            # 2) Edit expense to $1,250.00 -> live spend updates to $1,250.00 (62.5%, $750.00 left)
            ed_t = client.post(f'/edit-transaction/{txn_id}', data={
                'csrf_token': page_csrf,
                'title': '__TEST_YEARLY_EXP__',
                'category': '__TEST_YEARLY_CAP__',
                'amount': '1250',
                'txn_type': 'expense',
                'payment_mode': 'UPI',
                'account_id': '',
                'date': today_str,
                'notes': 'Yearly budget edited'
            }, follow_redirects=True)
            assert ed_t.status_code == 200
            by_html_ed = client.get('/budgets?tab=yearly').get_data(as_text=True)
            assert '$1,250.00' in by_html_ed
            assert '62.5%' in by_html_ed
            assert '$750.00 left' in by_html_ed

            # 3) Delete expense -> live spend reverts to $0.00
            del_t = client.post(f'/delete-transaction/{txn_id}', data={
                'csrf_token': page_csrf
            }, follow_redirects=True)
            assert del_t.status_code == 200
            txn_id = None
            with app.app_context():
                u = User.query.filter_by(email='user@personal.com').first()
                yb = db.session.get(BudgetCategory, budget_id)
                assert compute_budget_spent(u.id, yb) == 0.0

            # 4) Verify zero dummy numbers on /reports and /investments
            rep_html = client.get('/reports?period=year').get_data(as_text=True)
            assert 'Essential &amp; Operating Expenses' in rep_html
            assert 'Cost of Goods Sold' not in rep_html

            inv_html = client.get('/investments?tab=performance').get_data(as_text=True)
            assert 'NIFTY 50' not in inv_html
            assert '24,180.50' not in inv_html
            assert '79,425.80' not in inv_html
            assert 'Weighted Target Benchmark' in inv_html

            # Verify final portfolio chart point matches live overall_return_pct
            with app.app_context():
                u = User.query.filter_by(email='user@personal.com').first()
                tot_val = round(sum(i.current_value for i in u.investments), 2)
                tot_inv = round(sum(i.invested_value for i in u.investments), 2)
                expected_ret_pct = round(((tot_val - tot_inv) / tot_inv) * 100, 2) if tot_inv > 0 else 0.0
            m_port = re.search(r'id="portfolioPerfChart"[^>]*data-portfolio="([^"]+)"', inv_html)
            assert m_port is not None
            port_series = json.loads(html_lib.unescape(m_port.group(1)))
            assert len(port_series) >= 1
            assert abs(float(port_series[-1]) - expected_ret_pct) < 0.01, (
                f'Chart final point {port_series[-1]} != live return {expected_ret_pct}'
            )
        finally:
            with app.app_context():
                if txn_id is not None:
                    t_left = db.session.get(Transaction, txn_id)
                    if t_left:
                        db.session.delete(t_left)
                if budget_id is not None:
                    b_left = db.session.get(BudgetCategory, budget_id)
                    if b_left:
                        db.session.delete(b_left)
                db.session.commit()


def test_empty_account_safety():
    test_email = '__empty_safety_test__@finaxis.test'
    with app.app_context():
        old = User.query.filter_by(email=test_email).first()
        if old:
            db.session.delete(old)
            db.session.commit()

    try:
        with app.test_client() as client:
            reg_get = client.get('/register')
            assert reg_get.status_code == 200
            reg_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', reg_get.get_data(as_text=True)).group(1)
            reg_post = client.post('/register', data={
                'csrf_token': reg_csrf,
                'fullname': 'Empty Safety User',
                'email': test_email,
                'password': 'SafePassword123!',
                'confirm_password': 'SafePassword123!',
                'role': 'user',
                'country': 'India',
                'currency': 'INR',
                'age': '27',
                'phone': '+91 98765 43210',
                'address': '101 Clean Ledger Road, Bengaluru, Karnataka',
                'total_income': '0'
            }, follow_redirects=True)
            assert reg_post.status_code == 200
            assert 'registered successfully' in reg_post.get_data(as_text=True)

            login_get = client.get('/login')
            login_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_get.get_data(as_text=True)).group(1)
            login_post = client.post('/login', data={
                'csrf_token': login_csrf,
                'email': test_email,
                'password': 'SafePassword123!',
                'role': 'user'
            }, follow_redirects=True)
            assert login_post.status_code == 200
            assert 'Empty Safety User' in login_post.get_data(as_text=True)

            empty_routes = [
                '/dashboard', '/dashboard?period=year', '/expenses', '/income',
                '/budgets', '/budgets?tab=yearly', '/history', '/compare',
                '/compare?preset=last_two', '/insights', '/accounts', '/categories',
                '/reports', '/reports?period=year', '/reports?view=digest',
                '/investments', '/investments?tab=performance', '/goals', '/health',
                '/notifications', '/settings', '/settings?tab=alerts',
                '/import', '/bills', '/loans', '/copilot', '/tax', '/quick-add'
            ]
            for route in empty_routes:
                resp = client.get(route)
                assert resp.status_code == 200, f'Empty user route {route} returned {resp.status_code}'
                body = resp.get_data(as_text=True)
                visible = re.sub(r'<script\b[^>]*>.*?</script>', '', body, flags=re.S | re.I)
                visible = re.sub(r'<style\b[^>]*>.*?</style>', '', visible, flags=re.S | re.I)
                assert '>None<' not in visible, f'Literal >None< rendered on empty user route {route}'
                assert 'NaN' not in visible, f'Literal NaN rendered on empty user route {route}'
                assert 'FinSight' not in visible, f'Leftover FinSight brand on {route}'
                assert 'NIFTY 50' not in visible, f'Fake NIFTY 50 ticker on {route}'

            dash_html = client.get('/dashboard').get_data(as_text=True)
            assert 'No Data Yet' in dash_html

            health_html = client.get('/health').get_data(as_text=True)
            assert 'No CIBIL estimate yet' in health_html
            assert 'Grade N/A' in health_html

            # Test setting manual CIBIL override on an empty user (must not render 'None')
            h_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', health_html).group(1)
            ov_resp = client.post('/health/cibil', data={
                'csrf_token': h_csrf,
                'cibil_score': '760'
            }, follow_redirects=True)
            assert ov_resp.status_code == 200
            ov_html = ov_resp.get_data(as_text=True)
            assert '760' in ov_html
            assert 'FinAxis estimate: None' not in ov_html

            inv_html = client.get('/investments').get_data(as_text=True)
            assert 'No portfolio history yet' in inv_html

            # Empty user PDF & Excel exports must succeed cleanly with zero crashes
            empty_pdf = client.get('/export/report-pdf?period=month')
            assert empty_pdf.status_code == 200
            assert 'application/pdf' in empty_pdf.content_type
            assert empty_pdf.data.startswith(b'%PDF-')

            empty_xlsx = client.get('/export/report-excel?period=month')
            assert empty_xlsx.status_code == 200
            assert 'spreadsheetml.sheet' in empty_xlsx.content_type

            # Ensure visiting all routes NEVER silently seeded fake data
            with app.app_context():
                u = User.query.filter_by(email=test_email).first()
                assert u is not None
                assert len(u.transactions) == 0
                assert len(u.budgets) == 0
                assert len(u.investments) == 0
                assert len(u.goals) == 0
                assert len(u.accounts) == 0
                assert len(u.portfolio_history) == 0
    finally:
        with app.app_context():
            u = User.query.filter_by(email=test_email).first()
            if u:
                db.session.delete(u)
                db.session.commit()


def test_milestone4_transfers_csv_bills_loans():
    with app.app_context():
        cached_codes = {r.currency_code for r in FxRateCache.query.all()}
        for code in CURRENCIES:
            assert code in cached_codes, f'Missing FxRateCache fallback rate for {code}'

    with app.test_client() as client:
        r = client.get('/login')
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', r.get_data(as_text=True)).group(1)
        lr = client.post('/login', data={
            'csrf_token': csrf,
            'email': 'user@personal.com',
            'password': 'user123',
            'role': 'user'
        }, follow_redirects=True)
        assert lr.status_code == 200
        page_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', lr.get_data(as_text=True)).group(1)

        today_str = datetime.now().strftime('%Y-%m-%d')
        soon_str = (datetime.now() + timedelta(days=2)).strftime('%Y-%m-%d')

        bank_id = None
        card_id = None
        bill_id = None
        loan1_id = None
        loan2_id = None
        try:
            # --- 1. Account-to-Account Transfers & Income/Expense Exclusion ---
            with app.app_context():
                u = User.query.filter_by(email='user@personal.com').first()
                bank_acc = Account(user_id=u.id, name='__M4_BANK__', account_type='Bank', balance=1000.0)
                card_acc = Account(user_id=u.id, name='__M4_CARD__', account_type='Credit Card', balance=-300.0)
                db.session.add_all([bank_acc, card_acc])
                db.session.commit()
                bank_id = bank_acc.id
                card_id = card_acc.id
                before_inc = round(sum(t.amount for t in u.transactions if t.txn_type == 'income'), 2)
                before_exp = round(sum(t.amount for t in u.transactions if t.txn_type == 'expense'), 2)

            # Guardrail: reject over-balance transfer from non-credit-card account
            bad_tr = client.post('/transfer', data={
                'csrf_token': page_csrf,
                'from_account_id': str(bank_id),
                'to_account_id': str(card_id),
                'amount': '5000',
                'date': today_str,
                'notes': 'Should fail'
            }, follow_redirects=True)
            assert bad_tr.status_code == 200
            assert 'Insufficient balance' in bad_tr.get_data(as_text=True)

            # Valid transfer from Bank ($1000 -> $800) to Credit Card (-$300 -> -$100)
            ok_tr = client.post('/transfer', data={
                'csrf_token': page_csrf,
                'from_account_id': str(bank_id),
                'to_account_id': str(card_id),
                'amount': '200',
                'date': today_str,
                'notes': '__M4_CARD_PAY__'
            }, follow_redirects=True)
            assert ok_tr.status_code == 200
            acc_html = ok_tr.get_data(as_text=True)
            assert '__M4_CARD_PAY__' in acc_html

            with app.app_context():
                b_chk = db.session.get(Account, bank_id)
                c_chk = db.session.get(Account, card_id)
                assert b_chk.balance == 800.0
                assert c_chk.balance == -100.0
                tr_row = Transaction.query.filter_by(txn_type='transfer', notes='__M4_CARD_PAY__').first()
                assert tr_row is not None
                tr_id = tr_row.id
                u = User.query.filter_by(email='user@personal.com').first()
                after_inc = round(sum(t.amount for t in u.transactions if t.txn_type == 'income'), 2)
                after_exp = round(sum(t.amount for t in u.transactions if t.txn_type == 'expense'), 2)
                assert after_inc == before_inc
                assert after_exp == before_exp

            # Reverse transfer cleanly via delete-transaction
            rev_tr = client.post(f'/delete-transaction/{tr_id}', data={'csrf_token': page_csrf}, follow_redirects=True)
            assert rev_tr.status_code == 200
            with app.app_context():
                assert db.session.get(Account, bank_id).balance == 1000.0
                assert db.session.get(Account, card_id).balance == -300.0

            # --- 2. Bulk CSV Statement Import with Auto-Categorization & Duplicate Skipping ---
            csv_body = (
                "Date,Description,Debit,Credit,Payment Mode\n"
                f"{today_str},Swiggy Dinner __M4_CSV__,120.00,,UPI\n"
                f"{today_str},Consulting Bonus __M4_CSV__,,500.00,Bank Transfer\n"
            )
            prev_resp = client.post('/import/preview', data={
                'csrf_token': page_csrf,
                'account_id': str(bank_id),
                'csv_file': (io.BytesIO(csv_body.encode('utf-8')), 'statement.csv')
            }, content_type='multipart/form-data', follow_redirects=True)
            assert prev_resp.status_code == 200
            prev_html = prev_resp.get_data(as_text=True)
            assert 'Swiggy Dinner __M4_CSV__' in prev_html
            assert 'Food &amp; Dining' in prev_html
            rows_m = re.search(r'name="rows_json"\s+value="([^"]+)"', prev_html)
            assert rows_m is not None
            rows_json_val = html_lib.unescape(rows_m.group(1))

            commit_resp = client.post('/import/commit', data={
                'csrf_token': page_csrf,
                'account_id': str(bank_id),
                'rows_json': rows_json_val,
                'selected_rows': ['0', '1']
            }, follow_redirects=True)
            assert commit_resp.status_code == 200
            assert 'Imported 2 transactions' in commit_resp.get_data(as_text=True)

            with app.app_context():
                # Net delta = +500 - 120 = +380 -> 1380.0
                assert db.session.get(Account, bank_id).balance == 1380.0

            # Re-previewing the same CSV flags both rows as duplicates
            dup_resp = client.post('/import/preview', data={
                'csrf_token': page_csrf,
                'account_id': str(bank_id),
                'csv_file': (io.BytesIO(csv_body.encode('utf-8')), 'statement.csv')
            }, content_type='multipart/form-data', follow_redirects=True)
            assert dup_resp.status_code == 200
            assert 'Duplicate Skipped' in dup_resp.get_data(as_text=True)

            # --- 3. Recurring Bills, Due-Soon Notification & Mark Paid ---
            add_b = client.post('/add-bill', data={
                'csrf_token': page_csrf,
                'title': '__M4_FIBER_BILL__',
                'category': 'Utilities',
                'amount': '80',
                'payment_mode': 'UPI',
                'account_id': str(bank_id),
                'due_day': '10',
                'frequency': 'Monthly',
                'next_due_date': soon_str,
                'notes': 'Monthly fiber'
            }, follow_redirects=True)
            assert add_b.status_code == 200
            bills_html = add_b.get_data(as_text=True)
            assert '__M4_FIBER_BILL__' in bills_html

            with app.app_context():
                u = User.query.filter_by(email='user@personal.com').first()
                b_obj = RecurringBill.query.filter_by(user_id=u.id, title='__M4_FIBER_BILL__').first()
                assert b_obj is not None
                bill_id = b_obj.id
                old_due = b_obj.next_due_date

            # Check due-within-3-days notification generated on /notifications
            n_html = client.get('/notifications').get_data(as_text=True)
            assert '__M4_FIBER_BILL__' in n_html

            pay_b = client.post(f'/bills/{bill_id}/pay', data={'csrf_token': page_csrf}, follow_redirects=True)
            assert pay_b.status_code == 200
            with app.app_context():
                b_after = db.session.get(RecurringBill, bill_id)
                assert b_after.last_paid_date == today_str
                assert b_after.next_due_date > old_due
                assert db.session.get(Account, bank_id).balance == 1300.0

            tog_b = client.post(f'/bills/{bill_id}/toggle', data={'csrf_token': page_csrf}, follow_redirects=True)
            assert tog_b.status_code == 200
            with app.app_context():
                assert db.session.get(RecurringBill, bill_id).is_active is False

            del_b = client.post(f'/delete-bill/{bill_id}', data={'csrf_token': page_csrf}, follow_redirects=True)
            assert del_b.status_code == 200
            bill_id = None

            # --- 4. Loans, EMI Split & Snowball vs Avalanche Simulator ---
            client.post('/add-loan', data={
                'csrf_token': page_csrf,
                'loan_name': '__M4_CAR_LOAN__',
                'loan_type': 'Car',
                'principal_amount': '10000',
                'remaining_balance': '10000',
                'interest_rate': '12',
                'tenure_months': '24',
                'emi_amount': '',
                'start_date': today_str,
                'due_day': '5',
                'account_id': str(bank_id),
                'notes': 'Auto EMI calc'
            }, follow_redirects=True)
            client.post('/add-loan', data={
                'csrf_token': page_csrf,
                'loan_name': '__M4_EDU_LOAN__',
                'loan_type': 'Education',
                'principal_amount': '5000',
                'remaining_balance': '5000',
                'interest_rate': '6',
                'tenure_months': '24',
                'emi_amount': '',
                'start_date': today_str,
                'due_day': '10',
                'account_id': str(bank_id),
                'notes': 'Lower rate smaller bal'
            }, follow_redirects=True)

            loans_html = client.get('/loans').get_data(as_text=True)
            assert '__M4_CAR_LOAN__' in loans_html
            assert 'debtPayoffChart' in loans_html
            assert 'prepayment-calc-card' in loans_html

            with app.app_context():
                u = User.query.filter_by(email='user@personal.com').first()
                l1 = Loan.query.filter_by(user_id=u.id, loan_name='__M4_CAR_LOAN__').first()
                l2 = Loan.query.filter_by(user_id=u.id, loan_name='__M4_EDU_LOAN__').first()
                assert l1 is not None
                assert l2 is not None
                assert l1.emi_amount > 400.0
                loan1_id = l1.id
                loan2_id = l2.id

            # Record EMI ($500) + extra prepayment ($100) on 12% $10,000 loan -> $100 interest, $500 principal -> $9,500 left
            pay_l = client.post(f'/loans/{loan1_id}/pay-emi', data={
                'csrf_token': page_csrf,
                'emi_payment': '500',
                'extra_prepayment': '100',
                'date': today_str,
                'account_id': str(bank_id)
            }, follow_redirects=True)
            assert pay_l.status_code == 200
            with app.app_context():
                l1_after = db.session.get(Loan, loan1_id)
                assert l1_after.remaining_balance == 9500.0
                assert db.session.get(Account, bank_id).balance == 700.0
        finally:
            with app.app_context():
                u = User.query.filter_by(email='user@personal.com').first()
                for title in ('Swiggy Dinner __M4_CSV__', 'Consulting Bonus __M4_CSV__', '__M4_FIBER_BILL__', '__M4_CAR_LOAN__ EMI Payment'):
                    for t_row in Transaction.query.filter_by(user_id=u.id, title=title).all():
                        db.session.delete(t_row)
                for n_row in Notification.query.filter(Notification.user_id == u.id, Notification.title.contains('__M4_FIBER_BILL__')).all():
                    db.session.delete(n_row)
                for lid in (loan1_id, loan2_id):
                    if lid is not None:
                        ln_obj = db.session.get(Loan, lid)
                        if ln_obj:
                            db.session.delete(ln_obj)
                if bill_id is not None:
                    b_left = db.session.get(RecurringBill, bill_id)
                    if b_left:
                        db.session.delete(b_left)
                for aid in (bank_id, card_id):
                    if aid is not None:
                        a_left = db.session.get(Account, aid)
                        if a_left:
                            db.session.delete(a_left)
                db.session.commit()


def test_milestone4_copilot_tax_sync_pwa():
    # --- 1. Copilot Quick Capture & Grounded Q&A (Standard User) ---
    with app.test_client() as client:
        r = client.get('/login')
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', r.get_data(as_text=True)).group(1)
        lr = client.post('/login', data={
            'csrf_token': csrf,
            'email': 'user@personal.com',
            'password': 'user123',
            'role': 'user'
        }, follow_redirects=True)
        assert lr.status_code == 200
        page_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', lr.get_data(as_text=True)).group(1)

        cp_get = client.get('/copilot')
        assert cp_get.status_code == 200
        assert 'Quick Capture' in cp_get.get_data(as_text=True)

        # Parse expense sentence
        p_exp = client.post('/copilot/parse-transaction', data={
            'csrf_token': page_csrf,
            'sentence': 'Paid 650 for electricity bill via UPI'
        }, follow_redirects=True)
        assert p_exp.status_code == 200
        p_exp_html = p_exp.get_data(as_text=True)
        assert 'value="650.0"' in p_exp_html
        assert 'value="Utilities"' in p_exp_html
        assert 'value="UPI"' in p_exp_html

        # Parse income sentence
        p_inc = client.post('/copilot/parse-transaction', data={
            'csrf_token': page_csrf,
            'sentence': 'Received 45000 salary via bank transfer'
        }, follow_redirects=True)
        assert p_inc.status_code == 200
        p_inc_html = p_inc.get_data(as_text=True)
        assert 'value="45000.0"' in p_inc_html
        assert 'value="Salary"' in p_inc_html
        assert 'value="Bank Transfer"' in p_inc_html

        # Grounded Q&A across spending, bills, loans, health score
        for question, expected_text in [
            ('How much did I spend this year?', 'Cashflow Summary'),
            ('What recurring bills are due soon?', 'Recurring Bills'),
            ('What is my total loan debt and monthly EMI?', 'Loans &amp; EMI'),
            ('What is my financial health and CIBIL score?', 'Overall Financial Health Score'),
        ]:
            qa_resp = client.post('/copilot/ask', data={
                'csrf_token': page_csrf,
                'question': question
            }, follow_redirects=True)
            assert qa_resp.status_code == 200
            assert expected_text in qa_resp.get_data(as_text=True)

        # --- 2a. Tax Estimator (Standard User: Old vs New Regime) ---
        tax_u = client.get('/tax?gross_income=1500000&ded_80c=150000&ded_80d=25000&ded_hra_loan=100000')
        assert tax_u.status_code == 200
        tax_u_html = tax_u.get_data(as_text=True)
        assert 'taxRegimeChart' in tax_u_html
        assert 'New Tax Regime' in tax_u_html
        assert 'Old Tax Regime' in tax_u_html

        # --- 3. Offline-Safe Live Price & FX Sync (mocked network failure) ---
        with patch('urllib.request.urlopen', side_effect=OSError('Offline test environment')):
            rf_resp = client.post('/investments/refresh-prices', data={
                'csrf_token': page_csrf
            }, follow_redirects=True)
            assert rf_resp.status_code == 200
            assert 'unchanged or offline' in rf_resp.get_data(as_text=True)

            fx_resp = client.post('/settings/sync-fx', data={
                'csrf_token': page_csrf
            }, follow_redirects=True)
            assert fx_resp.status_code == 200
            fx_html = fx_resp.get_data(as_text=True)
            assert 'cached offline exchange rates' in fx_html
            assert 'Cached FX Exchange Rates' in fx_html

        # Optional SMTP helper returns False cleanly when env vars not set
        assert send_email_optional('test@example.com', 'Test', 'Body') is False

        # --- 4. Weekly Financial Digest & PWA Assets ---
        dig_resp = client.get('/reports?view=digest')
        assert dig_resp.status_code == 200
        dig_html = dig_resp.get_data(as_text=True)
        assert 'Weekly Financial Digest' in dig_html
        assert '7-Day Income' in dig_html
        assert '7-Day Expenses' in dig_html

        man_resp = client.get('/static/manifest.json')
        assert man_resp.status_code == 200
        manifest_data = json.loads(man_resp.get_data(as_text=True))
        assert manifest_data.get('short_name') == 'FinAxis'
        assert manifest_data.get('display') == 'standalone'

        sw_resp = client.get('/static/sw.js')
        assert sw_resp.status_code == 200
        assert 'finaxis-static' in sw_resp.get_data(as_text=True)

    # --- 2b. GST Estimator & CSV Export (Shop Owner) ---
    with app.test_client() as shop_client:
        r = shop_client.get('/login')
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', r.get_data(as_text=True)).group(1)
        lr = shop_client.post('/login', data={
            'csrf_token': csrf,
            'email': 'shop@metrostore.com',
            'password': 'shop123',
            'role': 'shop_owner'
        }, follow_redirects=True)
        assert lr.status_code == 200

        gst_resp = shop_client.get('/tax?gst_rate=18')
        assert gst_resp.status_code == 200
        gst_html = gst_resp.get_data(as_text=True)
        assert 'Business GST Estimator' in gst_html
        assert 'YTD Output GST (18%)' in gst_html
        assert 'Estimated Input Tax Credit' in gst_html
        assert 'YTD Net GST Payable' in gst_html

        gst_csv = shop_client.get('/export/gst-csv?gst_rate=18')
        assert gst_csv.status_code == 200
        assert 'text/csv' in gst_csv.content_type
        csv_text = gst_csv.get_data(as_text=True)
        assert 'Output GST' in csv_text
        assert 'Input Tax Credit (ITC)' in csv_text


def test_milestone4_reporting_perf_security():
    import openpyxl

    # --- 1. Unauthenticated Security & /healthz Probe ---
    with app.test_client() as anon:
        hz = anon.get('/healthz')
        assert hz.status_code == 200
        hz_json = json.loads(hz.get_data(as_text=True))
        assert hz_json.get('status') == 'ok'
        assert hz_json.get('app') == 'FinAxis'
        assert hz.headers.get('X-Content-Type-Options') == 'nosniff'
        assert hz.headers.get('X-Frame-Options') == 'SAMEORIGIN'
        assert hz.headers.get('Referrer-Policy') == 'strict-origin-when-cross-origin'
        assert 'geolocation=()' in (hz.headers.get('Permissions-Policy') or '')

        static_resp = anon.get('/static/manifest.json')
        assert static_resp.status_code == 200
        assert 'max-age=86400' in (static_resp.headers.get('Cache-Control') or '')

        pdf_unauth = anon.get('/export/report-pdf', follow_redirects=False)
        assert pdf_unauth.status_code == 302
        assert '/login' in (pdf_unauth.headers.get('Location') or '')

        xlsx_unauth = anon.get('/export/report-excel', follow_redirects=False)
        assert xlsx_unauth.status_code == 302
        assert '/login' in (xlsx_unauth.headers.get('Location') or '')

    # --- 2. Database Indexes & Batched Budget Query Parity ---
    with app.app_context():
        txn_indexes = {row[1] for row in db.session.execute(text("PRAGMA index_list(transactions)")).fetchall()}
        assert 'idx_txn_user_type_date' in txn_indexes
        assert 'idx_txn_user_date' in txn_indexes
        bud_indexes = {row[1] for row in db.session.execute(text("PRAGMA index_list(budget_categories)")).fetchall()}
        assert 'idx_budget_user_period' in bud_indexes
        notif_indexes = {row[1] for row in db.session.execute(text("PRAGMA index_list(notifications)")).fetchall()}
        assert 'idx_notif_user_read' in notif_indexes
        assert 'idx_notif_user_dedup' in notif_indexes

        u = User.query.filter_by(email='user@personal.com').first()
        batched = compute_all_budget_spends(u.id, u.budgets)
        for b in u.budgets:
            single = compute_budget_spent(u.id, b)
            assert batched.get(b.id) == single, f'Batched spend mismatch for {b.name}: {batched.get(b.id)} != {single}'

    # --- 3. Authenticated PDF/Excel Exports, Formula Sanitization, Perf & CSRF ---
    with app.test_client() as client:
        r = client.get('/login')
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', r.get_data(as_text=True)).group(1)
        lr = client.post('/login', data={
            'csrf_token': csrf,
            'email': 'user@personal.com',
            'password': 'user123',
            'role': 'user'
        }, follow_redirects=True)
        assert lr.status_code == 200
        assert 'no-store' in (lr.headers.get('Cache-Control') or '')
        page_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', lr.get_data(as_text=True)).group(1)

        # Unsigned POST blocked by CSRF middleware
        bad_post = client.post('/add-transaction', data={
            'title': '__CSRF_MUST_BLOCK__',
            'category': 'Groceries',
            'amount': '99',
            'txn_type': 'expense',
            'payment_mode': 'UPI',
            'date': datetime.now().strftime('%Y-%m-%d'),
        }, follow_redirects=True)
        assert bad_post.status_code == 200
        assert 'Security verification token invalid' in bad_post.get_data(as_text=True)
        with app.app_context():
            assert Transaction.query.filter_by(title='__CSRF_MUST_BLOCK__').first() is None

        # Verify PDF export across month / year / all
        for per in ('month', 'year', 'all'):
            pdf_resp = client.get(f'/export/report-pdf?period={per}')
            assert pdf_resp.status_code == 200
            assert 'application/pdf' in pdf_resp.content_type
            assert pdf_resp.data.startswith(b'%PDF-')
            assert len(pdf_resp.data) > 1000

        # Verify Excel export (5 sheets + Excel formula injection sanitization)
        today_str = datetime.now().strftime('%Y-%m-%d')
        formula_title = '=SUM(1+1)__M4_FORMULA__'
        client.post('/add-transaction', data={
            'csrf_token': page_csrf,
            'title': formula_title,
            'category': 'Groceries',
            'amount': '42.50',
            'txn_type': 'expense',
            'payment_mode': 'UPI',
            'account_id': '',
            'date': today_str,
            'notes': 'Formula test'
        }, follow_redirects=True)
        try:
            xlsx_resp = client.get('/export/report-excel?period=month')
            assert xlsx_resp.status_code == 200
            assert 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' in xlsx_resp.content_type
            wb = openpyxl.load_workbook(io.BytesIO(xlsx_resp.data))
            expected_sheets = ['Executive Summary', 'Transactions', 'Budgets', 'Investments & Goals', 'Bills & Loans']
            for sname in expected_sheets:
                assert sname in wb.sheetnames, f'Missing Excel sheet: {sname}'
            tx_ws = wb['Transactions']
            titles = [tx_ws.cell(row=idx, column=2).value for idx in range(2, tx_ws.max_row + 1)]
            assert f"'{formula_title}" in titles, f'Expected formula-sanitized title in Excel, got {titles[:5]}'
        finally:
            with app.app_context():
                ft = Transaction.query.filter_by(title=formula_title).first()
                if ft:
                    db.session.delete(ft)
                    db.session.commit()

        # Verify /reports UI shows Download PDF & Download Excel buttons
        rep_html = client.get('/reports?period=month').get_data(as_text=True)
        assert 'Download PDF (.pdf)' in rep_html
        assert 'Download Excel (.xlsx)' in rep_html

        # Dashboard performance check (warmed up, under 300ms locally)
        client.get('/dashboard')
        t0 = time.perf_counter()
        d_resp = client.get('/dashboard')
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert d_resp.status_code == 200
        assert elapsed_ms < 300.0, f'/dashboard took {elapsed_ms:.1f}ms (expected < 300ms)'


def test_quick_capture_small_expenses_and_photo_scanner():
    # --- 1. Deterministic Receipt Parser Accuracy & Safety ---
    cafe_res = parse_receipt_text('Starbucks Coffee\nCaffe Latte 340\nGrand Total Rs. 340.00')
    assert cafe_res['category'] == 'Cafe & Coffee'
    assert cafe_res['amount'] == 340.0
    assert cafe_res['currency'] == 'INR'
    assert cafe_res['confidence'] == 'high'

    shop_res = parse_receipt_text('Zara India\nLinen Shirt\nNet Payable ₹2,499.00\nPaid via Visa Card')
    assert shop_res['category'] == 'Shopping'
    assert shop_res['amount'] == 2499.0
    assert shop_res['currency'] == 'INR'
    assert shop_res['payment_mode'] == 'Credit Card'
    assert shop_res['confidence'] == 'high'

    upi_res = parse_receipt_text('Paid to Zomato ₹420 via Google Pay UPI')
    assert upi_res['category'] == 'Food & Dining'
    assert upi_res['amount'] == 420.0
    assert upi_res['currency'] == 'INR'
    assert upi_res['payment_mode'] == 'UPI'
    assert upi_res['confidence'] == 'high'

    # Largest-amount currency fallback without explicit total keyword must be review-only (medium)
    no_kw_res = parse_receipt_text('Starbucks Coffee\nCaffe Latte $5.00\nBlueberry Muffin $4.00')
    assert no_kw_res['amount'] == 5.0
    assert no_kw_res['currency'] == 'USD'
    assert no_kw_res['confidence'] == 'medium'

    blurry_res = parse_receipt_text('...')
    assert blurry_res['confidence'] == 'low'
    assert blurry_res['amount'] is None

    # --- 2. Login Remember-Me Default, PWA Shortcut & Isolated Temporary User ---
    tmp_email = '__quick_capture_isolated__@finaxis.test'
    tmp_password = 'QuickUser!123'
    tmp_user_id = None
    default_acc_id = None
    secondary_acc_id = None
    old_token = None

    try:
        with app.app_context():
            stale_u = User.query.filter_by(email=tmp_email).first()
            if stale_u:
                stale_u.default_quick_account_id = None
                db.session.flush()
                db.session.delete(stale_u)
                db.session.commit()

            tmp_user = User(
                fullname='Quick Test User',
                email=tmp_email,
                password=generate_password_hash(tmp_password),
                role='user',
                currency='USD',
                auto_budget_small_expenses=True
            )
            db.session.add(tmp_user)
            db.session.flush()
            default_acc = Account(
                user_id=tmp_user.id,
                name='__QUICK_DEFAULT_WALLET__',
                account_type='Wallet',
                balance=2000.0
            )
            secondary_acc = Account(
                user_id=tmp_user.id,
                name='__QUICK_ALT_BANK__',
                account_type='Bank',
                balance=500.0
            )
            db.session.add_all([default_acc, secondary_acc])
            db.session.commit()
            tmp_user_id = tmp_user.id
            default_acc_id = default_acc.id
            secondary_acc_id = secondary_acc.id

        with app.test_client() as client:
            login_page = client.get('/login')
            assert login_page.status_code == 200
            login_html = login_page.get_data(as_text=True)
            assert 'id="remember_me" checked' in login_html

            manifest_resp = client.get('/static/manifest.json')
            assert manifest_resp.status_code == 200
            manifest_obj = json.loads(manifest_resp.get_data(as_text=True))
            shortcuts = manifest_obj.get('shortcuts') or []
            assert any(s.get('url') == '/quick-add' for s in shortcuts)

            csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_html).group(1)
            lr = client.post('/login', data={
                'csrf_token': csrf,
                'email': tmp_email,
                'password': tmp_password,
                'role': 'user'
            }, follow_redirects=True)
            assert lr.status_code == 200
            dash_html = lr.get_data(as_text=True)
            assert '1-Tap Small Spend' in dash_html
            page_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', dash_html).group(1)

            qa_page = client.get('/quick-add')
            assert qa_page.status_code == 200
            qa_html = qa_page.get_data(as_text=True)
            assert 'Snap Receipt / Bill / UPI Screenshot' in qa_html
            assert 'integrity="sha384-' in qa_html
            assert 'crossorigin="anonymous"' in qa_html

            # Save Quick Capture settings (default account + auto-budget enabled)
            qc_set = client.post('/settings/quick-capture', data={
                'csrf_token': page_csrf,
                'default_quick_account_id': str(default_acc_id),
                'auto_budget_small_expenses': '1'
            }, follow_redirects=True)
            assert qc_set.status_code == 200

            # Omitting auto_save must default to review-only (False)
            omit_auto_resp = client.post('/scan-receipt', json={
                'ocr_text': 'Starbucks Coffee\nGrand Total $40.00\nPaid via UPI',
                'csrf_token': page_csrf
            })
            assert omit_auto_resp.status_code == 200
            omit_auto_json = json.loads(omit_auto_resp.get_data(as_text=True))
            assert omit_auto_json['saved'] is False
            assert omit_auto_json['parsed']['confidence'] == 'high'

            # Foreign currency receipt (INR scanned by USD user) must require confirmation
            fx_mismatch_resp = client.post('/scan-receipt', json={
                'ocr_text': 'Paid to Zomato ₹420 via Google Pay UPI',
                'auto_save': True,
                'csrf_token': page_csrf
            })
            assert fx_mismatch_resp.status_code == 200
            fx_mismatch_json = json.loads(fx_mismatch_resp.get_data(as_text=True))
            assert fx_mismatch_json['saved'] is False
            assert fx_mismatch_json['parsed']['currency'] == 'INR'
            assert fx_mismatch_json['parsed']['currency_mismatch'] is True
            assert fx_mismatch_json['parsed']['confidence'] == 'medium'

            # Largest-amount fallback without total keyword must NOT auto-save
            no_kw_scan = client.post('/scan-receipt', json={
                'ocr_text': 'Starbucks Coffee\nCaffe Latte $5.00\nMuffin $4.00',
                'auto_save': True,
                'csrf_token': page_csrf
            })
            assert no_kw_scan.status_code == 200
            no_kw_json = json.loads(no_kw_scan.get_data(as_text=True))
            assert no_kw_json['saved'] is False
            assert no_kw_json['parsed']['confidence'] == 'medium'

            # Blurry scan must NOT auto-save
            blur_resp = client.post('/scan-receipt', json={
                'ocr_text': '...',
                'auto_save': True,
                'csrf_token': page_csrf
            })
            assert blur_resp.status_code == 200
            blur_json = json.loads(blur_resp.get_data(as_text=True))
            assert blur_json['saved'] is False
            assert blur_json['parsed']['confidence'] == 'low'

            # High-confidence matching-currency scan with omitted account_id deducts default account
            scan_resp = client.post('/scan-receipt', json={
                'ocr_text': 'Starbucks Coffee\nGrand Total $40.00\nPaid via UPI',
                'auto_save': True,
                'capture_id': 'auth-cap-1',
                'csrf_token': page_csrf
            })
            assert scan_resp.status_code == 200
            scan_json = json.loads(scan_resp.get_data(as_text=True))
            assert scan_json['saved'] is True
            assert scan_json['transaction']['amount'] == 40.0
            assert scan_json['transaction']['category'] == 'Cafe & Coffee'
            assert scan_json['budget'] is not None
            assert scan_json['budget']['auto_created'] is True
            assert scan_json['budget']['spent'] == 40.0

            with app.app_context():
                assert db.session.get(Account, default_acc_id).balance == 1960.0

            # Tri-state account_id: explicit empty "" stays ledger-only (no account deduction)
            unlinked_resp = client.post('/scan-receipt', json={
                'ocr_text': 'Starbucks Coffee\nGrand Total $15.00\nPaid via Cash',
                'auto_save': True,
                'account_id': '',
                'capture_id': 'auth-cap-unlinked',
                'csrf_token': page_csrf
            })
            assert unlinked_resp.status_code == 200
            unlinked_json = json.loads(unlinked_resp.get_data(as_text=True))
            assert unlinked_json['saved'] is True
            with app.app_context():
                assert db.session.get(Account, default_acc_id).balance == 1960.0
                assert db.session.get(Transaction, unlinked_json['transaction']['id']).account_id is None

            # Tri-state account_id: explicit owned ID deducts that specific account
            alt_resp = client.post('/scan-receipt', json={
                'ocr_text': 'Starbucks Coffee\nGrand Total $25.00\nPaid via UPI',
                'auto_save': True,
                'account_id': str(secondary_acc_id),
                'capture_id': 'auth-cap-alt',
                'csrf_token': page_csrf
            })
            assert alt_resp.status_code == 200
            alt_json = json.loads(alt_resp.get_data(as_text=True))
            assert alt_json['saved'] is True
            with app.app_context():
                assert db.session.get(Account, default_acc_id).balance == 1960.0
                assert db.session.get(Account, secondary_acc_id).balance == 475.0

            # Exceeding auto-created budget triggers Over Budget alert notification
            over_scan = client.post('/scan-receipt', json={
                'ocr_text': 'Starbucks Coffee\nGrand Total $220.00\nPaid via UPI',
                'auto_save': True,
                'capture_id': 'auth-cap-over',
                'csrf_token': page_csrf
            })
            assert over_scan.status_code == 200
            over_json = json.loads(over_scan.get_data(as_text=True))
            assert over_json['saved'] is True
            assert over_json['budget']['status'] == 'Over Budget'

            with app.app_context():
                assert db.session.get(Account, default_acc_id).balance == 1740.0
                over_n = Notification.query.filter(
                    Notification.user_id == tmp_user_id,
                    Notification.category == 'budget',
                    Notification.title.contains('Cafe & Coffee')
                ).first()
                assert over_n is not None

            # --- 3. No-Login /q/<token> Generation, Write-Only Security, Idempotency & Revoke ---
            gen_resp = client.post('/settings/quick-token', data={
                'csrf_token': page_csrf,
                'action': 'generate'
            }, follow_redirects=True)
            assert gen_resp.status_code == 200
            with app.app_context():
                u_ref = db.session.get(User, tmp_user_id)
                assert u_ref.quick_capture_token is not None
                old_token = u_ref.quick_capture_token

            with app.test_client() as anon:
                pub_get = anon.get(f'/q/{old_token}')
                assert pub_get.status_code == 200
                pub_html = pub_get.get_data(as_text=True)
                assert 'Write-Only Mode' in pub_html
                assert 'integrity="sha384-' in pub_html
                assert '__QUICK_DEFAULT_WALLET__' not in pub_html
                assert '__QUICK_ALT_BANK__' not in pub_html
                assert '1,740.00' not in pub_html

                pub_csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', pub_html).group(1)

                # Unsigned POST blocked by CSRF
                no_csrf = anon.post(f'/q/{old_token}/scan', json={
                    'ocr_text': 'Paid to Zomato $15.00 via Google Pay UPI',
                    'auto_save': True
                })
                assert no_csrf.status_code == 403

                # Public /q/<token>/add saves expense WITHOUT exposing budget spent/allocated or wallet name
                pub_add = anon.post(f'/q/{old_token}/add', data={
                    'csrf_token': pub_csrf,
                    'capture_id': 'pub-form-1',
                    'title': '__PUB_SNACK__',
                    'category': 'Snacks & Street Food',
                    'amount': '18.50',
                    'payment_mode': 'UPI',
                    'date': datetime.now().strftime('%Y-%m-%d')
                })
                assert pub_add.status_code == 200
                pub_add_html = pub_add.get_data(as_text=True)
                assert '__PUB_SNACK__' in pub_add_html
                assert 'Expense recorded to your ledger.' in pub_add_html
                assert 'Monthly Budget' not in pub_add_html
                assert '__QUICK_DEFAULT_WALLET__' not in pub_add_html

                # Public /q/<token>/scan must ignore account_id override and omit budget & account_warning
                pub_scan = anon.post(f'/q/{old_token}/scan', json={
                    'ocr_text': 'Paid to Zomato $25.00 via Google Pay UPI',
                    'auto_save': True,
                    'account_id': str(secondary_acc_id),
                    'capture_id': 'pub-scan-idem-1',
                    'csrf_token': pub_csrf
                })
                assert pub_scan.status_code == 200
                pub_scan_json = json.loads(pub_scan.get_data(as_text=True))
                assert pub_scan_json['saved'] is True
                assert pub_scan_json['duplicate_retry'] is False
                assert pub_scan_json['transaction']['category'] == 'Food & Dining'
                assert pub_scan_json['transaction']['amount'] == 25.0
                assert 'budget' not in pub_scan_json
                assert 'account_warning' not in pub_scan_json

                # Default account was deducted (1740 - 18.50 - 25.00 = 1696.50); secondary untouched (475.0)
                with app.app_context():
                    assert db.session.get(Account, default_acc_id).balance == 1696.5
                    assert db.session.get(Account, secondary_acc_id).balance == 475.0

                # Capture-scoped idempotency: retry with SAME capture_id does NOT duplicate or double-deduct
                pub_retry = anon.post(f'/q/{old_token}/scan', json={
                    'ocr_text': 'Paid to Zomato $25.00 via Google Pay UPI',
                    'auto_save': True,
                    'capture_id': 'pub-scan-idem-1',
                    'csrf_token': pub_csrf
                })
                assert pub_retry.status_code == 200
                pub_retry_json = json.loads(pub_retry.get_data(as_text=True))
                assert pub_retry_json['saved'] is True
                assert pub_retry_json['duplicate_retry'] is True
                assert pub_retry_json['transaction']['id'] == pub_scan_json['transaction']['id']
                with app.app_context():
                    assert db.session.get(Account, default_acc_id).balance == 1696.5

                # Separate intentional purchase with NEW capture_id and identical text creates a 2nd transaction
                pub_second = anon.post(f'/q/{old_token}/scan', json={
                    'ocr_text': 'Paid to Zomato $25.00 via Google Pay UPI',
                    'auto_save': True,
                    'capture_id': 'pub-scan-idem-2',
                    'csrf_token': pub_csrf
                })
                assert pub_second.status_code == 200
                pub_second_json = json.loads(pub_second.get_data(as_text=True))
                assert pub_second_json['saved'] is True
                assert pub_second_json['duplicate_retry'] is False
                assert pub_second_json['transaction']['id'] != pub_scan_json['transaction']['id']
                with app.app_context():
                    assert db.session.get(Account, default_acc_id).balance == 1671.5

                # Public insufficient balance must NOT leak account_warning or private wallet name
                pub_over_bal = anon.post(f'/q/{old_token}/scan', json={
                    'ocr_text': 'Paid to Zomato $9999.00 via Google Pay UPI',
                    'auto_save': True,
                    'capture_id': 'pub-scan-insuff',
                    'csrf_token': pub_csrf
                })
                assert pub_over_bal.status_code == 200
                pub_over_json = json.loads(pub_over_bal.get_data(as_text=True))
                assert pub_over_json['saved'] is True
                assert 'account_warning' not in pub_over_json
                assert '__QUICK_DEFAULT_WALLET__' not in pub_over_bal.get_data(as_text=True)
                with app.app_context():
                    assert db.session.get(Account, default_acc_id).balance == 1671.5

                # Verify inline JS on /q/<token> passes node --check
                node_bin = shutil.which('node')
                if node_bin:
                    scripts = re.findall(r'<script\b(?![^>]*\bsrc=)[^>]*>(.*?)</script>', pub_html, re.S | re.I)
                    for idx, s in enumerate(scripts):
                        with tempfile.NamedTemporaryFile('w', suffix='.js', delete=False, encoding='utf-8') as tf:
                            tf.write(s)
                            tname = tf.name
                        try:
                            res = subprocess.run([node_bin, '--check', tname], capture_output=True, text=True)
                            assert res.returncode == 0, f'JS syntax error on /q/<token> script #{idx}: {res.stderr}'
                        finally:
                            os.unlink(tname)

            # --- 4. Two-Session Atomic Balance Concurrency Test (Zero Lost Updates) ---
            with app.app_context():
                # Session A loads Account into ORM memory with balance = 475.0
                acc_a = db.session.get(Account, secondary_acc_id)
                assert acc_a.balance == 475.0
                u_a = db.session.get(User, tmp_user_id)

                # Independent Session B deducts $120.00 directly on the DB (475.0 -> 355.0)
                with db.engine.begin() as conn_b:
                    conn_b.execute(
                        text('UPDATE accounts SET balance = ROUND(balance - :amt, 2) WHERE id = :aid'),
                        {'amt': 120.0, 'aid': secondary_acc_id}
                    )

                # Session A (still holding stale acc_a.balance == 475.0) commits $80.00 atomically
                res_a = _commit_quick_expense(
                    u_a,
                    {'title': 'Concurrent Coffee', 'category': 'Cafe & Coffee', 'amount': 80.0, 'payment_mode': 'UPI'},
                    account_id=secondary_acc_id,
                    capture_id='conc-cap-1'
                )
                assert res_a['saved'] is True
                assert res_a['account_warning'] is None
                db.session.expire_all()
                # Final balance MUST be 475 - 120 - 80 = 275.0 (NOT 395.0 from stale overwrite!)
                assert db.session.get(Account, secondary_acc_id).balance == 275.0

                # Now simulate concurrent insufficient-balance race:
                # Session A sees 275.0, Session B drains 250.0 (leaving 25.0), Session A tries to spend 50.0
                acc_a2 = db.session.get(Account, secondary_acc_id)
                assert acc_a2.balance == 275.0
                with db.engine.begin() as conn_b2:
                    conn_b2.execute(
                        text('UPDATE accounts SET balance = ROUND(balance - :amt, 2) WHERE id = :aid'),
                        {'amt': 250.0, 'aid': secondary_acc_id}
                    )
                res_a2 = _commit_quick_expense(
                    u_a,
                    {'title': 'Concurrent Overdraw', 'category': 'Cafe & Coffee', 'amount': 50.0, 'payment_mode': 'UPI'},
                    account_id=secondary_acc_id,
                    capture_id='conc-cap-2'
                )
                assert res_a2['saved'] is True
                assert res_a2['account_warning'] is not None
                db.session.expire_all()
                # Non-credit-card account MUST stay 25.0 (never negative -25.0!)
                assert db.session.get(Account, secondary_acc_id).balance == 25.0

            # Revoke token -> logged-out GET & POST immediately return 404
            rev_resp = client.post('/settings/quick-token', data={
                'csrf_token': page_csrf,
                'action': 'revoke'
            }, follow_redirects=True)
            assert rev_resp.status_code == 200

            with app.test_client() as anon_rev:
                assert anon_rev.get(f'/q/{old_token}').status_code == 404
                assert anon_rev.post(f'/q/{old_token}/add', data={'amount': '10'}).status_code == 404
                assert anon_rev.post(f'/q/{old_token}/scan', json={'ocr_text': 'test'}).status_code == 404
    finally:
        if tmp_user_id is not None:
            with app.app_context():
                cleanup_u = db.session.get(User, tmp_user_id)
                if cleanup_u:
                    cleanup_u.default_quick_account_id = None
                    db.session.flush()
                    db.session.delete(cleanup_u)
                    db.session.commit()


def test_obsidian_sapphire_redesign_and_landing():
    node_bin = shutil.which('node')

    def _assert_inline_js_ok(html_text, label):
        scripts = re.findall(r'<script\b(?![^>]*\bsrc=)[^>]*>(.*?)</script>', html_text, re.S | re.I)
        for idx, s in enumerate(scripts):
            assert '{{' not in s, f'Raw Jinja {{ in script on {label}'
            assert '{%' not in s, f'Raw Jinja {{% in script on {label}'
            if node_bin:
                with tempfile.NamedTemporaryFile('w', suffix='.js', delete=False, encoding='utf-8') as tf:
                    tf.write(s)
                    tname = tf.name
                try:
                    res = subprocess.run([node_bin, '--check', tname], capture_output=True, text=True)
                    assert res.returncode == 0, f'JS syntax error on {label} script #{idx}: {res.stderr}'
                finally:
                    os.unlink(tname)

    # Check static/ui.js and static/sw.js syntax with node --check
    if node_bin:
        for js_file in ('static/ui.js', 'static/sw.js'):
            res = subprocess.run([node_bin, '--check', js_file], capture_output=True, text=True)
            assert res.returncode == 0, f'JS syntax error in {js_file}: {res.stderr}'

    with app.test_client() as anon:
        # Logged-out GET / renders the FinAxis landing page (HTTP 200)
        root_resp = anon.get('/')
        assert root_resp.status_code == 200
        root_html = root_resp.get_data(as_text=True)
        assert 'FinAxis' in root_html
        assert 'Master every rupee' in root_html
        assert 'Launch Workspace' in root_html
        assert 'FinSight' not in root_html
        _assert_inline_js_ok(root_html, '/')

        # Public landing preview & redesigned auth pages all return 200
        for pub_path in ('/welcome', '/login', '/register', '/forgot-password'):
            r = anon.get(pub_path)
            assert r.status_code == 200, f'Expected 200 for {pub_path}, got {r.status_code}'
            body = r.get_data(as_text=True)
            assert 'FinSight' not in body
            if pub_path != '/welcome':
                assert 'auth-orb-badge' in body
                assert 'auth-bg-grid' in body
            if pub_path == '/login':
                assert 'admin123' not in body
                assert 'admin@finance.com' not in body
            _assert_inline_js_ok(body, pub_path)

        # Static ui.js asset serves cleanly
        ui_resp = anon.get('/static/ui.js')
        assert ui_resp.status_code == 200
        assert 'toggleSidebarCollapse' in ui_resp.get_data(as_text=True)

        # Protected workspace routes MUST still redirect anonymous visitors to /login
        for prot_path in ('/dashboard', '/expenses', '/budgets', '/health', '/insights', '/settings', '/quick-add'):
            pr = anon.get(prot_path, follow_redirects=False)
            assert pr.status_code == 302, f'Expected 302 redirect for {prot_path}, got {pr.status_code}'
            assert '/login' in (pr.headers.get('Location') or '')

    # Logged-in checks: GET / redirects to /dashboard, /welcome renders 200, all 24 routes return 200
    with app.test_client() as client:
        login_page = client.get('/login')
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_page.get_data(as_text=True)).group(1)
        lr = client.post('/login', data={
            'csrf_token': csrf,
            'email': 'user@personal.com',
            'password': 'user123',
            'role': 'user'
        }, follow_redirects=False)
        assert lr.status_code == 302

        auth_root = client.get('/', follow_redirects=False)
        assert auth_root.status_code == 302
        assert '/dashboard' in (auth_root.headers.get('Location') or '')

        welcome_auth = client.get('/welcome')
        assert welcome_auth.status_code == 200
        assert 'Open Workspace' in welcome_auth.get_data(as_text=True)

        dash_resp = client.get('/dashboard')
        assert dash_resp.status_code == 200
        dash_html = dash_resp.get_data(as_text=True)
        assert 'hero-sapphire-card' in dash_html
        assert 'sidebar-collapse-btn' in dash_html
        assert 'modal-signout' in dash_html
        assert '/logout' in dash_html

        all_auth_routes = (
            '/dashboard', '/quick-add', '/expenses', '/income', '/budgets',
            '/bills', '/history', '/insights', '/compare', '/copilot',
            '/investments', '/goals', '/health', '/loans', '/accounts',
            '/categories', '/reports', '/reports?view=digest', '/tax',
            '/import', '/notifications', '/settings'
        )
        for route in all_auth_routes:
            rr = client.get(route)
            assert rr.status_code == 200, f'Authenticated route {route} returned {rr.status_code}'
            r_html = rr.get_data(as_text=True)
            assert 'FinSight' not in r_html, f'Leftover FinSight text on {route}'
            _assert_inline_js_ok(r_html, route)


if __name__ == '__main__':
    test_fintech_platform()
    test_monthly_and_yearly_numeric_parity()
    test_yearly_budget_live_spend_and_zero_dummy()
    test_empty_account_safety()
    test_milestone4_transfers_csv_bills_loans()
    test_milestone4_copilot_tax_sync_pwa()
    test_milestone4_reporting_perf_security()
    test_quick_capture_small_expenses_and_photo_scanner()
    test_obsidian_sapphire_redesign_and_landing()
    print("ALL TESTS PASSED")
