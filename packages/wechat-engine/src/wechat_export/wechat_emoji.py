"""直接从本机已安装的 `/Applications/WeChat.app/Contents/Resources/emoji.rcc` 运行时读取微信官方表情精灵。

设计原则：
- 仅在本机运行时只读解析 Qt RCC v3 资源包，不在仓库中提交任何闭源图片文件；
- 若目标机器未安装微信或找不到 `emoji.rcc`，自动优雅降级为 `emoji_map.py` 的 Unicode 文本映射；
- 提供严格安全的文件名校验（禁止路径穿越）与轻量内存缓存。
"""

from __future__ import annotations

import re
import struct
import threading
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

DEFAULT_WECHAT_EMOJI_RCC = Path("/Applications/WeChat.app/Contents/Resources/emoji.rcc")

# 经 /Applications/WeChat.app/Contents/Resources/emoji.rcc 视觉逐格核验的经典 105 个表情索引表
_CLASSIC_EXPRESSIONS: dict[int, tuple[str, ...]] = {
    1: ("微笑", "Smile", "/::)"),
    2: ("撇嘴", "Grimace", "/::~"),
    3: ("色", "Drool", "/::B"),
    4: ("发呆", "Scowl", "/::|"),
    5: ("得意", "CoolGuy", "/:8-)"),
    6: ("流泪", "Sob", "/::<"),
    7: ("害羞", "Shy", "/::$"),
    8: ("闭嘴", "Silent", "/::X"),
    9: ("睡", "Sleep", "/::Z"),
    10: ("大哭", "Cry", "/::'("),
    11: ("尴尬", "Awkward", "/::-|"),
    12: ("发怒", "Angry", "/::@"),
    13: ("调皮", "Tongue", "/::P"),
    14: ("呲牙", "Grin", "/::D"),
    15: ("惊讶", "Surprise", "/::O"),
    16: ("难过", "Frown", "/::("),
    17: ("酷", "Cool"),
    18: ("冷汗", "SweatDrop"),
    19: ("抓狂", "Scream", "/::Q"),
    20: ("吐", "Puke", "/::T"),
    21: ("偷笑", "Chuckle", "/:,@P"),
    22: ("愉快", "Joyful", "/:,@-D"),
    23: ("白眼", "Slight", "/::d"),
    24: ("傲慢", "Smug", "/:,@o"),
    25: ("饥饿", "Hungry"),
    26: ("困", "Drowsy", "/:|-)"),
    27: ("惊恐", "Panic", "/::!"),
    28: ("流汗", "Sweat", "/::>"),
    29: ("憨笑", "Laugh", "/::,@"),
    30: ("悠闲", "Commando", "/::-S"),
    31: ("奋斗", "Determined", "/:?"),
    32: ("咒骂", "Scold", "/:,@x"),
    33: ("疑问", "Shocked", "/:,@@"),
    34: ("嘘", "Shhh", "/:,@!"),
    35: ("晕", "Dizzy", "/:!!!"),
    36: ("疯了", "Crazy", "/:xx"),
    37: ("衰", "Toasted", "/:8*"),
    38: ("骷髅", "Skull"),
    39: ("敲打", "Hammer", "/:dig"),
    40: ("再见", "Wave"),
    41: ("擦汗", "Speechless", "/:wipe"),
    42: ("抠鼻", "NosePick"),
    43: ("鼓掌", "Clap", "/:handclap"),
    44: ("糗大了", "Embarrassed"),
    45: ("坏笑", "Trick", "/:B-)"),
    46: ("左哼哼", "Bah!L", "/:@>"),
    47: ("右哼哼", "Bah!R", "/:>-|"),
    48: ("哈欠", "Yawn", "/:P-("),
    49: ("鄙视", "Pooh-pooh", "/::'|"),
    50: ("委屈", "Shrunken", "/:X-)"),
    51: ("快哭了", "TearingUp"),
    52: ("阴险", "Sly"),
    53: ("亲亲", "Kiss", "/::*"),
    54: ("吓", "Scared"),
    55: ("可怜", "Whimper"),
    56: ("菜刀", "Cleaver"),
    57: ("西瓜", "Melon"),
    58: ("啤酒", "Beer"),
    59: ("篮球", "Basketball"),
    60: ("乒乓", "PingPong"),
    61: ("咖啡", "Coffee"),
    62: ("饭", "Rice"),
    63: ("猪头", "Pig", "/:pig"),
    64: ("玫瑰", "Rose", "/:rose"),
    65: ("凋谢", "Wilt", "/:fade"),
    66: ("嘴唇", "Lips"),
    67: ("爱心", "Heart", "/:heart"),
    68: ("心碎", "BrokenHeart", "/:break"),
    69: ("蛋糕", "Cake", "/:cake"),
    70: ("闪电", "Lightning"),
    71: ("炸弹", "Bomb", "/:bome"),
    72: ("刀", "Dagger", "/:pd"),
    73: ("足球", "Soccer"),
    74: ("瓢虫", "Ladybug"),
    75: ("便便", "Poop", "/:shit"),
    76: ("月亮", "Moon", "/:moon"),
    77: ("太阳", "Sun", "/:sun"),
    78: ("礼物", "Gift"),
    79: ("拥抱", "Hug", "/:hug"),
    80: ("强", "ThumbsUp", "/:strong"),
    81: ("弱", "ThumbsDown", "/:weak"),
    82: ("握手", "Shake", "/:share"),
    83: ("胜利", "Peace", "/:v"),
    84: ("抱拳", "Salute"),
    85: ("勾引", "Beckon", "/:jj"),
    86: ("拳头", "Fist", "/:@@"),
    87: ("差劲", "Pinky"),
    88: ("爱你", "RockOn"),
    89: ("NO", "No"),
    90: ("OK", "Awesome", "/:ok"),
    91: ("爱情", "Love"),
    92: ("飞吻", "BlowKiss"),
    93: ("跳跳", "Waddle", "/:jump"),
    94: ("发抖", "Tremble", "/:shake"),
    95: ("怄火", "Aaagh!"),
    96: ("转圈", "Twirl", "/:circle"),
    97: ("磕头", "Kowtow"),
    98: ("回头", "LookBack"),
    99: ("跳绳", "Jump"),
    100: ("挥手", "WaveHand", "/:oY"),
    101: ("激动", "Excited"),
    102: ("街舞", "Dance"),
    103: ("献吻", "Smooch"),
    104: ("左太极", "TaiChiL"),
    105: ("右太极", "TaiChiR"),
}

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-! ]+\.png$")


class WeChatEmojiBundle:
    """懒加载、线程安全的 WeChat `emoji.rcc` 内存索引。"""

    def __init__(self, rcc_path: Path = DEFAULT_WECHAT_EMOJI_RCC) -> None:
        self.rcc_path = rcc_path
        self._lock = threading.Lock()
        self._loaded = False
        self._files: dict[str, bytes] = {}
        self._token_to_file: dict[str, str] = {}
        self._lower_token_to_file: dict[str, str] = {}
        self._code_to_file: dict[str, str] = {}

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if self._loaded:
                return
            self._loaded = True
            if not self.rcc_path.is_file():
                return
            try:
                self._parse_rcc(self.rcc_path.read_bytes())
            except Exception:
                self._files.clear()
                self._token_to_file.clear()
                self._lower_token_to_file.clear()
                self._code_to_file.clear()

    def _parse_rcc(self, data: bytes) -> None:
        magic, version, tree_off, data_off, names_off = struct.unpack_from(">4sIIII", data, 0)
        if magic != b"qres":
            return

        def read_name(off: int) -> str:
            length, _h = struct.unpack_from(">HI", data, names_off + off)
            raw = data[names_off + off + 6 : names_off + off + 6 + length * 2]
            return raw.decode("utf-16-be", errors="replace")

        node_size = 22 if version >= 2 else 14
        files: dict[str, bytes] = {}

        def walk(idx: int, prefix: str) -> None:
            node_off = tree_off + idx * node_size
            name_off, flags = struct.unpack_from(">IH", data, node_off)
            name = read_name(name_off) if (name_off or idx != 0) else ""
            cur = f"{prefix}/{name}" if name else prefix
            if flags & 0x02:
                child_cnt, first_child = struct.unpack_from(">II", data, node_off + 6)
                for c in range(child_cnt):
                    walk(first_child + c, cur)
            else:
                if version >= 2:
                    _country, _lang, d_off, _mod = struct.unpack_from(">HHIQ", data, node_off + 6)
                else:
                    _country, _lang, d_off = struct.unpack_from(">HHI", data, node_off + 6)
                (dlen,) = struct.unpack_from(">I", data, data_off + d_off)
                payload = data[data_off + d_off + 4 : data_off + d_off + 4 + dlen]
                if flags & 0x01:
                    payload = zlib.decompress(payload[4:])
                rel = cur.lstrip("/")
                if "/" in rel:
                    files[rel.split("/", 1)[1]] = payload

        walk(0, "")
        self._files = files

        # 1. 注册经视觉核验的经典 105 个表情
        for idx, aliases in _CLASSIC_EXPRESSIONS.items():
            fname = f"expression_{idx}.png"
            if fname not in files:
                continue
            for al in aliases:
                if al.startswith("/"):
                    self._code_to_file[al] = fname
                else:
                    self._token_to_file[al] = fname
                    self._lower_token_to_file[al.lower()] = fname

        # 2. 用微信自带 newemoji-config.xml 权威映射覆盖新表情（如捂脸/嘿哈/奸笑/旺柴/再见/抱拳/發等）
        xml_bytes = files.get("newemoji-config.xml")
        if xml_bytes:
            root = ET.fromstring(xml_bytes.decode("utf-8", errors="ignore"))
            for el in root.findall("emoji"):
                fname = (el.findtext("fileName") or "").strip()
                if not fname or fname not in files:
                    continue
                for tag in ("key", "cn-value", "qq-value", "en-value", "tw-value", "th-value"):
                    val = (el.findtext(tag) or "").strip()
                    if not val:
                        continue
                    bare = val[1:-1] if (val.startswith("[") and val.endswith("]")) else val
                    if bare:
                        self._token_to_file[bare] = fname
                        self._lower_token_to_file[bare.lower()] = fname

        # 3. 常见别名兜底
        extra_aliases = {
            "赞": "expression_80.png",
            "踩": "expression_81.png",
            "心": "expression_67.png",
            "狗头": "Yellowdog.png",
            "发": "2_16.png",
            "好的": "NoProb.png",
            "社会": "Social.png",
            "加油": "Addoil.png",
            "吃瓜": "Watermelon.png",
            "ok": "expression_90.png",
            "no": "expression_89.png",
            "Wow": "Wow!.png",
            "OMG": "Shocked!.png",
            "LetDown": "Let Down.png",
        }
        for bare, fname in extra_aliases.items():
            if fname in files:
                self._token_to_file.setdefault(bare, fname)
                self._lower_token_to_file.setdefault(bare.lower(), fname)

    @property
    def available(self) -> bool:
        self._ensure_loaded()
        return bool(self._files and self._token_to_file)

    def count(self) -> int:
        self._ensure_loaded()
        return sum(1 for k in self._files if k.endswith(".png"))

    def resolve_filename(self, token: str) -> str | None:
        """接受 `微笑`、`[微笑]`、`[Kiss]` 或 `/::)`，返回对应 PNG 文件名。"""
        self._ensure_loaded()
        if not token:
            return None
        if token in self._code_to_file:
            return self._code_to_file[token]
        bare = token[1:-1] if (token.startswith("[") and token.endswith("]")) else token
        return self._token_to_file.get(bare) or self._lower_token_to_file.get(bare.lower())

    def get_png(self, filename: str) -> bytes | None:
        self._ensure_loaded()
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            return None
        if not _SAFE_NAME_RE.match(filename):
            return None
        return self._files.get(filename)

    def export_client_map(self) -> dict[str, dict[str, str]]:
        """返回供前端渲染使用的 `{tokens: {lower_bare: filename}, codes: {slash_code: filename}}` 映射。"""
        self._ensure_loaded()
        return {
            "tokens": dict(self._lower_token_to_file),
            "codes": dict(self._code_to_file),
        }


_DEFAULT_BUNDLE = WeChatEmojiBundle()


def get_wechat_emoji_bundle() -> WeChatEmojiBundle:
    return _DEFAULT_BUNDLE
