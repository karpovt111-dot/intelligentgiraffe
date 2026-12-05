import os
from sqlalchemy import create_engine, Column, Integer, String, DateTime, Date, ForeignKey
from sqlalchemy.orm import declarative_base, sessionmaker, relationship
from datetime import datetime

# Получаем URL базы данных
DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL")

if not DATABASE_URL:
    raise ValueError("КРИТИЧЕСКАЯ ОШИБКА: Переменная DATABASE_URL не найдена в окружении Vercel!")

# Заменяем префикс на явный psycopg2
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg2://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg2://", 1)

# Добавляем sslmode=require, если его нет (Neon требует SSL)
if "sslmode" not in DATABASE_URL:
    DATABASE_URL += "?sslmode=require" if "?" not in DATABASE_URL else "&sslmode=require"

# Отладочный вывод (будет виден в логах)
print(f"DEBUG: Connecting to DB with URL starting with: {DATABASE_URL[:20]}...")

engine = create_engine(
    DATABASE_URL,
    # --- Ключевые настройки для стабильности ---
    pool_pre_ping=True,       # Проверять соединение перед каждым использованием (лечит "отключения")
    pool_recycle=240,         # Принудительно обновлять соединения каждые 4 минуты (до того, как Neon "уснет")
    pool_size=2,              # Маленький пул для serverless (Vercel)
    max_overflow=0,           # Без "переполнения", чтобы не создавать лишние соединения
    pool_timeout=10,          # Быстрый таймаут, чтобы не ждать вечно
    # --- Дополнительные параметры для надежности ---
    connect_args={
        "connect_timeout": 10,
        "keepalives": 1,
        "keepalives_idle": 60,
        "keepalives_interval": 10,
        "keepalives_count": 5,
    }
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()

class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    full_name = Column(String, nullable=False)
    username = Column(String, unique=True, nullable=False, index=True)
    email = Column(String, unique=True, nullable=False, index=True)
    password_hash = Column(String, nullable=False)
    grade = Column(Integer, nullable=False)
    birth_date = Column(Date, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    last_login = Column(DateTime, default=datetime.utcnow)
    last_activity_date = Column(Date, nullable=True)
    streak_days = Column(Integer, default=0)

    results = relationship("OlympiadResult", back_populates="user")
    course_visits = relationship("CourseVisit", back_populates="user")
    orders = relationship("Order", back_populates="user")

class OlympiadResult(Base):
    __tablename__ = "olympiad_results"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    filename = Column(String, nullable=False)
    subject = Column(String, nullable=True)
    grade = Column(Integer, nullable=True)
    correct = Column(Integer, default=0)
    total = Column(Integer, default=0)
    completed_at = Column(DateTime, default=datetime.utcnow)
    user = relationship("User", back_populates="results")

class CourseVisit(Base):
    __tablename__ = "course_visits"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    filename = Column(String, nullable=False)
    title = Column(String, nullable=True)
    first_visited_at = Column(DateTime, default=datetime.utcnow)
    last_visited_at = Column(DateTime, default=datetime.utcnow)
    visits = Column(Integer, default=1)
    user = relationship("User", back_populates="course_visits")

class Order(Base):
    __tablename__ = "orders"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    result_id = Column(Integer, ForeignKey("olympiad_results.id"), nullable=False, index=True)
    award_key = Column(String, nullable=False)
    price = Column(Integer, nullable=False)
    participant_name = Column(String, nullable=False)
    status = Column(String, default="pending", nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    paid_at = Column(DateTime, nullable=True)
    user = relationship("User", back_populates="orders")

def init_db():
    print("!!! ВНИМАНИЕ: УДАЛЕНИЕ ВСЕХ ТАБЛИЦ !!!")
    Base.metadata.drop_all(bind=engine)  # <-- ЭТА СТРОКА УДАЛЯЕТ ВСЁ
    Base.metadata.create_all(bind=engine) # Создает пустые таблицы заново
    print("!!! БАЗА ДАННЫХ ОЧИЩЕНА !!!")
