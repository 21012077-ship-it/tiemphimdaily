import os
import re
import json
import html as html_lib
from html.parser import HTMLParser
import threading
from concurrent.futures import ThreadPoolExecutor
import uuid
import time
import click
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, abort, after_this_request
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.engine import URL
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.exc import IntegrityError
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime, date, timedelta, timezone
import openpyxl
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, Error as PlaywrightError, sync_playwright
from apscheduler.schedulers.background import BackgroundScheduler
import requests
import urllib.parse
from urllib3.exceptions import InsecureRequestWarning

requests.packages.urllib3.disable_warnings(category=InsecureRequestWarning)

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY")
if not (app.config["SECRET_KEY"] or "").strip():
    raise RuntimeError("SECRET_KEY must be configured")

database_url = os.environ.get("DATABASE_URL")
if not database_url:
    db_password = os.environ.get("POSTGRES_PASSWORD")
    if not db_password:
        raise RuntimeError("Configure DATABASE_URL or the Compose POSTGRES_PASSWORD")
    database_url = URL.create(
        "postgresql+psycopg", username="appuser", password=db_password,
        host="db", database="netflix_manager"
    )
app.config["SQLALCHEMY_DATABASE_URI"] = database_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'
login_manager.login_message = 'Vui lòng đăng nhập để tiếp tục.'
login_manager.login_message_category = 'warning'


# --- MODELS ---
class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    full_name = db.Column(db.String(100), default='')
    role = db.Column(db.String(20), default='ctv')  # admin | ctv | tv
    active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def is_active(self):
        return self.active

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class StandardSub(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    customer_name = db.Column(db.String(100))
    source = db.Column(db.String(50))
    contact_link = db.Column(db.String(255), default="")
    expiry_date = db.Column(db.Date)
    payment_status = db.Column(db.String(50), default="Chưa thu")
    active = db.Column(db.Boolean, default=True)
    created_by_user_id = db.Column(db.Integer, nullable=True)
    created_by_name = db.Column(db.String(100), default='')

    @property
    def days_left(self):
        return (self.expiry_date - date.today()).days


class PremiumAccount(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(100), unique=True)
    notes = db.Column(db.Text, default='')
    slots = db.relationship('PremiumSlot', backref='account', lazy=True, cascade="all, delete-orphan")

    @property
    def active_count(self):
        return sum(1 for slot in self.slots if slot.active)


class PremiumSlot(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey('premium_account.id'), nullable=False)
    customer_name = db.Column(db.String(100))
    profile_name = db.Column(db.String(50))
    source = db.Column(db.String(50))
    contact_link = db.Column(db.String(255), default="")
    expiry_date = db.Column(db.Date)
    payment_status = db.Column(db.String(50), default="Chưa thu")
    active = db.Column(db.Boolean, default=True)
    created_by_user_id = db.Column(db.Integer, nullable=True)
    created_by_name = db.Column(db.String(100), default='')

    @property
    def days_left(self):
        return (self.expiry_date - date.today()).days


class AccountVault(db.Model):
    _stock_status_by_check = {'LIVE': 'Đã Live', 'EXPIRED': 'Hết hạn', 'DEAD': 'Dead'}
    _check_by_legacy_status = {status: result for result, status in _stock_status_by_check.items()}
    _unusable_results = ('DEAD', 'EXPIRED')

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(100), unique=True)
    password = db.Column(db.String(100))
    plan = db.Column(db.String(50))
    cookies = db.Column(db.Text)
    status = db.Column(db.String(50), default="Chưa Check")
    subscription_check = db.Column(db.String(20), nullable=True)
    assigned_to = db.Column(db.String(100), default="")
    assigned_to_user_id = db.Column(db.Integer, nullable=True)
    assigned_at = db.Column(db.DateTime, nullable=True)
    last_checked_at = db.Column(db.DateTime, nullable=True)
    next_recheck_at = db.Column(db.DateTime, nullable=True)
    last_watched_at = db.Column(db.DateTime, nullable=True)
    account_info = db.Column(db.Text, nullable=True)

    @property
    def parsed_account_info(self):
        if not self.account_info:
            return {}
        try:
            data = json.loads(self.account_info)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @property
    def has_vietnamese_profile(self):
        return bool(self.parsed_account_info.get('has_vietnamese_profile'))

    @property
    def has_viewing_history(self):
        return self.last_watched_at is not None or bool(self.parsed_account_info.get('never_watched'))

    @property
    def last_watched_label(self):
        info = self.parsed_account_info
        if info.get('never_watched'):
            return 'Chưa xem'
        if self.last_watched_at:
            return self.last_watched_at.strftime('%d/%m/%Y')
        return ''

    @property
    def viewing_priority_key(self):
        info = self.parsed_account_info
        if info.get('has_vietnamese_profile'):
            return (0, datetime.min, self.id or 0)
        if info.get('never_watched'):
            return (1, datetime.min, self.id or 0)
        if self.last_watched_at is not None:
            return (2, self.last_watched_at, self.id or 0)
        return (3, datetime.max, self.id or 0)

    @property
    def account_info_text(self):
        info = self.parsed_account_info
        if not info:
            return ''
        return format_account_info_text(info, fallback_email=self.email or '')

    def record_account_info(self, info):
        if not isinstance(info, dict) or not info:
            return
        cleaned = dict(info)
        if not cleaned.get('email') and self.email:
            cleaned['email'] = self.email
        if cleaned.get('plan') and cleaned['plan'] != 'Unknown Plan':
            self.plan = normalize_plan(cleaned['plan'])[:50]
            cleaned['plan'] = self.plan
        elif self.plan and not cleaned.get('plan'):
            cleaned['plan'] = self.plan
        if cleaned.get('never_watched') or (
            cleaned.get('has_vietnamese_profile')
            and not cleaned.get('last_watched_ts')
            and not cleaned.get('last_watched_iso')
        ):
            self.last_watched_at = None
        else:
            ts = cleaned.get('last_watched_ts')
            iso_val = cleaned.get('last_watched_iso')
            if isinstance(ts, (int, float)) and ts > 0:
                sec = ts / 1000.0 if ts > 10**11 else float(ts)
                try:
                    self.last_watched_at = datetime.utcfromtimestamp(sec)
                except Exception:
                    pass
            elif isinstance(iso_val, str) and iso_val:
                try:
                    self.last_watched_at = datetime.strptime(iso_val[:10], '%Y-%m-%d')
                except Exception:
                    pass
        self.account_info = json.dumps(cleaned, ensure_ascii=False)

    @hybrid_property
    def is_allocated(self):
        return (self.status == 'Đã Cấp' or self.assigned_to_user_id is not None
                or self.assigned_at is not None or bool((self.assigned_to or '').strip()))

    @is_allocated.expression
    def is_allocated(cls):
        return db.or_(
            db.func.coalesce(cls.status, '') == 'Đã Cấp',
            cls.assigned_to_user_id.isnot(None),
            cls.assigned_at.isnot(None),
            db.func.trim(db.func.coalesce(cls.assigned_to, '')) != '',
        )

    @property
    def allocation_label(self):
        if self.is_unusable:
            return 'Death'
        return 'Đã cấp' if self.is_allocated else 'Chưa cấp'

    @property
    def last_subscription_result(self):
        legacy_result = self._check_by_legacy_status.get(self.status)
        # Older TV checks could set Dead while retaining a prior live result.
        if legacy_result in self._unusable_results:
            return legacy_result
        return self.subscription_check or legacy_result

    @property
    def is_unusable(self):
        return self.last_subscription_result in self._unusable_results

    @property
    def subscription_label(self):
        return {
            None: 'Chưa có kết quả',
            'LIVE': 'Hoạt động',
            'EXPIRED': 'Hết hạn hoặc tạm ngưng',
            'DEAD': 'Cookie không còn hiệu lực',
        }.get(self.last_subscription_result, 'Chưa xác minh được')

    def record_check(self, result):
        if result == 'UNKNOWN' and self.is_unusable:
            return
        self.subscription_check = result
        if result in self._stock_status_by_check:
            self.last_checked_at = datetime.now()
            self.status = 'Đã Cấp' if self.is_allocated else self._stock_status_by_check[result]

    def release_allocation(self):
        self.subscription_check = self.last_subscription_result
        if self.is_unusable:
            self.status = self._stock_status_by_check[self.subscription_check]
        else:
            self.status = 'Offline'
        self.assigned_to = ''
        self.assigned_to_user_id = None
        self.assigned_at = None
        self.next_recheck_at = None

    @classmethod
    def unassigned_candidates(cls, plan=''):
        query = cls.query.filter(
            ~cls.is_allocated,
            cls.status.in_(['Offline', 'Chưa Check', 'Đã Live']),
            db.func.coalesce(cls.subscription_check, '').notin_(cls._unusable_results),
        )
        if plan:
            query = query.filter(db.func.lower(db.func.trim(cls.plan)) == plan.lower())
        return query

    @property
    def days_until_resend(self):
        if not self.next_recheck_at:
            return None
        diff = self.next_recheck_at - datetime.now()
        if diff.total_seconds() <= 0:
            return 0
        return diff.days


class ActivityLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, nullable=True)
    username = db.Column(db.String(100), default='')
    role = db.Column(db.String(20), default='')
    action = db.Column(db.String(120), nullable=False)
    detail = db.Column(db.Text, default='')
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


class ToolKey(db.Model):
    """Key truy cập công cụ Sign In Code cho khách hàng."""
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(8), unique=True, nullable=False)
    label = db.Column(db.String(100), default='')   # Ghi chú (tên khách, mục đích...)
    bound_email = db.Column(db.String(150), default='')  # Email gắn cố định vào key (optional)
    expires_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    is_active = db.Column(db.Boolean, default=True)

    @property
    def is_valid(self):
        return self.is_active and self.expires_at > datetime.utcnow()

    @property
    def days_left(self):
        delta = self.expires_at - datetime.utcnow()
        return max(0, delta.days)


class EmailBatchEntry(db.Model):
    """Lưu trạng thái từng email trong quá trình check hàng loạt."""
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(150), unique=True, nullable=False)
    status = db.Column(db.String(50), default='pending')  # pending | usable | expired | fam_unused
    profile_name = db.Column(db.String(100), default='')
    pin = db.Column(db.String(20), default='')
    note = db.Column(db.Text, default='')
    last_used_at = db.Column(db.DateTime, nullable=True)     # Lần cuối lấy thành công
    cooldown_until = db.Column(db.DateTime, nullable=True)   # Hết cooldown sau 30 ngày
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    @property
    def is_in_cooldown(self):
        if not self.cooldown_until:
            return False
        return datetime.utcnow() < self.cooldown_until

    @property
    def cooldown_days_left(self):
        if not self.cooldown_until:
            return 0
        delta = self.cooldown_until - datetime.utcnow()
        return max(0, delta.days)


class NetflixAccount(db.Model):
    """Tài khoản Netflix được thêm vào hệ thống để cấp cho khách hàng."""
    id = db.Column(db.Integer, primary_key=True)
    login = db.Column(db.String(150), nullable=False)       # email hoặc tên đăng nhập
    password = db.Column(db.String(150), nullable=False)    # mật khẩu tài khoản
    added_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)  # ngày thêm vào hệ thống
    notes = db.Column(db.Text, default='')
    profiles = db.relationship('NetflixProfile', backref='account', lazy=True,
                               cascade='all, delete-orphan',
                               order_by='NetflixProfile.profile_number')

    @property
    def expires_at(self):
        return self.added_at + timedelta(days=30)

    @property
    def days_left(self):
        now = datetime.utcnow()
        delta = self.expires_at - now
        return max(0, delta.days)

    @property
    def is_expired(self):
        return datetime.utcnow() >= self.expires_at

    @property
    def used_count(self):
        return sum(1 for p in self.profiles if p.status == 'used')

    @property
    def computed_status(self):
        """Tính trạng thái động: expired > no_profiles > expiring_soon > active"""
        if self.is_expired:
            return 'expired'
        if self.used_count >= 5:
            return 'no_profiles'
        if self.days_left <= 5:
            return 'expiring_soon'
        return 'active'

    @property
    def next_profile(self):
        """Hồ sơ chưa dùng tiếp theo (theo thứ tự 1→5)."""
        for p in sorted(self.profiles, key=lambda x: x.profile_number):
            if p.status == 'unused':
                return p
        return None


class NetflixProfile(db.Model):
    """Mỗi hồ sơ trong tài khoản Netflix (tối đa 5 hồ sơ)."""
    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey('netflix_account.id'), nullable=False)
    profile_number = db.Column(db.Integer, nullable=False)   # 1–5
    name = db.Column(db.String(50), nullable=False)           # "Hồ sơ 1" ... "Hồ sơ 5"
    pin = db.Column(db.String(4), nullable=False)             # mã PIN 4 chữ số
    status = db.Column(db.String(20), default='unused')       # unused | used
    assigned_at = db.Column(db.DateTime, nullable=True)       # thời điểm được cấp


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


def admin_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated:
            return login_manager.unauthorized()
        if current_user.role != 'admin':
            flash('Bạn không có quyền truy cập chức năng này.', 'error')
            if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Fetch-Mode') == 'true':
                return jsonify({'success': False, 'message': 'Bạn không có quyền thực hiện thao tác này.'}), 403
            return redirect(url_for('index'))
        return func(*args, **kwargs)
    return wrapper


def not_tv_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated:
            return login_manager.unauthorized()
        if current_user.role == 'tv':
            if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Fetch-Mode') == 'true':
                return jsonify({'success': False, 'message': 'Tài khoản TV không có quyền dùng chức năng này.'}), 403
            flash('Tài khoản TV không có quyền dùng chức năng này.', 'error')
            return redirect(url_for('tv_dashboard'))
        return func(*args, **kwargs)
    return wrapper


def create_default_admin():
    if db.session.query(User.id).first() is not None:
        return

    username = os.environ.get('ADMIN_USERNAME', 'admin').strip()
    password = os.environ.get('ADMIN_PASSWORD')
    if not username or not (password or '').strip():
        raise RuntimeError("Set ADMIN_USERNAME and ADMIN_PASSWORD to initialize the first admin")

    admin = User(username=username, full_name='Quản trị viên', role='admin', active=True)
    admin.set_password(password)
    db.session.add(admin)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        # Another worker may have initialized the same account at startup.
        if not User.query.filter_by(username=username).first():
            raise


@app.cli.command('reset-admin-password')
@click.argument('username')
def reset_admin_password(username):
    """Đổi mật khẩu quản trị viên trên cơ sở dữ liệu đang cấu hình."""
    admin = User.query.filter_by(username=username, role='admin').first()
    if admin is None:
        raise click.ClickException("Không tìm thấy quản trị viên này.")
    password = click.prompt('Mật khẩu mới', hide_input=True, confirmation_prompt=True)
    if not password.strip():
        raise click.ClickException("Mật khẩu không được để trống.")
    admin.set_password(password)
    db.session.commit()
    click.echo("Đã đổi mật khẩu quản trị viên.")


with app.app_context():
    db_ready = False

    for i in range(15):
        try:
            db.create_all()
            db_ready = True
            print("[DB] Connected and create_all OK")
            break
        except Exception as e:
            print(f"[DB] Retry {i+1}/15: {e}")
            time.sleep(2)

    if db_ready:
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)

        user_tables = inspector.get_table_names()
        if 'standard_sub' in user_tables:
            columns = [col['name'] for col in inspector.get_columns('standard_sub')]
            if 'created_by_user_id' not in columns:
                db.session.execute(text("ALTER TABLE standard_sub ADD COLUMN created_by_user_id INTEGER"))
            if 'created_by_name' not in columns:
                db.session.execute(text("ALTER TABLE standard_sub ADD COLUMN created_by_name VARCHAR(100) DEFAULT ''"))
            db.session.commit()

        if 'premium_slot' in user_tables:
            columns = [col['name'] for col in inspector.get_columns('premium_slot')]
            if 'created_by_user_id' not in columns:
                db.session.execute(text("ALTER TABLE premium_slot ADD COLUMN created_by_user_id INTEGER"))
            if 'created_by_name' not in columns:
                db.session.execute(text("ALTER TABLE premium_slot ADD COLUMN created_by_name VARCHAR(100) DEFAULT ''"))
            db.session.commit()

        if 'account_vault' in user_tables:
            columns = [col['name'] for col in inspector.get_columns('account_vault')]
            if 'subscription_check' not in columns:
                if db.engine.dialect.name == 'postgresql':
                    db.session.execute(text("ALTER TABLE account_vault ADD COLUMN IF NOT EXISTS subscription_check VARCHAR(20)"))
                else:
                    db.session.execute(text("ALTER TABLE account_vault ADD COLUMN subscription_check VARCHAR(20)"))
            if 'assigned_to' not in columns:
                db.session.execute(text("ALTER TABLE account_vault ADD COLUMN assigned_to VARCHAR(100) DEFAULT ''"))
            if 'assigned_to_user_id' not in columns:
                db.session.execute(text("ALTER TABLE account_vault ADD COLUMN assigned_to_user_id INTEGER"))
            if 'assigned_at' not in columns:
                db.session.execute(text("ALTER TABLE account_vault ADD COLUMN assigned_at DATETIME"))
            if 'last_checked_at' not in columns:
                db.session.execute(text("ALTER TABLE account_vault ADD COLUMN last_checked_at DATETIME"))
            if 'next_recheck_at' not in columns:
                db.session.execute(text("ALTER TABLE account_vault ADD COLUMN next_recheck_at DATETIME"))
            if 'account_info' not in columns:
                if db.engine.dialect.name == 'postgresql':
                    db.session.execute(text("ALTER TABLE account_vault ADD COLUMN IF NOT EXISTS account_info TEXT"))
                else:
                    db.session.execute(text("ALTER TABLE account_vault ADD COLUMN account_info TEXT"))
            if 'last_watched_at' not in columns:
                if db.engine.dialect.name == 'postgresql':
                    db.session.execute(text("ALTER TABLE account_vault ADD COLUMN IF NOT EXISTS last_watched_at TIMESTAMP"))
                else:
                    db.session.execute(text("ALTER TABLE account_vault ADD COLUMN last_watched_at DATETIME"))
            db.session.commit()

        if 'premium_account' in user_tables:
            columns = [col['name'] for col in inspector.get_columns('premium_account')]
            if 'notes' not in columns:
                db.session.execute(text("ALTER TABLE premium_account ADD COLUMN notes TEXT DEFAULT ''"))
                print("[DB] Migrated: premium_account.notes")
            db.session.commit()

        # netflix_account & netflix_profile: tạo tự động qua create_all, không cần migrate thêm cột
        print("[DB] NetflixAccount / NetflixProfile tables ready.")

        if 'tool_key' in user_tables:
            columns = [col['name'] for col in inspector.get_columns('tool_key')]
            if 'bound_email' not in columns:
                db.session.execute(text("ALTER TABLE tool_key ADD COLUMN bound_email VARCHAR(150) DEFAULT ''"))
                db.session.commit()
                print("[DB] Migrated: tool_key.bound_email")

        create_default_admin()

    else:
        print("[DB] Database not ready, skipping init for now")

# --- HELPERS ---

def owns_item(item):
    if current_user.role == 'admin':
        return True
    owner_id = getattr(item, 'created_by_user_id', None)
    return owner_id == current_user.id


def ensure_item_access(item):
    if not item:
        abort(404)
    if not owns_item(item):
        if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Fetch-Mode') == 'true':
            return jsonify({'success': False, 'message': 'Bạn không có quyền thao tác dữ liệu này.'}), 403
        flash('Bạn không có quyền thao tác dữ liệu này.', 'error')
        return redirect(url_for('index'))
    return None


@app.template_filter('contact_url')
def contact_url(value, source):
    value = (value or '').strip()
    if not value or '\\' in value or any(ord(char) < 32 for char in value):
        return None
    try:
        parts = urllib.parse.urlsplit(value)
        if parts.scheme:
            return value if parts.scheme in ('http', 'https') and parts.hostname else None
        if parts.netloc:
            return 'https:' + value if parts.hostname else None
    except ValueError:
        return None

    host = value.partition('/')[0].lower()
    social_domains = ('facebook.com', 'fb.com', 'fb.me', 'm.me', 'instagram.com', 'zalo.me')
    if any(host == domain or host.endswith('.' + domain) for domain in social_domains):
        return 'https://' + value
    if source == 'Zalo':
        return 'https://zalo.me/' + urllib.parse.quote(value, safe='+')
    return None


def get_visible_standard_query():
    query = StandardSub.query.filter_by(active=True)
    if current_user.role != 'admin':
        query = query.filter_by(created_by_user_id=current_user.id)
    return query


def get_visible_premium_slot_query(active_only=False):
    query = PremiumSlot.query
    if active_only:
        query = query.filter_by(active=True)
    if current_user.role != 'admin':
        query = query.filter_by(created_by_user_id=current_user.id)
    return query


def get_visible_premiums(visible_slots):
    slots_by_account = {}
    for slot in visible_slots:
        slots_by_account.setdefault(slot.account_id, []).append(slot)

    is_admin = current_user.role == 'admin'
    accounts = db.session.query(
        PremiumAccount.id, PremiumAccount.email,
        db.func.count(PremiumSlot.id).label('active_count'),
    ).outerjoin(
        PremiumSlot,
        (PremiumSlot.account_id == PremiumAccount.id) & PremiumSlot.active.is_(True),
    ).group_by(PremiumAccount.id, PremiumAccount.email)
    if is_admin:
        accounts = accounts.add_columns(PremiumAccount.notes).group_by(PremiumAccount.notes)

    visible = []
    for account in accounts.order_by(PremiumAccount.id.desc()):
        slots = slots_by_account.get(account.id, [])
        if is_admin or slots or account.active_count < 5:
            visible.append({**account._mapping, 'slots': slots})
    return visible


def format_vault_check(acc):
    info = acc.parsed_account_info
    return {
        "id": acc.id,
        "plan": acc.plan,
        "is_allocated": acc.is_allocated,
        "is_unusable": acc.is_unusable,
        "allocation_label": acc.allocation_label,
        "subscription_result": acc.last_subscription_result,
        "subscription_label": acc.subscription_label,
        "last_watched_label": acc.last_watched_label,
        "has_vietnamese_profile": acc.has_vietnamese_profile,
        "target_profile": info.get("target_profile") if isinstance(info, dict) else None,
        "account_info": info,
        "account_info_text": acc.account_info_text,
    }


def format_vault_status(acc, include_secrets=False):
    if include_secrets or (current_user.is_authenticated and current_user.role == 'admin'):
        password = acc.password
        cookies = acc.cookies or ""
    else:
        password = "********"
        cookies = "Ẩn với CTV"

    remaining_days = None
    remaining_text = ""

    if acc.next_recheck_at:
        now = datetime.now()
        diff = acc.next_recheck_at - now
        total_seconds = int(diff.total_seconds())

        if total_seconds <= 0:
            remaining_days = 0
            remaining_text = "Đến hạn gửi lại"
        else:
            days = diff.days
            hours = diff.seconds // 3600

            if days > 0:
                remaining_days = days
                remaining_text = f"Còn {days} ngày"
            else:
                remaining_days = 0
                remaining_text = f"Còn {hours} giờ"

    return {
        **format_vault_check(acc),
        "email": acc.email,
        "password": password,
        "plan": acc.plan,
        "cookies": cookies,
        "status": acc.status,
        "assigned_to": acc.assigned_to or "",
        "assigned_at": acc.assigned_at.strftime('%d/%m/%Y %H:%M') if acc.assigned_at else "",
        "last_checked_at": acc.last_checked_at.strftime('%d/%m/%Y %H:%M') if acc.last_checked_at else "",
        "next_recheck_at": acc.next_recheck_at.strftime('%d/%m/%Y %H:%M') if acc.next_recheck_at else "",
        "remaining_days": remaining_days,
        "remaining_text": remaining_text
    }


def parse_cookie_blob(cookie_text):
    if not cookie_text:
        return []

    cookie_text = cookie_text.strip()

    # 1. Thử parse dạng JSON (Thường lấy từ EditThisCookie, J2TEAM...)
    try:
        data = json.loads(cookie_text)
        if isinstance(data, dict) and isinstance(data.get("cookies"), list):
            return data["cookies"]
        if isinstance(data, list):
            return data
    except Exception:
        pass

    cookies = []

    # 2. Thử parse dạng Netscape (Dạng xuất file text, ngăn cách bằng khoảng trắng/tab)
    # Dấu hiệu nhận biết: có chứa ký tự tab (\t) và chứa chữ netflix
    if "\t" in cookie_text and "netflix" in cookie_text.lower():
        lines = cookie_text.split('\n')
        for line in lines:
            # Bỏ qua dòng trống hoặc dòng ghi chú
            if not line.strip() or line.strip().startswith('#'):
                continue
            
            parts = line.split('\t')
            if len(parts) >= 7:
                cookies.append({
                    "domain": parts[0].strip(),
                    "path": parts[2].strip(),
                    "name": parts[5].strip(),
                    "value": parts[6].strip()
                })
        if cookies:
            return cookies

    # 3. Thử parse dạng chuỗi Header thông thường (VD: NetflixId=123; SecureNetflixId=456)
    parts = cookie_text.split(";")
    for part in parts:
        if "=" not in part:
            continue
        
        # Cắt chính xác tại dấu "=" đầu tiên, lấy toàn bộ dữ liệu ở phần giá trị phía sau
        name, value = part.strip().split("=", 1)

        cookies.append({
            "name": name.strip(),
            "value": value.strip(),
            "domain": ".netflix.com",
            "path": "/"
        })

    return cookies

def convert_cookies_for_http(raw_cookies):
    converted = []
    for c in raw_cookies:
        if not isinstance(c, dict):
            continue
        name = c.get("name")
        value = c.get("value")
        domain = c.get("domain") or ".netflix.com"
        path = c.get("path") or "/"
        if not all(isinstance(field, str) and field for field in (name, value, domain, path)):
            continue
        converted.append({
            "name": name,
            "value": value,
            "domain": domain,
            "path": path,
        })
    return converted


def convert_cookies_for_playwright(raw_cookies):
    converted = []
    for c in raw_cookies:
        if not isinstance(c, dict):
            continue
        name = c.get("name")
        value = c.get("value")
        domain = c.get("domain")
        path = c.get("path", "/")
        if not all(isinstance(field, str) and field for field in (name, value, domain, path)):
            continue
        item = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": path
        }
        expires = c.get("expires")
        if isinstance(expires, (int, float)) and expires > 0:
            item["expires"] = expires
        if "httpOnly" in c:
            item["httpOnly"] = bool(c["httpOnly"])
        if "secure" in c:
            item["secure"] = bool(c["secure"])
        same_site = c.get("sameSite")
        if same_site in ["Lax", "None", "Strict"]:
            item["sameSite"] = same_site
        converted.append(item)
    return converted


def log_activity(action, detail=''):
    if not current_user.is_authenticated:
        return
    try:
        db.session.add(ActivityLog(
            user_id=current_user.id,
            username=current_user.full_name or current_user.username,
            role=current_user.role,
            action=action,
            detail=detail
        ))
        db.session.commit()
    except Exception as ex:
        db.session.rollback()
        print(f"[ACTIVITY] log failed: {ex}")


def report_check_error(stage, error):
    reference = uuid.uuid4().hex[:12]
    # Exception messages from HTTP/client layers can contain request or cookie data.
    app.logger.warning("vault_check_failed ref=%s stage=%s error_type=%s",
                       reference, stage, type(error).__name__)
    messages = {
        'startup': 'Không khởi tạo được phiên kiểm tra HTTP.',
        'setup': 'Gặp lỗi khi chuẩn bị lượt kiểm tra.',
        'page': 'Gặp lỗi khi tải hoặc đọc trang kiểm tra.',
        'subscription': 'Chưa xác minh được trạng thái gói.',
        'cleanup': 'Gặp lỗi khi kết thúc lượt kiểm tra.',
    }
    message = messages[stage]
    if isinstance(error, (requests.exceptions.Timeout, TimeoutError, PlaywrightTimeoutError)):
        message += ' Đã hết thời gian chờ.'
    elif isinstance(error, requests.exceptions.ConnectionError):
        message += ' Không kết nối được tới Netflix.'
    return 'UNKNOWN', f"{message} Mã đối chiếu: {reference}."


_last_check_details = threading.local()

_COUNTRY_NAMES = {
    "AD": "Andorra", "AE": "United Arab Emirates", "AF": "Afghanistan", "AG": "Antigua and Barbuda",
    "AL": "Albania", "AM": "Armenia", "AO": "Angola", "AR": "Argentina", "AT": "Austria",
    "AU": "Australia", "AZ": "Azerbaijan", "BA": "Bosnia and Herzegovina", "BB": "Barbados",
    "BD": "Bangladesh", "BE": "Belgium", "BF": "Burkina Faso", "BG": "Bulgaria", "BH": "Bahrain",
    "BO": "Bolivia", "BR": "Brazil", "BS": "Bahamas", "BW": "Botswana", "BY": "Belarus",
    "BZ": "Belize", "CA": "Canada", "CH": "Switzerland", "CI": "Ivory Coast", "CL": "Chile",
    "CM": "Cameroon", "CN": "China", "CO": "Colombia", "CR": "Costa Rica", "CU": "Cuba",
    "CY": "Cyprus", "CZ": "Czech Republic", "DE": "Germany", "DK": "Denmark", "DO": "Dominican Republic",
    "DZ": "Algeria", "EC": "Ecuador", "EE": "Estonia", "EG": "Egypt", "ES": "Spain", "ET": "Ethiopia",
    "FI": "Finland", "FJ": "Fiji", "FR": "France", "GB": "United Kingdom", "GE": "Georgia",
    "GH": "Ghana", "GR": "Greece", "GT": "Guatemala", "HK": "Hong Kong", "HN": "Honduras",
    "HR": "Croatia", "HT": "Haiti", "HU": "Hungary", "ID": "Indonesia", "IE": "Ireland",
    "IL": "Israel", "IN": "India", "IQ": "Iraq", "IS": "Iceland", "IT": "Italy", "JM": "Jamaica",
    "JO": "Jordan", "JP": "Japan", "KE": "Kenya", "KH": "Cambodia", "KR": "South Korea",
    "KW": "Kuwait", "KZ": "Kazakhstan", "LA": "Laos", "LB": "Lebanon", "LK": "Sri Lanka",
    "LT": "Lithuania", "LU": "Luxembourg", "LV": "Latvia", "LY": "Libya", "MA": "Morocco",
    "MD": "Moldova", "ME": "Montenegro", "MK": "North Macedonia", "MM": "Myanmar", "MN": "Mongolia",
    "MO": "Macao", "MT": "Malta", "MU": "Mauritius", "MV": "Maldives", "MX": "Mexico",
    "MY": "Malaysia", "MZ": "Mozambique", "NA": "Namibia", "NG": "Nigeria", "NI": "Nicaragua",
    "NL": "Netherlands", "NO": "Norway", "NP": "Nepal", "NZ": "New Zealand", "OM": "Oman",
    "PA": "Panama", "PE": "Peru", "PH": "Philippines", "PK": "Pakistan", "PL": "Poland",
    "PR": "Puerto Rico", "PT": "Portugal", "PY": "Paraguay", "QA": "Qatar", "RO": "Romania",
    "RS": "Serbia", "RU": "Russia", "SA": "Saudi Arabia", "SE": "Sweden", "SG": "Singapore",
    "SI": "Slovenia", "SK": "Slovakia", "SN": "Senegal", "SV": "El Salvador", "TH": "Thailand",
    "TN": "Tunisia", "TR": "Turkey", "TT": "Trinidad and Tobago", "TW": "Taiwan", "TZ": "Tanzania",
    "UA": "Ukraine", "UG": "Uganda", "UK": "United Kingdom", "US": "United States", "UY": "Uruguay",
    "UZ": "Uzbekistan", "VE": "Venezuela", "VN": "Vietnam", "ZA": "South Africa", "ZM": "Zambia",
    "ZW": "Zimbabwe",
}

_MONTH_MAP = {
    # English
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10, "october": 10,
    "nov": 11, "november": 11, "dec": 12, "december": 12,
    # Spanish / Portuguese / French / German / Italian / Indonesian / Malay / Dutch
    "ene": 1, "enero": 1, "janv": 1, "janvier": 1, "januar": 1, "januari": 1, "gen": 1, "gennaio": 1, "janeiro": 1,
    "febrero": 2, "févr": 2, "février": 2, "februar": 2, "februari": 2, "febbraio": 2, "fevereiro": 2,
    "marzo": 3, "mars": 3, "märz": 3, "março": 3, "maret": 3, "mac": 3,
    "abr": 4, "abril": 4, "avr": 4, "avril": 4, "aprile": 4,
    "mayo": 5, "mai": 5, "mei": 5, "maggio": 5, "maio": 5,
    "junio": 6, "juin": 6, "juni": 6, "giugno": 6, "junho": 6,
    "julio": 7, "juil": 7, "juillet": 7, "juli": 7, "luglio": 7, "julho": 7,
    "ago": 8, "agosto": 8, "agustus": 8, "août": 8, "ogos": 8,
    "septiembre": 9, "set": 9, "setembro": 9, "settembre": 9, "septembre": 9,
    "octubre": 10, "okt": 10, "oktober": 10, "ottobre": 10, "out": 10, "outubro": 10, "octobre": 10,
    "noviembre": 11, "novembre": 11, "novembro": 11,
    "dic": 12, "diciembre": 12, "déc": 12, "décembre": 12, "dez": 12, "dezember": 12, "dezembro": 12, "dicembre": 12, "desember": 12, "disember": 12,
}

_COUNTRY_NAME_TO_CODE = {name.lower(): code for code, name in _COUNTRY_NAMES.items() if code != "UK"}

_CARD_BRAND_LABELS = {
    "VISA": "VISA",
    "MASTERCARD": "MASTERCARD",
    "MASTER CARD": "MASTERCARD",
    "MC": "MASTERCARD",
    "AMEX": "AMEX",
    "AMERICAN EXPRESS": "AMEX",
    "DISCOVER": "DISCOVER",
    "JCB": "JCB",
    "DINERS": "DINERS",
    "DINERS CLUB": "DINERS",
    "ELO": "ELO",
    "HIPERCARD": "HIPERCARD",
    "UNIONPAY": "UNIONPAY",
    "CARTE BANCAIRE": "CARTE BANCAIRE",
    "CB": "CARTE BANCAIRE",
    "MIR": "MIR",
}

_NON_CARD_PAYMENT_LABELS = {
    "PAYPAL": "PayPal",
    "GIFT_CARD": "Gift Card",
    "GIFT CARD": "Gift Card",
    "DIRECT_DEBIT": "Direct Debit",
    "DIRECT DEBIT": "Direct Debit",
    "SEPA": "SEPA Direct Debit",
    "APPLE": "Apple Billing",
    "ITUNES": "Apple Billing",
    "GOOGLE": "Google Play",
    "GOOGLE_PLAY": "Google Play",
    "GOOGLE PLAY": "Google Play",
    "CARRIER": "Carrier Billing",
    "DCB": "Carrier Billing",
    "IDEAL": "iDEAL",
    "UPI": "UPI",
    "GCASH": "GCash",
    "MOMO": "MoMo",
}

_IGNORED_PROFILE_NAMES = frozenset({
    "add profile", "manage profiles", "thêm hồ sơ", "quản lý hồ sơ",
    "agregar perfil", "añadir perfil", "administrar perfiles",
    "ajouter un profil", "gérer les profils", "profil hinzufügen",
    "adicionar perfil", "gerenciar perfis", "profiles", "hồ sơ", "perfiles",
})


def _decode_netflix_escapes(raw):
    if not isinstance(raw, str) or not raw:
        return ""
    text = re.sub(r'\\x([0-9a-fA-F]{2})', lambda m: chr(int(m.group(1), 16)), raw)
    text = re.sub(r'\\u([0-9a-fA-F]{4})', lambda m: chr(int(m.group(1), 16)), text)
    return text.replace('\\/', '/')


def _format_netflix_date(value):
    if value is None:
        return ""
    if isinstance(value, dict):
        for k in ("value", "formatted", "formattedDate", "text", "label", "date"):
            if k in value and value[k] is not None:
                return _format_netflix_date(value[k])
        return ""
    if isinstance(value, (int, float)) and value > 0:
        ts = value / 1000.0 if value > 10**11 else float(value)
        try:
            dt = datetime.utcfromtimestamp(ts)
            return f"{dt.day} {dt.strftime('%b %Y')}"
        except Exception:
            return ""

    s = _decode_netflix_escapes(str(value)).strip()
    if not s:
        return ""

    # ISO YYYY-MM-DD
    m = re.search(r'(\d{4})-(\d{1,2})-(\d{1,2})', s)
    if m:
        try:
            dt = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return f"{dt.day} {dt.strftime('%b %Y')}"
        except ValueError:
            pass

    # Vietnamese: "18 tháng 11, 2022" or "18 tháng 11 năm 2022"
    m = re.search(r'(\d{1,2})\s+tháng\s+(\d{1,2})(?:,?\s*(?:năm\s+)?)(\d{4})', s, re.IGNORECASE)
    if m:
        try:
            dt = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            return f"{dt.day} {dt.strftime('%b %Y')}"
        except ValueError:
            pass

    # Day Month Year (e.g. "18 Nov 2022", "18 de noviembre de 2022", "18 December 2026", "4 ene. 2027")
    m = re.search(r'\b(\d{1,2})\s*(?:de\s+|th\s+)?([A-Za-zÀ-ÿ]+)\.?\s*(?:de\s+|,?\s*)(\d{4})\b', s)
    if m:
        mon = _MONTH_MAP.get(m.group(2).rstrip('.').lower())
        if mon:
            try:
                dt = date(int(m.group(3)), mon, int(m.group(1)))
                return f"{dt.day} {dt.strftime('%b %Y')}"
            except ValueError:
                pass

    # Month Day, Year (e.g. "November 18, 2022", "Dec 18, 2026")
    m = re.search(r'\b([A-Za-zÀ-ÿ]+)\.?\s+(\d{1,2}),?\s+(\d{4})\b', s)
    if m:
        mon = _MONTH_MAP.get(m.group(1).rstrip('.').lower())
        if mon:
            try:
                dt = date(int(m.group(3)), mon, int(m.group(2)))
                return f"{dt.day} {dt.strftime('%b %Y')}"
            except ValueError:
                pass

    # Numeric DD/MM/YYYY or DD-MM-YYYY or DD.MM.YYYY
    m = re.search(r'\b(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})\b', s)
    if m:
        d1, d2, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= d2 <= 12 and 1 <= d1 <= 31:
            try:
                dt = date(yr, d2, d1)
                return f"{dt.day} {dt.strftime('%b %Y')}"
            except ValueError:
                pass
        elif 1 <= d1 <= 12 and 1 <= d2 <= 31:
            try:
                dt = date(yr, d1, d2)
                return f"{dt.day} {dt.strftime('%b %Y')}"
            except ValueError:
                pass

    # Month Year only (e.g. "November 2022", "noviembre de 2022", "Tháng 11 năm 2022")
    m = re.search(r'tháng\s+(\d{1,2})\s*(?:năm\s+|,?\s*)(\d{4})', s, re.IGNORECASE)
    if m:
        try:
            dt = date(int(m.group(2)), int(m.group(1)), 1)
            return dt.strftime('%b %Y')
        except ValueError:
            pass

    m = re.search(r'\b([A-Za-zÀ-ÿ]+)\.?\s+(?:de\s+)?(\d{4})\b', s)
    if m:
        mon = _MONTH_MAP.get(m.group(1).rstrip('.').lower())
        if mon:
            try:
                dt = date(int(m.group(2)), mon, 1)
                return dt.strftime('%b %Y')
            except ValueError:
                pass

    return s[:40]


def _normalize_netflix_plan_name(raw):
    if not raw:
        return ""
    s = _decode_netflix_escapes(str(raw)).strip()
    if not s:
        return ""
    low = s.lower()
    has_ads_localized = any(k in low for k in (
        "with ads", "con anuncios", "com anúncios", "avec pub", "mit werbung",
        "con pubblicità", "có quảng cáo", "reklamlı", "広告つき", "광고형",
    ))
    no_ads = any(k in low for k in ("no ads", "without ads", "sin anuncios", "sem anúncios", "sans pub", "không quảng cáo"))
    if any(k in low for k in ("premium", "prémium", "cao cấp", "ultra hd", "uhd")):
        return "Premium"
    if any(k in low for k in ("standard", "estándar", "estandar", "padrão", "padrao", "tiêu chuẩn")):
        if (has_ads_localized or "ads" in low) and not no_ads:
            return "Standard with Ads"
        return "Standard"
    if any(k in low for k in ("basic", "básico", "basico", "basis", "cơ bản")):
        return "Basic"
    if any(k in low for k in ("mobile", "móvil", "movil", "celular", "di động")):
        return "Mobile"
    return normalize_plan(s)


def _country_code_to_name(code):
    if not code:
        return ""
    c = str(code).strip()
    if len(c) == 2 and c.isalpha():
        return _COUNTRY_NAMES.get(c.upper(), c.upper())
    return c


def _iter_nested_dicts(obj, max_nodes=40000):
    stack = [obj]
    seen = 0
    while stack and seen < max_nodes:
        cur = stack.pop()
        if isinstance(cur, dict):
            seen += 1
            yield cur
            for v in cur.values():
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            for item in cur:
                if isinstance(item, (dict, list)):
                    stack.append(item)


def _extract_first_scalar(obj, keys):
    for d in _iter_nested_dicts(obj):
        for k in keys:
            if k in d and d[k] is not None:
                val = d[k]
                if isinstance(val, dict) and "value" in val:
                    val = val["value"]
                if isinstance(val, (str, int, float)) and str(val).strip():
                    return val
    return None


def _format_payment_entry(raw_brand, raw_digits="", cc_count=0):
    brand_key = re.sub(r'[\s\-_]+', ' ', (raw_brand or '').strip().upper())
    brand_underscore = brand_key.replace(' ', '_')
    digits_match = re.search(r'(\d{4})\s*$', str(raw_digits or '').strip())
    last4 = digits_match.group(1) if digits_match else ""

    if brand_key in _CARD_BRAND_LABELS:
        label = _CARD_BRAND_LABELS[brand_key]
        count = max(1, cc_count)
        if last4:
            return f"{label} - {last4} ( {count} CC )"
        return f"{label} ( {count} CC )"

    if brand_key in _NON_CARD_PAYMENT_LABELS or brand_underscore in _NON_CARD_PAYMENT_LABELS:
        label = _NON_CARD_PAYMENT_LABELS.get(brand_key) or _NON_CARD_PAYMENT_LABELS.get(brand_underscore)
        if last4:
            return f"{label} - {last4}"
        return label

    if brand_key in ("CC", "CREDIT", "CREDIT CARD", "DEBIT", "DEBIT CARD", "CARD"):
        count = max(1, cc_count)
        if last4:
            return f"CARD - {last4} ( {count} CC )"
        return f"CARD ( {count} CC )"

    if raw_brand and last4:
        return f"{raw_brand.strip().upper()} - {last4}"
    return (raw_brand or "").strip()


def _extract_payment_from_sources(json_objs, html_text, body_text, dom_hints):
    cards = []
    other_methods = []
    seen_entries = set()

    def collect_method(entry):
        if not isinstance(entry, dict):
            return
        brand = ""
        for k in (
            "mopType", "cardType", "brand", "brandName", "mopLogo", "mopName",
            "paymentMethodType", "paymentType", "paymentOptionType",
            "partnerDisplayName", "billingPartner", "type", "name", "displayName",
        ):
            v = entry.get(k)
            if isinstance(v, dict):
                v = v.get("value") or v.get("name") or v.get("type") or v.get("label")
            if isinstance(v, str) and v.strip():
                brand = v.strip()
                break
        digits = ""
        for k in (
            "lastFour", "last4", "accountNumberLastFour", "displayText",
            "maskedAccountNumber", "accountNumber", "cardNumber", "summary", "label",
        ):
            v = entry.get(k)
            if isinstance(v, dict):
                v = v.get("value") or v.get("text") or v.get("formatted")
            if isinstance(v, str) and re.search(r'\d{4}', v):
                digits = v.strip()
                break
        if not brand and digits:
            brand_m = re.search(
                r'\b(VISA|MASTERCARD|MASTER\s*CARD|AMEX|AMERICAN\s*EXPRESS|DISCOVER|JCB|DINERS|PAYPAL)\b',
                digits,
                re.IGNORECASE,
            )
            if brand_m:
                brand = brand_m.group(1)
        if not brand:
            return
        norm_key = re.sub(r'[\s\-_]+', ' ', brand.upper())
        sig = (norm_key, digits[-4:] if len(digits) >= 4 else digits)
        if sig in seen_entries:
            return
        seen_entries.add(sig)
        if norm_key in _CARD_BRAND_LABELS or norm_key in ("CC", "CREDIT", "CREDIT CARD", "DEBIT", "DEBIT CARD", "CARD"):
            cards.append((brand, digits))
        elif norm_key in _NON_CARD_PAYMENT_LABELS or norm_key.replace(' ', '_') in _NON_CARD_PAYMENT_LABELS:
            other_methods.append((brand, digits))
        elif entry.get("partnerDisplayName") or entry.get("billingPartner"):
            other_methods.append((brand, digits))

    for obj in json_objs:
        for d in _iter_nested_dicts(obj):
            for list_key in ("paymentMethods", "mops", "billingMethods", "paymentOptions", "paymentMethodSummaries"):
                if isinstance(d.get(list_key), list):
                    for item in d[list_key]:
                        collect_method(item)
            for single_key in ("paymentMethod", "currentPaymentMethod", "primaryPaymentMethod", "mop", "paymentOption"):
                if isinstance(d.get(single_key), dict):
                    collect_method(d[single_key])
            if any(k in d for k in ("mopType", "cardType", "mopLogo", "lastFour", "last4", "accountNumberLastFour", "partnerDisplayName")):
                collect_method(d)

    if cards:
        return _format_payment_entry(cards[0][0], cards[0][1], cc_count=len(cards))
    if other_methods:
        return _format_payment_entry(other_methods[0][0], other_methods[0][1], cc_count=0)

    # Raw HTML JSON fallback
    if html_text:
        html_cards = []
        for m in re.finditer(
            r'"(?:mopType|cardType|mopLogo|brandName)"\s*:\s*"(VISA|MASTERCARD|MASTER\s*CARD|AMEX|AMERICAN\s*EXPRESS|DISCOVER|JCB|DINERS|PAYPAL|GIFT_CARD|DIRECT_DEBIT)"',
            html_text,
            re.IGNORECASE,
        ):
            brand = m.group(1)
            window = html_text[max(0, m.start() - 200):m.end() + 400]
            dm = re.search(r'"(?:lastFour|last4|displayText|maskedAccountNumber|accountNumberLastFour)"\s*:\s*"[^"]*?(\d{4})"', window)
            last4 = dm.group(1) if dm else ""
            norm_b = re.sub(r'[\s\-_]+', ' ', brand.upper())
            if norm_b in _CARD_BRAND_LABELS:
                if (norm_b, last4) not in html_cards:
                    html_cards.append((norm_b, last4))
            elif norm_b in _NON_CARD_PAYMENT_LABELS or norm_b.replace(' ', '_') in _NON_CARD_PAYMENT_LABELS:
                return _format_payment_entry(brand, last4, cc_count=0)
        if html_cards:
            return _format_payment_entry(html_cards[0][0], html_cards[0][1], cc_count=len(html_cards))

    # Fallback: DOM payment hints or visible body text
    search_texts = []
    if isinstance(dom_hints, dict):
        if dom_hints.get("payment_text"):
            search_texts.append(str(dom_hints["payment_text"]))
        if dom_hints.get("payment_brands"):
            for b in dom_hints["payment_brands"]:
                search_texts.append(str(b))
    if body_text:
        search_texts.append(body_text)
    combined = "\n".join(search_texts)

    # Allow newlines and spaced dots like "• • • • 2102" or "•••• •••• •••• 2102"
    card_pattern = re.compile(
        r'\b(VISA|MASTERCARD|MASTER\s*CARD|AMEX|AMERICAN\s*EXPRESS|DISCOVER|JCB|DINERS)\b'
        r'[\s\S]{0,60}?(?:(?:[•*xX·\.\-]\s*){2,}|\bending\s+in\s+|\bterminada\s+en\s+|\bđuôi\s+)(\d{4})\b',
        re.IGNORECASE,
    )
    matches = card_pattern.findall(combined)
    if matches:
        unique_cards = list(dict.fromkeys((m[0].upper(), m[1]) for m in matches))
        return _format_payment_entry(unique_cards[0][0], unique_cards[0][1], cc_count=len(unique_cards))

    # Card brand via img alt/src/aria-label + masked digits anywhere in payment/body
    if isinstance(dom_hints, dict) and dom_hints.get("payment_brands"):
        digits_m = re.search(r'(?:(?:[•*·xX]\s*){3,}|\bending\s+in\s+|\bterminada\s+en\s+)(\d{4})\b', combined, re.IGNORECASE)
        unique_brands = []
        for raw_b in dom_hints["payment_brands"]:
            norm_b = re.sub(r'[\s\-_]+', ' ', str(raw_b).strip().upper())
            if norm_b not in unique_brands:
                unique_brands.append(norm_b)
        card_brands = [b for b in unique_brands if b in _CARD_BRAND_LABELS]
        if card_brands:
            return _format_payment_entry(card_brands[0], digits_m.group(1) if digits_m else "", cc_count=len(card_brands))
        for norm_b in unique_brands:
            if norm_b in _NON_CARD_PAYMENT_LABELS or norm_b.replace(' ', '_') in _NON_CARD_PAYMENT_LABELS:
                return _format_payment_entry(norm_b, digits_m.group(1) if digits_m else "", cc_count=0)

    # Non-card / carrier / partner payment text fallback
    non_card_m = re.search(
        r'\b(PayPal|Gift\s*Card|Direct\s*Debit|SEPA|Apple\s*(?:Billing|Pay)|Google\s*Play|iDEAL|'
        r'Movistar|Vodafone|Orange|Yoigo|Telefónica|Telefonica|O2|Sky|Virgin\s*Media|T-Mobile|Verizon)\b',
        combined,
        re.IGNORECASE,
    )
    if non_card_m:
        found = non_card_m.group(1).strip()
        formatted = _format_payment_entry(found, "", cc_count=0)
        return formatted or found

    return ""


def _extract_profiles_from_sources(json_objs, html_text, dom_hints):
    profiles = []
    seen = set()

    def add_profile(name):
        if not isinstance(name, str):
            return
        cleaned = _decode_netflix_escapes(name).strip()
        if not cleaned or len(cleaned) > 50:
            return
        if cleaned.lower() in _IGNORED_PROFILE_NAMES:
            return
        if cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            profiles.append(cleaned)

    for obj in json_objs:
        for d in _iter_nested_dicts(obj):
            if "profileName" in d:
                val = d["profileName"]
                if isinstance(val, dict) and "value" in val:
                    val = val["value"]
                add_profile(val)
            if isinstance(d.get("profiles"), list):
                for item in d["profiles"]:
                    if isinstance(item, dict):
                        add_profile(item.get("profileName") or item.get("name"))
            elif isinstance(d.get("profiles"), dict):
                for item in d["profiles"].values():
                    if isinstance(item, dict):
                        summary = item.get("summary")
                        if isinstance(summary, dict):
                            val = summary.get("value") if isinstance(summary.get("value"), dict) else summary
                            add_profile(val.get("profileName") or val.get("name"))
                        add_profile(item.get("profileName") or item.get("name"))

    if html_text:
        for m in re.finditer(r'"profileName"\s*:\s*"([^"\\]{1,60}(?:\\.[^"\\]{0,20})*)"', html_text):
            add_profile(m.group(1))

    if isinstance(dom_hints, dict) and isinstance(dom_hints.get("profiles"), list):
        for p in dom_hints["profiles"]:
            add_profile(p)

    return profiles


def extract_netflix_account_info(html="", body_text="", runtime_json=None, dom_hints=None, status_code="LIVE", extra_jsons=None):
    """Trích xuất thông tin chi tiết tài khoản Netflix từ runtime JSON, XHR JSON, HTML và nội dung trang."""
    status_map = {
        "LIVE": "Active",
        "EXPIRED": "Expired / On Hold",
        "DEAD": "Dead",
        "UNKNOWN": "Unknown",
    }
    info = {
        "status": status_map.get(status_code, "Unknown"),
        "region": "",
        "member_since": "",
        "plan": "",
        "payment": "",
        "next_billing": "",
        "profiles": [],
        "email": "",
    }

    json_objs = []
    if isinstance(runtime_json, dict):
        json_objs.append(runtime_json)
    elif isinstance(runtime_json, str) and runtime_json.strip():
        try:
            parsed_rt = json.loads(runtime_json)
            if isinstance(parsed_rt, dict):
                json_objs.append(parsed_rt)
        except Exception:
            pass
    if isinstance(extra_jsons, list):
        for item in extra_jsons:
            if isinstance(item, (dict, list)):
                json_objs.append(item)

    decoded_html = _decode_netflix_escapes(html or "")

    # Region
    region_code = _extract_first_scalar(json_objs, ("countryOfSignup", "signupCountry", "currentCountry", "geoCountry"))
    if not region_code and decoded_html:
        m = re.search(r'"(?:countryOfSignup|signupCountry|currentCountry|geoCountry)"\s*:\s*"([A-Z]{2})"', decoded_html)
        if m:
            region_code = m.group(1)
    if region_code:
        info["region"] = _country_code_to_name(region_code)
        code_str = str(region_code).strip().upper()
        if len(code_str) == 2 and code_str.isalpha():
            info["region_code"] = code_str

    # Member Since
    ms_val = _extract_first_scalar(json_objs, ("memberSince", "memberSinceDate", "membershipSince", "formattedMemberSince"))
    if not ms_val and decoded_html:
        m = re.search(r'"(?:memberSince|memberSinceDate|membershipSince|formattedMemberSince)"\s*:\s*"([^"]{3,50})"', decoded_html)
        if m:
            ms_val = m.group(1)
    if not ms_val and body_text:
        m = re.search(
            r'(?:member\s+since|thành\s+viên\s+từ|miembro\s+desde|membre\s+depuis|mitglied\s+seit|membro\s+desde|membro\s+dal)\s*[:\-]?\s*([^\n|]{3,40})',
            body_text,
            re.IGNORECASE,
        )
        if m:
            ms_val = m.group(1).strip()
    if ms_val:
        info["member_since"] = _format_netflix_date(ms_val)

    # Plan
    plan_val = _extract_first_scalar(json_objs, ("localizedPlanName", "planName", "currentPlanName", "planTitle"))
    if not plan_val and decoded_html:
        m = re.search(r'"(?:localizedPlanName|planName|currentPlanName)"\s*:\s*"([^"]{2,60})"', decoded_html)
        if m:
            plan_val = m.group(1)
    if not plan_val and isinstance(dom_hints, dict) and dom_hints.get("plan_text"):
        plan_val = dom_hints["plan_text"]
    if not plan_val and body_text:
        m = re.search(
            r'\b(Standard\s+with\s+ads|Estándar\s+con\s+anuncios|Tiêu\s+chuẩn\s+có\s+quảng\s+cáo|'
            r'Premium|Standard|Estándar|Tiêu\s+chuẩn|Basic|Básico|Cơ\s+bản|Mobile|Di\s+động)\b',
            body_text,
            re.IGNORECASE,
        )
        if m:
            plan_val = m.group(1)
    if plan_val:
        normalized = _normalize_netflix_plan_name(plan_val)
        if normalized and normalized != "Unknown Plan":
            info["plan"] = normalized

    # Payment
    info["payment"] = _extract_payment_from_sources(json_objs, decoded_html, body_text or "", dom_hints)

    # Next Billing
    nb_val = _extract_first_scalar(
        json_objs,
        ("nextBillingDate", "formattedNextBillingDate", "nextPaymentDate", "nextChargeDate", "billingDate", "nextInvoiceDate"),
    )
    if not nb_val and decoded_html:
        m = re.search(
            r'"(?:nextBillingDate|formattedNextBillingDate|nextPaymentDate|nextChargeDate|billingDate)"\s*:\s*(?:"([^"]{3,60})"|\{\s*"[^"]+"\s*:\s*"([^"]{3,60})")',
            decoded_html,
        )
        if m:
            nb_val = m.group(1) or m.group(2)
    if not nb_val and isinstance(dom_hints, dict) and dom_hints.get("next_billing_text"):
        nb_val = dom_hints["next_billing_text"]
    if not nb_val and body_text:
        m = re.search(
            r'(?:your\s+next\s+billing\s+date\s+is|next\s+(?:billing\s+date|payment(?:\s+date)?)|'
            r'ngày\s+thanh\s+toán\s+tiếp\s+theo|khoản\s+thanh\s+toán\s+tiếp\s+theo|'
            r'tu\s+próxima\s+fecha\s+de\s+facturación\s+es|próxima\s+fecha\s+de\s+facturación|próximo\s+pago|'
            r'prochaine\s+date\s+de\s+facturation|nächster\s+abrechnungstermin)\s*[:\-]?\s*[\r\n]*\s*([^\r\n|]{4,60})',
            body_text,
            re.IGNORECASE,
        )
        if m:
            nb_val = m.group(1).strip()
    if nb_val:
        info["next_billing"] = _format_netflix_date(nb_val)

    # Profiles
    info["profiles"] = _extract_profiles_from_sources(json_objs, decoded_html, dom_hints)

    # Email
    email_val = _extract_first_scalar(json_objs, ("emailAddress", "accountEmail", "userEmail", "email"))
    if isinstance(email_val, str):
        email_val = _decode_netflix_escapes(email_val).strip()
        if not _EMAIL_RE.match(email_val) or email_val.lower().endswith("@netflix.com"):
            email_val = ""
    else:
        email_val = ""
    if not email_val and decoded_html:
        m = re.search(r'"(?:emailAddress|accountEmail|userEmail)"\s*:\s*"([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})"', decoded_html)
        if m and not m.group(1).lower().endswith("@netflix.com"):
            email_val = m.group(1)
    if not email_val and isinstance(dom_hints, dict) and dom_hints.get("email"):
        cand = str(dom_hints["email"]).strip()
        if _EMAIL_RE.match(cand) and not cand.lower().endswith("@netflix.com"):
            email_val = cand
    if not email_val and body_text:
        for m in re.finditer(r'\b([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})\b', body_text):
            if not m.group(1).lower().endswith("@netflix.com"):
                email_val = m.group(1)
                break
    info["email"] = email_val

    return info


def merge_account_info(base, extra):
    merged = dict(base or {})
    if not isinstance(extra, dict):
        return merged
    for key in ("status", "region", "region_code", "member_since", "plan", "payment", "next_billing", "email"):
        if not merged.get(key) and extra.get(key):
            merged[key] = extra[key]
    combined_profiles = []
    seen_profiles = set()
    for src in (merged.get("profiles") or [], extra.get("profiles") or []):
        for p in src:
            name = str(p or "").strip()
            if name and name.lower() not in seen_profiles and name.lower() not in _IGNORED_PROFILE_NAMES:
                seen_profiles.add(name.lower())
                combined_profiles.append(name)
    merged["profiles"] = combined_profiles
    return merged


def format_account_info_text(info, fallback_email=""):
    if not isinstance(info, dict) or not info:
        return ""
    profiles = info.get("profiles") or []
    if isinstance(profiles, list):
        profiles_str = ", ".join(str(p).strip() for p in profiles if str(p).strip())
    else:
        profiles_str = str(profiles).strip()

    lines = [
        f"Status: {info.get('status') or 'N/A'}",
        f"Region: {info.get('region') or 'N/A'}",
        f"Member Since: {info.get('member_since') or 'N/A'}",
        f"Plan: {info.get('plan') or 'N/A'}",
        f"Payment: {info.get('payment') or 'N/A'}",
        f"Next Billing: {info.get('next_billing') or 'N/A'}",
        f"Profiles: {profiles_str or 'N/A'}",
        f"Email: {info.get('email') or fallback_email or 'N/A'}",
    ]
    if info.get("last_watched"):
        lines.append(f"Last Watched: {info['last_watched']}")
    target_profile = info.get("target_profile")
    if isinstance(target_profile, dict) and target_profile.get("name"):
        tp_label = target_profile["name"]
        if target_profile.get("already_vietnamese"):
            tp_label += " (Sẵn Tiếng Việt)"
        elif target_profile.get("last_watched"):
            tp_label += f" ({target_profile['last_watched']})"
        lines.append(f"Target Profile: {tp_label}")
    return "\n".join(lines)


_HTTP_CHECK_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_PAYMENT_BRAND_ATTR_RE = re.compile(
    r'(visa|mastercard|master[\s_-]?card|amex|american[\s_-]?express|discover|jcb|diners|paypal)',
    re.IGNORECASE,
)


def _extract_balanced_json_object(text, start_idx):
    """Tách object JSON cân bằng dấu ngoặc nhọn từ vị trí `{`."""
    if start_idx < 0 or start_idx >= len(text) or text[start_idx] != '{':
        return ""
    depth = 0
    in_string = False
    escape = False
    for idx in range(start_idx, len(text)):
        ch = text[idx]
        if in_string:
            if escape:
                escape = False
            elif ch == '\\':
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    return text[start_idx:idx + 1]
    return ""


def _parse_js_json_literal(raw_json):
    if not raw_json:
        return None
    normalized = re.sub(r'\\x([0-9a-fA-F]{2})', r'\\u00\1', raw_json)
    normalized = re.sub(r"(?<!\\)((?:\\\\)*)\\'", r"\1'", normalized)
    try:
        parsed = json.loads(normalized)
        return parsed if isinstance(parsed, (dict, list)) else None
    except Exception:
        return None


def _extract_embedded_runtime_json(html_text):
    """Đọc các object JSON nhúng trong HTML SSR (`reactContext`, `falcorCache`, script JSON)."""
    if not isinstance(html_text, str) or not html_text:
        return None, []
    runtime = {}
    extra_jsons = []

    for key, pattern in (
        ("reactContext", r'(?:window\.)?netflix\.reactContext\s*=\s*'),
        ("falcorCache", r'(?:window\.)?netflix\.falcorCache\s*=\s*'),
    ):
        m = re.search(pattern, html_text)
        if not m:
            continue
        pos = m.end()
        while pos < len(html_text) and html_text[pos].isspace():
            pos += 1
        if pos < len(html_text) and html_text[pos] == '{':
            raw_obj = _extract_balanced_json_object(html_text, pos)
            parsed = _parse_js_json_literal(raw_obj)
            if isinstance(parsed, dict):
                runtime[key] = parsed
        elif html_text[pos:pos + 11] == 'JSON.parse(':
            str_match = re.match(r'JSON\.parse\(\s*(["\'])((?:\\.|(?!\1).)*)\1\s*\)', html_text[pos:])
            if str_match:
                try:
                    raw_inner = str_match.group(2)
                    if str_match.group(1) == "'":
                        raw_inner = raw_inner.replace('"', '\\"').replace("\\'", "'")
                    decoded = json.loads('"' + re.sub(r'\\x([0-9a-fA-F]{2})', r'\\u00\1', raw_inner) + '"')
                    parsed = json.loads(decoded)
                    if isinstance(parsed, dict):
                        runtime[key] = parsed
                except Exception:
                    pass

    for m in re.finditer(r'<script[^>]+type=["\']application/json["\'][^>]*>([\s\S]*?)</script>', html_text, re.IGNORECASE):
        parsed = _parse_js_json_literal(m.group(1).strip())
        if parsed is not None:
            extra_jsons.append(parsed)

    return (runtime or None), extra_jsons


def _extract_html_text(html_text):
    if not isinstance(html_text, str) or not html_text:
        return ""
    cleaned = re.sub(r'<(script|style|noscript|svg)\b[^>]*>[\s\S]*?</\1>', '\n', html_text, flags=re.IGNORECASE)
    cleaned = re.sub(r'<br\s*/?>|</(?:p|div|li|tr|h[1-6]|section|article|header|footer|dd|dt)>', '\n', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'<[^>]+>', ' ', cleaned)
    cleaned = html_lib.unescape(cleaned)
    lines = [' '.join(line.split()) for line in cleaned.splitlines()]
    return '\n'.join(line for line in lines if line)


class _PageDomHintParser(HTMLParser):
    _BLOCK_TAGS = frozenset({'script', 'style', 'noscript'})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.profiles = []
        self.payment_brands = []
        self.payment_texts = []
        self.next_billing_text = ""
        self.plan_text = ""
        self.email = ""
        self.has_plan_link = False
        self._skip_depth = 0
        self._captures = []

    def handle_starttag(self, tag, attrs):
        tag_l = tag.lower()
        if tag_l in self._BLOCK_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        attr_map = {k.lower(): (v or '') for k, v in attrs if k}
        data_uia = attr_map.get('data-uia', '').lower()
        cls = attr_map.get('class', '').lower()
        href = attr_map.get('href', '').lower()

        if tag_l == 'a' and href:
            if any(p in href for p in ('/cancelplan', '/account/membership/plan', '/changeplan')):
                self.has_plan_link = True

        if tag_l in ('img', 'svg') or 'aria-label' in attr_map or 'mop' in data_uia or 'payment' in data_uia:
            for key in ('alt', 'aria-label', 'src', 'data-uia'):
                val = attr_map.get(key)
                if not val:
                    continue
                m = _PAYMENT_BRAND_ATTR_RE.search(val)
                if m:
                    self.payment_brands.append(re.sub(r'[_-]+', ' ', m.group(1)))

        roles = []
        if 'profile-name' in cls.split() or data_uia in ('profile-name', 'account-profile-name'):
            roles.append('profile')
        if data_uia == 'account-email' or 'email' in data_uia:
            roles.append('email')
        if any(k in data_uia for k in ('plan-label', 'plan-name', 'membership-plan')):
            roles.append('plan')
        if any(k in data_uia for k in ('payment', 'mop', 'billing', 'card')):
            roles.append('payment')
        if any(k in data_uia for k in ('next-billing', 'next-payment', 'billing-date')):
            roles.append('next_billing')

        if roles:
            self._captures.append([tag_l, roles, []])

    def handle_data(self, data):
        if self._skip_depth > 0 or not self._captures:
            return
        for entry in self._captures:
            entry[2].append(data)

    def handle_endtag(self, tag):
        tag_l = tag.lower()
        if tag_l in self._BLOCK_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0 or not self._captures:
            return
        for idx in range(len(self._captures) - 1, -1, -1):
            if self._captures[idx][0] == tag_l:
                _, roles, parts = self._captures.pop(idx)
                text = ' '.join(''.join(parts).split()).strip()
                if not text:
                    break
                if 'profile' in roles and len(text) <= 50:
                    self.profiles.append(text)
                if 'email' in roles and not self.email:
                    self.email = text
                if 'plan' in roles and not self.plan_text:
                    self.plan_text = text
                if 'payment' in roles and len(text) <= 200:
                    self.payment_texts.append(text)
                if 'next_billing' in roles and not self.next_billing_text:
                    self.next_billing_text = text
                break


def _parse_http_page_snapshot(html_text):
    """Phân tích HTML HTTP thành body text, runtime JSON nhúng và DOM hints."""
    html_str = html_text if isinstance(html_text, str) else ""
    raw_body = _extract_html_text(html_str)
    runtime_json, extra_jsons = _extract_embedded_runtime_json(html_str)
    dom_hints = {
        "profiles": [],
        "payment_brands": [],
        "payment_text": "",
        "next_billing_text": "",
        "plan_text": "",
        "email": "",
        "has_plan_link": False,
    }
    if html_str:
        try:
            parser = _PageDomHintParser()
            parser.feed(html_str)
            parser.close()
            dom_hints = {
                "profiles": parser.profiles,
                "payment_brands": parser.payment_brands,
                "payment_text": "\n".join(parser.payment_texts),
                "next_billing_text": parser.next_billing_text,
                "plan_text": parser.plan_text,
                "email": parser.email,
                "has_plan_link": parser.has_plan_link,
            }
        except Exception:
            pass
    return html_str, raw_body, runtime_json, dom_hints, extra_jsons


def _extract_first_bool(objs, keys):
    for obj in objs:
        for d in _iter_nested_dicts(obj):
            for k in keys:
                val = d.get(k)
                if isinstance(val, dict) and "value" in val:
                    val = val["value"]
                if isinstance(val, bool):
                    return val
    return None


def _extract_shakti_meta(json_objs, html_text=""):
    build_id = str(_extract_first_scalar(json_objs, ("BUILD_IDENTIFIER", "buildIdentifier")) or "").strip()
    auth_url = str(_extract_first_scalar(json_objs, ("authURL", "authUrl")) or "").strip()
    decoded = _decode_netflix_escapes(html_text or "") if html_text else ""
    if not build_id and decoded:
        m = re.search(r'"(?:BUILD_IDENTIFIER|buildIdentifier)"\s*:\s*"([^"]{4,40})"', decoded)
        if m:
            build_id = m.group(1).strip()
    if not auth_url and decoded:
        m = re.search(r'"(?:authURL|authUrl)"\s*:\s*"([^"]{10,200})"', decoded)
        if m:
            auth_url = m.group(1).strip()
    return build_id, auth_url


_VIETNAMESE_CODE_RE = re.compile(r'^vi(?:[-_][a-z]{2,4})?$', re.IGNORECASE)
_LANG_CODE_RE = re.compile(r'^[a-z]{2,3}(?:[-_][a-z]{2,4})?$', re.IGNORECASE)
_NON_LANG_VALUES = frozenset({"on", "off", "true", "false", "yes", "save", "submit", "cancel", "null", "none"})
_PROFILE_LANG_KEYS = ("primaryLanguage", "displayLanguage", "language", "preferredLanguage")
_SELECTED_LANG_KEYS = (
    "primaryLanguage", "displayLanguage", "selectedDisplayLanguage",
    "primaryDisplayLanguage", "currentDisplayLanguage", "currentLanguage",
)


def _extract_language_scalar(raw_val, root_obj=None, _depth=0):
    """Trích xuất mã hoặc tên ngôn ngữ dạng chuỗi từ string/dict/Apollo ref của Netflix."""
    if raw_val is None or _depth > 4:
        return ""
    if isinstance(raw_val, str):
        return _decode_netflix_escapes(raw_val).strip()
    if isinstance(raw_val, dict):
        if raw_val.get("isSelected") is False or raw_val.get("selected") is False or raw_val.get("checked") is False:
            return ""
        ref = raw_val.get("__ref")
        if isinstance(ref, str) and ref:
            if isinstance(root_obj, dict) and isinstance(root_obj.get(ref), dict):
                resolved = _extract_language_scalar(root_obj[ref], root_obj=root_obj, _depth=_depth + 1)
                if resolved:
                    return resolved
            m = re.search(r'"(?:id|code|bcp47|locale|language|languageCode)"\s*:\s*"([^"]+)"', ref)
            if m:
                return _decode_netflix_escapes(m.group(1)).strip()
            m2 = re.search(r':([A-Za-z]{2,3}(?:[-_][A-Za-z]{2,4})?)$', ref)
            if m2:
                return m2.group(1).strip()
        for k in ("id", "code", "bcp47", "languageCode", "locale", "value", "language", "displayName", "name", "label"):
            if k in raw_val and raw_val[k] is not None:
                val = _extract_language_scalar(raw_val[k], root_obj=root_obj, _depth=_depth + 1)
                if val:
                    return val
    return ""


def _is_vietnamese_language(raw_val):
    """Kiểm tra một giá trị ngôn ngữ có phải Tiếng Việt (`vi`, `vi-VN`, `vi-PH`, `Tiếng Việt`,...) không."""
    s = _extract_language_scalar(raw_val)
    if not s:
        return False
    if _VIETNAMESE_CODE_RE.match(s):
        return True
    low = s.lower()
    return low in ("tiếng việt", "tieng viet", "vietnamese")


def _looks_like_language_value(raw_val):
    s = _extract_language_scalar(raw_val)
    if not s:
        return False
    low = s.lower()
    if low in _NON_LANG_VALUES:
        return False
    return bool(_LANG_CODE_RE.match(s)) or _is_vietnamese_language(s)


def _extract_profile_language_from_dict(d, root_obj=None):
    if not isinstance(d, dict):
        return ""
    for key in _PROFILE_LANG_KEYS:
        if key in d and d[key] is not None:
            val = _extract_language_scalar(d[key], root_obj=root_obj)
            if _looks_like_language_value(val):
                return val
    return ""


def _extract_profile_entries_from_sources(json_objs, html_text=""):
    """Trích xuất danh sách hồ sơ kèm GUID và ngôn ngữ (`{guid, name, is_kids, language}`) từ JSON/HTML Netflix."""
    entries = []
    by_guid = {}

    def add_entry(guid, name="", is_kids=False, language=""):
        g = _decode_netflix_escapes(str(guid or "")).strip()
        if not g or len(g) < 6 or len(g) > 64 or not re.match(r'^[A-Za-z0-9_\-]+$', g):
            return
        n = _decode_netflix_escapes(str(name or "")).strip()
        if n.lower() in _IGNORED_PROFILE_NAMES:
            n = ""
        lang = _extract_language_scalar(language)
        if not _looks_like_language_value(lang):
            lang = ""
        if g in by_guid:
            if n and not by_guid[g]["name"]:
                by_guid[g]["name"] = n
            if is_kids:
                by_guid[g]["is_kids"] = True
            if lang and (not by_guid[g].get("language") or (_is_vietnamese_language(lang) and not _is_vietnamese_language(by_guid[g].get("language")))):
                by_guid[g]["language"] = lang
            return
        item = {"guid": g, "name": n, "is_kids": bool(is_kids), "language": lang}
        by_guid[g] = item
        entries.append(item)

    for obj in json_objs:
        root_dict = obj if isinstance(obj, dict) else None
        for d in _iter_nested_dicts(obj):
            if isinstance(d.get("profiles"), dict):
                for key_guid, item in d["profiles"].items():
                    if not isinstance(item, dict):
                        continue
                    summary = item.get("summary")
                    src = summary.get("value") if isinstance(summary, dict) and isinstance(summary.get("value"), dict) else (summary if isinstance(summary, dict) else item)
                    name = src.get("profileName") or src.get("name") or item.get("profileName") or ""
                    guid = src.get("guid") or item.get("guid") or key_guid
                    is_kids = bool(src.get("isKids") or item.get("isKids"))
                    lang = _extract_profile_language_from_dict(src, root_obj=root_dict) or _extract_profile_language_from_dict(item, root_obj=root_dict)
                    if name or (isinstance(key_guid, str) and len(key_guid) >= 16):
                        add_entry(guid, name, is_kids, lang)
            elif isinstance(d.get("profiles"), list):
                for item in d["profiles"]:
                    if isinstance(item, dict) and item.get("guid"):
                        add_entry(
                            item.get("guid"),
                            item.get("profileName") or item.get("name") or "",
                            bool(item.get("isKids")),
                            _extract_profile_language_from_dict(item, root_obj=root_dict),
                        )
            if d.get("guid") and (
                d.get("__typename") == "Profile"
                or d.get("profileName")
                or d.get("avatarName")
                or "isKids" in d
            ):
                val_name = d.get("profileName") or d.get("name")
                if isinstance(val_name, dict):
                    val_name = val_name.get("value")
                add_entry(
                    d.get("guid"),
                    val_name or "",
                    bool(d.get("isKids")),
                    _extract_profile_language_from_dict(d, root_obj=root_dict),
                )

    if html_text:
        decoded = _decode_netflix_escapes(html_text)
        for m in re.finditer(r'/settings/(?:viewed|language)/([A-Za-z0-9_\-]{12,48})', decoded):
            add_entry(m.group(1))
        for m in re.finditer(r'Profile:\{"guid":"([A-Za-z0-9_\-]{12,48})"\}', decoded):
            add_entry(m.group(1))
        for m in re.finditer(
            r'"__typename"\s*:\s*"Profile"[^\{\}]{0,300}?"guid"\s*:\s*"([A-Za-z0-9_\-]{12,48})"[^\{\}]{0,300}?"(?:profileName|name)"\s*:\s*"([^"\\]{1,50})"',
            decoded,
        ):
            add_entry(m.group(1), m.group(2))
        for m in re.finditer(
            r'"guid"\s*:\s*"([A-Za-z0-9_\-]{12,48})"[^\{\}]{0,300}?"(?:profileName|name)"\s*:\s*"([^"\\]{1,50})"[^\{\}]{0,200}?"__typename"\s*:\s*"Profile"',
            decoded,
        ):
            add_entry(m.group(1), m.group(2))
        for m in re.finditer(
            r'"guid"\s*:\s*"([A-Za-z0-9_\-]{12,48})"[^\{\}]{0,300}?"profileName"\s*:\s*"([^"\\]{1,50})"',
            decoded,
        ):
            add_entry(m.group(1), m.group(2))
        for m in re.finditer(
            r'"profileName"\s*:\s*"([^"\\]{1,50})"[^\{\}]{0,300}?"guid"\s*:\s*"([A-Za-z0-9_\-]{12,48})"',
            decoded,
        ):
            add_entry(m.group(2), m.group(1))
        for m in re.finditer(
            r'"guid"\s*:\s*"([A-Za-z0-9_\-]{12,48})"[^\{\}]{0,400}?"(?:primaryLanguage|displayLanguage|language)"\s*:\s*"([^"\\]{2,30})"',
            decoded,
        ):
            add_entry(m.group(1), language=m.group(2))
        for m in re.finditer(
            r'"(?:primaryLanguage|displayLanguage|language)"\s*:\s*"([^"\\]{2,30})"[^\{\}]{0,400}?"guid"\s*:\s*"([A-Za-z0-9_\-]{12,48})"',
            decoded,
        ):
            add_entry(m.group(2), language=m.group(1))
        for m in re.finditer(
            r'"guid"\s*:\s*"([A-Za-z0-9_\-]{12,48})"[^\{\}]{0,400}?"(?:primaryLanguage|displayLanguage)"\s*:\s*\{[^\{\}]{0,200}?"(?:id|code|bcp47|value)"\s*:\s*"([^"\\]{2,30})"',
            decoded,
        ):
            add_entry(m.group(1), language=m.group(2))

    return entries


class _SelectedLanguageInputParser(HTMLParser):
    """Đọc ngôn ngữ hiển thị đang được chọn (radio checked / option selected) trên trang `/settings/language/<guid>`."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.selected_language = ""
        self._in_lang_select = False

    def handle_starttag(self, tag, attrs):
        if self.selected_language:
            return
        tag_l = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs if k}
        if tag_l == "select":
            sig = " ".join(str(attr_map.get(k) or "") for k in ("name", "id", "data-uia", "aria-label")).lower()
            self._in_lang_select = "lang" in sig or not sig
            return
        if tag_l == "input":
            input_type = (attr_map.get("type") or "").strip().lower()
            if input_type == "checkbox":
                return
            has_checked = "checked" in attr_map and str(attr_map.get("checked") or "").strip().lower() != "false"
            if not has_checked:
                return
            name_attr = (attr_map.get("name") or "").strip().lower()
            if input_type == "radio" or name_attr in ("language", "displaylanguage", "primarylanguage", "display-language"):
                val = (attr_map.get("value") or "").strip()
                if _looks_like_language_value(val):
                    self.selected_language = val
            return
        if tag_l == "option" and self._in_lang_select:
            has_selected = "selected" in attr_map and str(attr_map.get("selected") or "").strip().lower() != "false"
            if has_selected:
                val = (attr_map.get("value") or "").strip()
                if _looks_like_language_value(val):
                    self.selected_language = val
            return
        if (attr_map.get("role") or "").strip().lower() == "radio":
            if (attr_map.get("aria-checked") or "").strip().lower() == "true":
                val = (attr_map.get("value") or attr_map.get("data-value") or "").strip()
                if _looks_like_language_value(val):
                    self.selected_language = val

    def handle_endtag(self, tag):
        if tag.lower() == "select":
            self._in_lang_select = False


def _extract_selected_language_from_page(html_text, guid=""):
    """Trích xuất ngôn ngữ hiển thị đang được chọn của 1 hồ sơ từ trang `/settings/language/<guid>` (tránh khớp nhầm danh sách tùy chọn)."""
    if not isinstance(html_text, str) or not html_text:
        return ""

    runtime_json, extra_jsons = _extract_embedded_runtime_json(html_text)
    json_objs = ([runtime_json] if isinstance(runtime_json, dict) else []) + list(extra_jsons or [])

    # 1. Tìm đúng Profile node (theo guid hoặc __typename == Profile) trong JSON nhúng
    for obj in json_objs:
        root_dict = obj if isinstance(obj, dict) else None
        for d in _iter_nested_dicts(obj):
            if guid and d.get("guid") == guid:
                lang = _extract_profile_language_from_dict(d, root_obj=root_dict)
                if lang:
                    return lang
            if isinstance(d.get("profiles"), dict) and guid and isinstance(d["profiles"].get(guid), dict):
                item = d["profiles"][guid]
                summary = item.get("summary")
                src = summary.get("value") if isinstance(summary, dict) and isinstance(summary.get("value"), dict) else (summary if isinstance(summary, dict) else item)
                lang = _extract_profile_language_from_dict(src, root_obj=root_dict) or _extract_profile_language_from_dict(item, root_obj=root_dict)
                if lang:
                    return lang

    # 2. Tìm khóa ngôn ngữ hiển thị tường minh (primaryLanguage / displayLanguage / selectedDisplayLanguage...)
    for obj in json_objs:
        root_dict = obj if isinstance(obj, dict) else None
        for d in _iter_nested_dicts(obj):
            for key in _SELECTED_LANG_KEYS:
                if key in d and d[key] is not None and not isinstance(d[key], list):
                    val = _extract_language_scalar(d[key], root_obj=root_dict)
                    if _looks_like_language_value(val):
                        return val
            for list_key in ("displayLanguages", "primaryLanguages", "displayLanguageOptions"):
                if isinstance(d.get(list_key), list):
                    for opt in d[list_key]:
                        if isinstance(opt, dict) and (
                            opt.get("isSelected") is True or opt.get("selected") is True or opt.get("checked") is True
                        ):
                            val = _extract_language_scalar(opt, root_obj=root_dict)
                            if _looks_like_language_value(val):
                                return val

    # 3. Đọc radio/option đang được checked/selected trong HTML render
    try:
        parser = _SelectedLanguageInputParser()
        parser.feed(html_text)
        parser.close()
        if parser.selected_language:
            return parser.selected_language
    except Exception:
        pass

    # 4. Regex dự phòng trên Apollo cache nhúng trong HTML (chỉ khóa primaryLanguage/displayLanguage tường minh)
    decoded = _decode_netflix_escapes(html_text)
    for pattern in (
        r'"(?:primaryLanguage|displayLanguage|selectedDisplayLanguage|primaryDisplayLanguage)"\s*:\s*"([A-Za-z]{2,3}(?:[-_][A-Za-z]{2,4})?)"',
        r'"(?:primaryLanguage|displayLanguage|selectedDisplayLanguage|primaryDisplayLanguage)"\s*:\s*\{[^\{\}]{0,200}?"(?:id|code|bcp47|value)"\s*:\s*"([A-Za-z]{2,3}(?:[-_][A-Za-z]{2,4})?)"',
    ):
        m = re.search(pattern, decoded)
        if m and _looks_like_language_value(m.group(1)):
            return m.group(1).strip()

    return ""


def _fetch_profile_language_http(session, guid):
    """Lấy ngôn ngữ hiển thị hiện tại của 1 hồ sơ qua trang `/settings/language/<guid>`."""
    if session is None or not guid:
        return ""
    try:
        resp = session.get(
            f"https://www.netflix.com/settings/language/{guid}",
            allow_redirects=True,
            timeout=8,
        )
        if resp and resp.ok and "login" not in (resp.url or "").lower():
            return _extract_selected_language_from_page(resp.text, guid=guid)
    except Exception:
        pass
    return ""


def _find_vietnamese_profile_http(session, profile_entries):
    """Kiểm tra trước xem có hồ sơ nào đã đặt sẵn Tiếng Việt không. Trả về hồ sơ đầu tiên có Tiếng Việt hoặc None."""
    if not profile_entries:
        return None

    # Ưu tiên kiểm tra hồ sơ thường trước, hồ sơ trẻ em sau
    ordered = [e for e in profile_entries if not e.get("is_kids")] + [e for e in profile_entries if e.get("is_kids")]

    # 1. Kiểm tra ngay ngôn ngữ đã có sẵn từ JSON/HTML các trang đã tải
    for entry in ordered:
        lang = entry.get("language") or ""
        if _is_vietnamese_language(lang):
            return {
                "guid": entry.get("guid") or "",
                "name": entry.get("name") or "",
                "is_kids": bool(entry.get("is_kids")),
                "language": lang,
            }

    if session is None:
        return None

    # 2. Với các hồ sơ chưa rõ ngôn ngữ, gọi `/settings/language/<guid>` và dừng ngay khi gặp hồ sơ Tiếng Việt
    for entry in ordered[:6]:
        if entry.get("language"):
            continue
        guid = (entry.get("guid") or "").strip()
        if not guid:
            continue
        lang = _fetch_profile_language_http(session, guid)
        if lang:
            entry["language"] = lang
            if _is_vietnamese_language(lang):
                return {
                    "guid": guid,
                    "name": entry.get("name") or "",
                    "is_kids": bool(entry.get("is_kids")),
                    "language": lang,
                }

    return None


def _parse_viewing_date_to_datetime(raw_val):
    if raw_val is None:
        return None
    if isinstance(raw_val, (int, float)) and raw_val > 0:
        sec = raw_val / 1000.0 if raw_val > 10**11 else float(raw_val)
        try:
            dt = datetime.fromtimestamp(sec, timezone.utc).replace(tzinfo=None)
            if 2005 <= dt.year <= 2100:
                return dt
        except Exception:
            return None
        return None

    s = _decode_netflix_escapes(str(raw_val)).strip()
    if not s:
        return None

    m = re.search(r'(\d{4})-(\d{1,2})-(\d{1,2})', s)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass

    # Numeric M/D/YY or D/M/YYYY
    m = re.search(r'\b(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})\b', s)
    if m:
        p1, p2, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if yr < 100:
            yr += 2000
        # Netflix default en-US dateStr is M/D/YY
        if 1 <= p1 <= 12 and 1 <= p2 <= 31:
            try:
                return datetime(yr, p1, p2)
            except ValueError:
                pass
        if 1 <= p2 <= 12 and 1 <= p1 <= 31:
            try:
                return datetime(yr, p2, p1)
            except ValueError:
                pass

    # Day Month Year or Month Day, Year
    m = re.search(r'\b(\d{1,2})\s*(?:de\s+|th\s+)?([A-Za-zÀ-ÿ]+)\.?\s*(?:de\s+|,?\s*)(\d{4})\b', s)
    if m:
        mon = _MONTH_MAP.get(m.group(2).rstrip('.').lower())
        if mon:
            try:
                return datetime(int(m.group(3)), mon, int(m.group(1)))
            except ValueError:
                pass

    m = re.search(r'\b([A-Za-zÀ-ÿ]+)\.?\s+(\d{1,2}),?\s+(\d{4})\b', s)
    if m:
        mon = _MONTH_MAP.get(m.group(1).rstrip('.').lower())
        if mon:
            try:
                return datetime(int(m.group(3)), mon, int(m.group(2)))
            except ValueError:
                pass

    return None


_NETFLIX_GRAPHQL_URL = "https://www.netflix.com/graphql"
_NETFLIX_VIEWING_HISTORY_QUERY_ID = "d17f5a15-6eff-464c-8099-1a1fe5a4d82c"
_NETFLIX_SAVE_LANGUAGE_QUERY_ID = "f56540ec-347c-406f-8685-4d79f5c25055"


def _extract_latest_watch_from_viewing_payload(data=None, html_text=""):
    """Trả về `(verified: bool, latest_dt: datetime | None)`. `verified=True, latest_dt=None` chỉ khi xác nhận rỗng thật sự."""
    dates = []
    verified = False

    # 1. Netflix 2026 GraphQL `ViewingHistoryPaginated`
    if isinstance(data, dict):
        profile_node = (data.get("data") or {}).get("profile") if isinstance(data.get("data"), dict) else None
        vh_conn = profile_node.get("viewingHistoryPaginated") if isinstance(profile_node, dict) else None
        if isinstance(vh_conn, dict) and isinstance(vh_conn.get("edges"), list):
            for edge in vh_conn["edges"]:
                node = edge.get("node") if isinstance(edge, dict) else None
                if not isinstance(node, dict):
                    continue
                dt = _parse_viewing_date_to_datetime(node.get("lastWatchedTimeMs"))
                if dt is not None:
                    dates.append(dt)
            return True, (max(dates) if dates else None)

        # 2. Legacy Shakti `viewedItems`
        if isinstance(data.get("viewedItems"), list):
            for item in data["viewedItems"]:
                if not isinstance(item, dict):
                    continue
                dt = _parse_viewing_date_to_datetime(item.get("date"))
                if dt is None:
                    dt = _parse_viewing_date_to_datetime(item.get("dateStr"))
                if dt is not None:
                    dates.append(dt)
            return True, (max(dates) if dates else None)

    if isinstance(html_text, str) and html_text:
        decoded = _decode_netflix_escapes(html_text)
        # Apollo SSR cache on `/settings/viewed/<GUID>` embeds `lastWatchedTimeMs`
        for dm in re.finditer(r'"lastWatchedTimeMs"\s*:\s*(\d{10,13})', decoded):
            dt = _parse_viewing_date_to_datetime(int(dm.group(1)))
            if dt is not None:
                verified = True
                dates.append(dt)
        if dates:
            return True, max(dates)

        # Explicit empty edges inside Apollo SSR cache
        if re.search(r'"viewingHistoryPaginated(?:\([^\)]*\))?"\s*:\s*\{[^\{\}]{0,200}"edges"\s*:\s*\[\s*\]', decoded):
            return True, None

        vi_match = re.search(r'"viewedItems"\s*:\s*\[', decoded)
        if vi_match:
            verified = True
            window = decoded[vi_match.start():vi_match.start() + 30000]
            for dm in re.finditer(r'"date"\s*:\s*(\d{10,13})', window):
                dt = _parse_viewing_date_to_datetime(int(dm.group(1)))
                if dt is not None:
                    dates.append(dt)
            if not dates:
                for dm in re.finditer(r'"dateStr"\s*:\s*"([^"]{4,30})"', window):
                    dt = _parse_viewing_date_to_datetime(dm.group(1))
                    if dt is not None:
                        dates.append(dt)
            return True, (max(dates) if dates else None)

        for dm in re.finditer(r'class=["\'][^"\']*col\s+date[^"\']*["\'][^>]*>([^<]{4,40})<', html_text, re.IGNORECASE):
            dt = _parse_viewing_date_to_datetime(html_lib.unescape(dm.group(1)).strip())
            if dt is not None:
                verified = True
                dates.append(dt)

        # Chỉ xác nhận chưa xem khi trang thực sự có thông báo không có lịch sử xem (tránh hiểu nhầm khung SPA rỗng)
        low_html = html_text.lower()
        if not dates and any(
            marker in low_html
            for marker in (
                "no viewing activity", "haven't watched anything",
                "belum ada riwayat", "không có hoạt động xem", "chưa xem nội dung nào",
            )
        ):
            verified = True

    return verified, (max(dates) if dates else None)


def _fetch_profile_latest_watch(session, guid="", build_id=""):
    """Lấy ngày xem phim gần nhất của 1 hồ sơ qua Netflix GraphQL `ViewingHistoryPaginated`, `/settings/viewed/<guid>` và Shakti."""
    if session is None:
        return False, None

    # 1. Netflix 2026 GraphQL API (nhanh, trả về `lastWatchedTimeMs` chuẩn mili-giây)
    if guid:
        try:
            resp = session.post(
                _NETFLIX_GRAPHQL_URL,
                json={
                    "operationName": "ViewingHistoryPaginated",
                    "variables": {"profileGuid": guid, "first": 6},
                    "extensions": {
                        "persistedQuery": {
                            "id": _NETFLIX_VIEWING_HISTORY_QUERY_ID,
                            "version": 102,
                        }
                    },
                },
                headers={
                    "Content-Type": "application/json",
                    "Accept": "*/*",
                    "Origin": "https://www.netflix.com",
                    "Referer": f"https://www.netflix.com/settings/viewed/{guid}",
                    "x-netflix.context.operation-name": "ViewingHistoryPaginated",
                },
                allow_redirects=True,
                timeout=8,
            )
            if resp and resp.ok and "login" not in (resp.url or "").lower():
                try:
                    payload = resp.json()
                except Exception:
                    payload = None
                verified, latest_dt = _extract_latest_watch_from_viewing_payload(data=payload)
                if verified:
                    return True, latest_dt
        except Exception:
            pass

    # 2. Fallback: SSR HTML `/settings/viewed/<guid>` (nhúng sẵn `lastWatchedTimeMs` trong Apollo cache)
    target_url = f"https://www.netflix.com/settings/viewed/{guid}" if guid else "https://www.netflix.com/viewingactivity"
    try:
        resp = session.get(target_url, allow_redirects=True, timeout=8)
        if resp and resp.ok and "login" not in (resp.url or "").lower():
            verified, latest_dt = _extract_latest_watch_from_viewing_payload(html_text=resp.text)
            if verified:
                return True, latest_dt
    except Exception:
        pass

    # 3. Fallback: Legacy Shakti JSON
    if build_id:
        try:
            params = {"pg": "0", "pgSize": "5"}
            if guid:
                params["guid"] = guid
            resp = session.get(
                f"https://www.netflix.com/api/shakti/{build_id}/viewingactivity",
                params=params,
                allow_redirects=True,
                timeout=8,
            )
            if resp and resp.ok and "login" not in (resp.url or "").lower():
                try:
                    payload = resp.json()
                except Exception:
                    payload = None
                verified, latest_dt = _extract_latest_watch_from_viewing_payload(data=payload)
                if verified:
                    return True, latest_dt
        except Exception:
            pass

    return False, None


def _collect_viewing_activity_http(session, profile_entries, build_id=""):
    """Kiểm tra lịch sử xem của các hồ sơ để tìm ngày xem gần nhất của tài khoản & hồ sơ ít xem nhất."""
    activities = []
    if profile_entries:
        for entry in profile_entries[:6]:
            verified, latest_dt = _fetch_profile_latest_watch(session, guid=entry["guid"], build_id=build_id)
            activities.append({
                "guid": entry["guid"],
                "name": entry.get("name") or "",
                "is_kids": bool(entry.get("is_kids")),
                "verified": verified,
                "last_watched_dt": latest_dt,
            })
    else:
        verified, latest_dt = _fetch_profile_latest_watch(session, guid="", build_id=build_id)
        if verified:
            activities.append({
                "guid": "",
                "name": "",
                "is_kids": False,
                "verified": True,
                "last_watched_dt": latest_dt,
            })

    verified_activities = [a for a in activities if a["verified"]]
    watch_dates = [a["last_watched_dt"] for a in verified_activities if a["last_watched_dt"] is not None]

    account_last_dt = max(watch_dates) if watch_dates else None
    never_watched = bool(verified_activities) and not watch_dates

    # Chọn hồ sơ ít hoạt động nhất (ưu tiên hồ sơ không phải Kids, chưa xem hoặc xem xa nhất)
    pool = [a for a in activities if not a["is_kids"]] or activities
    target_entry = None
    if pool:
        def _profile_rank(item):
            if item["verified"] and item["last_watched_dt"] is None:
                return (0, datetime.min)
            if item["last_watched_dt"] is not None:
                return (1, item["last_watched_dt"])
            return (2, datetime.max)
        target_entry = min(pool, key=_profile_rank)

    result = {}
    if never_watched:
        result["never_watched"] = True
        result["last_watched"] = "Chưa xem"
        result["last_watched_iso"] = ""
    elif account_last_dt is not None:
        result["never_watched"] = False
        result["last_watched_ts"] = int(account_last_dt.timestamp())
        result["last_watched_iso"] = account_last_dt.strftime("%Y-%m-%d")
        result["last_watched"] = account_last_dt.strftime("%d/%m/%Y")

    if target_entry and (target_entry.get("guid") or target_entry.get("name")):
        tp_dt = target_entry["last_watched_dt"]
        tp_label = (
            "Chưa xem"
            if (target_entry["verified"] and tp_dt is None)
            else (tp_dt.strftime("%d/%m/%Y") if tp_dt is not None else "")
        )
        result["target_profile"] = {
            "guid": target_entry.get("guid") or "",
            "name": target_entry.get("name") or "",
            "last_watched": tp_label,
        }

    if activities:
        result["profile_activities"] = [
            {
                "guid": a["guid"],
                "name": a["name"],
                "last_watched": (
                    "Chưa xem"
                    if (a["verified"] and a["last_watched_dt"] is None)
                    else (a["last_watched_dt"].strftime("%d/%m/%Y") if a["last_watched_dt"] is not None else "")
                ),
            }
            for a in activities
        ]

    return result


def _collect_netflix_account_info(session, initial_html, status_code, initial_snapshot=None):
    """Trích xuất thông tin chi tiết bằng HTTP keep-alive (không dùng trình duyệt)."""
    if initial_snapshot is not None:
        html_str, raw_body, runtime_json, dom_hints, extra_jsons = initial_snapshot
    else:
        html_str, raw_body, runtime_json, dom_hints, extra_jsons = _parse_http_page_snapshot(initial_html)

    info = extract_netflix_account_info(
        html=html_str,
        body_text=raw_body,
        runtime_json=runtime_json,
        dom_hints=dom_hints,
        status_code=status_code,
        extra_jsons=extra_jsons,
    )

    all_jsons = ([runtime_json] if isinstance(runtime_json, dict) else []) + list(extra_jsons or [])
    build_id, auth_url = _extract_shakti_meta(all_jsons, html_str)
    profile_entries = _extract_profile_entries_from_sources(all_jsons, html_str)

    if not (session is not None and isinstance(html_str, str) and len(html_str) > 100):
        return info

    fetched_urls = set()

    def fetch_and_merge(url):
        nonlocal info, build_id, auth_url, profile_entries
        if url in fetched_urls:
            return
        fetched_urls.add(url)
        try:
            resp = session.get(url, allow_redirects=True, timeout=10)
            if resp and resp.ok and "login" not in (resp.url or "").lower():
                sub_html, sub_body, sub_rt, sub_dom, sub_extra = _parse_http_page_snapshot(resp.text)
                extra = extract_netflix_account_info(
                    html=sub_html,
                    body_text=sub_body,
                    runtime_json=sub_rt,
                    dom_hints=sub_dom,
                    status_code=status_code,
                    extra_jsons=sub_extra,
                )
                info = merge_account_info(info, extra)
                sub_jsons = ([sub_rt] if isinstance(sub_rt, dict) else []) + list(sub_extra or [])
                sub_build, sub_auth = _extract_shakti_meta(sub_jsons, sub_html)
                if sub_build and not build_id:
                    build_id = sub_build
                if sub_auth and not auth_url:
                    auth_url = sub_auth
                more_entries = _extract_profile_entries_from_sources(sub_jsons, sub_html)
                if more_entries:
                    existing_guids = {e["guid"]: e for e in profile_entries}
                    for entry in more_entries:
                        if entry["guid"] in existing_guids:
                            cur = existing_guids[entry["guid"]]
                            if entry["name"] and not cur["name"]:
                                cur["name"] = entry["name"]
                            if entry.get("is_kids"):
                                cur["is_kids"] = True
                            entry_lang = entry.get("language") or ""
                            cur_lang = cur.get("language") or ""
                            if entry_lang and (not cur_lang or (_is_vietnamese_language(entry_lang) and not _is_vietnamese_language(cur_lang))):
                                cur["language"] = entry_lang
                        else:
                            existing_guids[entry["guid"]] = entry
                            profile_entries.append(entry)
        except Exception:
            pass

    if not all(info.get(k) for k in ("plan", "payment", "next_billing", "member_since")):
        fetch_and_merge("https://www.netflix.com/account/membership")

    if len(info.get("profiles") or []) <= 1 or len(profile_entries) <= 1:
        fetch_and_merge("https://www.netflix.com/profiles/manage")
    if len(info.get("profiles") or []) <= 1 or len(profile_entries) <= 1:
        fetch_and_merge("https://www.netflix.com/account/profiles")

    if not info.get("email"):
        fetch_and_merge("https://www.netflix.com/account/security")

    # Lưu lại auth_url & build_id cho lượt đổi ngôn ngữ hồ sơ nếu cần
    _last_check_details.auth_url = auth_url
    _last_check_details.build_id = build_id

    if status_code == 'LIVE' and (profile_entries or build_id):
        # Kiểm tra trước xem đã có hồ sơ nào dùng Tiếng Việt chưa; nếu có thì bỏ qua bước check lịch sử xem và gửi thẳng tài khoản
        if profile_entries and not any(e.get("language") for e in profile_entries):
            fetch_and_merge("https://www.netflix.com/profiles/manage")

        vi_profile = None
        if profile_entries:
            try:
                vi_profile = _find_vietnamese_profile_http(session, profile_entries)
            except Exception:
                vi_profile = None

        if vi_profile:
            info["has_vietnamese_profile"] = True
            info["target_profile"] = {
                "guid": vi_profile.get("guid") or "",
                "name": vi_profile.get("name") or "",
                "last_watched": "",
                "language": vi_profile.get("language") or "vi",
                "already_vietnamese": True,
            }
        else:
            info["has_vietnamese_profile"] = False
            try:
                viewing_info = _collect_viewing_activity_http(session, profile_entries, build_id=build_id)
                info.update(viewing_info)
            except Exception:
                pass

    return info


def check_netflix_cookie_live(cookie_text):
    _last_check_details.info = None
    _last_check_details.auth_url = ""
    _last_check_details.build_id = ""
    cookies = convert_cookies_for_http(parse_cookie_blob(cookie_text))
    if not cookies:
        return 'DEAD', "Cookie rỗng hoặc sai định dạng."

    cookie_names_lower = {c["name"].lower() for c in cookies}
    has_netflix_id = "netflixid" in cookie_names_lower

    stage = 'startup'
    try:
        session = requests.Session()
        try:
            stage = 'setup'
            session.headers.update(_HTTP_CHECK_HEADERS)
            for c in cookies:
                session.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"])

            stage = 'page'
            response = session.get(
                "https://www.netflix.com/YourAccount",
                allow_redirects=True,
                timeout=15,
            )
            if response is None:
                return 'UNKNOWN', "Netflix không trả về trang kiểm tra thành công."

            location = urllib.parse.urlsplit(response.url or "")
            if location.hostname not in ('netflix.com', 'www.netflix.com'):
                return 'UNKNOWN', "Netflix không trả về trang kiểm tra thành công."
            path = location.path.lower().strip('/').split('/')

            # Nếu bị chuyển sang login nhưng có NetflixId, thử đổi NFToken qua API (hữu ích khi thiếu hoặc cũ SecureNetflixId)
            if ('login' in path or 'signin' in path) and has_netflix_id:
                login_url = get_netflix_login_url(cookie_text, _http_get=session.get)
                if login_url:
                    parsed_login = urllib.parse.urlsplit(login_url)
                    token = urllib.parse.parse_qs(parsed_login.query).get("nftoken", [""])[0]
                    if token:
                        response = session.get(
                            f"https://www.netflix.com/YourAccount?nftoken={urllib.parse.quote(token, safe='')}",
                            allow_redirects=True,
                            timeout=15,
                        )
                        if response is None:
                            return 'UNKNOWN', "Netflix không trả về trang kiểm tra thành công."
                        location = urllib.parse.urlsplit(response.url or "")
                        if location.hostname not in ('netflix.com', 'www.netflix.com'):
                            return 'UNKNOWN', "Netflix không trả về trang kiểm tra thành công."
                        path = location.path.lower().strip('/').split('/')

            if 'login' in path or 'signin' in path:
                return 'DEAD', "Cookie đã hết hiệu lực, Netflix yêu cầu đăng nhập lại."
            if not response.ok:
                return 'UNKNOWN', "Netflix không trả về trang kiểm tra thành công."

            stage = 'subscription'
            snapshot = _parse_http_page_snapshot(response.text)
            html_str, raw_body, runtime_json, dom_hints, extra_jsons = snapshot
            json_objs = ([runtime_json] if isinstance(runtime_json, dict) else []) + extra_jsons
            membership_status = str(_extract_first_scalar(json_objs, ("membershipStatus",)) or "").strip().upper()
            if not membership_status and html_str:
                ms_match = re.search(r'"membershipStatus"\s*:\s*"([A-Z_]+)"', _decode_netflix_escapes(html_str))
                if ms_match:
                    membership_status = ms_match.group(1).upper()
            if membership_status == "ANONYMOUS":
                return 'DEAD', "Cookie đã hết hiệu lực, Netflix yêu cầu đăng nhập lại."

            body = ' '.join(raw_body.lower().split())
            inactive_signals = (
                "account is on hold", "account is paused", "account suspended",
                "membership is paused", "membership has ended", "account is no longer active",
                "we can't process your payment", "payment is past due", "unpause now", "finish sign-up",
                "tài khoản đang bị tạm ngưng", "tài khoản của bạn bị tạm ngưng",
                "lỗi thanh toán", "không thể xử lý khoản thanh toán", "hoàn tất đăng ký",
                "tu cuenta está suspendida", "sua conta está suspensa",
                "votre compte est suspendu", "zahlung fehlgeschlagen",
                "не удалось обработать ваш платеж", "betaling niet verwerken",
                "无法处理您的付款", "無法處理您的付款", "お支払いを処理できません",
                "결제를 처리할 수 없습니다", "भुगतान को प्रोसेस नहीं", "לא הצלחנו לעבד את התשלום",
            )
            inactive_statuses = (
                "FORMER_MEMBER", "NEVER_MEMBER", "PAUSED", "ON_HOLD",
                "CANCELLED", "CANCELED", "SUSPENDED",
            )
            is_inactive = (
                any(signal in body for signal in inactive_signals)
                or membership_status in inactive_statuses
                or _extract_first_bool(json_objs, ("isOnHold", "isPaymentHold", "isFormerMember")) is True
            )
            if is_inactive:
                try:
                    _last_check_details.info = _collect_netflix_account_info(
                        session, html_str, 'EXPIRED', initial_snapshot=snapshot
                    )
                except Exception:
                    _last_check_details.info = None
                return 'EXPIRED', "Netflix báo gói đã hết hạn, tạm ngưng hoặc có lỗi thanh toán."

            if 'youraccount' in path or 'account' in path:
                active_signals = (
                    "next payment", "next billing date", "undo cancel request",
                    "ngày thanh toán tiếp theo", "khoản thanh toán tiếp theo", "hủy yêu cầu hủy",
                )
                is_active = (
                    any(signal in body for signal in active_signals)
                    or bool(dom_hints.get("has_plan_link"))
                    or membership_status == "CURRENT_MEMBER"
                    or _extract_first_bool(json_objs, ("isCurrentMember",)) is True
                )
                if is_active:
                    try:
                        _last_check_details.info = _collect_netflix_account_info(
                            session, html_str, 'LIVE', initial_snapshot=snapshot
                        )
                    except Exception:
                        _last_check_details.info = None
                    return 'LIVE', "Cookie hoạt động và gói cước còn hiệu lực."
            return 'UNKNOWN', "Chưa xác minh được trạng thái gói trên Netflix."
        finally:
            try:
                session.close()
            except Exception as error:
                report_check_error('cleanup', error)
    except Exception as error:
        return report_check_error(stage, error)


def login_netflix_tv(cookie_text, tv_code):
    raw_cookies = parse_cookie_blob(cookie_text)
    cookies = convert_cookies_for_playwright(raw_cookies)

    if not cookies:
        return False, "Cookie rỗng hoặc sai định dạng"

    browser = None
    context = None
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, slow_mo=200)
            context = browser.new_context(viewport={"width": 1400, "height": 900})
            context.add_cookies(cookies)
            page = context.new_page()

            page.goto("https://www.netflix.com/tv8", wait_until="domcontentloaded", timeout=60000)
            time.sleep(4)
            current_url = (page.url or "").lower()

            if "/login" in current_url or "/signin" in current_url:
                browser.close()
                return False, "Cookie đã chết, bị chuyển hướng về trang đăng nhập."

            try:
                page.wait_for_selector('input', timeout=10000)
                inputs = page.locator('input:not([type="hidden"])').all()

                if len(inputs) >= 8:
                    for i, char in enumerate(tv_code):
                        if i < len(inputs):
                            inputs[i].fill(char)
                elif len(inputs) > 0:
                    inputs[0].fill(tv_code)
                else:
                    page.keyboard.type(tv_code, delay=150)

                page.locator('button[data-uia="tv-code-submit-button"], button[type="submit"], button.btn-submit').first.click()
                time.sleep(6)

                final_url = (page.url or "").lower()

                if "tv/out/success" in final_url:
                    browser.close()
                    return True, "Đăng nhập TV thành công!"

                error_loc = page.locator('.ui-message-error, [data-uia="error-message-container"]')
                err_text = "Mã không hợp lệ hoặc đã hết thời gian."
                if error_loc.is_visible():
                    err_text = error_loc.first.inner_text()

                browser.close()
                return False, f"Thất bại: {err_text}"

            except Exception as ex:
                browser.close()
                return False, f"Lỗi thao tác điền mã TV: {str(ex)}"
    except Exception as e:
        try:
            if context:
                context.close()
            if browser:
                browser.close()
        except Exception:
            pass
        return False, f"Lỗi Playwright: {str(e)}"


def auto_recheck_assigned_accounts():
    with app.app_context():
        now = datetime.now()
        due_accounts = AccountVault.query.filter(
            AccountVault.is_allocated,
            AccountVault.next_recheck_at.isnot(None),
            AccountVault.next_recheck_at <= now
        ).all()

        if not due_accounts:
            return

        for acc in due_accounts:
            acc.release_allocation()

        db.session.commit()
        app.logger.info("Reset %d expired account assignments", len(due_accounts))


# --- AUTH ROUTES ---
@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        if current_user.role == 'tv':
            return redirect(url_for('tv_dashboard'))
        return redirect(url_for('index'))

    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        user = User.query.filter_by(username=username).first()

        if not user or not user.active or not user.check_password(password):
            flash('Sai tài khoản hoặc mật khẩu.', 'error')
            return render_template('login.html')

        login_user(user)
        log_activity('Đăng nhập', f"Tài khoản {user.username} đăng nhập hệ thống")
        flash(f'Đăng nhập thành công. Xin chào {user.full_name or user.username}!', 'success')

        if user.role == 'tv':
            return redirect(url_for('tv_dashboard'))
        return redirect(url_for('index'))

    return render_template('login.html')


@app.route('/logout')
@login_required
def logout():
    logout_user()
    flash('Bạn đã đăng xuất.', 'success')
    return redirect(url_for('login'))


@app.route('/create_user', methods=['POST'])
@login_required
@admin_required
def create_user():
    username = (request.form.get('username') or '').strip()
    password = request.form.get('password') or ''
    full_name = (request.form.get('full_name') or '').strip()
    role = (request.form.get('role') or 'ctv').strip().lower()

    if role not in ['admin', 'ctv', 'tv']:
        flash('Role không hợp lệ.', 'error')
        return redirect(url_for('index'))

    if not username or not password:
        flash('Vui lòng nhập username và password.', 'error')
        return redirect(url_for('index'))

    if User.query.filter_by(username=username).first():
        flash('Username đã tồn tại.', 'error')
        return redirect(url_for('index'))

    user = User(username=username, full_name=full_name, role=role, active=True)
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    log_activity('Tạo tài khoản', f"Tạo user {username} với quyền {role}")
    flash(f'Đã tạo tài khoản {role.upper()} cho {username}.', 'success')
    return redirect(url_for('index') + '#view-users')


# --- TV ONLY ROUTES ---
@app.route('/tv')
@login_required
def tv_dashboard():
    if current_user.role != 'tv':
        return redirect(url_for('index'))
    return render_template('tv_only.html')


# --- APP ROUTES ---
@app.route('/')
@login_required
def index():
    if current_user.role == 'tv':
        return redirect(url_for('tv_dashboard'))

    # Tự động reset các account đến hạn khi load trang
    auto_recheck_assigned_accounts()

    standards_active = get_visible_standard_query().order_by(StandardSub.expiry_date.asc()).all()
    premium_slots = get_visible_premium_slot_query(active_only=True).order_by(PremiumSlot.id).all()
    premiums = get_visible_premiums(premium_slots)

    todos = []
    for s in standards_active:
        if s.days_left <= 5:
            todos.append({
                'type': 'standard',
                'id': s.id,
                'name': s.customer_name,
                'sub_text': f"Khách lẻ • {s.source}",
                'days': s.days_left,
                'expiry': s.expiry_date,
                'status': s.payment_status,
                'contact_link': s.contact_link,
                'source': s.source,
                'created_by_name': s.created_by_name or ''
            })

    premium_acc_map = {acc['id']: acc['email'] for acc in premiums}
    for slot in premium_slots:
        if slot.days_left <= 5:
            todos.append({
                'type': 'premium',
                'id': slot.id,
                'name': slot.customer_name,
                'sub_text': f"Profile: {slot.profile_name} (Acc: {premium_acc_map.get(slot.account_id, '')})",
                'days': slot.days_left,
                'expiry': slot.expiry_date,
                'status': slot.payment_status,
                'contact_link': slot.contact_link,
                'source': slot.source,
                'created_by_name': slot.created_by_name or ''
            })

    todos.sort(key=lambda x: x['days'])

    master_list = []
    if current_user.role == 'admin':
        all_standards = StandardSub.query.order_by(StandardSub.expiry_date.desc()).all()
        all_slots = PremiumSlot.query.order_by(PremiumSlot.expiry_date.desc()).all()

        for s in all_standards:
            master_list.append({
                'name': s.customer_name,
                'package': 'Gói Phổ Thông',
                'expiry': s.expiry_date,
                'days_left': s.days_left,
                'is_active': s.active,
                'payment': s.payment_status
            })

        for slot in all_slots:
            master_list.append({
                'name': slot.customer_name,
                'package': 'Gói Cao Cấp',
                'expiry': slot.expiry_date,
                'days_left': slot.days_left,
                'is_active': slot.active,
                'payment': slot.payment_status
            })

    vault_accounts = AccountVault.query.order_by(AccountVault.id.desc()).all() if current_user.role == 'admin' else []
    
    vault_stats = {
        'assigned': 0, 'unassigned': 0,
        'premium': 0, 'premium_alive': 0, 'premium_death': 0,
        'standard': 0, 'standard_alive': 0, 'standard_death': 0,
        'standard_ads': 0, 'standard_ads_alive': 0, 'standard_ads_death': 0,
        'live': 0, 'death': 0,
    }
    for acc in vault_accounts:
        is_death = acc.is_unusable
        if is_death:
            vault_stats['death'] += 1
        else:
            vault_stats['assigned' if acc.is_allocated else 'unassigned'] += 1
        if acc.last_subscription_result == 'LIVE':
            vault_stats['live'] += 1
        plan = (acc.plan or '').strip().lower()
        plan_key = None
        if 'premium' in plan:
            plan_key = 'premium'
        elif 'standard' in plan:
            if 'ads' in plan and 'no ads' not in plan and 'without ads' not in plan:
                plan_key = 'standard_ads'
            else:
                plan_key = 'standard'
        if plan_key:
            vault_stats[plan_key] += 1
            vault_stats[f'{plan_key}_death' if is_death else f'{plan_key}_alive'] += 1

    my_fetched_accounts = AccountVault.query.filter_by(assigned_to_user_id=current_user.id).order_by(AccountVault.assigned_at.desc()).all() if current_user.role != 'admin' else []
    users = User.query.order_by(User.created_at.desc()).all() if current_user.role == 'admin' else []
    activity_logs = ActivityLog.query.order_by(ActivityLog.created_at.desc()).limit(200).all() if current_user.role == 'admin' else []

    return render_template(
        'index.html',
        standards=standards_active,
        premiums=premiums,
        todos=todos,
        master_list=master_list,
        vault_accounts=vault_accounts,
        vault_stats=vault_stats,
        my_fetched_accounts=my_fetched_accounts,
        users=users,
        activity_logs=activity_logs,
        today=date.today()
    )


@app.route('/stop_service/<type>/<int:item_id>')
@login_required
@not_tv_required
def stop_service(type, item_id):
    item = StandardSub.query.get(item_id) if type == 'standard' else PremiumSlot.query.get(item_id)
    denied = ensure_item_access(item)
    if denied:
        return denied
    item.active = False
    db.session.commit()
    log_activity('Ngừng dịch vụ', f"{'Gói phổ thông' if type == 'standard' else 'Slot premium'}: {item.customer_name}")
    flash(f'Đã chuyển "{item.customer_name}" sang danh sách lưu trữ.', 'warning')
    return redirect(url_for('index'))


@app.route('/reset_vault/<int:item_id>', methods=['POST'])
@login_required
@admin_required
def reset_vault(item_id):
    acc = AccountVault.query.get(item_id)
    if not acc:
        return jsonify({'success': False, 'message': 'Không tìm thấy tài khoản.'}), 404

    acc.status = "Chưa Check"
    acc.subscription_check = None
    acc.last_checked_at = None
    acc.assigned_to = ""
    acc.assigned_to_user_id = None
    acc.assigned_at = None
    acc.next_recheck_at = None
    acc.last_watched_at = None
    acc.account_info = None

    db.session.commit()
    return jsonify({'success': True, 'message': f'Đã reset tài khoản {acc.email} về trạng thái chưa check.'})


@app.route('/update_status/<type>/<int:item_id>', methods=['POST'])
@login_required
@not_tv_required
def update_status(type, item_id):
    if request.is_json:
        data = request.get_json() or {}
        new_status = data.get('payment_status')
    else:
        new_status = request.form.get('payment_status')

    item = StandardSub.query.get(item_id) if type == 'standard' else PremiumSlot.query.get(item_id)
    denied = ensure_item_access(item)
    if denied:
        return denied

    item.payment_status = new_status
    db.session.commit()
    log_activity('Cập nhật trạng thái thu tiền', f"{item.customer_name}: {new_status}")

    if request.is_json:
        return jsonify({'success': True})
    return redirect(url_for('index'))


@app.route('/quick_renew/<type>/<int:item_id>', methods=['POST'])
@login_required
@not_tv_required
def quick_renew(type, item_id):
    item = StandardSub.query.get(item_id) if type == 'standard' else PremiumSlot.query.get(item_id)
    denied = ensure_item_access(item)
    if denied:
        return denied
    try:
        months = int(request.form.get('duration', 1))
    except Exception:
        months = 1

    if item.expiry_date >= date.today():
        item.expiry_date = item.expiry_date + timedelta(days=months * 30)
    else:
        item.expiry_date = date.today() + timedelta(days=months * 30)

    item.payment_status = 'Chưa thu'
    item.active = True
    db.session.commit()
    log_activity('Gia hạn nhanh', f"{item.customer_name}: +{months} tháng")

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.headers.get('Fetch-Mode') == 'true':
        return jsonify({'success': True, 'msg': f'Đã gia hạn {months} tháng cho {item.customer_name}'})

    flash(f'Đã gia hạn {months} tháng!', 'success')
    return redirect(url_for('index'))


@app.route('/edit_premium_slot/<int:item_id>', methods=['POST'])
@login_required
@not_tv_required
def edit_premium_slot(item_id):
    slot = PremiumSlot.query.get(item_id)
    denied = ensure_item_access(slot)
    if denied:
        return denied
    slot.customer_name = request.form['customer_name']
    slot.profile_name = request.form['profile_name']
    slot.source = request.form['source']
    slot.contact_link = request.form.get('contact_link', '')
    slot.expiry_date = datetime.strptime(request.form['expiry_date'], '%Y-%m-%d').date()
    db.session.commit()
    return redirect(url_for('index'))


@app.route('/edit_premium_acc/<int:item_id>', methods=['POST'])
@login_required
@admin_required
def edit_premium_acc(item_id):
    acc = PremiumAccount.query.get(item_id)
    if acc:
        new_email = request.form.get('email')
        existing = PremiumAccount.query.filter_by(email=new_email).first()
        if existing and existing.id != item_id:
            flash('Email này đã tồn tại trong hệ thống!', 'error')
        else:
            acc.email = new_email
            db.session.commit()
    return redirect(url_for('index'))


@app.route('/premium_acc/note/<int:item_id>', methods=['POST'])
@login_required
@admin_required
def update_premium_note(item_id):
    """Lưu ghi chú cho tài khoản Netflix (AJAX)."""
    acc = PremiumAccount.query.get_or_404(item_id)
    data = request.get_json()
    acc.notes = (data.get('notes') or '').strip()
    db.session.commit()
    return jsonify({'success': True})

@app.route('/add_standard', methods=['POST'])
@login_required
@not_tv_required
def add_standard():
    item = StandardSub(
        customer_name=request.form['name'],
        source=request.form['source'],
        contact_link=request.form.get('contact_link', ''),
        expiry_date=datetime.strptime(request.form['expiry_date'], '%Y-%m-%d').date(),
        created_by_user_id=current_user.id,
        created_by_name=current_user.full_name or current_user.username
    )
    db.session.add(item)
    db.session.commit()
    log_activity('Thêm gói phổ thông', f"Khách: {item.customer_name} - Nguồn: {item.source}")
    return redirect(url_for('index'))


@app.route('/delete_standard/<int:item_id>')
@login_required
@admin_required
def delete_standard(item_id):
    db.session.delete(StandardSub.query.get(item_id))
    db.session.commit()
    return redirect(url_for('index'))


@app.route('/add_premium_account', methods=['POST'])
@login_required
@admin_required
def add_premium_account():
    if not PremiumAccount.query.filter_by(email=request.form['email']).first():
        db.session.add(PremiumAccount(email=request.form['email']))
        db.session.commit()
    return redirect(url_for('index'))


@app.route('/add_premium_slot/<int:acc_id>', methods=['POST'])
@login_required
@not_tv_required
def add_premium_slot(acc_id):
    acc = PremiumAccount.query.get_or_404(acc_id)
    active_slots = sum(1 for slot in acc.slots if slot.active)
    if active_slots >= 5:
        flash('Tài khoản này đã đủ 5 slot active.', 'error')
        return redirect(url_for('index') + '#view-premium')
    slot = PremiumSlot(
        account_id=acc_id,
        customer_name=request.form['customer_name'],
        profile_name=request.form['profile_name'],
        source=request.form['source'],
        contact_link=request.form.get('contact_link', ''),
        expiry_date=datetime.strptime(request.form['expiry_date'], '%Y-%m-%d').date(),
        created_by_user_id=current_user.id,
        created_by_name=current_user.full_name or current_user.username
    )
    db.session.add(slot)
    db.session.commit()
    log_activity('Thêm slot premium', f"Khách: {slot.customer_name} - Profile: {slot.profile_name} - Acc: {acc.email}")
    return redirect(url_for('index') + '#view-premium')


@app.route('/delete_slot/<int:item_id>')
@login_required
@admin_required
def delete_slot(item_id):
    db.session.delete(PremiumSlot.query.get(item_id))
    db.session.commit()
    return redirect(url_for('index'))


@app.route('/delete_premium_acc/<int:item_id>')
@login_required
@admin_required
def delete_premium_acc(item_id):
    db.session.delete(PremiumAccount.query.get(item_id))
    db.session.commit()
    return redirect(url_for('index'))


def normalize_plan(plan_raw):
    if not plan_raw:
        return "Unknown Plan"

    p = str(plan_raw).strip().lower()

    if "premium" in p or p in ["pre", "premium no ads"] or "ultra hd" in p or "uhd" in p:
        return "Premium"
    if "standard" in p:
        if "ads" in p and "no ads" not in p and "without ads" not in p:
            return "Standard with Ads"
        return "Standard"
    if "basic" in p:
        return "Basic"
    if "mobile" in p:
        return "Mobile"

    return (str(plan_raw).strip() or "Unknown Plan")[:50]


_COOKIE_ATTR_NAMES = frozenset({
    "path", "domain", "expires", "max-age", "samesite",
    "httponly", "secure", "priority", "partitioned",
})
_EMAIL_RE = re.compile(r'^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$')
_COMBO_RE = re.compile(r'^([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})\s*:\s*(.+)$')
_EMAIL_PASS_PREFIX_RE = re.compile(
    r'^(?:combo|account|acc|login|user(?:name)?|email|mail|tài\s*khoản|tk|email\s*[/&]\s*pass(?:word)?)\s*[:=]\s*(.+)$',
    re.IGNORECASE,
)
_EMAIL_LABEL_RE = re.compile(
    r'^(?:email|mail|account|acc|login|user(?:name)?|tài\s*khoản|tk)\s*[:=]\s*(.+)$',
    re.IGNORECASE,
)
_PASS_LABEL_RE = re.compile(
    r'^(?:pass(?:word)?|pw|pwd|mật\s*khẩu|mk)\s*[:=]\s*(.+)$',
    re.IGNORECASE,
)
_PLAN_LABEL_RE = re.compile(
    r'^(?:plan|subscription|sub|tier|package|gói(?:\s*cước)?)\s*[:=]\s*(.+)$',
    re.IGNORECASE,
)
_COOKIE_LABEL_RE = re.compile(r'^cookies?\s*[:=]\s*(.+)$', re.IGNORECASE)
_NETFLIX_COOKIE_KEY_RE = re.compile(r'(?:^|[;\s:=])(?:Secure)?NetflixId\s*=', re.IGNORECASE)
_URL_RE = re.compile(r'https?://', re.IGNORECASE)
_IGNORED_SEG_RE = re.compile(
    r'^(?:link\s*[:=]|config\s*by\b|checker\s*by\b|by\s*[:=]|channel\s*[:=]|telegram\s*[:=]|t\.me/|@)',
    re.IGNORECASE,
)
_OTHER_LABEL_RE = re.compile(
    r'^(?:2fa|otp|totp|cookies?|phone|tel|country|region|exp(?:iry|ires)?|renew(?:al)?|billing|member\s*since|screens?|profiles?|extra\s*members?|payment|card|status|verified)\s*[:=]',
    re.IGNORECASE,
)
_PHONE_SEG_RE = re.compile(r'^\+?\d[\d\s\-().]{5,}')
_DATE_SEG_RE = re.compile(r'^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}$')
_COUNTRY_SEG_RE = re.compile(r'^[A-Z]{2}$')
_PLAN_KEYWORD_RE = re.compile(
    r'\b(premium|standard|basic|mobile|ultra\s*hd|uhd|extra\s*member|pre)\b',
    re.IGNORECASE,
)
_EXACT_PLAN_WORD_RE = re.compile(
    r'^(?:premium|standard|basic|mobile|ultra\s*hd|uhd|unknown\s*plan)(?:\s+with\s+ads|\s+no\s+ads|\s+hd|\s+4k)?$',
    re.IGNORECASE,
)


def decode_txt_upload(raw_bytes):
    if not raw_bytes:
        return ""
    if raw_bytes.startswith((b'\xff\xfe', b'\xfe\xff')):
        try:
            return raw_bytes.decode('utf-16')
        except UnicodeDecodeError:
            pass
    for encoding in ('utf-8-sig', 'utf-8', 'cp1252'):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode('latin-1', errors='replace')


def clean_netflix_cookies(raw_segments):
    """Chuẩn hóa và loại bỏ các cookie trùng tên, trả về dạng `Name=Value; ...;`."""
    ordered_pairs = []
    seen_keys = set()

    def add_pair(name, value):
        name = (name or '').strip()
        value = (value or '').strip()
        if not name or not value:
            return
        if name.lower() in _COOKIE_ATTR_NAMES:
            return
        if re.search(r'\s', name):
            return
        key_lower = name.lower()
        if key_lower not in seen_keys:
            seen_keys.add(key_lower)
            ordered_pairs.append((name, value))

    for raw in raw_segments:
        if not raw:
            continue
        text = str(raw).strip()
        label_match = _COOKIE_LABEL_RE.match(text)
        if label_match:
            text = label_match.group(1).strip()

        if text.startswith(('[', '{')):
            try:
                parsed_json = json.loads(text)
                cookie_list = None
                if isinstance(parsed_json, dict) and isinstance(parsed_json.get("cookies"), list):
                    cookie_list = parsed_json["cookies"]
                elif isinstance(parsed_json, list):
                    cookie_list = parsed_json
                if cookie_list is not None:
                    for item in cookie_list:
                        if isinstance(item, dict):
                            add_pair(item.get("name"), item.get("value"))
                    continue
            except Exception:
                pass

        for part in text.split(';'):
            part = part.strip()
            if '=' not in part:
                continue
            name, value = part.split('=', 1)
            add_pair(name, value)

    if not ordered_pairs:
        return ""
    return "; ".join(f"{name}={value}" for name, value in ordered_pairs) + ";"


def _is_cookie_segment(seg):
    if _URL_RE.search(seg):
        return False
    if _NETFLIX_COOKIE_KEY_RE.search(seg):
        return True
    label_match = _COOKIE_LABEL_RE.match(seg)
    if label_match:
        val = label_match.group(1).strip()
        if '=' in val or val.startswith(('[', '{')):
            return True
    if seg.startswith(('[', '{')):
        try:
            data = json.loads(seg)
            items = data.get("cookies") if isinstance(data, dict) else data
            if isinstance(items, list) and any(
                isinstance(c, dict) and c.get("name") and c.get("value") for c in items
            ):
                return True
        except Exception:
            pass
    return False


def _segment_looks_like_plan(seg):
    if _PLAN_LABEL_RE.match(seg):
        return True
    if len(seg) > 60:
        return False
    if _OTHER_LABEL_RE.match(seg) or _PHONE_SEG_RE.match(seg) or _DATE_SEG_RE.match(seg) or _COUNTRY_SEG_RE.match(seg):
        return False
    return bool(_PLAN_KEYWORD_RE.search(seg))


def parse_vault_txt_line(line):
    """Tự động nhận biết email, mật khẩu, plan và cookies từ 1 dòng trong file TXT."""
    raw_line = (line or '').strip().lstrip('\ufeff')
    if not raw_line:
        return None

    if '|' in raw_line:
        segments = [s.strip() for s in raw_line.split('|')]
    elif '\t' in raw_line:
        segments = [s.strip() for s in raw_line.split('\t')]
    else:
        segments = [raw_line]

    segments = [s for s in segments if s]
    if not segments:
        return None

    used = set()
    ignored = set()

    # 1. Thu thập và chuẩn hóa Cookies trước (tránh nhầm với các trường khác)
    cookie_segments = []
    for idx, seg in enumerate(segments):
        if _is_cookie_segment(seg):
            cookie_segments.append(seg)
            used.add(idx)
    cookies = clean_netflix_cookies(cookie_segments)

    # 2. Đánh dấu các đoạn link / watermark không dùng để đoán mật khẩu hoặc plan
    for idx, seg in enumerate(segments):
        if idx in used:
            continue
        if _URL_RE.search(seg) or _IGNORED_SEG_RE.match(seg):
            ignored.add(idx)

    # 3. Nhận diện Email và Password
    email = ""
    password = ""
    email_idx = None

    # 3a. Ưu tiên định dạng combo email:password trong cùng 1 đoạn
    for idx, seg in enumerate(segments):
        if idx in used or idx in ignored:
            continue
        candidate = seg
        prefix_match = _EMAIL_PASS_PREFIX_RE.match(candidate)
        if prefix_match:
            candidate = prefix_match.group(1).strip()
        combo_match = _COMBO_RE.match(candidate)
        if combo_match:
            email = combo_match.group(1).strip()
            password = combo_match.group(2).strip()
            email_idx = idx
            used.add(idx)
            break

    # 3b. Nếu không có combo, tìm email và mật khẩu ở các đoạn tách biệt
    if not email:
        for idx, seg in enumerate(segments):
            if idx in used or idx in ignored:
                continue
            label_match = _EMAIL_LABEL_RE.match(seg)
            candidate = label_match.group(1).strip() if label_match else seg
            if _EMAIL_RE.match(candidate):
                email = candidate
                email_idx = idx
                used.add(idx)
                break

    if email and not password:
        # Tìm đoạn có nhãn mật khẩu rõ ràng trước
        for idx, seg in enumerate(segments):
            if idx in used or idx in ignored:
                continue
            pass_match = _PASS_LABEL_RE.match(seg)
            if pass_match:
                password = pass_match.group(1).strip()
                used.add(idx)
                break

    if email and not password and email_idx is not None:
        next_idx = email_idx + 1
        if next_idx < len(segments) and next_idx not in used and next_idx not in ignored:
            cand = segments[next_idx]
            is_labeled_other = bool(_PLAN_LABEL_RE.match(cand) or _OTHER_LABEL_RE.match(cand))
            has_other_plan = any(
                i not in used and i not in ignored and i != next_idx and _segment_looks_like_plan(segments[i])
                for i in range(len(segments))
            )
            is_sole_plan_word = bool(_EXACT_PLAN_WORD_RE.match(cand)) and not has_other_plan
            if not is_labeled_other and not is_sole_plan_word:
                password = cand
                used.add(next_idx)

    if not email or not password:
        return None
    if len(email) > 100 or len(password) > 100:
        return None

    # 4. Nhận diện Plan
    plan = "Unknown Plan"
    for idx, seg in enumerate(segments):
        if idx in used or idx in ignored:
            continue
        plan_match = _PLAN_LABEL_RE.match(seg)
        if plan_match:
            plan = normalize_plan(plan_match.group(1))
            used.add(idx)
            break
    else:
        for idx, seg in enumerate(segments):
            if idx in used or idx in ignored:
                continue
            if _segment_looks_like_plan(seg):
                plan = normalize_plan(seg)
                used.add(idx)
                break

    return {
        "email": email,
        "password": password,
        "plan": plan[:50],
        "cookies": cookies,
    }


def parse_vault_txt_content(text):
    """Phân tích toàn bộ nội dung file TXT, đối chiếu trùng lặp trong file và trong kho DB."""
    existing_emails = {
        (row[0] or '').strip().lower()
        for row in db.session.query(AccountVault.email).filter(AccountVault.email.isnot(None)).all()
    }
    seen_in_file = set()
    items = []
    to_insert = []
    summary = {
        "total_lines": 0,
        "new_count": 0,
        "duplicate_db_count": 0,
        "duplicate_file_count": 0,
        "invalid_count": 0,
    }

    for line_no, raw_line in enumerate((text or '').splitlines(), start=1):
        stripped = raw_line.strip().lstrip('\ufeff')
        if not stripped:
            continue
        summary["total_lines"] += 1
        parsed = parse_vault_txt_line(stripped)
        if not parsed:
            summary["invalid_count"] += 1
            items.append({
                "line_number": line_no,
                "email": "",
                "password": "",
                "plan": "",
                "cookies": "",
                "status": "invalid",
                "raw_preview": stripped[:120],
            })
            continue

        email_key = parsed["email"].lower()
        if email_key in existing_emails:
            status = "duplicate_db"
            summary["duplicate_db_count"] += 1
        elif email_key in seen_in_file:
            status = "duplicate_file"
            summary["duplicate_file_count"] += 1
        else:
            status = "new"
            seen_in_file.add(email_key)
            summary["new_count"] += 1
            to_insert.append(parsed)

        items.append({
            "line_number": line_no,
            "email": parsed["email"],
            "password": parsed["password"],
            "plan": parsed["plan"],
            "cookies": parsed["cookies"],
            "status": status,
            "raw_preview": "",
        })

    return {"items": items, "to_insert": to_insert, "summary": summary}


@app.route('/import_excel', methods=['POST'])
@login_required
@admin_required
def import_excel():
    if 'excel_file' not in request.files:
        flash('Không tìm thấy file!', 'error')
        return redirect(url_for('index') + '#view-vault')

    file = request.files['excel_file']
    if file.filename == '':
        flash('Bạn chưa chọn file Excel nào.', 'error')
        return redirect(url_for('index') + '#view-vault')

    if file and (file.filename.endswith('.xlsx') or file.filename.endswith('.xls')):
        try:
            wb = openpyxl.load_workbook(file)
            sheet = wb.active
            count = 0
            for row in sheet.iter_rows(min_row=2, values_only=True):
                if row[0] and row[1]:
                    email = str(row[0]).strip()
                    password = str(row[1]).strip()
                    plan = normalize_plan(row[2]) if len(row) > 2 else "Unknown Plan"
                    cookies = str(row[3]).strip() if len(row) > 3 and row[3] else ''
                    if not AccountVault.query.filter_by(email=email).first():
                        new_acc = AccountVault(
                            email=email,
                            password=password,
                            plan=plan,
                            cookies=cookies,
                            status='Chưa Check'
                        )
                        db.session.add(new_acc)
                        count += 1
            db.session.commit()
            flash(f'Đã import thành công {count} tài khoản mới vào kho!', 'success')
        except Exception as e:
            flash(f'Lỗi khi đọc file Excel: {str(e)}', 'error')
    else:
        flash('Vui lòng chỉ upload file đuôi .xlsx hoặc .xls', 'error')

    return redirect(url_for('index') + '#view-vault')


@app.route('/import_txt/preview', methods=['POST'])
@login_required
@admin_required
def preview_import_txt():
    text = None
    if 'txt_file' in request.files and request.files['txt_file'].filename:
        file = request.files['txt_file']
        if not file.filename.lower().endswith('.txt'):
            return jsonify({'success': False, 'message': 'Vui lòng chỉ chọn file đuôi .txt.'}), 400
        text = decode_txt_upload(file.read())
    elif request.is_json:
        data = request.get_json(silent=True) or {}
        if isinstance(data.get('raw_text'), str):
            text = data['raw_text']
    elif 'raw_text' in request.form:
        text = request.form.get('raw_text', '')

    if text is None or not text.strip():
        return jsonify({'success': False, 'message': 'File TXT rỗng hoặc bạn chưa chọn file.'}), 400

    result = parse_vault_txt_content(text)
    preview_limit = 200
    items = result["items"]
    return jsonify({
        'success': True,
        'summary': result["summary"],
        'items': items[:preview_limit],
        'truncated': len(items) > preview_limit,
    })


@app.route('/import_txt', methods=['POST'])
@login_required
@admin_required
def import_txt():
    if 'txt_file' not in request.files:
        flash('Không tìm thấy file TXT!', 'error')
        return redirect(url_for('index') + '#view-vault')

    file = request.files['txt_file']
    if not file or file.filename == '':
        flash('Bạn chưa chọn file TXT nào.', 'error')
        return redirect(url_for('index') + '#view-vault')

    if not file.filename.lower().endswith('.txt'):
        flash('Vui lòng chỉ upload file đuôi .txt', 'error')
        return redirect(url_for('index') + '#view-vault')

    try:
        text = decode_txt_upload(file.read())
        parsed_result = parse_vault_txt_content(text)
        to_insert = parsed_result["to_insert"]
        summary = parsed_result["summary"]

        for acc_data in to_insert:
            db.session.add(AccountVault(
                email=acc_data["email"],
                password=acc_data["password"],
                plan=acc_data["plan"],
                cookies=acc_data["cookies"],
                status='Chưa Check',
            ))

        db.session.commit()
        count = len(to_insert)
        dup_total = summary["duplicate_db_count"] + summary["duplicate_file_count"]
        invalid_count = summary["invalid_count"]

        log_activity(
            'Import TXT kho',
            f"Import {count} tài khoản mới (bỏ qua {dup_total} trùng lặp, {invalid_count} dòng không hợp lệ)"
        )

        details = []
        if dup_total:
            details.append(f"{dup_total} trùng lặp")
        if invalid_count:
            details.append(f"{invalid_count} dòng không nhận diện được")
        suffix = f" (Bỏ qua: {', '.join(details)})" if details else ""

        if count > 0:
            flash(f'Đã import thành công {count} tài khoản mới từ file TXT vào kho!{suffix}', 'success')
        else:
            flash(f'Không có tài khoản mới nào được thêm từ file TXT.{suffix}', 'warning')
    except IntegrityError:
        db.session.rollback()
        flash('Có tài khoản bị trùng email trong quá trình lưu. Vui lòng thử lại.', 'error')
    except Exception as e:
        db.session.rollback()
        flash(f'Lỗi khi đọc file TXT: {str(e)}', 'error')

    return redirect(url_for('index') + '#view-vault')


@app.route('/delete_vault/<int:item_id>')
@login_required
@admin_required
def delete_vault(item_id):
    acc = AccountVault.query.get(item_id)
    if acc:
        db.session.delete(acc)
        db.session.commit()
    return redirect(url_for('index') + '#view-vault')


FETCH_VIEWING_SCAN_LIMIT = 5


def _switch_profile_language_playwright(cookie_text, profile_guid="", profile_name=""):
    """Fallback dùng Playwright để đổi ngôn ngữ hồ sơ sang Tiếng Việt khi HTTP không xác nhận được."""
    cookies = convert_cookies_for_playwright(parse_cookie_blob(cookie_text))
    if not cookies:
        return False, "Cookie rỗng hoặc sai định dạng."
    browser = None
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            context = browser.new_context(
                viewport={"width": 1280, "height": 800},
                locale="en-US",
                extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
            )
            context.add_cookies(cookies)
            page = context.new_page()

            target_urls = []
            if profile_guid:
                target_urls.append(f"https://www.netflix.com/settings/language/{profile_guid}")
                target_urls.append(f"https://www.netflix.com/account/profiles/{profile_guid}/languages")
            target_urls.append("https://www.netflix.com/profiles/manage")

            for url in target_urls:
                try:
                    resp = page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    time.sleep(2.0)
                    if not resp or not resp.ok or "login" in (page.url or "").lower():
                        continue
                    vi_loc = page.locator(
                        'input[value="vi"], input[value="vi-VN"], '
                        'label:has-text("Tiếng Việt"), [data-uia*="language"] :text("Tiếng Việt")'
                    ).first
                    if vi_loc.count() > 0:
                        vi_loc.click(force=True, timeout=5000)
                        time.sleep(0.5)
                        save_btn = page.locator(
                            'button[data-uia="language-save-button"], '
                            'button[data-uia*="save"], button[type="submit"], '
                            'button:has-text("Save"), button:has-text("Lưu")'
                        ).first
                        if save_btn.count() > 0:
                            save_btn.click(timeout=5000)
                            time.sleep(1.5)
                            return True, f"Đã đổi hồ sơ '{profile_name or profile_guid}' sang Tiếng Việt."
                except Exception:
                    continue
            return False, "Không tìm thấy mục chọn ngôn ngữ Tiếng Việt trên Netflix."
    except Exception:
        return False, "Không thể đổi ngôn ngữ hồ sơ tự động."
    finally:
        if browser:
            try:
                browser.close()
            except Exception:
                pass


def switch_netflix_profile_to_vietnamese(
    cookie_text, profile_guid="", profile_name="", auth_url="", build_id="", region_code=""
):
    """Đổi ngôn ngữ hiển thị của hồ sơ mục tiêu sang Tiếng Việt qua Netflix GraphQL (ưu tiên HTTP nhanh, fallback Playwright)."""
    cookies = convert_cookies_for_http(parse_cookie_blob(cookie_text))
    if not cookies:
        return False, "Cookie rỗng hoặc sai định dạng."

    guid = (profile_guid or "").strip()
    name = (profile_name or "").strip()
    token_auth = (auth_url or "").strip()
    shakti_build = (build_id or "").strip()
    country = (region_code or "").strip().upper()
    if len(country) != 2 or not country.isalpha():
        country = ""

    try:
        session = requests.Session()
        try:
            session.headers.update(_HTTP_CHECK_HEADERS)
            for c in cookies:
                session.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"])

            if not guid or not country:
                for page_url in ("https://www.netflix.com/profiles/manage", "https://www.netflix.com/account/profiles"):
                    try:
                        resp = session.get(page_url, allow_redirects=True, timeout=10)
                        if not resp or not resp.ok or "login" in (resp.url or "").lower():
                            continue
                        sub_html, _, sub_rt, _, sub_extra = _parse_http_page_snapshot(resp.text)
                        sub_jsons = ([sub_rt] if isinstance(sub_rt, dict) else []) + list(sub_extra or [])
                        b_id, a_url = _extract_shakti_meta(sub_jsons, sub_html)
                        if b_id and not shakti_build:
                            shakti_build = b_id
                        if a_url and not token_auth:
                            token_auth = a_url
                        if not country:
                            rc = _extract_first_scalar(sub_jsons, ("countryOfSignup", "signupCountry", "currentCountry", "geoCountry"))
                            if isinstance(rc, str) and len(rc.strip()) == 2 and rc.strip().isalpha():
                                country = rc.strip().upper()
                        if not guid:
                            entries = _extract_profile_entries_from_sources(sub_jsons, sub_html)
                            if entries:
                                matched = None
                                if name:
                                    for entry in entries:
                                        if (entry.get("name") or "").strip().lower() == name.lower():
                                            matched = entry
                                            break
                                if not matched:
                                    non_kids = [e for e in entries if not e.get("is_kids")]
                                    matched = (non_kids or entries)[0]
                                guid = matched.get("guid") or ""
                                if not name:
                                    name = matched.get("name") or ""
                        if guid and country:
                            break
                    except Exception:
                        continue

            label = name or guid or "mặc định"

            # 1. Netflix 2026 GraphQL `LanguageSettingsTemplateSaveLanguages`
            if guid:
                lang_candidates = []
                if country:
                    lang_candidates.append(f"vi-{country}")
                for cand in ("vi", "vi-VN"):
                    if cand not in lang_candidates:
                        lang_candidates.append(cand)

                def _try_save_graphql(primary_lang):
                    try:
                        resp = session.post(
                            _NETFLIX_GRAPHQL_URL,
                            json={
                                "operationName": "LanguageSettingsTemplateSaveLanguages",
                                "variables": {
                                    "primaryLanguage": primary_lang,
                                    "profileGuid": guid,
                                    "secondaryLanguages": ["vi", "en"],
                                },
                                "extensions": {
                                    "persistedQuery": {
                                        "id": _NETFLIX_SAVE_LANGUAGE_QUERY_ID,
                                        "version": 102,
                                    }
                                },
                            },
                            headers={
                                "Content-Type": "application/json",
                                "Accept": "*/*",
                                "Origin": "https://www.netflix.com",
                                "Referer": f"https://www.netflix.com/settings/language/{guid}",
                                "x-netflix.context.operation-name": "LanguageSettingsTemplateSaveLanguages",
                            },
                            allow_redirects=True,
                            timeout=10,
                        )
                        if resp and resp.ok and "login" not in (resp.url or "").lower():
                            try:
                                jdata = resp.json()
                            except Exception:
                                jdata = None
                            if isinstance(jdata, dict) and jdata.get("data") and not jdata.get("errors"):
                                return True
                    except Exception:
                        pass
                    return False

                for primary_lang in lang_candidates:
                    if _try_save_graphql(primary_lang):
                        return True, f"Đã đổi hồ sơ '{label}' sang Tiếng Việt."

                # Nếu mã vùng chưa khớp, đọc trực tiếp mã `vi-XX` từ trang `/settings/language/<guid>` rồi gọi lại GraphQL
                try:
                    lang_page = session.get(
                        f"https://www.netflix.com/settings/language/{guid}",
                        allow_redirects=True,
                        timeout=8,
                    )
                    if lang_page and lang_page.ok and "login" not in (lang_page.url or "").lower():
                        decoded_lp = _decode_netflix_escapes(lang_page.text)
                        for m in re.finditer(r'"(vi-[A-Z]{2})"', decoded_lp):
                            exact_code = m.group(1)
                            if exact_code not in lang_candidates and _try_save_graphql(exact_code):
                                return True, f"Đã đổi hồ sơ '{label}' sang Tiếng Việt."
                except Exception:
                    pass

            # 2. Fallback HTTP form `/settings/language/<guid>` (legacy)
            if guid and token_auth:
                try:
                    resp = session.post(
                        f"https://www.netflix.com/settings/language/{guid}",
                        data={
                            "authURL": token_auth,
                            "language": f"vi-{country}" if country else "vi",
                            "displayLanguage": "vi",
                            "action": "save",
                        },
                        headers={
                            "Referer": f"https://www.netflix.com/settings/language/{guid}",
                            "Origin": "https://www.netflix.com",
                        },
                        allow_redirects=True,
                        timeout=10,
                    )
                    if resp and resp.ok and "login" not in (resp.url or "").lower():
                        low_url = (resp.url or "").lower()
                        low_body = (resp.text or "").lower()
                        if (
                            "/youraccount" in low_url
                            or "/account" in low_url
                            or "/profiles" in low_url
                            or '"language":"vi"' in low_body
                            or 'value="vi" checked' in low_body
                            or "tiếng việt" in low_body
                        ):
                            return True, f"Đã đổi hồ sơ '{label}' sang Tiếng Việt."
                except Exception:
                    pass
        finally:
            try:
                session.close()
            except Exception:
                pass
    except Exception:
        pass

    # 3. Fallback sang Playwright cho đúng 1 tài khoản đang cấp
    if guid or name:
        return _switch_profile_language_playwright(cookie_text, profile_guid=guid, profile_name=name)
    return False, "Không xác định được hồ sơ để đổi sang Tiếng Việt."


def _apply_profile_language_for_allocation(acc, account_info=None, auth_url="", build_id=""):
    """Nếu tài khoản đã có hồ sơ Tiếng Việt thì giữ nguyên và gửi thẳng; ngược lại đổi hồ sơ ít xem nhất sang Tiếng Việt."""
    info = account_info if isinstance(account_info, dict) else acc.parsed_account_info
    if not isinstance(info, dict) or not info:
        return None
    target = info.get("target_profile") if isinstance(info.get("target_profile"), dict) else None
    if not target:
        profiles = info.get("profiles") or []
        if profiles:
            target = {"guid": "", "name": str(profiles[0]), "last_watched": info.get("last_watched") or ""}
    if not target or not (target.get("guid") or target.get("name")):
        if info.get("has_vietnamese_profile"):
            return {
                "guid": "",
                "name": "",
                "last_watched": acc.last_watched_label or "",
                "already_vietnamese": True,
                "language_switched": False,
                "language_message": "Tài khoản đã có sẵn hồ sơ Tiếng Việt, gửi thẳng tài khoản.",
            }
        return None

    already_vi = bool(
        info.get("has_vietnamese_profile")
        or target.get("already_vietnamese")
        or _is_vietnamese_language(target.get("language"))
    )
    if already_vi:
        label = target.get("name") or target.get("guid") or "mặc định"
        return {
            "guid": target.get("guid") or "",
            "name": target.get("name") or "",
            "last_watched": target.get("last_watched") or acc.last_watched_label or "",
            "already_vietnamese": True,
            "language_switched": False,
            "language_message": f"Hồ sơ '{label}' đã có sẵn Tiếng Việt, gửi thẳng tài khoản.",
        }

    region_code = (info.get("region_code") or "").strip().upper()
    if not region_code and info.get("region"):
        region_code = _COUNTRY_NAME_TO_CODE.get(str(info["region"]).strip().lower(), "")

    switched, lang_msg = switch_netflix_profile_to_vietnamese(
        acc.cookies,
        profile_guid=target.get("guid") or "",
        profile_name=target.get("name") or "",
        auth_url=auth_url,
        build_id=build_id,
        region_code=region_code,
    )
    selected = {
        "guid": target.get("guid") or "",
        "name": target.get("name") or "",
        "last_watched": target.get("last_watched") or acc.last_watched_label or "",
        "already_vietnamese": False,
        "language_switched": bool(switched),
        "language_message": lang_msg,
    }
    updated_info = dict(info)
    updated_target = dict(target)
    if switched:
        updated_target["language"] = "vi"
    updated_info["target_profile"] = updated_target
    acc.record_account_info(updated_info)
    db.session.commit()
    return selected


def allocate_vault_account(acc):
    now = datetime.now()
    acc.status = 'Đã Cấp'
    acc.assigned_to_user_id = current_user.id
    acc.assigned_to = current_user.full_name or current_user.username
    acc.assigned_at = now
    acc.next_recheck_at = now + timedelta(days=10)
    db.session.commit()
    log_activity('Lấy account kho', f"Lấy {acc.email} - Plan: {acc.plan}")


@app.route('/check_account/<int:item_id>', methods=['POST'])
@login_required
@admin_required
def check_account(item_id):
    data = request.get_json(silent=True)
    allocate = isinstance(data, dict) and data.get('allocate') is True
    acc = db.session.get(AccountVault, item_id)
    if not acc:
        return jsonify({'success': False, 'message': 'Không tìm thấy tài khoản.'}), 404

    checked_cookies = acc.cookies
    _last_check_details.info = None
    _last_check_details.auth_url = ""
    _last_check_details.build_id = ""
    status_code, check_msg = check_netflix_cookie_live(checked_cookies)
    account_info = getattr(_last_check_details, 'info', None)
    auth_url = getattr(_last_check_details, 'auth_url', '')
    build_id = getattr(_last_check_details, 'build_id', '')
    acc = db.session.get(AccountVault, item_id, populate_existing=True, with_for_update=True)
    if acc is None:
        return jsonify(success=False, message='Không tìm thấy tài khoản.'), 404
    if acc.cookies != checked_cookies:
        return jsonify(success=False, message='Cookie đã thay đổi. Vui lòng kiểm tra lại.'), 409

    acc.record_check(status_code)
    if account_info:
        acc.record_account_info(account_info)
    if allocate and status_code == 'LIVE' and not acc.is_allocated:
        allocate_vault_account(acc)
        selected_profile = _apply_profile_language_for_allocation(acc, account_info, auth_url=auth_url, build_id=build_id)
        login_url = get_netflix_login_url(acc.cookies)
        msg = f'Lấy tài khoản thành công. {check_msg}'
        if selected_profile and selected_profile.get('language_message'):
            msg = f"{msg} {selected_profile['language_message']}"
        return jsonify(success=True, allocated=True, message=msg,
                       account=format_vault_status(acc, include_secrets=True),
                       selected_profile=selected_profile,
                       login_url=login_url or '')

    db.session.commit()
    message = f"{check_msg} Cấp phát: {acc.allocation_label}."
    if allocate and status_code == 'LIVE':
        message = f'{check_msg} Tài khoản đã được cấp cho {acc.assigned_to or "người nhận hiện tại"}.'
    if status_code == 'UNKNOWN':
        return jsonify(success=False, account_id=acc.id, subscription_label=acc.subscription_label,
                       message=message, account=format_vault_check(acc)), 503
    return jsonify(success=True, message=message, account=format_vault_status(acc))


def get_netflix_login_url(cookie_text, _http_get=None):
    cookies_list = parse_cookie_blob(cookie_text)
    netflix_id = None
    for c in cookies_list:
        if (c.get("name") or "").lower() == "netflixid":
            netflix_id = c.get("value")
            break
            
    if not netflix_id:
        return None

    API_URL = "https://ios.prod.ftl.netflix.com/iosui/user/15.48"
    QUERY_PARAMS = {
        "appVersion": "15.48.1",
        "config": '{"gamesInTrailersEnabled":"false","isTrailersEvidenceEnabled":"false","cdsMyListSortEnabled":"true","kidsBillboardEnabled":"true","addHorizontalBoxArtToVideoSummariesEnabled":"false","skOverlayTestEnabled":"false","homeFeedTestTVMovieListsEnabled":"false","baselineOnIpadEnabled":"true","trailersVideoIdLoggingFixEnabled":"true","postPlayPreviewsEnabled":"false","bypassContextualAssetsEnabled":"false","roarEnabled":"false","useSeason1AltLabelEnabled":"false","disableCDSSearchPaginationSectionKinds":["searchVideoCarousel"],"cdsSearchHorizontalPaginationEnabled":"true","searchPreQueryGamesEnabled":"true","kidsMyListEnabled":"true","billboardEnabled":"true","useCDSGalleryEnabled":"true","contentWarningEnabled":"true","videosInPopularGamesEnabled":"true","avifFormatEnabled":"false","sharksEnabled":"true"}',
        "device_type": "NFAPPL-02-",
        "esn": "NFAPPL-02-IPHONE8%3D1-PXA-02026U9VV5O8AUKEAEO8PUJETCGDD4PQRI9DEB3MDLEMD0EACM4CS78LMD334MN3MQ3NMJ8SU9O9MVGS6BJCURM1PH1MUTGDPF4S4200",
        "idiom": "phone",
        "iosVersion": "15.8.5",
        "isTablet": "false",
        "languages": "en-US",
        "locale": "en-US",
        "maxDeviceWidth": "375",
        "model": "saget",
        "modelType": "IPHONE8-1",
        "odpAware": "true",
        "path": '["account","token","default"]',
        "pathFormat": "graph",
        "pixelDensity": "2.0",
        "progressive": "false",
        "responseFormat": "json",
    }
    BASE_HEADERS = {
        "User-Agent": "Argo/15.48.1 (iPhone; iOS 15.8.5; Scale/2.00)",
        "x-netflix.request.attempt": "1",
        "x-netflix.request.client.user.guid": "A4CS633D7VCBPE2GPK2HL4EKOE",
        "x-netflix.context.profile-guid": "A4CS633D7VCBPE2GPK2HL4EKOE",
        "x-netflix.request.routing": '{"path":"/nq/mobile/nqios/~15.48.0/user","control_tag":"iosui_argo"}',
        "x-netflix.context.app-version": "15.48.1",
        "x-netflix.argo.translated": "true",
        "x-netflix.context.form-factor": "phone",
        "x-netflix.context.sdk-version": "2012.4",
        "x-netflix.client.appversion": "15.48.1",
        "x-netflix.context.max-device-width": "375",
        "x-netflix.context.ab-tests": "",
        "x-netflix.tracing.cl.useractionid": "4DC655F2-9C3C-4343-8229-CA1B003C3053",
        "x-netflix.client.type": "argo",
        "x-netflix.client.ftl.esn": "NFAPPL-02-IPHONE8=1-PXA-02026U9VV5O8AUKEAEO8PUJETCGDD4PQRI9DEB3MDLEMD0EACM4CS78LMD334MN3MQ3NMJ8SU9O9MVGS6BJCURM1PH1MUTGDPF4S4200",
        "x-netflix.context.locales": "en-US",
        "x-netflix.context.top-level-uuid": "90AFE39F-ADF1-4D8A-B33E-528730990FE3",
        "x-netflix.client.iosversion": "15.8.5",
        "accept-language": "en-US;q=1",
        "x-netflix.argo.abtests": "",
        "x-netflix.context.os-version": "15.8.5",
        "x-netflix.request.client.context": '{"appState":"foreground"}',
        "x-netflix.context.ui-flavor": "argo",
        "x-netflix.argo.nfnsm": "9",
        "x-netflix.context.pixel-density": "2.0",
        "x-netflix.request.toplevel.uuid": "90AFE39F-ADF1-4D8A-B33E-528730990FE3",
        "x-netflix.request.client.timezoneid": "Asia/Dhaka",
        "Cookie": f"NetflixId={netflix_id}"
    }

    try:
        http_get = _http_get or requests.get
        response = http_get(
            API_URL,
            params=QUERY_PARAMS,
            headers=BASE_HEADERS,
            timeout=10,
            verify=False,
        )
        data = response.json()
        token_data = (
            (((data.get("value") or {}).get("account") or {}).get("token") or {}).get("default")
            or {}
        )
        token = token_data.get("token")
        if token:
            return "https://netflix.com/?nftoken=" + token
    except Exception as e:
        print("Lỗi tạo login link:", e)
    return None

@app.route('/fetch_account', methods=['POST'])
@login_required
@not_tv_required
def fetch_account():
    started = time.perf_counter()
    durations = {}
    vault_checks = []

    @after_this_request
    def add_timing(response):
        durations['total'] = time.perf_counter() - started
        response.headers['Server-Timing'] = ', '.join(
            f'{phase};dur={seconds * 1000:.1f}' for phase, seconds in durations.items()
        )
        return response

    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get('plan', ''), str):
            return jsonify(success=False, message="Lựa chọn gói không hợp lệ."), 400
        plan = data.get('plan', '').strip()

        query_started = time.perf_counter()
        candidates = AccountVault.unassigned_candidates(plan).order_by(AccountVault.id.asc()).all()
        durations['inventory'] = time.perf_counter() - query_started

        if not candidates:
            return jsonify({'success': False, 'message': 'Không còn tài khoản phù hợp trong kho.'}), 404

        def _check_cookie_isolated(cookie_blob):
            _last_check_details.info = None
            _last_check_details.auth_url = ""
            _last_check_details.build_id = ""
            st, msg = check_netflix_cookie_live(cookie_blob)
            return (
                st,
                msg,
                getattr(_last_check_details, 'info', None),
                getattr(_last_check_details, 'auth_url', ''),
                getattr(_last_check_details, 'build_id', ''),
            )

        fresh_live_map = {}
        found_ready_vietnamese = False

        # Ưu tiên kiểm tra trước các tài khoản trong kho đã ghi nhận sẵn hồ sơ Tiếng Việt để gửi thẳng luôn
        vietnamese_candidates = [c for c in candidates if c.has_vietnamese_profile]
        for vc in vietnamese_candidates:
            check_started = time.perf_counter()
            st_v, msg_v, info_v, auth_v, build_v = _check_cookie_isolated(vc.cookies)
            durations['check'] = durations.get('check', 0) + (time.perf_counter() - check_started)

            locked_v = (AccountVault.unassigned_candidates(plan).filter_by(id=vc.id)
                        .populate_existing().with_for_update().first())
            if locked_v is None:
                return jsonify(success=False, vault_checks=vault_checks,
                               message="Trạng thái kho đã thay đổi. Yêu cầu này chưa cấp tài khoản."), 409
            locked_v.record_check(st_v)
            if info_v:
                locked_v.record_account_info(info_v)
            db.session.commit()
            if st_v == 'UNKNOWN':
                if current_user.role == 'admin':
                    vault_checks.append(format_vault_check(locked_v))
                return jsonify(success=False, account_id=locked_v.id if current_user.role == 'admin' else None,
                               subscription_label=locked_v.subscription_label, vault_checks=vault_checks,
                               message=f"{msg_v} Yêu cầu này chưa cấp tài khoản."), 503
            if st_v == 'LIVE':
                fresh_live_map[locked_v.id] = (msg_v, info_v, auth_v, build_v)
                if isinstance(info_v, dict) and info_v.get('has_vietnamese_profile'):
                    found_ready_vietnamese = True
                    break
            elif current_user.role == 'admin':
                vault_checks.append(format_vault_check(locked_v))

        if vietnamese_candidates:
            candidates = AccountVault.unassigned_candidates(plan).order_by(AccountVault.id.asc()).all()

        known_candidates = [c for c in candidates if c.has_viewing_history or c.has_vietnamese_profile]
        unknown_candidates = [c for c in candidates if not (c.has_viewing_history or c.has_vietnamese_profile)]

        # Nếu chưa có tài khoản sẵn Tiếng Việt và chưa đủ tài khoản đã biết lịch sử xem, quét nhanh tối đa FETCH_VIEWING_SCAN_LIMIT acc để so sánh ngày xem xa nhất
        if not found_ready_vietnamese and len(candidates) > 1 and unknown_candidates and len(known_candidates) < FETCH_VIEWING_SCAN_LIMIT:
            scan_budget = min(len(unknown_candidates), FETCH_VIEWING_SCAN_LIMIT)
            to_scan = unknown_candidates[:scan_budget]

            # Kiểm tra acc đầu tiên trước để dừng sớm nếu hệ thống Netflix đang lỗi (outage) hoặc đã có sẵn hồ sơ Tiếng Việt
            first_cand = to_scan[0]
            check_started = time.perf_counter()
            st0, msg0, info0, auth0, build0 = _check_cookie_isolated(first_cand.cookies)
            durations['check'] = durations.get('check', 0) + (time.perf_counter() - check_started)

            locked0 = (AccountVault.unassigned_candidates(plan).filter_by(id=first_cand.id)
                       .populate_existing().with_for_update().first())
            if locked0 is None:
                return jsonify(success=False, vault_checks=vault_checks,
                               message="Trạng thái kho đã thay đổi. Yêu cầu này chưa cấp tài khoản."), 409
            locked0.record_check(st0)
            if info0:
                locked0.record_account_info(info0)
            db.session.commit()
            if st0 == 'UNKNOWN':
                if current_user.role == 'admin':
                    vault_checks.append(format_vault_check(locked0))
                return jsonify(success=False, account_id=locked0.id if current_user.role == 'admin' else None,
                               subscription_label=locked0.subscription_label, vault_checks=vault_checks,
                               message=f"{msg0} Yêu cầu này chưa cấp tài khoản."), 503
            if st0 == 'LIVE':
                fresh_live_map[locked0.id] = (msg0, info0, auth0, build0)
                if isinstance(info0, dict) and info0.get('has_vietnamese_profile'):
                    found_ready_vietnamese = True
            elif current_user.role == 'admin':
                vault_checks.append(format_vault_check(locked0))

            # Nếu acc đầu tiên chưa có sẵn Tiếng Việt, quét song song các acc còn lại trong batch so sánh (chỉ HTTP thuần, không chạm DB trong worker)
            rest_scan = [] if found_ready_vietnamese else to_scan[1:]
            if rest_scan:
                batch_started = time.perf_counter()
                scan_inputs = [(c.id, c.cookies) for c in rest_scan]
                with ThreadPoolExecutor(max_workers=len(scan_inputs)) as executor:
                    futures = [(cid, executor.submit(_check_cookie_isolated, ck)) for cid, ck in scan_inputs]
                    scan_results = [(cid, fut.result()) for cid, fut in futures]
                durations['check'] = durations.get('check', 0) + (time.perf_counter() - batch_started)

                for cid, (st, msg, info, auth_u, build_i) in scan_results:
                    locked = (AccountVault.unassigned_candidates(plan).filter_by(id=cid)
                              .populate_existing().with_for_update().first())
                    if locked is None:
                        continue
                    locked.record_check(st)
                    if info:
                        locked.record_account_info(info)
                    db.session.commit()
                    if st == 'LIVE':
                        fresh_live_map[locked.id] = (msg, info, auth_u, build_i)
                    elif current_user.role == 'admin':
                        vault_checks.append(format_vault_check(locked))

            # Tải lại danh sách khả dụng sau khi đã cập nhật lịch sử xem và sắp xếp ưu tiên
            candidates = AccountVault.unassigned_candidates(plan).order_by(AccountVault.id.asc()).all()

        # Sắp xếp ưu tiên: Sẵn Tiếng Việt -> Chưa xem -> Ngày xem xa nhất (VD 03/02/2026 trước 04/12/2026) -> Chưa có dữ liệu xem
        candidates.sort(key=lambda acc: acc.viewing_priority_key)

        for acc in candidates:
            candidate_id = acc.id
            if candidate_id in fresh_live_map:
                check_msg, account_info, auth_url, build_id = fresh_live_map[candidate_id]
                status_code = 'LIVE'
            else:
                check_started = time.perf_counter()
                status_code, check_msg, account_info, auth_url, build_id = _check_cookie_isolated(acc.cookies)
                durations['check'] = durations.get('check', 0) + (time.perf_counter() - check_started)

            # Check ownership again after waiting for the external service.
            acc = (AccountVault.unassigned_candidates(plan).filter_by(id=candidate_id)
                   .populate_existing().with_for_update().first())
            if acc is None:
                return jsonify(success=False, vault_checks=vault_checks,
                               message="Trạng thái kho đã thay đổi. Yêu cầu này chưa cấp tài khoản."), 409
            if candidate_id not in fresh_live_map:
                acc.record_check(status_code)
                if account_info:
                    acc.record_account_info(account_info)
            if status_code == 'UNKNOWN':
                db.session.commit()
                if current_user.role == 'admin':
                    vault_checks.append(format_vault_check(acc))
                return jsonify(success=False, account_id=acc.id if current_user.role == 'admin' else None,
                               subscription_label=acc.subscription_label, vault_checks=vault_checks,
                               message=f"{check_msg} Yêu cầu này chưa cấp tài khoản."), 503

            if status_code == 'LIVE':
                allocate_vault_account(acc)

                lang_started = time.perf_counter()
                selected_profile = _apply_profile_language_for_allocation(
                    acc, account_info, auth_url=auth_url, build_id=build_id
                )
                durations['language'] = time.perf_counter() - lang_started

                link_started = time.perf_counter()
                login_url = get_netflix_login_url(acc.cookies)
                durations['link'] = time.perf_counter() - link_started

                msg = f'Lấy tài khoản thành công. {check_msg}'
                if selected_profile and selected_profile.get('language_message'):
                    msg = f"{msg} {selected_profile['language_message']}"

                return jsonify({
                    'success': True,
                    'message': msg,
                    'account': format_vault_status(acc, include_secrets=True),
                    'selected_profile': selected_profile,
                    'vault_checks': vault_checks,
                    'login_url': login_url or ''
                })
            
            db.session.commit()
            if current_user.role == 'admin':
                vault_checks.append(format_vault_check(acc))

        return jsonify(success=False, vault_checks=vault_checks,
                       message='Các tài khoản đã kiểm tra đều có cookie hỏng hoặc gói không còn hiệu lực.'), 404

    except Exception as e:
        return jsonify({'success': False, 'message': f'Lỗi khi lấy tài khoản: {str(e)}'}), 500


@app.route('/login_tv_code', methods=['POST'])
@login_required
def login_tv_code():
    data = request.get_json(silent=True) or {}
    tv_code = data.get('tv_code', '').strip().replace(" ", "")

    if len(tv_code) != 8:
        return jsonify({'success': False, 'message': 'Mã TV phải có đúng 8 ký tự.'})

    query = AccountVault.unassigned_candidates()

    candidates = query.order_by(AccountVault.id.asc()).all()

    if not candidates:
        return jsonify({'success': False, 'message': 'Không có tài khoản khả dụng trong kho.'})

    for acc in candidates:
        is_success, msg = login_netflix_tv(acc.cookies, tv_code)

        if is_success:
            now = datetime.now()
            acc.subscription_check = acc.last_subscription_result
            acc.status = 'Đã Cấp'
            acc.last_checked_at = now
            acc.assigned_to_user_id = current_user.id
            acc.assigned_to = current_user.full_name or current_user.username
            acc.assigned_at = now
            acc.next_recheck_at = now + timedelta(days=10)

            db.session.commit()
            log_activity('Duyệt mã TV', f"Thành công với account {acc.email} và mã {tv_code}")
            return jsonify({
                'success': True,
                'message': f'Duyệt TV thành công trên Email: {acc.email}! {msg}'
            })

        elif msg.startswith(('Cookie đã chết', 'Cookie rỗng hoặc sai định dạng')):
            acc.record_check('DEAD')
            db.session.commit()
            continue
        else:
            return jsonify({'success': False, 'message': f'Duyệt thất bại: {msg}'})

    return jsonify({'success': False, 'message': 'Toàn bộ tài khoản khả dụng đều đã chết Cookie, hãy nạp thêm kho.'})


@app.route('/assign_account/<int:item_id>', methods=['POST'])
@login_required
@not_tv_required
def assign_account(item_id):
    acc = db.session.get(AccountVault, item_id, with_for_update=True)
    if not acc:
        return jsonify({'success': False, 'message': 'Không tìm thấy tài khoản.'}), 404
    if acc.is_allocated and acc.assigned_to_user_id != current_user.id:
        return jsonify({'success': False, 'message': 'Tài khoản này đã được cấp cho người khác.'}), 400
    if current_user.role != 'admin' and acc.assigned_to_user_id != current_user.id:
        return jsonify(success=False, message="Tài khoản này chưa được cấp cho bạn."), 403
    if acc.is_unusable:
        return jsonify(success=False, message="Tài khoản đang ở trạng thái Death."), 409

    data = request.get_json(silent=True) or {}
    assigned_to = (data.get('assigned_to') or '').strip()
    if current_user.role == 'admin':
        assigned_to = assigned_to or current_user.username
    else:
        assigned_to = assigned_to or (current_user.full_name or current_user.username)

    now = datetime.now()
    acc.subscription_check = acc.last_subscription_result
    acc.status = 'Đã Cấp'
    acc.assigned_to = assigned_to
    acc.assigned_to_user_id = current_user.id
    acc.assigned_at = now
    acc.next_recheck_at = now + timedelta(days=10)
    db.session.commit()
    log_activity('Cấp account thủ công', f"Cấp {acc.email} cho {assigned_to}")
    return jsonify({'success': True, 'message': f'Đã cấp tài khoản {acc.email}', 'account': format_vault_status(acc, include_secrets=True)})


@app.route('/tools')
def tools_index():
    return render_template('tool_index.html')

@app.route('/tools/convert-cookie', methods=['GET', 'POST'])
def convert_cookie_tool():
    login_url = None
    if request.method == 'POST':
        cookie = request.form.get('cookie', '')
        login_url = get_netflix_login_url(cookie)
    return render_template('tool_convert.html', login_url=login_url)


@app.route('/tools/household', methods=['GET'])
def household_tool():
    return render_template('tool_household.html')

@app.post('/tools/household/start')
@app.get('/tools/household/status/<task_id>')
def household_retired(task_id=None):
    return jsonify(
        success=False,
        status='not_found',
        message='Công cụ này đã ngừng hoạt động. Vui lòng xác minh hộ gia đình trực tiếp với Netflix.',
    ), 410


# ============================================================
# SIGN IN CODE TOOL
# ============================================================

def get_signin_link(email):
    """Ch\u1ea1y Playwright: ch\u1ecdn Sign In tr\u00ean bot v\u00e0 l\u1ea5y link/m\u00e3 k\u1ebft qu\u1ea3."""
    import threading as _threading
    import re as _re
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto("https://zx4nxt_bot_1.opomail.store/login?key=6N7Z", wait_until="networkidle")
            import time as _time
            _time.sleep(2)
            page.locator('#email-input').fill(email)
            _time.sleep(0.5)
            page.locator('text="Sign In"').click()
            _time.sleep(1)
            page.locator('text="Retrieve Access Info"').click()

            nftoken_pattern = _re.compile(
                r'https://www\.netflix\.com[^\s"<]*nftoken=[^\s"<]+'
            )
            verification_block_pattern = _re.compile(
                r'(?:TRAVELING VERIFICATION CODE|SIGN.?IN)[\s\S]{0,300}?>\s*([A-Z]+|\d{4})\s*<',
                _re.IGNORECASE
            )

            deadline = _time.time() + 30
            while _time.time() < deadline:
                _time.sleep(1.5)
                html = page.content()
                link_match = nftoken_pattern.search(html)
                if link_match:
                    browser.close()
                    return link_match.group(0)
                block_match = verification_block_pattern.search(html)
                if block_match:
                    val = block_match.group(1).strip()
                    browser.close()
                    if val.upper() == 'EXPIRED':
                        return "\u26a0\ufe0f M\u00e3 \u0111\u0103ng nh\u1eadp \u0111\u00e3 H\u1ecc H\u1ea0N (EXPIRED). Vui l\u00f2ng th\u1eed l\u1ea1i sau."
                    elif val.isdigit() and len(val) == 4:
                        return f"M\u00e3 \u0111\u0103ng nh\u1eadp: {val}"
                    else:
                        return f"K\u1ebft qu\u1ea3: {val}"

            browser.close()
            return "H\u1ebft th\u1eddi gian ch\u1edd. Bot ch\u01b0a tr\u1ea3 v\u1ec1 k\u1ebft qu\u1ea3. Vui l\u00f2ng th\u1eed l\u1ea1i sau."
    except Exception as e:
        return f"L\u1ed7i h\u1ec7 th\u1ed1ng: {str(e)}"


_signin_tasks = {}

def _run_signin_task(task_id, email):
    result = get_signin_link(email)
    _signin_tasks[task_id] = {'status': 'done', 'result': result}


@app.route('/tools/signin', methods=['GET'])
def signin_tool():
    return render_template('tool_signin.html')

@app.route('/tools/signin/start', methods=['POST'])
def signin_start():
    data = request.get_json(silent=True) or {}
    email = (data.get('email') or '').strip()
    key_input = (data.get('key') or '').strip()

    if not email or not key_input:
        return jsonify({'success': False, 'message': 'Vui l\u00f2ng nh\u1eadp \u0111\u1ee7 Email v\u00e0 Key truy c\u1eadp.'})

    # X\u00e1c th\u1ef1c key
    tool_key = ToolKey.query.filter_by(key=key_input).first()
    if not tool_key or not tool_key.is_valid:
        return jsonify({'success': False, 'message': 'Key kh\u00f4ng t\u1ed3n t\u1ea1i ho\u1eb7c \u0111\u00e3 h\u1ebft h\u1ea1n, vui l\u00f2ng nh\u1eafn tin cho admin.'})
    
    # Kiểm tra bound email nếu có
    if tool_key.bound_email and tool_key.bound_email != email.lower():
        return jsonify({'success': False, 'message': f'Key này chỉ dùng được cho email: {tool_key.bound_email}'})

    task_id = str(uuid.uuid4())
    _signin_tasks[task_id] = {'status': 'pending', 'result': None}
    t = threading.Thread(target=_run_signin_task, args=(task_id, email), daemon=True)
    t.start()
    return jsonify({'success': True, 'task_id': task_id})

@app.route('/tools/signin/status/<task_id>', methods=['GET'])
def signin_status(task_id):
    task = _signin_tasks.get(task_id)
    if not task:
        return jsonify({'status': 'not_found'})
    return jsonify({'status': task['status'], 'result': task.get('result')})

@app.route('/tools/signin/check-key', methods=['GET'])
def signin_check_key():
    """Ki\u1ec3m tra key c\u00f3 h\u1ee3p l\u1ec7 kh\u00f4ng \u2013 d\u00f9ng \u0111\u1ec3 frontend ki\u1ec3m tra ngay khi t\u1ea3i trang."""
    key_input = (request.args.get('key') or '').strip()
    if not key_input:
        return jsonify({'valid': False, 'message': 'Thi\u1ebfu key.'})
    tool_key = ToolKey.query.filter_by(key=key_input).first()
    if not tool_key or not tool_key.is_valid:
        return jsonify({'valid': False, 'message': 'Key kh\u00f4ng t\u1ed3n t\u1ea1i ho\u1eb7c \u0111\u00e3 h\u1ebft h\u1ea1n, vui l\u00f2ng nh\u1eafn tin cho admin.'})
    return jsonify({
        'valid': True,
        'days_left': tool_key.days_left,
        'bound_email': tool_key.bound_email or ''
    })


# --- Qu\u1ea3n l\u00fd Key (Admin only) ---
import random as _random
import string as _string

@app.route('/admin/keys', methods=['GET'])
@login_required
@admin_required
def admin_keys():
    keys = ToolKey.query.order_by(ToolKey.created_at.desc()).all()
    return render_template('admin_keys.html', keys=keys)

@app.route('/admin/keys/create', methods=['POST'])
@login_required
@admin_required
def admin_create_key():
    label = (request.form.get('label') or '').strip()
    days = int(request.form.get('days', 30))
    bound_email = (request.form.get('bound_email') or '').strip().lower()

    # Sinh key 8 s\u1ed1 ng\u1eabu nhi\u00ean, \u0111\u1ea3m b\u1ea3o kh\u00f4ng tr\u00f9ng
    while True:
        new_key = ''.join(_random.choices(_string.digits, k=8))
        if not ToolKey.query.filter_by(key=new_key).first():
            break

    tk = ToolKey(
        key=new_key,
        label=label,
        bound_email=bound_email,
        expires_at=datetime.utcnow() + timedelta(days=days),
        is_active=True
    )
    db.session.add(tk)
    db.session.commit()
    msg = f'Đã tạo key: {new_key} (hết hạn sau {days} ngày)'
    if bound_email:
        msg += f' – gắn email: {bound_email}'
    flash(msg, 'success')
    return redirect(url_for('admin_keys'))

@app.route('/admin/keys/delete/<int:key_id>', methods=['POST'])
@login_required
@admin_required
def admin_delete_key(key_id):
    tk = ToolKey.query.get_or_404(key_id)
    db.session.delete(tk)
    db.session.commit()
    flash('Đã xóa key.', 'success')
    return redirect(url_for('admin_keys'))

@app.route('/admin/keys/toggle/<int:key_id>', methods=['POST'])
@login_required
@admin_required
def admin_toggle_key(key_id):
    tk = ToolKey.query.get_or_404(key_id)
    tk.is_active = not tk.is_active
    db.session.commit()
    return jsonify({'success': True, 'is_active': tk.is_active})



# ────────────────────────────────────────────
# BATCH EMAIL CHECK ROUTES
# ────────────────────────────────────────────

@app.route('/admin/batch-email/load', methods=['POST'])
@login_required
@admin_required
def batch_email_load():
    """Nhận danh sách email, upsert vào DB, trả về danh sách với trạng thái cooldown."""
    data = request.get_json(silent=True) or {}
    emails = [e.strip().lower() for e in data.get('emails', []) if e.strip()]

    result = []
    for em in emails:
        entry = EmailBatchEntry.query.filter_by(email=em).first()
        if not entry:
            entry = EmailBatchEntry(email=em, status='pending')
            db.session.add(entry)
            db.session.flush()  # get id

        result.append({
            'id': entry.id,
            'email': entry.email,
            'status': entry.status,
            'is_in_cooldown': entry.is_in_cooldown,
            'cooldown_days_left': entry.cooldown_days_left,
            'profile_name': entry.profile_name or '',
            'pin': entry.pin or '',
            'note': entry.note or '',
            'last_used_at': entry.last_used_at.strftime('%d/%m/%Y') if entry.last_used_at else None,
        })

    db.session.commit()
    return jsonify({'success': True, 'entries': result})


@app.route('/admin/batch-email/mark', methods=['POST'])
@login_required
@admin_required
def batch_email_mark():
    """Đánh dấu trạng thái cho 1 email entry."""
    data = request.get_json(silent=True) or {}
    entry_id = data.get('id')
    status = data.get('status')  # usable | expired | fam_unused
    profile_name = data.get('profile_name', '')
    pin = data.get('pin', '')
    note = data.get('note', '')

    if not entry_id or status not in ('usable', 'expired', 'fam_unused'):
        return jsonify({'success': False, 'message': 'Dữ liệu không hợp lệ.'}), 400

    entry = EmailBatchEntry.query.get_or_404(entry_id)
    entry.status = status
    entry.profile_name = profile_name
    entry.pin = pin
    entry.note = note
    entry.updated_at = datetime.utcnow()

    if status == 'usable':
        entry.last_used_at = datetime.utcnow()
        entry.cooldown_until = datetime.utcnow() + timedelta(days=30)

    db.session.commit()
    return jsonify({'success': True})


@app.route('/admin/batch-email/list', methods=['GET'])
@login_required
@admin_required
def batch_email_list():
    """Lấy toàn bộ danh sách email đã lưu."""
    entries = EmailBatchEntry.query.order_by(EmailBatchEntry.created_at.desc()).all()
    result = [{
        'id': e.id,
        'email': e.email,
        'status': e.status,
        'is_in_cooldown': e.is_in_cooldown,
        'cooldown_days_left': e.cooldown_days_left,
        'profile_name': e.profile_name or '',
        'pin': e.pin or '',
        'note': e.note or '',
        'last_used_at': e.last_used_at.strftime('%d/%m/%Y') if e.last_used_at else None,
    } for e in entries]
    return jsonify({'success': True, 'entries': result})


@app.route('/admin/batch-email/reset/<int:entry_id>', methods=['POST'])
@login_required
@admin_required
def batch_email_reset(entry_id):
    """Reset trạng thái một email về pending."""
    entry = EmailBatchEntry.query.get_or_404(entry_id)
    entry.status = 'pending'
    entry.cooldown_until = None
    entry.last_used_at = None
    entry.profile_name = ''
    entry.pin = ''
    entry.updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify({'success': True})


@app.route('/admin/batch-email/delete/<int:entry_id>', methods=['POST'])
@login_required
@admin_required
def batch_email_delete(entry_id):
    """Xóa một email khỏi danh sách."""
    entry = EmailBatchEntry.query.get_or_404(entry_id)
    db.session.delete(entry)
    db.session.commit()
    return jsonify({'success': True})



# ============================================================
# QUẢN LÝ TÀI KHOẢN NETFLIX (30 ngày, 5 hồ sơ)
# ============================================================

import random as _nf_random


def _generate_unique_pins():
    """Sinh 5 mã PIN 4 chữ số duy nhất trong cùng tài khoản."""
    pins = set()
    while len(pins) < 5:
        pins.add(f"{_nf_random.randint(0, 9999):04d}")
    return list(pins)


def _netflix_account_to_dict(acc):
    """Chuyển NetflixAccount thành dict để trả về JSON."""
    status = acc.computed_status
    status_map = {
        'active': 'Đang hoạt động',
        'expiring_soon': 'Sắp hết hạn',
        'no_profiles': 'Đã hết hồ sơ',
        'expired': 'Đã hết hạn',
    }
    profiles = []
    for p in acc.profiles:
        profiles.append({
            'id': p.id,
            'profile_number': p.profile_number,
            'name': p.name,
            'pin': p.pin,
            'status': p.status,
            'status_label': 'Đã sử dụng' if p.status == 'used' else 'Chưa sử dụng',
            'assigned_at': p.assigned_at.strftime('%d/%m/%Y %H:%M') if p.assigned_at else None,
        })
    return {
        'id': acc.id,
        'login': acc.login,
        'password': acc.password,
        'added_at': acc.added_at.strftime('%d/%m/%Y'),
        'expires_at': acc.expires_at.strftime('%d/%m/%Y'),
        'days_left': acc.days_left,
        'used_count': acc.used_count,
        'status': status,
        'status_label': status_map.get(status, status),
        'notes': acc.notes or '',
        'profiles': profiles,
    }


@app.route('/netflix-accounts/list', methods=['GET'])
@login_required
@admin_required
def netflix_accounts_list():
    """Trả về danh sách tất cả tài khoản Netflix dưới dạng JSON."""
    accounts = NetflixAccount.query.order_by(NetflixAccount.added_at.desc()).all()
    return jsonify({'success': True, 'accounts': [_netflix_account_to_dict(a) for a in accounts]})


@app.route('/netflix-accounts/add', methods=['POST'])
@login_required
@admin_required
def netflix_accounts_add():
    """Thêm tài khoản Netflix mới và tự sinh 5 hồ sơ với PIN ngẫu nhiên."""
    data = request.get_json(silent=True) or {}
    login = (data.get('login') or '').strip()
    password = (data.get('password') or '').strip()
    notes = (data.get('notes') or '').strip()

    if not login or not password:
        return jsonify({'success': False, 'message': 'Vui lòng nhập đầy đủ tài khoản và mật khẩu.'}), 400

    acc = NetflixAccount(login=login, password=password, notes=notes)
    db.session.add(acc)
    db.session.flush()  # lấy acc.id trước khi tạo profiles

    pins = _generate_unique_pins()
    for i, pin in enumerate(pins, start=1):
        profile = NetflixProfile(
            account_id=acc.id,
            profile_number=i,
            name=f'Hồ sơ {i}',
            pin=pin,
            status='unused'
        )
        db.session.add(profile)

    db.session.commit()
    log_activity('Thêm tài khoản Netflix', f"Login: {login}")
    return jsonify({'success': True, 'account': _netflix_account_to_dict(acc)})


@app.route('/netflix-accounts/<int:acc_id>/claim', methods=['POST'])
@login_required
@admin_required
def netflix_accounts_claim(acc_id):
    """Cấp hồ sơ tiếp theo chưa dùng của tài khoản cho khách hàng."""
    acc = NetflixAccount.query.get_or_404(acc_id)

    if acc.is_expired:
        return jsonify({'success': False, 'message': 'Tài khoản đã hết hạn 30 ngày, không thể cấp thêm hồ sơ.'}), 400

    profile = acc.next_profile
    if not profile:
        return jsonify({'success': False, 'message': 'Tài khoản này đã được cấp đủ 5 hồ sơ.'}), 400

    profile.status = 'used'
    profile.assigned_at = datetime.utcnow()
    db.session.commit()
    log_activity('Lấy tài khoản Netflix', f"Login: {acc.login} — {profile.name} (PIN: {profile.pin})")

    return jsonify({
        'success': True,
        'message': f'Đã cấp {profile.name} thành công.',
        'result': {
            'login': acc.login,
            'password': acc.password,
            'profile_name': profile.name,
            'pin': profile.pin,
        },
        'account': _netflix_account_to_dict(acc),
    })


@app.route('/netflix-accounts/<int:acc_id>/delete', methods=['POST'])
@login_required
@admin_required
def netflix_accounts_delete(acc_id):
    """Xóa tài khoản Netflix và tất cả hồ sơ liên quan."""
    acc = NetflixAccount.query.get_or_404(acc_id)
    login = acc.login
    db.session.delete(acc)
    db.session.commit()
    log_activity('Xóa tài khoản Netflix', f"Login: {login}")
    return jsonify({'success': True, 'message': f'Đã xóa tài khoản {login}.'})


@app.route('/netflix-accounts/<int:acc_id>/update-notes', methods=['POST'])
@login_required
@admin_required
def netflix_accounts_update_notes(acc_id):
    """Cập nhật ghi chú cho tài khoản Netflix."""
    acc = NetflixAccount.query.get_or_404(acc_id)
    data = request.get_json(silent=True) or {}
    acc.notes = (data.get('notes') or '').strip()
    db.session.commit()
    return jsonify({'success': True})


scheduler = BackgroundScheduler()

scheduler.add_job(
    func=auto_recheck_assigned_accounts,
    trigger='interval',
    hours=1,
    id='auto_recheck_assigned_accounts',
    replace_existing=True
)


if __name__ == '__main__':
    if os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
        scheduler.start()
    app.run(debug=True, port=5000)
