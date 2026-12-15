"""各招聘平台的搜索入口 URL 构造。

为什么需要这个（用户原话）
    「github不是有很多个agent搜索用的skill什么的吗 你去找一个看看 看看能不能弄下来
      不用申请的 然后自己去跑一下我刚刚给你那个长任务可不可以」
    「特别是主动搜索功能 你好好解决我是要你实现」

    原来的设计是：用户在 BOSS 上自己搜一次，把结果页 URL 粘进扩展，
    扩展再按后端算出的关键词逐个换词搜索。这个设计的技术理由（平台改版时
    坏的是选择器而不是整条链路）是对的，但**体验上等于"主动发现还要人先动手搜"**。

    这里补的是「起点 URL」：给扩展一个种子页面，它打开后立刻用
    `applySearch` 在搜索框里重新输关键词 —— 这样：
      · 用户不用先自己搜（体验问题解决）
      · 即使城市码变了，搜索框操作仍然有效（健壮性问题没退化）
      · 城市码只是"打开哪一页"的提示，错了最多打开到错城市的页，
        紧接着的搜索框操作会把词覆盖掉

    为什么城市码要硬编码
        这些码是平台的公开 URL 参数，不是签名。写错的表现是"打开了搜索结果，
        但城市不对"，很容易发现和修正；不写的表现是"必须用户先手动搜"，
    后者更糟。所以这里选择硬编码 + 可覆盖（settings 里能加）。

维护方式
    平台改版后这些 URL 可能失效。失效时的表现是扩展报「没找到搜索框」，
    在 `discoverAll` 的 note 里能看到。届时改这里的一张表即可。
"""

from __future__ import annotations

from urllib.parse import quote

# 城市 → 平台城市码。
# BOSS 用的是 9 位数字码（101280600 = 深圳）；猎聘/智联用拼音或数字。
# 只覆盖招聘活跃的城市 —— 认不出的城市返回 None，调用方跳过而不是猜。
BOSS_CITY: dict[str, str] = {
    "北京": "101010100",
    "上海": "101020100",
    "广州": "101280100",
    "深圳": "101280600",
    "杭州": "101210100",
    "成都": "101270100",
    "武汉": "101200100",
    "南京": "101190100",
    "西安": "101110100",
    "苏州": "101190400",
    "天津": "101030100",
    "重庆": "101040100",
    "长沙": "101250100",
    "郑州": "101180100",
    "合肥": "101220100",
    "厦门": "101230200",
    "福州": "101230100",
    "济南": "101120100",
    "青岛": "101120200",
    "大连": "101070200",
    "沈阳": "101070100",
    "哈尔滨": "101050100",
    "长春": "101060100",
    "昆明": "101290100",
    "南宁": "101300100",
    "贵阳": "101260100",
    "南昌": "101240100",
    "石家庄": "101090100",
    "太原": "101100100",
    "东莞": "101281600",
    "珠海": "101280700",
    "佛山": "101280800",
    "中山": "101281700",
    "惠州": "101280300",
    "宁波": "101210400",
    "温州": "101210700",
    "无锡": "101190200",
    "常州": "101191200",
    "南通": "101190500",
}

# 猎聘的城市域名前缀（城市拼音）。它的搜索 URL 是 /zhaopin/{city}/
LIEPIN_CITY: dict[str, str] = {
    "北京": "beijing", "上海": "shanghai", "广州": "guangzhou", "深圳": "shenzhen",
    "杭州": "hangzhou", "成都": "chengdu", "武汉": "wuhan", "南京": "nanjing",
    "西安": "xian", "苏州": "suzhou", "天津": "tianjin", "重庆": "chongqing",
    "长沙": "changsha", "郑州": "zhengzhou", "合肥": "hefei", "厦门": "xiamen",
    "福州": "fuzhou", "济南": "jinan", "青岛": "qingdao", "大连": "dalian",
    "沈阳": "shenyang", "东莞": "dongguan", "珠海": "zhuhai", "佛山": "foshan",
    "中山": "zhongshan", "惠州": "huizhou", "宁波": "ningbo", "无锡": "wuxi",
}

# 智联的城市域名前缀
ZHAOPIN_CITY: dict[str, str] = {
    "北京": "bj", "上海": "sh", "广州": "gz", "深圳": "sz", "杭州": "hz",
    "成都": "cd", "武汉": "wh", "南京": "nj", "西安": "xa", "苏州": "su",
    "天津": "tj", "重庆": "cq", "长沙": "cs", "郑州": "zz", "合肥": "hf",
    "厦门": "xm", "福州": "fz", "济南": "jn", "青岛": "qd", "大连": "dl",
    "沈阳": "sy", "东莞": "dg", "珠海": "zh", "佛山": "fs", "中山": "zs",
    "惠州": "hz2", "宁波": "nb", "无锡": "wx",
}


def boss_search_url(city: str, keyword: str = "") -> str | None:
    """BOSS 直聘的搜索页。

    结构：/web/geek/job?query=<词>&city=<9位码>
    query 为空时返回该城市的全部岗位列表页（作为种子页够用）。
    """
    code = BOSS_CITY.get(city)
    if not code:
        return None
    if keyword:
        return f"https://www.zhipin.com/web/geek/job?query={quote(keyword)}&city={code}"
    return f"https://www.zhipin.com/web/geek/job?city={code}"


def liepin_search_url(city: str, keyword: str = "") -> str | None:
    """猎聘搜索页：/zhaopin/{city}/?key=<词>"""
    slug = LIEPIN_CITY.get(city)
    if not slug:
        return None
    base = f"https://www.liepin.com/zhaopin/{slug}/"
    return f"{base}?key={quote(keyword)}" if keyword else base


def zhaopin_search_url(city: str, keyword: str = "") -> str | None:
    """智联搜索页：/{city}/?kw=<词>"""
    slug = ZHAOPIN_CITY.get(city)
    if not slug:
        return None
    base = f"https://www.zhaopin.com/{slug}/"
    return f"{base}?kw={quote(keyword)}" if keyword else base


# 平台 → 构造函数。新增平台在这里登记
BUILDERS = {
    "boss": ("BOSS直聘", boss_search_url),
    "liepin": ("猎聘", liepin_search_url),
    "zhaopin": ("智联招聘", zhaopin_search_url),
}


def seed_urls(cities: list[str], platforms: list[str] | None = None) -> list[dict]:
    """按城市 × 平台生成"起点页"清单。

    只返回能构造出 URL 的组合 —— 认不出的城市直接跳过，不猜。
    每个条目带 platform / city / url，前端据此展示"从哪开始找"。
    """
    out: list[dict] = []
    for pkey in (platforms or list(BUILDERS)):
        meta = BUILDERS.get(pkey)
        if not meta:
            continue
        label, build = meta
        for city in cities:
            url = build(city)
            if url:
                out.append({
                    "platform": pkey,
                    "label": label,
                    "city": city,
                    "url": url,
                })
    return out
