import os
from secrets import compare_digest, token_urlsafe
from datetime import datetime, date, timedelta, timezone, time
from zoneinfo import ZoneInfo
from functools import wraps
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from flask import Flask, render_template, request, redirect, url_for, flash, abort, session
from flask_login import (
    LoginManager,
    UserMixin,
    login_user,
    login_required,
    logout_user,
    current_user,
)
from sqlalchemy import (
    create_engine,
    Column,
    Integer,
    JSON,
    String,
    DateTime,
    Boolean,
    ForeignKey,
    UniqueConstraint,
    select,
    desc,
    text,
    delete,
    inspect,
)
from sqlalchemy.orm import declarative_base, sessionmaker, relationship

# -----------------------------------------------------------------------------
# Config
# -----------------------------------------------------------------------------
APP_TZ = ZoneInfo("Europe/Lisbon")
WEEKDAYS = ("Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo")
DEFAULT_RATE_CENTS = 700


def utcnow():
    return datetime.now(timezone.utc)


def to_local(dt_utc: datetime) -> datetime | None:
    if dt_utc is None:
        return None
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    return dt_utc.astimezone(APP_TZ)


def parse_date(s: str) -> date | None:
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except Exception:
        return None


def parse_hhmm(s: str) -> tuple[int, int] | None:
    """
    Aceita HH:MM (24h). Retorna (hh, mm) ou None.
    """
    s = (s or "").strip()
    if not s:
        return None
    try:
        hh, mm = s.split(":")
        hh_i = int(hh)
        mm_i = int(mm)
        if not (0 <= hh_i <= 23 and 0 <= mm_i <= 59):
            return None
        return hh_i, mm_i
    except Exception:
        return None


def minutes_to_hhmm(total_minutes: int) -> str:
    sign = ""
    if total_minutes < 0:
        sign = "-"
        total_minutes = abs(total_minutes)
    h = total_minutes // 60
    m = total_minutes % 60
    return f"{sign}{h:02d}:{m:02d}"


def dt_range_utc_for_local_day(d: date):
    start_local = datetime.combine(d, time(0, 0), tzinfo=APP_TZ)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def local_dt_to_utc(d: date, hh: int, mm: int) -> datetime:
    dt_local = datetime(d.year, d.month, d.day, hh, mm, tzinfo=APP_TZ)
    return dt_local.astimezone(timezone.utc)


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def parse_lunch(v: str) -> int:
    try:
        x = int(v)
    except Exception:
        return 30
    if x not in (0, 30, 60):
        return 30
    return x


def parse_money(v: str) -> float:
    v = (v or "").strip().replace(",", ".")
    if not v:
        return 0.0
    try:
        return float(v)
    except Exception:
        return 0.0


def parse_month(v: str) -> date | None:
    """Aceita o valor YYYY-MM enviado pelo campo HTML type=month."""
    try:
        return datetime.strptime((v or "").strip(), "%Y-%m").date().replace(day=1)
    except Exception:
        return None


# -----------------------------------------------------------------------------
# Database
# -----------------------------------------------------------------------------
DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    DATABASE_URL = "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DATABASE_URL.startswith("postgresql://") and "+psycopg" not in DATABASE_URL:
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()

# -----------------------------------------------------------------------------
# Models
# -----------------------------------------------------------------------------
class AdminUser(Base, UserMixin):
    __tablename__ = "admin_users"
    id = Column(Integer, primary_key=True)
    username = Column(String(120), unique=True, nullable=False)
    password = Column(String(255), nullable=False)
    is_active = Column(Boolean, default=True)
    role = Column(String(20), default="admin")  # admin / kiosk


class Employee(Base):
    __tablename__ = "employees"
    id = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False, unique=True)
    daily_minutes = Column(Integer, default=480)    # 8h
    weekly_minutes = Column(Integer, default=2400)  # 40h
    active = Column(Boolean, default=True)           # Funcionária ativa/inativa

    punches = relationship("Punch", back_populates="employee", cascade="all, delete-orphan")
    adjustments = relationship("DailyAdjustment", back_populates="employee", cascade="all, delete-orphan")


class Punch(Base):
    __tablename__ = "punches"
    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False)
    kind = Column(String(10), nullable=False)  # IN / OUT
    at_utc = Column(DateTime(timezone=True), nullable=False, default=utcnow)

    employee = relationship("Employee", back_populates="punches")


class DailyAdjustment(Base):
    __tablename__ = "daily_adjustments"
    __table_args__ = (UniqueConstraint("employee_id", "day_local", name="uq_employee_day"),)

    id = Column(Integer, primary_key=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False)
    day_local = Column(String(10), nullable=False)  # YYYY-MM-DD
    lunch_minutes = Column(Integer, default=30)      # 0 / 30 / 60
    day_off = Column(Boolean, default=False)
    offday_paid = Column(Boolean, default=False)
    justified = Column(Boolean, default=False)
    absent = Column(Boolean, nullable=False, default=False, server_default=text("FALSE"))

    employee = relationship("Employee", back_populates="adjustments")


class WorkSchedule(Base):
    __tablename__ = "work_schedules"

    employee_id = Column(Integer, ForeignKey("employees.id"), primary_key=True)
    effective_week = Column(String(10), primary_key=True)
    day_minutes = Column(JSON, nullable=False)
    rate_cents = Column(Integer, nullable=False)


class PayrollWeek(Base):
    __tablename__ = "payroll_weeks"

    employee_id = Column(Integer, ForeignKey("employees.id"), primary_key=True)
    week = Column(String(10), primary_key=True)
    swap_from = Column(Integer, nullable=True)
    swap_to = Column(Integer, nullable=True)
    carry_missing = Column(Boolean, nullable=False, default=False)
    closed = Column(Boolean, nullable=False, default=False)
    balance_after = Column(Integer, nullable=True)
    settings_at_close = Column(JSON, nullable=True)


# -----------------------------------------------------------------------------
# Schema upgrade (sem Alembic)
# -----------------------------------------------------------------------------
def ensure_schema_upgrades():
    inspector = inspect(engine)

    admin_cols = {c["name"] for c in inspector.get_columns("admin_users")}
    if "role" not in admin_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE admin_users ADD COLUMN role VARCHAR(20) DEFAULT 'admin';"))
            conn.execute(text("UPDATE admin_users SET role='admin' WHERE role IS NULL;"))

    daily_adjustment_cols = {c["name"] for c in inspector.get_columns("daily_adjustments")}
    if "offday_paid" not in daily_adjustment_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE daily_adjustments ADD COLUMN offday_paid BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("UPDATE daily_adjustments SET offday_paid = FALSE WHERE offday_paid IS NULL;"))

    if "justified" not in daily_adjustment_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE daily_adjustments ADD COLUMN justified BOOLEAN DEFAULT FALSE;"))
            conn.execute(text("UPDATE daily_adjustments SET justified = FALSE WHERE justified IS NULL;"))

    if "absent" not in daily_adjustment_cols:
        with engine.begin() as conn:
            conditional = "IF NOT EXISTS " if engine.dialect.name == "postgresql" else ""
            conn.execute(text(f"ALTER TABLE daily_adjustments ADD COLUMN {conditional}absent BOOLEAN NOT NULL DEFAULT FALSE;"))

    employee_cols = {c["name"] for c in inspector.get_columns("employees")}
    if "active" not in employee_cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE employees ADD COLUMN active BOOLEAN DEFAULT TRUE;"))
            conn.execute(text("UPDATE employees SET active = TRUE WHERE active IS NULL;"))
            # Sueli fica inativa por padrão após a migração, sem apagar histórico.
            conn.execute(text("UPDATE employees SET active = FALSE WHERE name = 'Sueli';"))


def ensure_db():
    Base.metadata.create_all(engine)
    ensure_schema_upgrades()


def seed_default_users_and_employees():
    admin_user = os.environ.get("ADMIN_USER", "admin")
    admin_pass = os.environ.get("ADMIN_PASS", "admin123")

    kiosk_user = os.environ.get("KIOSK_USER", "tablet")
    kiosk_pass = os.environ.get("KIOSK_PASS", "tablet123")

    default_employees = ["Luziane", "Marly", "Regina", "Sueli"]

    db = SessionLocal()
    try:
        u_admin = db.execute(select(AdminUser).where(AdminUser.username == admin_user)).scalar_one_or_none()
        if not u_admin:
            db.add(AdminUser(username=admin_user, password=admin_pass, is_active=True, role="admin"))
        else:
            if not u_admin.role:
                u_admin.role = "admin"

        u_kiosk = db.execute(select(AdminUser).where(AdminUser.username == kiosk_user)).scalar_one_or_none()
        if not u_kiosk:
            db.add(AdminUser(username=kiosk_user, password=kiosk_pass, is_active=True, role="kiosk"))
        else:
            if not u_kiosk.role:
                u_kiosk.role = "kiosk"

        for n in default_employees:
            e = db.execute(select(Employee).where(Employee.name == n)).scalar_one_or_none()
            if not e:
                if n == "Regina":
                    db.add(Employee(name=n, daily_minutes=480, weekly_minutes=2250, active=True))
                else:
                    db.add(Employee(name=n, daily_minutes=480, weekly_minutes=2400, active=(n != "Sueli")))
        # Josi: 39h30 semanais na criação do cadastro.
        josi = db.execute(select(Employee).where(Employee.name == "Josi")).scalar_one_or_none()
        if not josi:
            db.add(Employee(name="Josi", daily_minutes=480, weekly_minutes=2370, active=True))

        db.commit()
    finally:
        db.close()


# -----------------------------------------------------------------------------
# Flask app
# -----------------------------------------------------------------------------
app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-key-change-me")
app.config["REMEMBER_COOKIE_DURATION"] = timedelta(days=30)

ensure_db()
seed_default_users_and_employees()

login_manager = LoginManager()
login_manager.login_view = "login"
login_manager.init_app(app)


@login_manager.user_loader
def load_user(user_id):
    db = SessionLocal()
    try:
        return db.get(AdminUser, int(user_id))
    finally:
        db.close()


# -----------------------------------------------------------------------------
# Auth helpers
# -----------------------------------------------------------------------------
def role_required(*roles):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not current_user.is_authenticated:
                return login_manager.unauthorized()
            user_role = getattr(current_user, "role", "admin") or "admin"
            if user_role not in roles:
                abort(403)
            return fn(*args, **kwargs)
        return wrapper
    return decorator


# -----------------------------------------------------------------------------
# Core helpers
# -----------------------------------------------------------------------------
def get_last_punch(db, emp_id: int) -> Punch | None:
    return db.execute(
        select(Punch).where(Punch.employee_id == emp_id).order_by(desc(Punch.at_utc)).limit(1)
    ).scalar_one_or_none()


def can_punch_in(last: Punch | None) -> bool:
    return (last is None) or (last.kind == "OUT")


def can_punch_out(last: Punch | None) -> bool:
    return (last is not None) and (last.kind == "IN")


def get_or_create_adjustment(db, emp_id: int, day_local: date) -> DailyAdjustment:
    key = day_local.strftime("%Y-%m-%d")
    adj = db.execute(
        select(DailyAdjustment)
        .where(DailyAdjustment.employee_id == emp_id)
        .where(DailyAdjustment.day_local == key)
    ).scalar_one_or_none()
    if adj:
        return adj
    adj = DailyAdjustment(
        employee_id=emp_id,
        day_local=key,
        lunch_minutes=30,
        day_off=False,
        offday_paid=False,
        justified=False,
    )
    db.add(adj)
    db.flush()
    return adj


def worked_minutes_gross_in_range(db, emp_id: int, start_utc: datetime, end_utc: datetime) -> int:
    return gross_minutes_from_punches(punches_in_range(db, emp_id, start_utc, end_utc))


def punches_in_range(db, emp_id, start_utc, end_utc):
    return db.execute(
        select(Punch)
        .where(Punch.employee_id == emp_id)
        .where(Punch.at_utc >= start_utc)
        .where(Punch.at_utc < end_utc)
        .order_by(Punch.at_utc.asc())
    ).scalars().all()


def gross_minutes_from_punches(punches):
    total = 0
    current_in = None
    for p in punches:
        if p.kind == "IN":
            current_in = p.at_utc
        elif p.kind == "OUT":
            if current_in is not None and p.at_utc > current_in:
                total += int((p.at_utc - current_in).total_seconds() // 60)
            current_in = None
    return total


def worked_minutes_gross_for_day(db, emp_id: int, d_local: date) -> int:
    s_utc, e_utc = dt_range_utc_for_local_day(d_local)
    return worked_minutes_gross_in_range(db, emp_id, s_utc, e_utc)


def net_minutes_for_day(gross_minutes: int, lunch_minutes: int) -> int:
    return max(0, gross_minutes - max(0, lunch_minutes))


def employee_workdays(employee: Employee) -> set[int]:
    """
    Dias normais de trabalho por funcionária.
    Python: segunda=0, terça=1, quarta=2, quinta=3, sexta=4, sábado=5, domingo=6.
    """
    name = (employee.name or "").strip().lower()

    schedules = {
        "marly": {0, 1, 2, 3, 4},          # segunda a sexta
        "marli": {0, 1, 2, 3, 4},          # proteção se escreverem Marli
        "luziane": {1, 2, 3, 4, 5},        # terça a sábado
        "regina": {0, 1, 2, 5, 6},
        "josi": {0, 1, 2, 5, 6},         # seg, ter, qua, sáb e dom
        "suely": {6, 0, 1, 2, 3},          # domingo a quinta
        "sueli": {6, 0, 1, 2, 3},          # proteção para o nome já cadastrado
    }

    # Padrão para funcionárias sem regra específica: segunda a sexta.
    return schedules.get(name, {0, 1, 2, 3, 4})


def is_regular_workday(employee: Employee, d_local: date) -> bool:
    return d_local.weekday() in employee_workdays(employee)


def expected_minutes_for_day(employee: Employee, day_off_flag: bool, d_local: date | None = None) -> int:
    """
    Minutos esperados por dia.

    Regina:
    - segunda, terça e quarta: 8h
    - quinta e sexta: descanso
    - sábado: 9h30
    - domingo: 4h
    Total semanal: 37h30.

    Para as demais funcionárias, usa daily_minutes nos dias normais da escala.
    """
    if day_off_flag:
        return 0

    if d_local is not None:
        name = (employee.name or "").strip().lower()
        if name == "josi":
            josi_schedule = {
                0: 480,  # segunda
                1: 480,  # terça
                2: 480,  # quarta
                3: 0,    # quinta: folga
                4: 0,    # sexta: folga
                5: 480,  # sábado
                6: 450,  # domingo: 09:30-18:00 menos 60min almoço
            }
            return josi_schedule.get(d_local.weekday(), 0)

        if name == "regina":
            regina_schedule = {
                0: 480,  # segunda: 8h
                1: 480,  # terça: 8h
                2: 480,  # quarta: 8h
                3: 0,    # quinta: descanso
                4: 0,    # sexta: descanso
                5: 570,  # sábado: 9h30
                6: 240,  # domingo: 4h
            }
            return regina_schedule.get(d_local.weekday(), 0)

        if not is_regular_workday(employee, d_local):
            return 0

    return int(employee.daily_minutes or 0)


def expected_minutes_for_week(employee: Employee) -> int:
    weekly = int(employee.weekly_minutes or 0)
    if weekly <= 0:
        return 0
    return weekly


def calculate_week_minutes(db, employee: Employee, ws: date, we: date) -> dict:
    """
    Regra:
    - Cada funcionária tem dias normais de trabalho:
      * Marly/Marli: segunda a sexta
      * Luziane: terça a sábado
      * Suely/Sueli: domingo a quinta
    - Se marcar Folga em um dia que normalmente seria de trabalho
      (ex.: feriado numa quarta para a Marly), o dia continua contando
      como 8h para a meta semanal e as horas realmente trabalhadas
      entram como extra.
    - Se marcar Folga em um dia que já é folga normal da funcionária
      (ex.: sábado para a Marly), não adiciona 8h na meta; somente
      o trabalhado entra como extra.
    - Se marcar Pago?, essas horas de folga ficam registradas como
      já pagas e saem do total a pagar.
    - Se marcar Justificado?, em dia normal de trabalho, o dia conta
      como 8h para a meta, mas não gera hora extra.
    - Em dias normais sem Folga marcada, só paga extra se o total
      normal/creditado passar de 40h.
    """
    weekly_target = int(employee.weekly_minutes or 0)

    total_worked_minutes = 0
    normal_minutes = 0
    unpaid_offday_extra_minutes = 0
    paid_offday_extra_minutes = 0
    daily_extra_minutes = 0

    d = ws
    while d <= we:
        adj = get_or_create_adjustment(db, employee.id, d)
        gross_d = worked_minutes_gross_for_day(db, employee.id, d)
        lunch_d = int(adj.lunch_minutes or 0) if gross_d > 0 else 0
        net_d = net_minutes_for_day(gross_d, lunch_d)
        regular_workday = is_regular_workday(employee, d)
        expected_d = expected_minutes_for_day(employee, False, d)

        if bool(adj.justified):
            # Falta/saída justificada (médico, exame, ausência abonada):
            # em dia normal de trabalho, credita o dia para a meta,
            # mas não gera hora extra nem desconto.
            if regular_workday:
                normal_minutes += expected_d
                total_worked_minutes += expected_d

        elif bool(adj.day_off):
            # Feriado/folga marcada em dia normal de trabalho:
            # mantém o crédito do dia para não descontar da meta semanal.
            if regular_workday:
                normal_minutes += expected_d
                total_worked_minutes += expected_d

            # O que foi trabalhado na folga é extra.
            if bool(adj.offday_paid):
                paid_offday_extra_minutes += net_d
            else:
                unpaid_offday_extra_minutes += net_d
                total_worked_minutes += net_d
        else:
            if regular_workday:
                if (employee.name or "").strip().lower() == "josi":
                    # Para Josi, excesso diário é extra mesmo se a semana não passar da meta.
                    normal_minutes += min(net_d, expected_d)
                    daily_extra_minutes += max(0, net_d - expected_d)
                else:
                    normal_minutes += net_d
                total_worked_minutes += net_d
            else:
                # Dia fora da escala, mesmo sem marcar Folga, não entra na meta.
                # Trata como extra pendente para evitar perder pagamento por esquecimento.
                unpaid_offday_extra_minutes += net_d
                total_worked_minutes += net_d

        d += timedelta(days=1)

    if weekly_target > 0:
        extra_from_normal_days = max(0, normal_minutes - weekly_target)
        missing_minutes = max(0, weekly_target - normal_minutes)
    else:
        extra_from_normal_days = 0
        missing_minutes = 0

    total_extra_minutes = unpaid_offday_extra_minutes + extra_from_normal_days + daily_extra_minutes

    return {
        "total_worked_minutes": total_worked_minutes,
        "weekly_target": weekly_target,
        "normal_minutes": normal_minutes,
        "unpaid_offday_extra_minutes": unpaid_offday_extra_minutes,
        "paid_offday_extra_minutes": paid_offday_extra_minutes,
        "extra_from_normal_days": extra_from_normal_days + daily_extra_minutes,
        "missing_minutes": missing_minutes,
        "total_extra_minutes": total_extra_minutes,
    }


def get_day_first_in_and_last_out(db, emp_id: int, d_local: date) -> tuple[datetime | None, datetime | None]:
    s_utc, e_utc = dt_range_utc_for_local_day(d_local)
    return day_punch_bounds(punches_in_range(db, emp_id, s_utc, e_utc))


def day_punch_bounds(punches):
    first_in = None
    last_out = None
    for p in punches:
        if p.kind == "IN" and first_in is None:
            first_in = p.at_utc
        if p.kind == "OUT":
            last_out = p.at_utc
    return first_in, last_out


def replace_day_punches(db, emp_id: int, d_local: date, entry_hhmm: str, exit_hhmm: str):
    s_utc, e_utc = dt_range_utc_for_local_day(d_local)

    db.execute(
        delete(Punch)
        .where(Punch.employee_id == emp_id)
        .where(Punch.at_utc >= s_utc)
        .where(Punch.at_utc < e_utc)
    )

    ent = parse_hhmm(entry_hhmm)
    exi = parse_hhmm(exit_hhmm)

    if ent is None and exi is None:
        return

    if ent is not None:
        in_utc = local_dt_to_utc(d_local, ent[0], ent[1])
        db.add(Punch(employee_id=emp_id, kind="IN", at_utc=in_utc))

    if ent is not None and exi is not None:
        out_utc = local_dt_to_utc(d_local, exi[0], exi[1])
        if out_utc > local_dt_to_utc(d_local, ent[0], ent[1]):
            db.add(Punch(employee_id=emp_id, kind="OUT", at_utc=out_utc))


# -----------------------------------------------------------------------------
# Routes
# -----------------------------------------------------------------------------
@app.get("/health")
def health():
    return {"ok": True}


@app.get("/setup")
def setup():
    ensure_db()
    seed_default_users_and_employees()
    return {
        "ok": True,
        "message": "DB pronta. Use /login (admin) ou /kiosk (tablet).",
        "admin_user_env": "ADMIN_USER (default admin)",
        "admin_pass_env": "ADMIN_PASS (default admin123)",
        "kiosk_user_env": "KIOSK_USER (default tablet)",
        "kiosk_pass_env": "KIOSK_PASS (default tablet123)",
    }


@app.get("/login")
def login():
    return render_template("login.html")


@app.post("/login")
def login_post():
    username = (request.form.get("username") or "").strip()
    password = (request.form.get("password") or "").strip()

    db = SessionLocal()
    try:
        u = db.execute(select(AdminUser).where(AdminUser.username == username)).scalar_one_or_none()
        if not u or u.password != password or not u.is_active:
            flash("Login inválido", "error")
            return redirect(url_for("login"))
        login_user(u, remember=True)
        if u.role == "kiosk":
            return redirect(url_for("kiosk"))
        return redirect(url_for("dashboard"))
    finally:
        db.close()


@app.get("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("login"))


# ---------------- KIOSK ----------------
def punch_local_date(punch: Punch | None) -> date | None:
    if not punch:
        return None
    local = to_local(punch.at_utc)
    return local.date() if local else None


def get_today_open_in(db, emp_id: int, today_local: date) -> Punch | None:
    """
    Retorna uma entrada aberta de HOJE, se existir.
    Entradas abertas de dias anteriores não bloqueiam o lançamento de hoje.
    """
    s_utc, e_utc = dt_range_utc_for_local_day(today_local)
    punches = db.execute(
        select(Punch)
        .where(Punch.employee_id == emp_id)
        .where(Punch.at_utc >= s_utc)
        .where(Punch.at_utc < e_utc)
        .order_by(Punch.at_utc.asc())
    ).scalars().all()

    current_in = None
    for p in punches:
        if p.kind == "IN":
            current_in = p
        elif p.kind == "OUT" and current_in is not None:
            current_in = None
    return current_in


@app.get("/kiosk")
@login_required
@role_required("kiosk")
def kiosk():
    """
    Tela principal do tablet:
    mostra somente os nomes das costureiras em cards grandes.
    """
    db = SessionLocal()
    try:
        employees = db.execute(
            select(Employee)
            .where(Employee.active == True)
            .order_by(Employee.name.asc())
        ).scalars().all()
        today_local = datetime.now(APP_TZ).date()

        items = []
        for e in employees:
            first_in, last_out = get_day_first_in_and_last_out(db, e.id, today_local)
            open_today = get_today_open_in(db, e.id, today_local)
            last = get_last_punch(db, e.id)

            items.append({
                "id": e.id,
                "name": e.name,
                "today_in": to_local(first_in) if first_in else None,
                "today_out": to_local(last_out) if last_out else None,
                "open_today": bool(open_today),
                "last_kind": last.kind if last else None,
                "last_at_local": to_local(last.at_utc) if last else None,
            })

        return render_template("kiosk.html", items=items, today_local=today_local)
    finally:
        db.close()


@app.get("/kiosk/employee/<int:emp_id>")
@login_required
@role_required("kiosk")
def kiosk_employee(emp_id: int):
    """
    Tela individual da costureira.
    Mostra somente o botão correto: Entrada ou Saída.
    Se houve entrada aberta em dia anterior, exibe um aviso, mas não bloqueia nova entrada.
    """
    db = SessionLocal()
    try:
        emp = db.get(Employee, emp_id)
        if not emp or not bool(emp.active):
            flash("Funcionária não encontrada ou inativa", "error")
            return redirect(url_for("kiosk"))

        today_local = datetime.now(APP_TZ).date()
        now_local = datetime.now(APP_TZ)

        first_in, last_out = get_day_first_in_and_last_out(db, emp_id, today_local)
        open_today = get_today_open_in(db, emp_id, today_local)
        last = get_last_punch(db, emp_id)

        old_open_punch = None
        if last and last.kind == "IN":
            last_day = punch_local_date(last)
            if last_day and last_day < today_local:
                old_open_punch = last

        # Regra visual:
        # - Se há entrada aberta hoje, mostra apenas SAÍDA.
        # - Caso contrário, mostra apenas ENTRADA, mesmo que tenha esquecido saída ontem.
        action_kind = "OUT" if open_today else "IN"
        action_label = "Registrar Saída" if action_kind == "OUT" else "Registrar Entrada"

        return render_template(
            "kiosk_employee.html",
            employee=emp,
            today_local=today_local,
            now_local=now_local,
            today_in=to_local(first_in) if first_in else None,
            today_out=to_local(last_out) if last_out else None,
            open_today=to_local(open_today.at_utc) if open_today else None,
            old_open=to_local(old_open_punch.at_utc) if old_open_punch else None,
            action_kind=action_kind,
            action_label=action_label,
        )
    finally:
        db.close()


@app.post("/kiosk/employee/<int:emp_id>/prepare/<kind>")
@login_required
@role_required("kiosk")
def kiosk_prepare_punch(emp_id: int, kind: str):
    """
    Tela de confirmação antes de gravar o ponto.
    Mostra dia e horário para a costureira confirmar.
    """
    kind = kind.upper()
    if kind not in ("IN", "OUT"):
        flash("Tipo inválido", "error")
        return redirect(url_for("kiosk"))

    db = SessionLocal()
    try:
        emp = db.get(Employee, emp_id)
        if not emp or not bool(emp.active):
            flash("Funcionária não encontrada ou inativa", "error")
            return redirect(url_for("kiosk"))

        today_local = datetime.now(APP_TZ).date()
        now_local = datetime.now(APP_TZ)
        open_today = get_today_open_in(db, emp_id, today_local)

        # Segurança para evitar ação errada.
        if kind == "OUT" and not open_today:
            flash("Não existe entrada aberta hoje para registrar saída.", "error")
            return redirect(url_for("kiosk_employee", emp_id=emp_id))

        if kind == "IN" and open_today:
            flash("Já existe uma entrada aberta hoje. Registre a saída.", "error")
            return redirect(url_for("kiosk_employee", emp_id=emp_id))

        adj = get_or_create_adjustment(db, emp_id, today_local)
        lunch_minutes = int(adj.lunch_minutes or 30)
        if lunch_minutes not in (30, 60):
            lunch_minutes = 30

        return render_template(
            "kiosk_confirm.html",
            employee=emp,
            kind=kind,
            label="Entrada" if kind == "IN" else "Saída",
            today_local=today_local,
            now_local=now_local,
            lunch_minutes=lunch_minutes,
        )
    finally:
        db.close()


@app.post("/kiosk/employee/<int:emp_id>/confirm/<kind>")
@login_required
@role_required("kiosk")
def kiosk_confirm_punch(emp_id: int, kind: str):
    """
    Grava o ponto após confirmação.
    """
    kind = kind.upper()
    if kind not in ("IN", "OUT"):
        flash("Tipo inválido", "error")
        return redirect(url_for("kiosk"))

    db = SessionLocal()
    try:
        emp = db.get(Employee, emp_id)
        if not emp or not bool(emp.active):
            flash("Funcionária não encontrada ou inativa", "error")
            return redirect(url_for("kiosk"))

        today_local = datetime.now(APP_TZ).date()
        open_today = get_today_open_in(db, emp_id, today_local)

        if kind == "IN" and open_today:
            flash("Já existe uma entrada aberta hoje. Registre a saída.", "error")
            return redirect(url_for("kiosk_employee", emp_id=emp_id))

        if kind == "OUT" and not open_today:
            flash("Não existe entrada aberta hoje para registrar saída.", "error")
            return redirect(url_for("kiosk_employee", emp_id=emp_id))

        if kind == "OUT":
            lunch = (request.form.get("lunch_minutes") or "30").strip()
            adj = get_or_create_adjustment(db, emp_id, today_local)
            adj.lunch_minutes = parse_lunch(lunch)

        db.add(Punch(employee_id=emp_id, kind=kind, at_utc=utcnow()))
        db.commit()

        if kind == "OUT":
            flash(f"Saída registrada para {emp.name}. Almoço: {minutes_to_hhmm(adj.lunch_minutes)}.", "success")
        else:
            flash(f"Entrada registrada para {emp.name}.", "success")
        return redirect(url_for("kiosk"))
    finally:
        db.close()


# Rotas antigas mantidas para compatibilidade com links antigos.
@app.post("/kiosk/punch/<int:emp_id>/<kind>")
@login_required
@role_required("kiosk")
def kiosk_punch(emp_id: int, kind: str):
    return redirect(url_for("kiosk_employee", emp_id=emp_id))


@app.post("/kiosk/adjust/<int:emp_id>")
@login_required
@role_required("kiosk")
def kiosk_adjust(emp_id: int):
    # Ajustes de almoço/folga ficam no admin/semana. No tablet, mantemos a tela simples.
    return redirect(url_for("kiosk_employee", emp_id=emp_id))


# ---------------- ADMIN ----------------
@app.get("/")
@login_required
@role_required("admin")
def dashboard():
    db = SessionLocal()
    try:
        employees = db.execute(
            select(Employee)
            .where(Employee.active == True)
            .order_by(Employee.name.asc())
        ).scalars().all()
        today_local = datetime.now(APP_TZ).date()

        start_today_utc, end_today_utc = dt_range_utc_for_local_day(today_local)
        start_week = week_start(today_local)
        end_week = start_week + timedelta(days=6)

        status = []
        for e in employees:
            last = get_last_punch(db, e.id)
            adj = get_or_create_adjustment(db, e.id, today_local)
            first_in, last_out = get_day_first_in_and_last_out(db, e.id, today_local)

            gross_today = worked_minutes_gross_in_range(db, e.id, start_today_utc, end_today_utc)
            lunch_today = int(adj.lunch_minutes or 0) if gross_today > 0 else 0
            net_today = net_minutes_for_day(gross_today, lunch_today)

            expected_today = expected_minutes_for_day(e, bool(adj.day_off), today_local)
            day_balance = net_today - expected_today
            day_extra = max(0, day_balance)
            day_missing = max(0, expected_today - net_today)

            week_calc = calculate_week_minutes(db, e, start_week, end_week)

            net_week = week_calc["total_worked_minutes"]
            expected_week = week_calc["weekly_target"]
            week_remaining = week_calc["missing_minutes"]
            week_extra = week_calc["total_extra_minutes"]

            status.append(
                {
                    "id": e.id,
                    "name": e.name,
                    "daily_minutes": e.daily_minutes,
                    "weekly_minutes": e.weekly_minutes,
                    "last_kind": last.kind if last else None,
                    "last_at_local": to_local(last.at_utc) if last else None,
                    "can_in": can_punch_in(last),
                    "can_out": can_punch_out(last),
                    "today_in": to_local(first_in) if first_in else None,
                    "today_out": to_local(last_out) if last_out else None,
                    "lunch_minutes": int(adj.lunch_minutes or 0),
                    "day_off": bool(adj.day_off),

                    "gross_today": minutes_to_hhmm(gross_today),
                    "today_worked": minutes_to_hhmm(net_today),
                    "today_expected": minutes_to_hhmm(expected_today),
                    "today_missing": minutes_to_hhmm(day_missing),
                    "today_extra": minutes_to_hhmm(day_extra),

                    "week_accumulated": minutes_to_hhmm(net_week),
                    "week_expected": minutes_to_hhmm(expected_week),
                    "week_remaining": minutes_to_hhmm(week_remaining),
                    "week_extra": minutes_to_hhmm(week_extra),
                    "week_offday_extra": minutes_to_hhmm(week_calc["unpaid_offday_extra_minutes"]),
                    "week_paid_offday_extra": minutes_to_hhmm(week_calc["paid_offday_extra_minutes"]),
                    "week_normal_extra": minutes_to_hhmm(week_calc["extra_from_normal_days"]),

                    # compatibilidade
                    "net_today": minutes_to_hhmm(net_today),
                    "expected_today": minutes_to_hhmm(expected_today),
                    "balance_today": minutes_to_hhmm(day_balance),
                    "net_week": minutes_to_hhmm(net_week),
                    "expected_week": minutes_to_hhmm(expected_week),
                    "week_balance": minutes_to_hhmm(week_extra),
                }
            )

        db.commit()
        return render_template(
            "dashboard.html",
            status=status,
            today_local=today_local,
            start_week=start_week,
            end_week=end_week,
        )
    finally:
        db.close()


@app.post("/punch/<int:emp_id>/<kind>")
@login_required
@role_required("admin")
def punch(emp_id: int, kind: str):
    kind = kind.upper()
    if kind not in ("IN", "OUT"):
        flash("Tipo inválido", "error")
        return redirect(url_for("dashboard"))

    db = SessionLocal()
    try:
        emp = db.get(Employee, emp_id)
        if not emp:
            flash("Funcionária não encontrada", "error")
            return redirect(url_for("dashboard"))

        last = get_last_punch(db, emp_id)

        if kind == "IN" and not can_punch_in(last):
            flash("Já existe uma entrada em aberto (falta saída).", "error")
            return redirect(url_for("dashboard"))

        if kind == "OUT" and not can_punch_out(last):
            flash("Não existe entrada para fechar (faça entrada primeiro).", "error")
            return redirect(url_for("dashboard"))

        db.add(Punch(employee_id=emp_id, kind=kind, at_utc=utcnow()))
        db.commit()
        flash(f"Marcado {('ENTRADA' if kind=='IN' else 'SAÍDA')} para {emp.name}", "success")
        return redirect(url_for("dashboard"))
    finally:
        db.close()


@app.post("/adjustments/today/<int:emp_id>")
@login_required
@role_required("admin")
def set_today_adjustments(emp_id: int):
    today_local = datetime.now(APP_TZ).date()
    lunch = (request.form.get("lunch_minutes") or "").strip()
    day_off = request.form.get("day_off") == "on"

    db = SessionLocal()
    try:
        emp = db.get(Employee, emp_id)
        if not emp:
            flash("Funcionária não encontrada", "error")
            return redirect(url_for("dashboard"))

        adj = get_or_create_adjustment(db, emp_id, today_local)
        adj.lunch_minutes = parse_lunch(lunch)
        adj.day_off = bool(day_off)

        db.commit()
        flash(f"Ajustes de hoje salvos para {emp.name}.", "success")
        return redirect(url_for("dashboard"))
    finally:
        db.close()


def time_admin_token():
    if "time_admin_token" not in session:
        session["time_admin_token"] = token_urlsafe(32)
    return session["time_admin_token"]


def require_time_admin_token():
    token = session.get("time_admin_token")
    submitted = request.form.get("time_admin_token", "")
    if not token or not compare_digest(token.encode(), submitted.encode()):
        abort(400)


@app.get("/employees")
@login_required
@role_required("admin")
def employees():
    db = SessionLocal()
    try:
        emps = db.execute(select(Employee).order_by(Employee.name.asc())).scalars().all()
        today = datetime.now(APP_TZ).date()
        edit_week = week_start(parse_date(request.args.get("effective_week")) or today)
        return render_template(
            "employees.html", employees=emps, weekdays=WEEKDAYS, edit_week=edit_week,
            schedules={emp.id: payroll_settings(db, emp, edit_week) for emp in emps},
            rate_input=rate_input, time_admin_token=time_admin_token(),
        )
    finally:
        db.close()


@app.post("/employees/update/<int:emp_id>")
@login_required
@role_required("admin")
def employees_update(emp_id: int):
    name = (request.form.get("name") or "").strip()
    daily = (request.form.get("daily_minutes") or "").strip()
    weekly = (request.form.get("weekly_minutes") or "").strip()
    active = request.form.get("active") == "on"

    def to_int(v, fallback):
        try:
            return int(v)
        except Exception:
            return fallback

    db = SessionLocal()
    try:
        emp = db.get(Employee, emp_id)
        if not emp:
            flash("Funcionária não encontrada", "error")
            return redirect(url_for("employees"))

        if name:
            emp.name = name

        emp.daily_minutes = to_int(daily, emp.daily_minutes)
        emp.weekly_minutes = to_int(weekly, emp.weekly_minutes)
        emp.active = bool(active)

        db.commit()
        flash("Funcionária atualizada.", "success")
        return redirect(url_for("employees"))
    finally:
        db.close()


@app.post("/employees/<int:emp_id>/schedule")
@login_required
@role_required("admin")
def employees_schedule(emp_id):
    require_time_admin_token()
    ws = parse_date(request.form.get("effective_week"))
    if not ws or ws.weekday() != 0:
        flash("Escolha uma segunda-feira para iniciar a vigência.", "error")
        return redirect(url_for("employees"))
    back = url_for("employees", effective_week=ws)

    try:
        rate = Decimal(request.form.get("extra_rate", "").strip().replace(",", "."))
        if not rate.is_finite() or not (0 <= rate <= 9999) or rate != rate.quantize(Decimal("0.01")):
            raise ValueError
        rate_cents = int(rate * 100)
        minutes = [int(request.form.get(f"minutes_{i}", "")) if f"workday_{i}" in request.form else 0
                   for i in range(7)]
        if any(f"workday_{i}" in request.form and not 1 <= m <= 1440 for i, m in enumerate(minutes)):
            raise ValueError
    except (InvalidOperation, ValueError):
        flash("Informe um valor válido em euros e uma carga de 1 a 1440 minutos por dia marcado.", "error")
        return redirect(back)

    with SessionLocal() as db:
        emp = db.get(Employee, emp_id, with_for_update=True)
        if not emp or sum(minutes) == 0:
            flash("Selecione a data de início e pelo menos um dia de trabalho.", "error")
            return redirect(back)
        key = ws.isoformat()
        latest = latest_closed_week(db, emp_id)
        if latest and latest.week >= key:
            flash("Escolha uma data posterior à última semana fechada.", "error")
            return redirect(back)

        schedule = db.get(WorkSchedule, (emp_id, key))
        if not schedule:
            schedule = WorkSchedule(employee_id=emp_id, effective_week=key)
            db.add(schedule)
        schedule.day_minutes = minutes
        schedule.rate_cents = rate_cents
        db.commit()
        flash(f"Escala e valor da hora extra salvos a partir de {ws:%d/%m/%Y}.", "success")
        return redirect(back)


# ---------------- Produtividade / bônus (admin) ----------------
@app.get("/productivity")
@login_required
@role_required("admin")
def productivity():
    """
    Resumo mensal independente das regras de hora extra.

    A produção é informada apenas para o cálculo exibido na tela; nenhum dado
    de ponto, escala ou ajuste semanal é alterado por esta rota.
    """
    db = SessionLocal()
    try:
        employees = db.execute(
            select(Employee)
            .where(Employee.active == True)
            .order_by(Employee.name.asc())
        ).scalars().all()

        if not employees:
            flash("Nenhuma funcionária ativa cadastrada.", "error")
            return redirect(url_for("dashboard"))

        selected_emp = None
        try:
            emp_id = int(request.args.get("employee_id") or 0)
        except (TypeError, ValueError):
            emp_id = 0

        if emp_id:
            selected_emp = db.get(Employee, emp_id)
            if selected_emp and not bool(selected_emp.active):
                selected_emp = None
        if not selected_emp:
            selected_emp = employees[0]

        today = datetime.now(APP_TZ).date()
        month_start = parse_month(request.args.get("month") or "") or today.replace(day=1)
        if month_start.month == 12:
            month_end = date(month_start.year + 1, 1, 1)
        else:
            month_end = date(month_start.year, month_start.month + 1, 1)

        total_minutes = 0
        worked_days = 0
        current_day = month_start
        while current_day < month_end:
            gross = worked_minutes_gross_for_day(db, selected_emp.id, current_day)
            day_key = current_day.strftime("%Y-%m-%d")
            adjustment = db.execute(
                select(DailyAdjustment)
                .where(DailyAdjustment.employee_id == selected_emp.id)
                .where(DailyAdjustment.day_local == day_key)
            ).scalar_one_or_none()
            if gross > 0:
                # Mantém o padrão histórico do sistema sem criar registros
                # apenas por consultar esta tela.
                lunch = int(adjustment.lunch_minutes or 0) if adjustment else 30
            else:
                lunch = 0
            net = net_minutes_for_day(gross, lunch)
            total_minutes += net
            if net > 0:
                worked_days += 1
            current_day += timedelta(days=1)

        production_text = (request.args.get("production") or "").strip()
        production = parse_money(production_text)
        total_hours_decimal = total_minutes / 60.0
        production_per_hour = production / total_hours_decimal if total_hours_decimal > 0 else 0.0

        # Faixas ajustáveis. Os valores iniciais servem apenas como uma base.
        limits = [
            parse_money(request.args.get("limit_1") or "19"),
            parse_money(request.args.get("limit_2") or "21.5"),
            parse_money(request.args.get("limit_3") or "23"),
            parse_money(request.args.get("limit_4") or "25"),
        ]
        bonus_values = [
            parse_money(request.args.get("bonus_0") or "0"),
            parse_money(request.args.get("bonus_1") or "70"),
            parse_money(request.args.get("bonus_2") or "100"),
            parse_money(request.args.get("bonus_3") or "150"),
            parse_money(request.args.get("bonus_4") or "200"),
        ]

        base_bonus = None
        suggested_bonus = None
        attendance_factor = min(1.0, total_hours_decimal / 160.0) if total_hours_decimal > 0 else 0.0
        calculation_requested = bool(production_text)
        limits_valid = limits == sorted(limits)
        if calculation_requested and not limits_valid:
            flash("As faixas de produtividade devem estar em ordem crescente.", "error")
        elif calculation_requested and total_minutes <= 0:
            flash("Não há horas trabalhadas no mês selecionado para calcular a produtividade.", "error")
        elif calculation_requested:
            base_bonus = bonus_values[4]
            for index, limit in enumerate(limits):
                if production_per_hour < limit:
                    base_bonus = bonus_values[index]
                    break

            # Em meses com menos de 160 horas, o bônus é proporcional.
            # Arredonda para o múltiplo de €5 mais próximo e nunca passa de €200.
            proportional_bonus = max(0.0, base_bonus) * attendance_factor
            suggested_bonus = min(200.0, round(proportional_bonus / 5.0) * 5.0)

        return render_template(
            "productivity.html",
            employees=employees,
            selected_emp=selected_emp,
            month=month_start.strftime("%Y-%m"),
            total_days=worked_days,
            total_hours=minutes_to_hhmm(total_minutes),
            production=production_text,
            production_value=production,
            production_per_hour=production_per_hour,
            base_bonus=base_bonus,
            suggested_bonus=suggested_bonus,
            attendance_factor=attendance_factor,
            calculation_requested=calculation_requested,
            limits=limits,
            bonus_values=bonus_values,
        )
    finally:
        db.close()


@app.get("/report")
@login_required
@role_required("admin")
def report():
    db = SessionLocal()
    try:
        employees = db.execute(
            select(Employee)
            .where(Employee.active == True)
            .order_by(Employee.name.asc())
        ).scalars().all()

        today_local = datetime.now(APP_TZ).date()
        start_s = request.args.get("start") or today_local.replace(day=1).strftime("%Y-%m-%d")
        end_s = request.args.get("end") or today_local.strftime("%Y-%m-%d")

        start_d = parse_date(start_s) or today_local.replace(day=1)
        end_d = parse_date(end_s) or today_local
        if end_d < start_d:
            start_d, end_d = end_d, start_d

        rows = []
        for e in employees:
            total_gross = 0
            total_net = 0
            total_expected = 0
            total_lunch = 0

            d = start_d
            while d <= end_d:
                gross_d = worked_minutes_gross_for_day(db, e.id, d)
                adj_d = get_or_create_adjustment(db, e.id, d)

                lunch_d = int(adj_d.lunch_minutes or 0) if gross_d > 0 else 0
                net_d = net_minutes_for_day(gross_d, lunch_d)
                exp_d = expected_minutes_for_day(e, bool(adj_d.day_off), d)

                total_gross += gross_d
                total_lunch += lunch_d
                total_net += net_d
                total_expected += exp_d
                d += timedelta(days=1)

            balance = total_net - total_expected

            rows.append(
                {
                    "name": e.name,
                    "gross": minutes_to_hhmm(total_gross),
                    "lunch": minutes_to_hhmm(total_lunch),
                    "net": minutes_to_hhmm(total_net),
                    "expected": minutes_to_hhmm(total_expected),
                    "balance": minutes_to_hhmm(balance),
                }
            )

        db.commit()
        return render_template(
            "report.html",
            rows=rows,
            start=start_d.strftime("%Y-%m-%d"),
            end=end_d.strftime("%Y-%m-%d"),
        )
    finally:
        db.close()


# ---------------- Semana (admin) ----------------
def payroll_settings(db, emp, ws):
    schedule = db.execute(
        select(WorkSchedule)
        .where(WorkSchedule.employee_id == emp.id,
               WorkSchedule.effective_week <= ws.isoformat())
        .order_by(WorkSchedule.effective_week.desc())
        .limit(1)
    ).scalar_one_or_none()
    if schedule:
        return list(schedule.day_minutes), sum(schedule.day_minutes), schedule.rate_cents
    minutes = [expected_minutes_for_day(emp, False, ws + timedelta(days=i)) for i in range(7)]
    return minutes, expected_minutes_for_week(emp), DEFAULT_RATE_CENTS


def rate_input(cents):
    return f"{cents // 100},{cents % 100:02d}"


def extra_amount(minutes, rate_cents):
    cents = (Decimal(minutes * rate_cents) / 60).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return f"€ {rate_input(int(cents))}"


def latest_closed_week(db, emp_id, before=None):
    query = select(PayrollWeek).where(PayrollWeek.employee_id == emp_id, PayrollWeek.closed)
    if before:
        query = query.where(PayrollWeek.week < before)
    return db.execute(query.order_by(PayrollWeek.week.desc()).limit(1)).scalar_one_or_none()


def payroll_expected_days(minutes, saved):
    expected = minutes.copy()
    if saved and saved.swap_from is not None and minutes[saved.swap_from] and not minutes[saved.swap_to]:
        expected[saved.swap_from], expected[saved.swap_to] = expected[saved.swap_to], expected[saved.swap_from]
    return expected


def payroll_days(db, emp, ws, minutes, saved, rate_cents):
    expected = payroll_expected_days(minutes, saved)
    keys = [(ws + timedelta(days=i)).isoformat() for i in range(7)]
    adjustments = {
        adj.day_local: adj for adj in db.execute(
            select(DailyAdjustment).where(
                DailyAdjustment.employee_id == emp.id, DailyAdjustment.day_local.in_(keys)
            )
        ).scalars()
    }
    days = []
    for i, key in enumerate(keys):
        d = ws + timedelta(days=i)
        adj = adjustments.get(key)
        lunch = int(adj.lunch_minutes or 0) if adj else 30
        start_utc, end_utc = dt_range_utc_for_local_day(d)
        punches = punches_in_range(db, emp.id, start_utc, end_utc)
        first_in, last_out = day_punch_bounds(punches)
        gross = gross_minutes_from_punches(punches)
        net = net_minutes_for_day(gross, lunch)
        day_off = bool(adj and adj.day_off)
        paid = bool(day_off and adj.offday_paid)
        justified = bool(adj and adj.justified and not day_off)
        regular_extra = max(0, net - expected[i]) if expected[i] and not (day_off or justified) else 0
        extra = net if day_off else regular_extra
        days.append({
            "key": key,
            "date": d,
            "label": WEEKDAYS[i],
            "entry": to_local(first_in).strftime("%H:%M") if first_in else "",
            "exit": to_local(last_out).strftime("%H:%M") if last_out else "",
            "lunch": lunch,
            "expected": expected[i],
            "net": net,
            "gross": gross,
            "has_open_punch": bool(punches and punches[-1].kind == "IN"),
            "day_off": day_off,
            "paid": paid,
            "justified": justified,
            "absent": bool(adj and adj.absent and expected[i] and not (punches or day_off or justified)),
            "regular_extra": regular_extra,
            "balance": extra if day_off else 0 if justified else net - expected[i] if expected[i] else 0,
            "extra_amount": extra_amount(extra, rate_cents),
        })
    return days


def payroll_totals(days, target, opening, carry_missing, daily_overtime):
    normal = 0
    regular_extra = 0
    folga_payable = 0
    folga_paid = 0
    for day in days:
        if day["day_off"]:
            normal += day["expected"]
            if day["paid"]:
                folga_paid += day["net"]
            else:
                folga_payable += day["net"]
        elif day["justified"]:
            normal += day["expected"]
        elif day["expected"]:
            daily_extra = day["regular_extra"] if daily_overtime else 0
            normal += day["net"] - daily_extra
            regular_extra += daily_extra

    if target:
        regular_extra += max(0, normal - target)

    marked_absences = sum(day["expected"] for day in days if day.get("absent"))
    if marked_absences and not daily_overtime:
        # Separe só o excesso diário necessário para compensar as faltas marcadas.
        daily_excess = sum(day["regular_extra"] for day in days)
        reserved = min(max(0, daily_excess - regular_extra), max(0, marked_absences - regular_extra))
        normal = (min(normal, target) if target else normal) - reserved
        regular_extra += reserved

    missing = max(0, target - normal)
    absence_offset = min(marked_absences, regular_extra)
    absence_remaining = marked_absences - absence_offset
    remaining_extra = regular_extra - absence_offset
    offset = min(opening, remaining_extra)
    carryable = absence_remaining if marked_absences else missing
    return {
        "normal": normal,
        "target": target,
        "missing": missing,
        "regular_extra": regular_extra,
        "folga_payable": folga_payable,
        "folga_paid": folga_paid,
        "opening": opening,
        "offset": offset,
        "marked_absences": marked_absences,
        "absence_offset": absence_offset,
        "absence_remaining": absence_remaining,
        "balance": opening - offset + (carryable if carry_missing else 0),
        "payable": remaining_extra - offset + folga_payable,
    }


@app.get("/week")
@login_required
@role_required("admin")
def week():
    with SessionLocal() as db:
        employees = db.execute(
            select(Employee).where(Employee.active).order_by(Employee.name)
        ).scalars().all()
        if not employees:
            flash("Nenhuma funcionária cadastrada.", "error")
            return redirect(url_for("dashboard"))

        emp_id = request.args.get("employee_id", type=int)
        emp = next((employee for employee in employees if employee.id == emp_id), employees[0])
        today = datetime.now(APP_TZ).date()
        ws = week_start(parse_date(request.args.get("week_start")) or today)
        we = ws + timedelta(days=6)
        key = ws.isoformat()
        saved = db.get(PayrollWeek, (emp.id, key))
        latest = latest_closed_week(db, emp.id)
        latest_closed_start = parse_date(latest.week) if latest and latest.week > key else None
        return_week = parse_date(request.args.get("return_week"))
        previous = latest_closed_week(db, emp.id, before=key)
        daily_overtime = emp.name.strip().casefold() == "josi"
        if saved and saved.closed:
            minutes, target, rate_cents, daily_overtime = saved.settings_at_close
        else:
            minutes, target, rate_cents = payroll_settings(db, emp, ws)
        days = payroll_days(db, emp, ws, minutes, saved, rate_cents)
        totals = payroll_totals(
            days, target, previous.balance_after if previous else 0,
            bool(saved and saved.carry_missing), daily_overtime,
        )
        return render_template(
            "week.html", employees=employees, selected_emp=emp, ws=ws, we=we,
            days=days, weekday_labels=WEEKDAYS, schedule=minutes, saved=saved,
            closed=bool(saved and saved.closed),
            latest_closed_start=latest_closed_start,
            return_week=return_week if return_week and return_week < ws else None,
            has_gap=bool(previous and parse_date(previous.week) < ws - timedelta(days=7)),
            time_admin_token=time_admin_token(),
            can_close=we < today and (not latest or latest.week < key),
            can_reopen=bool(latest and latest.week == key), totals=totals,
            hhmm=minutes_to_hhmm, rate=rate_input(rate_cents), rate_cents=rate_cents,
            total_pay=extra_amount(totals["payable"], rate_cents),
        )


@app.post("/week/save")
@login_required
@role_required("admin")
def week_save():
    require_time_admin_token()
    emp_id = request.form.get("employee_id", type=int)
    ws = week_start(parse_date(request.form.get("week_start")) or datetime.now(APP_TZ).date())
    key = ws.isoformat()
    back = url_for("week", employee_id=emp_id, week_start=key)
    action = request.form.get("action", "save")

    with SessionLocal() as db:
        emp = db.get(Employee, emp_id, with_for_update=True) if emp_id else None
        if not emp or not emp.active:
            flash("Funcionária não encontrada.", "error")
            return redirect(url_for("week"))

        saved = db.get(PayrollWeek, (emp.id, key))
        latest = latest_closed_week(db, emp.id)
        if action == "reopen" and latest and latest.week == key:
            saved.closed = False
            saved.balance_after = None
            saved.settings_at_close = None
            db.commit()
            flash("Semana reaberta.", "success")
            return_week = parse_date(request.form.get("return_week"))
            if return_week and return_week < ws:
                return redirect(url_for("week", employee_id=emp_id, week_start=week_start(return_week),
                                        _anchor="week-closing"))
            return redirect(back)

        if ((saved and saved.closed) or (action == "close" and latest and latest.week >= key)
                or action not in {"save", "close", "reset", "swap"}):
            flash("Reabra as semanas fechadas mais recentes para alterar este período.", "error")
            return redirect(back)

        if action == "close" and ws + timedelta(days=6) >= datetime.now(APP_TZ).date():
            flash("O saldo pode ser fechado depois de terminar o domingo.", "error")
            return redirect(back)

        minutes, target, rate_cents = payroll_settings(db, emp, ws)
        swap_fields_present = action == "swap" or "swap_from" in request.form or "swap_to" in request.form
        swap_from = request.form.get("swap_from", type=int)
        swap_to = request.form.get("swap_to", type=int)
        if action != "reset" and swap_fields_present and (request.form.get("swap_from") or request.form.get("swap_to")):
            if (swap_from not in range(7) or swap_to not in range(7)
                    or not minutes[swap_from] or minutes[swap_to]):
                flash("Na troca, escolha um dia de trabalho e um dia de descanso da escala.", "error")
                return redirect(back)

        if not saved:
            saved = PayrollWeek(employee_id=emp.id, week=key)
            db.add(saved)

        if action == "reset" or swap_fields_present:
            saved.swap_from = None if action == "reset" else swap_from
            saved.swap_to = None if action == "reset" else swap_to
        if action == "swap":
            db.commit()
            flash("Troca de folga salva." if swap_from is not None else "Troca de folga removida.", "success")
            return redirect(back)

        saved.carry_missing = action != "reset" and "carry_missing" in request.form
        expected_days = payroll_expected_days(minutes, saved)

        for i in range(7):
            d = ws + timedelta(days=i)
            day = d.isoformat()
            entry = request.form.get(f"entry_{day}", "")
            exit_ = request.form.get(f"exit_{day}", "")
            if action == "reset":
                replace_day_punches(db, emp.id, d, "", "")
            elif (entry, exit_) != (request.form.get(f"original_entry_{day}", ""),
                                     request.form.get(f"original_exit_{day}", "")):
                first_in, last_out = get_day_first_in_and_last_out(db, emp.id, d)
                current = tuple(to_local(p).strftime("%H:%M") if p else "" for p in (first_in, last_out))
                if current != (request.form.get(f"original_entry_{day}", ""),
                               request.form.get(f"original_exit_{day}", "")):
                    flash(f"As batidas de {d:%d/%m} mudaram. Confira a semana e tente novamente.", "error")
                    return redirect(back)
                if (entry and not parse_hhmm(entry)) or (exit_ and (
                        not parse_hhmm(exit_) or not entry or exit_ <= entry)):
                    flash(f"Confira a entrada e a saída de {d:%d/%m}.", "error")
                    return redirect(back)
                replace_day_punches(db, emp.id, d, entry, exit_)

            adj = get_or_create_adjustment(db, emp.id, d)
            adj.lunch_minutes = 30 if action == "reset" else parse_lunch(request.form.get(f"lunch_{day}"))
            adj.day_off = action != "reset" and f"off_{day}" in request.form
            adj.offday_paid = adj.day_off and f"paid_{day}" in request.form
            adj.justified = action != "reset" and not adj.day_off and f"justified_{day}" in request.form
            adj.absent = action != "reset" and f"absent_{day}" in request.form
            if adj.absent:
                db.flush()
                start_utc, end_utc = dt_range_utc_for_local_day(d)
                if (not expected_days[i] or adj.day_off or adj.justified or
                        punches_in_range(db, emp.id, start_utc, end_utc)):
                    flash(f"Marque Falta em {d:%d/%m} somente se houver jornada prevista e nenhuma batida, folga ou justificativa.", "error")
                    return redirect(back)

        if action == "close":
            db.flush()
            days = payroll_days(db, emp, ws, minutes, saved, rate_cents)
            if any(day["has_open_punch"] for day in days):
                flash("Preencha as saídas em falta antes de fechar a semana.", "error")
                return redirect(back)
            if any(day["net"] and not (day["expected"] or day["day_off"] or day["justified"]) for day in days):
                flash("Nos dias trabalhados fora da escala, indique a troca de folga ou marque Folga.", "error")
                return redirect(back)
            daily_overtime = emp.name.strip().casefold() == "josi"
            totals = payroll_totals(
                days, target, latest.balance_after if latest else 0, saved.carry_missing, daily_overtime,
            )
            saved.settings_at_close = [minutes, target, rate_cents, daily_overtime]
            saved.closed = True
            saved.balance_after = totals["balance"]

        db.commit()
        flash({"save": "Semana salva.", "close": "Semana fechada. Saldo atualizado.",
               "reset": "Semana zerada."}[action], "success")
        return redirect(back)


@app.errorhandler(403)
def forbidden(_):
    return "Acesso negado.", 403



def planning_schedule(today):
    """Read-only projection for the authenticated shop. No payroll amounts."""
    from flask import jsonify
    names = {"Marly": "marli", "Marli": "marli", "Luziane": "lu", "Josi": "josi"}
    dates = [(today + timedelta(days=i)).isoformat() for i in range(35)]
    result = {key: {} for key in dates}
    with SessionLocal() as db:
        employees = db.execute(select(Employee).where(
            Employee.active, Employee.name.in_(list(names)))).scalars().all()
        for emp in employees:
            adjustments = {a.day_local: a for a in db.execute(select(DailyAdjustment).where(
                DailyAdjustment.employee_id == emp.id,
                DailyAdjustment.day_local.in_(dates))).scalars()}
            for offset in range(0, 42, 7):
                ws = week_start(today) + timedelta(days=offset)
                if ws.isoformat() > dates[-1]:
                    break
                minutes, _, _ = payroll_settings(db, emp, ws)
                saved = db.get(PayrollWeek, (emp.id, ws.isoformat()))
                for i, planned in enumerate(payroll_expected_days(minutes, saved)):
                    key = (ws + timedelta(days=i)).isoformat()
                    if key not in result:
                        continue
                    adj = adjustments.get(key)
                    if adj and (adj.day_off or adj.absent):
                        planned = 0
                    result[key][names[emp.name]] = {"minutes": planned}
            punches = punches_in_range(db, emp.id, *dt_range_utc_for_local_day(today))
            first, _ = day_punch_bounds(punches)
            if first:
                local = (first if first.tzinfo else first.replace(tzinfo=timezone.utc)).astimezone(APP_TZ)
                result[dates[0]][names[emp.name]].update(
                    entry=local.strftime("%H:%M"), present=punches[-1].kind == "IN")
    response = jsonify(days=result)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/integrations/service-timing")
def service_timing_punches():
    """Read-only integration, limited to two employees and 60 Lisbon dates."""
    expected = os.environ.get("SERVICE_TIMING_TOKEN", "")
    supplied = request.headers.get("Authorization", "")
    if not expected or not compare_digest(supplied, "Bearer " + expected):
        abort(401)
    today = datetime.now(APP_TZ).date()
    if request.args.get("planning") == "1":
        return planning_schedule(today)
    first_day = today - timedelta(days=59)
    start, _ = dt_range_utc_for_local_day(first_day)
    _, end = dt_range_utc_for_local_day(today)
    with SessionLocal() as db:
        rows = db.execute(
            select(Employee.name, Punch.id, Punch.kind, Punch.at_utc)
            .join(Punch, Punch.employee_id == Employee.id)
            .where(
                Employee.name.in_(["Marly", "Marli", "Luziane"]),
                Punch.at_utc >= start, Punch.at_utc < end,
            )
            .order_by(Punch.at_utc, Punch.id)
        ).all()
    from flask import jsonify
    response = jsonify({
        "timezone": "Europe/Lisbon",
        "from": first_day.isoformat(),
        "to": today.isoformat(),
        "punches": [
            {"employee": name, "kind": kind, "at": (
                at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at
            ).isoformat()}
            for name, punch_id, kind, at in rows
        ],
    })
    response.headers["Cache-Control"] = "no-store"
    return response


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, debug=True)
