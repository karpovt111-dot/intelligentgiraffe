from pathlib import Path
import os
import re
import tempfile
from datetime import date, datetime, timedelta

from fastapi import FastAPI, Request, Form, Depends, HTTPException, Response
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from sqlalchemy import func
from starlette.background import BackgroundTask
from dotenv import load_dotenv

from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4, landscape
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

load_dotenv()

from database import SessionLocal, User, OlympiadResult, CourseVisit, Order, init_db
from auth import (
    hash_password, verify_password, create_token, decode_token,
    COOKIE_NAME, COOKIE_MAX_AGE,
)
from certificate import generate_certificate, get_category

import pymupdf

import uuid
from urllib.parse import quote
from yookassa import Configuration, Payment

from starlette.concurrency import run_in_threadpool
import functools


def async_endpoint(fn):
    # FastAPI видит асинхронный эндпоинт, а блокирующая работа
    # (БД, ЮKassa, Jinja, PDF, PyMuPDF) выполняется в пуле потоков:
    # event loop остаётся свободным и принимает следующие запросы.
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        return await run_in_threadpool(fn, *args, **kwargs)
    return wrapper


def _mark_order_paid(db, order_id, payment_id):
    order = db.query(Order).filter(Order.id == order_id).first()
    if order:
        if order.status != "paid":
            order.status = "paid"
            order.paid_at = datetime.utcnow()
            # на всякий случай сохраняем id платежа
            try:
                order.payment_id = payment_id
            except Exception:
                pass
            db.commit()
            print(f"SUCCESS: Order {order_id} marked as PAID")
        else:
            print(f"Order {order_id} is already paid.")
    else:
        print(f"ERROR: Order with ID {order_id} NOT FOUND in database.")


# Настройка SDK из переменных окружения Vercel
Configuration.account_id = os.getenv("YOOKASSA_SHOP_ID")
Configuration.secret_key = os.getenv("YOOKASSA_SECRET_KEY")


BASE_DIR = Path(__file__).parent
OLYMPIADS_DIR = BASE_DIR / "olympiads"
COURSES_DIR = BASE_DIR / "courses"

FONT_PATH = BASE_DIR / "DejaVuSans.ttf"
if FONT_PATH.exists():
    pdfmetrics.registerFont(TTFont("DejaVu", str(FONT_PATH)))

app = FastAPI(title="Интеллектуальный жирафик")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

init_db()

SUBJECT_NAMES = {
    "math": "Математика",
    "russian": "Русский язык",
    "informatika": "Информатика",
    "okrmir": "Окружающий мир",
    "literatura": "Литература",
    "physics": "Физика",
    "obschestvo": "Обществознание",
}

# ===================== Ближайшее событие =====================
EVENT_START = date(2026, 11, 12)
EVENT_APPLICATIONS_UNTIL = date(2026, 11, 26)
EVENT_END = date(2026, 12, 8)
EVENT_RESULTS = date(2026, 12, 10)

MONTHS_RU = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]


def format_date_ru(d: date) -> str:
    return f"{d.day} {MONTHS_RU[d.month - 1]} {d.year}"


def get_event_info():
    today = date.today()
    stages = [
        {"label": "Начало", "date": EVENT_START},
        {"label": "Приём заявок", "date": EVENT_APPLICATIONS_UNTIL},
        {"label": "Завершение", "date": EVENT_END},
        {"label": "Итоги", "date": EVENT_RESULTS},
    ]
    active_idx = 0
    for i, s in enumerate(stages):
        if today >= s["date"]:
            active_idx = i
    if today > EVENT_RESULTS:
        active_idx = len(stages)

    items = [
        {
            "label": s["label"],
            "date_short": s["date"].strftime("%d.%m.%Y"),
            "date_long": format_date_ru(s["date"]),
            "is_active": i == active_idx,
            "is_passed": i < active_idx,
        }
        for i, s in enumerate(stages)
    ]
    return {"items": items, "all_done": today > EVENT_RESULTS}


# ---------- Зависимости ----------

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_current_user(request: Request, db: Session):
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    uid = decode_token(token)
    if not uid:
        return None
    return db.query(User).filter(User.id == uid).first()


def render(request, template_name, ctx=None, status_code=200):
    context = {"request": request}
    if ctx:
        context.update(ctx)
    return templates.TemplateResponse(
        request=request, name=template_name, context=context, status_code=status_code
    )


def safe_next(url: str) -> str:
    if url and url.startswith("/") and not url.startswith("//"):
        return url
    return "/"


def parse_olympiad_filename(filename: str):
    stem = Path(filename).stem
    m = re.match(r'^([a-z]+)_(\d+)$', stem)
    if m:
        subject_slug = m.group(1)
        grade = int(m.group(2))
        subject = SUBJECT_NAMES.get(subject_slug, subject_slug.title())
        return {
            "filename": filename,
            "subject_slug": subject_slug,
            "subject": subject,
            "grade": grade,
            "title": f"{subject} — {grade} класс",
        }
    return {
        "filename": filename,
        "subject_slug": None,
        "subject": None,
        "grade": None,
        "title": stem.replace("_", " ").strip().title(),
    }


def list_olympiads(user: User | None):
    """Список олимпиад. Для вошедшего пользователя — только доступные
    по классу (чужие классы вообще не показываются). Гость без входа
    видит весь каталог: какой у него класс, сервер ещё не знает."""
    result = []
    for f in sorted(OLYMPIADS_DIR.iterdir()):
        if not (f.is_file() and f.suffix.lower() == ".html"):
            continue
        info = parse_olympiad_filename(f.name)
        info["available"] = True
        info["reason"] = None
        if user:
            if info["grade"] is None:
                # Класс не определить — вошедшему такую не показываем вовсе
                continue
            if info["grade"] != user.grade:
                continue  # чужой класс просто пропускаем
        result.append(info)
    return result


def list_html_files(directory: Path):
    result = []
    for f in sorted(directory.iterdir()):
        if f.is_file() and f.suffix.lower() == ".html":
            title = f.stem.replace("_", " ").replace("-", " ").strip().title()
            result.append({"filename": f.name, "title": title})
    return result


def serve_file(base_dir: Path, file_path: str):
    base = base_dir.resolve()
    target = (base / file_path).resolve()
    if base != target and not str(target).startswith(str(base) + os.sep):
        raise HTTPException(status_code=404)
    if not target.is_file():
        raise HTTPException(status_code=404)
    media = "text/html" if target.suffix.lower() == ".html" else None
    return FileResponse(target, media_type=media)


def touch_streak(user: User, db: Session):
    today = date.today()
    last = user.last_activity_date

    if last is None:
        user.streak_days = 1
    elif last == today:
        pass
    elif last == today - timedelta(days=1):
        user.streak_days = (user.streak_days or 0) + 1
    else:
        user.streak_days = 1

    user.last_activity_date = today
    user.last_login = datetime.utcnow()


# ---------- Вспомогательное для оплаты ----------

def get_base_url(request: Request) -> str:
    """Базовый URL: из переменной окружения, а если её нет — из самого запроса."""
    base = (os.getenv("BASE_URL") or "").strip().rstrip("/")
    if base:
        return base
    return str(request.base_url).rstrip("/")


def get_best_result(db: Session, user_id: int, filename: str):
    filename = Path((filename or "").strip()).name
    """Лучший результат пользователя по конкретной олимпиаде.

    Один и тот же результат используется и при оплате, и при скачивании,
    чтобы id результата в заказе и при проверке совпадали.
    """
    return (
        db.query(OlympiadResult)
        .filter(OlympiadResult.user_id == user_id,
                OlympiadResult.filename == filename)
        .order_by(OlympiadResult.correct.desc())
        .first()
    )


def get_paid_order(db: Session, user_id: int, filename: str):
    filename = Path((filename or "").strip()).name
    """Оплаченный заказ пользователя по имени файла олимпиады."""
    return (
        db.query(Order)
        .join(OlympiadResult, Order.result_id == OlympiadResult.id)
        .filter(Order.user_id == user_id,
                OlympiadResult.filename == filename,
                Order.status == "paid")
        .first()
    )


def sync_payment_status(order: Order, db: Session) -> bool:
    """Спрашиваем у ЮKassa актуальный статус платежа.

    Нужно на случай, когда пользователь вернулся с оплаты раньше,
    чем до нас дошёл вебхук.
    """
    payment_id = getattr(order, "payment_id", None)
    if not payment_id:
        return False
    try:
        payment = Payment.find_one(payment_id)
    except Exception as e:
        print(f"sync_payment_status error for payment {payment_id}: {e}")
        return False
    if payment.status == "succeeded" and payment.paid and order.status != "paid":
        order.status = "paid"
        order.paid_at = datetime.utcnow()
        db.commit()
        print(f"Order {order.id} marked PAID via API sync")
        return True
    return False



# ---------- Диагностика оплаты (временно, для отладки) ----------

@app.get("/payments/debug", response_class=HTMLResponse)
@async_endpoint
def payments_debug(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    if not user:
        return HTMLResponse("<h2>Войди в аккаунт и открой эту страницу снова.</h2>", status_code=401)

    parts = ["<h1>Диагностика оплаты (v4)</h1>"]
    parts.append(f"<p>Пользователь: id={user.id}, ник {user.username}</p>")

    def esc(s: str) -> str:
        return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    shop_id = (os.getenv("YOOKASSA_SHOP_ID") or "").strip()
    secret_key = (os.getenv("YOOKASSA_SECRET_KEY") or "").strip()

    def mask(s: str) -> str:
        if not s:
            return "НЕ ЗАДАН"
        if len(s) <= 10:
            return "задан (" + s[:2] + "...)"
        return "задан: " + s[:6] + "..." + s[-4:]

    parts.append(f"<p><b>YOOKASSA_SHOP_ID:</b> {esc(mask(shop_id))}</p>")
    parts.append(f"<p><b>YOOKASSA_SECRET_KEY:</b> {esc(mask(secret_key))}</p>")
    parts.append(f"<p><b>BASE_URL:</b> {esc(os.getenv('BASE_URL') or 'не задана, будет взята из запроса')}</p>")

    # Живой тест: пробуем создать реальный тестовый платёж на 1 рубль
    if shop_id and secret_key:
        try:
            test_payment = Payment.create({
                "amount": {"value": "1.00", "currency": "RUB"},
                "confirmation": {"type": "redirect", "return_url": "https://example.com/"},
                "capture": True,
                "description": "Тест связи с ЮKassa",
            }, str(uuid.uuid4()))
            parts.append(
                "<p style='color:green'><b>Связь с ЮKassa работает.</b> Тестовый платёж создан: "
                f"id={esc(test_payment.id)}, "
                f"confirmation_url=<a href='{esc(test_payment.confirmation.confirmation_url)}'>"
                f"{esc(test_payment.confirmation.confirmation_url)}</a></p>"
            )
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            parts.append(f"<p style='color:red'><b>Ошибка обращения к ЮKassa:</b> {esc(str(e))}</p>")
            parts.append(f"<pre style='white-space:pre-wrap;background:#f6f6f6;padding:12px;border-radius:8px'>{esc(tb)}</pre>")
    else:
        parts.append("<p style='color:red'><b>Ключи не заданы — Payment.create не запускался.</b> "
                     "Добавь YOOKASSA_SHOP_ID и YOOKASSA_SECRET_KEY в Settings → Environment Variables в Vercel и сделай redeploy.</p>")

    # Заказы пользователя
    orders = (db.query(Order).filter(Order.user_id == user.id)
              .order_by(Order.id.desc()).limit(20).all())
    parts.append("<h2>Последние заказы</h2>")
    if orders:
        parts.append("<table border='1' cellpadding='6'>"
                     "<tr><th>id</th><th>result_id</th><th>award</th><th>price</th>"
                     "<th>status</th><th>payment_id</th><th>файл результата</th></tr>")
        for o in orders:
            res = db.query(OlympiadResult).filter(OlympiadResult.id == o.result_id).first()
            fname = res.filename if res else "—"
            pid = getattr(o, "payment_id", None) or "—"
            parts.append(f"<tr><td>{o.id}</td><td>{o.result_id}</td><td>{esc(o.award_key)}</td>"
                         f"<td>{o.price}</td><td><b>{esc(o.status)}</b></td><td>{esc(pid)}</td><td>{esc(fname)}</td></tr>")
        parts.append("</table>")
    else:
        parts.append("<p>Заказов нет — ни один платёж ещё не создавался (или база пустая).</p>")

    # Результаты олимпиад пользователя
    results = (db.query(OlympiadResult).filter(OlympiadResult.user_id == user.id)
               .order_by(OlympiadResult.id.desc()).limit(20).all())
    parts.append("<h2>Последние результаты олимпиад</h2>")
    if results:
        parts.append("<table border='1' cellpadding='6'><tr><th>id</th><th>filename</th><th>correct/total</th></tr>")
        for r in results:
            parts.append(f"<tr><td>{r.id}</td><td>{esc(r.filename)}</td><td>{r.correct}/{r.total}</td></tr>")
        parts.append("</table>")
    else:
        parts.append("<p>Результатов олимпиад нет.</p>")

    return HTMLResponse("".join(parts))


# ---------- Главная ----------

@app.get("/", response_class=HTMLResponse)
@async_endpoint
def index(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    return render(request, "index.html", {
        "current_user": user,
        "page_title": "Главная",
        "event": get_event_info(),
    })


# ---------- Регистрация ----------

@app.get("/register", response_class=HTMLResponse)
@async_endpoint
def register_page(request: Request, next: str = "/", db: Session = Depends(get_db)):
    if get_current_user(request, db):
        return RedirectResponse("/", status_code=303)
    return render(request, "register.html", {"current_user": None, "next": next})


@app.post("/register", response_class=HTMLResponse)
@async_endpoint
def register_post(
    request: Request,
    full_name: str = Form(...),
    username: str = Form(...),
    email: str = Form(...),
    birth_date: str = Form(...),
    grade: int = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    next: str = Form("/"),
    db: Session = Depends(get_db),
):
    errors = []

    full_name = (full_name or "").strip()
    if not full_name:
        errors.append("Укажите ФИО.")
    elif len(full_name) < 2:
        errors.append("ФИО — минимум 2 символа.")
    elif len(full_name) > 100:
        errors.append("ФИО — не больше 100 символов.")

    username = (username or "").strip()
    if not username:
        errors.append("Укажите ник.")
    elif len(username) < 3:
        errors.append("Ник — минимум 3 символа.")
    elif len(username) > 30:
        errors.append("Ник — не больше 30 символов.")
    elif not re.fullmatch(r"[A-Za-z0-9_]+", username):
        errors.append("Ник может содержать только латиницу, цифры и подчёркивание.")

    email = (email or "").strip().lower()
    if not email:
        errors.append("Укажите e-mail.")
    elif "@" not in email or "." not in email.split("@")[-1]:
        errors.append("Введите корректный e-mail.")

    bdate = None
    raw_date = (birth_date or "").strip()
    if not raw_date:
        errors.append("Укажите дату рождения.")
    else:
        for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%Y/%m/%d"):
            try:
                bdate = datetime.strptime(raw_date, fmt).date()
                break
            except ValueError:
                continue
        if bdate is None:
            errors.append("Не удалось распознать дату рождения.")
        elif bdate > date.today():
            errors.append("Дата рождения не может быть в будущем.")
        elif bdate.year < 1900:
            errors.append("Проверьте дату рождения.")

    if not (1 <= grade <= 11):
        errors.append("Класс должен быть от 1 до 11.")

    if not password:
        errors.append("Укажите пароль.")
    elif len(password) < 6:
        errors.append("Пароль — минимум 6 символов.")
    if password != password_confirm:
        errors.append("Пароли не совпадают.")

    if not errors:
        if db.query(User).filter(User.username == username).first():
            errors.append("Этот ник уже занят. Выберите другой.")
        if db.query(User).filter(User.email == email).first():
            errors.append("Пользователь с таким e-mail уже существует.")

    if errors:
        return render(request, "register.html", {
            "current_user": None, "errors": errors,
            "full_name": full_name, "username": username, "email": email,
            "birth_date": birth_date, "grade": grade, "next": next,
        }, status_code=400)

    user = User(
        full_name=full_name,
        username=username,
        email=email,
        password_hash=hash_password(password),
        grade=grade,
        birth_date=bdate,
        created_at=datetime.utcnow(),
        last_login=datetime.utcnow(),
        last_activity_date=date.today(),
        streak_days=1,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    token = create_token(user.id)
    response = RedirectResponse(safe_next(next), status_code=303)
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        secure=True,          # Vercel работает по HTTPS, это обязательно
        samesite="none",      # Разрешает кросс-сайтовые запросы (если фронт и бэк на разных поддоменах)
        # domain=...          # УДАЛИТЕ или закомментируйте эту строку, если она есть
    )
    return response


# ---------- Вход ----------

@app.get("/login", response_class=HTMLResponse)
@async_endpoint
def login_page(request: Request, next: str = "/", db: Session = Depends(get_db)):
    if get_current_user(request, db):
        return RedirectResponse("/", status_code=303)
    return render(request, "login.html", {"current_user": None, "next": next})


@app.post("/login", response_class=HTMLResponse)
@async_endpoint
def login_post(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    next: str = Form("/"),
    db: Session = Depends(get_db),
):
    email = (email or "").strip().lower()
    user = db.query(User).filter(User.email == email).first()

    if not user or not verify_password(password, user.password_hash):
        return render(request, "login.html", {
            "current_user": None,
            "error": "Неверный e-mail или пароль.",
            "email": email, "next": next,
        }, status_code=400)

    touch_streak(user, db)
    db.commit()

    token = create_token(user.id)
    response = RedirectResponse(safe_next(next), status_code=303)
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        secure=True,          # Vercel работает по HTTPS, это обязательно
        samesite="none",      # Разрешает кросс-сайтовые запросы (если фронт и бэк на разных поддоменах)
        # domain=...          # УДАЛИТЕ или закомментируйте эту строку, если она есть
    )
    return response


# ---------- Выход ----------

@app.post("/logout")
@async_endpoint
def logout():
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(COOKIE_NAME)
    return response


# ---------- Профиль ----------

def compute_stats(user: User, db: Session):
    results = db.query(OlympiadResult).filter(OlympiadResult.user_id == user.id).all()
    visits = db.query(CourseVisit).filter(CourseVisit.user_id == user.id).all()

    unique_files = {r.filename for r in results}
    olympiads_done = len(unique_files)
    tasks_solved = sum(r.correct for r in results)
    courses_started = len({v.filename for v in visits})

    today = date.today()
    streak = user.streak_days or 0
    if user.last_activity_date and user.last_activity_date < today - timedelta(days=1):
        streak = 0

    return {
        "olympiads_done": olympiads_done,
        "tasks_solved": tasks_solved,
        "streak_days": streak,
        "courses_started": courses_started,
        "results_count": len(results),
    }


@app.get("/profile", response_class=HTMLResponse)
@async_endpoint
def profile_page(request: Request, saved: str = None, error: str = None,
                 paid: str = None, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    if not user:
        return RedirectResponse("/login?next=/profile", status_code=303)

    birth_str = user.birth_date.strftime("%d.%m.%Y") if user.birth_date else "—"
    days_with_us = (datetime.utcnow() - user.created_at).days if user.created_at else 0

    # 1. Получаем список всех олимпиад (с учетом класса пользователя)
    all_olympiads = list_olympiads(user)

    # 2. Получаем результаты пользователя, чтобы знать, что он уже проходил
    user_results = (db.query(OlympiadResult)
                    .filter(OlympiadResult.user_id == user.id)
                    .all())
    passed_filenames = {r.filename for r in user_results}

    # 3. Считаем доступные: те, что в списке all_olympiads, но еще не пройдены
    available_count = 0
    for o in all_olympiads:
        # Если олимпиада доступна по классу (o["available"] == True) и еще не пройдена
        if o["available"] and o["filename"] not in passed_filenames:
            available_count += 1

    stats = compute_stats(user, db)

    # 4. Формируем лучшие результаты по каждому файлу
    best_by_file = {}
    for r in (db.query(OlympiadResult)
              .filter(OlympiadResult.user_id == user.id)
              .order_by(OlympiadResult.completed_at.desc())
              .all()):
        if r.filename not in best_by_file:
            best_by_file[r.filename] = r
        else:
            old = best_by_file[r.filename]
            old_pct = (old.correct / old.total) if old.total else 0
            new_pct = (r.correct / r.total) if r.total else 0
            if new_pct > old_pct:
                best_by_file[r.filename] = r

    passed_olympiads = []
    for filename, r in best_by_file.items():
        pct = round((r.correct / r.total) * 100) if r.total else 0
        passed_olympiads.append({
            "filename": filename,
            "subject": r.subject or filename,
            "grade": r.grade,
            "correct": r.correct,
            "total": r.total,
            "percent": pct,
            "completed_at": r.completed_at,
            "passed": True, # Теперь всё, что в базе, считается пройденным
        })
    passed_olympiads.sort(key=lambda x: x["completed_at"], reverse=True)

    # 5. Формируем списки для портфолио
    certificates_list = []
    diplomas_list = []

    for p in passed_olympiads:
        # Оплаченность проверяем по filename олимпиады — ТОТ ЖЕ критерий,
        # что в /olympiads/pay («уже оплачена») и /certificate/download.
        # Так заказ, созданный любой из прошлых версий оплаты, засчитывается корректно.
        is_paid = get_paid_order(db, user.id, p["filename"]) is not None

        item = {
            "filename": p["filename"],
            "subject": p["subject"],
            "grade": p["grade"],
            "percent": p["percent"],
            "date": p["completed_at"],
            "correct": p["correct"],
            "total": p["total"],
            "is_paid": is_paid,
        }

        if p["percent"] >= 70:
            diplomas_list.append(item)
        else:
            certificates_list.append(item)

    # 6. Курсы
    visits = (db.query(CourseVisit)
              .filter(CourseVisit.user_id == user.id)
              .order_by(CourseVisit.last_visited_at.desc())
              .all())
    courses_passed = [
        {
            "filename": v.filename,
            "title": v.title or v.filename,
            "first_visited_at": v.first_visited_at,
            "last_visited_at": v.last_visited_at,
            "visits": v.visits,
        }
        for v in visits
    ]

    # 7. Достижения
    achievements = []
    if stats["olympiads_done"] >= 1:
        achievements.append({"icon": "🎉", "title": "Первый шаг", "desc": "Пройдена первая олимпиада"})
    if stats["olympiads_done"] >= 5:
        achievements.append({"icon": "🥉", "title": "Первые шаги", "desc": "Пройдено 5 олимпиад"})
    if stats["olympiads_done"] >= 10:
        achievements.append({"icon": "🥈", "title": "Уверенный старт", "desc": "Пройдено 10 олимпиад"})
    if stats["olympiads_done"] >= 15:
        achievements.append({"icon": "🥇", "title": "Опытный боец", "desc": "Пройдено 15 олимпиад"})
    if stats["tasks_solved"] >= 50:
        achievements.append({"icon": "💯", "title": "Полтинник", "desc": "Решено 50 задач"})
    if stats["tasks_solved"] >= 100:
        achievements.append({"icon": "🏅", "title": "Сотка", "desc": "Решено 100 задач"})
    if stats["streak_days"] >= 3:
        achievements.append({"icon": "🔥", "title": "Три дня подряд", "desc": "3 дня активности подряд"})
    if stats["streak_days"] >= 7:
        achievements.append({"icon": "⚡", "title": "Неделя подряд", "desc": "7 дней подряд"})
    if stats["courses_started"] >= 1:
        achievements.append({"icon": "📘", "title": "Первый курс", "desc": "Начат первый курс"})
    if len(certificates_list) >= 1 or len(diplomas_list) >= 1:
        achievements.append({"icon": "🎖️", "title": "Первый сертификат", "desc": "Получена первая награда"})
    if len(certificates_list) + len(diplomas_list) >= 5:
        achievements.append({"icon": "🏛️", "title": "Коллекционер", "desc": "5 наград"})

    # Награда уже оплачена (пришли с оплаты) — даём прямую ссылку на скачивание
    paid_filename = None
    if paid:
        candidate = Path((paid or "").strip()).name
        if (OLYMPIADS_DIR / candidate).is_file():
            paid_filename = candidate

    success_message = "Изменения сохранены!" if saved else None

    recent = (db.query(OlympiadResult)
              .filter(OlympiadResult.user_id == user.id)
              .order_by(OlympiadResult.completed_at.desc())
              .limit(5).all())

    return render(request, "profile.html", {
        "current_user": user,
        "page_title": "Профиль",
        "birth_str": birth_str,
        "days_with_us": days_with_us,
        "available_count": available_count,
        "total_olympiads": len(all_olympiads),
        "stats": stats,
        "recent_results": recent,
        "passed_olympiads": passed_olympiads,
        "courses_passed": courses_passed,
        "certificates": certificates_list,
        "diplomas": diplomas_list,
        "achievements": achievements,
        "success_message": success_message,
        "error_message": error,
        "paid_filename": paid_filename,
        "has_no_available": available_count == 0, # Флаг для поздравления
    })


@app.post("/profile/update")
@async_endpoint
def profile_update(
    request: Request,
    full_name: str = Form(...),
    username: str = Form(...),
    email: str = Form(...),
    grade: int = Form(...),
    birth_date: str = Form(...),
    db: Session = Depends(get_db),
):
    user = get_current_user(request, db)
    if not user:
        return RedirectResponse("/login?next=/profile", status_code=303)

    errors = []
    full_name = (full_name or "").strip()
    username = (username or "").strip()
    email = (email or "").strip().lower()

    if not full_name:
        errors.append("ФИО не может быть пустым.")
    if not username or not re.fullmatch(r"[A-Za-z0-9_]{3,30}", username):
        errors.append("Ник: 3–30 символов, только латиница, цифры, _.")
    if "@" not in email or "." not in email.split("@")[-1]:
        errors.append("Введите корректный e-mail.")
    if not (1 <= grade <= 11):
        errors.append("Класс 1–11.")

    bdate = None
    raw = (birth_date or "").strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            bdate = datetime.strptime(raw, fmt).date()
            break
        except ValueError:
            continue
    if bdate is None:
        errors.append("Некорректная дата рождения.")

    if not errors:
        if username != user.username and db.query(User).filter(User.username == username).first():
            errors.append("Этот ник уже занят.")
        if email != user.email and db.query(User).filter(User.email == email).first():
            errors.append("Этот e-mail уже используется.")

    if errors:
        return RedirectResponse("/profile?error=" + "%20".join(errors[:1]), status_code=303)

    user.full_name = full_name
    user.username = username
    user.email = email
    user.grade = grade
    user.birth_date = bdate
    db.commit()

    return RedirectResponse("/profile?saved=1", status_code=303)


@app.post("/profile/password")
@async_endpoint
def profile_password(
    request: Request,
    old_password: str = Form(...),
    new_password: str = Form(...),
    new_password_confirm: str = Form(...),
    db: Session = Depends(get_db),
):
    user = get_current_user(request, db)
    if not user:
        return RedirectResponse("/login?next=/profile", status_code=303)

    if not verify_password(old_password, user.password_hash):
        return RedirectResponse("/profile?error=Текущий%20пароль%20неверен", status_code=303)
    if len(new_password) < 6:
        return RedirectResponse("/profile?error=Новый%20пароль%20—%20минимум%206%20символов", status_code=303)
    if new_password != new_password_confirm:
        return RedirectResponse("/profile?error=Пароли%20не%20совпадают", status_code=303)

    user.password_hash = hash_password(new_password)
    db.commit()
    return RedirectResponse("/profile?saved=1", status_code=303)


# ---------- Олимпиады ----------

@app.get("/olympiads", response_class=HTMLResponse)
@async_endpoint
def olympiads_page(request: Request, error: str = None,
                   db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    items = list_olympiads(user)

    # Какие олимпиады пользователь уже проходил
    passed_files = set()
    if user:
        rows = (db.query(OlympiadResult.filename)
                .filter(OlympiadResult.user_id == user.id)
                .all())
        passed_files = {r[0] for r in rows}

    for it in items:
        it["passed"] = it["filename"] in passed_files

    error_message = None
    if error == "grade":
        error_message = (
            "Эта олимпиада предназначена для другого класса. "
            "Вам доступны олимпиады только для вашего класса."
        )
    elif error == "login":
        error_message = "Чтобы открыть олимпиаду, войдите в аккаунт."
    elif error == "already":
        error_message = (
            "Вы уже проходили эту олимпиаду. Повторное прохождение недоступно. "
            "Результат сохранён в профиле."
        )

    return render(request, "list_items.html", {
        "current_user": user,
        "items": items,
        "section": "olympiads",
        "section_title": "Олимпиады",
        "section_description": "Выберите олимпиаду для прохождения. Доступны олимпиады для вашего класса.",
        "page_title": "Олимпиады",
        "error_message": error_message,
        "event": get_event_info(),
        "passed_files": passed_files,
    })


@app.get("/olympiads/view/{file_path:path}")
@async_endpoint
def olympiad_view(file_path: str, request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    if not user:
        return RedirectResponse(f"/login?next=/olympiads/view/{file_path}", status_code=303)

    info = parse_olympiad_filename(Path(file_path).name)
    if info["grade"] is None or info["grade"] != user.grade:
        return RedirectResponse("/olympiads?error=grade", status_code=303)

    # Проверка: уже проходил?
    filename = Path(file_path).name
    already = (db.query(OlympiadResult)
               .filter(OlympiadResult.user_id == user.id,
                       OlympiadResult.filename == filename)
               .first())
    if already:
        return RedirectResponse(
            f"/olympiads?error=already&file={filename}",
            status_code=303
        )

    return serve_file(OLYMPIADS_DIR, file_path)


# ---------- Приём результата олимпиады ----------

@app.post("/olympiads/submit")
@async_endpoint
def olympiad_submit(
    request: Request,
    filename: str = Form(...),
    correct: int = Form(...),
    total: int = Form(...),
    db: Session = Depends(get_db),
):
    user = get_current_user(request, db)
    if not user:
        raise HTTPException(status_code=401, detail="Не авторизован")

    if not (OLYMPIADS_DIR / filename).is_file():
        raise HTTPException(status_code=404, detail="Файл не найден")

    info = parse_olympiad_filename(filename)
    touch_streak(user, db)

    result = OlympiadResult(
        user_id=user.id,
        filename=filename,
        subject=info["subject"],
        grade=info["grade"],
        correct=correct,
        total=total,
        completed_at=datetime.utcnow(),
    )
    db.add(result)
    db.commit()

    return {"status": "ok", "saved": True}


# ---------- Покупка награды ----------

@app.get("/olympiads/buy", response_class=HTMLResponse)
@async_endpoint
def olympiad_buy(
    request: Request,
    filename: str,
    correct: int,
    total: int,
    db: Session = Depends(get_db),
):
    user = get_current_user(request, db)
    if not user:
        return RedirectResponse(
            f"/login?next=/olympiads/buy?filename={filename}&correct={correct}&total={total}",
            status_code=303,
        )

    filename = Path((filename or "").strip()).name
    if not (OLYMPIADS_DIR / filename).is_file():
        raise HTTPException(status_code=404, detail="Файл не найден")

    cat = get_category(correct, total)
    info = parse_olympiad_filename(filename)

    # ФИО из профиля
    participant_name = user.full_name or user.username

    # Класс из названия олимпиады
    olympiad_name = info["title"] if info["subject"] else filename.replace(".html", "")
    m = re.search(r"(\d+)\s*класс", str(olympiad_name or ""))
    grade = f"{m.group(1)} класс" if m else ""

    # Степень без слова «Диплом»
    degree_text = cat["title"].replace("Диплом ", "").replace("Сертификат участника", "участника")

    return render(request, "buy.html", {
        "current_user": user,
        "page_title": "Покупка награды",
        "filename": filename,
        "olympiad_title": olympiad_name,
        "correct": correct,
        "total": total,
        "percent": round(correct / total * 100) if total else 0,
        "reward_title": cat["title"],
        "reward_kind": cat["key"],
        "price": cat["price"],
        "participant_name": participant_name,
        "grade": grade,
        "degree_text": degree_text,
    })


@app.post("/olympiads/pay")
@async_endpoint
def olympiad_pay(
    request: Request,
    filename: str = Form(...),
    correct: int = Form(...),
    total: int = Form(...),
    db: Session = Depends(get_db),
):
    user = get_current_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=303)

    filename = Path((filename or "").strip()).name
    print(f"PAY v6 CALLED: user={user.id} filename={filename!r} correct={correct} total={total}")
    cat = get_category(correct, total)
    info = parse_olympiad_filename(filename)

    # 1. НЕ создаем новый результат, а находим лучший существующий по этой олимпиаде.
    #    Это тот же result_id, по которому потом проверяется скачивание.
    result = get_best_result(db, user.id, filename)
    if result is None:
        # На случай, если пользователь попал сюда напрямую без submit
        result = OlympiadResult(
            user_id=user.id, filename=filename, subject=info["subject"],
            grade=info["grade"], correct=correct, total=total,
            completed_at=datetime.utcnow(),
        )
        db.add(result)
        db.commit()
        db.refresh(result)

    # 1a. Если эта награда уже оплачена — сообщаем об этом ЯВНО, а не молча редиректим
    existing_paid = get_paid_order(db, user.id, filename)
    if existing_paid:
        print(f"PAY v6: order {existing_paid.id} (result_id={existing_paid.result_id}) "
              f"for {filename!r} already PAID -> profile with download link")
        return RedirectResponse(
            "/profile?paid=" + quote(filename),
            status_code=303,
        )

    # 2. Если уже есть неоплаченный заказ по этой олимпиаде — используем его,
    #    чтобы не плодить дубли в таблице заказов.
    pending = (
        db.query(Order)
        .join(OlympiadResult, Order.result_id == OlympiadResult.id)
        .filter(Order.user_id == user.id,
                OlympiadResult.filename == filename,
                Order.status == "pending")
        .first()
    )
    if pending:
        order = pending
        order.price = cat["price"]
        order.award_key = cat["key"]
    else:
        order = Order(
            user_id=user.id, result_id=result.id, award_key=cat["key"],
            price=cat["price"], participant_name=user.full_name or user.username,
            status="pending",  # Важно: НЕ paid
        )
        db.add(order)
    db.commit()
    db.refresh(order)

    # 3. Создаем платеж в ЮKassa
    shop_id = (os.getenv("YOOKASSA_SHOP_ID") or "").strip()
    secret_key = (os.getenv("YOOKASSA_SECRET_KEY") or "").strip()

    if not shop_id or not secret_key:
        return HTMLResponse(content=(
            "<h2>Платеж не настроен</h2>"
            "<p>Переменные окружения YOOKASSA_SHOP_ID и/или YOOKASSA_SECRET_KEY не заданы "
            "(проверьте Settings -> Environment Variables в Vercel и сделайте redeploy).</p>"
            "<p><a href='/profile'>Вернуться в профиль</a></p>"
        ), status_code=500)

    idempotence_key = str(uuid.uuid4())  # Ключ, чтобы не создать два одинаковых платежа
    base_url = get_base_url(request)
    print(f"PAY v4: calling Payment.create, shop_id={shop_id[:6] if shop_id else None}..., base_url={base_url}")
    try:
        payment = Payment.create({
            "amount": {"value": f"{cat['price']}.00", "currency": "RUB"},
            "confirmation": {
                "type": "redirect",
                # Возвращаем на служебную страницу, которая сама уточнит статус платежа
                "return_url": f"{base_url}/payment/return?order_id={order.id}",
            },
            "capture": True,
            "description": f"Оплата награды: {cat['title']}",
            "metadata": {"order_id": str(order.id)},
        }, idempotence_key)
    except Exception as e:
        import traceback
        traceback.print_exc()
        # Показываем РЕАЛЬНУЮ причину сбоя, а не прячем её за редиректом
        err_text = str(e).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return HTMLResponse(content=(
            "<h2>ЮKassa вернула ошибку</h2>"
            f"<pre style='white-space:pre-wrap;background:#f6f6f6;padding:12px;border-radius:8px;'>{err_text}</pre>"
            "<p><b>Частые причины:</b></p>"
            "<ul>"
            "<li>Ключи не от тестового магазина (shop id должен начинаться с <code>test_</code>).</li>"
            "<li>YOOKASSA_SECRET_KEY скопирован с лишними пробелами или не тот.</li>"
            "<li>Библиотека yookassa не указана в requirements.txt (проверь логи деплоя).</li>"
            "</ul>"
            "<p><a href='/profile'>Вернуться в профиль</a></p>"
        ), status_code=500)

    # 4. Сохраняем id платежа у заказа.
    #    Если в модели Order нет колонки payment_id — это просто присваивание
    #    обычного атрибута и оно молча игнорируется при commit.
    try:
        order.payment_id = payment.id
        db.commit()
    except Exception as e:
        db.rollback()
        print(f"Cannot store payment_id: {e}")

    # 5. Перенаправляем пользователя на страницу оплаты
    return RedirectResponse(payment.confirmation.confirmation_url, status_code=303)


@app.get("/payment/status/{order_id}")
@async_endpoint
def payment_status(order_id: int, request: Request, db: Session = Depends(get_db)):
    """Точка опроса статуса для страницы ожидания после оплаты."""
    user = get_current_user(request, db)
    if not user:
        raise HTTPException(status_code=401, detail="Не авторизован")
    order = db.query(Order).filter(Order.id == order_id, Order.user_id == user.id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    if order.status != "paid":
        sync_payment_status(order, db)
    return {"order_id": order.id, "status": order.status}


WAITING_PAGE_TMPL = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Интеллектуальный жирафик — оплата</title>
<style>
  body { margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
         background: #10151f; color: #e8e8ef; font-family: -apple-system, 'Segoe UI', Roboto, Arial, sans-serif; }
  .card { max-width: 420px; padding: 32px; margin: 20px; border-radius: 16px; text-align: center;
          background: #1a2233; box-shadow: 0 8px 30px rgba(0,0,0,.35); }
  .icon { font-size: 44px; }
  h1 { font-size: 20px; margin: 12px 0; }
  p { color: #a9b3c6; font-size: 15px; line-height: 1.5; }
  .btn-row { margin-top: 14px; }
  a.btn { display: inline-block; padding: 10px 22px; border-radius: 10px;
          background: #f5a623; color: #16181d; font-weight: 600; text-decoration: none; }
  a.btn.ghost { background: transparent; color: #f5a623; border: 1px solid #f5a62355; margin-left: 8px; }
  .spin { display: inline-block; width: 26px; height: 26px; margin-bottom: 6px;
          border: 3px solid #f5a62355; border-top-color: #f5a623; border-radius: 50%;
          animation: r 1s linear infinite; }
  @keyframes r { to { transform: rotate(360deg); } }
</style>
</head>
<body>
<div class="card">
  <div class="icon">__ICON__</div>
  <h1>__TITLE__</h1>
  <p>__TEXT__</p>
  <div class="spin" id="spin"></div>
  <br>
  <div class="btn-row">
    <a class="btn" id="dl" href="__DL_URL__">⬇ Скачать награду</a>
    <a class="btn ghost" href="/profile">Вернуться на сайт</a>
  </div>
</div>
<script>
  var DONE = false;
  function triggerDownload() {
    if (DONE) return;
    DONE = true;
    var a = document.createElement('a');
    a.href = document.getElementById('dl').href;
    a.download = '';
    document.body.appendChild(a);
    a.click();
    a.remove();
    var s = document.getElementById('spin');
    if (s) s.remove();
  }
  __SCRIPT__
</script>
</body>
</html>"""


def _download_url(filename: str) -> str:
    return "/certificate/download/" + quote(filename)


@app.get("/payment/return")
@async_endpoint
def payment_return(request: Request, order_id: int, db: Session = Depends(get_db)):
    """Страница возврата с оплаты ЮKassa.

    Если платёж уже подтверждён — запускаем скачивание и через несколько
    секунд возвращаем пользователя на сайт (в профиль).
    Если вебхук ещё не дошёл — страница ожидания опрашивает статус
    каждые 2.5 секунды и после скачивания тоже возвращает на сайт.
    """
    user = get_current_user(request, db)
    if not user:
        return RedirectResponse("/login", status_code=303)

    order = db.query(Order).filter(Order.id == order_id, Order.user_id == user.id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Заказ не найден")

    if order.status != "paid":
        sync_payment_status(order, db)

    res_row = db.query(OlympiadResult).filter(OlympiadResult.id == order.result_id).first()
    dl_url = _download_url(res_row.filename) if res_row and res_row.filename else "/profile"

    print(f"PAYMENT RETURN v12: order={order.id} status={order.status}")

    # Уходить со страницы можно только после того, как скачивание успело начаться:
    # даём браузеру ~3 секунды запаса после клика по скрытой ссылке.
    REDIRECT_DELAY_PAID = 4500    # после старта скачивания на уже оплаченном заказе
    REDIRECT_DELAY_POLL = 3500    # после старта скачивания при опросе статуса

    if order.status == "paid":
        script = (
            "window.setTimeout(triggerDownload, 1200);\n"
            "  window.setTimeout(function () { window.location.href = '/profile'; }, %d);"
            % REDIRECT_DELAY_PAID
        )
        html = (
            WAITING_PAGE_TMPL
            .replace("__ICON__", "🎉")
            .replace("__TITLE__", "Оплата прошла успешно!")
            .replace("__TEXT__", "Скачивание награды начнётся автоматически. "
                                 "Через несколько секунд вы вернётесь на сайт.")
            .replace("__DL_URL__", dl_url)
            .replace("__SCRIPT__", script)
        )
        return HTMLResponse(html)

    script = """
  function poll() {
    fetch('/payment/status/%d')
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d && d.status === 'paid') {
          triggerDownload();
          document.querySelector('h1').textContent = 'Оплата прошла успешно!';
          document.querySelector('.icon').textContent = '🎉';
          document.querySelector('p').textContent = 'Файл скачан. Через несколько секунд вы вернётесь на сайт.';
          window.setTimeout(function () { window.location.href = '/profile'; }, %d);
        } else {
          window.setTimeout(poll, 2500);
        }
      })
      .catch(function () { window.setTimeout(poll, 3000); });
  }
  window.setTimeout(poll, 1500);
""" % (order_id, REDIRECT_DELAY_POLL)

    html = (
        WAITING_PAGE_TMPL
        .replace("__ICON__", "⏳")
        .replace("__TITLE__", "Платёж обрабатывается")
        .replace("__TEXT__", "Мы уже проверяем статус оплаты. Как только ЮKassa подтвердит "
                             "платёж — файл скачается автоматически. Обычно это занимает несколько секунд.")
        .replace("__DL_URL__", dl_url)
        .replace("__SCRIPT__", script)
    )
    return HTMLResponse(html)


@app.post("/payments/yookassa/webhook")
async def yookassa_webhook(request: Request, db: Session = Depends(get_db)):
    print("=== WEBHOOK RECEIVED ===")

    try:
        body = await request.json()
        print(f"Webhook Body: {body}")
    except Exception as e:
        print(f"Error parsing JSON: {e}")
        raise HTTPException(status_code=400, detail="Bad JSON")

    event = body.get("event")
    payment_id = (body.get("object") or {}).get("id")

    if event == "payment.succeeded" and payment_id:
        # Не верим телу вебхука, а запрашиваем платеж у ЮKassa:
        # подделать подделку с чужим order_id уже невозможно.
        try:
            payment = await run_in_threadpool(
                Payment.find_one, payment_id)
        except Exception as e:
            print(f"Error fetching payment {payment_id}: {e}")
            # 500 => ЮKassa повторит уведомление позже
            raise HTTPException(status_code=500, detail="Yookassa API error")

        if payment.status == "succeeded" and payment.paid:
            metadata = payment.metadata or {}
            order_id_raw = metadata.get("order_id")

            if not order_id_raw:
                print("ERROR: No 'order_id' in payment metadata")
                return {"status": "ok"}

            try:
                order_id = int(order_id_raw)
            except (TypeError, ValueError):
                print(f"Cannot parse order_id: {order_id_raw!r}")
                return {"status": "ok"}

            try:
                await run_in_threadpool(_mark_order_paid, db, order_id, payment.id)
            except Exception as e:
                db.rollback()
                print(f"Exception during DB update: {e}")
                raise HTTPException(status_code=500, detail="DB error")
        else:
            print(f"Payment {payment_id} status from API: {payment.status}")
    else:
        print(f"Ignored event: {event}")

    return {"status": "ok"}


@app.get("/olympiads/preview.png")
@async_endpoint
def olympiad_preview_png(
    request: Request,
    filename: str,
    correct: int,
    total: int,
    db: Session = Depends(get_db),
):
    user = get_current_user(request, db)
    if not user:
        raise HTTPException(status_code=401, detail="Не авторизован")

    if not (OLYMPIADS_DIR / filename).is_file():
        raise HTTPException(status_code=404, detail="Файл не найден")

    info = parse_olympiad_filename(filename)
    olympiad_name = info["title"] if info["subject"] else filename.replace(".html", "")
    m = re.search(r"(\d+)\s*класс", str(olympiad_name or ""))
    grade = f"{m.group(1)} класс" if m else ""

    participant_name = user.full_name or user.username

    # Генерируем PDF во временный файл
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
    tmp.close()

    generate_certificate(
        username=participant_name,
        olympiad_name=olympiad_name,
        grade=grade,
        correct=correct,
        total=total,
        output_path=Path(tmp.name),
    )

    # PDF -> PNG через PyMuPDF (без Poppler)
    doc = pymupdf.open(tmp.name)
    page = doc[0]
    pix = page.get_pixmap(dpi=120)   # 120 DPI достаточно для превью
    png_bytes = pix.tobytes("png")
    doc.close()
    os.unlink(tmp.name)

    return Response(content=png_bytes, media_type="image/png")


@app.get("/courses", response_class=HTMLResponse)
@async_endpoint
def courses_page(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    return render(request, "list_items.html", {
        "current_user": user,
        "items": [{"filename": f["filename"], "title": f["title"],
                   "grade": None, "subject": None,
                   "available": True, "reason": None, "passed": False}
                  for f in list_html_files(COURSES_DIR)],
        "section": "courses",
        "section_title": "Курсы",
        "section_description": "Выберите курс для прохождения.",
        "page_title": "Курсы",
        "error_message": None,
        "event": None,
    })


@app.get("/courses/view/{file_path:path}")
@async_endpoint
def course_view(file_path: str, request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    if not user:
        return RedirectResponse(f"/login?next=/courses/view/{file_path}", status_code=303)

    filename = Path(file_path).name
    visit = db.query(CourseVisit).filter(
        CourseVisit.user_id == user.id,
        CourseVisit.filename == filename,
    ).first()
    title = Path(filename).stem.replace("_", " ").replace("-", " ").strip().title()

    if visit:
        visit.last_visited_at = datetime.utcnow()
        visit.visits = (visit.visits or 1) + 1
    else:
        visit = CourseVisit(
            user_id=user.id,
            filename=filename,
            title=title,
        )
        db.add(visit)

    touch_streak(user, db)
    db.commit()

    return serve_file(COURSES_DIR, file_path)


@app.get("/certificate/{filename}", response_class=HTMLResponse)
@async_endpoint
def certificate_page(filename: str, request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    if not user:
        return RedirectResponse(f"/login?next=/certificate/{filename}", status_code=303)

    result = get_best_result(db, user.id, filename)

    if not result:
        raise HTTPException(status_code=404, detail="Сертификат не найден")

    info = parse_olympiad_filename(filename)
    pct = round((result.correct / result.total) * 100) if result.total else 0

    if pct >= 90:
        level, level_label = "gold", "Победитель"
    elif pct >= 70:
        level, level_label = "silver", "Призёр"
    else:
        level, level_label = "bronze", "Участник"

    return render(request, "certificate.html", {
        "current_user": user,
        "page_title": "Сертификат",
        "filename": filename,
        "subject": info["subject"] or filename,
        "grade": info["grade"],
        "correct": result.correct,
        "total": result.total,
        "percent": pct,
        "level": level,
        "level_label": level_label,
        "date": result.completed_at.strftime("%d.%m.%Y"),
    })


# ---------- Скачивание сертификата ----------

@app.get("/certificate/download/{filename}")
@async_endpoint
def certificate_download(filename: str, request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    if not user:
        raise HTTPException(status_code=401, detail="Не авторизован")

    filename = Path((filename or "").strip()).name
    result = get_best_result(db, user.id, filename)
    if not result:
        raise HTTPException(status_code=404, detail="Результат не найден")

    # Ищем оплаченный заказ по filename, а не только по конкретному result_id —
    # так совпадают любые результаты по одной и той же олимпиаде
    order = get_paid_order(db, user.id, filename)

    if not order:
        raise HTTPException(status_code=403, detail="Награда не оплачена")

    info = parse_olympiad_filename(filename)
    olympiad_name = info["title"] if info["subject"] else filename.replace(".html", "")
    m = re.search(r"(\d+)\s*класс", str(olympiad_name or ""))
    grade = f"{m.group(1)} класс" if m else ""

    participant_name = user.full_name or user.username

    # Генерируем PDF
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
    tmp.close()

    cat = generate_certificate(
        username=participant_name,
        olympiad_name=olympiad_name,
        grade=grade,
        correct=result.correct,
        total=result.total,
        output_path=Path(tmp.name),
    )

    # Отдаем файл на скачивание
    return FileResponse(
        tmp.name,
        media_type="application/pdf",
        filename=f"{cat['key']}_{user.username}.pdf",
        background=BackgroundTask(lambda: os.unlink(tmp.name)),
    )


# ---------- Информационные страницы ----------

def render_info(request, db, title, description, key):
    user = get_current_user(request, db)
    return render(request, "static_page.html", {
        "current_user": user,
        "page_title": title,
        "page_heading": title,
        "page_description": description,
        "page_key": key,
    })


@app.get("/publications", response_class=HTMLResponse)
@async_endpoint
def publications(request: Request, db: Session = Depends(get_db)):
    return render_info(request, db, "Публикации",
                       "Научные и методические публикации.", "publications")


@app.get("/certificates", response_class=HTMLResponse)
@async_endpoint
def certificates(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    if not user:
        return RedirectResponse("/login?next=/certificates", status_code=303)

    # 1. Получаем все результаты олимпиад пользователя
    results = (db.query(OlympiadResult)
               .filter(OlympiadResult.user_id == user.id)
               .order_by(OlympiadResult.completed_at.desc())
               .all())

    # 2. Получаем все оплаченные заказы пользователя
    orders = (db.query(Order)
              .filter(Order.user_id == user.id, Order.status == "paid")
              .all())

    # Оплаченность проверяем по filename олимпиады (единая логика со всем сайтом)
    certificates_list = []
    for r in results:
        order = get_paid_order(db, user.id, r.filename)

        # Если результат меньше 50%, сертификат не положен (по вашей логике)
        pct = round((r.correct / r.total) * 100) if r.total else 0

        cert_data = {
            "filename": r.filename,
            "subject": r.subject or r.filename,
            "grade": r.grade,
            "percent": pct,
            "completed_at": r.completed_at,
            "is_paid": order is not None,
            "order": order,
            "can_download": pct >= 50 and order is not None
        }
        certificates_list.append(cert_data)

    # Если сертификатов (результатов) нет вообще
    if not certificates_list:
        return render(request, "certificates.html", {
            "current_user": user,
            "page_title": "Сертификаты",
            "certificates": [],
            "has_any_results": False,
        })

    return render(request, "certificates.html", {
        "current_user": user,
        "page_title": "Сертификаты",
        "certificates": certificates_list,
        "has_any_results": True,
    })


@app.get("/preparation", response_class=HTMLResponse)
@async_endpoint
def preparation(request: Request, db: Session = Depends(get_db)):
    return render_info(request, db, "Подготовка к олимпиадам",
                       "Материалы для подготовки.", "preparation")


@app.get("/regulations", response_class=HTMLResponse)
@async_endpoint
def regulations(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    return render(request, "regulations.html", {
        "current_user": user,
        "page_title": "Положения мероприятий",
    })


@app.get("/about", response_class=HTMLResponse)
@async_endpoint
def about_page(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    return render(request, "about.html", {
        "current_user": user,
        "page_title": "О нас",
    })


@app.get("/achievements", response_class=HTMLResponse)
@async_endpoint
def all_achievements(request: Request, db: Session = Depends(get_db)):
    user = get_current_user(request, db)
    if not user:
        return RedirectResponse("/login?next=/achievements", status_code=303)

    stats = compute_stats(user, db)

    all_ach = []

    # --- Достижения за олимпиады ---
    if stats["olympiads_done"] >= 1:
        all_ach.append({"icon": "🎉", "title": "Первый шаг", "desc": "Пройдена первая олимпиада", "unlocked": True})
    else:
        all_ach.append({"icon": "🎉", "title": "Первый шаг", "desc": "Пройдена первая олимпиада", "unlocked": False})

    if stats["olympiads_done"] >= 5:
        all_ach.append({"icon": "🥉", "title": "Первые шаги", "desc": "Пройдено 5 олимпиад", "unlocked": True})
    else:
        all_ach.append({"icon": "🥉", "title": "Первые шаги", "desc": "Пройдено 5 олимпиад", "unlocked": False})

    if stats["olympiads_done"] >= 10:
        all_ach.append({"icon": "🥈", "title": "Уверенный старт", "desc": "Пройдено 10 олимпиад", "unlocked": True})
    else:
        all_ach.append({"icon": "🥈", "title": "Уверенный старт", "desc": "Пройдено 10 олимпиад", "unlocked": False})

    if stats["olympiads_done"] >= 15:
        all_ach.append({"icon": "🥇", "title": "Опытный боец", "desc": "Пройдено 15 олимпиад", "unlocked": True})
    else:
        all_ach.append({"icon": "🥇", "title": "Опытный боец", "desc": "Пройдено 15 олимпиад", "unlocked": False})

    # --- Достижения за задачи ---
    if stats["tasks_solved"] >= 50:
        all_ach.append({"icon": "💯", "title": "Полтинник", "desc": "Решено 50 задач", "unlocked": True})
    else:
        all_ach.append({"icon": "💯", "title": "Полтинник", "desc": "Решено 50 задач", "unlocked": False})

    if stats["tasks_solved"] >= 100:
        all_ach.append({"icon": "🏅", "title": "Сотка", "desc": "Решено 100 задач", "unlocked": True})
    else:
        all_ach.append({"icon": "🏅", "title": "Сотка", "desc": "Решено 100 задач", "unlocked": False})

    # --- Достижения за серию ---
    if stats["streak_days"] >= 3:
        all_ach.append({"icon": "🔥", "title": "Три дня подряд", "desc": "3 дня активности подряд", "unlocked": True})
    else:
        all_ach.append({"icon": "🔥", "title": "Три дня подряд", "desc": "3 дня активности подряд", "unlocked": False})

    if stats["streak_days"] >= 7:
        all_ach.append({"icon": "⚡", "title": "Неделя подряд", "desc": "7 дней подряд", "unlocked": True})
    else:
        all_ach.append({"icon": "⚡", "title": "Неделя подряд", "desc": "7 дней подряд", "unlocked": False})

    # --- Достижения за курсы и награды ---
    if stats["courses_started"] >= 1:
        all_ach.append({"icon": "📘", "title": "Первый курс", "desc": "Начат первый курс", "unlocked": True})
    else:
        all_ach.append({"icon": "📘", "title": "Первый курс", "desc": "Начат первый курс", "unlocked": False})

    return render(request, "achievements.html", {
        "current_user": user,
        "page_title": "Все достижения",
        "achievements": all_ach
    })

# https://chat.deepseek.com/share/22jvdiogf2xiy2v8jf
