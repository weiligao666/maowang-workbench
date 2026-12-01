# -*- coding: utf-8 -*-
"""
voice_catalog.py

Verified Edge-TTS voice catalog and prosody presets for Long Video Workflow.
"""

VOICE_GROUPS = [
    {
        "group": "普通话 · 精选男声",
        "voices": [
            {"id": "zh-CN-YunxiNeural", "name": "云希 · 沉稳阳光叙事男声（推荐纪录片/故事）"},
            {"id": "zh-CN-YunjianNeural", "name": "云健 · 浑厚磁性/燃向解说男声（电影/预告/硬核）"},
            {"id": "zh-CN-YunyangNeural", "name": "云扬 · 权威专业播音男声（新闻/政论/汇报）"},
            {"id": "zh-CN-YunxiaNeural", "name": "云夏 · 清亮少年/活力男声（青春/动漫/轻快）"},
        ],
    },
    {
        "group": "普通话 · 精选女声",
        "voices": [
            {"id": "zh-CN-XiaoxiaoNeural", "name": "晓晓 · 知性温暖叙事女声（人文/情感/日常）"},
            {"id": "zh-CN-XiaoyiNeural", "name": "晓伊 · 灵动甜美/青年女声（Vlog/小说/科普）"},
        ],
    },
    {
        "group": "特色方言 · 东北 / 陕西 / 粤语 / 台湾",
        "voices": [
            {"id": "zh-CN-liaoning-XiaobeiNeural", "name": "晓北 · 东北方言特色女声（幽默/市井/接地气）"},
            {"id": "zh-CN-shaanxi-XiaoniNeural", "name": "晓妮 · 陕西方言特色女声（西北/乡土纪实）"},
            {"id": "zh-HK-WanLungNeural", "name": "云龙 · 粤语沉稳男声（港风/粤语片）"},
            {"id": "zh-HK-HiuMaanNeural", "name": "晓曼 · 粤语温柔女声（粤语叙事/文艺）"},
            {"id": "zh-HK-HiuGaaiNeural", "name": "晓佳 · 粤语清亮女声（粤语解说/资讯）"},
            {"id": "zh-TW-HsiaoChenNeural", "name": "晓臻 · 台湾温柔女声（治愈/文艺独白）"},
            {"id": "zh-TW-HsiaoYuNeural", "name": "晓雨 · 台湾知性女声（细腻解说）"},
        ],
    },
    {
        "group": "多语种电影质感（中英混读自然）",
        "voices": [
            {"id": "en-US-AndrewMultilingualNeural", "name": "Andrew · 美式磁性低沉男声（大片独白/科技）"},
            {"id": "en-US-BrianMultilingualNeural", "name": "Brian · 美式浑厚纪录片男声"},
            {"id": "en-US-AvaMultilingualNeural", "name": "Ava · 美式知性电影女声"},
            {"id": "en-US-EmmaMultilingualNeural", "name": "Emma · 美式清新自然女声"},
        ],
    },
]

ALL_VOICE_IDS = [v["id"] for g in VOICE_GROUPS for v in g["voices"]]

VOICE_RATE_OPTIONS = [
    {"id": "-15%", "name": "舒缓深沉 (-15%)"},
    {"id": "-8%", "name": "从容叙事 (-8%)"},
    {"id": "+0%", "name": "标准自然 (默认)"},
    {"id": "+10%", "name": "明快紧凑 (+10%)"},
    {"id": "+20%", "name": "高燃快节奏 (+20%)"},
]

VOICE_PITCH_OPTIONS = [
    {"id": "-6Hz", "name": "低沉沧桑 (-6Hz)"},
    {"id": "-3Hz", "name": "微沉厚重 (-3Hz)"},
    {"id": "+0Hz", "name": "原声自然 (默认)"},
    {"id": "+3Hz", "name": "清亮年轻 (+3Hz)"},
]
