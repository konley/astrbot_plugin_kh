"""Help card (/kh帮助) and version card (/kh版本) renderers."""

from __future__ import annotations

from ..core.config import PLUGIN_VERSION, KhConfig
from ..core.renderer import KhRenderer


def build_help_sections(prefix: str = "/") -> list[dict]:
    p = prefix
    return [
        {
            "title": "常用身份查询",
            "items": [
                f'<span class="cmd">{p}kh [@某人]</span> / <span class="cmd">{p}开合 [@某人]</span> / <span class="cmd">{p}你谁 @某人</span> / <span class="cmd">{p}他是谁 @某人</span>：查本群历史头像、昵称、群名片、头衔（不 @ 默认查自己）。',
                f'<span class="cmd">{p}KH [@某人]</span>：大写 KH 绕过条数限制，并跨互通组展示共同群档案 + 统计 + 关系图。',
            ],
        },
        {
            "title": "排行榜（共享 10 秒 CD）",
            "items": [
                f'<span class="cmd">{p}换头大王</span> / <span class="cmd">{p}专一大王</span> / <span class="cmd">{p}马甲大王</span>：按换头次数 / 当前头像时长 / 身份变更次数排行。',
                f'<span class="cmd">{p}潜水大王</span> / <span class="cmd">{p}活跃大王</span> / <span class="cmd">{p}冒泡大王</span> / <span class="cmd">{p}老资历</span> / <span class="cmd">{p}小资历</span>：发言与入群时间榜。',
                f'<span class="cmd">{p}加群大王</span> / <span class="cmd">{p}最亲群友</span> / <span class="cmd">{p}最老QQ</span> / <span class="cmd">{p}最新QQ</span>：互通组与 QQ 号榜；均支持 @多人 置顶。',
            ],
        },
        {
            "title": "资料、头像与娱乐",
            "items": [
                f'<span class="cmd">{p}查信息 [@某人]</span> / <span class="cmd">{p}查看头像 [@某人]</span> / <span class="cmd">{p}头像时间</span> / <span class="cmd">{p}历史头像 @某人</span>。',
                f'<span class="cmd">{p}猜群友</span>：随机裁剪头像一角猜人（引用图片 @某人、回复「提示」或「揭晓」）。',
            ],
        },
        {
            "title": "发言统计、关系网与词云",
            "items": [
                f'<span class="cmd">{p}发言统计 [N天/全部] [@某人]</span> / <span class="cmd">{p}群发言统计 [N天/全部]</span>。',
                f'<span class="cmd">{p}作息榜</span> / <span class="cmd">{p}熬夜榜</span> / <span class="cmd">{p}早起榜</span> / <span class="cmd">{p}养生榜</span>。',
                f'<span class="cmd">{p}关系图 [N天] [@1-3人]</span> / <span class="cmd">{p}群关系图 [N天] [人数3-50]</span>。',
                f'<span class="cmd">{p}词云 [N天/全部] [人数] [@某人|某词]</span> / <span class="cmd">{p}群词云</span>（默认关闭，需主人放置 fulltext.txt 授权）。',
                f'<span class="cmd">{p}词云排除词 [添加/删除 词...]</span> / <span class="cmd">{p}词云专有词 [添加/删除 词...]</span> / <span class="cmd">{p}查看人机</span>。',
            ],
        },
        {
            "title": "管理、黑名单与运维（Bot 管理员）",
            "items": [
                f'<span class="cmd">{p}更新群员信息</span> / <span class="cmd">{p}静默更新信息</span> / <span class="cmd">{p}删除记录1,2 @某人</span> / <span class="cmd">{p}添加备注 文案 @某人</span> / <span class="cmd">{p}删除备注 1 @某人</span>。',
                f'<span class="cmd">{p}kh拉黑群 [群号]</span> / <span class="cmd">{p}kh解除拉黑群 [群号]</span> / <span class="cmd">{p}kh黑名单群</span>（黑名单群仍静默记录，仅管理员可触发）。',
                f'<span class="cmd">{p}kh补录 [N天]</span> / <span class="cmd">{p}kh空洞 [N天]</span> / <span class="cmd">{p}kh强制补录 [N天]</span> / <span class="cmd">{p}添加人机</span> / <span class="cmd">{p}移除人机</span>。',
                f'<span class="cmd">{p}kh统计</span> / <span class="cmd">{p}kh闲置头像</span> / <span class="cmd">{p}kh清理闲置</span> / <span class="cmd">{p}kh备份</span> / <span class="cmd">{p}kh清理过期统计</span> / <span class="cmd">{p}kh清空正文 确认</span> / <span class="cmd">{p}kh导出发言 csv|json</span>。',
            ],
        },
    ]


class HelpVersionService:
    def __init__(self, cfg: KhConfig, renderer: KhRenderer) -> None:
        self.cfg = cfg
        self.renderer = renderer

    async def render_help(self) -> bytes:
        p = self.cfg.command_prefix
        data = {
            "pluginName": "astrbot_plugin_kh",
            "title": "KH 群友历史档案 · 指令帮助",
            "subtitle": f"当前触发前缀：{p} · 移植自 yhArcadia/kh-plugin (v2.2.9)",
            "sections": build_help_sections(p),
            "bodyScale": self.renderer.body_scale(min(115, self.cfg.render_scale)),
            "footer": f"astrbot_plugin_kh v{PLUGIN_VERSION} · 原作：渔火Arcadia",
        }
        return await self.renderer.screenshot("help.html", data)

    async def render_version(self) -> bytes:
        data = {
            "pluginName": "astrbot_plugin_kh",
            "releases": [
                {
                    "version": "1.2.5",
                    "date": "2027-01-01",
                    "highlights": [
                        "修复个人/群发言全景报告图表空白问题：对齐 window.__REPORT_DATA__ 字段结构（total、groupHours、radar/radarAvg、workdayHours/weekendHours、weekdayHours、days60、calendarMonths、wordCloud）。",
                        "修复个人雷达图群百分位计算、群平均虚线、60天像素指纹与365天热力年历跨周期回溯、双向奔赴判定、Top 5/Top 10/作息榜 Top 5 数量对齐、互动达人标签配色及活跃率/覆盖率百分比符号。",
                        "修复 bots/gaps/profile-avatar/rhythm/version 五处模板残留的 Jinja2 .length 条件误判，修复空洞检查已覆盖条配色与时间范围文案、关系网 @/回复 与总互动统计口径、头像时长卡片标题、最老/最新 QQ 榜进度条配色，并转义内联 JSON 与等待词云绘制完成。",
                    ],
                },
                {
                    "version": "1.1.0",
                    "date": "2026-12-27",
                    "highlights": [
                        "猜群友升级三层活跃候选池：优先近 N 天发言 Top N，冷启动自动调用群荣誉接口（龙王/群聊之火/炽焰/快乐之源/小春笋）并按近期活跃 + 群等级兜底。",
                        "新增 guess_window_days、guess_pool_size、guess_use_honor 配置项，开局提示候选池来源。",
                    ],
                },
                {
                    "version": "1.0.1",
                    "date": "2026-12-27",
                    "highlights": [
                        "修复内置字体 slices.json 与 KHEmoji unicode-range 解析缺陷，恢复与原版一致的排版与字距。",
                        "移除卢浮宫滤镜功能及对应静态资源，精简插件体积。",
                    ],
                },
                {
                    "version": "1.0.0",
                    "date": "2026-12-27",
                    "highlights": [
                        "完整移植 yhArcadia/kh-plugin v2.2.9 全部核心功能至 AstrBot 4.28.2（aiocqhttp / NapCat）。",
                        "触发前缀由 # 调整为 /，避免与同群 Yunzai 实例冲突。",
                        "新增群黑名单（静默记录、不主动推送、仅 Bot 管理员可触发），默认留空可按需配置。",
                        "存储收敛为单一 SQLite（WAL），移除 Redis 依赖；头像改用 SHA-256 去重与原子写入。",
                        "修复原版路径穿越、看板 XSS、probeWrite 降级、双次 GET 与删备注误清空等问题。",
                        "内置 AstrBot 原生 WebUI 管理页（pages/dashboard）。",
                    ],
                },
                {
                    "version": "版本信息",
                    "date": "",
                    "highlights": [
                        "源项目：https://github.com/yhArcadia/kh-plugin（AGPL-3.0-or-later）",
                        "原作者：渔火Arcadia",
                    ],
                },
            ],
            "bodyScale": self.renderer.body_scale(min(115, self.cfg.render_scale)),
            "footer": f"astrbot_plugin_kh v{PLUGIN_VERSION}",
        }
        return await self.renderer.screenshot("version.html", data)
