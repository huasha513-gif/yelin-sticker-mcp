"""build_noto.py against local fixture files only: fetch() is replaced, nothing is downloaded."""
import hashlib
import json

import pytest

import build_noto

# sha256 of https://www.unicode.org/license.txt (Unicode License v3) at the time it was copied into build_noto.py
UNICODE_LICENSE_SHA256 = "e7a93b009565cfce55919a381437ac4db883e9da2126fa28b91d12732bc53d96"

ZH = """<?xml version="1.0" encoding="UTF-8" ?>
<ldml><annotations>
<annotation cp="🤗">拥抱 | 笑脸</annotation>
<annotation cp="🤗" type="tts">拥抱的笑脸</annotation>
</annotations></ldml>
"""
ZH_DERIVED = """<?xml version="1.0" encoding="UTF-8" ?>
<ldml><annotations></annotations></ldml>
"""
EMOJI_TEST = """# subgroup: face-affection
1F917 ; fully-qualified # 🤗 E1.0 smiling face with open hands
"""
API = {"icons": [{"codepoint": "1f917", "tags": [":hug:"], "popularity": 5},
                 {"codepoint": "1f44d_1f3fb", "tags": [":thumbs-up:"], "popularity": 1}]}


@pytest.fixture()
def lib(tmp_path, monkeypatch):
    def no_network(url):
        raise AssertionError(f"unexpected download: {url}")
    monkeypatch.setattr(build_noto, "fetch", no_network)
    lib = tmp_path / "noto"
    meta = lib / "meta"
    meta.mkdir(parents=True)
    (meta / "api.json").write_text(json.dumps(API), encoding="utf-8")
    (meta / "zh.xml").write_text(ZH, encoding="utf-8")
    (meta / "zh_derived.xml").write_text(ZH_DERIVED, encoding="utf-8")
    (meta / "emoji-test.txt").write_text(EMOJI_TEST, encoding="utf-8")
    (lib / "orig").mkdir()
    (lib / "orig" / "1f917.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBPVP8 ")
    return lib


def test_build_writes_catalog_and_full_unicode_notice(lib):
    assert build_noto.build(lib) == 0
    items = json.loads((lib / "catalog.json").read_text(encoding="utf-8"))["items"]
    assert [(r["cp"], r["name"], r["cat"]) for r in items] == [("1f917", "拥抱的笑脸", "亲亲爱你")]
    assert items[0]["kw"][:2] == ["抱抱", "拥抱"]

    notice = (lib / "LICENSE-UNICODE.txt").read_bytes()
    assert hashlib.sha256(notice).hexdigest() == UNICODE_LICENSE_SHA256
    text = notice.decode("utf-8")
    for part in ("UNICODE LICENSE V3", "COPYRIGHT AND PERMISSION NOTICE", "Unicode, Inc.",
                 "Permission is hereby granted, free of charge", "WITHOUT WARRANTY OF ANY",
                 "Except as contained in this notice"):
        assert part in text

    attribution = (lib / "ATTRIBUTION.txt").read_text(encoding="utf-8")
    for part in ("Noto Emoji Animation by Google, licensed under CC BY 4.0",
                 "https://creativecommons.org/licenses/by/4.0/",
                 "https://googlefonts.github.io/noto-emoji-animation/",
                 "meta/api.json", "common/annotations/zh.xml", "common/annotationsDerived/zh.xml",
                 "https://github.com/unicode-org/cldr/blob/main/LICENSE",
                 "https://unicode.org/Public/emoji/latest/emoji-test.txt",
                 "LICENSE-UNICODE.txt", "does not cover any of the downloaded data"):
        assert part in attribution


def test_notices_are_written_before_any_download(tmp_path, monkeypatch):
    lib = tmp_path / "empty"

    def offline(url):
        raise OSError("offline")
    monkeypatch.setattr(build_noto, "fetch", offline)
    with pytest.raises(OSError):
        build_noto.build(lib)
    assert (lib / "ATTRIBUTION.txt").is_file() and (lib / "LICENSE-UNICODE.txt").is_file()
    assert not (lib / "meta" / "api.json").exists()
