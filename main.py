import asyncio
import json
import logging
import re
import random
import aiohttp
from typing import Dict, List, Optional, Set
from ddgs import DDGS
from openai import AsyncOpenAI
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton

# =====================================================================
# CONFIGURATION
# Рекомендація: перенеси секрети (ключі/токени) в змінні оточення
# (os.getenv("OPENAI_API_KEY") тощо), щоб вони не лежали відкритим текстом
# у коді, особливо якщо файл потрапить у публічний репозиторій.
# =====================================================================
OPENAI_API_KEY = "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"
TELEGRAM_BOT_TOKEN = "8628836250:AAE6CQDF113asT3JkMejzx03wTJxFK4LXxE"
ADMIN_CHAT_ID = 8984958620    # Ваш особистий Telegram ID

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

client = AsyncOpenAI(api_key=OPENAI_API_KEY)
bot = Bot(token=TELEGRAM_BOT_TOKEN)
dp = Dispatcher()

ALLOWED_USERS = set([ADMIN_CHAT_ID])
USERNAMES_MAP = {}

user_sessions: Dict[int, dict] = {}

# =====================================================================
# КОНКУРЕНТНІСТЬ
# Раніше все робилось строго послідовно (city -> niche -> query -> candidate)
# з сумарними sleep() на кожному кроці — звідси й повільність. Тепер пошукові
# запити, обробка кандидатів і ніші йдуть паралельно, обмежені семафорами,
# щоб не спамити пошук/сайти/OpenAI занадто агресивно і не словити бан.
# =====================================================================
SEARCH_SEMAPHORE = asyncio.Semaphore(12)      # одночасні пошукові запити (DDGS)
CANDIDATE_SEMAPHORE = asyncio.Semaphore(8)    # одночасна обробка кандидатів (фетч сторінок + GPT)
NICHE_SEMAPHORE = asyncio.Semaphore(4)        # скільки ніш скануємо одночасно
GPT_SEMAPHORE = asyncio.Semaphore(6)          # одночасні запити до OpenAI


def get_session(user_id: int) -> dict:
    if user_id not in user_sessions:
        user_sessions[user_id] = {
            "scanning": False,
            "task": None,
            "filters": {
                "categories": [],
                "cities": [],
                "min_price": 0
            },
            "seen_leads": set(),
            "seen_urls": set(),
            "send_lock": asyncio.Lock(),  # серіалізує відправку повідомлень одному юзеру (Telegram flood-limit)
        }
    return user_sessions[user_id]


# =====================================================================
# НІШІ ТА КАТЕГОРІЇ
# Прибрано ніші, аудиторія яких сама здатна зробити собі сайт/бота
# (діджитал-агенції, CRM-інтегратори і т.п.) — вони не є цільовими лідами.
# =====================================================================
CATEGORIES = {
    "construction": "🏗 Будівництво та ремонт",
    "auto": "🚗 Авто та логістика",
    "b2b": "⚖️ Юриспруденція та B2B",
    "services": "📦 Оренда та послуги",
    "med": "🏥 Медицина та спец-послуги"
}

ALL_NICHES = [
    {"name": "ремонт квартир під ключ", "cat": "construction", "product": "site_calc"},
    {"name": "монтаж та продаж сонячних станцій", "cat": "construction", "product": "site_calc"},
    {"name": "будівництво каркасних будинків", "cat": "construction", "product": "portfolio_site"},
    {"name": "установка теплових насосів та опалення", "cat": "construction", "product": "site_calc"},
    {"name": "монтаж натяжних стель", "cat": "construction", "product": "bot_calc"},
    {"name": "дизайн інтер'єру та ремонт", "cat": "construction", "product": "portfolio_site"},
    {"name": "буріння свердловин на воду", "cat": "construction", "product": "landing_page"},
    {"name": "виготовлення та монтаж алюмінієвих вікон і дверей", "cat": "construction", "product": "site_calc"},

    {"name": "детейлінг та захисні плівки", "cat": "auto", "product": "site_calc"},
    {"name": "автопідбір під ключ з Європи та США", "cat": "auto", "product": "bot_quiz"},
    {"name": "оренда комерційної спецтехніки", "cat": "auto", "product": "bot_catalog"},
    {"name": "чип-тюнінг та ретрофіт фар", "cat": "auto", "product": "landing_page"},
    {"name": "реставрація та перетяжка салону авто", "cat": "auto", "product": "photo_estimate_bot"},

    {"name": "продаж мотоциклів та скутерів", "cat": "ecommerce", "product": "bot_catalog"},
    {"name": "продаж квадроциклів та електротранспорту", "cat": "ecommerce", "product": "site_calc"},
    {"name": "магазин запчастин та аксесуарів для авто", "cat": "ecommerce", "product": "site_calc"},
    {"name": "товарка дропшиппінг гаджети та електроніка", "cat": "ecommerce", "product": "bot_catalog"},
    {"name": "продаж тактичного спорядження та екіпіровки", "cat": "ecommerce", "product": "bot_catalog"},
    {"name": "магазин брендового одягу та взуття дроп", "cat": "ecommerce", "product": "site_calc"},
    {"name": "продаж таунхаусів від забудовника", "cat": "ecommerce", "product": "portfolio_site"},

    {"name": "бухгалтерський аутсорсинг для ФОП і ТОВ", "cat": "b2b", "product": "site_calc"},
    {"name": "рекрутингове агентство та підбір персоналу", "cat": "b2b", "product": "b2b_landing"},
    {"name": "оренда рекламних білбордів та сітілайтів", "cat": "b2b", "product": "bot_catalog"},
    {"name": "складський аутсорсинг та фулфілмент", "cat": "b2b", "product": "b2b_landing"},

    {"name": "меблі на замовлення кухні шафи", "cat": "services", "product": "site_calc"},
    {"name": "професійна хімчистка меблів вдома", "cat": "services", "product": "photo_estimate_bot"},
    {"name": "генеральний клінінг квартир і офісів", "cat": "services", "product": "bot_calc"},
    {"name": "монтаж систем відеонагляду та безпеки", "cat": "services", "product": "site_calc"},
    {"name": "виготовлення корпусних меблів", "cat": "services", "product": "portfolio_site"},

    {"name": "стоматологія імплантація та брекети", "cat": "med", "product": "booking_bot"},
    {"name": "офтальмологічна клініка лазерна корекція", "cat": "med", "product": "booking_bot"},
    {"name": "косметологія та апаратна епіляція", "cat": "med", "product": "booking_bot"},
    {"name": "приватний центр МРТ діагностики", "cat": "med", "product": "booking_bot"}
]

ALL_CITIES = [
    "Київ", "Львів", "Одеса", "Дніпро", "Харків",
    "Вінниця", "Івано-Франківськ", "Тернопіль", "Чернівці",
    "Запоріжжя", "Полтава", "Черкаси", "Житомир", "Хмельницький",
    "Рівне", "Луцьк", "Ужгород"
]

# =====================================================================
# ФІЛЬТРИ ВІДСІЮВАННЯ "НЕЦІЛЬОВИХ" КАНДИДАТІВ
# =====================================================================

# Хто сам собі зробить сайт/бота — не цільова аудиторія
IT_SELF_SERVICE_KEYWORDS = [
    "веб-студія", "веб студія", "web-студія", "web studio", "webstudio",
    "розробка сайтів", "створення сайтів", "діджитал агенція", "digital агенція",
    "digital agency", "маркетингове агентство", "маркетинг агенція",
    "seo просування", "seo-просування", "it-компанія", "іт-компанія", "it компанія",
    "програміст", "розробник", "frontend", "backend", "fullstack",
    "no-code", "конструктор сайтів", "tilda", "wordpress розробка",
    "розробка чат-ботів", "чат-бот розробка", "автоматизація бізнесу crm",
    "впровадження crm", "рекламна агенція", "таргетолог", "smm агентство",
    "smm-агентство", "агентство нерухомості digital", "фрилансер"
]

# Вакансії / пошук працівників — не бізнес-лід
JOB_POSTING_KEYWORDS = [
    "вакансія", "вакансии", "шукаємо співробітника", "шукаємо працівника",
    "потрібен працівник", "потрібна людина в команду", "запрошуємо на роботу",
    "резюме", "hiring", "we are hiring", "job opening", "заробітна плата від",
    "з/п від", "офіційне працевлаштування", "шукаємо в команду",
    "відкрита вакансія", "потрібні співробітники"
]

# Це не профіль бізнесу, а окремий пост/відео — не мають сенсу для аналізу
NON_PROFILE_URL_PATTERNS = ["/reel/", "/reels/", "/p/", "/tv/", "/video/", "/status/"]

# Агрегатори посилань у біо — це НЕ повноцінний сайт, а привід запропонувати сайт
BIOLINK_DOMAINS = ["linktr.ee", "taplink.cc", "solo.to", "linkin.bio", "bio.link", "campsite.bio", "lnk.bio"]

# Ознаки "мертвого"/заглушкового сайту — рахуємо як відсутність реального сайту
WEAK_SITE_MARKERS = [
    "domain is for sale", "parking", "сайт в розробці", "сайт в разработке",
    "coming soon", "under construction", "цей домен продається", "buy this domain"
]


def is_excluded_candidate(candidate: Dict) -> bool:
    """Відсіює: пости/рілси/відео (не профілі), вакансії, та бізнеси,
    які самі спроможні зробити собі сайт/бота (діджитал-агенції, розробники і т.п.)."""
    text = f"{candidate.get('title', '')} {candidate.get('snippet', '')}".lower()
    url = candidate.get('url', '').lower()

    if any(p in url for p in NON_PROFILE_URL_PATTERNS):
        return True
    if any(k in text for k in JOB_POSTING_KEYWORDS):
        return True
    if any(k in text for k in IT_SELF_SERVICE_KEYWORDS):
        return True
    return False


control_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🚀 Запустити Mass Scan"), KeyboardButton(text="⏹ Зупинити")],
        [KeyboardButton(text="⚙️ Налаштувати фільтри"), KeyboardButton(text="👥 Менеджери")]
    ],
    resize_keyboard=True
)


# =====================================================================
# HUNTER CLASS
# =====================================================================
class SmartLeadHunter:
    def __init__(self):
        self.session = None

    async def init_session(self):
        if not self.session or self.session.closed:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept-Language": "uk-UA,uk;q=0.9,en;q=0.8",
            }
            # більший пул одночасних з'єднань = швидший паралельний фетч сторінок/профілів
            connector = aiohttp.TCPConnector(limit=40, limit_per_host=8)
            self.session = aiohttp.ClientSession(headers=headers, connector=connector)

    async def close(self):
        if self.session and not self.session.closed:
            await self.session.close()

    async def raw_search(self, query: str, max_results: int = 5) -> List[Dict]:
        def _search():
            logging.getLogger("ddgs").setLevel(logging.ERROR)
            logging.getLogger("duckduckgo_search").setLevel(logging.ERROR)
            try:
                with DDGS() as ddgs:
                    results = list(ddgs.text(query, region='uk-ua', safesearch='off',
                                             max_results=max_results, backend='duckduckgo'))
                    return [r for r in results if isinstance(r, dict) and 'href' in r]
            except Exception:
                try:
                    with DDGS() as ddgs:
                        results = list(ddgs.text(query, region='uk-ua', max_results=max_results, backend='html'))
                        return [r for r in results if isinstance(r, dict) and 'href' in r]
                except Exception as inner_e:
                    logging.error(f"Search failed for '{query}': {inner_e}")
                    return []

        async with SEARCH_SEMAPHORE:
            return await asyncio.to_thread(_search)

    async def multi_source_search(self, niche_name: str, city: Optional[str]) -> List[Dict]:
        """Шукає бізнес-профілі (не пости!) в Instagram/TikTok/Maps/фрілансі.
        Якщо city не задано — шукає одразу по всій Україні (без по-міського перебору),
        це і швидше, і саме так вимагалось: не 17 послідовних міст, а одна широка сесія."""
        scope = city if city else "Україна"
        base_query = f"{niche_name} {scope}"
        query_plan = [
            (base_query, "web"),
            (f"{base_query} site:instagram.com -inurl:reel -inurl:p", "instagram"),
            (f"{base_query} site:tiktok.com -inurl:video", "tiktok"),
            (f"{base_query} google maps", "maps"),
            (f"{base_query} site:freelancehunt.com", "freelance"),
            (f"{base_query} site:work.ua", "freelance"),
            (f"{base_query} site:kabanchik.ua", "freelance"),
            (f"{base_query} site:prom.ua", "freelance"),
        ]

        async def run_one(query: str, source: str) -> List[Dict]:
            results = await self.raw_search(query, max_results=3)
            out = []
            for r in results:
                url = r.get("href")
                if not url:
                    continue
                candidate = {
                    "url": url,
                    "snippet": r.get("body", "") or "",
                    "title": r.get("title", "") or "",
                    "source": source
                }
                # відсіюємо пости/рілси/вакансії/агенції ще ДО обробки — економить час і GPT-запити
                if is_excluded_candidate(candidate):
                    continue
                out.append(candidate)
            return out

        # усі 8 запитів летять одночасно, а не по черзі з паузами між ними
        results_lists = await asyncio.gather(*[run_one(q, s) for q, s in query_plan])

        all_results = []
        seen_urls_local = set()
        for lst in results_lists:
            for candidate in lst:
                if candidate["url"] in seen_urls_local:
                    continue
                seen_urls_local.add(candidate["url"])
                all_results.append(candidate)

        return all_results

    async def fetch_page_content(self, url: str) -> Optional[str]:
        try:
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=6)) as resp:
                if resp.status == 200:
                    return await resp.text()
        except Exception:
            return None
        return None

    def extract_phones(self, text: str) -> List[str]:
        if not text:
            return []
        patterns = [r'\+?380\d{9}', r'0\d{9}']
        phones = []
        for pattern in patterns:
            matches = re.findall(pattern, text)
            for match in matches:
                clean_num = re.sub(r'\D', '', match)
                if len(clean_num) == 12 and clean_num.startswith('380'):
                    phones.append(f"+{clean_num}")
                elif len(clean_num) == 10 and clean_num.startswith('0'):
                    phones.append(f"+38{clean_num}")
        return list(dict.fromkeys(phones))[:3]

    def extract_emails(self, text: str) -> List[str]:
        if not text:
            return []
        pattern = r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}'
        return list(dict.fromkeys(re.findall(pattern, text)))[:3]

    def extract_external_links(self, text: str) -> List[str]:
        """Шукає зовнішні посилання (потенційний сайт бізнесу) в тексті/біо профілю."""
        if not text:
            return []
        urls = re.findall(r'https?://[^\s"\'<>]+', text)
        blocked = ["instagram.com", "tiktok.com", "facebook.com", "t.me", "telegram.me",
                   "wa.me", "whatsapp.com", "cdninstagram", "googleapis.com", "gstatic.com"]
        clean = []
        for u in urls:
            if not any(b in u.lower() for b in blocked):
                clean.append(u.rstrip('/.,'))
        return list(dict.fromkeys(clean))[:3]

    def classify_url(self, url: str, contacts: Dict):
        url_lower = url.lower()
        if "instagram.com" in url_lower:
            contacts["socials"]["instagram"] = url
        elif "tiktok.com" in url_lower:
            contacts["socials"]["tiktok"] = url
        elif "facebook.com" in url_lower:
            contacts["socials"]["facebook"] = url
        elif "t.me/" in url_lower or "telegram.me" in url_lower:
            contacts["socials"]["telegram"] = url
        elif "wa.me" in url_lower or "whatsapp.com" in url_lower:
            contacts["socials"]["whatsapp"] = url
        elif "google.com/maps" in url_lower or "maps.app.goo.gl" in url_lower:
            contacts["socials"]["maps"] = url
        elif any(x in url_lower for x in ["freelancehunt.com", "work.ua", "kabanchik.ua", "prom.ua"]):
            contacts["socials"]["listing"] = url
        elif any(b in url_lower for b in BIOLINK_DOMAINS):
            # це не реальний сайт бізнесу, а лінк-агрегатор — фіксуємо окремо
            contacts["socials"]["biolink"] = url
        elif not contacts.get("website"):
            contacts["website"] = url

    async def fetch_social_bio(self, profile_url: str) -> Dict:
        """Тягне публічну сторінку профілю Instagram/TikTok і намагається
        витягнути з og:description номер телефону, email та зовнішнє посилання з біо.
        Це best-effort: соцмережі можуть віддавати урізану розмітку без логіна."""
        result = {"phone": [], "email": [], "links": [], "bio_fetched": False}
        page = await self.fetch_page_content(profile_url)
        if not page:
            return result

        result["bio_fetched"] = True
        # og:description найчастіше містить біо-текст публічного профілю
        meta_match = re.search(
            r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']',
            page, re.IGNORECASE
        )
        bio_text = meta_match.group(1) if meta_match else ""
        # додатково скануємо все тіло сторінки — деякі верстки кладуть біо в JSON-блоки
        combined = f"{bio_text} {page[:20000]}"

        result["phone"] = self.extract_phones(combined)
        result["email"] = self.extract_emails(combined)
        result["links"] = self.extract_external_links(combined)
        return result

    async def find_contacts_for_candidate(self, business_name: str, city: str, candidate: Dict) -> Dict:
        """Збирає контакти: сніпет пошуку -> сам сайт (якщо є) -> публічна
        сторінка профілю (для IG/TikTok) -> уточнюючий пошук в останню чергу."""
        contacts = {"phone": [], "email": [], "socials": {}, "website": None, "website_quality": None}

        self.classify_url(candidate["url"], contacts)

        # 1. Контакти прямо зі сніпета видачі
        snippet_text = f"{candidate.get('title', '')} {candidate.get('snippet', '')}"
        contacts["phone"].extend(self.extract_phones(snippet_text))
        contacts["email"].extend(self.extract_emails(snippet_text))

        # 2. Якщо кандидат — це профіль в Instagram/TikTok, аналізуємо саму сторінку профілю
        if candidate["source"] in ("instagram", "tiktok"):
            bio = await self.fetch_social_bio(candidate["url"])
            contacts["phone"].extend(bio["phone"])
            contacts["email"].extend(bio["email"])
            for link in bio["links"]:
                self.classify_url(link, contacts)

        # 3. Якщо є звичайний сайт (не соцмережа/агрегатор) — фетчимо і парсимо HTML,
        #    і одразу перевіряємо, чи це реальний живий сайт, чи просто заглушка
        if contacts["website"]:
            page_content = await self.fetch_page_content(contacts["website"])
            if page_content:
                contacts["phone"].extend(self.extract_phones(page_content))
                contacts["email"].extend(self.extract_emails(page_content))
                lowered = page_content.lower()
                if len(page_content) < 800 or any(m in lowered for m in WEAK_SITE_MARKERS):
                    contacts["website_quality"] = "weak"   # по суті сайту немає — це можливість
                else:
                    contacts["website_quality"] = "ok"
            else:
                contacts["website_quality"] = "unreachable"

        # 4. Якщо контактів все ще немає — точковий уточнюючий пошук
        if not contacts["phone"] and not contacts["email"]:
            follow_up = await self.raw_search(f"{business_name} {city} телефон номер", max_results=2)
            for r in follow_up:
                text = f"{r.get('title', '')} {r.get('body', '')}"
                contacts["phone"].extend(self.extract_phones(text))
                contacts["email"].extend(self.extract_emails(text))
                if not contacts["website"]:
                    self.classify_url(r.get("href", ""), contacts)

        contacts["phone"] = list(dict.fromkeys(contacts["phone"]))[:3]
        contacts["email"] = list(dict.fromkeys(contacts["email"]))[:3]

        # Реальний сайт вважаємо "наявним" тільки якщо він не biolink і не weak/unreachable
        contacts["has_real_website"] = bool(contacts["website"]) and contacts["website_quality"] == "ok"
        return contacts

    async def analyze_with_gpt(self, business_data: Dict, contacts: Dict) -> Dict:
        has_real_website = contacts.get("has_real_website", False)
        website_state = "є нормальний робочий сайт" if has_real_website else (
            "сайту немає взагалі" if not contacts.get("website") else
            "є посилання, але сайт неробочий/заглушка/лендинг-агрегатор (по суті сайту немає)"
        )
        has_socials = bool(contacts.get("socials"))

        opener_hint = random.choice([
            "Почни з короткого щирого коментаря про їхній бізнес.",
            "Почни одразу з болю клієнта, без довгого привітання.",
            "Почни з цікавого факту або спостереження про нішу.",
            "Почни просто і по-дружньому, без пафосу.",
            "Почни з конкретного спостереження саме про їхній профіль/сторінку."
        ])

        prompt = f"""
        Ти — досвідчений менеджер з продажів IT-послуг (сайти, боти, автоматизація) для малого й середнього бізнесу.
        Напиши ПОВНІСТЮ УНІКАЛЬНЕ холодне повідомлення в месенджер для КОНКРЕТНОГО клієнта нижче.
        Це має бути живий, природний текст від людини, а не шаблон — не використовуй канцелярські
        фрази на кшталт "Доброго дня! Помітив вашу компанію...". Кожного разу інша структура,
        інша довжина, інший порядок думок. {opener_hint}

        Клієнт:
        - Назва/Ніша: {business_data['name']} ({business_data['category']})
        - Місто: {business_data['city']}
        - Стан сайту: {website_state}
        - Соцмережі: {'Є' if has_socials else 'Немає'}
        - Продукт для продажу: {business_data['product']}

        Вимоги до pitch_message:
        - Конкретна пропозиція, прив'язана саме до стану сайту клієнта (немає / слабкий).
        - М'який заклик до дії, без тиску.
        - 3-5 речень, дружній і професійний тон, без "води" і шаблонних кліше.

        Поверни лише JSON, без пояснень:
        {{
            "heat_score": 9,
            "pain_point": "коротко в чому біль клієнта",
            "pitch_message": "готовий текст повідомлення",
            "recommended_price": 5000
        }}
        """

        last_error = None
        for attempt in range(3):
            try:
                async with GPT_SEMAPHORE:
                    response = await client.chat.completions.create(
                        model="gpt-4o-mini",
                        messages=[{"role": "user", "content": prompt}],
                        temperature=1.0,
                        response_format={"type": "json_object"}
                    )
                return json.loads(response.choices[0].message.content)
            except Exception as e:
                last_error = e
                logging.error(f"GPT Error (attempt {attempt + 1}/3): {e}")
                await asyncio.sleep(1.0 * (attempt + 1))

        logging.error(f"GPT fallback used after 3 failed attempts — check API key/quota. Last error: {last_error}")
        return {
            "heat_score": 6,
            "pain_point": "Потребує автоматизації заяв та нових клієнтів",
            "pitch_message": f"Доброго дня! Помітив вашу компанію {business_data['name']}. Ми розробляємо рішення для автоматизації продажів у ніші {business_data['category']}. Підкажіть, чи актуально зараз збільшити потік заявок?",
            "recommended_price": 4000
        }


hunter = SmartLeadHunter()


# =====================================================================
# LOGIC & SCANNER
# =====================================================================
def _viber_link(phone: str) -> str:
    return f"viber://chat?number={phone}"


def _telegram_deeplink(phone: str) -> str:
    # Спрацює, якщо власник номера дозволив знаходити себе за телефоном у Telegram
    return f"https://t.me/{phone.replace('+', '')}"


async def send_lead_to_user(user_id: int, business: Dict, contacts: Dict, analysis: Dict):
    quality = contacts.get("website_quality")
    if not contacts.get("website"):
        site_line = "немає — гарна нагода"
    elif quality == "weak":
        site_line = "є, але фактично не працює"
    elif quality == "unreachable":
        site_line = "не відкрився при перевірці"
    else:
        site_line = "є робочий сайт"

    buttons = []
    phone = contacts["phone"][0] if contacts["phone"] else None

    contact_row = []
    if phone:
        contact_row.append(InlineKeyboardButton(text="📞 Дзвінок", url=f"tel:{phone}"))
        contact_row.append(InlineKeyboardButton(text="💜 Viber", url=_viber_link(phone)))
    if contact_row:
        buttons.append(contact_row)

    tg_row = []
    if contacts['socials'].get('telegram'):
        tg_row.append(InlineKeyboardButton(text="✈️ Telegram", url=contacts['socials']['telegram']))
    elif phone:
        tg_row.append(InlineKeyboardButton(text="✈️ Telegram (за номером)", url=_telegram_deeplink(phone)))
    if contacts['socials'].get('whatsapp'):
        tg_row.append(InlineKeyboardButton(text="🟢 WhatsApp", url=contacts['socials']['whatsapp']))
    if tg_row:
        buttons.append(tg_row)

    social_row = []
    if contacts['socials'].get('instagram'):
        social_row.append(InlineKeyboardButton(text="📸 Instagram", url=contacts['socials']['instagram']))
    if contacts['socials'].get('tiktok'):
        social_row.append(InlineKeyboardButton(text="🎵 TikTok", url=contacts['socials']['tiktok']))
    if social_row:
        buttons.append(social_row)

    extra_row = []
    if contacts['socials'].get('maps'):
        extra_row.append(InlineKeyboardButton(text="🗺 Maps", url=contacts['socials']['maps']))
    if contacts['socials'].get('listing'):
        extra_row.append(InlineKeyboardButton(text="📋 Оголошення", url=contacts['socials']['listing']))
    if contacts.get('website'):
        extra_row.append(InlineKeyboardButton(text="🌐 Сайт", url=contacts['website']))
    elif contacts['socials'].get('biolink'):
        extra_row.append(InlineKeyboardButton(text="🔗 Bio-лінк", url=contacts['socials']['biolink']))
    if extra_row:
        buttons.append(extra_row)

    markup = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
    pitch_text = analysis.get('pitch_message', '')

    # Компактна картка ліда — без зайвих рядків, тільки суть
    msg = (
        f"🔥 <b>{business['name']}</b>  ·  {analysis['heat_score']}/10\n"
        f"📍 {business['city']}  ·  {business['category']}\n"
        f"🌐 Сайт: {site_line}  ·  💰 ~{analysis['recommended_price']} грн\n"
        f"⚠️ {analysis['pain_point']}\n\n"
        f"<b>Повідомлення для клієнта:</b>\n<code>{pitch_text}</code>"
    )

    if contacts['phone'] or contacts['email']:
        contact_bits = []
        if contacts['phone']:
            contact_bits.append(f"📱 {', '.join(contacts['phone'])}")
        if contacts['email']:
            contact_bits.append(f"📧 {', '.join(contacts['email'])}")
        msg += "\n\n" + "  ·  ".join(contact_bits)

    try:
        await bot.send_message(user_id, msg, parse_mode="HTML", reply_markup=markup)
    except Exception as e:
        logging.error(f"Send error to {user_id}: {e}")


def make_dedupe_key(business_name: str, city: str, contacts: Dict) -> str:
    if contacts["phone"]:
        return f"phone:{contacts['phone'][0]}"
    if contacts["email"]:
        return f"email:{contacts['email'][0]}"
    return f"name:{business_name.strip().lower()}:{city.lower()}"


async def process_lead_candidate(candidate: Dict, niche: Dict, city_label: str, user_id: int, session: dict):
    url = candidate["url"]
    if url in session["seen_urls"]:
        return
    session["seen_urls"].add(url)

    if not session["scanning"]:
        return

    # подвійна страховка (основний фільтр вже спрацював у multi_source_search)
    if is_excluded_candidate(candidate):
        return

    if candidate["source"] in ("instagram", "tiktok"):
        business_name = url.rstrip('/').split('/')[-1].replace('@', '')
        if not business_name or len(business_name) < 3:
            business_name = niche['name'].title()
    else:
        business_name = candidate.get("title") or niche['name'].title()

    business_data = {
        "name": business_name,
        "category": niche['name'],
        "city": city_label,
        "product": niche['product']
    }

    contacts = await hunter.find_contacts_for_candidate(business_name, city_label, candidate)
    if not contacts['phone'] and not contacts['email'] and not contacts['socials']:
        return

    # Якщо в цього бізнесу вже є повноцінний робочий сайт — це не лід під сайт,
    # пропускаємо (боти/автоматизація — окрема історія, лишаємо як лід і в цьому разі)
    if contacts.get("has_real_website") and niche['product'] in ("site_calc", "portfolio_site", "landing_page", "b2b_landing"):
        return

    dedupe_key = make_dedupe_key(business_name, city_label, contacts)
    if dedupe_key in session["seen_leads"]:
        return
    session["seen_leads"].add(dedupe_key)

    analysis = await hunter.analyze_with_gpt(business_data, contacts)

    if analysis['heat_score'] < 5:
        return
    if analysis.get('recommended_price', 0) < session["filters"]['min_price']:
        return

    # send_lock серіалізує саме відправку в Telegram (щоб не впертися в flood-limit
    # при паралельній обробці кандидатів) — сам пошук/аналіз лишається паралельним
    async with session["send_lock"]:
        await send_lead_to_user(user_id, business_data, contacts, analysis)
        await asyncio.sleep(0.15)


async def process_lead(niche: Dict, city: Optional[str], user_id: int, session: dict):
    city_label = city if city else "Україна"
    try:
        candidates = await hunter.multi_source_search(niche['name'], city)

        async def handle(candidate: Dict):
            async with CANDIDATE_SEMAPHORE:
                if not session["scanning"]:
                    return
                await process_lead_candidate(candidate, niche, city_label, user_id, session)

        # усі кандидати цієї ніші обробляються паралельно (обмежено CANDIDATE_SEMAPHORE)
        await asyncio.gather(*[handle(c) for c in candidates])
    except Exception as e:
        logging.error(f"Error processing {niche['name']} in {city_label} for user {user_id}: {e}")


async def scanner_loop(user_id: int):
    session = get_session(user_id)
    await hunter.init_session()

    while session["scanning"]:
        filters = session["filters"]
        niches_to_scan = [n for n in ALL_NICHES if n['cat'] in filters['categories']] if filters[
            'categories'] else list(ALL_NICHES)
        random.shuffle(niches_to_scan)

        # Якщо міста не обрані вручну у фільтрах — шукаємо одразу по всій Україні
        # (один широкий прохід), а не перебираємо 17 міст по черзі — це і є головна
        # причина повільності раніше. Якщо конкретні міста обрані — перебираємо саме їх.
        if filters['cities']:
            cities_to_scan = list(filters['cities'])
            random.shuffle(cities_to_scan)
        else:
            cities_to_scan = [None]  # None = вся Україна одним проходом

        for city in cities_to_scan:
            if not session["scanning"]:
                break

            async def run_niche(niche: Dict, _city=city):
                async with NICHE_SEMAPHORE:
                    if not session["scanning"]:
                        return
                    label = _city if _city else "Україна"
                    logging.info(f"[user {user_id}] Scanning: {niche['name']} in {label}")
                    await process_lead(niche, _city, user_id, session)

            # усі ніші для цього "проходу" (місто або вся Україна) скануються паралельно
            await asyncio.gather(*[run_niche(n) for n in niches_to_scan])


# =====================================================================
# AUTH & MANAGEMENT
# =====================================================================
def is_authorized(user_id: int) -> bool:
    return user_id in ALLOWED_USERS


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    if message.from_user.username:
        USERNAMES_MAP[f"@{message.from_user.username.lower()}"] = message.from_user.id

    if not is_authorized(message.from_user.id):
        await message.answer("❌ У вас немає доступу до цього бота. Зверніться до адміністратора.")
        return

    get_session(message.from_user.id)
    await message.answer(
        "🚀 <b>Smart Lead Hunter Bot</b>\n\nКожен користувач бачить лише власні знайдені ліди.",
        reply_markup=control_keyboard, parse_mode="HTML")


@dp.message(Command("add_manager"))
async def add_manager_cmd(message: types.Message):
    if message.from_user.id != ADMIN_CHAT_ID:
        await message.answer("❌ Ця команда доступна лише головному адміністратору.")
        return

    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.answer(
            "⚠️ Вкажіть Telegram ID або @username менеджеру.\nПриклад:\n`/add_manager @username` або `/add_manager 123456789`",
            parse_mode="Markdown")
        return

    target = args[1].strip()

    if target.isdigit():
        user_id = int(target)
        ALLOWED_USERS.add(user_id)
        await message.answer(f"✅ Менеджера з ID <code>{user_id}</code> додано!", parse_mode="HTML")
    elif target.startswith("@"):
        username = target.lower()
        if username in USERNAMES_MAP:
            user_id = USERNAMES_MAP[username]
            ALLOWED_USERS.add(user_id)
            await message.answer(f"✅ Менеджера {target} додано!", parse_mode="HTML")
        else:
            await message.answer(
                f"⚠️ Менеджер {target} ще не натискав /start у боті. Попросіть його спочатку написати боту /start, після чого повторіть команду.")
    else:
        await message.answer("❌ Некоректний формат. Вкажіть ID або @username.")


@dp.message(Command("del_manager"))
async def del_manager_cmd(message: types.Message):
    if message.from_user.id != ADMIN_CHAT_ID:
        await message.answer("❌ Ця команда доступна лише головному адміністратору.")
        return

    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.answer("⚠️ Вкажіть Telegram ID або @username.\nПриклад: `/del_manager @username`",
                             parse_mode="Markdown")
        return

    target = args[1].strip()
    user_id = None

    if target.isdigit():
        user_id = int(target)
    elif target.startswith("@") and target.lower() in USERNAMES_MAP:
        user_id = USERNAMES_MAP[target.lower()]

    if user_id and user_id in ALLOWED_USERS:
        if user_id == ADMIN_CHAT_ID:
            await message.answer("❌ Ви не можете видалити самі себе!")
            return
        ALLOWED_USERS.remove(user_id)
        user_sessions.pop(user_id, None)
        await message.answer(f"🗑 Менеджера видалено з системи.")
    else:
        await message.answer("❌ Користувача не знайдено серед активних менеджерів.")


@dp.message(F.text == "👥 Менеджери")
async def list_managers(message: types.Message):
    if not is_authorized(message.from_user.id):
        return

    users_str = "\n".join(
        [f"• <code>{uid}</code> {'(Адмін)' if uid == ADMIN_CHAT_ID else ''}" for uid in ALLOWED_USERS])
    text = f"👥 <b>Авторизовані користувачі ({len(ALLOWED_USERS)}):</b>\n\n{users_str}\n\n<b>Команди для Адміна:</b>\n• <code>/add_manager @username</code>\n• <code>/del_manager @username</code>"
    await message.answer(text, parse_mode="HTML")


# =====================================================================
# FILTERS UI & TELEGRAM HANDLERS
# =====================================================================
def get_filters_inline_keyboard(session: dict):
    filters = session["filters"]
    keyboard = []
    for cat_key, cat_name in CATEGORIES.items():
        status = "✅" if cat_key in filters['categories'] else "❌"
        keyboard.append([InlineKeyboardButton(text=f"{status} {cat_name}", callback_data=f"toggle_cat:{cat_key}")])

    city_status = "Всі міста" if not filters['cities'] else f"Обрано: {len(filters['cities'])}"
    keyboard.append([InlineKeyboardButton(text=f"🏙 Міста: ({city_status})", callback_data="open_cities_menu")])

    price_label = f"💰 Мін. чек: {filters['min_price']} грн"
    keyboard.append([InlineKeyboardButton(text=price_label, callback_data="change_price")])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


@dp.message(F.text == "⚙️ Налаштувати фільтри")
async def show_filters(message: types.Message):
    if not is_authorized(message.from_user.id):
        return
    session = get_session(message.from_user.id)
    await message.answer("⚙️ <b>Фільтри пошуку (особисті):</b>",
                         reply_markup=get_filters_inline_keyboard(session), parse_mode="HTML")


@dp.callback_query(F.data.startswith("toggle_cat:"))
async def toggle_category(callback: types.CallbackQuery):
    if not is_authorized(callback.from_user.id):
        return
    session = get_session(callback.from_user.id)
    cat_key = callback.data.split(":")[1]
    if cat_key in session["filters"]['categories']:
        session["filters"]['categories'].remove(cat_key)
    else:
        session["filters"]['categories'].append(cat_key)
    await callback.message.edit_reply_markup(reply_markup=get_filters_inline_keyboard(session))
    await callback.answer()


@dp.callback_query(F.data == "change_price")
async def change_price_filter(callback: types.CallbackQuery):
    if not is_authorized(callback.from_user.id):
        return
    session = get_session(callback.from_user.id)
    prices = [0, 3000, 5000, 8000]
    curr_idx = prices.index(session["filters"]['min_price']) if session["filters"]['min_price'] in prices else 0
    next_idx = (curr_idx + 1) % len(prices)
    session["filters"]['min_price'] = prices[next_idx]
    await callback.message.edit_reply_markup(reply_markup=get_filters_inline_keyboard(session))
    await callback.answer(f"Мін. чек: {session['filters']['min_price']} грн")


@dp.callback_query(F.data == "open_cities_menu")
async def open_cities_menu(callback: types.CallbackQuery):
    if not is_authorized(callback.from_user.id):
        return
    session = get_session(callback.from_user.id)
    keyboard = []
    row = []
    for city in ALL_CITIES[:12]:
        status = "✅" if city in session["filters"]['cities'] else ""
        row.append(InlineKeyboardButton(text=f"{status} {city}", callback_data=f"toggle_city:{city}"))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)

    keyboard.append([InlineKeyboardButton(text="🔄 Скинути міста (Шукати скрізь)", callback_data="reset_cities")])
    keyboard.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_filters")])

    await callback.message.edit_text("🏙 <b>Оберіть міста для пошуку:</b>",
                                     reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard), parse_mode="HTML")


@dp.callback_query(F.data.startswith("toggle_city:"))
async def toggle_city(callback: types.CallbackQuery):
    if not is_authorized(callback.from_user.id):
        return
    session = get_session(callback.from_user.id)
    city = callback.data.split(":")[1]
    if city in session["filters"]['cities']:
        session["filters"]['cities'].remove(city)
    else:
        session["filters"]['cities'].append(city)
    await open_cities_menu(callback)


@dp.callback_query(F.data == "reset_cities")
async def reset_cities(callback: types.CallbackQuery):
    if not is_authorized(callback.from_user.id):
        return
    session = get_session(callback.from_user.id)
    session["filters"]['cities'] = []
    await open_cities_menu(callback)


@dp.callback_query(F.data == "back_to_filters")
async def back_to_filters(callback: types.CallbackQuery):
    if not is_authorized(callback.from_user.id):
        return
    session = get_session(callback.from_user.id)
    await callback.message.edit_text("⚙️ <b>Фільтри пошуку:</b>",
                                     reply_markup=get_filters_inline_keyboard(session), parse_mode="HTML")


@dp.message(F.text == "🚀 Запустити Mass Scan")
async def start_search(message: types.Message):
    if not is_authorized(message.from_user.id):
        return
    user_id = message.from_user.id
    session = get_session(user_id)

    if session["scanning"]:
        await message.answer("⚠️ Ваш пошук вже працює!")
        return

    session["scanning"] = True
    session["task"] = asyncio.create_task(scanner_loop(user_id))

    filters = session["filters"]
    cats = ", ".join([CATEGORIES[c] for c in filters['categories']]) if filters['categories'] else "Усі напрямки"
    cities = ", ".join(filters['cities']) if filters['cities'] else "🇺🇦 Вся Україна (одним проходом)"

    await message.answer(
        f"✅ <b>Пошук запущено</b>\n📌 {cats}\n🏙 {cities}\n💰 від {filters['min_price']} грн",
        parse_mode="HTML")


@dp.message(F.text == "⏹ Зупинити")
async def stop_search(message: types.Message):
    if not is_authorized(message.from_user.id):
        return
    session = get_session(message.from_user.id)
    session["scanning"] = False
    await message.answer("🛑 Пошук зупинено.")


async def main():
    try:
        await dp.start_polling(bot)
    finally:
        await hunter.close()


if __name__ == "__main__":
    asyncio.run(main())
