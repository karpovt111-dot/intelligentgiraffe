from http.server import BaseHTTPRequestHandler
import json
import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from database import Order # Импортируем модель заказа
from datetime import datetime

# Подключаемся к базе напрямую
DATABASE_URL = os.getenv("DATABASE_URL")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg2://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg2://", 1)
if "sslmode" not in DATABASE_URL:
    DATABASE_URL += "?sslmode=require"

engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(bind=engine)

class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        # 1. Читаем тело запроса
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        
        try:
            data = json.loads(body)
            print("=== WEBHOOK RECEIVED IN API ===")
            print(f"Event: {data.get('event')}")
            
            # 2. Если оплата прошла
            if data.get("event") == "payment.succeeded":
                metadata = data.get("object", {}).get("metadata", {})
                order_id = metadata.get("order_id")
                print(f"Order ID from YooKassa: {order_id}")
                
                if order_id:
                    db = SessionLocal()
                    try:
                        # 3. Ищем заказ в базе и меняем статус
                        order = db.query(Order).filter(Order.id == int(order_id)).first()
                        if order:
                            print(f"Order found! Current status: {order.status}")
                            if order.status != "paid":
                                order.status = "paid"
                                order.paid_at = datetime.utcnow()
                                db.commit()
                                print(f"SUCCESS: Order {order_id} marked as PAID")
                        else:
                            print(f"ERROR: Order {order_id} not found in DB")
                    finally:
                        db.close()
        except Exception as e:
            print(f"Error: {e}")

        # 4. Отвечаем ЮKassa, что всё ок
        self.send_response(200)
        self.send_header('Content-type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps({"status": "ok"}).encode('utf-8'))
