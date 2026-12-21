"""插件配置及 WebUI 中文标签。"""

from typing import Literal
from pydantic import field_validator

from maibot_sdk import Field, PluginConfigBase
from zoneinfo import available_timezones


from .core.wallet import OPENING_BALANCE


DEFAULT_WAKE_HOUR = 7
DEFAULT_SLEEP_HOUR = 23


def setting(label: str, **kwargs):
    """使用 SDK 的字段元数据指定中文显示名称。"""
    extra = kwargs.pop("json_schema_extra", {})
    if label == "生活时区（必填）" or label == "生活时区":
        extra["choices"] = sorted(available_timezones())
    if "（整点）" in label:
        extra["choices"] = list(range(24))
    return Field(json_schema_extra={"label": label, "hint": kwargs.get("description", ""), **extra}, **kwargs)


class PluginSection(PluginConfigBase):
    __ui_label__ = "插件信息"
    config_version: str = setting("配置版本", default="0.13.11", description="配置结构变更时更新。当前安装的插件版本见页面顶部。", json_schema_extra={"disabled": True})


class LifeConfig(PluginConfigBase):
    """先设置角色与作息，再按需要调整模型和更新频率。"""

    occupation: str = setting("身份与职业（选填）", default="", description="按自己的设定填写，例如初二学生、凝聚态物理博士生、自由译者。留空时首次从麦麦人设读取，固定课程和班次可在「日程与作息」调整。")
    work_rest_mode: Literal["根据职业安排", "周六、周日双休", "指定休息日"] = setting(
        "工作休息日偏好", default="根据职业安排", description="只调整自动生成的固定工作班次，保留课程和手动修改过的安排。")
    work_rest_days: list[Literal["周一", "周二", "周三", "周四", "周五", "周六", "周日"]] = setting(
        "指定休息日", default_factory=lambda: ["周六", "周日"], description="选择「指定休息日」时生效，可选 1 至 6 天。")

    @field_validator("work_rest_days")
    @classmethod
    def validate_rest_days(cls, days):
        if not 1 <= len(set(days)) <= 6:
            raise ValueError("请选择 1 至 6 个休息日")
        return list(dict.fromkeys(days))

    def rest_days(self):
        if self.work_rest_mode == "根据职业安排":
            return set()
        if self.work_rest_mode == "周六、周日双休":
            return {5, 6}
        return {"一二三四五六日".index(day[1]) for day in self.work_rest_days}


    __ui_label__ = "角色生活"
    enabled: bool = setting("启用生活与情感引擎", default=True, description="控制生活推进和对话工具")
    currency_name: str = setting("货币名称", default="虚拟元", min_length=1, pattern=r"\S", description="显示在金额后的名称，例如麦币、星星。")
    opening_balance: int = setting("起始存款", default=OPENING_BALANCE, ge=0, description="每单位参照人民币 1 元的购买力。第一笔收支前可调整，开始记账后按实际收支计算余额。")
    monthly_allowance: int = setting("每月生活费", default=0, ge=0, description="首次开启发当月生活费，以后每月交租日先到账再缴费。填 0 关闭。")
    monthly_rent: int = setting("每月房租", default=1600, ge=0, description="每月默认交 1600，免租填 0。")
    monthly_utilities: int = setting("每月生活杂费", default=180, ge=0, description="水电、燃气和网络每月合计默认 180，与房租同日结算。费用已含在房租里可填 0。")
    rent_day: int = setting("交租日", default=1, ge=1, le=31, description="每月几号交租。遇到短月份，在当月最后一天交。")
    autonomous: bool = setting("自主安排活动", default=True, description="空闲时由角色选择活动")
    timezone: str = setting("生活时区（必填）", default="Asia/Shanghai", description="已填中国标准时间，可直接使用；其他地区例如 Asia/Tokyo。")
    model_task: str = setting("默认生活模型（必填）", default="utils", description="从 MaiBot 已配置的模型任务中选择，默认 utils；任务选项在插件加载时更新。")
    schedule_enabled: bool = setting("遵循日常作息", default=True, description="关闭后切换为全天候模式，已有约定继续执行。")
    sleep_defer_enabled: bool = setting("聊天时推迟入睡", default=True, description="到睡点还在私聊，或麦麦正在群里接话，就聊完再睡。")
    sleep_defer_minutes: int = setting("聊天活跃时间（分钟）", default=10, ge=1, le=120, description="刚到睡点时，最近这段时间的聊天会让麦麦多醒一会儿。")
    sleep_defer_decay_minutes: int = setting("推迟入睡衰减时间（分钟）", default=120, ge=1, le=720, description="过了睡点，等下一句话的时间逐渐缩短，最后只等 1 分钟。")
    sleep_defer_notify: bool = setting("睡前主动道别", default=True, description="推迟入睡后，按主动交流的作息问候、关系和额度设置，向最近聊天的人道一次晚安。")
    nap_quiet: bool = setting("午睡期间保持安静", default=True, description="日间睡眠时保持安静，醒来后接上当前话题。日间按入睡与起床时间之外判断；关闭后可在日间睡眠时回复，唤醒沿用现有设置。")
    sleep_skip_group_planner: bool = setting("睡眠时普通群聊跳过 Planner", default=False, description="睡眠静默期间跳过普通群消息和宿主聊天历史。关键词唤醒后正常接话。")
    sleep_skip_private_planner: bool = setting("睡眠时普通私聊跳过 Planner", default=False, description="收到普通私聊时先检查唤醒条件。仍在睡眠静默时，本条消息跳过模型判断，也不进入 MaiBot 聊天历史。")
    wake_enabled: bool = setting("允许聊天唤醒", default=True, description="聊天唤醒总开关。普通私聊按下方概率唤醒；亲密人物可通过关键词或当前陪伴请求唤醒，群聊和私聊共用人物关系。")
    private_wake_probability: int = setting("私聊消息唤醒概率（%）", default=0, ge=0, le=100, description="开启聊天唤醒后，睡眠静默期间每轮普通私聊按此概率醒来。0 为关闭，100 为每轮都会醒来；午睡和夜间共用，醒来后沿用清醒时长。")
    wake_keywords: list[str] = setting("唤醒关键词（选填）", default_factory=lambda: ["心情不好", "难过", "很低落", "睡不着", "想找人聊聊", "陪陪我"], description="每项填写一个词。聊天中出现这些词时唤醒角色；可增删默认词，清空词表可关闭匹配。")
    wake_minutes: int = setting("唤醒后保持清醒（分钟）", default=60, ge=1, le=1440, description="同一个人在群聊或私聊继续聊天都会延长清醒时间；道晚安时先完成本轮回复再续睡，清醒时间到期后也会继续剩余睡眠。")
    sleep_hour: int = setting("习惯入睡时间（整点）", default=DEFAULT_SLEEP_HOUR, ge=0, le=23, description="夜间睡眠窗口开始时间")
    wake_hour: int = setting("习惯起床时间（整点）", default=DEFAULT_WAKE_HOUR, ge=0, le=23, description="夜间睡眠窗口结束时间")
    tick_seconds: int = setting("状态更新间隔（秒）", default=60, ge=10, description="每次推进生活的间隔")
    planning_interval_minutes: int = setting("自主规划间隔（分钟）", default=30, ge=5, description="生活情况保持一致时的规划间隔；活动结束、日程与目标变化会触发新规划。")
    background: str = setting("生活背景（选填）", default="", description="留空沿用 MaiBot 人格；可补充居住环境、日常身份和生活偏好。", json_schema_extra={"x-widget": "textarea", "rows": 2, "placeholder": "例如：住在城市近郊，白天工作，晚上喜欢读书。"})
    interests: list[str] = setting("兴趣爱好（选填）", default_factory=lambda: ["阅读", "散步"], description="已有阅读、散步作为参考，可修改或删除；每项填写一个兴趣。")


class ProactiveConfig(PluginConfigBase):
    """启用后向个人资料和额外列表中的聊天流发送消息，提醒和跟进共用时段与额度。"""

    __ui_label__ = "主动交流"
    enabled: bool = setting("启用主动交流", default=False, description="根据重要经历请求 MaiBot 主动开口")
    mode: Literal["自然交流", "主动表达"] = setting("主动交流模式", default="自然交流", description="生活经历先结合最近聊天和已发送内容判断是否值得分享。自然交流再交给 Planner 决定是否开口；主动表达由 Replyer 围绕选定话题生成并发送。", json_schema_extra={"choices": ["自然交流", "主动表达"]})
    group_enabled: bool = setting("允许群聊主动交流", default=True, description="关闭后只向已选的私聊主动发送。群里的定时分享、问候、提醒和抓包接话一并关闭。")
    natural_greetings: bool = setting("作息问候", default=False, description="随角色起床和睡前安排问候，使用所选主动交流模式。共用发送额度和间隔，群聊在近期互动后道晚安。")
    session_ids: list[str] = setting("额外接收聊天流（选填）", default_factory=list, description="个人资料中选择的聊天流自动用于主动交流和纪念日提醒。这里填写额外的群聊或其他聊天流；可发送 /maiweave 获取 ID。")
    share_threshold: int = setting("经历分享最低分", default=5, ge=1, le=10, description="普通、熟悉关系及群聊按此分数筛选经历；亲近私聊也会考虑3分及以上、有具体细节的日常小事。模型每轮选一件或等待。生日祝福、约定提醒按各自时间触发。", json_schema_extra={"choices": list(range(1, 11))})
    daily_limit: int = setting("每日主动发送上限", default=4, ge=0, description="每个聊天流每天可发的分享与提醒次数，分段计一次。共同安排的提醒、确认、到点办事及约好的日程回信单独计。设为 0 暂停主动发送和到点办事。")
    cooldown_minutes: int = setting("主动交流间隔（分钟）", default=60, ge=1, description="两次实际发送的最短间隔")
    retry_minutes: int = setting("未发送后重新判断间隔（分钟）", default=60, ge=1, description="选择稍后交流或生成、发送失败后，同一话题等待多久再判断；到达话题截止时间后结束尝试。")
    start_hour: int = setting("允许开始时间（整点）", default=DEFAULT_WAKE_HOUR, ge=0, le=23, description="经历分享与提醒的时间窗口起点；早晚安跟随作息。")
    end_hour: int = setting("允许结束时间（整点）", default=DEFAULT_SLEEP_HOUR, ge=0, le=23, description="经历分享与提醒的时间窗口终点；早晚安跟随作息。")


class MemoryConfig(PluginConfigBase):
    """按需连接原生记忆；开启后需要有效的 MaiBot 地址和登录凭据。"""

    __ui_label__ = "原生记忆"
    relationship_days: int = setting("自动关系复核间隔（天）", default=7, ge=0, le=365, description="复核已关联画像的自动档案。0 关闭定期复核，手动设定的关系始终保持。")
    enabled: bool = setting("启用原生记忆连接", default=False, description="读取和同步 MaiBot A_Memorix")
    base_url: str = setting("MaiBot 网页地址（启用记忆后必填）", default="http://127.0.0.1:8001", description="已填本机默认地址；WebUI 在其他机器或端口时修改。")
    session_cookie: str = setting("网页登录凭据（远程 MaiBot 选填）", default="", description="自动读取 MaiBot 的 host/webui.json 登录；1.3 版本沿用旧凭据路径。远程 1.4 填登录密码，并在网页地址中指定目标 Bot 的代理路径。", json_schema_extra={"x-widget": "password", "input_type": "password", "placeholder": "1.4 填登录密码；1.3 填 maibot_session 值"})


class WorldConfig(PluginConfigBase):
    """天气填写城市即可使用；资讯订阅和联网搜索按需开启。"""

    __ui_label__ = "天气与外部世界"
    weather_enabled: bool = setting("启用实时天气", default=True, description="按所选来源更新生活城市的天气")
    search_enabled: bool = setting("启用 MaiBot 联网搜索", default=False, description="控制地点搜索、联网检索和网页读取；服务在 MaiBot「模型管理 → 功能分配 → 联网搜索」选择。")
    weather_provider: Literal["Open-Meteo", "心知天气"] = setting("天气来源", default="Open-Meteo", description="Open-Meteo 直接使用；心知天气需填写 API 密钥。")
    weather_api_key: str = setting("心知天气 API 密钥（选择心知时必填）", default="", description="在心知天气控制台申请免费版，填写 API 密钥中的私钥。", json_schema_extra={"x-widget": "password", "input_type": "password"})
    city: str = setting("天气城市（使用天气时必填）", default="大庆", description="角色生活所在城市，天气和地点搜索共用此项。", json_schema_extra={"placeholder": "例如：大庆"})
    country_code: str = setting("国家或地区代码（选填）", default="CN", description="有同名城市时可以补充：中国填 CN，日本填 JP；选填。", json_schema_extra={"placeholder": "例如：CN"})
    places_enabled: bool = setting("按城市自动搜索生活地点", default=False, description="自主规划按活动需求搜索当地场所，如餐厅、咖啡馆或商场；已有合适地点可直接复用；新搜索需要开启 MaiBot 联网搜索总开关。")
    explore_enabled: bool = setting("自主获取见闻", default=False, description="在日程中安排上网了解，结合兴趣、订阅资讯与未完念头选择话题。")
    explore_topics: list[str] = setting("关注主题（选填）", default_factory=list, description="例如本地展览、烹饪、天文；留空时参考角色兴趣与生活接续。")
    explore_daily_limit: int = setting("每日自主检索活动上限", default=3, ge=1, le=20, description="每次活动搜索一个主题，最多阅读两篇网页；手动检索单独执行。")
    explore_interval_minutes: int = setting("自主检索最短间隔（分钟）", default=180, ge=10, description="按检索活动开始时间计算，模型在可用日程中选择时机。")
    news_enabled: bool = setting("启用订阅资讯", default=False, description="读取已配置的 RSS 或 Atom 信息源")
    feed_urls: list[str] = setting("资讯订阅地址（启用资讯后必填）", default_factory=list, description="每项填写一个真实 RSS 或 Atom 地址，例如 https://站点域名/feed.xml；未启用可留空。")
    weather_minutes: int = setting("天气更新间隔（分钟）", default=60, ge=15, description="实时天气刷新频率")
    news_minutes: int = setting("资讯更新间隔（分钟）", default=120, ge=15, description="资讯刷新频率")


class RhythmConfig(PluginConfigBase):
    """控制日程预排范围和习惯学习；所有数值已有默认值。"""

    __ui_label__ = "重复日程与习惯"
    habits_enabled: bool = setting("启用习惯学习", default=True, description="从完成的活动中学习时间和地点偏好")
    follow_habits: bool = setting("自主活动参考习惯", default=True, description="在习惯时间优先选择已形成的活动")
    learning_days: int = setting("习惯观察窗口（天）", default=21, ge=3, le=90, description="分析最近多少天的活动")
    habit_min_days: int = setting("形成习惯所需天数", default=3, ge=2, description="同类活动至少在多少个不同日期出现")
    horizon_days: int = setting("重复日程预排天数", default=7, ge=1, le=30, description="提前生成未来几天的重复安排")


class DreamConfig(PluginConfigBase):
    """睡够设定时长后，角色会记下一段梦境，并带着醒后的心情开始新一天。"""

    __ui_label__ = "睡眠与梦境"
    enabled: bool = setting("启用梦境", default=True, description="足够长的睡眠结束后生成一次梦境")
    mood_effect: bool = setting("梦境影响醒后心情", default=True, description="允许梦境带来小幅情绪变化")
    minimum_hours: float = setting("产生梦境的最低睡眠时长（小时）", default=3, ge=0.5, le=12, description="睡满这个时长后生成梦境")


class ContinuityConfig(PluginConfigBase):
    """选择活动如何影响后续生活；提醒和跟进仍遵循主动交流开关。"""

    __ui_label__ = "生活连贯性"
    outcomes_enabled: bool = setting("生成具体活动结果", default=True, description="上班时生成手头的事，独自模拟活动结束后整理细节、感受和后续打算。")
    semantic_learning: bool = setting("归并同类活动与学习偏好", default=True, description="使用 MaiBot 模型归并不同说法，依据已发生体验更新偏好")
    goal_planning: bool = setting("分解与推进长期目标", default=True, description="将目标拆成可执行阶段，并依据活动结果推进")
    adaptive_schedule: bool = setting("动态调整自主日程", default=True, description="天气、精力与临时事件改变时调整可变动安排")
    reminder_minutes: int = setting("共同安排提前提醒（分钟）", default=30, ge=1, le=120, description="在允许交流的时段提醒，提醒与普通分享分别计数。每日上限设为 0 时暂停。")
    followup_hours: int = setting("未完成事项跟进间隔（小时）", default=24, ge=1, description="关系中的未解决事项进入一次性跟进队列")


LIFE_IMAGE_STYLE = '细腻柔和的日系二维生活插画，纤细随形线条与柔和渐变上色。人物采用清透的动漫眼睛、小巧鼻口和淡粉腮红，头发以成组发束与自然高光表现。衣物、食物与木材保留手绘笔触和柔和体积感。主体细节清楚，背景随景深柔化，远近边缘有清晰与柔和的区别。光线随时段变化：白天自然光、夜间温暖灯光；明暗柔和而有层次，阴影保留颜色，亮部保留细节。奶油白、暖棕与自然绿协调搭配，物件保留本身的色彩浓度。人物是否入镜、外貌与构图沿用本次场景和角色设定。'


class DiaryConfig(PluginConfigBase):
    """模型会安排写日记的时间，写好的日记可在「日记与梦境」中查看，也可发布到 QQ 空间。"""

    __ui_label__ = "生活日记"
    publish_mode: Literal["关闭", "手动发布", "日记完成后自动发布"] = setting("日记发空间", default="关闭", description="通过已连接的 SnowLuma 或 NapCat 发布生活随笔和可选配图。自动模式在写日记日程结束后发布当天日记，每天一篇。")
    image_service_enabled: bool = setting("启用图片生成服务", default=False, description="开启后可生成空间随笔配图和聊天图片；关闭后仍可查看、发送已有图片。")
    chat_images_enabled: bool = setting("聊天中展示生活图片", default=False, description="允许追问时发图，以及主动分享时由模型选择配图；同一经历复用已保存图片。关闭后聊天不提供发图工具。")
    image_enabled: bool = setting("空间随笔自动配图", default=False, description="开启图片生成服务后，为新写好的空间随笔生成一张配图；关闭此项可在详情中手动生成。聊天配图由「聊天中展示生活图片」控制。")
    image_base_url: str = setting("生图接口地址（生图必填）", default="https://api.openai.com/v1", description="魔搭填 https://api-inference.modelscope.cn/v1，火山方舟直连填 https://ark.cn-beijing.volces.com/api/v3，通义或中转服务填提供方给出的兼容地址。")
    image_api_key: str = setting("生图 API Key（ComfyUI 按需填写）", default="", description="填写图片生成服务提供的密钥。", json_schema_extra={"x-widget": "password", "input_type": "password"})
    image_retry_count: int = setting("图片生成重试次数", default=3, ge=0, description="首次请求失败后最多重试的次数，默认 3 次，即最多请求 4 次；0 表示关闭自动重试。每次重试间隔 3 秒，沿用本次提示词和参考图。")
    image_size: Literal["1024x768", "2304x1728", "1728x2304", "2048x2048", "服务默认", "自定义"] = setting("出图尺寸", default="1024x768", description="选择横图、竖图、方图或服务默认尺寸。")
    image_custom_size: str = setting("自定义宽高", default="2048x2048", description="选择「自定义」时使用，格式为宽x高。", pattern=r"^[1-9][0-9]{0,4}x[1-9][0-9]{0,4}$")

    @property
    def requested_image_size(self):
        if self.image_size == "自定义":
            return self.image_custom_size
        return "" if self.image_size == "服务默认" else self.image_size
    image_model: str = setting("生图模型（ComfyUI 使用工作流内的模型）", default="gpt-image-1", description="填写服务实际支持的图片生成模型名称。保存后可点击配置页顶部「测试生图配置」验证。")
    image_character_enabled: bool = setting("启用麦麦角色卡", default=False, description="空间和聊天共用一张角色卡，由提示词模型结合场景决定麦麦是否入镜。")
    image_reference_protocol: Literal["OpenAI 图片编辑", "通义千问兼容接口", "OpenAI Chat 生图", "Gemini 原生", "DashScope 多模态", "Unsloth 原生", "ComfyUI 原生工作流", "ModelScope 魔搭（异步任务）"] = setting("图片接口格式", default="OpenAI 图片编辑", description="豆包方舟、通义兼容服务选「参考图随生成请求发送」，自拍和物件近景都走 /images/generations。服务要求用 /images/edits 上传参考图时，选「OpenAI 图片编辑」。Gemini、DashScope、Unsloth 和 ComfyUI 填服务根地址。ComfyUI 请在「角色与图片」上传 API 工作流。魔搭用异步任务，填写 ModelScope Token 和模型 ID。")
    image_character_reference_enabled: bool = setting("使用角色参考图", default=False, description="麦麦入镜时优先参考图片中的外貌，文字角色卡补充细节。请在「角色与图片」页面上传图片，并选择服务支持的参考图接口。")
    image_character_reference_url: str = setting("参考图片地址（选填）", default="", description="也可填写 PNG、JPEG 或 WebP 的 HTTP(S) 直链。已上传的参考图优先使用；空间和聊天共用，已有图片继续复用。", max_length=2000)
    image_character_appearance: str = setting("外貌设定（选填）", default="", description="填写发型、发色、眼睛和体型等稳定特征，例如：黑色齐肩发、棕色眼睛。可结合参考图使用。", max_length=800)
    image_character_clothing: str = setting("常用穿着（选填）", default="", description="填写常穿的服饰和偏好，例如：米白色针织衫。实际穿着会结合活动场景调整。已有图片继续复用，修改后用于新图。", max_length=400)
    image_style: str = setting("空间随笔与测试风格（选填）", default=LIFE_IMAGE_STYLE, description="用于空间随笔配图和「测试生图配置」，默认采用细腻柔和的二维日常插画；人物有自然随拍感，物件与风景沿用本次场景。", max_length=800)
    image_negative_prompt: str = setting("负面提示词（选填）", default='欧美漫画风，迪士尼式三维动画质感，粗黑轮廓线，夸张下颌，深刻面部阴影，夸张露齿笑，写实皮肤与毛孔，塑料质感，素描排线，粗糙纸纹，密集噪点，厚涂油画，整幅泛黄滤镜，商业海报构图，畸形或多余肢体，文字水印。', description="空间、聊天与生图测试共用，填写希望避免的画风和画面问题；留空关闭。会与画面描述一起提交给图片生成服务。", max_length=800)
    chat_image_style: str = setting("聊天图片风格（选填）", default=LIFE_IMAGE_STYLE, description="用于聊天追问发图和主动分享配图，默认采用细腻柔和的二维日常插画；人物有自然随拍感，同一经历已有图片继续复用，新风格用于后续生成。", max_length=800)
    publish_visibility: Literal["所有人", "好友", "仅自己"] = setting("空间可见范围", default="好友", description="生成文案后可在日记详情预览、编辑和发布。")
    enabled: bool = setting("自动写日记", default=True, description="由生活规划模型安排写日记的时间，进入活动窗口后回顾当天生活")


class BooksConfig(PluginConfigBase):
    __ui_label__ = "书架与阅读"
    autonomous_minutes: int = setting("每天自主阅读上限（分钟）", default=90, ge=-1, le=480, description="当天阅读达到这个时长后，自主安排会选择其他活动；0 表示关闭自主阅读，-1 表示每日无上限。")
    session_minutes: int = setting("单次自主阅读上限（分钟）", default=40, ge=10, le=120, description="每次自主安排阅读的最长时间，实际时长结合内容、精力和空闲时间选择。")
    break_minutes: int = setting("自主阅读间隔（分钟）", default=60, ge=0, le=1440, description="上次阅读结束后，隔多久可以再次自主安排阅读；0 表示不设间隔。")
    max_books: int = setting("最多书籍数", default=100, ge=1, le=1000, description="包含已归档书籍；删除书籍可释放名额。")
    storage_mb: int = setting("书架文件总容量（MB）", default=500, ge=1, le=10240, description="计算原始文件、解析后的正文和上传中的文件。")
    max_file_mb: int = setting("单本文件容量（MB）", default=20, ge=1, le=100, description="同时作为 EPUB 解压内容上限，正文解析后还会检查书架总容量。")
    reading_chars: int = setting("每次阅读正文上限（字）", default=4000, ge=500, le=12000, description="每次读取当前位置的一段正文，下次从保存的位置继续。")
    context_chars: int = setting("对话书架信息上限（字符）", default=4000, ge=1000, le=16000, description="限制书目和近期笔记带入对话的总长度；详细笔记可按书查询。")


class ContextConfig(PluginConfigBase):
    """按聊天场景选择生活信息，详细记录通过工具读取。"""

    __ui_label__ = "聊天上下文"
    @field_validator("group_mode", "private_mode", mode="before")
    @classmethod
    def migrate_mode(cls, value):
        """将已有文字档位对应到滑块的三个位置。"""
        return {"精简": 1, "均衡": 2, "丰富": 3}.get(value, value)

    group_mode: int = setting("群聊信息量", default=1, ge=1, le=3, description="1 精简：当前状态与相关话题；2 均衡：补充近期生活；3 丰富：带入更多细节。实际长度受字符上限约束。", json_schema_extra={"ui_type": "slider", "step": 1})
    private_mode: int = setting("私聊信息量", default=2, ge=1, le=3, description="1 精简：当前状态与相关话题；2 均衡：补充近期生活；3 丰富：带入更多细节。实际长度受字符上限约束。", json_schema_extra={"ui_type": "slider", "step": 1})
    group_chars: int = setting("群聊注入上限（字符）", default=2400, ge=1200, le=20000, description="每次群聊的 Planner 判断或回复，最多自动带入多少字符的 MaiWeave 规则与生活信息（含标点、字段名）。分享判断的输入也使用此上限。只控制本插件自动注入与分享判断；MaiBot 人设、聊天历史和工具查询结果另计。字符数与 Token 数不同。调低更省上下文，调高能带入更多细节；已有记录照常保存，需要时可通过工具查询。")
    private_chars: int = setting("私聊注入上限（字符）", default=4800, ge=1200, le=20000, description="每次私聊的 Planner 判断或回复，最多自动带入多少字符的 MaiWeave 规则与生活信息（含标点、字段名）。分享判断的输入也使用此上限。只控制本插件自动注入与分享判断；MaiBot 人设、聊天历史和工具查询结果另计。字符数与 Token 数不同。调低更省上下文，调高能带入更多细节；已有记录照常保存，需要时可通过工具查询。")
    schedule: bool = setting("带入日程", default=True, description="带入后续安排和日程变动；当前活动与睡眠状态始终保留。")
    people: bool = setting("带入人物与纪念日", default=True, description="带入当前聊天人物的近况、关系、生活备注和近期纪念日。")
    reading: bool = setting("带入阅读笔记", default=True, description="点名书籍时优先带入对应笔记，更多内容可通过书架工具查询。")
    continuity: bool = setting("带入生活接续", default=True, description="带入未完话题、活动进度和目标，生活功能继续按各自开关运行。")
    experiences: bool = setting("带入近期经历", default=True, description="按模式补充最近的生活经历，精简模式在聊到经历时带入。")
    sharing: bool = setting("带入主动分享接话", default=True, description="带入本聊天流实际发送的分享和回应，供模型接续话题。")
    environment: bool = setting("带入天气与地点", default=True, description="按话题和模式补充已开启的天气、资讯和城市地点。")
    dreams: bool = setting("带入梦境与习惯", default=True, description="带入已开启的梦境与习惯信息，精简模式在相关话题中使用。")


class RetentionConfig(PluginConfigBase):
    """每天整理已结束的记录，保留正在使用的生活关联。"""

    __ui_label__ = "数据保留"
    enabled: bool = setting("每日自动清理", default=True, description="每天清理一次；经历与记忆页面可预览数量和立即清理。")
    image_days: int = setting("生活图片保留天数", default=90, ge=1, description="空间随笔、聊天图片、角色试画、配置测试和已有日记图片共用。清理试画时一并移除提示词，随笔正文和发布记录继续保留。")
    image_count: int = setting("生活图片数量上限", default=500, ge=1, description="所有生活图片和试画合计，超出后从最旧的图片开始清理。")
    image_max_mb: int = setting("生活图片容量上限（MiB）", default=1024, ge=1, description="生活图片和试画原图的总容量。每次生成后检查上限，每日清理同时处理过期图片和遗留文件。")
    log_days: int = setting("运行记录保留天数", default=7, ge=0, description="适用于运行日志、交流回执、情绪和跟进记录、钱包明细及中断的书籍上传。填 0 关闭期限限制。")
    log_count: int = setting("每类运行记录上限", default=1000, ge=0, description="每类分别计数；0 表示按天数管理，两项均为 0 时长期保留。")
    usage_days: int = setting("模型调用明细保留天数", default=30, ge=0, description="Token 统计按保留的明细汇总；0 表示按数量管理。")
    usage_count: int = setting("模型调用明细条数上限", default=10000, ge=0, description="保留最近的调用明细；0 表示按天数管理，两项均为 0 时长期保留。")
    plan_days: int = setting("已结束日程保留天数", default=90, ge=0, description="保留习惯观察期和仍有任务关联的日程；0 表示按数量管理。")
    plan_count: int = setting("已结束日程条数上限", default=2000, ge=0, description="优先清理最早结束的日程；0 表示按天数管理。")
    experience_days: int = setting("普通经历保留天数", default=180, ge=0, description="7分及以上、长期保留和仍用于生活接续的经历继续保存；0 表示按数量管理。")
    experience_count: int = setting("普通经历条数上限", default=3000, ge=0, description="优先清理最早发生的普通经历；0 表示按天数管理。")
    world_days: int = setting("网络资料保留天数", default=30, ge=1, description="资讯、检索、网页与地点搜索缓存的保留时间；活动感想与来源随经历继续保存。")
    world_count: int = setting("每类网络资料条数上限", default=300, ge=20, description="资讯、检索、网页与地点搜索分别计数，优先清理最早获取的资料。")
    history_count: int = setting("每条记录保留历史条数", default=10, ge=0, description="日程修改、经历修订、关系变化、目标分解和偏好依据各保留最近几条。填 0 保留全部。")


MODEL_FEATURES = {
    "身份与日程": "activity",
    "自主活动": "activity",
    "聊天安排": "activity",
    "日记安排": "diary_schedule",
    "习惯归类": "habits",
    "活动结果": "outcomes",
    "班内情景": "outcomes",
    "目标分解": "goals",
    "书籍阅读": "reading",
    "生活日记": "diary",
    "梦境": "dreams",
    "资料核对": "review",
    "城市地点": "places",
    "空间文案": "qzone",
    "配图提示词": "image_prompt",
}


class ModelConfig(PluginConfigBase):
    __ui_label__ = "功能模型"
    activity: str = setting("自主活动", default="跟随默认", description="选择活动和安排日程；选择跟随默认时使用默认生活模型。")
    diary_schedule: str = setting("日记安排", default="跟随默认", description="选择写日记的时间；选择跟随默认时使用默认生活模型。")
    habits: str = setting("习惯归类", default="跟随默认", description="归类已完成活动并整理习惯；选择跟随默认时使用默认生活模型。")
    outcomes: str = setting("活动结果", default="跟随默认", description="整理活动结果与角色感想；选择跟随默认时使用默认生活模型。")
    goals: str = setting("目标分解", default="跟随默认", description="将长期目标拆成具体步骤；选择跟随默认时使用默认生活模型。")
    reading: str = setting("书籍阅读", default="跟随默认", description="理解正文并生成阅读感想；选择跟随默认时使用默认生活模型。")
    diary: str = setting("生活日记", default="跟随默认", description="根据当天经历写日记；选择跟随默认时使用默认生活模型。")
    dreams: str = setting("梦境", default="跟随默认", description="结合睡眠和经历生成梦境；选择跟随默认时使用默认生活模型。")
    review: str = setting("资料核对", default="跟随默认", description="理解个人资料与人物关系变更；选择跟随默认时使用默认生活模型。")
    places: str = setting("城市地点", default="跟随默认", description="从搜索资料中整理生活地点；选择跟随默认时使用默认生活模型。")
    image_prompt: str = setting("图片生成提示词模型", default="跟随默认", description="根据生活经历或空间文案编写配图提示词，用于聊天配图和空间配图缺少提示词时的补充；开启角色卡后也会判断麦麦是否入镜。选择跟随默认时使用默认生活模型。")
    qzone: str = setting("空间文案", default="跟随默认", description="根据日记生成空间随笔；选择跟随默认时使用默认生活模型。")


class MaiWeaveConfig(PluginConfigBase):
    models: ModelConfig = Field(default_factory=ModelConfig)
    plugin: PluginSection = Field(default_factory=PluginSection)
    life: LifeConfig = Field(default_factory=LifeConfig)
    proactive: ProactiveConfig = Field(default_factory=ProactiveConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    world: WorldConfig = Field(default_factory=WorldConfig)
    rhythm: RhythmConfig = Field(default_factory=RhythmConfig)
    dreams: DreamConfig = Field(default_factory=DreamConfig)
    diary: DiaryConfig = Field(default_factory=DiaryConfig)
    continuity: ContinuityConfig = Field(default_factory=ContinuityConfig)
    books: BooksConfig = Field(default_factory=BooksConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
