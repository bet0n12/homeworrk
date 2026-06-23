import asyncio
import urllib.parse
from typing import List, Dict, Any
from fastapi import FastAPI, HTTPException, status, Depends, Query
from pydantic import BaseModel
import httpx
from bs4 import BeautifulSoup
import os
from dotenv import load_dotenv
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from database import engine, Base, get_db
import models
from services.oylan import send_message
from services.chat import save_message, get_history
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
import urllib.parse
from curl_cffi import requests as curl_requests  # <-- Импортируем вместо httpx



load_dotenv()

MY_API_KEY = os.getenv("OYLAN_API_KEY")
OLX_CLIENT_SECRET = os.getenv("OLX_CLIENT_SECRET")
OLX_CLIENT_ID = os.getenv("OLX_CLIENT_ID")
OLX_REDIRECT_URI = os.getenv(
    "OLX_REDIRECT_URI",
    "https://word-stress-untaxed.ngrok-free.dev/auth/callback")
OLX_TOKEN = None  # Сюда бэкенд сам сохранит ключ после авторизации


print(f"--- DEBUG: OLX_CLIENT_ID = {OLX_CLIENT_ID} ---")
print(f"--- DEBUG: OLX_REDIRECT_URI = {OLX_REDIRECT_URI} ---")

app = FastAPI(
    title="Oylan API",
    description="Полный бэкенд для ИИ-ассистента по подбору комплектующих ПК и агрегации цен в Казахстане",
    version="1.0.0"
)


# --- ВСЕ МОДЕЛИ ДАННЫХ (Pydantic Схемы) ---


class MarketSearchRequest(BaseModel):
    component_name: str
    market_type: str = "all"
    token: Optional[str] = None  # <-- Добавляем поле для ключа OLX

class ChatRequest(BaseModel):
    message: str
    session_id: str = 'default'

from typing import Optional

# Начиная с 38-й строки (или где он у тебя объявлен):
class PCConfigRequest(BaseModel):
    budget: int
    target_games: str
    current_specs: str
    component_to_upgrade: str
    city: Optional[str] = None  # теперь не обязателен — определится сам

class ComponentList(BaseModel):
    cpu: str | None = None
    motherboard: str | None = None
    ram: str | None = None
    gpu: str | None = None
    psu_wattage: int | None = None

class BottleneckRequest(BaseModel):
    cpu: str
    gpu: str
    resolution: str = "1080p"
    target_game: str
    

class SaveBuildRequest(BaseModel):
    title: str
    components: ComponentList
    total_price: int


# --- ИМИТАЦИЯ БАЗЫ ДАННЫХ В ПАМЯТИ (In-Memory DB) ---

# История переписок
chat_histories: Dict[str, List[Dict[str, str]]] = {
    "demo-session-123": [
        {"role": "user", "message": "Привет! Помоги собрать ПК для Rust"},
        {"role": "assistant", "message": "Привет! Какой у тебя бюджет?"}
    ]
}

# Сохраненные сборки пользователей
saved_builds: Dict[int, Dict[str, Any]] = {}
build_id_counter = 1

# Наш локальный каталог железа
hardware_db = {
    "gpu": [
        {"id": 1, "name": "NVIDIA GeForce RTX 5070", "price": 320000, "specs": "12GB VRAM"},
        {"id": 2, "name": "NVIDIA GeForce RTX 4060 Ti", "price": 210000, "specs": "8GB VRAM"}
    ],
    "cpu": [
        {"id": 3, "name": "AMD Ryzen 7 7800X3D", "price": 220000, "specs": "8 cores, 16 threads"},
        {"id": 4, "name": "Intel Core i5-14600K", "price": 180000, "specs": "14 cores"}
    ]
}


# --- ФУНКЦИИ-ПАРСЕРЫ (Scrapers) ---

async def parse_shop_kz(component_name: str) -> list:
    """
    Прямой запрос к поисковому API Diginetica, который использует shop.kz.
    Исправлена обработка строковых цен формата '196990.0'.
    """
    safe_query = urllib.parse.quote_plus(component_name)
    
    url = (
        f"https://sort.diginetica.net/search?"
        f"apiKey=Z72L941338"
        f"&strategy=advanced_xname%2Czero_queries"
        f"&fullData=true"
        f"&withCorrection=true"
        f"&size=3"
        f"&regionId=global"
        f"&st={safe_query}"
        f"&lang=ru"
        f"&sort=DEFAULT"
    )
    
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json"
    }
    results = []

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(url, headers=headers)
        
        if response.status_code != 200:
            return results

        data = response.json()
        products = data.get("products", [])
        
        for prod in products:
            title = prod.get("name")
            price = prod.get("price")
            
            href = prod.get("link_url") or ""
            link = f"https://shop.kz{href}" if href.startswith("/") else href
            
            if title and price is not None:
                try:
                    # Сначала парсим в float (чтобы съесть '.0'), затем приводим к int
                    price_kzt = int(float(price))
                    
                    results.append({
                        "source": "Белый Ветер (shop.kz)",
                        "condition": "Новый",
                        "title": title,
                        "price_kzt": price_kzt,
                        "link": link
                    })
                except (ValueError, TypeError):
                    continue  # Если попался совсем кривой формат, пропускаем одну позицию
                    
    except Exception as e:
        print(f"Ошибка при работе с API поиска shop.kz: {e}")

    return results


# =====================================================================
# 1. ТВОИ ОРИГИНАЛЬНЫЕ ЭНДПОИНТЫ (Полностью сохранены)
# =====================================================================




def detect_user_location() -> dict:
    """Определение местоположения пользователя.
    Сейчас заглушка; позже можно подключить IP-геолокацию (ip-api.com, ipinfo.io)."""
    return {"city": "Астана", "country": "Казахстан"}

@app.on_event('startup')
async def startup():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)



@app.get("/")
def root():
    return {"message": "Oylan assistant is running!"}

@app.get("/health")
def health():
    return {"status": "ok"}
 
# Отрезок кода в main.py для обычного чата:

@app.post('/chat')
async def chat(req: ChatRequest, db: AsyncSession = Depends(get_db)):
    if not req.message.strip():
        raise HTTPException(400, detail='Message cannot be empty')
    try:
        history = await get_history(db, req.session_id)
        reply   = await send_message(req.message, history)
        await save_message(db, req.session_id, 'user', req.message)
        await save_message(db, req.session_id, 'assistant', reply)
        return {'reply': reply, 'session_id': req.session_id}
    except Exception as e:
        raise HTTPException(500, detail=str(e))
 
@app.get('/history/{session_id}')
async def history(session_id: str, db: AsyncSession = Depends(get_db)):
    msgs = await get_history(db, session_id, limit=50)
    return {'session_id': session_id, 'messages': msgs}
    
@app.get("/user/location")
def get_user_location():
    # оставляем эндпойнт для фронтенда, но логика теперь общая
    return detect_user_location()
    

@app.post("/assistant/pc_config")
async def analyze_pc_config(req: PCConfigRequest):
    if req.budget <= 0:
        raise HTTPException(status_code=400, detail="Бюджет должен быть больше 0")

    city = req.city or "Алматы"

    # 1. Защита от мусора (если all - в магазин не идем)
    bad_queries = ["all", "всё", "все", "пк", "pc", "компьютер", "сборка", "апгрейд", ""]
    query = req.component_to_upgrade.strip().lower()
    
    shop_results = []
    items_context = "Товары не гуглились."

    if query not in bad_queries:
        try:
            shop_results = await parse_shop_kz(req.component_to_upgrade)
            if shop_results:
                # ВАЖНО: собираем всё БЕЗ переносов строк (\n), просто через запятую
                items_context = "Товары в магазине: " + ", ".join([
                    f"{i.get('title', 'Товар')} ({i.get('price_kzt', 0)} тг)" 
                    for i in shop_results[:3]  # Берем всего 3 штуки, чтобы строка была короткой!
                ])
        except Exception as e:
            print(f"Ошибка парсера: {e}")

    # 2. Чистим входные данные от возможных переносов строк, которые ввел юзер
    clean_specs = req.current_specs.replace("\n", " ").replace("\r", " ")
    clean_games = req.target_games.replace("\n", " ").replace("\r", " ")

    # 3. СТРОГО ОДНОСТРОЧНЫЙ ПРОМПТ ДЛЯ DATA=DATA
    # Никаких \n внутри f-строки. Всё пишем в одну сплошную линию.
    prompt = f"Апгрейд ПК ({city}). Бюджет: {req.budget} тг. Что меняем: {req.component_to_upgrade}. Текущее железо: {clean_specs}. Игры: {clean_games}. {items_context} Инструкция: Сделай краткий разбор совместимости и предложи точные модели CPU, GPU, RAM. Без пультов и чехлов."

    # Ограничиваем длину промпта (например, до 600 символов), чтобы форма точно не лопнула
    prompt = prompt[:600]

    # 4. Отправка (в oylan.py у тебя остается data=data)
    try:
        ai_reply = await send_message(prompt)
        return {
            "status": "success",
            "city": city,
            "budget_analyzed": req.budget,
            "ai_expert_advice": ai_reply,
            "shop_kz_availability": shop_results
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Ошибка Oylan: {str(e)}")
# =====================================================================
# 2. ДОБАВЛЕННЫЕ ЭНДПОИНТЫ (Интеграции, Анализ, История)
# =====================================================================

# --- Авторизация OLX ---

from fastapi import FastAPI, Query

@app.get("/auth/callback")
async def olx_callback(
    code: str = Query(...),           
    state: str = Query(None)          
):
    global OLX_TOKEN
    token_url = "https://www.olx.kz/api/open/oauth/token"
    
    payload = {
        "grant_type": "authorization_code",
        "client_id": OLX_CLIENT_ID,
        "client_secret": OLX_CLIENT_SECRET,
        "code": code,
        "scope": "v2 read write",
        "redirect_uri": OLX_REDIRECT_URI  # <-- ВОТ ЭТОГО НЕ ХВАТАЛО
    }

    async with curl_requests.AsyncSession() as client:
        response = await client.post(token_url, json=payload, impersonate="chrome")
        
    if response.status_code == 200:
        token_data = response.json()
        OLX_TOKEN = token_data.get("access_token")
        return {
            "status": "success", 
            "message": "Успешно авторизовано в OLX! Теперь можно искать объявления.", 
            "access_token_preview": f"{OLX_TOKEN[:10]}..." if OLX_TOKEN else "None"
        }
    else:
        raise HTTPException(
            status_code=response.status_code, 
            detail=f"Ошибка авторизации OLX: {response.text}"
        )

# --- Управление сессиями и историей чата ---

@app.get("/chat/history/{session_id}")
def get_chat_history(session_id: str):
    """Загрузить историю сообщений для сохранения контекста ИИ"""
    if session_id not in chat_histories:
        chat_histories[session_id] = []
    return {"session_id": session_id, "history": chat_histories[session_id]}

@app.delete("/chat/history/{session_id}")
def clear_chat_history(session_id: str):
    """Удалить историю сессии (команда 'начать сначала')"""
    if session_id in chat_histories:
        chat_histories[session_id] = []
        return {"status": "success", "message": f"History for session {session_id} cleared."}
    raise HTTPException(status_code=404, detail="Session not found")


# --- Модули анализа и калькуляторы ---

@app.post("/assistant/check_compatibility")
def check_compatibility(components: ComponentList):
    """Техническая проверка совместимости выбранных комплектующих"""
    warnings = []
    errors = []
    
    if components.gpu and "5070" in components.gpu and components.psu_wattage:
        if components.psu_wattage < 650:
            warnings.append("Рекомендуемая мощность БП для RTX 5070 — от 650W. Текущего блока может не хватить.")
            
    if components.cpu and components.motherboard:
        if "Ryzen" in components.cpu and "LGA" in components.motherboard:
            errors.append("Процессор AMD Ryzen физически в сокет Intel (LGA) не встанет.")

    return {
        "status": "compatible" if not errors else "incompatible",
        "errors": errors,
        "warnings": warnings
    }

@app.post("/assistant/bottleneck_analysis")
def analyze_bottleneck(req: BottleneckRequest):
    """Калькулятор баланса процессора и видеокарты с упором на игры"""
    is_cpu_bound = req.target_game.lower() in ["rust", "valorant", "cs2", "minecraft"]
    
    if "i3" in req.cpu.lower() and "5070" in req.gpu and is_cpu_bound:
        percentage = 25
        limiting = "cpu"
        text = f"В {req.target_game} связка несбалансирована: слабый процессор ограничит возможности видеокарты RTX 5070."
    else:
        percentage = 5
        limiting = "none"
        text = f"Процессор и видеокарта отлично дополняют друг друга в {req.target_game} ({req.resolution})."

    return {
        "bottleneck_percentage": percentage,
        "limiting_component": limiting,
        "ai_analysis": text
    }


# --- Маркетплейсы и Каталог ---

@app.post("/api/market/search")
async def search_market_prices(req: MarketSearchRequest):
    """Агрегатор цен, запускающий живой парсинг магазинов КЗ и поиск б/у вариантов"""
    global OLX_TOKEN
    all_offers = []
    tasks = []
    
    if req.market_type in ["all", "new"]:
        tasks.append(parse_shop_kz(req.component_name))
        
    if req.market_type in ["all", "used"]:
        if OLX_TOKEN:
            try:
                async with curl_requests.AsyncSession() as client:
                    safe_name = urllib.parse.quote(req.component_name)
                    olx_url = f"https://api.olx.kz/api/open/v2/products?q={safe_name}"
                    
                    headers = {
                        "Authorization": f"Bearer {OLX_TOKEN}",
                        "Version": "2.0"
                    }
                    
                    response = await client.get(olx_url, headers=headers, impersonate="chrome")
                    
                    if response.status_code == 200:
                        olx_data = response.json()
                        data_items = olx_data.get("data", [])
                        
                        if not data_items:
                            # Ошибка 1: Если OLX прислал пустой список или структуру без ключа "data"
                            all_offers.append({
                                "source": "OLX.kz (Пустой ответ)",
                                "condition": "Б/У",
                                "title": f"Ничего не найдено. Ответ OLX: {str(olx_data)[:100]}",
                                "price_kzt": 0,
                                "link": "#"
                            })
                        
                        for item in data_items:
                            all_offers.append({
                                "source": "OLX.kz",
                                "condition": "Б/У",
                                "title": item.get("title"),
                                "price_kzt": item.get("price", {}).get("value", 0),
                                "link": item.get("url")
                            })
                    else:
                        # Ошибка 2: Если OLX вернул ошибку (например, 401 или 403)
                        all_offers.append({
                            "source": f"OLX.kz (Ошибка {response.status_code})",
                            "condition": "Б/У",
                            "title": f"Текст ошибки от OLX: {response.text[:150]}",
                            "price_kzt": 0,
                            "link": "#"
                        })
            except Exception as e:
                # Ошибка 3: Если упал сам Python код запроса
                all_offers.append({
                    "source": "OLX.kz (Критический сбой кода)",
                    "condition": "Б/У",
                    "title": f"Исключение: {str(e)}",
                    "price_kzt": 0,
                    "link": "#"
                })
        else:
            all_offers.append({
                "source": "OLX.kz (демо — требуется авторизация)",
                "condition": "Б/У",
                "title": f"Видеокарта {req.component_name} б/у, коробка есть",
                "price_kzt": 140000,
                "link": "https://www.olx.kz"
            })

    if tasks:
        results_lists = await asyncio.gather(*tasks)
        for res_list in results_lists:
            all_offers.extend(res_list)

    all_offers.sort(key=lambda x: x["price_kzt"])

    return {
        "query": req.component_name,
        "total_results": len(all_offers),
        "offers": all_offers
    }

    # Выполняем параллельный сбор данных с Белого Ветра
    if tasks:
        results_lists = await asyncio.gather(*tasks)
        for res_list in results_lists:
            all_offers.extend(res_list)

    # Сортируем все найденные товары по возрастанию цены
    all_offers.sort(key=lambda x: x["price_kzt"])

    return {
        "query": req.component_name,
        "total_results": len(all_offers),
        "offers": all_offers
    }

@app.get("/api/components/{category}")
def get_components_by_category(category: str):
    """Вывод деталей из локальной базы комплектующих"""
    cat = category.lower()
    if cat not in hardware_db:
        raise HTTPException(status_code=404, detail="Категория не найдена. Доступны: cpu, gpu")
    return {"category": cat, "items": hardware_db[cat]}

@app.get("/api/components/search")
def search_components(query: str):
    """Внутренний поиск по названиям комплектующих базы бэкенда"""
    results = []
    for category, items in hardware_db.items():
        for item in items:
            if query.lower() in item["name"].lower():
                results.append({"category": category, **item})
    return {"query": query, "results": results}


# --- Сохранение и шеринг готовых сборок ---

@app.post("/builds/save", status_code=status.HTTP_201_CREATED)
def save_build(req: SaveBuildRequest):
    """Сохранить сборку в базу данных и сгенерировать ссылку доступа"""
    global build_id_counter
    
    new_build = {
        "id": build_id_counter,
        "title": req.title,
        "components": req.components.dict(),
        "total_price": req.total_price
    }
    
    saved_builds[build_id_counter] = new_build
    build_id_counter += 1
    
    return {
        "status": "saved",
        "build_id": new_build["id"],
        "url": f"/builds/{new_build['id']}"
    }

@app.get("/builds/{build_id}")
def get_saved_build(build_id: int):
    """Загрузить сохраненную конфигурацию ПК по её уникальному ID"""
    if build_id not in saved_builds:
        raise HTTPException(status_code=404, detail="Выбранная сборка ПК не найдена")
    return saved_builds[build_id]

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",      # React dev
        "http://localhost:3000",      # альтернативный порт
        "https://your-app.vercel.app" # продакшн
    ],
    allow_credentials=True,
    allow_methods=['*'],
    allow_headers=['*'],
)

@app.get("/auth/olx/login")
def olx_login():
    # Безопасно кодируем ссылку: https://... превратится в https%3A%2F%2F...
    safe_redirect = urllib.parse.quote(OLX_REDIRECT_URI)
    
    olx_auth_url = (
        f"https://www.olx.kz/oauth/authorize/?"
        f"client_id={OLX_CLIENT_ID}"
        f"&response_type=code"
        f"&redirect_uri={safe_redirect}"
        f"&scope=v2+read+write"
    )
    return RedirectResponse(url=olx_auth_url)