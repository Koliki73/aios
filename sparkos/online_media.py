"""Политика открытия онлайн-источников видео.

Этот модуль не утверждает, что конкретный фильм доступен легально в каждой
стране. Он только ограничивает открытие известными HTTPS-доменами сервисов и
каталогов, показывает пользователю provider и требует отдельного подтверждения
перед навигацией браузера.
"""
from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

# Домен — это allowlist навигации, а не гарантия лицензии. Доступность фильма
# и подписка зависят от страны и аккаунта; это всегда показываем человеку.
PROVIDERS: dict[str, str] = {
    "youtube.com": "YouTube",
    "youtu.be": "YouTube",
    "netflix.com": "Netflix",
    "primevideo.com": "Prime Video",
    "amazon.com": "Amazon / Prime Video",
    "disneyplus.com": "Disney+",
    "max.com": "Max",
    "hulu.com": "Hulu",
    "tv.apple.com": "Apple TV",
    "apple.com": "Apple TV",
    "mubi.com": "MUBI",
    "rakuten.tv": "Rakuten TV",
    "justwatch.com": "JustWatch",
    "videoland.com": "Videoland",
    "pathe-thuis.nl": "Pathé Thuis",
    "npo.nl": "NPO Start",
    "nlziet.nl": "NLZIET",
    "kinopoisk.ru": "Кинопоиск",
    "okko.tv": "Okko",
    "ivi.ru": "Иви",
    "wink.ru": "Wink",
}
CATALOG_ONLY = {"justwatch.com"}


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").casefold().rstrip(".")
    except ValueError:
        return ""


def provider_for(url: str) -> str | None:
    host = _host(url)
    for domain, name in PROVIDERS.items():
        if host == domain or host.endswith("." + domain):
            return name
    return None


def validate_url(url: str) -> dict:
    """Проверить URL без сетевого запроса и вернуть безопасное описание."""
    raw = str(url or "").strip()
    try:
        parsed = urlsplit(raw)
        # username/password, нестандартные порты и неполный URL не открываем.
        if parsed.scheme.casefold() != "https" or parsed.username or parsed.password:
            raise ValueError("разрешены только HTTPS-ссылки без логина и пароля")
        if parsed.port not in (None, 443):
            raise ValueError("нестандартный порт запрещён")
        provider = provider_for(raw)
        if not provider:
            raise ValueError("домен не входит в список известных видеосервисов")
        host = parsed.hostname or ""
        clean = urlunsplit(("https", host, parsed.path or "/", parsed.query, ""))
    except (ValueError, TypeError):
        raise ValueError("ссылка не разрешена: нужен HTTPS-адрес известного видеосервиса")
    return {
        "url": clean,
        "provider": provider,
        "domain": host.casefold(),
        "catalog_only": host.casefold() in CATALOG_ONLY,
        "requires_confirmation": True,
        "availability_note": "Доступность зависит от страны, подписки и аккаунта.",
    }


def filter_results(items: list[dict], query: str = "", limit: int = 8) -> list[dict]:
    """Оставить только источники с известными доменами и компактные поля."""
    out: list[dict] = []
    seen: set[str] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        try:
            info = validate_url(str(item.get("url") or ""))
        except ValueError:
            continue
        if info["url"] in seen:
            continue
        seen.add(info["url"])
        title = str(item.get("title") or "").strip()[:300]
        snippet = str(item.get("snippet") or "").strip()[:500]
        out.append({**info, "title": title or query[:300], "snippet": snippet,
                    "query": query[:300]})
        if len(out) >= max(1, min(int(limit), 12)):
            break
    return out


def open_source(url: str, title: str = "", provider: str = "") -> dict:
    """Подготовить открытие; сам браузер открывает только UI после approval."""
    info = validate_url(url)
    if provider and provider != info["provider"]:
        # Provider из поисковой выдачи нельзя использовать для подмены домена.
        info["provider_from_search"] = str(provider)[:120]
    info["title"] = str(title or "Источник видео")[:300]
    return info
