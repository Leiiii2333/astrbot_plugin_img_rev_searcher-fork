# astrbot_plugin_img_rev_searcher (v4.0.0)

> [!NOTE]
> **本地精简重写版（已锁定更新）**：原始上游仓库为 [drdon1234/astrbot_plugin_img_rev_searcher](https://github.com/drdon1234/astrbot_plugin_img_rev_searcher)（原作者 `drdon1234`）。当前 v4.0.0 为本地精简异步重写版本，已移除更新仓库地址，并在 `plugin_install_sources` 中标记为 `upload` 以防止覆盖。

精简全异步以图搜图插件（AstrBot v4.30.5+），仅保留稳定的 **SauceNAO** 与 **AnimeTrace** 引擎。

## 使用方法
- `/搜图 [saucenao|animetrace|all] [图片URL]`（也可直接附带图片或回复图片消息）
- 别名：`/以图搜图`、`/imgsearch`
- LLM 工具：`reverse_image_search`
- 通用网页以图搜图（Google Lens / 必应 / 百度识图等）请直接使用 Playwright MCP（`browser_navigate`）。
