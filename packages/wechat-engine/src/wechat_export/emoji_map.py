"""微信内置文本表情（中英双语，如 [微笑]/[Smile]、[亲亲]/[Kiss]、[拥抱]/[Hug]）到可读 Unicode 的离线映射。

仅使用通用 Unicode Emoji 字符做视觉增强，不打包任何第三方或闭源图片素材。
"""

from __future__ import annotations

import re

WECHAT_EMOJI_TO_UNICODE: dict[str, str] = {
    # --- 中文名 ---
    "微笑": "🙂", "撇嘴": "😒", "色": "😍", "发呆": "😳", "得意": "😎",
    "流泪": "😢", "害羞": "☺️", "闭嘴": "🤐", "睡": "😴", "大哭": "😭",
    "尴尬": "😅", "发怒": "😡", "调皮": "😜", "呲牙": "😁", "惊讶": "😲",
    "难过": "😞", "囧": "😣", "抓狂": "😫", "吐": "🤮", "偷笑": "🤭",
    "愉快": "😊", "白眼": "🙄", "傲慢": "😤", "困": "😪", "惊恐": "😱",
    "流汗": "😓", "憨笑": "😄", "悠闲": "😌", "奋斗": "💪", "咒骂": "🤬",
    "疑问": "❓", "嘘": "🤫", "晕": "😵", "衰": "😩", "骷髅": "💀",
    "敲打": "🔨", "再见": "👋", "擦汗": "😓", "抠鼻": "🤷", "鼓掌": "👏",
    "坏笑": "😏", "左哼哼": "😤", "右哼哼": "😤", "哈欠": "🥱", "鄙视": "😒",
    "委屈": "🥺", "快哭了": "😢", "阴险": "😈", "亲亲": "😘", "可怜": "🥺",
    "菜刀": "🔪", "西瓜": "🍉", "啤酒": "🍺", "咖啡": "☕", "猪头": "🐷",
    "玫瑰": "🌹", "凋谢": "🥀", "嘴唇": "💋", "爱心": "❤️", "心碎": "💔",
    "蛋糕": "🎂", "炸弹": "💣", "便便": "💩", "月亮": "🌙", "太阳": "☀️",
    "拥抱": "🤗", "强": "👍", "弱": "👎", "握手": "🤝", "胜利": "✌️",
    "抱拳": "🙏", "勾引": "😉", "拳头": "✊", "OK": "👌", "合十": "🙏",
    "庆祝": "🎉", "礼物": "🎁", "红包": "🧧", "发": "🀅", "發": "🀅",
    "福": "🧧", "烟花": "🎆", "爆竹": "🧨", "捂脸": "🤦", "机智": "🤓",
    "皱眉": "🙁", "耶": "✌️", "吃瓜": "🍉", "加油": "💪", "加油加油": "💪", "加油！": "💪", "加油!": "💪",
    "汗": "😅", "天啊": "😱", "Emm": "🤔", "社会社会": "🫡", "旺柴": "🐶",
    "好的": "👌", "打脸": "🤦", "哇": "🤩", "翻白眼": "🙄", "666": "🤙",
    "让我看看": "👀", "叹气": "😮‍💨", "苦涩": "🥲", "裂开": "🫠", "笑脸": "😄",
    "生病": "🤒", "破涕为笑": "😂", "吐舌": "😛", "脸红": "😳", "恐惧": "😨",
    "失望": "😔", "无语": "😑", "嘿哈": "😆", "奸笑": "😏", "转圈": "🔄",
    "磕头": "🙇", "发抖": "🫨", "跳跳": "🤸", "斜眼笑": "😏", "飞吻": "😘",
    "火": "🔥", "赞": "👍", "踩": "👎", "心": "❤️", "狗头": "🐶",
    "礼物": "🎁", "月亮": "🌙", "太阳": "☀️", "吓": "😱", "冷汗": "😰",
    "翻白眼": "🙄", "右太极": "☯️", "左太极": "☯️", "怄火": "😡", "酷": "😎",
    "疯狂": "🤪", "委屈": "🥺", "嘴唇": "💋", "拳头": "✊", "差劲": "👎",
    "爱你": "🤟", "NO": "🙅", "示爱": "😍", "嘴唇": "💋", "跳绳": "🤸",
    "挥手": "👋", "激动": "🤩", "街舞": "🕺", "献吻": "😘", "撇嘴": "😒",
    "嘘": "🤫", "嘿哈": "😆", "捂脸": "🤦", "旺柴": "🐶", "菜汪": "🐶",
    "天啊": "😱", "社会": "🫡", "摸鱼": "🐟", "打工人": "💼", "收到": "👌",
    # --- 英文名（微信国际/4.x 库内高频实测命中） ---
    "Smile": "🙂", "Grimace": "😬", "Drool": "😍", "Scowl": "😳", "CoolGuy": "😎",
    "Sob": "😭", "Shy": "☺️", "Silent": "🤐", "Sleep": "😴", "Cry": "😢",
    "Awkward": "😅", "Angry": "😡", "Tongue": "😜", "Grin": "😁", "Surprise": "😲",
    "Frown": "😞", "Blush": "😊", "Scream": "😫", "Puke": "🤮", "Chuckle": "🤭",
    "Joyful": "😊", "Slight": "🙄", "Smug": "😤", "Drowsy": "😪", "Panic": "😱",
    "Sweat": "😓", "Laugh": "😄", "Commando": "😎", "Determined": "💪", "Scold": "🤬",
    "Shocked": "😲", "Shhh": "🤫", "Dizzy": "😵", "Toasted": "😩", "Skull": "💀",
    "Hammer": "🔨", "Wave": "👋", "Speechless": "😓", "NosePick": "🤷", "Clap": "👏",
    "Trick": "😏", "Bah!L": "😤", "Bah!R": "😤", "Yawn": "🥱", "Pooh-pooh": "😒",
    "Shrunken": "🥺", "TearingUp": "😢", "Sly": "😈", "Kiss": "😘", "Whimper": "🥺",
    "Cleaver": "🔪", "Melon": "🍉", "Beer": "🍺", "Coffee": "☕", "Pig": "🐷",
    "Rose": "🌹", "Wilt": "🥀", "Lips": "💋", "Heart": "❤️", "BrokenHeart": "💔",
    "Cake": "🎂", "Bomb": "💣", "Poop": "💩", "Moon": "🌙", "Sun": "☀️",
    "Hug": "🤗", "ThumbsUp": "👍", "ThumbsDown": "👎", "Shake": "🤝", "Peace": "✌️",
    "Salute": "🙏", "Beckon": "😉", "Fist": "✊", "Awesome": "👌", "Worship": "🙏",
    "Party": "🎉", "Gift": "🎁", "Packet": "🧧", "Fireworks": "🎆", "Firecracker": "🧨",
    "Facepalm": "🤦", "Smart": "🤓", "Yeah!": "✌️", "Onlooker": "🍉", "GoForIt": "💪",
    "Omg": "😱", "Doge": "🐶", "Wow": "🤩", "LetMeSee": "👀", "Sigh": "😮‍💨",
    "Bitter": "🥲", "Crack": "🫠", "Sick": "🤒", "Lol": "😂", "Terror": "😨",
    "Concerned": "😔", "Boring": "😑", "Hey": "😆", "Twist": "🔄", "Kowtow": "🙇",
    "Tremble": "🫨", "Jump": "🤸", "Waddle": "🐧", "KeepFighting": "💪", "Respect": "🫡",
    "Hurt": "🤕", "Sweats": "😰", "Phew": "😌", "Smirk": "😏", "Flushed": "😳",
    "Emm": "🤔", "tv": "📺", "TV": "📺", "ok": "👌", "no": "🙅", "No": "🙅",
    "Rich": "🀅", "Lucky": "🧧", "SweatDrop": "💦",
    "Let Down": "😔", "LetDown": "😔", "NoProb": "👌", "MyBad": "🤦",
    "Duh": "😑", "Pup": "🐶", "Chick": "🐥", "Tea": "🍵", "Candle": "🕯️",
    "Blessing": "🧧", "Happy": "😄", "Broken": "🫠",
}

# 旧版 iOS/微信 SoftBank PUA 私有区字符（U+E001–U+E537）→ 标准 Unicode Emoji
SOFTBANK_PUA_TO_UNICODE: dict[str, str] = {
    "\ue003": "💋", "\ue00d": "👊", "\ue00e": "👍", "\ue011": "✌️", "\ue022": "❤️",
    "\ue023": "💔", "\ue030": "🌸", "\ue032": "🌹", "\ue034": "💍", "\ue03e": "🎵",
    "\ue04a": "☀️", "\ue04b": "☔", "\ue04c": "🌙", "\ue056": "😊", "\ue057": "😀",
    "\ue058": "😞", "\ue059": "😠", "\ue105": "😜", "\ue106": "😍", "\ue107": "😱",
    "\ue108": "😓", "\ue10b": "🐷", "\ue10c": "👽", "\ue10e": "👑", "\ue112": "🎁",
    "\ue117": "🎆", "\ue119": "🍂", "\ue11a": "😈", "\ue11b": "👻", "\ue11d": "🔥",
    "\ue13c": "💤", "\ue1fe": "🐾", "\ue231": "☝️", "\ue303": "🌺", "\ue305": "🌻",
    "\ue308": "🌵", "\ue312": "🎉", "\ue314": "🎀", "\ue327": "💓", "\ue328": "💗",
    "\ue329": "💘", "\ue32c": "💛", "\ue32d": "💚", "\ue32e": "✨", "\ue32f": "⭐",
    "\ue331": "💦", "\ue334": "💢", "\ue346": "🍊", "\ue347": "🍓", "\ue348": "🍉",
    "\ue401": "😰", "\ue402": "😏", "\ue403": "😔", "\ue404": "😁", "\ue405": "😉",
    "\ue406": "😖", "\ue407": "😣", "\ue408": "😪", "\ue409": "😛", "\ue40a": "😌",
    "\ue40b": "😨", "\ue40c": "😷", "\ue40d": "😳", "\ue40e": "😒", "\ue40f": "😰",
    "\ue410": "😵", "\ue411": "😭", "\ue412": "😂", "\ue413": "😢", "\ue414": "☺️",
    "\ue415": "😄", "\ue416": "😡", "\ue417": "😚", "\ue418": "😘", "\ue41d": "🙏",
    "\ue41f": "👏", "\ue420": "👌", "\ue421": "👎", "\ue447": "🍃", "\ue513": "🏯",
}
_SOFTBANK_PUA_TABLE = str.maketrans(SOFTBANK_PUA_TO_UNICODE)

# 构建大小写不敏感查找表
_LOWER_MAP = {k.lower(): v for k, v in WECHAT_EMOJI_TO_UNICODE.items()}
_EMOJI_TOKEN_RE = re.compile(r"\[([A-Za-z0-9!！\-\u4e00-\u9fff ]{1,18})\]")


def render_inline_emojis(text: str) -> str:
    """将文本中的中/英文 `[微笑]` / `[Kiss]` / `[Hug]` 及老版 PUA 微信表情替换为对应 Unicode。"""
    if not text:
        return text
    out = text.translate(_SOFTBANK_PUA_TABLE)
    if "[" not in out:
        return out

    def _repl(match: re.Match[str]) -> str:
        name = match.group(1)
        uni = WECHAT_EMOJI_TO_UNICODE.get(name) or _LOWER_MAP.get(name.lower())
        return uni if uni is not None else match.group(0)

    return _EMOJI_TOKEN_RE.sub(_repl, out)


def count_inline_emojis(text: str) -> dict[str, int]:
    """统计文本中出现的微信内置表情频次（统一保留原始 token）。"""
    if not text or "[" not in text:
        return {}
    counts: dict[str, int] = {}
    for match in _EMOJI_TOKEN_RE.finditer(text):
        name = match.group(1)
        if name in WECHAT_EMOJI_TO_UNICODE or name.lower() in _LOWER_MAP:
            token = f"[{name}]"
            counts[token] = counts.get(token, 0) + 1
    return counts
