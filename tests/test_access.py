import io
import os
import secrets
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta
from unittest.mock import patch


class AccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password = secrets.token_urlsafe(32)
        settings = {
            "DATABASE_URL": "sqlite:///:memory:",
            "SECRET_KEY": secrets.token_hex(32),
            "ADMIN_USERNAME": "test-admin",
            "ADMIN_PASSWORD": cls.password,
        }
        env_patch = patch.dict(os.environ, settings)
        env_patch.start()
        cls.addClassCleanup(env_patch.stop)
        cls.startup_log = io.StringIO()
        with redirect_stdout(cls.startup_log):
            import app

        cls.module = app
        cls.web = app.app
        cls.web.config["TESTING"] = True
        with cls.web.app_context():
            alice = app.User(username="test-alice", role="ctv")
            bob = app.User(username="test-bob", role="ctv")
            for user in (alice, bob):
                user.set_password(cls.password)
            shared = app.PremiumAccount(email="shared@example.invalid", notes="private-admin-note")
            full = app.PremiumAccount(email="full@example.invalid")
            app.db.session.add_all([alice, bob, shared, full])
            app.db.session.flush()
            slots = [
                (shared, alice.id, "Alice's customer"),
                (shared, bob.id, "BobsCustomer"),
                (shared, None, "LegacyCustomer"),
            ]
            slots.extend((full, bob.id, f"PrivateFull{i}") for i in range(5))
            for account, owner_id, marker in slots:
                account.slots.append(app.PremiumSlot(
                    customer_name=marker, profile_name=f"Profile-{marker}", source="Zalo",
                    contact_link=f"Contact-{marker}", created_by_user_id=owner_id,
                    expiry_date=date.today() + timedelta(days=2),
                ))
            app.db.session.commit()

    def dashboard(self, username):
        client = self.web.test_client()
        response = client.post("/login", data={"username": username, "password": self.password})
        self.assertEqual(response.status_code, 302)
        page = client.get("/")
        self.assertEqual(page.status_code, 200)
        return page.get_data(as_text=True)

    def test_ctv_dashboard_filters_customers_and_preserves_capacity(self):
        page = self.dashboard("test-alice")
        self.assertIn("shared@example.invalid", page)
        self.assertIn("3/5", page)
        self.assertIn("Alice&#39;s customer", page)
        for hidden in ("BobsCustomer", "LegacyCustomer", "full@example.invalid", "private-admin-note"):
            self.assertNotIn(hidden, page)

        bob_page = self.dashboard("test-bob")
        self.assertIn("BobsCustomer", bob_page)
        self.assertIn("full@example.invalid", bob_page)
        self.assertNotIn("Alice&#39;s customer", bob_page)

    def test_admin_can_read_shared_and_legacy_records(self):
        page = self.dashboard("test-admin")
        for visible in ("BobsCustomer", "LegacyCustomer", "full@example.invalid", "private-admin-note"):
            self.assertIn(visible, page)

    def test_reminder_treats_quoted_names_as_data(self):
        page = self.dashboard("test-alice")
        self.assertIn('data-reminder-name="Alice&#39;s customer"', page)
        self.assertNotIn('onclick="copyAndStatus(', page)

    def test_contact_links_support_social_urls_and_phone_numbers(self):
        contact_url = self.module.contact_url
        self.assertEqual(contact_url("0123456789", "Zalo"), "https://zalo.me/0123456789")
        self.assertEqual(contact_url("m.me/test", "Facebook"), "https://m.me/test")
        self.assertEqual(contact_url("https://example.invalid/p", "Khác"), "https://example.invalid/p")
        self.assertIsNone(contact_url("file:///local-example", "Khác"))

    def test_existing_admin_password_survives_startup(self):
        self.assertNotIn(self.password, self.startup_log.getvalue())
        with self.web.app_context(), patch.dict(os.environ, ADMIN_PASSWORD=secrets.token_hex(24)):
            self.module.create_default_admin()
            user = self.module.User.query.filter_by(username="test-admin").one()
            self.assertTrue(user.check_password(self.password))

    def test_standard_fetch_stops_on_outage_without_reclassifying_inventory(self):
        m = self.module
        client = self.web.test_client()
        client.post("/login", data={"username": "test-admin", "password": self.password})
        with self.web.app_context():
            rows = [
                m.AccountVault(email=f"outage-{n}@example.invalid", plan="Standard", status="Offline")
                for n in range(3)
            ]
            m.db.session.add_all(rows)
            m.db.session.commit()
            ids = [row.id for row in rows]

        with patch.object(m, "convert_cookies_for_http", return_value=[{"name": "NetflixId", "value": "x", "domain": ".netflix.com", "path": "/"}]), patch.object(
            m.requests, "Session", side_effect=OSError("simulated outage")
        ) as offline:
            with self.assertLogs(m.app.logger, level="WARNING") as logs:
                result = client.post("/fetch_account", json={"plan": "Standard"})
            self.assertEqual(result.status_code, 503)
            self.assertFalse(result.get_json()["success"])
            message = result.get_json()["message"]
            self.assertIn("chưa cấp tài khoản", message)
            self.assertIn("Không khởi tạo được phiên kiểm tra HTTP", message)
            reference = logs.records[0].args[0]
            self.assertRegex(reference, r"^[a-f0-9]{12}$")
            self.assertIn(reference, message)
            self.assertIn("stage=startup error_type=OSError", logs.output[0])
            self.assertNotIn("simulated outage", logs.output[0] + message)
            self.assertEqual(result.get_json()["subscription_label"], "Chưa xác minh được")
            offline.assert_called_once()
            self.assertIn("inventory;dur=", result.headers["Server-Timing"])
            self.assertIn("check;dur=", result.headers["Server-Timing"])
            self.assertNotIn("link;dur=", result.headers["Server-Timing"])
            single = client.post(f"/check_account/{ids[0]}")
            self.assertEqual(single.status_code, 503)

        with self.web.app_context():
            for item_id in ids:
                row = m.db.session.get(m.AccountVault, item_id)
                self.assertEqual(row.status, "Offline")
                self.assertEqual(row.allocation_label, "Chưa cấp")
                if item_id == ids[0]:
                    self.assertEqual(row.subscription_label, "Chưa xác minh được")
                else:
                    self.assertEqual(row.subscription_label, "Chưa có kết quả")
                self.assertIsNone(row.last_checked_at)
                self.assertIsNone(row.assigned_to_user_id)
                m.db.session.delete(row)
            m.db.session.commit()

    def test_inventory_filter_matches_entire_plan_label(self):
        m = self.module
        with self.web.app_context():
            rows = [m.AccountVault(plan=label, status='Chưa Check') for label in
                    ('Standard', ' Premium ', 'standard plus', 'Standard_Premium')]
            assigned = m.AccountVault(plan='Standard', status='Đã Cấp')
            m.db.session.add_all(rows + [assigned])
            m.db.session.flush()
            ids = [row.id for row in rows]
            for plan, expected in [('', ids), ('Standard', ids[:1]), ('Premium', ids[1:2]), ('%', [])]:
                with self.subTest(plan=plan):
                    result = m.AccountVault.unassigned_candidates(plan).filter(
                        m.AccountVault.id.in_(ids + [assigned.id])
                    ).order_by(m.AccountVault.id).all()
                    self.assertEqual([row.id for row in result], expected)
            m.db.session.rollback()

    def test_invalid_plan_type_is_not_treated_as_all_plans(self):
        client = self.web.test_client()
        client.post('/login', data={'username': 'test-admin', 'password': self.password})
        self.assertEqual(client.post('/fetch_account', json={'plan': []}).status_code, 400)

    def test_subscription_timeout_reports_reference_without_request_data(self):
        m = self.module
        error = m.requests.exceptions.Timeout("sensitive-test-data")
        with self.assertLogs(m.app.logger, level="WARNING") as logs:
            result, message = m.report_check_error("subscription", error)
        self.assertEqual(result, "UNKNOWN")
        self.assertIn("trạng thái gói", message)
        self.assertIn("hết thời gian chờ", message)
        self.assertIn(logs.records[0].args[0], message)
        self.assertNotIn("sensitive-test-data", logs.output[0] + message)

    def test_cookie_check_requires_evidence_of_account_and_plan_status(self):
        m = self.module
        cases = [
            ("/vn/login?next=/account", True, "<html><body>Sign in</body></html>", "DEAD"),
            ("/account", True, "<html><body>Next payment<br>December 5<br>Update payment method</body></html>", "LIVE"),
            ("/account", True, '<html><body>Premium <a href="/changeplan">Change plan</a></body></html>', "LIVE"),
            ("/account", True, '<html><script>netflix.reactContext = {"models":{"userInfo":{"data":{"membershipStatus":"CURRENT_MEMBER"}}}};</script><body>Account</body></html>', "LIVE"),
            ("/account", True, '<html><script>netflix.reactContext = {"models":{"userInfo":{"data":{"membershipStatus":"FORMER_MEMBER"}}}};</script><body>Account</body></html>', "EXPIRED"),
            ("/account", True, '<html><body>Next payment<br>Your account is on hold <a href="/cancelplan">Cancel</a></body></html>', "EXPIRED"),
            ("/account", True, "<html><body>Manage payment method<br>Restart your membership</body></html>", "UNKNOWN"),
            ("/account", False, '<html><body>Next payment <a href="/changeplan">Change</a></body></html>', "UNKNOWN"),
            ("/", True, "<html><body>Netflix</body></html>", "UNKNOWN"),
        ]

        class FakeHttpResp:
            def __init__(self, url, ok, text, json_data=None):
                self.url = url
                self.ok = ok
                self.text = text
                self._json_data = json_data or {}

            def json(self):
                return self._json_data

        with patch.object(m.requests, "Session") as session_cls, patch.object(m, "sync_playwright") as playwright:
            session = session_cls.return_value
            for path, http_ok, html_body, expected in cases:
                with self.subTest(path=path, expected=expected):
                    session.get.return_value = FakeHttpResp(f"https://www.netflix.com{path}", http_ok, html_body)
                    result, _ = m.check_netflix_cookie_live("NetflixId=test-value; SecureNetflixId=sec-value")
                    self.assertEqual(result, expected)

            # Fallback to NFToken API when only NetflixId is provided and /YourAccount redirects to /login
            def nftoken_fallback_get(url, **_kwargs):
                if "ios.prod.ftl.netflix.com" in url:
                    return FakeHttpResp(url, True, "", {"value": {"account": {"token": {"default": {"token": "NF_OK_1"}}}}})
                if "nftoken=NF_OK_1" in url:
                    return FakeHttpResp("https://www.netflix.com/YourAccount", True, '<html><body>Next payment<br>10 Jan 2027</body></html>')
                return FakeHttpResp("https://www.netflix.com/login", True, "<html><body>Sign in</body></html>")

            session.get.side_effect = nftoken_fallback_get
            result, _ = m.check_netflix_cookie_live("NetflixId=only-id")
            self.assertEqual(result, "LIVE")

            session_cls.reset_mock()
            self.assertEqual(m.check_netflix_cookie_live("[]")[0], "DEAD")
            session_cls.assert_not_called()
            playwright.assert_not_called()

    def test_legacy_allocation_is_independent_of_subscription(self):
        m = self.module
        with self.web.app_context():
            allocated = m.AccountVault(status="Đã Live", assigned_to="khách cũ")
            unchecked = m.AccountVault(status="Chưa Check")
            m.db.session.add_all([allocated, unchecked])
            m.db.session.commit()
            candidates = m.AccountVault.unassigned_candidates().all()
            self.assertNotIn(allocated, candidates)
            self.assertIn(unchecked, candidates)
            self.assertEqual(allocated.allocation_label, "Đã cấp")
            self.assertEqual(allocated.subscription_label, "Hoạt động")
            self.assertEqual(unchecked.subscription_label, "Chưa có kết quả")
            allocated.record_check("UNKNOWN")
            self.assertEqual(allocated.allocation_label, "Đã cấp")
            self.assertEqual(allocated.subscription_label, "Chưa xác minh được")
            m.db.session.delete(allocated)
            m.db.session.delete(unchecked)
            m.db.session.commit()

    def test_manual_check_persists_result_without_reopening_assigned_stock(self):
        m = self.module
        client = self.web.test_client()
        client.post("/login", data={"username": "test-admin", "password": self.password})
        with self.web.app_context():
            row = m.AccountVault(email="vault-check@example.invalid", plan="Standard",
                                 status="Đã Cấp", assigned_to="người nhận")
            m.db.session.add(row)
            m.db.session.commit()
            row_id = row.id
            self.assertEqual(row.subscription_label, "Chưa có kết quả")
        response = client.post(f"/check_account/{row_id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["account"]["allocation_label"], "Death")
        self.assertEqual(response.json["account"]["subscription_result"], "DEAD")
        self.assertTrue(response.json["account"]["is_allocated"])
        self.assertIn(f'id="vault-account-{row_id}"', client.get("/").get_data(as_text=True))

        with patch.object(m, "check_netflix_cookie_live", return_value=("UNKNOWN", "Đã hết thời gian chờ")):
            response = client.post(f"/check_account/{row_id}")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json["account"]["allocation_label"], "Death")

        with patch.object(m, "check_netflix_cookie_live", return_value=("EXPIRED", "Gói tạm ngưng")):
            response = client.post(f"/check_account/{row_id}")
        self.assertEqual(response.json["account"]["allocation_label"], "Death")
        with self.web.app_context():
            row = m.db.session.get(m.AccountVault, row_id)
            self.assertEqual(row.status, "Đã Cấp")
            self.assertEqual(row.assigned_to, "người nhận")
            self.assertEqual(row.subscription_label, "Hết hạn hoặc tạm ngưng")
            row.release_allocation()
            self.assertEqual(row.allocation_label, "Death")
            self.assertEqual(row.subscription_label, "Hết hạn hoặc tạm ngưng")
            self.assertNotIn(row, m.AccountVault.unassigned_candidates().all())
            m.db.session.commit()

        self.assertEqual(client.post(f"/assign_account/{row_id}", json={}).status_code, 409)
        with patch.object(m, "check_netflix_cookie_live", return_value=("LIVE", "Gói còn hiệu lực")):
            response = client.post(f"/check_account/{row_id}")
        self.assertEqual(response.json["account"]["allocation_label"], "Chưa cấp")
        self.assertEqual(response.json["account"]["subscription_label"], "Hoạt động")
        self.assertIn('data-allocated="false" data-result="LIVE"', client.get("/").get_data(as_text=True))
        with self.web.app_context():
            row = m.db.session.get(m.AccountVault, row_id)
            m.db.session.delete(row)
            m.db.session.commit()

    def test_legacy_tv_death_overrides_stale_live_check(self):
        m = self.module
        row = m.AccountVault(status="Dead", subscription_check="LIVE")
        self.assertEqual(row.last_subscription_result, "DEAD")
        self.assertEqual(row.allocation_label, "Death")
        row.record_check("LIVE")
        self.assertEqual(row.allocation_label, "Chưa cấp")
        self.assertEqual(row.last_subscription_result, "LIVE")

    def test_row_check_allocates_only_the_selected_live_account(self):
        m = self.module
        client = self.web.test_client()
        client.post("/login", data={"username": "test-admin", "password": self.password})
        addresses = [f"row-{label}@example.invalid" for label in ("other", "live", "dead", "unknown", "owned")]
        with self.web.app_context():
            owner = m.User.query.filter_by(username="test-bob").one()
            rows = [m.AccountVault(email=email, plan="Standard") for email in addresses]
            rows[-1].status = "Đã Cấp"
            rows[-1].assigned_to = "Người nhận cũ"
            rows[-1].assigned_to_user_id = owner.id
            owner_id = owner.id
            m.db.session.add_all(rows)
            m.db.session.commit()
            other_id, live_id, dead_id, unknown_id, owned_id = [row.id for row in rows]

        try:
            with patch.object(m, "check_netflix_cookie_live", return_value=("LIVE", "Gói còn hiệu lực")):
                batch_response = client.post(f"/check_account/{live_id}")
                live = client.post(f"/check_account/{live_id}", json={"allocate": True})
                owned = client.post(f"/check_account/{owned_id}", json={"allocate": True})

            self.assertFalse(batch_response.json["account"]["is_allocated"])
            self.assertTrue(live.json["allocated"])
            self.assertEqual(live.json["account"]["id"], live_id)
            self.assertEqual(live.json["account"]["allocation_label"], "Đã cấp")
            self.assertFalse(owned.json.get("allocated", False))

            dead = client.post(f"/check_account/{dead_id}", json={"allocate": True})
            self.assertFalse(dead.json.get("allocated", False))
            self.assertEqual(dead.json["account"]["allocation_label"], "Death")

            with patch.object(m, "check_netflix_cookie_live", return_value=("UNKNOWN", "Hết thời gian chờ")):
                unknown = client.post(f"/check_account/{unknown_id}", json={"allocate": True})
            self.assertEqual(unknown.status_code, 503)
            self.assertEqual(unknown.json["account"]["subscription_result"], "UNKNOWN")

            with self.web.app_context():
                self.assertFalse(m.db.session.get(m.AccountVault, other_id).is_allocated)
                assigned = m.db.session.get(m.AccountVault, live_id)
                admin = m.User.query.filter_by(username="test-admin").one()
                self.assertEqual(assigned.assigned_to_user_id, admin.id)
                self.assertEqual(assigned.next_recheck_at - assigned.assigned_at, timedelta(days=10))
                self.assertEqual(m.db.session.get(m.AccountVault, owned_id).assigned_to_user_id, owner_id)
                self.assertFalse(m.db.session.get(m.AccountVault, dead_id).is_allocated)
                self.assertFalse(m.db.session.get(m.AccountVault, unknown_id).is_allocated)
        finally:
            with self.web.app_context():
                m.AccountVault.query.filter(m.AccountVault.email.in_(addresses)).delete()
                m.db.session.commit()

    def test_row_check_and_allocate_converts_cookie_to_nftoken_login_url(self):
        m = self.module
        client = self.web.test_client()
        client.post("/login", data={"username": "test-admin", "password": self.password})
        sample_cookie = "NetflixId=v%3D3%26ct%3Dtest_token; SecureNetflixId=v%3D3%26mac%3Dtest_mac;"
        email = "nftoken-row@example.invalid"
        with self.web.app_context():
            row = m.AccountVault(email=email, password="pw", plan="Standard", cookies=sample_cookie)
            m.db.session.add(row)
            m.db.session.commit()
            row_id = row.id

        try:
            with patch.object(m, "check_netflix_cookie_live", return_value=("LIVE", "Gói còn hiệu lực")), patch.object(
                m.requests, "get"
            ) as mock_get:
                mock_get.return_value.json.return_value = {
                    "value": {"account": {"token": {"default": {"token": "NF_TEST_TOKEN_123"}}}}
                }

                # Batch check (no allocate) should NOT call nftoken API
                batch = client.post(f"/check_account/{row_id}")
                self.assertEqual(batch.status_code, 200)
                self.assertNotIn("login_url", batch.json)
                mock_get.assert_not_called()

                # Check & allocate SHOULD convert cookie to nftoken login_url
                allocated = client.post(f"/check_account/{row_id}", json={"allocate": True})
                self.assertEqual(allocated.status_code, 200)
                self.assertTrue(allocated.json["allocated"])
                self.assertEqual(allocated.json["login_url"], "https://netflix.com/?nftoken=NF_TEST_TOKEN_123")
                mock_get.assert_called_once()
                self.assertEqual(
                    mock_get.call_args.kwargs["headers"]["Cookie"],
                    "NetflixId=v%3D3%26ct%3Dtest_token",
                )

                # Already allocated account should NOT call nftoken API again
                mock_get.reset_mock()
                repeat = client.post(f"/check_account/{row_id}", json={"allocate": True})
                self.assertEqual(repeat.status_code, 200)
                self.assertFalse(repeat.json.get("allocated", False))
                mock_get.assert_not_called()

            # Case-insensitive NetflixId lookup
            with patch.object(m.requests, "get") as mock_get:
                mock_get.return_value.json.return_value = {
                    "value": {"account": {"token": {"default": {"token": "LOWER_CASE_OK"}}}}
                }
                self.assertEqual(
                    m.get_netflix_login_url("netflixid=abc123; SecureNetflixId=xyz;"),
                    "https://netflix.com/?nftoken=LOWER_CASE_OK",
                )
        finally:
            with self.web.app_context():
                m.AccountVault.query.filter_by(email=email).delete()
                m.db.session.commit()

    def test_allocation_change_during_check_preserves_new_owner(self):
        m = self.module
        client = self.web.test_client()
        client.post("/login", data={"username": "test-alice", "password": self.password})
        with self.web.app_context():
            row = m.AccountVault(plan="Standard", status="Chưa Check")
            m.db.session.add(row)
            m.db.session.commit()
            row_id = row.id
            bob_id = m.User.query.filter_by(username="test-bob").one().id

        def another_owner_during_check(_):
            with self.web.app_context():
                row = m.db.session.get(m.AccountVault, row_id)
                row.assigned_to_user_id = bob_id
                m.db.session.commit()
            return "UNKNOWN", "Chưa xác minh được trạng thái gói."

        self.assertEqual(client.post(f"/assign_account/{row_id}", json={}).status_code, 403)
        with patch.object(m, "check_netflix_cookie_live", side_effect=another_owner_during_check):
            response = client.post("/fetch_account", json={"plan": "Standard"})
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("account", response.json)
        with self.web.app_context():
            row = m.db.session.get(m.AccountVault, row_id)
            self.assertEqual(row.assigned_to_user_id, bob_id)
            self.assertEqual(row.subscription_label, "Chưa có kết quả")
            m.db.session.delete(row)
            m.db.session.commit()

    def test_household_uses_official_verification(self):
        client = self.web.test_client()
        guide = client.get("/tools/household")
        self.assertEqual(guide.status_code, 200)
        self.assertIn("https://help.netflix.com/vi/node/128339", guide.get_data(as_text=True))
        self.assertNotIn("<form", guide.get_data(as_text=True))
        for result in (
            client.post("/tools/household/start", json={"email": "test@example.invalid"}),
            client.get("/tools/household/status/old-task"),
        ):
            self.assertEqual(result.status_code, 410)
            self.assertFalse(result.get_json()["success"])

    def test_parse_vault_txt_line_matches_nfpro_sample_and_deduplicates_cookies(self):
        m = self.module
        netflix_id = (
            "v%3D3%26ct%3DBgjHlOvcAxL2Apu1VHAUoJV0cd0vjl0wvJY2g45rp77m6NzD0c4xjHjvPGGQT0v7VP2uUW0t"
            "Dm5WtKT04EgoD8OTg20hN04y9Qq7xBW5uU0txE9g1W0HzsAdoOegXWGw06BCYegVFagjT48L0el87QX4AOUuh"
            "DPsYUQNCZd8TTGbLp3VrN6GmpSWhOt_HTT2lMC6uTHS4GRJza7eIU6KBGsWw5a2X9FBNkoswS8m6z1QJMDaf"
            "rm3BzTi0Gtdzuum6OMq5F2rotksy-Cu34f4BVYrWBiUfZmKfFt5HMk285Dgmypiwe_weg--JZkRT_LyQffox"
            "PruLUO6ohA5mmyHa-tfhxm6qrjlaEXLVMkxwRhGITaz_yGt4L64ZuO-HFDAr9HzqqEZ9TON9FwWC-gxvzt-8"
            "1jB90NS39RXkSryCHAmcI91oPsjQTAxmQVKXQ5KRvTCuVYBvxJsR7XZ4TjTan2DOV0OHh7eYqU1qLF7HeqPWV"
            "O_JorLfpJpWnuuyqIXGAYiDgoMxqeRyIt_ZLB4JkO6%26pg%3D42UNTJHDJFDKJMKGHZKFRUT7ZQ%26ch%3D"
            "AQEAEAABABSRgixktYpSboBxFIpRSX_RfxjpwWtMBiE"
        )
        secure_id = "v%3D3%26mac%3DAQEAEQABABR6rhmrd0nuob2se6NPtayZB_LpYGkLC48.%26dt%3D1756815463311"
        repeated_secure = "; ".join([f"SecureNetflixId={secure_id}"] * 6)
        sample_line = (
            f"laplazarubi@gmail.com:hola2008 | ES | STANDARD | 03-11-2026 | +34691680587 (verified) | "
            f"NetflixId={netflix_id}; {repeated_secure} | "
            f"link = https://www.netflix.com/account?nftoken=BgjkwevcAxLDAah5hZT0zuQum6Hr8aar==| "
            f"CONFIG BY : @Nfpro"
        )

        parsed = m.parse_vault_txt_line(sample_line)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["email"], "laplazarubi@gmail.com")
        self.assertEqual(parsed["password"], "hola2008")
        self.assertEqual(parsed["plan"], "Standard")
        expected_cookies = f"NetflixId={netflix_id}; SecureNetflixId={secure_id};"
        self.assertEqual(parsed["cookies"], expected_cookies)

        # Ensure cleaned cookies parse cleanly for Playwright & login-link helpers
        blob = m.parse_cookie_blob(parsed["cookies"])
        self.assertEqual([(c["name"], c["value"]) for c in blob], [
            ("NetflixId", netflix_id),
            ("SecureNetflixId", secure_id),
        ])

    def test_parse_vault_txt_line_handles_diverse_formats_and_ignores_invalid(self):
        m = self.module
        cases = [
            (
                "PREMIUM | NetflixId=abc; SecureNetflixId=def | reordered@example.com:pa:ss:123",
                {"email": "reordered@example.com", "password": "pa:ss:123", "plan": "Premium",
                 "cookies": "NetflixId=abc; SecureNetflixId=def;"},
            ),
            (
                "split@example.com | pass456 | Standard with ads | NetflixId=n1; SecureNetflixId=s1",
                {"email": "split@example.com", "password": "pass456", "plan": "Standard with Ads",
                 "cookies": "NetflixId=n1; SecureNetflixId=s1;"},
            ),
            (
                "adsupper@example.com:pwAds | US | Standard with ADS | NetflixId=n2; SecureNetflixId=s2",
                {"email": "adsupper@example.com", "password": "pwAds", "plan": "Standard with Ads",
                 "cookies": "NetflixId=n2; SecureNetflixId=s2;"},
            ),
            (
                "noads@example.com:pwNoAds | US | Standard No Ads | NetflixId=n3; SecureNetflixId=s3",
                {"email": "noads@example.com", "password": "pwNoAds", "plan": "Standard",
                 "cookies": "NetflixId=n3; SecureNetflixId=s3;"},
            ),
            (
                "Email: labeled@example.com | Password: p789 | Plan: Ultra HD | 2FA: JBSWY3DPEHPK3PXP | "
                "Cookies: NetflixId=a1; Path=/; Domain=.netflix.com; Secure; HttpOnly; SecureNetflixId=b2; SecureNetflixId=b2",
                {"email": "labeled@example.com", "password": "p789", "plan": "Premium",
                 "cookies": "NetflixId=a1; SecureNetflixId=b2;"},
            ),
            (
                "twoseg@example.com:pw1 | BASIC | Extra Member: No | NetflixId=k1 | SecureNetflixId=k2",
                {"email": "twoseg@example.com", "password": "pw1", "plan": "Basic",
                 "cookies": "NetflixId=k1; SecureNetflixId=k2;"},
            ),
            (
                'jsonck@example.com:pw2 | MOBILE | [{"name":"NetflixId","value":"j1"},{"name":"SecureNetflixId","value":"j2"},{"name":"SecureNetflixId","value":"j2"}]',
                {"email": "jsonck@example.com", "password": "pw2", "plan": "Mobile",
                 "cookies": "NetflixId=j1; SecureNetflixId=j2;"},
            ),
            (
                "\ufefftab@example.com\tpassTab\tPremium\tNetflixId=t1; SecureNetflixId=t2",
                {"email": "tab@example.com", "password": "passTab", "plan": "Premium",
                 "cookies": "NetflixId=t1; SecureNetflixId=t2;"},
            ),
            (
                "Email: combo-label@example.com:secret99 | STANDARD",
                {"email": "combo-label@example.com", "password": "secret99", "plan": "Standard", "cookies": ""},
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw[:40]):
                self.assertEqual(m.parse_vault_txt_line(raw), expected)

        for invalid in (
            "",
            "   ",
            "Email | Password | Plan | Cookies",
            "=== NETFLIX HITS ===",
            "CONFIG BY : @Nfpro",
            "only-email@example.com | STANDARD | NetflixId=abc",
        ):
            with self.subTest(invalid=invalid):
                self.assertIsNone(m.parse_vault_txt_line(invalid))

    def test_import_txt_preview_and_upload_routes_with_dedup_and_access_control(self):
        m = self.module
        txt_body = (
            "\ufeff"
            "laplazarubi@gmail.com:hola2008 | ES | STANDARD | 03-11-2026 | +34691680587 (verified) | "
            "NetflixId=nf1; SecureNetflixId=sn1; SecureNetflixId=sn1 | link = https://www.netflix.com/account?nftoken=xyz==| CONFIG BY : @Nfpro\r\n"
            "\r\n"
            "=== HEADER LINE ===\r\n"
            "laplazarubi@gmail.com:hola2008 | ES | STANDARD | NetflixId=nf1; SecureNetflixId=sn1\r\n"
            "prem-user@example.invalid | premPass | PREMIUM | NetflixId=nf2; SecureNetflixId=sn2; SecureNetflixId=sn2\r\n"
        ).encode("utf-8")

        created_emails = ["laplazarubi@gmail.com", "prem-user@example.invalid"]
        try:
            # CTV cannot preview or import TXT
            ctv = self.web.test_client()
            ctv.post("/login", data={"username": "test-alice", "password": self.password})
            ctv_preview = ctv.post(
                "/import_txt/preview",
                data={"txt_file": (io.BytesIO(txt_body), "accounts.txt")},
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            self.assertEqual(ctv_preview.status_code, 403)
            ctv_import = ctv.post(
                "/import_txt",
                data={"txt_file": (io.BytesIO(txt_body), "accounts.txt")},
            )
            self.assertEqual(ctv_import.status_code, 302)

            # Admin preview & import
            admin = self.web.test_client()
            admin.post("/login", data={"username": "test-admin", "password": self.password})

            bad_ext = admin.post(
                "/import_txt/preview",
                data={"txt_file": (io.BytesIO(txt_body), "accounts.csv")},
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            self.assertEqual(bad_ext.status_code, 400)

            preview = admin.post(
                "/import_txt/preview",
                data={"txt_file": (io.BytesIO(txt_body), "accounts.TXT")},
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            self.assertEqual(preview.status_code, 200)
            payload = preview.get_json()
            self.assertTrue(payload["success"])
            self.assertEqual(payload["summary"], {
                "total_lines": 4,
                "new_count": 2,
                "duplicate_db_count": 0,
                "duplicate_file_count": 1,
                "invalid_count": 1,
            })
            self.assertEqual(payload["items"][0]["email"], "laplazarubi@gmail.com")
            self.assertEqual(payload["items"][0]["cookies"], "NetflixId=nf1; SecureNetflixId=sn1;")
            self.assertEqual(payload["items"][0]["plan"], "Standard")
            self.assertEqual(payload["items"][0]["status"], "new")

            # Actual upload
            upload = admin.post(
                "/import_txt",
                data={"txt_file": (io.BytesIO(txt_body), "accounts.txt")},
            )
            self.assertEqual(upload.status_code, 302)
            self.assertTrue(upload.headers["Location"].endswith("#view-vault"))

            with self.web.app_context():
                acc1 = m.AccountVault.query.filter_by(email="laplazarubi@gmail.com").one()
                self.assertEqual(acc1.password, "hola2008")
                self.assertEqual(acc1.plan, "Standard")
                self.assertEqual(acc1.cookies, "NetflixId=nf1; SecureNetflixId=sn1;")
                self.assertEqual(acc1.status, "Chưa Check")

                acc2 = m.AccountVault.query.filter_by(email="prem-user@example.invalid").one()
                self.assertEqual(acc2.password, "premPass")
                self.assertEqual(acc2.plan, "Premium")
                self.assertEqual(acc2.cookies, "NetflixId=nf2; SecureNetflixId=sn2;")

            # Re-previewing same file now flags both accounts as duplicate_db
            re_preview = admin.post(
                "/import_txt/preview",
                data={"txt_file": (io.BytesIO(txt_body), "accounts.txt")},
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            self.assertEqual(re_preview.status_code, 200)
            self.assertEqual(re_preview.get_json()["summary"]["new_count"], 0)
            self.assertEqual(re_preview.get_json()["summary"]["duplicate_db_count"], 3)

            # Dashboard renders the TXT import form and imported accounts
            dashboard_html = admin.get("/").get_data(as_text=True)
            self.assertIn('action="/import_txt"', dashboard_html)
            self.assertIn("laplazarubi@gmail.com", dashboard_html)
            self.assertIn("prem-user@example.invalid", dashboard_html)
        finally:
            with self.web.app_context():
                m.AccountVault.query.filter(m.AccountVault.email.in_(created_emails)).delete()
                m.db.session.commit()

    def test_standard_with_ads_is_separated_from_standard_and_batch_check_skips_death(self):
        m = self.module
        emails = ["std-only@example.invalid", "std-ads@example.invalid"]
        with self.web.app_context():
            std_row = m.AccountVault(email=emails[0], password="p1", plan=m.normalize_plan("STANDARD"), status="Chưa Check")
            ads_row = m.AccountVault(email=emails[1], password="p2", plan=m.normalize_plan("Standard with ADS"), status="Chưa Check")
            m.db.session.add_all([std_row, ads_row])
            m.db.session.commit()
            std_id, ads_id = std_row.id, ads_row.id

        try:
            with self.web.app_context():
                std_only = m.AccountVault.unassigned_candidates("Standard").filter(
                    m.AccountVault.id.in_([std_id, ads_id])
                ).all()
                ads_only = m.AccountVault.unassigned_candidates("Standard with Ads").filter(
                    m.AccountVault.id.in_([std_id, ads_id])
                ).all()
                self.assertEqual([r.id for r in std_only], [std_id])
                self.assertEqual([r.id for r in ads_only], [ads_id])

            admin_html = self.dashboard("test-admin")
            self.assertIn('<option value="Standard with Ads">Standard with Ads</option>', admin_html)
            self.assertIn("Standard Ads", admin_html)
            self.assertIn("row.dataset.result !== 'DEATH'", admin_html)

            ctv_html = self.dashboard("test-alice")
            self.assertIn('<option value="Standard with Ads">Standard with Ads</option>', ctv_html)
        finally:
            with self.web.app_context():
                m.AccountVault.query.filter(m.AccountVault.email.in_(emails)).delete()
                m.db.session.commit()

    def test_extract_and_persist_netflix_account_info_matches_requested_format(self):
        m = self.module
        runtime_json = {
            "reactContext": {
                "models": {
                    "userInfo": {
                        "data": {
                            "countryOfSignup": "ES",
                            "memberSince": "2022-11-18",
                            "emailAddress": "naiaalberdi@gmail.com",
                        }
                    },
                    "membership": {
                        "data": {
                            "localizedPlanName": "Standard",
                            "nextBillingDate": "18 December 2026",
                            "paymentMethods": [
                                {"mopType": "VISA", "lastFour": "2102"},
                            ],
                        }
                    },
                }
            },
            "falcorCache": {
                "profiles": {
                    "g1": {"summary": {"value": {"profileName": "Sora"}}},
                    "g2": {"summary": {"value": {"profileName": "Runa"}}},
                    "g3": {"summary": {"value": {"profileName": "Jack"}}},
                    "g4": {"summary": {"value": {"profileName": "David"}}},
                    "g5": {"summary": {"value": {"profileName": "Infantil"}}},
                }
            },
        }
        info = m.extract_netflix_account_info(runtime_json=runtime_json, status_code="LIVE")
        expected_text = (
            "Status: Active\n"
            "Region: Spain\n"
            "Member Since: 18 Nov 2022\n"
            "Plan: Standard\n"
            "Payment: VISA - 2102 ( 1 CC )\n"
            "Next Billing: 18 Dec 2026\n"
            "Profiles: Sora, Runa, Jack, David, Infantil\n"
            "Email: naiaalberdi@gmail.com"
        )
        self.assertEqual(m.format_account_info_text(info), expected_text)

        # HTML escaped + Spanish body fallback test
        html_escaped = (
            '<script>var x = {"countryOfSignup":"ES","emailAddress":"es\\x40example.com",'
            '"profileName":"Ana"};</script>'
        )
        spanish_body = (
            "Miembro desde: 18 de noviembre de 2022\n"
            "Plan: Estándar con anuncios\n"
            "MASTERCARD •••• 9988\n"
            "Próximo pago: 18 de diciembre de 2026"
        )
        info_es = m.extract_netflix_account_info(html=html_escaped, body_text=spanish_body, status_code="LIVE")
        self.assertEqual(info_es["region"], "Spain")
        self.assertEqual(info_es["member_since"], "18 Nov 2022")
        self.assertEqual(info_es["plan"], "Standard with Ads")
        self.assertEqual(info_es["payment"], "MASTERCARD - 9988 ( 1 CC )")
        self.assertEqual(info_es["next_billing"], "18 Dec 2026")
        self.assertEqual(info_es["profiles"], ["Ana"])
        self.assertEqual(info_es["email"], "es@example.com")

        # End-to-end persistence via /check_account and clearing via /reset_vault
        client = self.web.test_client()
        client.post("/login", data={"username": "test-admin", "password": self.password})
        email = "naiaalberdi@gmail.com"
        with self.web.app_context():
            row = m.AccountVault(
                email=email,
                password="pw",
                plan="Unknown Plan",
                cookies="NetflixId=live123; SecureNetflixId=sec123;",
            )
            m.db.session.add(row)
            m.db.session.commit()
            row_id = row.id

        try:
            import json as _json
            embedded_html = (
                "<html><head><script>"
                f"netflix.reactContext = {_json.dumps(runtime_json['reactContext']).replace('@', r'\\x40')};"
                f"netflix.falcorCache = {_json.dumps(runtime_json['falcorCache'])};"
                "</script></head><body>"
                "Next billing date: 18 Dec 2026 "
                '<a href="/changeplan">Change plan</a>'
                "</body></html>"
            )

            class FakeAccountResp:
                url = "https://www.netflix.com/YourAccount"
                ok = True
                text = embedded_html

            with patch.object(m.requests, "Session") as session_cls, patch.object(m, "sync_playwright") as playwright:
                session_cls.return_value.get.return_value = FakeAccountResp()
                res = client.post(f"/check_account/{row_id}")
                playwright.assert_not_called()

            self.assertEqual(res.status_code, 200)
            acc_json = res.get_json()["account"]
            self.assertEqual(acc_json["plan"], "Standard")
            self.assertEqual(acc_json["account_info_text"], expected_text)
            self.assertEqual(acc_json["account_info"]["region"], "Spain")
            self.assertEqual(acc_json["account_info"]["profiles"], ["Sora", "Runa", "Jack", "David", "Infantil"])

            page_html = client.get("/").get_data(as_text=True)
            self.assertIn("modalAccountInfo", page_html)
            self.assertIn("Spain", page_html)
            self.assertIn("18 Dec 2026", page_html)

            reset_res = client.post(f"/reset_vault/{row_id}")
            self.assertEqual(reset_res.status_code, 200)
            with self.web.app_context():
                refreshed = m.db.session.get(m.AccountVault, row_id)
                self.assertIsNone(refreshed.account_info)
        finally:
            with self.web.app_context():
                m.AccountVault.query.filter_by(email=email).delete()
                m.db.session.commit()

    def test_collect_fetches_all_profiles_payment_and_next_billing_from_subpages(self):
        m = self.module
        # Merging profiles unions instead of keeping only the first active profile
        merged = m.merge_account_info(
            {"profiles": ["AMJ"], "plan": "Premium"},
            {"profiles": ["AMJ", "Sara", "Naia", "Ana", "Add Profile"], "next_billing": "4 Jan 2027"},
        )
        self.assertEqual(merged["profiles"], ["AMJ", "Sara", "Naia", "Ana"])
        self.assertEqual(merged["next_billing"], "4 Jan 2027")

        # Multi-line Next payment & brand-on-separate-line payment parsing
        multiline_body = (
            "Membership details\n"
            "Next payment\n"
            "4 January 2027\n"
            "VISA\n"
            "• • • • 2102\n"
        )
        parsed_ml = m.extract_netflix_account_info(body_text=multiline_body, status_code="LIVE")
        self.assertEqual(parsed_ml["next_billing"], "4 Jan 2027")
        self.assertEqual(parsed_ml["payment"], "VISA - 2102 ( 1 CC )")

        # Simulate /YourAccount having only 1 active profile (AMJ) and no payment/next_billing,
        # then /account/membership returning payment & next_billing and /profiles/manage returning all 4 profiles over HTTP
        initial_html = (
            '<html><head><script>netflix.reactContext = {'
            '"models":{'
            '"userInfo":{"data":{"countryOfSignup":"ES","memberSince":"2020-12-04","emailAddress":"saravarasg011@gmail.com","profileName":"AMJ"}},'
            '"membership":{"data":{"localizedPlanName":"Premium"}}'
            '}};</script></head><body>Member since 4 Dec 2020</body></html>'
        )
        membership_html = (
            '<html><body><div data-uia="plan-name">Premium</div>'
            '<div data-uia="next-billing-date">4 January 2027</div>'
            '<img alt="VISA" data-uia="mop-logo" /><div data-uia="payment-info">•••• 2102</div></body></html>'
        )
        profiles_html = (
            '<html><body>'
            '<span class="profile-name">AMJ</span>'
            '<span class="profile-name">Sara</span>'
            '<span class="profile-name">Naia</span>'
            '<span class="profile-name">Ana</span>'
            '<span class="profile-name">Add Profile</span>'
            '</body></html>'
        )

        class FakeHttpResponse:
            def __init__(self, url, text):
                self.url = url
                self.ok = True
                self.text = text

        class FakeSession:
            def get(self, url, **_kwargs):
                if "membership" in url:
                    return FakeHttpResponse(url, membership_html)
                if "profiles/manage" in url:
                    return FakeHttpResponse(url, profiles_html)
                return FakeHttpResponse(url, initial_html)

        collected = m._collect_netflix_account_info(FakeSession(), initial_html, "LIVE")

        self.assertEqual(collected["region"], "Spain")
        self.assertEqual(collected["member_since"], "4 Dec 2020")
        self.assertEqual(collected["plan"], "Premium")
        self.assertEqual(collected["payment"], "VISA - 2102 ( 1 CC )")
        self.assertEqual(collected["next_billing"], "4 Jan 2027")
        self.assertEqual(collected["profiles"], ["AMJ", "Sara", "Naia", "Ana"])
        self.assertEqual(collected["email"], "saravarasg011@gmail.com")

    def test_http_embedded_json_handles_json_parse_and_escaped_quotes(self):
        m = self.module
        html_sample = (
            "<html><head><script>"
            r"""netflix.reactContext = JSON.parse("{\"models\":{\"userInfo\":{\"data\":{\"countryOfSignup\":\"US\",\"emailAddress\":\"o'brien@example.com\",\"membershipStatus\":\"CURRENT_MEMBER\"}}}}");"""
            r"""netflix.falcorCache = {"profiles":{"p1":{"summary":{"value":{"profileName":"O\'Brien"}}}}};"""
            "</script></head><body>Account</body></html>"
        )
        runtime, extra = m._extract_embedded_runtime_json(html_sample)
        self.assertIsInstance(runtime, dict)
        self.assertEqual(runtime["reactContext"]["models"]["userInfo"]["data"]["countryOfSignup"], "US")
        self.assertEqual(runtime["falcorCache"]["profiles"]["p1"]["summary"]["value"]["profileName"], "O'Brien")
        self.assertEqual(extra, [])

        # Confirm vault batch check uses concurrent worker pool and includes Death recheck button
        admin_html = self.dashboard("test-admin")
        self.assertIn("const concurrency = Math.min(5, rows.length);", admin_html)
        self.assertIn('id="btn-batch-check-death"', admin_html)
        self.assertIn("batchCheckDeathAccounts()", admin_html)
        self.assertIn("row.dataset.result === 'DEATH'", admin_html)

    def test_vault_plan_cards_show_alive_and_death_breakdown(self):
        m = self.module
        emails = [
            "p-alive@example.invalid", "p-dead@example.invalid",
            "s-alive@example.invalid", "s-exp@example.invalid",
            "a-alive@example.invalid", "a-dead@example.invalid",
        ]
        with self.web.app_context():
            rows = [
                m.AccountVault(email=emails[0], plan="Premium", status="Đã Live", subscription_check="LIVE"),
                m.AccountVault(email=emails[1], plan="Premium", status="Dead", subscription_check="DEAD"),
                m.AccountVault(email=emails[2], plan="Standard", status="Chưa Check"),
                m.AccountVault(email=emails[3], plan="Standard", status="Hết hạn", subscription_check="EXPIRED"),
                m.AccountVault(email=emails[4], plan="Standard with Ads", status="Đã Cấp", subscription_check="LIVE"),
                m.AccountVault(email=emails[5], plan="Standard with Ads", status="Dead", subscription_check="DEAD"),
            ]
            m.db.session.add_all(rows)
            m.db.session.commit()

        try:
            html = self.dashboard("test-admin")
            self.assertIn('id="vault-premium-count" class="text-2xl font-black text-purple-700">2<', html)
            self.assertIn('id="vault-premium-alive">1<', html)
            self.assertIn('id="vault-premium-death">1<', html)
            self.assertIn('id="vault-standard-count" class="text-2xl font-black text-blue-700">2<', html)
            self.assertIn('id="vault-standard-alive">1<', html)
            self.assertIn('id="vault-standard-death">1<', html)
            self.assertIn('id="vault-standard-ads-count" class="text-2xl font-black text-amber-700">2<', html)
            self.assertIn('id="vault-standard-ads-alive">1<', html)
            self.assertIn('id="vault-standard-ads-death">1<', html)
        finally:
            with self.web.app_context():
                m.AccountVault.query.filter(m.AccountVault.email.in_(emails)).delete()
                m.db.session.commit()

    def test_fetch_account_prioritizes_oldest_viewing_history_and_switches_profile_to_vietnamese(self):
        m = self.module
        from datetime import datetime as dt

        # 1. Per-profile viewing activity collection via Netflix 2026 GraphQL ViewingHistoryPaginated
        class FakeViewingResp:
            def __init__(self, url, payload):
                self.url = url
                self.ok = True
                self.text = ""
                self._payload = payload

            def json(self):
                return self._payload

        ts_feb = int(dt(2026, 2, 3, 12, 0).timestamp() * 1000)
        ts_jan = int(dt(2026, 1, 10, 12, 0).timestamp() * 1000)

        class FakeViewingSession:
            def post(self, url, json=None, **_kwargs):
                guid = ((json or {}).get("variables") or {}).get("profileGuid", "")
                if guid == "GUID_ACTIVE_000001":
                    return FakeViewingResp(url, {
                        "data": {"profile": {"guid": guid, "viewingHistoryPaginated": {
                            "edges": [{"node": {"lastWatchedTimeMs": ts_feb}}]
                        }}}
                    })
                if guid == "GUID_QUIET_0000002":
                    return FakeViewingResp(url, {
                        "data": {"profile": {"guid": guid, "viewingHistoryPaginated": {
                            "edges": [{"node": {"lastWatchedTimeMs": ts_jan}}]
                        }}}
                    })
                if guid == "GUID_KIDS_00000003":
                    return FakeViewingResp(url, {
                        "data": {"profile": {"guid": guid, "viewingHistoryPaginated": {"edges": []}}}
                    })
                return FakeViewingResp(url, {"data": {"profile": {"viewingHistoryPaginated": {"edges": []}}}})

            def get(self, url, **_kwargs):
                return FakeViewingResp(url, {})

        viewing = m._collect_viewing_activity_http(
            FakeViewingSession(),
            [
                {"guid": "GUID_ACTIVE_000001", "name": "Anna", "is_kids": False},
                {"guid": "GUID_QUIET_0000002", "name": "Minh", "is_kids": False},
                {"guid": "GUID_KIDS_00000003", "name": "Kids", "is_kids": True},
            ],
            build_id="",
        )
        self.assertEqual(viewing["last_watched"], "03/02/2026")
        self.assertEqual(viewing["last_watched_iso"], "2026-02-03")
        self.assertEqual(viewing["target_profile"]["guid"], "GUID_QUIET_0000002")
        self.assertEqual(viewing["target_profile"]["name"], "Minh")
        self.assertEqual(viewing["target_profile"]["last_watched"], "10/01/2026")

        # Real Netflix timestamp from ViewingHistoryPaginated (1796311858255 -> 03/12/2026) & Indonesian date formatting
        v_ok, v_dt = m._extract_latest_watch_from_viewing_payload(data={
            "data": {"profile": {"viewingHistoryPaginated": {"edges": [{"node": {"lastWatchedTimeMs": 1796311858255}}]}}}
        })
        self.assertTrue(v_ok)
        self.assertEqual(v_dt.strftime("%d/%m/%Y"), "03/12/2026")
        self.assertEqual(m._format_netflix_date("2 Januari 2027"), "2 Jan 2027")

        # Empty SPA HTML shell mentioning viewingactivity must NOT be falsely classified as "Chưa xem"
        spa_ok, spa_dt = m._extract_latest_watch_from_viewing_payload(
            html_text="<html><script>window.routes=['/viewingactivity'];</script><body></body></html>"
        )
        self.assertFalse(spa_ok)
        self.assertIsNone(spa_dt)

        # Apollo GraphQL Profile objects with `name` + `guid` are extracted properly
        apollo_entries = m._extract_profile_entries_from_sources([], (
            '<script>{"Profile:{\\"guid\\":\\"XKSAJQB3RJCGNPPXPDL7SO6WBQ\\"}":'
            '{"__typename":"Profile","guid":"XKSAJQB3RJCGNPPXPDL7SO6WBQ","name":"Christie"}}</script>'
        ))
        self.assertEqual(apollo_entries[0]["guid"], "XKSAJQB3RJCGNPPXPDL7SO6WBQ")
        self.assertEqual(apollo_entries[0]["name"], "Christie")

        # 2. HTTP language switcher uses Netflix 2026 GraphQL LanguageSettingsTemplateSaveLanguages with vi-<REGION>
        class FakeLangResp:
            url = "https://www.netflix.com/graphql"
            ok = True
            text = '{"data":{"setProfileLanguages":{"ok":true}}}'

            def json(self):
                return {"data": {"setProfileLanguages": {"ok": True}}}

        with patch.object(m.requests, "Session") as sess_cls, patch.object(m, "sync_playwright") as pw:
            sess_cls.return_value.post.return_value = FakeLangResp()
            ok, msg = m.switch_netflix_profile_to_vietnamese(
                "NetflixId=abc; SecureNetflixId=def",
                profile_guid="XKSAJQB3RJCGNPPXPDL7SO6WBQ",
                profile_name="Christie",
                region_code="PH",
            )
            self.assertTrue(ok)
            self.assertIn("Tiếng Việt", msg)
            post_args = sess_cls.return_value.post.call_args
            self.assertEqual(post_args.args[0], "https://www.netflix.com/graphql")
            sent_json = post_args.kwargs["json"]
            self.assertEqual(sent_json["operationName"], "LanguageSettingsTemplateSaveLanguages")
            self.assertEqual(sent_json["variables"]["primaryLanguage"], "vi-PH")
            self.assertEqual(sent_json["variables"]["profileGuid"], "XKSAJQB3RJCGNPPXPDL7SO6WBQ")
            self.assertEqual(sent_json["extensions"]["persistedQuery"]["id"], "f56540ec-347c-406f-8685-4d79f5c25055")
            pw.assert_not_called()

        # 3. /fetch_account picks account watched on 3-2-2026 over account watched on 4-12-2026
        client = self.web.test_client()
        client.post("/login", data={"username": "test-admin", "password": self.password})
        emails = ["recent-dec@example.invalid", "older-feb@example.invalid"]
        with self.web.app_context():
            acc_recent = m.AccountVault(
                email=emails[0], password="pw1", plan="Premium",
                cookies="NetflixId=recent; SecureNetflixId=s1;", status="Chưa Check",
            )
            acc_older = m.AccountVault(
                email=emails[1], password="pw2", plan="Premium",
                cookies="NetflixId=older; SecureNetflixId=s2;", status="Chưa Check",
            )
            m.db.session.add_all([acc_recent, acc_older])
            m.db.session.commit()
            recent_id, older_id = acc_recent.id, acc_older.id

        def fake_check(cookie_text):
            if "recent" in cookie_text:
                m._last_check_details.info = {
                    "status": "Active",
                    "plan": "Premium",
                    "profiles": ["John"],
                    "last_watched": "04/12/2026",
                    "last_watched_iso": "2026-12-04",
                    "target_profile": {"guid": "GUID_JOHN_0000001", "name": "John", "last_watched": "04/12/2026"},
                }
                m._last_check_details.auth_url = "AUTH_RECENT_12345"
                return "LIVE", "Cookie hoạt động."
            m._last_check_details.info = {
                "status": "Active",
                "plan": "Premium",
                "profiles": ["Anna", "Minh"],
                "last_watched": "03/02/2026",
                "last_watched_iso": "2026-02-03",
                "target_profile": {"guid": "GUID_MINH_0000002", "name": "Minh", "last_watched": "10/01/2026"},
            }
            m._last_check_details.auth_url = "AUTH_OLDER_12345"
            return "LIVE", "Cookie hoạt động."

        try:
            with patch.object(m, "check_netflix_cookie_live", side_effect=fake_check), patch.object(
                m, "switch_netflix_profile_to_vietnamese", return_value=(True, "Đã đổi hồ sơ 'Minh' sang Tiếng Việt.")
            ) as mock_lang, patch.object(
                m, "get_netflix_login_url", return_value="https://netflix.com/?nftoken=OLDEST_TOKEN"
            ):
                res = client.post("/fetch_account", json={"plan": "Premium"})

            self.assertEqual(res.status_code, 200)
            body = res.get_json()
            self.assertTrue(body["success"])
            # Must pick older-feb (03/02/2026) even though recent-dec (04/12/2026) had lower DB id!
            self.assertEqual(body["account"]["id"], older_id)
            self.assertEqual(body["account"]["email"], "older-feb@example.invalid")
            self.assertEqual(body["account"]["last_watched_label"], "03/02/2026")
            self.assertEqual(body["selected_profile"]["name"], "Minh")
            self.assertTrue(body["selected_profile"]["language_switched"])
            mock_lang.assert_called_once()
            self.assertEqual(mock_lang.call_args.kwargs["profile_guid"], "GUID_MINH_0000002")
            self.assertEqual(mock_lang.call_args.kwargs["profile_name"], "Minh")

            with self.web.app_context():
                self.assertFalse(m.db.session.get(m.AccountVault, recent_id).is_allocated)
                self.assertEqual(m.db.session.get(m.AccountVault, recent_id).last_watched_label, "04/12/2026")
                self.assertTrue(m.db.session.get(m.AccountVault, older_id).is_allocated)
                self.assertEqual(m.db.session.get(m.AccountVault, older_id).last_watched_label, "03/02/2026")
        finally:
            with self.web.app_context():
                m.AccountVault.query.filter(m.AccountVault.email.in_(emails)).delete()
                m.db.session.commit()

    def test_vietnamese_profile_detection_skips_viewing_history_and_sends_account_directly(self):
        m = self.module

        # 1. Language scalar & Vietnamese matching (including Apollo refs, excluding non-Vietnamese strings)
        self.assertTrue(m._is_vietnamese_language("vi"))
        self.assertTrue(m._is_vietnamese_language("vi-VN"))
        self.assertTrue(m._is_vietnamese_language("vi-PH"))
        self.assertTrue(m._is_vietnamese_language("Tiếng Việt"))
        self.assertTrue(m._is_vietnamese_language({"id": "vi-ES", "name": "Tiếng Việt"}))
        self.assertTrue(m._is_vietnamese_language({"__ref": 'Language:{"id":"vi-US"}'}))
        self.assertFalse(m._is_vietnamese_language("en-US"))
        self.assertFalse(m._is_vietnamese_language("video"))
        self.assertFalse(m._is_vietnamese_language({"id": "vi-VN", "isSelected": False}))

        # 2. `/settings/language/<guid>` parsing must NOT false-positive on unselected vi option or secondary checkbox
        en_lang_page = (
            '<html><body>'
            '<input type="radio" name="displayLanguage" value="en-US" checked />'
            '<input type="radio" name="displayLanguage" value="vi-PH" /> Tiếng Việt'
            '<input type="checkbox" name="secondaryLanguages" value="vi" checked />'
            '<script>{"availableLanguages":["en-US","vi-PH"],"primaryLanguage":"en-US"}</script>'
            '</body></html>'
        )
        self.assertEqual(m._extract_selected_language_from_page(en_lang_page, guid="GUID_EN_00000001"), "en-US")
        self.assertFalse(m._is_vietnamese_language(m._extract_selected_language_from_page(en_lang_page, guid="GUID_EN_00000001")))

        vi_radio_page = (
            '<html><body>'
            '<input type="radio" name="displayLanguage" value="en-US" />'
            '<input type="radio" name="displayLanguage" value="vi-VN" checked /> Tiếng Việt'
            '</body></html>'
        )
        self.assertEqual(m._extract_selected_language_from_page(vi_radio_page, guid="GUID_VI_00000002"), "vi-VN")

        vi_apollo_page = (
            '<html><script type="application/json">'
            '{"Profile:{\\"guid\\":\\"GUID_VI_00000002\\"}":'
            '{"__typename":"Profile","guid":"GUID_VI_00000002","name":"Linh","primaryLanguage":"vi-PH"}}'
            '</script><body>Language</body></html>'
        )
        self.assertEqual(m._extract_selected_language_from_page(vi_apollo_page, guid="GUID_VI_00000002"), "vi-PH")

        # 3. _collect_netflix_account_info skips _collect_viewing_activity_http when a profile already has Vietnamese
        class FakeResp:
            def __init__(self, url, text):
                self.url = url
                self.ok = True
                self.text = text

        html_with_vi_profile = (
            '<html><head><script>netflix.reactContext = {'
            '"models":{"userInfo":{"data":{"countryOfSignup":"US","emailAddress":"hasvi@example.invalid","membershipStatus":"CURRENT_MEMBER"}},'
            '"membership":{"data":{"localizedPlanName":"Premium","nextBillingDate":"10 Jan 2027","paymentMethods":[{"mopType":"VISA","lastFour":"1111"}]}}}'
            '}; netflix.falcorCache = {"profiles":{'
            '"GUID_EN_00000001":{"summary":{"value":{"guid":"GUID_EN_00000001","profileName":"Alex","language":"en"}}},'
            '"GUID_VI_00000002":{"summary":{"value":{"guid":"GUID_VI_00000002","profileName":"Linh","language":"vi-US"}}}'
            '}};</script></head><body>Next payment 10 Jan 2027</body></html>'
        )

        class FakeSessionNoExtra:
            def __init__(self):
                self.get_urls = []
                self.post_urls = []

            def get(self, url, **_kwargs):
                self.get_urls.append(url)
                return FakeResp(url, html_with_vi_profile)

            def post(self, url, **_kwargs):
                self.post_urls.append(url)
                return FakeResp(url, "{}")

        sess_vi = FakeSessionNoExtra()
        with patch.object(m, "_collect_viewing_activity_http", side_effect=AssertionError("Must NOT check viewing history")) as mock_vh:
            collected_vi = m._collect_netflix_account_info(sess_vi, html_with_vi_profile, "LIVE")
            mock_vh.assert_not_called()

        self.assertTrue(collected_vi["has_vietnamese_profile"])
        self.assertEqual(collected_vi["target_profile"]["guid"], "GUID_VI_00000002")
        self.assertEqual(collected_vi["target_profile"]["name"], "Linh")
        self.assertTrue(collected_vi["target_profile"]["already_vietnamese"])
        self.assertNotIn("last_watched", collected_vi)
        self.assertIn("Target Profile: Linh (Sẵn Tiếng Việt)", m.format_account_info_text(collected_vi))

        # 3b. When /YourAccount omits language, checks `/settings/language/<guid>` first and skips viewing history upon finding Vietnamese
        html_no_lang = (
            '<html><head><script>netflix.reactContext = {'
            '"models":{"userInfo":{"data":{"countryOfSignup":"PH","emailAddress":"subvi@example.invalid","membershipStatus":"CURRENT_MEMBER"}},'
            '"membership":{"data":{"localizedPlanName":"Premium","nextBillingDate":"10 Jan 2027","paymentMethods":[{"mopType":"VISA","lastFour":"2222"}]}}}'
            '}; netflix.falcorCache = {"profiles":{'
            '"GUID_EN_00000001":{"summary":{"value":{"guid":"GUID_EN_00000001","profileName":"Alex"}}},'
            '"GUID_VI_00000002":{"summary":{"value":{"guid":"GUID_VI_00000002","profileName":"Linh"}}}'
            '}};</script></head><body>Next payment 10 Jan 2027</body></html>'
        )

        class FakeSessionLangPage:
            def __init__(self):
                self.visited = []

            def get(self, url, **_kwargs):
                self.visited.append(url)
                if "GUID_EN_00000001" in url:
                    return FakeResp(url, en_lang_page)
                if "GUID_VI_00000002" in url:
                    return FakeResp(url, vi_apollo_page)
                return FakeResp(url, html_no_lang)

        sess_sub = FakeSessionLangPage()
        with patch.object(m, "_collect_viewing_activity_http", side_effect=AssertionError("Must NOT check viewing history")):
            collected_sub = m._collect_netflix_account_info(sess_sub, html_no_lang, "LIVE")

        self.assertTrue(collected_sub["has_vietnamese_profile"])
        self.assertEqual(collected_sub["target_profile"]["guid"], "GUID_VI_00000002")
        self.assertTrue(any("/settings/language/GUID_VI_00000002" in u for u in sess_sub.visited))

        # 4. /fetch_account short-circuits when first unchecked account already has Vietnamese (no extra scan, no language switch)
        client = self.web.test_client()
        client.post("/login", data={"username": "test-admin", "password": self.password})
        emails = ["vi-first@example.invalid", "nonvi-second@example.invalid"]
        with self.web.app_context():
            acc_vi = m.AccountVault(
                email=emails[0], password="pw1", plan="Standard",
                cookies="NetflixId=vi_ready; SecureNetflixId=s1;", status="Chưa Check",
            )
            acc_other = m.AccountVault(
                email=emails[1], password="pw2", plan="Standard",
                cookies="NetflixId=non_vi; SecureNetflixId=s2;", status="Chưa Check",
            )
            m.db.session.add_all([acc_vi, acc_other])
            m.db.session.commit()
            vi_id, other_id = acc_vi.id, acc_other.id

        checked_cookies = []

        def fake_check_vi_first(cookie_text):
            checked_cookies.append(cookie_text)
            if "vi_ready" in cookie_text:
                m._last_check_details.info = {
                    "status": "Active",
                    "plan": "Standard",
                    "profiles": ["Alex", "Linh"],
                    "has_vietnamese_profile": True,
                    "target_profile": {
                        "guid": "GUID_VI_00000002",
                        "name": "Linh",
                        "language": "vi-VN",
                        "already_vietnamese": True,
                        "last_watched": "",
                    },
                }
                return "LIVE", "Cookie hoạt động."
            m._last_check_details.info = {
                "status": "Active",
                "plan": "Standard",
                "profiles": ["John"],
                "has_vietnamese_profile": False,
                "never_watched": True,
                "last_watched": "Chưa xem",
                "target_profile": {"guid": "GUID_JOHN_0000001", "name": "John", "last_watched": "Chưa xem"},
            }
            return "LIVE", "Cookie hoạt động."

        try:
            with patch.object(m, "check_netflix_cookie_live", side_effect=fake_check_vi_first), patch.object(
                m, "switch_netflix_profile_to_vietnamese", side_effect=AssertionError("Must NOT switch language")
            ) as mock_switch, patch.object(
                m, "get_netflix_login_url", return_value="https://netflix.com/?nftoken=VI_DIRECT_TOKEN"
            ):
                res = client.post("/fetch_account", json={"plan": "Standard"})

            self.assertEqual(res.status_code, 200)
            body = res.get_json()
            self.assertTrue(body["success"])
            self.assertEqual(body["account"]["id"], vi_id)
            self.assertTrue(body["account"]["has_vietnamese_profile"])
            self.assertEqual(body["selected_profile"]["name"], "Linh")
            self.assertTrue(body["selected_profile"]["already_vietnamese"])
            self.assertFalse(body["selected_profile"]["language_switched"])
            self.assertIn("sẵn Tiếng Việt", body["selected_profile"]["language_message"])
            mock_switch.assert_not_called()
            # Must short-circuit after first account and NOT scan the second account!
            self.assertEqual(len(checked_cookies), 1)
            self.assertIn("vi_ready", checked_cookies[0])

            # 5. Also verify /check_account/<id> with allocate=True skips language switch when already Vietnamese
            with self.web.app_context():
                acc_row = m.db.session.get(m.AccountVault, other_id)
                acc_row.cookies = "NetflixId=vi_ready_row; SecureNetflixId=s3;"
                m.db.session.commit()

            with patch.object(m, "check_netflix_cookie_live", side_effect=fake_check_vi_first), patch.object(
                m, "switch_netflix_profile_to_vietnamese", side_effect=AssertionError("Must NOT switch language")
            ) as mock_switch_row, patch.object(
                m, "get_netflix_login_url", return_value="https://netflix.com/?nftoken=VI_ROW_TOKEN"
            ):
                row_res = client.post(f"/check_account/{other_id}", json={"allocate": True})

            self.assertEqual(row_res.status_code, 200)
            row_body = row_res.get_json()
            self.assertTrue(row_body["allocated"])
            self.assertTrue(row_body["selected_profile"]["already_vietnamese"])
            self.assertFalse(row_body["selected_profile"]["language_switched"])
            mock_switch_row.assert_not_called()
        finally:
            with self.web.app_context():
                m.AccountVault.query.filter(m.AccountVault.email.in_(emails)).delete()
                m.db.session.commit()

        # 6. Pre-checked Vietnamese account in DB is sent straight away without scanning other unchecked accounts,
        #    and when no profile has Vietnamese, _collect_netflix_account_info falls back to viewing history.
        html_en_only = (
            '<html><head><script>netflix.reactContext = {'
            '"models":{"userInfo":{"data":{"countryOfSignup":"US","emailAddress":"enonly@example.invalid","membershipStatus":"CURRENT_MEMBER"}},'
            '"membership":{"data":{"localizedPlanName":"Premium","nextBillingDate":"10 Jan 2027","paymentMethods":[{"mopType":"VISA","lastFour":"3333"}]}}}'
            '}; netflix.falcorCache = {"profiles":{'
            '"GUID_EN_00000001":{"summary":{"value":{"guid":"GUID_EN_00000001","profileName":"Alex","language":"en-US"}}}'
            '}};</script></head><body>Next payment 10 Jan 2027</body></html>'
        )
        class FakeSessionEnOnly:
            def get(self, url, **_kwargs):
                return FakeResp(url, html_en_only)

        with patch.object(
            m, "_collect_viewing_activity_http",
            return_value={
                "last_watched": "05/03/2026",
                "last_watched_iso": "2026-03-05",
                "target_profile": {"guid": "GUID_EN_00000001", "name": "Alex", "last_watched": "05/03/2026"},
            },
        ) as mock_vh_fallback:
            collected_en = m._collect_netflix_account_info(FakeSessionEnOnly(), html_en_only, "LIVE")
            mock_vh_fallback.assert_called_once()
        self.assertFalse(collected_en["has_vietnamese_profile"])
        self.assertEqual(collected_en["last_watched"], "05/03/2026")

        pre_emails = ["unchecked-a@example.invalid", "prechecked-vi@example.invalid"]
        with self.web.app_context():
            acc_u = m.AccountVault(
                email=pre_emails[0], password="pw1", plan="Basic",
                cookies="NetflixId=non_vi_a; SecureNetflixId=s1;", status="Chưa Check",
            )
            acc_pre = m.AccountVault(
                email=pre_emails[1], password="pw2", plan="Basic",
                cookies="NetflixId=vi_ready_pre; SecureNetflixId=s2;", status="Đã Live", subscription_check="LIVE",
            )
            acc_pre.record_account_info({
                "status": "Active",
                "plan": "Basic",
                "profiles": ["Linh"],
                "has_vietnamese_profile": True,
                "target_profile": {"guid": "GUID_VI_00000002", "name": "Linh", "language": "vi-VN", "already_vietnamese": True},
            })
            m.db.session.add_all([acc_u, acc_pre])
            m.db.session.commit()
            pre_id = acc_pre.id

        checked_pre = []

        def fake_check_pre(cookie_text):
            checked_pre.append(cookie_text)
            st, msg = fake_check_vi_first(cookie_text)
            if isinstance(m._last_check_details.info, dict):
                m._last_check_details.info = dict(m._last_check_details.info, plan="Basic")
            return st, msg

        try:
            with patch.object(m, "check_netflix_cookie_live", side_effect=fake_check_pre), patch.object(
                m, "switch_netflix_profile_to_vietnamese", side_effect=AssertionError("Must NOT switch language")
            ), patch.object(
                m, "get_netflix_login_url", return_value="https://netflix.com/?nftoken=PRE_VI_TOKEN"
            ):
                pre_res = client.post("/fetch_account", json={"plan": "Basic"})

            self.assertEqual(pre_res.status_code, 200)
            pre_body = pre_res.get_json()
            self.assertEqual(pre_body["account"]["id"], pre_id)
            self.assertTrue(pre_body["selected_profile"]["already_vietnamese"])
            self.assertEqual(len(checked_pre), 1)
            self.assertIn("vi_ready_pre", checked_pre[0])
        finally:
            with self.web.app_context():
                m.AccountVault.query.filter(m.AccountVault.email.in_(pre_emails)).delete()
                m.db.session.commit()

        # 7. When first unchecked account has NO Vietnamese (even if never watched) and second HAS Vietnamese,
        #    /fetch_account prioritizes the Vietnamese account and sends it directly without switching language
        mix_emails = ["never-watched-nonvi@example.invalid", "second-has-vi@example.invalid"]
        with self.web.app_context():
            acc_nv = m.AccountVault(
                email=mix_emails[0], password="pw1", plan="Mobile",
                cookies="NetflixId=non_vi_first; SecureNetflixId=s1;", status="Chưa Check",
            )
            acc_sv = m.AccountVault(
                email=mix_emails[1], password="pw2", plan="Mobile",
                cookies="NetflixId=vi_ready_second; SecureNetflixId=s2;", status="Chưa Check",
            )
            m.db.session.add_all([acc_nv, acc_sv])
            m.db.session.commit()
            sv_id = acc_sv.id

        def fake_check_mix(cookie_text):
            st, msg = fake_check_vi_first(cookie_text)
            if isinstance(m._last_check_details.info, dict):
                m._last_check_details.info = dict(m._last_check_details.info, plan="Mobile")
            return st, msg

        try:
            with patch.object(m, "check_netflix_cookie_live", side_effect=fake_check_mix), patch.object(
                m, "switch_netflix_profile_to_vietnamese", side_effect=AssertionError("Must NOT switch language")
            ), patch.object(
                m, "get_netflix_login_url", return_value="https://netflix.com/?nftoken=SECOND_VI_TOKEN"
            ):
                mix_res = client.post("/fetch_account", json={"plan": "Mobile"})

            self.assertEqual(mix_res.status_code, 200)
            mix_body = mix_res.get_json()
            self.assertEqual(mix_body["account"]["id"], sv_id)
            self.assertTrue(mix_body["selected_profile"]["already_vietnamese"])
            self.assertFalse(mix_body["selected_profile"]["language_switched"])
        finally:
            with self.web.app_context():
                m.AccountVault.query.filter(m.AccountVault.email.in_(mix_emails)).delete()
                m.db.session.commit()


if __name__ == "__main__":
    unittest.main()
