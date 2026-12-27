"""Slim async reverse image search engines (SauceNAO + AnimeTrace) via httpx."""

from __future__ import annotations

import asyncio
import io
import ipaddress
import socket
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

try:
    from PIL import Image as PILImage
except ImportError:  # pragma: no cover - Pillow is optional fallback for GIFs
    PILImage = None  # type: ignore[assignment]

SAUCENAO_ENDPOINT = "https://saucenao.com/search.php"
ANIMETRACE_ENDPOINT = "https://api.animetrace.com/v1/search"

WEB_VISUAL_SEARCH_HINT = (
    "通用网页以图搜图（如 Google Lens、必应识图、百度识图、TinEye、E-Hentai）"
    "已从本插件移除；如需通用网页视觉检索，请调用 Playwright MCP（browser_navigate）"
    "直接访问对应搜索引擎网页。"
)


class ImageDownloadError(RuntimeError):
    """Raised when downloading the query image fails."""


_ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})
_REDIRECT_STATUSES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata.google.internal",
        "metadata.goog",
    }
)
_BLOCKED_HOST_SUFFIXES: tuple[str, ...] = (".localhost", ".local", ".internal")
_BLOCKED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
)
# RFC 2544 space used by Clash/Mihomo fake-ip TUN DNS; allowed only for DNS results, never raw IP literals.
_FAKE_IP_DNS_NETWORK = ipaddress.ip_network("198.18.0.0/15")


def _normalize_host(raw_host: str) -> str:
    host = (raw_host or "").strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host.rstrip(".")


def _is_blocked_hostname(host: str) -> bool:
    return host in _BLOCKED_HOSTNAMES or any(host.endswith(suffix) for suffix in _BLOCKED_HOST_SUFFIXES)


def _try_parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _is_blocked_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_fake_ip_dns: bool = False,
) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_blocked_ip(ip.ipv4_mapped, allow_fake_ip_dns=allow_fake_ip_dns)
    if allow_fake_ip_dns and ip.version == 4 and ip in _FAKE_IP_DNS_NETWORK:
        return False
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    return any(ip.version == net.version and ip in net for net in _BLOCKED_NETWORKS)


async def _resolve_host_ips(
    host: str,
    *,
    timeout_seconds: float = 5.0,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, None, type=socket.SOCK_STREAM),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError as exc:
        raise ImageDownloadError(f"DNS 解析超时，已拒绝访问: {host}") from exc
    except OSError as exc:
        raise ImageDownloadError(f"DNS 解析失败，已拒绝访问: {host} ({exc})") from exc

    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = sockaddr[0]
        if isinstance(raw_ip, str) and "%" in raw_ip:
            raw_ip = raw_ip.split("%", 1)[0]
        if raw_ip in seen:
            continue
        seen.add(raw_ip)
        parsed = _try_parse_ip(raw_ip)
        if parsed is not None:
            ips.append(parsed)
    if not ips:
        raise ImageDownloadError(f"域名未返回有效 IP，已拒绝访问: {host}")
    return ips


async def _validate_image_url(
    url: str,
    *,
    resolver: Callable[[str], Any] | None = None,
) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        raise ImageDownloadError("图片 URL 不能为空。")
    parts = urlsplit(cleaned)
    scheme = (parts.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise ImageDownloadError(f"无效的图片 URL 协议: {scheme or 'unknown'}://")
    if parts.username is not None or parts.password is not None:
        raise ImageDownloadError("禁止使用包含用户名或密码的图片 URL。")
    host = _normalize_host(parts.hostname or "")
    if not host:
        raise ImageDownloadError("图片 URL 缺少有效主机名。")
    if _is_blocked_hostname(host):
        raise ImageDownloadError(f"已拦截受保护的本地/内网主机名: {host}")

    literal_ip = _try_parse_ip(host)
    if literal_ip is not None:
        if _is_blocked_ip(literal_ip, allow_fake_ip_dns=False):
            raise ImageDownloadError(f"已拦截内网/保留 IP 地址: {literal_ip}")
        return cleaned

    if resolver is not None:
        resolved_raw = await resolver(host)
        ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        for item in resolved_raw:
            parsed = (
                item
                if isinstance(item, (ipaddress.IPv4Address, ipaddress.IPv6Address))
                else _try_parse_ip(str(item))
            )
            if parsed is not None:
                ips.append(parsed)
        if not ips:
            raise ImageDownloadError(f"域名未返回有效 IP，已拒绝访问: {host}")
    else:
        ips = await _resolve_host_ips(host)

    for ip in ips:
        if _is_blocked_ip(ip, allow_fake_ip_dns=True):
            raise ImageDownloadError(f"域名 {host} 解析到受保护地址 {ip}，已拦截。")
    return cleaned


@dataclass(slots=True)
class EngineResult:
    """Normalized result returned by a reverse image search engine."""

    engine: str
    status: str  # "ok" | "no_match" | "missing_key" | "rate_limited" | "error"
    message: str = ""
    items: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _convert_gif_first_frame(image_bytes: bytes) -> bytes:
    if not image_bytes.startswith((b"GIF87a", b"GIF89a")) or PILImage is None:
        return image_bytes
    img = PILImage.open(io.BytesIO(image_bytes))
    img.seek(0)
    out = io.BytesIO()
    img.convert("RGB").save(out, format="JPEG", quality=88)
    return out.getvalue()


async def prepare_upload_bytes(image_bytes: bytes) -> bytes:
    """Convert animated GIF bytes to first-frame JPEG when Pillow is available."""
    if image_bytes.startswith((b"GIF87a", b"GIF89a")) and PILImage is not None:
        try:
            return await asyncio.to_thread(_convert_gif_first_frame, image_bytes)
        except Exception:  # noqa: BLE001
            return image_bytes
    return image_bytes


def _extract_saucenao_title(data: dict[str, Any]) -> str:
    for key in ("title", "material", "jp_name", "eng_name", "source", "created_at"):
        val = data.get(key)
        if val:
            return str(val)
    return ""


def _extract_saucenao_author(data: dict[str, Any]) -> str:
    for key in (
        "author",
        "member_name",
        "creator",
        "twitter_user_handle",
        "pawoo_user_display_name",
        "author_name",
        "user_name",
        "artist",
        "company",
    ):
        val = data.get(key)
        if isinstance(val, list) and val:
            return ", ".join(str(x) for x in val if x)
        if val:
            return str(val)
    return ""


def _extract_saucenao_url(data: dict[str, Any]) -> str:
    if data.get("pixiv_id"):
        return f"https://www.pixiv.net/artworks/{data['pixiv_id']}"
    if data.get("danbooru_id"):
        return f"https://danbooru.donmai.us/posts/{data['danbooru_id']}"
    if data.get("gelbooru_id"):
        return f"https://gelbooru.com/index.php?page=post&s=view&id={data['gelbooru_id']}"
    if data.get("yandere_id"):
        return f"https://yande.re/post/show/{data['yandere_id']}"
    if data.get("pawoo_id") and data.get("pawoo_user_acct"):
        return f"https://pawoo.net/@{data['pawoo_user_acct']}/{data['pawoo_id']}"
    if data.get("getchu_id"):
        return f"https://www.getchu.com/soft.phtml?id={data['getchu_id']}"
    ext_urls = data.get("ext_urls")
    if isinstance(ext_urls, list) and ext_urls:
        return str(ext_urls[0])
    return ""


def _extract_saucenao_author_url(data: dict[str, Any]) -> str:
    if data.get("pixiv_id") and data.get("member_id"):
        return f"https://www.pixiv.net/users/{data['member_id']}"
    if data.get("seiga_id") and data.get("member_id"):
        return f"https://seiga.nicovideo.jp/user/illust/{data['member_id']}"
    if data.get("twitter_user_id"):
        return f"https://twitter.com/intent/user?user_id={data['twitter_user_id']}"
    if data.get("pawoo_user_acct"):
        return f"https://pawoo.net/@{data['pawoo_user_acct']}"
    return str(data.get("author_url") or "")


class ReverseSearchClient:
    """Async HTTP client wrapping SauceNAO and AnimeTrace engines."""

    def __init__(
        self,
        *,
        proxy: str = "",
        timeout: float = 25.0,
        saucenao_api_key: str = "",
        saucenao_numres: int = 5,
        saucenao_minsim: int = 30,
        saucenao_hide: int = 3,
        animetrace_model: str = "full_game_model_kira",
        animetrace_is_multi: int = 0,
        animetrace_ai_detect: int = 1,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.proxy = proxy.strip()
        self.timeout = max(5.0, min(float(timeout or 25.0), 60.0))
        self.saucenao_api_key = saucenao_api_key.strip()
        self.saucenao_numres = max(1, min(int(saucenao_numres or 5), 10))
        self.saucenao_minsim = max(0, min(int(saucenao_minsim if saucenao_minsim is not None else 30), 100))
        self.saucenao_hide = max(0, min(int(saucenao_hide if saucenao_hide is not None else 3), 3))
        self.animetrace_model = (animetrace_model or "full_game_model_kira").strip()
        self.animetrace_is_multi = int(animetrace_is_multi or 0)
        self.animetrace_ai_detect = int(animetrace_ai_detect if animetrace_ai_detect is not None else 1)

        self._client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(self.timeout),
            proxy=self.proxy or None,
            transport=transport,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                )
            },
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def download_image(
        self,
        url: str,
        *,
        max_bytes: int = 15 * 1024 * 1024,
        max_redirects: int = 5,
        resolver: Callable[[str], Any] | None = None,
    ) -> bytes:
        """Download image bytes with SSRF guard, hop-by-hop redirects, and streaming size cap."""
        current = await _validate_image_url(url, resolver=resolver)

        for _ in range(max_redirects + 1):
            await _validate_image_url(current, resolver=resolver)
            try:
                async with self._client.stream("GET", current, follow_redirects=False) as resp:
                    if resp.status_code in _REDIRECT_STATUSES:
                        loc = (resp.headers.get("location") or "").strip()
                        if not loc:
                            raise ImageDownloadError("下载待搜索图片时重定向缺少 Location。")
                        current = await _validate_image_url(urljoin(current, loc), resolver=resolver)
                        continue

                    if resp.status_code >= 400:
                        raise ImageDownloadError(f"下载待搜索图片失败（HTTP {resp.status_code}）。")

                    content_type = (resp.headers.get("Content-Type") or "").lower()
                    if content_type and not (
                        content_type.startswith("image/")
                        or "octet-stream" in content_type
                    ):
                        raise ImageDownloadError(
                            f"目标 URL 返回的不是图片内容（Content-Type: {content_type}）。"
                        )

                    content_length = (resp.headers.get("Content-Length") or "").strip()
                    if content_length.isdigit() and int(content_length) > max_bytes:
                        raise ImageDownloadError(
                            f"图片体积超过限制（{content_length} bytes > {max_bytes} bytes）。"
                        )

                    buf = bytearray()
                    async for chunk in resp.aiter_bytes():
                        if len(buf) + len(chunk) > max_bytes:
                            raise ImageDownloadError(
                                f"图片体积超过限制（> {max_bytes} bytes）。"
                            )
                        buf.extend(chunk)

                    if not buf:
                        raise ImageDownloadError("下载到的图片内容为空。")
                    return bytes(buf)
            except ImageDownloadError:
                raise
            except httpx.TimeoutException as exc:
                raise ImageDownloadError("下载待搜索图片超时，请检查网络或代理设置。") from exc
            except httpx.HTTPError as exc:
                raise ImageDownloadError(f"下载待搜索图片失败: {exc}") from exc

        raise ImageDownloadError(f"下载待搜索图片重定向次数超过限制（{max_redirects}）。")

    async def search_saucenao(
        self,
        *,
        image_bytes: bytes | None = None,
        image_url: str | None = None,
    ) -> EngineResult:
        """Query SauceNAO API with missing-key guard and rate-limit handling."""
        if not self.saucenao_api_key:
            return EngineResult(
                engine="saucenao",
                status="missing_key",
                message=(
                    "未配置 SauceNAO API Key，无法调用 SauceNAO。"
                    "请在插件配置中填写 saucenao_api_key（可在 https://saucenao.com/user.php?page=search-api 获取）。"
                ),
            )

        if image_bytes is None and not image_url:
            return EngineResult(
                engine="saucenao",
                status="error",
                message="缺少待搜索的图片数据或 URL。",
            )

        params: dict[str, Any] = {
            "api_key": self.saucenao_api_key,
            "output_type": 2,
            "numres": self.saucenao_numres,
            "hide": self.saucenao_hide,
            "minsim": self.saucenao_minsim,
            "db": 999,
        }
        files = None
        if image_bytes is not None:
            upload_bytes = await prepare_upload_bytes(image_bytes)
            files = {"file": ("image.jpg", upload_bytes, "image/jpeg")}
        elif image_url:
            params["url"] = image_url

        try:
            resp = await self._client.post(SAUCENAO_ENDPOINT, params=params, files=files)
        except httpx.TimeoutException:
            return EngineResult(
                engine="saucenao",
                status="error",
                message="SauceNAO 请求超时，请稍后重试或检查代理设置。",
            )
        except httpx.HTTPError as exc:
            return EngineResult(
                engine="saucenao",
                status="error",
                message=f"SauceNAO 网络请求失败: {exc}",
            )

        if resp.status_code == 429:
            return EngineResult(
                engine="saucenao",
                status="rate_limited",
                message="SauceNAO 触发请求频率限制（HTTP 429），请稍后再试。",
            )
        if resp.status_code in {401, 403}:
            return EngineResult(
                engine="saucenao",
                status="error",
                message=f"SauceNAO 鉴权失败（HTTP {resp.status_code}），请检查 saucenao_api_key 是否有效。",
            )

        try:
            payload = resp.json()
        except ValueError:
            return EngineResult(
                engine="saucenao",
                status="error",
                message=f"SauceNAO 返回非 JSON 响应（HTTP {resp.status_code}）。",
            )

        header = payload.get("header") or {}
        api_status = header.get("status", 0)
        short_rem = header.get("short_remaining")
        long_rem = header.get("long_remaining")

        if (short_rem is not None and int(short_rem) <= 0) or (
            long_rem is not None and int(long_rem) <= 0
        ):
            if not payload.get("results"):
                return EngineResult(
                    engine="saucenao",
                    status="rate_limited",
                    message=(
                        f"SauceNAO 配额已耗尽（short_remaining={short_rem}, long_remaining={long_rem}）。"
                    ),
                )

        if isinstance(api_status, int) and api_status != 0:
            err_msg = str(header.get("message") or f"API status={api_status}")
            status_kind = "rate_limited" if "limit" in err_msg.lower() else "error"
            return EngineResult(
                engine="saucenao",
                status=status_kind,
                message=f"SauceNAO 返回错误: {err_msg}",
            )

        raw_results = payload.get("results") or []
        items: list[dict[str, Any]] = []
        for entry in raw_results:
            if not isinstance(entry, dict):
                continue
            entry_header = entry.get("header") or {}
            entry_data = entry.get("data") or {}
            try:
                similarity = float(entry_header.get("similarity") or 0.0)
            except (TypeError, ValueError):
                similarity = 0.0
            if similarity < self.saucenao_minsim:
                continue
            url = _extract_saucenao_url(entry_data)
            title = _extract_saucenao_title(entry_data)
            author = _extract_saucenao_author(entry_data)
            if not (title or url or author):
                continue
            items.append(
                {
                    "similarity": similarity,
                    "title": title,
                    "author": author,
                    "author_url": _extract_saucenao_author_url(entry_data),
                    "url": url,
                    "ext_urls": entry_data.get("ext_urls") or [],
                    "index_name": str(entry_header.get("index_name") or ""),
                    "thumbnail": str(entry_header.get("thumbnail") or ""),
                }
            )

        meta = {
            "short_remaining": short_rem,
            "long_remaining": long_rem,
        }
        if not items:
            return EngineResult(
                engine="saucenao",
                status="no_match",
                message=f"SauceNAO 未找到相似度 >= {self.saucenao_minsim}% 的匹配结果。",
                meta=meta,
            )

        return EngineResult(
            engine="saucenao",
            status="ok",
            items=items,
            meta=meta,
        )

    async def search_animetrace(
        self,
        *,
        image_bytes: bytes | None = None,
        image_url: str | None = None,
        model: str | None = None,
    ) -> EngineResult:
        """Query AnimeTrace API for anime character / work identification."""
        if image_bytes is None and not image_url:
            return EngineResult(
                engine="animetrace",
                status="error",
                message="缺少待搜索的图片数据或 URL。",
            )

        params: dict[str, Any] = {
            "model": (model or self.animetrace_model).strip(),
            "is_multi": self.animetrace_is_multi,
            "ai_detect": self.animetrace_ai_detect,
        }

        try:
            if image_bytes is not None:
                upload_bytes = await prepare_upload_bytes(image_bytes)
                files = {"file": ("image.jpg", upload_bytes, "image/jpeg")}
                form_data = {k: str(v) for k, v in params.items()}
                resp = await self._client.post(
                    ANIMETRACE_ENDPOINT,
                    files=files,
                    data=form_data,
                )
            else:
                resp = await self._client.post(
                    ANIMETRACE_ENDPOINT,
                    json={"url": image_url, **params},
                )
        except httpx.TimeoutException:
            return EngineResult(
                engine="animetrace",
                status="error",
                message="AnimeTrace 请求超时，请稍后重试或检查代理设置。",
            )
        except httpx.HTTPError as exc:
            return EngineResult(
                engine="animetrace",
                status="error",
                message=f"AnimeTrace 网络请求失败: {exc}",
            )

        if resp.status_code == 429:
            return EngineResult(
                engine="animetrace",
                status="rate_limited",
                message="AnimeTrace 请求过于频繁（HTTP 429），请稍后再试。",
            )

        try:
            payload = resp.json()
        except ValueError:
            return EngineResult(
                engine="animetrace",
                status="error",
                message=f"AnimeTrace 返回非 JSON 响应（HTTP {resp.status_code}）。",
            )

        code = payload.get("code")
        if resp.status_code >= 400 or (code not in (0, 200, None) and not payload.get("data")):
            err_msg = str(
                payload.get("zh_message")
                or payload.get("message")
                or f"HTTP {resp.status_code}, code={code}"
            )
            return EngineResult(
                engine="animetrace",
                status="error",
                message=f"AnimeTrace 识别失败: {err_msg}",
            )

        items: list[dict[str, Any]] = []
        for block in payload.get("data") or []:
            if not isinstance(block, dict):
                continue
            for char in block.get("character") or []:
                if not isinstance(char, dict):
                    continue
                name = str(char.get("character") or "").strip()
                work = str(char.get("work") or "").strip()
                if name or work:
                    items.append({"character": name, "work": work})

        is_ai = bool(payload.get("ai", False))
        meta = {"ai_generated": is_ai, "trace_id": str(payload.get("trace_id") or "")}
        if not items:
            return EngineResult(
                engine="animetrace",
                status="no_match",
                message="AnimeTrace 未识别出明确的动漫角色。",
                meta=meta,
            )

        return EngineResult(
            engine="animetrace",
            status="ok",
            items=items,
            meta=meta,
        )
