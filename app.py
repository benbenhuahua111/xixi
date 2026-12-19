# -*- coding: utf-8 -*-
import os, io, csv, json, requests
from datetime import datetime, date, timedelta
from collections import defaultdict

from flask import Flask, render_template, request, redirect, url_for, flash, send_file, abort
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, login_user, logout_user, login_required, current_user, UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy import func, case, text, and_
from dotenv import load_dotenv

load_dotenv()

def create_app():
    app = Flask(__name__, static_folder="static", template_folder="templates")
    app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "dev-secret-change-me")
    db_url = os.getenv("DATABASE_URL", "sqlite:///data.db")
    # adapt postgres scheme for SQLAlchemy psycopg
    if db_url.startswith("postgres://"):
        db_url = db_url.replace("postgres://", "postgresql+psycopg://", 1)
    elif db_url.startswith("postgresql://") and "+psycopg" not in db_url:
        db_url = db_url.replace("postgresql://", "postgresql+psycopg://", 1)
    app.config["SQLALCHEMY_DATABASE_URI"] = db_url
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    return app

app = create_app()
db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"

# ------------------ Models ------------------
class User(db.Model, UserMixin):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    accounts = db.relationship("Account", backref="user", lazy=True, cascade="all, delete-orphan")
    entries = db.relationship("Entry", backref="user", lazy=True, cascade="all, delete-orphan")
    preferences = db.relationship("Preference", backref="user", uselist=False, cascade="all, delete-orphan")

    def set_password(self, password: str):
        self.password_hash = generate_password_hash(password)
    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)

class Account(db.Model):
    __tablename__ = "accounts"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    initial_balance = db.Column(db.Float, default=0.0)
    entries = db.relationship("Entry", backref="account", lazy=True)

class Entry(db.Model):
    __tablename__ = "entries"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    date = db.Column(db.Date, nullable=False, index=True)
    direction = db.Column(db.String(10), nullable=False)  # 收入 / 支出
    amount = db.Column(db.Float, nullable=False)          # 原币金额（正数）
    fee = db.Column(db.Float, default=0.0)                # 原币手续费（正数）
    currency = db.Column(db.String(10), default="CNY")
    rate_to_cny = db.Column(db.Float, default=1.0)        # 1 原币 = ? CNY
    account_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=True)
    category = db.Column(db.String(100), default="其他")
    tags = db.Column(db.String(255), default="")
    note = db.Column(db.Text, default="")
    net_cny = db.Column(db.Float, nullable=False)         # 以 CNY 计的净额（收入为正，支出为负；含手续费）
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Preference(db.Model):
    __tablename__ = "preferences"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), unique=True, nullable=False, index=True)
    base_currency = db.Column(db.String(10), default="CNY")
    daily_loss_limit = db.Column(db.Float, default=-500.0)
    theme = db.Column(db.String(10), default="auto")
    category_icons = db.Column(db.Text, default="{}")  # JSON mapping
    feishu_webhook = db.Column(db.String(300))
    wecom_webhook = db.Column(db.String(300))

class Budget(db.Model):
    __tablename__ = "budgets"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    month = db.Column(db.String(7), nullable=False, index=True)  # YYYY-MM
    category = db.Column(db.String(100), nullable=False)
    limit_cny = db.Column(db.Float, default=0.0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Recurring(db.Model):
    __tablename__ = "recurrings"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    direction = db.Column(db.String(10), nullable=False)  # 收入/支出
    amount = db.Column(db.Float, nullable=False)
    fee = db.Column(db.Float, default=0.0)
    currency = db.Column(db.String(10), default="CNY")
    rate_to_cny = db.Column(db.Float, default=1.0)
    account_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=True)
    category = db.Column(db.String(100), default="其他")
    tags = db.Column(db.String(255), default="")
    note = db.Column(db.Text, default="")
    every = db.Column(db.String(10), default="monthly")   # daily/weekly/monthly
    next_date = db.Column(db.Date)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

# ------------------ Utils ------------------
def compute_net_cny(direction: str, amount: float, fee: float, rate_to_cny: float) -> float:
    amount_cny = (amount or 0.0) * (rate_to_cny or 1.0)
    fee_cny = (fee or 0.0) * (rate_to_cny or 1.0)
    return (amount_cny - fee_cny) if direction == "收入" else (-amount_cny - fee_cny)

def ensure_db():
    with app.app_context():
        db.create_all()

@app.context_processor
def inject_globals():
    return {"today_str": date.today().isoformat()}

# Auto-create tables under WSGI
@app.before_request
def _ensure_db_once():
    if not getattr(app, "_db_inited", False):
        try:
            ensure_db(); app._db_inited = True
        except Exception as e:
            app.logger.error(f"DB init failed: {e}")

def get_or_create_pref(uid:int):
    p = Preference.query.filter_by(user_id=uid).first()
    if not p:
        p = Preference(user_id=uid)
        db.session.add(p); db.session.commit()
    return p

def add_month(d:date) -> date:
    y, m = d.year, d.month
    m += 1
    if m > 12: m = 1; y += 1
    day = min(d.day, 28)
    return date(y, m, day)

def fetch_rate(base, to="CNY"):
    try:
        base = (base or "CNY").upper(); to = (to or "CNY").upper()
        if base == to: return 1.0
        r = requests.get("https://api.exchangerate.host/latest", params={"base": base, "symbols": to}, timeout=10)
        return float(r.json()["rates"][to])
    except Exception:
        return 1.0

def post_webhook(url: str, text_msg: str):
    try:
        if not url: return
        if "feishu" in url:
            requests.post(url, json={"msg_type":"text", "content":{"text":text_msg}}, timeout=10)
        else:  # 企业微信
            requests.post(url, json={"msgtype":"text", "text":{"content":text_msg}}, timeout=10)
    except Exception:
        pass

# ------------------ Routes ------------------
@app.route("/")
def index():
    if current_user.is_authenticated: return redirect(url_for("dashboard"))
    return render_template("index.html")

@app.route("/register", methods=["GET","POST"])
def register():
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        if not email or not password:
            flash("请输入邮箱和密码。", "danger"); return redirect(url_for("register"))
        if User.query.filter_by(email=email).first():
            flash("该邮箱已注册，请直接登录。", "warning"); return redirect(url_for("login"))
        user = User(email=email); user.set_password(password)
        db.session.add(user); db.session.commit()
        default_account = Account(user_id=user.id, name="默认账户", initial_balance=0.0)
        db.session.add(default_account); db.session.commit()
        flash("注册成功，请登录。", "success"); return redirect(url_for("login"))
    return render_template("register.html")

@app.route("/login", methods=["GET","POST"])
def login():
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        user = User.query.filter_by(email=email).first()
        if user and user.check_password(password):
            login_user(user); flash("登录成功。", "success"); return redirect(url_for("dashboard"))
        flash("邮箱或密码错误。", "danger"); return redirect(url_for("login"))
    return render_template("login.html")

@app.route("/logout")
@login_required
def logout():
    logout_user(); flash("已退出登录。", "info"); return redirect(url_for("index"))

@app.route("/dashboard", methods=["GET","POST"])
@login_required
def dashboard():
    if request.method == "POST":
        try:
            d = request.form
            dt = datetime.strptime(d.get("date") or date.today().isoformat(), "%Y-%m-%d").date()
            direction = d.get("direction") or "支出"
            amount = float(d.get("amount") or 0); fee = float(d.get("fee") or 0)
            currency = (d.get("currency") or "CNY").upper()
            rate_to_cny = float(d.get("rate_to_cny") or 1.0)
            category = d.get("category") or "其他"; tags = d.get("tags") or ""; note = d.get("note") or ""
            account_id = d.get("account_id"); new_account_name = (d.get("new_account_name") or "").strip()
            account_obj = None
            if new_account_name:
                account_obj = Account(user_id=current_user.id, name=new_account_name, initial_balance=0.0)
                db.session.add(account_obj); db.session.flush()
            elif account_id and str(account_id).isdigit():
                account_obj = Account.query.filter_by(id=int(account_id), user_id=current_user.id).first()
            net_cny = compute_net_cny(direction, abs(amount), abs(fee), rate_to_cny)
            entry = Entry(user_id=current_user.id, date=dt, direction=direction, amount=abs(amount), fee=abs(fee),
                          currency=currency, rate_to_cny=rate_to_cny, account_id=account_obj.id if account_obj else None,
                          category=category, tags=tags, note=note, net_cny=net_cny)
            db.session.add(entry); db.session.commit()

            # Notifications
            pref = get_or_create_pref(current_user.id)
            today = date.today()
            today_pl_now = db.session.query(func.coalesce(func.sum(Entry.net_cny), 0.0)).filter(
                Entry.user_id==current_user.id, Entry.date==today).scalar() or 0.0
            if today_pl_now < float(pref.daily_loss_limit or -500.0):
                msg = f"[云朵账本] 今日净额 {today_pl_now:.2f} CNY，低于阈值。"
                post_webhook(pref.feishu_webhook, msg); post_webhook(pref.wecom_webhook, msg)

            flash("已记录。", "success"); return redirect(url_for("dashboard"))
        except Exception as e:
            db.session.rollback(); flash(f"保存失败：{e}", "danger")

    today = date.today()
    start_7 = today - timedelta(days=6)
    month_start = today.replace(day=1)

    def sum_range(start_dt: date, end_dt: date):
        q = db.session.query(func.coalesce(func.sum(Entry.net_cny), 0.0)).filter(
            Entry.user_id == current_user.id, Entry.date >= start_dt, Entry.date <= end_dt
        )
        return float(q.scalar() or 0.0)

    today_pl = sum_range(today, today)
    week_pl = sum_range(start_7, today)
    month_pl = sum_range(month_start, today)

    # last 30 days
    start_30 = today - timedelta(days=29)
    rows = db.session.query(Entry.date, func.sum(Entry.net_cny)).filter(
        Entry.user_id == current_user.id, Entry.date >= start_30, Entry.date <= today
    ).group_by(Entry.date).order_by(Entry.date.asc()).all()

    daily_map = {r[0]: float(r[1]) for r in rows}
    labels_30, values_30, cum_values = [], [], []
    running = 0.0
    for i in range(30):
        dt = start_30 + timedelta(days=i)
        labels_30.append(dt.strftime("%m-%d"))
        v = daily_map.get(dt, 0.0); values_30.append(round(v, 2)); running += v; cum_values.append(round(running, 2))

    # monthly
    engine = db.engine.url.drivername
    if engine.startswith("sqlite"):
        month_rows = db.session.query(func.strftime("%Y-%m", Entry.date), func.sum(Entry.net_cny)).filter(
            Entry.user_id==current_user.id).group_by(func.strftime("%Y-%m", Entry.date)).order_by(func.strftime("%Y-%m", Entry.date)).all()
    elif engine.startswith("postgresql"):
        month_rows = db.session.query(func.to_char(Entry.date, 'YYYY-MM'), func.sum(Entry.net_cny)).filter(
            Entry.user_id==current_user.id).group_by(func.to_char(Entry.date, 'YYYY-MM')).order_by(func.to_char(Entry.date, 'YYYY-MM')).all()
    else:
        month_rows = []
    month_labels = [r[0] for r in month_rows]
    month_values = [round(float(r[1] or 0.0), 2) for r in month_rows]

    pos_sum = case((Entry.net_cny > 0, Entry.net_cny), else_=0.0)
    cat_rows = db.session.query(Entry.category, func.sum(pos_sum)).filter(
        Entry.user_id == current_user.id).group_by(Entry.category).all()
    cat_labels = [r[0] or "未分类" for r in cat_rows]
    cat_values = [round(float(r[1] or 0.0), 2) for r in cat_rows]

    accounts = Account.query.filter_by(user_id=current_user.id).order_by(Account.name.asc()).all()

    # preferences & budgets & recurring
    pref = get_or_create_pref(current_user.id)
    daily_loss_limit = float(pref.daily_loss_limit or -500.0)
    loss_alert = today_pl < daily_loss_limit

    current_month = today.strftime("%Y-%m")
    budget_rows = Budget.query.filter_by(user_id=current_user.id, month=current_month).all()
    budgets = []
    if budget_rows:
        neg = case((Entry.net_cny < 0, -Entry.net_cny), else_=0.0)
        spent = dict(db.session.query(Entry.category, func.sum(neg)).filter(
            Entry.user_id==current_user.id, Entry.date>=month_start, Entry.date<=today
        ).group_by(Entry.category).all())
        for b in budget_rows:
            used = float(spent.get(b.category, 0.0) or 0.0)
            pct = 0 if not b.limit_cny or b.limit_cny<=0 else min(100, round(used / b.limit_cny * 100, 2))
            budgets.append({"category": b.category, "limit_cny": float(b.limit_cny or 0.0), "spent_abs": round(used,2), "pct": pct})

    recurring_due = db.session.query(func.count(Recurring.id)).filter(
        Recurring.user_id==current_user.id, Recurring.next_date <= today
    ).scalar() or 0

    return render_template("dashboard.html",
        today_pl=round(today_pl, 2), week_pl=round(week_pl, 2), month_pl=round(month_pl, 2),
        labels_30=labels_30, values_30=values_30, cum_values=cum_values,
        month_labels=month_labels, month_values=month_values,
        cat_labels=cat_labels, cat_values=cat_values,
        accounts=accounts, budgets=budgets, current_month=current_month,
        recurring_due=recurring_due, loss_alert=loss_alert, daily_loss_limit=daily_loss_limit
    )

@app.route("/entries")
@login_required
def entries():
    page = request.args.get("page", 1, type=int); per_page = 20
    q = db.select(Entry).filter_by(user_id=current_user.id)
    start_date = request.args.get("start_date"); end_date = request.args.get("end_date")
    keyword = request.args.get("kw"); direction = request.args.get("dir")
    if start_date: q = q.filter(Entry.date >= datetime.strptime(start_date, "%Y-%m-%d").date())
    if end_date: q = q.filter(Entry.date <= datetime.strptime(end_date, "%Y-%m-%d").date())
    if keyword:
        like = f"%{keyword}%"
        q = q.filter( (Entry.category.ilike(like)) | (Entry.tags.ilike(like)) | (Entry.note.ilike(like)) )
    if direction in ("收入","支出"): q = q.filter(Entry.direction == direction)
    q = q.order_by(Entry.date.desc(), Entry.id.desc())
    pagination = db.paginate(q, page=page, per_page=per_page, error_out=False)
    items = pagination.items
    page_sum = round(sum([e.net_cny for e in items]) if items else 0.0, 2)

    pref = get_or_create_pref(current_user.id)
    icons = json.loads(pref.category_icons or '{}')
    return render_template("entries.html", items=items, pagination=pagination, page_sum=page_sum,
                           params={k: v for k, v in request.args.items() if k != "page"}, pref_icons=icons)

@app.route("/entries/<int:entry_id>/delete", methods=["POST"])
@login_required
def delete_entry(entry_id):
    entry = Entry.query.filter_by(id=entry_id, user_id=current_user.id).first_or_404()
    db.session.delete(entry); db.session.commit()
    flash("已删除。", "info")
    return redirect(request.referrer or url_for("entries"))

@app.route("/accounts", methods=["GET","POST"])
@login_required
def accounts():
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        initial_balance = float(request.form.get("initial_balance") or 0.0)
        if not name: flash("账户名不能为空。", "danger")
        else:
            acct = Account(user_id=current_user.id, name=name, initial_balance=initial_balance)
            db.session.add(acct); db.session.commit()
            flash("账户已创建。", "success"); return redirect(url_for("accounts"))

    rows = db.session.query(Account, func.coalesce(func.sum(Entry.net_cny), 0.0).label("pl")).outerjoin(
        Entry, (Entry.account_id == Account.id) & (Entry.user_id == current_user.id)
    ).filter(Account.user_id == current_user.id).group_by(Account.id).order_by(Account.name.asc()).all()

    acct_info = []
    for acct, pl in rows:
        cur = round((acct.initial_balance or 0.0) + float(pl or 0.0), 2)
        acct_info.append({"id": acct.id, "name": acct.name, "initial_balance": round(acct.initial_balance or 0.0, 2),
                          "pl": round(float(pl or 0.0), 2), "current_balance": cur})
    return render_template("accounts.html", accounts=acct_info)

@app.route("/budgets", methods=["GET","POST"])
@login_required
def budgets():
    month = request.values.get("month") or date.today().strftime("%Y-%m")
    if request.method == "POST":
        category = (request.form.get("category") or "").strip() or "其他"
        limit_cny = float(request.form.get("limit_cny") or 0.0)
        row = Budget.query.filter_by(user_id=current_user.id, month=month, category=category).first()
        if not row:
            row = Budget(user_id=current_user.id, month=month, category=category, limit_cny=limit_cny)
            db.session.add(row)
        else:
            row.limit_cny = limit_cny
        db.session.commit(); flash("预算已保存。", "success"); return redirect(url_for("budgets", month=month))

    items = []
    rows = Budget.query.filter_by(user_id=current_user.id, month=month).order_by(Budget.category.asc()).all()
    if rows:
        y, m = [int(x) for x in month.split("-")]
        m_start = date(y, m, 1)
        m_end = (date(y+1,1,1) - timedelta(days=1)) if m == 12 else (date(y, m+1, 1) - timedelta(days=1))
        neg = case((Entry.net_cny < 0, -Entry.net_cny), else_=0.0)
        spent = dict(db.session.query(Entry.category, func.sum(neg)).filter(
            Entry.user_id==current_user.id, Entry.date>=m_start, Entry.date<=m_end
        ).group_by(Entry.category).all())
        for b in rows:
            used = float(spent.get(b.category, 0.0) or 0.0)
            pct = 0 if not b.limit_cny or b.limit_cny<=0 else min(100, round(used / b.limit_cny * 100, 2))
            items.append({"category": b.category, "limit_cny": float(b.limit_cny or 0.0), "spent_abs": round(used,2), "pct": pct})
    return render_template("budgets.html", month=month, items=items)

@app.route("/recurring", methods=["GET","POST"])
@login_required
def recurring():
    if request.method == "POST":
        d = request.form
        r = Recurring(
            user_id=current_user.id,
            direction=d.get("direction") or "支出",
            amount=abs(float(d.get("amount") or 0)),
            fee=abs(float(d.get("fee") or 0)),
            currency=(d.get("currency") or "CNY").upper(),
            rate_to_cny=float(d.get("rate_to_cny") or 1.0),
            account_id=int(d.get("account_id")) if d.get("account_id") else None,
            category=d.get("category") or "其他",
            tags=d.get("tags") or "",
            note=d.get("note") or "",
            every=d.get("every") or "monthly",
            next_date=datetime.strptime(d.get("next_date") or date.today().isoformat(), "%Y-%m-%d").date()
        )
        db.session.add(r); db.session.commit()
        flash("周期记录已创建。", "success"); return redirect(url_for("recurring"))
    items = Recurring.query.filter_by(user_id=current_user.id).order_by(Recurring.next_date.asc()).all()
    return render_template("recurring.html", items=items)

@app.route("/recurring/run", methods=["POST"])
@login_required
def run_recurring():
    today = date.today()
    rs = Recurring.query.filter_by(user_id=current_user.id).all()
    created = 0
    for r in rs:
        due = r.next_date
        while due and due <= today:
            net_cny = compute_net_cny(r.direction, r.amount, r.fee, r.rate_to_cny)
            e = Entry(user_id=current_user.id, date=due, direction=r.direction, amount=r.amount, fee=r.fee,
                      currency=r.currency, rate_to_cny=r.rate_to_cny, account_id=r.account_id,
                      category=r.category, tags=r.tags, note="[自动记账] " + (r.note or ""), net_cny=net_cny)
            db.session.add(e); created += 1
            if r.every == "daily": due = due + timedelta(days=1)
            elif r.every == "weekly": due = due + timedelta(weeks=1)
            else: due = add_month(due)
            r.next_date = due
    db.session.commit()
    flash(f"已入账 {created} 条周期记录。", "success")
    return redirect(url_for("recurring"))

@app.route("/settings", methods=["GET","POST"])
@login_required
def settings():
    pref = get_or_create_pref(current_user.id)
    if request.method == "POST":
        pref.base_currency = (request.form.get("base_currency") or "CNY").upper()
        try:
            pref.daily_loss_limit = float(request.form.get("daily_loss_limit") or -500.0)
        except Exception: pass
        pref.feishu_webhook = request.form.get('feishu_webhook') or None
        pref.wecom_webhook = request.form.get('wecom_webhook') or None
        val = request.form.get('category_icons') or '{}'
        try:
            json.loads(val); pref.category_icons = val
        except Exception:
            flash('分类图标 JSON 无法解析，已忽略。', 'warning')
        db.session.commit(); flash("设置已保存。", "success"); return redirect(url_for("settings"))
    return render_template("settings.html", pref=pref)

@app.route("/import", methods=["GET","POST"])
@login_required
def import_csv():
    result = None
    if request.method == "POST":
        file = request.files.get("file"); ok = skip = 0
        if file and file.filename:
            content = file.read().decode("utf-8-sig", errors="ignore")
            reader = csv.DictReader(io.StringIO(content))
            for row in reader:
                try:
                    dt = datetime.strptime((row.get("日期") or row.get("date") or row.get("Date")).strip(), "%Y-%m-%d").date()
                    direction = row.get("方向") or row.get("direction") or "支出"
                    amount = float(row.get("金额") or row.get("amount") or 0)
                    fee = float(row.get("手续费") or row.get("fee") or 0)
                    currency = (row.get("币种") or row.get("currency") or "CNY").upper()
                    rate_to_cny = float(row.get("汇率到CNY") or row.get("rate") or row.get("rate_to_cny") or 1)
                    category = row.get("类别") or row.get("category") or "其他"
                    tags = row.get("标签") or row.get("tags") or ""
                    note = row.get("备注") or row.get("note") or ""
                    acct_name = (row.get("账户") or row.get("account") or "").strip()
                    account_id = None
                    if acct_name:
                        acc = Account.query.filter_by(user_id=current_user.id, name=acct_name).first()
                        if not acc:
                            acc = Account(user_id=current_user.id, name=acct_name, initial_balance=0.0)
                            db.session.add(acc); db.session.flush()
                        account_id = acc.id
                    net_cny = compute_net_cny(direction, abs(amount), abs(fee), rate_to_cny)
                    e = Entry(user_id=current_user.id, date=dt, direction=direction, amount=abs(amount), fee=abs(fee),
                              currency=currency, rate_to_cny=rate_to_cny, account_id=account_id,
                              category=category, tags=tags, note=note, net_cny=net_cny)
                    db.session.add(e); ok += 1
                except Exception:
                    skip += 1
            db.session.commit()
        result = {"ok": ok, "skip": skip}
        flash(f"导入完成：成功 {ok} 条，跳过 {skip} 条。", "success")
    return render_template("import.html", result=result)

@app.route("/api/rate")
@login_required
def api_rate():
    base = request.args.get("base","USD"); to = request.args.get("to","CNY")
    return {"ok": True, "rate": fetch_rate(base, to)}

@app.route("/export")
@login_required
def export_csv():
    start_date = request.args.get("start_date"); end_date = request.args.get("end_date")
    q = Entry.query.filter_by(user_id=current_user.id)
    if start_date: q = q.filter(Entry.date >= datetime.strptime(start_date, "%Y-%m-%d").date())
    if end_date: q = q.filter(Entry.date <= datetime.strptime(end_date, "%Y-%m-%d").date())
    q = q.order_by(Entry.date.asc(), Entry.id.asc())

    output = []
    header = ["日期","方向","金额","手续费","币种","汇率到CNY","账户","类别","标签","备注","净额(CNY)"]
    output.append(header)
    for e in q.all():
        acct_name = e.account.name if e.account else ""
        output.append([e.date.isoformat(), e.direction, f"{e.amount:.2f}", f"{e.fee:.2f}", e.currency,
                       f"{e.rate_to_cny:.4f}", acct_name, e.category or "", e.tags or "", e.note or "",
                       f"{e.net_cny:.2f}"])
    buf = "\n".join([",".join(map(lambda x: f'"{x}"' if ("," in str(x) or '"' in str(x)) else str(x), row)) for row in output])
    filename = f"export_{date.today().isoformat()}.csv"
    return send_file(io.BytesIO(buf.encode("utf-8-sig")), mimetype="text/csv; charset=utf-8", as_attachment=True, download_name=filename)

@app.route("/reports/monthly")
@login_required
def monthly_report():
    ym = request.args.get("ym") or date.today().strftime("%Y-%m")
    y, m = [int(x) for x in ym.split("-")]
    start = date(y, m, 1)
    end = (date(y+1,1,1) - timedelta(days=1)) if m == 12 else (date(y, m+1, 1) - timedelta(days=1))

    rows = Entry.query.filter(Entry.user_id==current_user.id, Entry.date>=start, Entry.date<=end).order_by(Entry.date.asc()).all()
    income = sum([e.net_cny for e in rows if e.net_cny>0])
    expense = -sum([e.net_cny for e in rows if e.net_cny<0])
    total = income - expense
    neg = case((Entry.net_cny < 0, -Entry.net_cny), else_=0.0)
    by_cat = db.session.query(Entry.category, func.sum(neg)).filter(
        Entry.user_id==current_user.id, Entry.date>=start, Entry.date<=end
    ).group_by(Entry.category).order_by(func.sum(neg).desc()).all()

    # Generate PDF
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    buf = io.BytesIO(); c = canvas.Canvas(buf, pagesize=A4); W, H = A4
    def text(x,y,s,size=12): c.setFont("Helvetica", size); c.drawString(x, y, s)
    ycur = H-30*mm; text(20*mm,ycur,f"云朵账本 · 月度报表  {ym}",16); ycur-=10*mm
    text(20*mm,ycur,f"收入: {income:.2f}  支出: {expense:.2f}  净额: {total:.2f}",12); ycur-=8*mm
    text(20*mm,ycur,"分类支出：",12); ycur-=6*mm
    for cat, val in by_cat[:30]:
        text(25*mm,ycur,f"- {cat or '未分类'}: {float(val or 0):.2f}"); ycur-=6*mm
        if ycur < 20*mm: c.showPage(); ycur = H-20*mm
    c.showPage(); c.save()
    pdf = buf.getvalue(); buf.close()
    return send_file(io.BytesIO(pdf), mimetype="application/pdf", as_attachment=True, download_name=f"report_{ym}.pdf")

if __name__ == "__main__":
    ensure_db()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)), debug=True)
