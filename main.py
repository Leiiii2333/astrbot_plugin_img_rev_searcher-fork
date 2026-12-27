"""Slim AstrBot plugin for reverse image search (SauceNAO + AnimeTrace)."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image as AstrImage, Reply
from astrbot.api.star import Context, Star

from .engines import (
    WEB_VISUAL_SEARCH_HINT,
    EngineResult,
    ImageDownloadError,
    ReverseSearchClient,
)

UNSUPPORTED_WEB_ENGINES = {"google", "lens", "bing", "baidu", "tineye", "ehentai", "eh", "copyseeker"}


class ImgRevSearcherPlugin(Star):
    """精简以图搜图插件（v4.0.0：SauceNAO + AnimeTrace）。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config: dict[str, Any] = config if config is not None else {}
        self._enable_saucenao = True
        self._enable_animetrace = True
        self._default_engine = "all"
        self._client = self._build_client()

    def _build_client(self) -> ReverseSearchClient:
        cfg = self.config
        # Backward-compatible read fallback for legacy nested configs
        saucenao_legacy = (cfg.get("default_params") or {}).get("saucenao") or {}
        animetrace_legacy = (cfg.get("default_params") or {}).get("animetrace") or {}
        avail_legacy = cfg.get("available_apis") or {}

        proxy = str(cfg.get("proxy") or cfg.get("proxies") or "").strip()
        api_key = str(cfg.get("saucenao_api_key") or saucenao_legacy.get("api_key") or "").strip()

        self._enable_saucenao = bool(cfg.get("enable_saucenao", avail_legacy.get("saucenao", True)))
        self._enable_animetrace = bool(cfg.get("enable_animetrace", avail_legacy.get("animetrace", True)))
        default_engine = str(cfg.get("default_engine", "all") or "all").strip().lower()
        self._default_engine = default_engine if default_engine in {"all", "saucenao", "animetrace"} else "all"

        def _to_int(val: Any, default: int) -> int:
            try:
                return int(val)
            except (TypeError, ValueError):
                return default

        return ReverseSearchClient(
            proxy=proxy,
            timeout=float(_to_int(cfg.get("timeout", 25), 25)),
            saucenao_api_key=api_key,
            saucenao_numres=_to_int(cfg.get("saucenao_numres", saucenao_legacy.get("numres", 5)), 5),
            saucenao_minsim=_to_int(cfg.get("saucenao_minsim", saucenao_legacy.get("minsim", 30)), 30),
            saucenao_hide=_to_int(cfg.get("saucenao_hide", saucenao_legacy.get("hide", 3)), 3),
            animetrace_model=str(
                cfg.get("animetrace_model") or animetrace_legacy.get("model") or "full_game_model_kira"
            ),
            animetrace_is_multi=_to_int(
                cfg.get("animetrace_is_multi", animetrace_legacy.get("is_multi", 0)), 0
            ),
            animetrace_ai_detect=_to_int(
                cfg.get("animetrace_ai_detect", animetrace_legacy.get("ai_detect", 1)), 1
            ),
        )

    async def terminate(self) -> None:
        if self._client is not None:
            await self._client.close()

    @staticmethod
    def _find_image_components(event: AstrMessageEvent) -> list[AstrImage]:
        images: list[AstrImage] = []
        for comp in event.get_messages():
            if isinstance(comp, AstrImage):
                images.append(comp)
            elif isinstance(comp, Reply) and isinstance(comp.chain, list):
                for sub in comp.chain:
                    if isinstance(sub, AstrImage):
                        images.append(sub)
        return images

    async def _resolve_image_bytes(
        self,
        *,
        event: AstrMessageEvent | None = None,
        image_url: str = "",
    ) -> tuple[bytes | None, str]:
        """Resolve image bytes from explicit URL or event Image/Reply components."""
        target_url = (image_url or "").strip()
        if target_url:
            data = await self._client.download_image(target_url)
            return data, target_url

        if event is None:
            return None, ""

        for img in self._find_image_components(event):
            for candidate in (getattr(img, "url", ""), getattr(img, "file", "")):
                if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
                    data = await self._client.download_image(candidate)
                    return data, candidate
                if isinstance(candidate, str) and candidate.startswith("base64://"):
                    try:
                        return base64.b64decode(candidate[9:]), "base64"
                    except Exception as exc:  # noqa: BLE001
                        raise ImageDownloadError(f"解析 base64 图片失败: {exc}") from exc
                if isinstance(candidate, str) and candidate:
                    p = Path(candidate)
                    if p.is_file():
                        return await asyncio.to_thread(p.read_bytes), str(p)
            # Fallback to AstrBot component resolver
            try:
                b64 = await img.convert_to_base64()
                return base64.b64decode(b64), "component"
            except Exception as exc:  # noqa: BLE001
                raise ImageDownloadError(f"读取消息图片失败: {exc}") from exc

        return None, ""

    @staticmethod
    def _parse_command(message_str: str) -> tuple[str, str, str]:
        """Parse /搜图 [engine] [url] returning (engine, url, unsupported_note)."""
        tokens = (message_str or "").strip().split()
        if tokens and tokens[0].lstrip("/").lower() in {"搜图", "以图搜图", "imgsearch"}:
            tokens = tokens[1:]

        engine = ""
        url = ""
        unsupported = ""
        for tok in tokens:
            low = tok.lower()
            if tok.startswith(("http://", "https://")):
                url = tok
            elif low in {"all", "both", "全部"}:
                engine = "all"
            elif low in {"saucenao", "sauce", "s"}:
                engine = "saucenao"
            elif low in {"animetrace", "anime", "trace", "a"}:
                engine = "animetrace"
            elif low in UNSUPPORTED_WEB_ENGINES:
                unsupported = low
        return engine, url, unsupported

    def _select_engines(self, requested: str) -> list[str]:
        choice = (requested or self._default_engine or "all").lower()
        selected: list[str] = []
        if choice in {"all", "saucenao"} and self._enable_saucenao:
            selected.append("saucenao")
        if choice in {"all", "animetrace"} and self._enable_animetrace:
            selected.append("animetrace")
        return selected

    async def _run_engines(
        self,
        engines: list[str],
        *,
        image_bytes: bytes | None = None,
        image_url: str | None = None,
    ) -> list[EngineResult]:
        tasks = []
        for eng in engines:
            if eng == "saucenao":
                tasks.append(
                    self._client.search_saucenao(image_bytes=image_bytes, image_url=image_url)
                )
            elif eng == "animetrace":
                tasks.append(
                    self._client.search_animetrace(image_bytes=image_bytes, image_url=image_url)
                )
        if not tasks:
            return []
        return list(await asyncio.gather(*tasks))

    @staticmethod
    def _format_results(results: list[EngineResult]) -> str:
        sections: list[str] = []
        any_match = False

        for res in results:
            if res.engine == "saucenao":
                if res.status == "ok":
                    any_match = True
                    lines = ["🔎 [SauceNAO 结果]"]
                    for idx, item in enumerate(res.items[:3], 1):
                        lines.append(
                            f"{idx}. 相似度 {item['similarity']:.1f}% | "
                            f"{item.get('title') or '无标题'}"
                        )
                        if item.get("author"):
                            lines.append(f"   画师：{item['author']}")
                        if item.get("url"):
                            lines.append(f"   链接：{item['url']}")
                    rem_short = res.meta.get("short_remaining")
                    rem_long = res.meta.get("long_remaining")
                    if rem_short is not None or rem_long is not None:
                        lines.append(f"   (剩余配额: 30s={rem_short}, 24h={rem_long})")
                    sections.append("\n".join(lines))
                else:
                    sections.append(f"⚠️ [SauceNAO] {res.message}")

            elif res.engine == "animetrace":
                if res.status == "ok":
                    any_match = True
                    ai_flag = "是" if res.meta.get("ai_generated") else "否"
                    lines = [f"🎭 [AnimeTrace 识别结果] (AI生成: {ai_flag})"]
                    for idx, item in enumerate(res.items[:5], 1):
                        lines.append(
                            f"{idx}. 角色：{item.get('character') or '未知'} | "
                            f"作品：{item.get('work') or '未知'}"
                        )
                    sections.append("\n".join(lines))
                else:
                    sections.append(f"⚠️ [AnimeTrace] {res.message}")

        if not any_match:
            sections.append(f"💡 {WEB_VISUAL_SEARCH_HINT}")
        return "\n\n".join(sections)

    @filter.command("搜图", alias={"以图搜图", "imgsearch"})
    async def cmd_reverse_search(self, event: AstrMessageEvent):
        """以图搜图指令：/搜图 [saucenao|animetrace|all] [图片URL]（可附带或回复图片）"""
        req_engine, text_url, unsupported = self._parse_command(event.get_message_str())
        if unsupported:
            yield event.plain_result(
                f"ℹ️ 暂不支持内置 {unsupported} 爬虫引擎。\n{WEB_VISUAL_SEARCH_HINT}"
            )
            return

        engines = self._select_engines(req_engine)
        if not engines:
            yield event.plain_result("当前未启用任何搜图引擎，请在插件配置中启用 SauceNAO 或 AnimeTrace。")
            return

        try:
            image_bytes, source_desc = await self._resolve_image_bytes(
                event=event, image_url=text_url
            )
        except ImageDownloadError as exc:
            yield event.plain_result(f"❌ 图片获取失败：{exc}")
            return

        if image_bytes is None:
            yield event.plain_result(
                "用法：/搜图 [saucenao|animetrace|all] [图片URL]\n"
                "请在消息中附带图片、回复一张图片，或直接附上图片 URL。\n"
                f"提示：{WEB_VISUAL_SEARCH_HINT}"
            )
            return

        logger.info("img_rev_searcher running engines=%s source=%s", engines, source_desc)
        results = await self._run_engines(engines, image_bytes=image_bytes)
        yield event.plain_result(self._format_results(results))

    @filter.llm_tool(name="reverse_image_search")
    async def reverse_image_search(
        self,
        event: AstrMessageEvent,
        image_url: str = "",
        engine: str = "all",
    ) -> str:
        """使用 SauceNAO 与 AnimeTrace 对图片执行异步以图搜图（查找插画出处或动漫角色）。

        若未传入 image_url，将自动提取当前消息或引用消息中的图片。
        注意：通用网页视觉检索（Google Lens / 必应 / 百度识图）请使用 Playwright MCP。

        Args:
            image_url(string): 可选图片直链 URL；留空时自动读取用户消息或引用消息中的图片。
            engine(string): 引擎选择，可选 all、saucenao、animetrace，默认 all。
        """
        low_engine = (engine or "all").strip().lower()
        if low_engine in UNSUPPORTED_WEB_ENGINES:
            return json.dumps(
                {
                    "status": "unsupported_engine",
                    "engine": low_engine,
                    "message": WEB_VISUAL_SEARCH_HINT,
                    "fallback_tool": "browser_navigate",
                },
                ensure_ascii=False,
                indent=2,
            )

        engines = self._select_engines(low_engine)
        if not engines:
            return json.dumps(
                {"status": "error", "message": "未启用任何搜图引擎。"},
                ensure_ascii=False,
            )

        try:
            image_bytes, _ = await self._resolve_image_bytes(
                event=event, image_url=image_url
            )
        except ImageDownloadError as exc:
            return json.dumps(
                {"status": "download_error", "message": str(exc)},
                ensure_ascii=False,
            )

        if image_bytes is None:
            return json.dumps(
                {
                    "status": "missing_image",
                    "message": "未在参数或当前消息中找到可搜索的图片。",
                },
                ensure_ascii=False,
            )

        results = await self._run_engines(engines, image_bytes=image_bytes)
        payload = {
            "status": "ok" if any(r.status == "ok" for r in results) else "no_match",
            "results": [r.to_dict() for r in results],
            "web_search_note": WEB_VISUAL_SEARCH_HINT,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)
