"""TTS 音色目录（音色跟随当前启用的 TTS 服务商）

需求（2026-08-29）：后台 TTS 用哪家（豆包/edge/...），客户中心角色页的音色
选择区就展示哪家的音色目录；角色不再绑死单一音色，而是带 voice_map
（provider_kind → 音色ID），按当前启用的 provider 解析。

豆包 2.0 音色清单来源：火山官方文档《"豆包语音合成模型2.0" 音色列表》
https://www.volcengine.com/docs/6561/1257544（音色 ID 全部 *_uranus_bigtts 结尾）
官方没有"列出全部音色"的 API，所以走内置清单（同 LLM 预设做法），
后续豆包出新高色只需在此追加。

角色音色解析优先级（resolve_device_voice，三路共用）：
  device.tts_voice（客户在角色页自选的目录音色）
  > 角色在当前 provider 下的映射音色（voice_map）
  > provider 默认音色（extra_config.voice，返回 None 交给 tts.py 取）
"""
import logging
from typing import Dict, List

from app.services.role_prompts import ROLE_PROMPTS

_log = logging.getLogger("tts.voices")


def _v(vid: str, name: str, gender: str, tags: List[str], lang: str = "zh", rec: bool = False,
        scene: str = "直播带货", desc: str = "") -> dict:
    """目录条目构造器
    scene  - 主分类（用于参考站左侧分类侧栏）：直播带货 / 社交陪伴
    rec    - 是否带货推荐精选
    desc   - 详情面板描述
    """
    return {"id": vid, "name": name, "gender": gender, "tags": tags,
            "lang": lang, "rec": rec, "scene": scene, "desc": desc}


# ============================================================
# 豆包语音合成 2.0 音色目录（seed-tts-2.0）
# ============================================================
DOUBAO_TTS_VOICES: List[dict] = [
    # ---- 带货推荐（精选，客户中心默认展示）----
    _v("zh_female_xiaohe_uranus_bigtts", "小何 2.0", "女", ["通用", "粤语/多方言"], rec=True),
    _v("zh_female_vv_uranus_bigtts", "Vivi 2.0", "女", ["通用", "粤语/多方言", "中日英印尼"], rec=True),
    _v("zh_male_m191_uranus_bigtts", "云舟 2.0", "男", ["通用", "粤语/多方言"], rec=True),
    _v("zh_male_taocheng_uranus_bigtts", "小天 2.0", "男", ["通用", "粤语/多方言"], rec=True),
    _v("zh_female_cancan_uranus_bigtts", "知性灿灿 2.0", "女", ["通用", "角色扮演"], rec=True),
    _v("zh_female_linjianvhai_uranus_bigtts", "邻家女孩 2.0", "女", ["通用"], rec=True),
    _v("zh_male_yangguangqingnian_uranus_bigtts", "阳光青年 2.0", "男", ["通用"], rec=True),
    _v("zh_female_shuangkuaisisi_uranus_bigtts", "爽快思思 2.0", "女", ["通用", "语音闲聊"], rec=True),
    _v("zh_female_tianmeixiaoyuan_uranus_bigtts", "甜美小源 2.0", "女", ["通用"], rec=True),
    _v("zh_female_kailangjiejie_uranus_bigtts", "开朗姐姐 2.0", "女", ["通用"], rec=True),
    _v("zh_male_aojiaobazong_uranus_bigtts", "傲娇霸总 2.0", "男", ["通用", "角色扮演"], rec=True),
    _v("zh_female_gaolengyujie_uranus_bigtts", "高冷御姐 2.0", "女", ["通用"], rec=True),
    _v("zh_female_yingyujiaoxue_uranus_bigtts", "Tina老师 2.0", "女", ["教育", "中英"], rec=True),
    _v("zh_female_kefunvsheng_uranus_bigtts", "暖阳女声 2.0", "女", ["客服"], rec=True),
    _v("en_female_dacey_uranus_bigtts", "Dacey", "女", ["美式英语"], "en", rec=True),
    _v("en_male_tim_uranus_bigtts", "Tim", "男", ["美式英语"], "en", rec=True),

    # ---- 通用场景（全量）----
    _v("zh_male_liufei_uranus_bigtts", "刘飞 2.0", "男", ["通用"]),
    _v("zh_female_sophie_uranus_bigtts", "魅力苏菲 2.0", "女", ["通用"]),
    _v("zh_female_qingxinnvsheng_uranus_bigtts", "清新女声 2.0", "女", ["通用", "角色扮演"]),
    _v("zh_female_sajiaoxuemei_uranus_bigtts", "撒娇学妹 2.0", "女", ["通用"]),
    _v("zh_female_tianmeitaozi_uranus_bigtts", "甜美桃子 2.0", "女", ["通用"]),
    _v("zh_female_peiqi_uranus_bigtts", "佩奇猪 2.0", "女", ["通用", "抖音同款"]),
    _v("zh_male_shaonianzixin_uranus_bigtts", "少年梓辛 2.0", "男", ["通用", "AI助手"]),
    _v("zh_male_sunwukong_uranus_bigtts", "猴哥 2.0", "男", ["通用", "角色扮演"]),
    _v("zh_female_wenroumama_uranus_bigtts", "温柔妈妈 2.0", "女", ["通用"]),
    _v("zh_male_jieshuoxiaoming_uranus_bigtts", "解说小明 2.0", "男", ["通用"]),
    _v("zh_female_tvbnv_uranus_bigtts", "TVB女声 2.0", "女", ["通用", "港味"]),
    _v("zh_male_yizhipiannan_uranus_bigtts", "译制片男 2.0", "男", ["通用"]),
    _v("zh_female_qiaopinv_uranus_bigtts", "俏皮女声 2.0", "女", ["通用"]),
    _v("zh_female_zhishuaiyingzi_uranus_bigtts", "直率英子 2.0", "女", ["通用", "抖音同款"]),
    _v("zh_male_linjiananhai_uranus_bigtts", "邻家男孩 2.0", "男", ["通用"]),
    _v("zh_male_silang_uranus_bigtts", "四郎 2.0", "男", ["通用", "抖音同款"]),
    _v("zh_male_ruyaqingnian_uranus_bigtts", "儒雅青年 2.0", "男", ["通用", "番茄小说同款"]),
    _v("zh_male_qingcang_uranus_bigtts", "擎苍 2.0", "男", ["角色扮演", "番茄小说同款"]),
    _v("zh_male_xionger_uranus_bigtts", "熊二 2.0", "男", ["角色扮演", "抖音同款"]),
    _v("zh_female_yingtaowanzi_uranus_bigtts", "樱桃丸子 2.0", "女", ["角色扮演", "抖音同款"]),
    _v("zh_male_wennuanahu_uranus_bigtts", "温暖阿虎 2.0", "男", ["通用", "中英"]),
    _v("zh_male_naiqimengwa_uranus_bigtts", "奶气萌娃 2.0", "男", ["通用", "萌娃"]),
    _v("zh_female_popo_uranus_bigtts", "婆婆 2.0", "女", ["通用", "抖音同款"]),
    _v("zh_male_lanyinmianbao_uranus_bigtts", "懒音绵宝 2.0", "男", ["通用"]),
    _v("zh_male_fanjuanqingnian_uranus_bigtts", "反卷青年 2.0", "男", ["通用"]),
    _v("zh_female_wenroushunv_uranus_bigtts", "温柔淑女 2.0", "女", ["角色扮演", "番茄小说同款"]),
    _v("zh_female_gufengshaoyu_uranus_bigtts", "古风少御 2.0", "女", ["角色扮演"]),
    _v("zh_male_huolixiaoge_uranus_bigtts", "活力小哥 2.0", "男", ["通用"]),
    _v("zh_male_baqiqingshu_uranus_bigtts", "霸气青叔 2.0", "男", ["有声阅读", "番茄小说同款"]),
    _v("zh_male_xuanyijieshuo_uranus_bigtts", "悬疑解说 2.0", "男", ["视频配音", "抖音同款"]),
    _v("zh_female_mengyatou_uranus_bigtts", "萌丫头 2.0", "女", ["通用"]),
    _v("zh_female_tiexinnvsheng_uranus_bigtts", "贴心女声 2.0", "女", ["通用"]),
    _v("zh_female_jitangmei_uranus_bigtts", "鸡汤妹妹 2.0", "女", ["通用", "抖音同款"]),
    _v("zh_male_cixingjieshuonan_uranus_bigtts", "磁性解说男声 2.0", "男", ["通用", "抖音同款"]),
    _v("zh_male_liangsangmengzai_uranus_bigtts", "亮嗓萌仔 2.0", "男", ["通用"]),
    _v("zh_male_gaolengchenwen_uranus_bigtts", "高冷沉稳 2.0", "男", ["通用", "猫箱同款"]),
    _v("zh_male_shenyeboke_uranus_bigtts", "深夜播客 2.0", "男", ["通用"]),
    _v("zh_male_lubanqihao_uranus_bigtts", "鲁班七号 2.0", "男", ["角色扮演", "抖音同款"]),
    _v("zh_female_linxiao_uranus_bigtts", "林潇 2.0", "女", ["角色扮演", "抖音同款"]),
    _v("zh_female_lingling_uranus_bigtts", "玲玲姐姐 2.0", "女", ["角色扮演", "抖音同款"]),
    _v("zh_female_chunribu_uranus_bigtts", "春日部姐姐 2.0", "女", ["角色扮演", "抖音同款"]),
    _v("zh_male_tangseng_uranus_bigtts", "唐僧 2.0", "男", ["角色扮演", "抖音同款"]),
    _v("zh_male_zhuangzhou_uranus_bigtts", "庄周 2.0", "男", ["角色扮演", "抖音同款"]),
    _v("zh_male_kailangdidi_uranus_bigtts", "开朗弟弟 2.0", "男", ["通用", "抖音同款"]),
    _v("zh_male_zhubajie_uranus_bigtts", "猪八戒 2.0", "男", ["角色扮演", "豆包同款"]),
    _v("zh_female_nvleishen_uranus_bigtts", "女雷神 2.0", "女", ["角色扮演", "剪映同款"]),
    _v("zh_female_qinqienv_uranus_bigtts", "亲切女声 2.0", "女", ["通用", "豆包同款"]),
    _v("zh_male_kuailexiaodong_uranus_bigtts", "快乐小东 2.0", "男", ["通用", "豆包同款"]),
    _v("zh_male_kailangxuezhang_uranus_bigtts", "开朗学长 2.0", "男", ["通用", "豆包同款"]),
    _v("zh_male_youyoujunzi_uranus_bigtts", "悠悠君子 2.0", "男", ["通用", "豆包同款"]),
    _v("zh_female_wenjingmaomao_uranus_bigtts", "文静毛毛 2.0", "女", ["通用", "豆包同款"]),
    _v("zh_female_zhixingnv_uranus_bigtts", "知性女声 2.0", "女", ["通用"]),
    _v("zh_male_qingshuangnanda_uranus_bigtts", "清爽男大 2.0", "男", ["通用", "豆包同款"]),
    _v("zh_male_yuanboxiaoshu_uranus_bigtts", "渊博小叔 2.0", "男", ["通用"]),
    _v("zh_female_qingchezizi_uranus_bigtts", "清澈梓梓 2.0", "女", ["通用"]),
    _v("zh_female_tianmeiyueyue_uranus_bigtts", "甜美悦悦 2.0", "女", ["通用"]),
    _v("zh_female_xinlingjitang_uranus_bigtts", "心灵鸡汤 2.0", "女", ["通用"]),
    _v("zh_male_wenrouxiaoge_uranus_bigtts", "温柔小哥 2.0", "男", ["通用"]),
    _v("zh_female_roumeinvyou_uranus_bigtts", "柔美女友 2.0", "女", ["通用"]),
    _v("zh_male_dongfanghaoran_uranus_bigtts", "东方浩然 2.0", "男", ["通用"]),

    # ---- 多语种（英文）----
    _v("en_female_stokie_uranus_bigtts", "Stokie", "女", ["美式英语"], "en"),

    # ---- 有声阅读 / 视频配音 ----
    _v("zh_female_xiaoxue_uranus_bigtts", "儿童绘本 2.0", "女", ["有声阅读"]),
    _v("zh_male_dayi_uranus_bigtts", "大壹 2.0", "男", ["视频配音"]),
    _v("zh_female_mizai_uranus_bigtts", "黑猫侦探社咪仔 2.0", "女", ["视频配音"]),
    _v("zh_female_jitangnv_uranus_bigtts", "鸡汤女 2.0", "女", ["视频配音"]),
    _v("zh_female_meilinvyou_uranus_bigtts", "魅力女友 2.0", "女", ["视频配音"]),
    _v("zh_female_liuchangnv_uranus_bigtts", "流畅女声 2.0", "女", ["视频配音"]),
    _v("zh_male_ruyayichen_uranus_bigtts", "儒雅逸辰 2.0", "男", ["视频配音"]),
]

# ============================================================
# edge-tts 音色目录（免费兜底）
# ============================================================
# ============================================================
# 千问（DashScope Qwen3-TTS-Flash）音色目录
# ============================================================
# 实测依据：2026-09-21 逐个真调 37 个候选音色，24 个合法、
# 13 个返回 HTTP 400 InvalidParameter（Jane/Herry/Nina/Alex/Aria/Alexia/
# Benjamin/Charles/Emily/Ivan/Kevin/William/Zoe）。以本清单为准，
# 勿直接照抄官方文档（文档清单与实际可用不一致）。
QWEN_TTS_VOICES: List[dict] = [
    # ---- 带货推荐（精选）----
    _v("Cherry", "千问 Cherry", "女", ["通用", "亲和"], rec=True,
       desc="千问默认推荐女声，声线自然亲和，适合直播带货口播"),
    _v("Serena", "千问 Serena", "女", ["通用", "温柔"], rec=True,
       desc="温柔女声，节奏稳，适合产品讲解"),
    _v("Ethan", "千问 Ethan", "男", ["通用", "阳光"], rec=True,
       desc="阳光男声，适合年轻向带货"),
    _v("Chelsie", "千问 Chelsie", "女", ["通用", "知性"], rec=True,
       desc="知性女声，适合知识/专业品类"),
    _v("Nofish", "千问 Nofish", "男", ["通用", "生活"], rec=True,
       desc="自然生活化男声，适合闲聊式带货"),
    _v("Jennifer", "千问 Jennifer", "女", ["教育", "中英"], rec=True,
       desc="欧美风女声，适合英语教学与双语场景"),

    # ---- 通用（全量）----
    _v("Dylan", "千问 Dylan", "男", ["通用"]),
    _v("Jada", "千问 Jada", "女", ["通用"]),
    _v("Sunny", "千问 Sunny", "女", ["通用", "活泼"]),
    _v("Ryan", "千问 Ryan", "男", ["通用"]),
    _v("Katerina", "千问 Katerina", "女", ["通用", "成熟"]),
    _v("Elias", "千问 Elias", "男", ["通用"]),
    _v("Dolce", "千问 Dolce", "女", ["通用", "甜美"]),
    _v("Vivian", "千问 Vivian", "女", ["通用"]),
    _v("Kiki", "千问 Kiki", "女", ["通用", "活泼"], scene="社交陪伴"),
    _v("Momo", "千问 Momo", "女", ["通用", "萌"], scene="社交陪伴"),
    _v("Bella", "千问 Bella", "女", ["通用"]),
    _v("Aiden", "千问 Aiden", "男", ["通用"]),
    _v("Eric", "千问 Eric", "男", ["通用"]),
    _v("Li", "千问 Li", "男", ["通用", "中文"]),
    _v("Marcus", "千问 Marcus", "男", ["通用", "沉稳"]),
    _v("Roy", "千问 Roy", "男", ["通用"]),
    _v("Peter", "千问 Peter", "男", ["通用", "知性"]),
    _v("Rocky", "千问 Rocky", "男", ["通用", "有力"]),
]

EDGE_TTS_VOICES: List[dict] = [
    _v("zh-CN-XiaoxiaoNeural", "晓晓", "女", ["普通话"]),
    _v("zh-CN-XiaoyiNeural", "晓伊", "女", ["普通话", "甜美"], scene="社交陪伴"),
    _v("zh-CN-YunjianNeural", "云健", "男", ["普通话", "阳光"]),
    _v("zh-CN-YunxiNeural", "云希", "男", ["普通话", "年轻"]),
    _v("zh-CN-XiaohanNeural", "晓涵", "女", ["普通话", "知性"]),
    _v("zh-CN-XiaomoNeural", "晓墨", "女", ["普通话", "成熟"]),
    _v("zh-CN-XiaoxuanNeural", "晓萱", "女", ["普通话", "活泼"], scene="社交陪伴"),
    _v("zh-HK-HiuMaanNeural", "曉曼", "女", ["粤语"]),
    _v("zh-HK-WanLungNeural", "雲龍", "男", ["粤语"]),
    _v("zh-HK-HiuGaaiNeural", "曉佳", "女", ["粤语"]),
    _v("en-US-AriaNeural", "Aria", "女", ["美式英语"], "en"),
    _v("en-US-GuyNeural", "Guy", "男", ["美式英语"], "en"),
    _v("en-US-JennyNeural", "Jenny", "女", ["美式英语"], "en"),
]

# provider_kind → 目录
CATALOGS: Dict[str, List[dict]] = {
    "doubao_tts": DOUBAO_TTS_VOICES,
    "qwen_tts": QWEN_TTS_VOICES,
    "edge_tts": EDGE_TTS_VOICES,
    # siliconflow / openai_tts / aliyun_tts：音色格式特殊（model:voice / 发音人代号），
    # 暂不提供目录，客户端音色区会提示"当前服务商暂不支持在线选音色，将使用服务商默认音色"
}

PROVIDER_LABELS: Dict[str, str] = {
    "doubao_tts": "豆包语音合成 2.0",
    "qwen_tts": "千问语音合成 Qwen3-TTS-Flash",
    "edge_tts": "Edge 免费音色",
    "openai_tts": "OpenAI 兼容 TTS",
    "aliyun_tts": "阿里云 TTS",
}

# 2026-08-30：音色分层（admin 音色管理 + 客户中心音色区都按 tier 分类）
# 免费模型 = edge-tts；收费模型 = 豆包 / OpenAI / 阿里云 等付费 TTS
FREE_KINDS = {"edge_tts"}


def voice_tier(provider_kind: str | None) -> str:
    """音色所属层级：free（免费模型） / paid（收费模型）。"""
    return "free" if (provider_kind or "") in FREE_KINDS else "paid"


def get_voice_catalog(provider_kind: str | None, tier: str | None = None) -> List[dict]:
    """当前 provider 的音色目录；未知/不支持的 kind 返回 []。
    tier="free" / "paid" 时按层级过滤（一般用于客户中心跨 provider 展示）。
    """
    base = CATALOGS.get(provider_kind or "", [])
    if tier is None:
        return base
    target = "free" if tier == "free" else "paid"
    return [v for v in base if voice_tier(provider_kind) == target]


def catalog_voice_ids(provider_kind: str | None) -> set[str]:
    return {v["id"] for v in get_voice_catalog(provider_kind)}


def is_edge_voice_name(voice) -> bool:
    """edge-tts 音色命名特征：xxxNeural"""
    return bool(voice) and str(voice).strip().endswith("Neural")


def validate_voice(provider_kind, voice) -> bool:
    """音色合法性总闸门（试听 / 写库 / 设备绑定 全部走这里）

    2026-09-23 新增：此前 admin.tts_preview / client.role_preview 各自手写一份
    判断，而 admin.tts_default_voice / admin.device_update_voice 完全没有校验
    —— 任意脏音色（含别的 provider 的残留名）会被写进 provider.extra_config.voice
    或 device.tts_voice，随后合成时上游 400 → synthesize_text 静默降级 edge，
    表现为「设备出声但不是选的音色」。此处统一收口，杜绝再次漂移。

    规则：
      kind = edge_tts  → 只接受 *Neural 命名
      kind = 其他      → *Neural 命名一律拒绝；其余必须命中该 provider 音色目录
      无内置目录的 provider（如 siliconflow，音色为 model:voice）→ 放行不误杀
    """
    voice = (voice or "").strip()
    if not voice:
        return False
    kind = provider_kind or "edge_tts"
    is_edge_name = is_edge_voice_name(voice)

    if kind == "edge_tts":
        return is_edge_name

    if is_edge_name:
        return False

    catalog = catalog_voice_ids(kind)
    if not catalog:
        return True
    probe = voice.split(":", 1)[1] if ":" in voice else voice
    return probe in catalog



def voice_display_name(provider_kind: str | None, voice_id: str | None) -> str:
    """音色ID → 展示名；找不到原样返回"""
    if not voice_id:
        return ""
    for v in get_voice_catalog(provider_kind):
        if v["id"] == voice_id:
            return v["name"]
    return voice_id


# ============================================================
# 角色 → 各 provider 音色映射
# ============================================================
# 每个角色除 edge 基础音色（voice）外，可带 voice_map：provider_kind → 音色ID。
# 粤语角色映射到豆包时选官方标注"支持粤语方言"的音色（小何/Vivi/云舟/小天）。
ROLE_VOICE_MAP: Dict[str, Dict[str, str]] = {
    "默认助手":   {"doubao_tts": "zh_female_vv_uranus_bigtts", "qwen_tts": "Cherry"},
    "邻家伙伴":   {"doubao_tts": "zh_female_linjianvhai_uranus_bigtts", "qwen_tts": "Serena"},
    "阳光青年":   {"doubao_tts": "zh_male_yangguangqingnian_uranus_bigtts", "qwen_tts": "Nofish"},
    "知性小姐姐": {"doubao_tts": "zh_female_cancan_uranus_bigtts", "qwen_tts": "Chelsie"},
    "亲切大姐姐": {"doubao_tts": "zh_female_kailangjiejie_uranus_bigtts", "qwen_tts": "Serena"},
    "英语老师":   {"doubao_tts": "zh_female_yingyujiaoxue_uranus_bigtts", "qwen_tts": "Jennifer"},
    "湾湾小何":   {"doubao_tts": "zh_female_xiaohe_uranus_bigtts", "qwen_tts": "Cherry"},
    "香港仔":     {"doubao_tts": "zh_male_m191_uranus_bigtts", "qwen_tts": "Ethan"},
    "广州阿姐":   {"doubao_tts": "zh_female_vv_uranus_bigtts", "qwen_tts": "Serena"},
    "English Coach": {"doubao_tts": "en_female_dacey_uranus_bigtts", "qwen_tts": "Jennifer"},
    "Friendly Buddy": {"doubao_tts": "en_male_tim_uranus_bigtts", "qwen_tts": "Ryan"},
}


def current_provider_kind(db) -> str:
    """当前启用 TTS provider 的 kind；没有启用/查不到 → edge_tts"""
    if db is None:
        return "edge_tts"
    try:
        from app.services.tts import pick_tts_provider
        p = pick_tts_provider(db)
        return (p.provider_kind if p else None) or "edge_tts"
    except Exception:
        return "edge_tts"


def map_role_voice(role_name: str | None, provider_kind: str | None) -> str | None:
    """角色在指定 provider 下的音色；无映射返回 None（用 provider 默认）"""
    meta = ROLE_PROMPTS.get(role_name or "")
    if not meta:
        return None
    kind = provider_kind or "edge_tts"
    if kind == "edge_tts":
        return meta.get("voice")
    return (ROLE_VOICE_MAP.get(role_name) or {}).get(kind)


def resolve_device_voice(db, device) -> str | None:
    """音色解析总入口（设备语音链路 / 弹幕链路 / internal/speak 三路共用）

    优先级：
      1. device.tts_voice —— 客户在角色页音色区自选（已按目录校验过格式）
      2. 角色 × 当前 provider 的映射音色（map_role_voice）
      3. None —— 交给 tts.synthesize_text 取 provider 默认音色

    声音复刻（clone: 前缀）：mock 阶段无真实克隆 TTS API，回退到角色映射音色，
    避免把不存在的 voice 传给 edge/豆包导致合成报错。

    2026-09-26 修复（任务511，异常②）：
      第①步原先直接 `return v`，**没有做 provider 归属校验** —— 于是 device.tts_voice
      里残留的「别的 provider 的音色名」会被原样送进合成，上游 HTTP 400 后
      synthesize_text 静默降级 edge，表现为「设备出声但音色不是选的」。
      实测：device 9 的 tts_voice='zh_female_xiaohe_uranus_bigtts'（豆包音色），
      而当前 provider 是 qwen_tts → validate_voice 返回 False。
      现在此处第①步必须先过 validate_voice；不合法则记 WARN 并回落角色映射，
      防止脏音色再次击穿。
    """
    if device is None:
        return None
    kind = current_provider_kind(db)
    if getattr(device, "tts_voice", None):
        v = device.tts_voice
        if v.startswith("clone:"):
            return map_role_voice(getattr(device, "ai_role", None), kind)
        if validate_voice(kind, v):
            return v
        # 脏音色（多为切换 provider 后的残留名）→ 忽略，回落角色映射
        fallback = map_role_voice(getattr(device, "ai_role", None), kind)
        _log.warning(
            f"[tts-voice] device.tts_voice={v!r} 不属于当前 provider={kind!r} 的合法音色集合，"
            f"已忽略并回落角色映射 → {fallback!r} "
            f"(device_id={getattr(device, 'id', None)} role={getattr(device, 'ai_role', None)!r})。"
            f"建议在设备页把该设备的音色重置一次以彻底清除残留值。"
        )
        return fallback
    return map_role_voice(getattr(device, "ai_role", None), kind)
