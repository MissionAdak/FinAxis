import os
import sys
import re
from app import app, db, init_seed_demo_accounts
from models import User, Investment, PortfolioHistory, Goal, GoalTransaction, Account, Transaction, BudgetCategory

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
        assert 'FinSight' not in dash_html

        rep_resp = client.get('/reports')
        assert rep_resp.status_code == 200
        rep_html = rep_resp.get_data(as_text=True)
        assert 'Easy Monthly Money Report' in rep_html
        assert 'Monthly Verdict' in rep_html

        for route in ['/dashboard', '/expenses', '/income', '/budgets', '/history', '/compare', '/compare?preset=last_two', '/accounts', '/categories', '/reports', '/settings', '/health']:
            r = client.get(route)
            assert r.status_code == 200
            assert 'FinSight' not in r.get_data(as_text=True)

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

        del_resp = client.post(f'/delete-transaction/{tmp_id}', data={
            'csrf_token': h_csrf
        }, follow_redirects=True)
        assert del_resp.status_code == 200

if __name__ == '__main__':
    test_fintech_platform()
    print("ALL TESTS PASSED")
