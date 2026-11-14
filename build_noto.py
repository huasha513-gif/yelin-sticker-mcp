#!/usr/bin/env python3
"""Download Google's Noto Emoji Animation set and build a Chinese-named catalog for it.

  python3 build_noto.py [--dir DIR]

Nothing is bundled with this repository; this script fetches everything from the original sources:
  * animations: Noto Emoji Animation by Google, CC BY 4.0
      https://googlefonts.github.io/noto-emoji-animation/  (official 512px animated webp, ~0.3-0.6 MB each)
  * Chinese names / keywords: Unicode CLDR zh annotations (annotations + annotationsDerived), Unicode License v3
      https://github.com/unicode-org/cldr
  * categories: Unicode emoji-test.txt subgroups, folded into ~15 Chinese groups
The target folder gets ATTRIBUTION.txt (source and license of every file) and LICENSE-UNICODE.txt
(the full Unicode License v3 copyright and permission notice, which must travel with the Unicode data).

Default target is the noto directory from the server settings (STICKER_NOTO_DIR, or <STICKER_HOME>/noto).
Already downloaded files are kept, so re-running only fills gaps and rewrites catalog.json.
Skin-tone variants (1f3fb-1f3ff) are skipped so one gesture doesn't take five slots.
Re-encoding to a smaller size was tried and came out larger than the official files, so they are kept as-is.
"""
import json
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

SLEEP = 0.2
SRC = {
    "api.json": "https://googlefonts.github.io/noto-emoji-animation/data/api.json",
    "zh.xml": "https://raw.githubusercontent.com/unicode-org/cldr/main/common/annotations/zh.xml",
    "zh_derived.xml": "https://raw.githubusercontent.com/unicode-org/cldr/main/common/annotationsDerived/zh.xml",
    "emoji-test.txt": "https://unicode.org/Public/emoji/latest/emoji-test.txt",
}
ASSET = "https://fonts.gstatic.com/s/e/notoemoji/latest/{cp}/512.webp"
SKIN = re.compile(r"1f3f[b-f]")
UA = "yelin-sticker-mcp/0.1 (+build_noto.py)"

ATTRIBUTION = """Files in this folder were downloaded by build_noto.py from their original sources, or built from them.
The MIT license of the yelin-sticker-mcp code does not cover any of the downloaded data listed here.

orig/*.webp
  Noto Emoji Animation by Google, licensed under CC BY 4.0
  https://creativecommons.org/licenses/by/4.0/
  Source: https://googlefonts.github.io/noto-emoji-animation/
  Each file is the official 512px animation, downloaded unmodified from
  https://fonts.gstatic.com/s/e/notoemoji/latest/<codepoint>/512.webp
  Thumbnails made from these files (make_thumbs.py, sticker_mcp.py) are resized copies.
  If you redistribute the animations or resized copies, keep this attribution and the license link,
  and say that the copies were resized.

meta/api.json
  Index of the animations, from the same Noto Emoji Animation site:
  https://googlefonts.github.io/noto-emoji-animation/data/api.json
  Kept only so that catalog.json can be rebuilt; see that site for its terms.

meta/zh.xml
  Unicode CLDR, common/annotations/zh.xml
  https://github.com/unicode-org/cldr/blob/main/common/annotations/zh.xml
meta/zh_derived.xml
  Unicode CLDR, common/annotationsDerived/zh.xml
  https://github.com/unicode-org/cldr/blob/main/common/annotationsDerived/zh.xml
  Both files: Copyright (c) Unicode, Inc., licensed under the Unicode License v3 (SPDX: Unicode-3.0),
  see https://github.com/unicode-org/cldr/blob/main/LICENSE
  The full copyright and permission notice is in LICENSE-UNICODE.txt in this folder.

meta/emoji-test.txt
  Unicode emoji data for UTS #51: https://unicode.org/Public/emoji/latest/emoji-test.txt
  Copyright (c) Unicode, Inc., terms of use https://www.unicode.org/terms_of_use.html,
  licensed under the Unicode License v3.
  The full copyright and permission notice is in LICENSE-UNICODE.txt in this folder.

catalog.json
  Built by build_noto.py. The Chinese names ("name") and keywords ("kw") come from meta/zh.xml and
  meta/zh_derived.xml, and "subgroup" from meta/emoji-test.txt: those parts are Unicode data under the
  Unicode License v3 (full notice in LICENSE-UNICODE.txt). "en" and "pop" come from meta/api.json.
  Added by build_noto.py itself: the everyday chat aliases at the front of "kw" and the Chinese
  category grouping ("cat", "cats").

LICENSE-UNICODE.txt
  The Unicode License v3, verbatim from https://www.unicode.org/license.txt
"""

# Verbatim copy of https://www.unicode.org/license.txt; written next to the Unicode data as the license requires.
UNICODE_LICENSE_V3 = """UNICODE LICENSE V3

COPYRIGHT AND PERMISSION NOTICE

Copyright © 1991-2026 Unicode, Inc.

NOTICE TO USER: Carefully read the following legal agreement. BY
DOWNLOADING, INSTALLING, COPYING OR OTHERWISE USING DATA FILES, AND/OR
SOFTWARE, YOU UNEQUIVOCALLY ACCEPT, AND AGREE TO BE BOUND BY, ALL OF THE
TERMS AND CONDITIONS OF THIS AGREEMENT. IF YOU DO NOT AGREE, DO NOT
DOWNLOAD, INSTALL, COPY, DISTRIBUTE OR USE THE DATA FILES OR SOFTWARE.

Permission is hereby granted, free of charge, to any person obtaining a
copy of data files and any associated documentation (the "Data Files") or
software and any associated documentation (the "Software") to deal in the
Data Files or Software without restriction, including without limitation
the rights to use, copy, modify, merge, publish, distribute, and/or sell
copies of the Data Files or Software, and to permit persons to whom the
Data Files or Software are furnished to do so, provided that either (a)
this copyright and permission notice appear with all copies of the Data
Files or Software, or (b) this copyright and permission notice appear in
associated Documentation.

THE DATA FILES AND SOFTWARE ARE PROVIDED "AS IS", WITHOUT WARRANTY OF ANY
KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT OF
THIRD PARTY RIGHTS.

IN NO EVENT SHALL THE COPYRIGHT HOLDER OR HOLDERS INCLUDED IN THIS NOTICE
BE LIABLE FOR ANY CLAIM, OR ANY SPECIAL INDIRECT OR CONSEQUENTIAL DAMAGES,
OR ANY DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS,
WHETHER IN AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION,
ARISING OUT OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THE DATA
FILES OR SOFTWARE.

Except as contained in this notice, the name of a copyright holder shall
not be used in advertising or otherwise to promote the sale, use or other
dealings in these Data Files or Software without prior written
authorization of the copyright holder.
"""
NOTICES = {"ATTRIBUTION.txt": ATTRIBUTION, "LICENSE-UNICODE.txt": UNICODE_LICENSE_V3}

# Unicode subgroup -> Chinese group (in display order)
CATS = [
    ("笑脸", {"face-smiling", "face-tongue", "face-hat", "face-glasses"}),
    ("亲亲爱你", {"face-affection"}),
    ("爱心", {"heart", "emotion"}),
    ("委屈难过", {"face-concerned"}),
    ("生气", {"face-negative"}),
    ("无语", {"face-neutral-skeptical", "face-hand"}),
    ("困了难受", {"face-sleepy", "face-unwell"}),
    ("搞怪", {"face-costume", "cat-face", "monkey-face"}),
    ("手势", {"hand-fingers-open", "hand-fingers-partial", "hand-single-finger", "hand-fingers-closed",
              "hands", "hand-prop", "body-parts"}),
    ("人", {"person", "person-gesture", "person-activity", "person-symbol", "person-fantasy", "person-role",
            "family", "person-sport", "person-resting"}),
    ("动物", {"animal-mammal", "animal-bird", "animal-bug", "animal-marine", "animal-reptile", "animal-amphibian"}),
    ("花草天气", {"plant-flower", "plant-other", "sky & weather"}),
    ("吃的喝的", {"food-fruit", "food-vegetable", "food-prepared", "food-asian", "food-sweet", "drink", "dishware"}),
    ("玩乐", {"sport", "game", "event", "award-medal", "arts & crafts", "musical-instrument", "music"}),
]
OTHER = "其它"
# Everyday chat words that CLDR doesn't list, so searches like "晚安", "加油", "比心" find something
ALIASES = {
    "😴": "晚安 睡觉 困", "🌙": "晚安 月亮", "🥱": "困 晚安", "💪": "加油 厉害", "🔥": "加油 火 牛",
    "🫶": "比心 爱你", "🥰": "爱你 喜欢 好幸福", "❤️": "爱你 爱心", "😍": "喜欢 爱你", "😘": "么么哒 亲亲 飞吻",
    "😗": "么么 亲亲", "🤗": "抱抱 拥抱", "🫂": "抱抱 拥抱", "😭": "呜呜 大哭", "🥺": "委屈 求求你 可怜",
    "😤": "哼 生气", "🙄": "白眼 无语", "🤔": "想想 思考", "👋": "拜拜 你好 再见", "🎉": "庆祝 恭喜 撒花",
    "😋": "好吃 馋", "🤤": "馋 流口水 好吃", "😳": "害羞 脸红 震惊", "☺️": "害羞 开心", "🥹": "感动 忍住泪",
    "💔": "心碎 伤心", "😡": "气死 生气", "🫡": "收到 敬礼 遵命", "👌": "好的 ok", "👍": "好的 赞 厉害",
    "✌️": "耶 胜利", "🌹": "玫瑰 送你 爱你", "💐": "送你花 花", "🙏": "拜托 谢谢 求求", "😂": "笑死 哈哈",
    "🤣": "笑死 哈哈哈", "😎": "酷 得意", "😏": "得意 坏笑", "🤭": "偷笑 捂嘴笑", "😱": "吓死 害怕",
    "🥳": "庆祝 生日 开心", "🎂": "生日 蛋糕", "☀️": "早安 太阳", "🌞": "早安 太阳", "😇": "乖 天使",
    "🤍": "爱你", "💕": "爱你 心心", "💖": "爱你 心动", "💋": "亲亲 吻", "👀": "看看 瞅瞅", "🙈": "不看 害羞",
}
CAT_ORDER = [c for c, _ in CATS] + [OTHER]


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def meta_file(meta: Path, name: str) -> Path:
    p = meta / name
    if not p.is_file():
        meta.mkdir(parents=True, exist_ok=True)
        p.write_bytes(fetch(SRC[name]))
    return p


def cp_char(cp: str) -> str:
    return "".join(chr(int(x, 16)) for x in cp.split("_"))


def load_zh(meta: Path) -> dict:
    out: dict = {}
    for name in ("zh.xml", "zh_derived.xml"):
        root = ET.parse(meta_file(meta, name)).getroot()
        for a in root.iter("annotation"):
            ch = a.get("cp")
            if not ch or not a.text:
                continue
            row = out.setdefault(ch, {"tts": "", "kw": []})
            if a.get("type") == "tts":
                row["tts"] = row["tts"] or a.text.strip()
            else:
                row["kw"] += [k.strip() for k in a.text.split("|") if k.strip() and k.strip() not in row["kw"]]
    return out


def load_subgroups(meta: Path) -> dict:
    sub: dict = {}
    sg = ""
    for line in meta_file(meta, "emoji-test.txt").read_text(encoding="utf-8").splitlines():
        if line.startswith("# subgroup:"):
            sg = line.split(":", 1)[1].strip()
        elif line.strip() and not line.startswith("#"):
            cps = line.split(";")[0].strip().lower().split()
            sub.setdefault("_".join(cps), sg)
            sub.setdefault("_".join(c for c in cps if c != "fe0f"), sg)
    return sub


def cat_of(subgroup: str) -> str:
    for name, groups in CATS:
        if subgroup in groups:
            return name
    return OTHER


def zh_of(cp: str, zh: dict) -> dict:
    ch = cp_char(cp)
    for key in (ch, ch.replace("️", "")):
        if key in zh:
            return zh[key]
    return {"tts": "", "kw": []}


def write_notices(lib: Path) -> None:
    lib.mkdir(parents=True, exist_ok=True)
    for name, text in NOTICES.items():
        (lib / name).write_text(text, encoding="utf-8")


def build(lib: Path) -> int:
    write_notices(lib)  # before any download, so no data ever sits in the folder without its notices
    meta, orig = lib / "meta", lib / "orig"
    api = json.loads(meta_file(meta, "api.json").read_text(encoding="utf-8"))
    zh, sub = load_zh(meta), load_subgroups(meta)
    orig.mkdir(parents=True, exist_ok=True)
    rows, got, bad = [], 0, 0
    for ic in api["icons"]:
        cp = ic["codepoint"].lower()
        if SKIN.search(cp):
            continue
        o = orig / f"{cp}.webp"
        try:
            if not o.is_file():
                data = fetch(ASSET.format(cp=cp))
                tmp = o.with_suffix(".tmp")
                tmp.write_bytes(data)
                tmp.replace(o)
                got += 1
                time.sleep(SLEEP)
        except Exception as e:  # noqa: BLE001  one failed download must not stop the rest
            bad += 1
            print(f"skip {cp} {type(e).__name__}: {e}", file=sys.stderr)
            continue
        z = zh_of(cp, zh)
        alias = ALIASES.get(cp_char(cp)) or ALIASES.get(cp_char(cp).replace("️", "")) or ""
        z = {"tts": z["tts"], "kw": [w for w in alias.split() if w not in z["kw"]] + z["kw"]}
        sg = sub.get(cp) or sub.get(cp.replace("_fe0f", "")) or ""
        en = [t.strip(":").replace("-", " ") for t in ic.get("tags", [])]
        rows.append({"cp": cp, "char": cp_char(cp), "name": z["tts"] or (en[0] if en else cp),
                     "kw": z["kw"], "en": en, "subgroup": sg, "cat": cat_of(sg),
                     "pop": ic.get("popularity", 0), "file": f"orig/{cp}.webp"})
    rows.sort(key=lambda r: (CAT_ORDER.index(r["cat"]), -r["pop"]))
    tmp = lib / "catalog.json.tmp"
    tmp.write_text(json.dumps({"cats": CAT_ORDER, "items": rows}, ensure_ascii=False, indent=0), encoding="utf-8")
    tmp.replace(lib / "catalog.json")
    print(f"noto: {len(rows)} emoji in {lib}, newly downloaded {got}, failed {bad}")
    return 0 if rows else 1


def main(argv: list) -> int:
    if argv[:1] == ["--dir"] and len(argv) == 2:
        lib = Path(argv[1]).expanduser()
    elif not argv:
        from sticker_mcp import NOTO as lib
    else:
        print(__doc__)
        return 2
    return build(lib)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
