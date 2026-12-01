"""Category rule definitions and keyword expansion derived from master sheet & spec."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass
class CategoryRule:
    """Per-category sourcing constraints, exemptions, search seeds, and audit reminders."""

    name: str
    group: str = "general"
    target_total: int = 200
    min_resolution: int = 720
    allow_static_image: bool = False
    allow_audio_only: bool = False
    allow_low_fi: bool = False
    allow_stutter: bool = False
    allow_freeze_tail: bool = False
    need_speech: bool = False
    need_cuts: bool = False
    max_per_author: int = 1
    slice_policy: str = "normal"  # normal | middle_segment | finished_demo | high_cuts | freeze_tail
    search_keywords: list[str] = field(default_factory=list)
    exclude_keywords: list[str] = field(default_factory=list)
    audit_tips: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _default_keywords_for_category(name: str) -> list[str]:
    """Generate sensible multi-angle Bilibili search keywords from category full path."""
    leaf = name.split("-")[-1].strip()
    overrides: dict[str, list[str]] = {
        "内容类型-游戏-游戏实况": ["游戏实况 全流程", "单机游戏 实况解说", "独立游戏 试玩实况"],
        "内容类型-游戏-过场cg及角色展示": ["游戏过场cg 原声", "角色展示 过场动画", "游戏剧情cg 1080p"],
        "形式类型-正片": ["微电影 正片", "纪录片 片段", "独立短片 实拍"],
        "形式类型-二创剪辑-高燃混剪": ["影视高燃混剪 踩点", "动漫高燃混剪", "动作电影混剪"],
        "形式类型-二创剪辑-盘点剪辑": ["电影盘点 开场解说", "高分佳作盘点 解说", "冷门神作盘点"],
        "形式类型-二创剪辑-解说": ["深度解析 电影解说", "科普解说 实拍", "历史事件解说"],
        "形式类型-二创剪辑-鬼畜或恶搞": ["经典鬼畜 调音", "搞笑恶搞配音 二创"],
        "形式类型-预告片": ["电影官方预告片 中字", "新片正式预告 1080p", "游戏宣传预告"],
        "形式类型-实操演示": ["手工制作 实操演示", "摄影布光 实拍演示", "机械拆解 实操"],
        "形式类型-幻灯片式": ["电子相册 幻灯片展示", "ppt展示 视频图文", "图文幻灯片 切换"],
        "形式类型-纯音频可视化": ["音频可视化 频谱", "音乐频谱 动态波形", "可视化音频 1080p"],
        "画面语言-景别-远景": ["航拍大远景 风景实拍", "电影远景空镜 实拍", "草原雪山远景 1080p"],
        "画面语言-构图-画中画": ["画中画构图 剪辑", "多画面画中画 实拍", "vlog画中画演示"],
        "色彩-主导色调-暖色调": ["暖色调 电影调色 实拍", "夕阳暖光 vlog 1080p", "胶片暖色调街头"],
        "色彩-主导色调-冷色调": ["冷色调 电影感实拍", "蓝调时刻 城市夜景", "雪景冷色调摄影"],
        "色彩-主导色调-中性色调": ["中性灰高级感 建筑摄影", "极简黑白灰 实拍"],
        "色彩-影调-高调": ["高调摄影 日系清新 实拍", "明亮高调人像摄影"],
        "色彩-影调-中调": ["自然日常 中调写实摄影", "纪录片纪实写实画面"],
        "色彩-影调-低调": ["室内暗调人像 摄影实拍", "夜晚暗调 电影短片 实拍", "黑背景 低调光影 实拍", "暗光氛围感 实拍短片 1080p"],
        "色彩-饱和度-高饱和": ["高饱和色彩 霓虹夜景", "浓烈色彩 电影画面"],
        "色彩-饱和度-中饱和": ["自然色彩 实拍风光 1080p", "还原色彩 街头记录"],
        "色彩-饱和度-低饱和": ["低饱和电影感 阴天街头", "莫兰迪低饱和调色"],
        "光线-光影变化-投影变化": ["阳光树影光影变化 实拍", "百叶窗影子移动 光影"],
        "影像质感与艺术处理-胶片介质-胶片颗粒": ["16mm胶片颗粒 实拍", "柯达胶片扫描 颗粒感"],
        "影像质感与艺术处理-胶片介质-高光晕染": ["黑柔滤镜 高光晕染", "电影胶片高光光晕 实拍"],
        "影像质感与艺术处理-胶片介质-漏光与烧片": ["胶片漏光 转场实拍", "复古胶片烧片效果"],
        "影像质感与艺术处理-胶片介质-胶片放映磨损": ["老电影胶片划痕 放映磨损", "复古胶片闪烁划痕"],
        "影像质感与艺术处理-复古媒介-旧手机或低保真摄录质感": ["老式诺基亚录像 千禧年画质", "千禧年低像素录像"],
        "影像质感与艺术处理-复古媒介-复古DV": ["索尼ccd复古dv 实拍", "老式家用dv录像 vlog"],
        "影像质感与艺术处理-复古媒介-CRT或老电视屏摄杂纹": ["crt老电视屏摄 扫描线", "老式显像管电视画面"],
        "影像质感与艺术处理-数字与信号故障艺术-RGB分离": ["rgb色散分离 故障画面", "故障风rgb偏移特辑"],
        "影像质感与艺术处理-数字与信号故障艺术-画面撕裂": ["视频画面撕裂 错位断裂", "信号故障图像撕裂"],
        "影像质感与艺术处理-数字与信号故障艺术-故障式像素破碎": ["马赛克像素破碎 glitch", "视频解码花屏像素块"],
        "影像质感与艺术处理-复印或印刷与扫描质感-RISO或孔版印刷": ["riso孔版印刷 动画短片", "版画噪点印刷质感"],
        "影像质感与艺术处理-复印或印刷与扫描质感-油墨表现": ["水墨油墨动画 实拍实验", "版画油墨晕染定格"],
        "运镜方式及其组合-镜头运动-升降镜头": ["航拍升降镜头 实拍", "摇臂垂直升降运镜"],
        "运镜方式及其组合-镜头运动-环绕镜头": ["360度环绕运镜 实拍", "稳定器刷锅环绕镜头"],
        "运镜方式及其组合-镜头运动-旋转镜头": ["360度盗梦空间旋转运镜", "镜头大旋转 实拍"],
        "运镜方式及其组合-镜头运动-子弹时间": ["子弹时间 慢动作环绕", "矩阵子弹时间 实拍"],
        "运镜方式及其组合-镜头运动-希区柯克变焦": ["希区柯克变焦 实拍", "推拉变焦 希区柯克运镜"],
        "运镜方式及其组合-镜头运动-穿梭镜头": ["fpv穿越机一镜到底 穿梭", "高速穿梭穿门运镜"],
        "时序或剪辑-时序处理-快放": ["鬼畜加速 实拍快放片段", "动作快进两倍速 实拍"],
        "时序或剪辑-时序处理-慢放": ["升格慢动作 120fps实拍", "高速摄影超慢放 水花"],
        "时序或剪辑-时序处理-倒放": ["创意倒放挑战 实拍", "日常物品倒放视频"],
        "时序或剪辑-时序处理-编解码卡顿": ["视频掉帧卡顿 故障效果", "低帧率抽帧卡顿效果"],
        "时序或剪辑-时序处理-画面定格": ["电影感画面定格 介绍", "运动瞬间定格特写"],
        "时序或剪辑-镜头切换节奏-高频快切": ["一秒五帧高频快切 剪辑", "超快节奏蒙太奇快切"],
        "时序或剪辑-镜头切换节奏-疏密交替": ["长镜头转快切 疏密节奏剪辑", "剪辑节奏疏密对比"],
        "时序或剪辑-镜头切换节奏-动作卡点": ["动作匹配卡点剪辑 踩点", "武打动作卡点混剪"],
        "时序或剪辑-视觉衔接转场-运镜转场": ["丝滑运镜转场 甩推拉摇", "旅行vlog运镜衔接转场"],
        "飘落形态": ["花瓣飘落慢镜头 实拍", "雪花落叶飘落 实拍"],
    }
    return overrides.get(name, [f"{leaf} 实拍", f"{leaf} 高清片段"])


def build_default_rules() -> dict[str, CategoryRule]:
    """Return rule definitions covering all 50 categories in standard sourcing taxonomy plus 飘落形态."""
    raw_specs: list[tuple[str, dict]] = [
        ("内容类型-游戏-游戏实况", {"group": "A类常规", "audit_tips": "必须出现真实游戏 UI 与操作过程，避免低清/纯录屏糊片"}),
        ("内容类型-游戏-过场cg及角色展示", {"group": "A类常规", "exclude_keywords": ["bgm魔改", "填词", "鬼畜"], "audit_tips": "必须用过场 CG 原版音频，禁止玩家二创乱改配乐"}),
        ("形式类型-正片", {"group": "A类常规", "audit_tips": "避免二次创作混剪与同模板重复切片"}),
        ("形式类型-二创剪辑-高燃混剪", {"group": "A类常规", "need_cuts": True, "slice_policy": "high_cuts", "audit_tips": "注意区分纯台词混剪，优先高燃动作/画面混剪"}),
        ("形式类型-二创剪辑-盘点剪辑", {"group": "A类常规", "need_speech": True, "audit_tips": "高频返修项！必须包含「主题引入开头 + 1~2个盘点例子 + 盘点人声解说」，不能切在说话半句"}),
        ("形式类型-二创剪辑-解说", {"group": "A类常规", "need_speech": True, "audit_tips": "务必去除开头静帧，结尾必须落在话音说完的停顿处"}),
        ("形式类型-二创剪辑-鬼畜或恶搞", {"group": "A类常规", "need_cuts": True, "audit_tips": "不要 AI 合成恶搞与烂大街重复素材"}),
        ("形式类型-预告片", {"group": "A类常规", "need_speech": True, "need_cuts": True, "audit_tips": "避免片段过短导致特征不明显，注意结尾对白不能截断"}),
        ("形式类型-实操演示", {"group": "A类常规", "slice_policy": "finished_demo", "audit_tips": "教学软件类仅截演示操作或最终成片呈现，不要大段剪映教程口播"}),
        ("形式类型-幻灯片式", {"group": "A类常规", "allow_static_image": True, "audit_tips": "允许静态图文/PPT 轮播切换，保持双声道且画质清晰"}),
        ("形式类型-纯音频可视化", {"group": "A类常规", "allow_audio_only": True, "audit_tips": "允许频谱/波形等纯音频可视化画面，重点核对双声道饱满度"}),
        ("画面语言-景别-远景", {"group": "A类常规", "audit_tips": "去掉开头静帧画面与结尾黑场，注意不要选同一景区重复切片"}),
        ("画面语言-构图-画中画", {"group": "A类常规", "exclude_keywords": ["手语"], "audit_tips": "注意不要挑手语小窗类画中画（返修已提示过多）"}),
        ("色彩-主导色调-暖色调", {"group": "A类常规"}),
        ("色彩-主导色调-冷色调", {"group": "A类常规", "audit_tips": "如有三段式上下/四周留边请一并裁掉"}),
        ("色彩-主导色调-中性色调", {"group": "A类常规"}),
        ("色彩-影调-高调", {"group": "A类常规"}),
        ("色彩-影调-中调", {"group": "A类常规"}),
        ("色彩-影调-低调", {"group": "A类常规", "exclude_keywords": ["审美提升", "每日审美", "作品欣赏", "图集", "壁纸", "怎么拍", "教程", "教学", "什么是影调", "高调中调低调", "为什么你的", "布光原理", "指南", "解析", "概念预告", "科幻概念", "midjourney", "runway", "sora", "可灵", "即梦", "配诗", "讲解"], "audit_tips": "画面以深色/暗部区域为主、亮部占比较少；低调不等于低饱和，也不等于欠曝（主体与高光需清晰可辨，且切片内不能混入白天高亮镜头或讲解PPT）"}),
        ("色彩-饱和度-高饱和", {"group": "A类常规"}),
        ("色彩-饱和度-中饱和", {"group": "A类常规"}),
        ("色彩-饱和度-低饱和", {"group": "A类常规"}),
        ("光线-光影变化-投影变化", {"group": "A类常规", "audit_tips": "确保有清晰随时间移动的影子/光影变化，避免同一天窗多次重复"}),
        ("影像质感与艺术处理-胶片介质-胶片颗粒", {"group": "A类常规", "exclude_keywords": ["绿幕", "纯素材"], "audit_tips": "纯空镜叠加素材包会被打回，要实拍胶片内容画面"}),
        ("影像质感与艺术处理-胶片介质-高光晕染", {"group": "A类常规"}),
        ("影像质感与艺术处理-胶片介质-漏光与烧片", {"group": "A类常规", "exclude_keywords": ["绿幕", "转场素材包"]}),
        ("影像质感与艺术处理-胶片介质-胶片放映磨损", {"group": "A类常规"}),
        ("影像质感与艺术处理-复古媒介-旧手机或低保真摄录质感", {"group": "A类常规", "allow_low_fi": True, "audit_tips": "复古低保真特例类目：放宽锐度阈值，但人物动作仍应可辨"}),
        ("影像质感与艺术处理-复古媒介-复古DV", {"group": "A类常规", "allow_low_fi": True, "audit_tips": "复古 DV 特例类目：适当放宽清晰度下限"}),
        ("影像质感与艺术处理-复古媒介-CRT或老电视屏摄杂纹", {"group": "A类常规", "allow_low_fi": True, "audit_tips": "需清晰看到扫描线/摩尔纹屏摄特征"}),
        ("影像质感与艺术处理-数字与信号故障艺术-RGB分离", {"group": "A类常规", "audit_tips": "确保红绿蓝通道错位分离效果足够明显"}),
        ("影像质感与艺术处理-数字与信号故障艺术-画面撕裂", {"group": "A类常规", "audit_tips": "要同一完整画面沿横/竖向接缝断裂错位拉伸，多画面拼接不算"}),
        ("影像质感与艺术处理-数字与信号故障艺术-故障式像素破碎", {"group": "A类常规"}),
        ("影像质感与艺术处理-复印或印刷与扫描质感-RISO或孔版印刷", {"group": "A类常规"}),
        ("影像质感与艺术处理-复印或印刷与扫描质感-油墨表现", {"group": "A类常规"}),
        ("运镜方式及其组合-镜头运动-升降镜头", {"group": "D类运镜时序", "audit_tips": "需真实垂直升降运动，不能只有推近；避免高楼/天空大面积同质化"}),
        ("运镜方式及其组合-镜头运动-环绕镜头", {"group": "D类运镜时序", "audit_tips": "确保连续环绕主体的视角变化"}),
        ("运镜方式及其组合-镜头运动-旋转镜头", {"group": "D类运镜时序", "exclude_keywords": ["全景相机"]}),
        ("运镜方式及其组合-镜头运动-子弹时间", {"group": "D类运镜时序", "audit_tips": "需同时满足空间环绕 + 主体近乎冻结/极端慢速，普通环绕不算"}),
        ("运镜方式及其组合-镜头运动-希区柯克变焦", {"group": "D类运镜时序", "audit_tips": "背景明显拉伸缩放的同时，主体大小需基本保持不变"}),
        ("运镜方式及其组合-镜头运动-穿梭镜头", {"group": "D类运镜时序"}),
        ("时序或剪辑-时序处理-快放", {"group": "D类运镜时序", "exclude_keywords": ["延时摄影", "延时", "timelapse", "车轨", "星空延时"], "audit_tips": "严禁混入延时摄影（timelapse）！必须是常规视频加速快放"}),
        ("时序或剪辑-时序处理-慢放", {"group": "D类运镜时序", "audit_tips": "切掉开头静帧画面，升格流畅不能纯丢帧卡顿"}),
        ("时序或剪辑-时序处理-倒放", {"group": "D类运镜时序", "audit_tips": "仅作为转场一闪而过的不算，倒放主体动作需充分呈现"}),
        ("时序或剪辑-时序处理-编解码卡顿", {"group": "D类运镜时序", "allow_stutter": True, "audit_tips": "画面中必须能看出明显的掉帧/流畅度卡顿区间"}),
        ("时序或剪辑-时序处理-画面定格", {"group": "D类运镜时序", "allow_freeze_tail": True, "slice_policy": "freeze_tail", "exclude_keywords": ["剧终", "未完待续"], "audit_tips": "不要找烂大街“剧终/未完待续”模板！定格瞬间需与前后动态反差明确"}),
        ("时序或剪辑-镜头切换节奏-高频快切", {"group": "D类运镜时序", "need_cuts": True, "slice_policy": "high_cuts"}),
        ("时序或剪辑-镜头切换节奏-疏密交替", {"group": "D类运镜时序", "need_cuts": True, "slice_policy": "high_cuts", "audit_tips": "高频返修项！切片内必须体现明显快慢切换节奏对比（先长后快切或疏密对照）"}),
        ("时序或剪辑-镜头切换节奏-动作卡点", {"group": "D类运镜时序", "need_cuts": True, "slice_policy": "high_cuts", "audit_tips": "无镜头切换直接淘汰！需靠动作踩在鼓点上切换镜头"}),
        ("时序或剪辑-视觉衔接转场-运镜转场", {"group": "D类运镜时序", "need_cuts": True, "audit_tips": "必须由甩/推/拉/摇运镜运动本身带动位移或动态模糊切换；纯遮挡或匹配切不算"}),
        ("飘落形态", {"group": "example", "exclude_keywords": ["特效素材", "绿幕", "ae模板", "倒放"], "audit_tips": "不要后期加的假粒子和绿幕纯素材，要实拍花瓣/落叶/雪花飘落"}),
    ]

    rules: dict[str, CategoryRule] = {}
    for cat_name, kw in raw_specs:
        rules[cat_name] = CategoryRule(
            name=cat_name,
            search_keywords=_default_keywords_for_category(cat_name),
            **kw,
        )
    return rules


DEFAULT_RULES = build_default_rules()


def get_rule(category_name: str) -> CategoryRule:
    """Lookup rule by exact name or synthesize a safe default."""
    if category_name in DEFAULT_RULES:
        return DEFAULT_RULES[category_name]
    return CategoryRule(name=category_name, search_keywords=_default_keywords_for_category(category_name))
