import asyncio
import io
import os
import re
import zipfile
from typing import Any, Awaitable, Callable, Dict
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp import web
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

BOT_TOKEN = os.getenv("BOT_TOKEN", "ВАШ_ТОКЕН_ОТ_BOTFATHER")

ALLOWED_USERS = {473133388, 6829293240}


class WhitelistMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if not user or user.id not in ALLOWED_USERS:
            if isinstance(event, Message):
                await event.answer("⛔ Доступ запрещён. Это приватный бот.")
            elif isinstance(event, CallbackQuery):
                await event.answer("⛔ Доступ запрещён.", show_alert=True)
            return
        return await handler(event, data)


router = Router()
router.message.middleware(WhitelistMiddleware())
router.callback_query.middleware(WhitelistMiddleware())

user_sessions: dict[int, dict] = {}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".svg", ".bmp", ".ico", ".avif")
GIF_EXTS = (".gif",)
JSON_EXTS = (".json",)

MAX_ARCHIVE_SIZE_BYTES = 48 * 1024 * 1024


def build_keyboard(selected: set[str], use_browser: bool) -> InlineKeyboardMarkup:
    def mark(key: str, label: str) -> str:
        return f"✅ {label}" if key in selected else f"⬜ {label}"

    browser_label = (
        "🌐 Режим: Браузер JS (SPA/React/Vue)"
        if use_browser
        else "⚡ Режим: Быстрый HTML"
    )

    buttons = [
        [
            InlineKeyboardButton(
                text=mark("images", "Картинки (PNG/JPG/WEBP/SVG)"),
                callback_data="toggle:images",
            )
        ],
        [
            InlineKeyboardButton(
                text=mark("gifs", "GIF-анимации"),
                callback_data="toggle:gifs",
            )
        ],
        [
            InlineKeyboardButton(
                text=mark("json", "JSON-файлы / Lottie"),
                callback_data="toggle:json",
            )
        ],
        [
            InlineKeyboardButton(
                text=browser_label,
                callback_data="toggle_mode",
            )
        ],
        [
            InlineKeyboardButton(
                text="📦 Скачать архивом",
                callback_data="download:start",
            )
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def categorize_url(full_url: str, found: dict[str, set[str]]) -> None:
    parsed = urlparse(full_url)
    if parsed.scheme not in ("http", "https"):
        return

    path_lower = parsed.path.lower()
    if path_lower.endswith(GIF_EXTS):
        found["gifs"].add(full_url)
    elif path_lower.endswith(JSON_EXTS):
        found["json"].add(full_url)
    elif path_lower.endswith(IMAGE_EXTS):
        found["images"].add(full_url)


def extract_media_urls(html: str, base_url: str) -> dict[str, set[str]]:
    soup = BeautifulSoup(html, "html.parser")
    found = {"images": set(), "gifs": set(), "json": set()}

    raw_links = set()

    attrs_to_check = ["src", "href", "data-src", "data-original", "srcset", "data-animation-path", "poster"]
    for tag in soup.find_all(True):
        for attr in attrs_to_check:
            val = tag.get(attr)
            if not val:
                continue
            if attr == "srcset":
                for part in val.split(","):
                    candidate = part.strip().split(" ")[0]
                    if candidate:
                        raw_links.add(candidate)
            else:
                raw_links.add(val.strip())

        style_val = tag.get("style")
        if style_val and "url(" in style_val:
            bg_urls = re.findall(r"""url\(['"]?([^'"()]+)['"]?\)""", style_val)
            raw_links.update(bg_urls)

    regex_urls = re.findall(
        r"""['"]((?:https?:)?//[^'"\s<>]+?\.(?:png|jpg|jpeg|webp|svg|gif|json)(?:\?[^'"\s<>]*)?)['"]""",
        html,
        flags=re.IGNORECASE,
    )
    raw_links.update(regex_urls)

    rel_urls = re.findall(
        r"""['"](/[^'"\s<>]+?\.(?:gif|json|png|jpg|jpeg|webp|svg)(?:\?[^'"\s<>]*)?)['"]""",
        html,
        flags=re.IGNORECASE,
    )
    raw_links.update(rel_urls)

    for link in raw_links:
        if link.startswith("data:"):
            continue
        full_url = urljoin(base_url, link)
        categorize_url(full_url, found)

    return found


async def fetch_with_playwright(url: str) -> tuple[str, dict[str, set[str]], list[tuple[str, bytes]]]:
    network_found = {"images": set(), "gifs": set(), "json": set()}
    captured_json_bodies: list[tuple[str, bytes]] = []
    seen_json_urls: set[str] = set()

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        context = await browser.new_context(
            user_agent=HEADERS["User-Agent"],
            viewport={"width": 1366, "height": 900},
        )
        page = await context.new_page()

        async def handle_response(response):
            try:
                req_url = response.url
                if response.status != 200:
                    return
                ct = response.headers.get("content-type", "").lower()

                categorize_url(req_url, network_found)

                if "image/gif" in ct:
                    network_found["gifs"].add(req_url)
                elif any(t in ct for t in ("image/png", "image/jpeg", "image/webp", "image/svg+xml", "image/avif")):
                    network_found["images"].add(req_url)
                elif "application/json" in ct or req_url.lower().split("?")[0].endswith(".json"):
                    network_found["json"].add(req_url)
                    if req_url not in seen_json_urls and len(captured_json_bodies) < 100:
                        body = await response.body()
                        if body and len(body) < 10 * 1024 * 1024:
                            seen_json_urls.add(req_url)
                            parsed = urlparse(req_url)
                            name = os.path.basename(parsed.path) or "api_response.json"
                            name = re.sub(r"[^a-zA-Z0-9._-]", "_", name)
                            if not name.lower().endswith(".json"):
                                name += ".json"
                            idx = len(captured_json_bodies) + 1
                            captured_json_bodies.append((f"json/net_{idx:03d}_{name}", body))
            except Exception:
                pass

        page.on("response", handle_response)

        await page.goto(url, wait_until="networkidle", timeout=45000)

        for _ in range(5):
            await page.evaluate("window.scrollBy(0, window.innerHeight)")
            await page.wait_for_timeout(600)

        await page.evaluate("window.scrollTo(0, 0)")
        await page.wait_for_timeout(800)

        rendered_html = await page.content()
        await browser.close()

    return rendered_html, network_found, captured_json_bodies


def make_safe_filename(url: str, index: int, folder: str) -> str:
    parsed = urlparse(url)
    name = os.path.basename(parsed.path)
    name = re.sub(r"[^a-zA-Z0-9._-]", "_", name)
    if not name or "." not in name:
        ext = ".json" if folder == "json" else (".gif" if folder == "gifs" else ".png")
        name = f"file_{index}{ext}"
    return f"{folder}/{index:03d}_{name}"


@router.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "👋 Отправь мне **ссылку на любую страницу** (начинающуюся с `http://` или `https://`).\n\n"
        "Я прочитаю её (включая **динамические SPA-сайты на React/Vue**), найду все **картинки, GIF и JSON**, а ты сможешь выбрать форматы и скачать всё одним ZIP-архивом.",
        parse_mode="Markdown",
    )


@router.message(F.text)
async def handle_url(message: Message):
    text = message.text.strip()
    match = re.search(r"https?://[^\s]+", text)
    if not match:
        await message.answer("⚠️ Пожалуйста, отправь корректную ссылку (например: `https://example.com`).", parse_mode="Markdown")
        return

    url = match.group(0)
    user_sessions[message.from_user.id] = {
        "url": url,
        "selected": {"images", "gifs", "json"},
        "use_browser": True,
    }

    await message.answer(
        f"🔗 Ссылка принята:\n`{url}`\n\n"
        "Выбери форматы и режим сканирования, затем нажми **«Скачать архивом»**:",
        reply_markup=build_keyboard(
            user_sessions[message.from_user.id]["selected"],
            user_sessions[message.from_user.id]["use_browser"],
        ),
        parse_mode="Markdown",
    )


@router.callback_query(F.data.startswith("toggle:"))
async def toggle_format(callback: CallbackQuery):
    user_id = callback.from_user.id
    session = user_sessions.get(user_id)
    if not session:
        await callback.answer("Сначала отправь ссылку!", show_alert=True)
        return

    fmt = callback.data.split(":")[1]
    selected: set[str] = session["selected"]

    if fmt in selected:
        selected.remove(fmt)
    else:
        selected.add(fmt)

    await callback.message.edit_reply_markup(
        reply_markup=build_keyboard(selected, session["use_browser"])
    )
    await callback.answer()


@router.callback_query(F.data == "toggle_mode")
async def toggle_mode(callback: CallbackQuery):
    user_id = callback.from_user.id
    session = user_sessions.get(user_id)
    if not session:
        await callback.answer("Сначала отправь ссылку!", show_alert=True)
        return

    session["use_browser"] = not session["use_browser"]
    await callback.message.edit_reply_markup(
        reply_markup=build_keyboard(session["selected"], session["use_browser"])
    )
    mode_text = "Браузер JS (SPA/React/Vue)" if session["use_browser"] else "Быстрый HTML"
    await callback.answer(f"Выбран режим: {mode_text}")


@router.callback_query(F.data == "download:start")
async def start_download(callback: CallbackQuery):
    user_id = callback.from_user.id
    session = user_sessions.get(user_id)
    if not session:
        await callback.answer("Сначала отправь ссылку!", show_alert=True)
        return

    selected: set[str] = session["selected"]
    if not selected:
        await callback.answer("Выбери хотя бы один формат!", show_alert=True)
        return

    url = session["url"]
    use_browser = session["use_browser"]
    await callback.answer("Начинаю сканирование страницы...")

    if use_browser:
        status_msg = await callback.message.answer("🌐 Открываю страницу в браузере, жду рендер JS и прокручиваю...")
    else:
        status_msg = await callback.message.answer("⏳ Читаю HTML страницы и собираю ссылки...")

    timeout = aiohttp.ClientTimeout(total=60)
    try:
        async with aiohttp.ClientSession(headers=HEADERS, timeout=timeout) as http:
            if url.lower().split("?")[0].endswith(".json"):
                async with http.get(url) as resp:
                    if resp.status == 200:
                        raw_data = await resp.read()
                        zip_buffer = io.BytesIO()
                        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
                            zf.writestr("json/001_data.json", raw_data)
                        zip_buffer.seek(0)
                        doc = BufferedInputFile(zip_buffer.read(), filename="archive.zip")
                        await status_msg.delete()
                        await callback.message.answer_document(doc, caption="✅ Прямой JSON упакован в архив!")
                        return

            media = {"images": set(), "gifs": set(), "json": set()}
            network_jsons: list[tuple[str, bytes]] = []

            if use_browser:
                html, network_media, network_jsons = await fetch_with_playwright(url)
                html_media = extract_media_urls(html, url)
                for k in ("images", "gifs", "json"):
                    media[k] = network_media[k] | html_media[k]
            else:
                async with http.get(url) as resp:
                    if resp.status != 200:
                        await status_msg.edit_text(f"❌ Не удалось открыть страницу (HTTP {resp.status}).")
                        return
                    html = await resp.text(errors="ignore")
                media = extract_media_urls(html, url)

            tasks_meta = []
            for category in ("images", "gifs", "json"):
                if category in selected:
                    for idx, file_url in enumerate(sorted(media[category]), start=1):
                        tasks_meta.append((category, idx, file_url))

            inline_jsons = []
            if "json" in selected:
                soup = BeautifulSoup(html, "html.parser")
                for idx, sc in enumerate(soup.find_all("script", attrs={"type": "application/json"}), start=1):
                    if sc.string and sc.string.strip():
                        inline_jsons.append((f"json/inline_{idx:03d}.json", sc.string.strip().encode("utf-8")))

            extra_jsons = network_jsons if "json" in selected else []

            total_found = len(tasks_meta) + len(inline_jsons) + len(extra_jsons)
            if total_found == 0:
                await status_msg.edit_text("😕 По выбранным форматам на этой странице ничего не найдено.")
                return

            await status_msg.edit_text(f"📥 Найдено ресурсов: **{total_found}**. Скачиваю и пакую в ZIP...", parse_mode="Markdown")

            zip_buffer = io.BytesIO()
            downloaded_count = 0
            current_size = 0
            skipped_by_limit = 0

            semaphore = asyncio.Semaphore(10)

            async def fetch_file(cat: str, idx: int, file_url: str):
                async with semaphore:
                    try:
                        async with http.get(file_url) as f_resp:
                            if f_resp.status == 200:
                                data = await f_resp.read()
                                if data:
                                    return make_safe_filename(file_url, idx, cat), data
                    except Exception:
                        return None
                return None

            results = await asyncio.gather(*(fetch_file(c, i, u) for c, i, u in tasks_meta))

            with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
                for item in results:
                    if not item:
                        continue
                    arcname, data = item
                    if current_size + len(data) > MAX_ARCHIVE_SIZE_BYTES:
                        skipped_by_limit += 1
                        continue
                    zf.writestr(arcname, data)
                    current_size += len(data)
                    downloaded_count += 1

                for arcname, data in inline_jsons:
                    if current_size + len(data) > MAX_ARCHIVE_SIZE_BYTES:
                        skipped_by_limit += 1
                        continue
                    zf.writestr(arcname, data)
                    current_size += len(data)
                    downloaded_count += 1

                for arcname, data in extra_jsons:
                    if current_size + len(data) > MAX_ARCHIVE_SIZE_BYTES:
                        skipped_by_limit += 1
                        continue
                    zf.writestr(arcname, data)
                    current_size += len(data)
                    downloaded_count += 1

            if downloaded_count == 0:
                await status_msg.edit_text("❌ Не удалось скачать ни одного файла (возможно, сайт блокирует доступ).")
                return

            zip_buffer.seek(0)
            domain = urlparse(url).netloc.replace(".", "_") or "site"
            archive_name = f"{domain}_media.zip"
            doc = BufferedInputFile(zip_buffer.read(), filename=archive_name)

            caption = f"✅ Готово! Упаковано файлов: **{downloaded_count}**"
            if skipped_by_limit > 0:
                caption += f"\n⚠️ Пропущено из-за лимита Telegram (50 МБ): {skipped_by_limit}"

            await status_msg.delete()
            await callback.message.answer_document(doc, caption=caption, parse_mode="Markdown")

    except Exception as e:
        await status_msg.edit_text(f"❌ Ошибка при обработке страницы:\n`{e}`", parse_mode="Markdown")


async def health_check(request):
    return web.Response(text="OK - Bot is running")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"HTTP-сервер запущен на порту {port}")


async def main():
    await start_web_server()
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    print("Приватный бот запущен...")
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
