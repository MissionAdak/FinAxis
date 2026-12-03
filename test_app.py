import os
import sys
import re
import glob
import subprocess
import tempfile
from app import app, db, init_seed_demo_accounts, compute_budget_spent
from models import User, Investment, PortfolioHistory, Goal, GoalTransaction, Account, Transaction, BudgetCategory, Notification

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
                assert 'Est. 1-Yr Value' in html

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
            assert nb is not None and nb.allocated == 3000.0 and nb.alert_threshold == 85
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
            assert chk_other is not None and chk_other.is_read is False

        # Mark own notification read
        mr_resp = client.post(f'/notifications/{test_n_id}/read', data={
            'csrf_token': h_csrf
        }, follow_redirects=True)
        assert mr_resp.status_code == 200
        with app.app_context():
            chk_own = db.session.get(Notification, test_n_id)
            assert chk_own is not None and chk_own.is_read is True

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
        has_node = subprocess.run(['where', 'node'], capture_output=True).returncode == 0
        for route in all_routes:
            r = client.get(route)
            assert r.status_code == 200, f'Route {route} returned {r.status_code}'
            html = r.get_data(as_text=True)
            assert 'FinSight' not in html
            if has_node:
                scripts = re.findall(r'<script\b(?![^>]*\bsrc=)[^>]*>(.*?)</script>', html, re.S | re.I)
                for idx, s in enumerate(scripts):
                    with tempfile.NamedTemporaryFile('w', suffix='.js', delete=False, encoding='utf-8') as tf:
                        tf.write(s)
                        tname = tf.name
                    try:
                        res = subprocess.run(['node', '--check', tname], capture_output=True, text=True)
                        assert res.returncode == 0, f'JS syntax error on {route} script #{idx}: {res.stderr}'
                    finally:
                        os.unlink(tname)

        # Verify zero raw Jinja expressions inside <script> tags across all templates
        for tpl_path in glob.glob('templates/*.html'):
            with open(tpl_path, encoding='utf-8') as f:
                src = f.read()
            for m in re.finditer(r'<script\b[^>]*>(.*?)</script>', src, re.S | re.I):
                body = m.group(1)
                assert '{{' not in body and '{%' not in body, f'Raw Jinja in <script> of {tpl_path}'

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

if __name__ == '__main__':
    test_fintech_platform()
    print("ALL TESTS PASSED")
