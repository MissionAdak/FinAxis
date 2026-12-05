import os
import sys
import re
import glob
import shutil
import subprocess
import tempfile
import json
import html as html_lib
from datetime import datetime
from app import app, db, init_seed_demo_accounts, compute_budget_spent, CURRENCIES, get_period_keys
from models import User, Investment, PortfolioHistory, Goal, GoalTransaction, Account, Transaction, BudgetCategory, Notification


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
            '/categories', '/reports', '/settings', '/settings?tab=alerts',
            '/health', '/notifications', '/investments?tab=planner', '/goals'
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
                '/reports', '/reports?period=year', '/investments',
                '/investments?tab=performance', '/goals', '/health',
                '/notifications', '/settings', '/settings?tab=alerts'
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


if __name__ == '__main__':
    test_fintech_platform()
    test_monthly_and_yearly_numeric_parity()
    test_yearly_budget_live_spend_and_zero_dummy()
    test_empty_account_safety()
    print("ALL TESTS PASSED")
