"""运行配置。

一处刻意的偏离：按编码纪律「配置缺失应启动即失败」，但这里 LLM_API_KEY 允许为空
启动。理由是解析链路（PDF 坐标还原、OCR、归一化检索键）不依赖 LLM，可以独立测试；
若因缺 key 连服务都起不来，会把能验证的部分一起堵死。代价是调用 LLM 处必须显式
检查 key，因此提供 ensure_llm_ready()，缺失时抛出明确的配置错误而非 401。

供应商为 OpenCode Go（订阅制网关），注意两点与直连 DeepSeek 不同的地方：
  1) 必须带自定义 User-Agent 与 x-opencode-session（见 llm/deepseek.py）
  2) 端点 https://opencode.ai/zen/go/v1 可用，而文档里的
     inference/go/openai/v1 实测返回 429 Endpoint is unavailable
"""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 本地 conda 环境的 Postgres，端口 5433 以避开系统上可能存在的 5432
    database_url: str = "postgresql://postgres@127.0.0.1:5433/ragjob"

    # OpenCode Go 网关
    llm_api_key: str = ""
    llm_base_url: str = "https://opencode.ai/zen/go/v1"
    llm_model: str = "deepseek-v4.1-flash"
    # 网关要求客户端自报身份，禁止使用通用 SDK 名（实测必需，否则可能被限流）
    llm_user_agent: str = "job-agent/0.1.0"

    # 关闭思考模式。不是性能优化，是正确性要求：
    #   思考模式下 temperature 参数不生效，而我们依赖 temperature=0 保证同一输入
    #   同一输出（agent 快照重放的前提）。实测开启思考时 200 个 completion token
    #   全部消耗在 reasoning 上、content 为空，抽取会拿到空字符串。
    llm_disable_thinking: bool = True

    # 语义匹配层：本地向量只负责召回，判定交给模型。
    # 关掉后整条链路退回纯规则匹配（不报错，只是少召回一些换了个说法的技能）
    enable_semantic: bool = True

    # bounded ReAct 执行层（2026-12-15 加，默认关闭）
    #
    #   用户的质疑：「你为什么不肯做plan react呢 可以是改进版啊
    #                如果出口有限 要不然长任务你怎么跑请问呢」
    #
    #   改进版已经实现在 chat/runtime.py：预算（步数/调用/耗时/重规划次数）
    #   是硬闸，正常路径仍是"一次规划 + 确定性执行"，只在失败/未达标/意外时
    #   才调模型重规划。22 条测试覆盖了所有出口。
    #
    #   为什么默认关闭：
    #     · 现有 executor 的每条分支都有实测依据（Moka 302、重检索写回、
    #       依赖重排…），换执行器等于把这些约束重新验一遍
    #     · 两个执行器的差异只在"何时重规划"，而重规划本身要调模型 ——
    #       先在真实任务里观察它会不会乱改计划，再决定是否默认开
    #   打开方式：.env 里设 ENABLE_BOUNDED_REACT=true
    enable_bounded_react: bool = False

    # 单次调用超时。上下文 1M 的模型在长简历上单次可能跑几十秒，给足余量
    llm_timeout_s: float = 120.0

    upload_dir: Path = PROJECT_ROOT / "data" / "uploads"

    # 决策已定：单份简历成本上限 0.5 元。用于超限告警，不用于掐断调用
    cost_limit_per_resume: float = 0.5

    # ---- 上下文预算（KV-Cache 前缀工程的配套参数）----
    # PlanAgent 的 user 段字符上限。超了从最老的整轮历史开始丢，不截半个句子。
    # 12000 字符 ≈ 3000 token（中文 1 字≈1 token 粗估），加上 system 1166 仍远低于
    # 模型窗口，但足够装下 3 条召回 + 12 轮对话 + 完整画像
    plan_context_budget_chars: int = 12000
    # 送进 PlanAgent / ComposeAgent 的历史轮数上限（一轮 = 一问一答 2 条）
    history_window_turns: int = 12
    # 会话开场召回的情节条数。召回块在会话内不变，所以调大不会伤缓存，
    # 只会占前缀长度（每条约 200 token）
    recall_top_k: int = 5

    # ---- 网页搜索（2026-12-14）----
    # 为什么单独一组配置：搜索和抓取是两件事。
    #   搜索 = 调 API 拿标题/摘要/URL，Provider 那边已经把反爬做完了
    #   抓取 = 拿到 URL 后取正文，这一步才需要处理 WAF / JS 渲染 / 翻页
    # 之前 discover 只有抓取没有搜索，所以只能抓手工录入的几个来源。
    #
    # provider 可选：tavily / serper / bocha / none
    #   tavily —— 专为 LLM 应用设计，返回已清洗内容
    #   serper —— Google 结果代理，覆盖最全
    #   bocha  —— 中文语境更好，国内站点覆盖优于 Google
    # 为空或 none 时搜索能力静默关闭，发现流程退回"只抓已录入来源"。
    search_provider: str = "none"
    search_api_key: str = ""
    search_timeout_s: float = 15.0
    # 每轮搜索最多发几条查询。搜索按次计费，设上限避免刷爆配额
    search_max_queries: int = 4

    # ---- DiscoverAgent：主动官网抓取（2026-11-08）----
    # 对目标网站保持礼貌：单域请求间隔、诚实 UA、每轮总预算硬出口
    discover_user_agent: str = "JobPilot/0.1 (local personal job search; contact: local user)"
    discover_timeout_s: float = 15.0
    discover_rate_limit_s: float = 2.0     # 同一域名的最小请求间隔
    discover_max_fetches: int = 50         # 每轮总抓取上限（含列表页与摘要页）
    discover_max_listings: int = 40        # 每轮入库条目上限
    discover_max_pages_per_source: int = 3

    # ---- Eval Harness：独立裁判模型（为空时回退到上面的主模型，存在同源自评偏差）----
    judge_api_key: str = ""
    judge_base_url: str = ""
    judge_model: str = ""

    # ---- 异步任务层（P1.3）：Postgres 队列 + 后台 worker ----
    tasks_enabled: bool = True            # False 时 lifespan 不启动 worker（纯 API 模式）
    tasks_poll_interval_s: float = 1.0    # worker 空闲轮询间隔
    tasks_stale_after_s: float = 900.0    # running 超过 15 分钟视为上个进程的遗留，重排 pending
    tasks_scheduled_discover_h: float = 0.0  # 定时主动发现间隔（小时），0 = 关闭


settings = Settings()
settings.upload_dir.mkdir(parents=True, exist_ok=True)
