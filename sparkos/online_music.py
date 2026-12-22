"""Allowlist для online-музыки.

Открывается только официальный HTTPS-домен из списка. Этот модуль не
скачивает треки, не извлекает аудиопотоки, не обходит DRM и не предлагает
пиратские каталоги. ``open_source`` лишь возвращает безопасную ссылку для
открытия человеком в отдельной вкладке после явного подтверждения.
"""
from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

# Домен allowlist ограничивает навигацию, но не обещает, что конкретный трек
# доступен в стране пользователя или без подписки.
PROVIDERS: dict[str, str] = {
    "spotify.com": "Spotify",
    "music.apple.com": "Apple Music",
    "apple.com": "Apple Music",
    "youtube.com": "YouTube / YouTube Music",
    "youtu.be": "YouTube / YouTube Music",
    "music.youtube.com": "YouTube Music",
    "soundcloud.com": "SoundCloud",
    "bandcamp.com": "Bandcamp",
    "deezer.com": "Deezer",
    "tidal.com": "TIDAL",
    "qobuz.com": "Qobuz",
    "amazon.com": "Amazon Music",
    "music.amazon.com": "Amazon Music",
    "musicbrainz.org": "MusicBrainz",
    "discogs.com": "Discogs",
    "last.fm": "Last.fm",
    "mixcloud.com": "Mixcloud",
}
CATALOG_ONLY = {"musicbrainz.org", "discogs.com", "last.fm"}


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
    """Проверить URL без сетевого запроса."""
    raw = str(url or "").strip()
    try:
        parsed = urlsplit(raw)
        if parsed.scheme.casefold() != "https" or parsed.username or parsed.password:
            raise ValueError("разрешены только HTTPS-ссылки без логина и пароля")
        if parsed.port not in (None, 443):
            raise ValueError("нестандартный порт запрещён")
        provider = provider_for(raw)
        if not provider:
            raise ValueError("домен не входит в список разрешённых музыкальных источников")
        host = parsed.hostname or ""
        clean = urlunsplit(("https", host, parsed.path or "/", parsed.query, ""))
    except (ValueError, TypeError):
        raise ValueError(
            "ссылка не разрешена: нужен HTTPS-адрес официального музыкального "
            "сервиса или каталога"
        )
    return {
        "url": clean,
        "provider": provider,
        "domain": host.casefold(),
        "catalog_only": host.casefold() in CATALOG_ONLY,
        "requires_confirmation": True,
        "download_allowed": False,
        "drm_bypass": False,
        "availability_note": "Доступность зависит от страны, лицензии, подписки и аккаунта.",
    }


def filter_results(items: list[dict], query: str = "", limit: int = 8) -> list[dict]:
    """Оставить только безопасные источники и компактные поля для UI/агента."""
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
        out.append({
            **info,
            "title": str(item.get("title") or query or "Музыкальный источник")[:300],
            "snippet": str(item.get("snippet") or "").strip()[:500],
            "query": str(query or "")[:300],
        })
        if len(out) >= max(1, min(int(limit), 12)):
            break
    return out


def open_source(url: str, title: str = "", provider: str = "") -> dict:
    """Подготовить ссылку; проигрывание и подтверждение остаются в UI."""
    info = validate_url(url)
    if provider and provider != info["provider"]:
        info["provider_from_search"] = str(provider)[:120]
    info["title"] = str(title or "Музыкальный источник")[:300]
    return info


__all__ = ["CATALOG_ONLY", "PROVIDERS", "filter_results", "open_source",
           "provider_for", "validate_url"]
