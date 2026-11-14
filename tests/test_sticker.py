"""All tests run inside pytest's tmp_path (see conftest.py); no real sticker folder, config or network is used."""
import base64
import http.client
import importlib
import io
import json
import os
import struct
import sys
import urllib.request
import urllib.response
import zlib
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent


def png(rgb, size=8):
    raw = b"".join(b"\x00" + bytes(rgb) * size for _ in range(size))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def img(path, color="red", size=(240, 200), frames=1):
    path.parent.mkdir(parents=True, exist_ok=True)
    ims = [Image.new("RGB", size, color) for _ in range(frames)]
    if frames > 1:
        ims[0].save(path, save_all=True, append_images=ims[1:], duration=100, loop=0)
    else:
        ims[0].save(path)
    return path


def tags(m):
    return json.loads((m.MINE / "tags.json").read_text(encoding="utf-8"))


def add_noto(m, cp="1f917", name="拥抱的笑脸", kw=("抱抱", "拥抱"), en=("hug",)):
    img(m.NOTO / "orig" / f"{cp}.webp", "yellow")
    cat = m.NOTO / "catalog.json"
    rows = json.loads(cat.read_text(encoding="utf-8"))["items"] if cat.exists() else []
    rows.append({"cp": cp, "char": "", "name": name, "kw": list(kw), "en": list(en), "cat": "亲亲爱你",
                 "pop": 500, "file": f"orig/{cp}.webp"})
    cat.write_text(json.dumps({"items": rows}, ensure_ascii=False), encoding="utf-8")


def test_settings_precedence(mod, tmp_path, clean_env):
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"library_dir": str(tmp_path / "from_cfg"), "webhook_url": "https://example.com/hook",
                               "webhook_token": "must-be-ignored"}), encoding="utf-8")
    clean_env.setenv("STICKER_CONFIG", str(cfg))
    clean_env.setenv("STICKER_MINE_DIR", str(tmp_path / "from_env"))
    s = mod.load_settings()
    assert s["library"] == tmp_path / "from_cfg" and s["mine"] == tmp_path / "from_env"
    assert s["noto"] == tmp_path / "home" / "noto" and s["thumbs"] == tmp_path / "home" / "thumbs"
    assert s["webhook_url"] == "https://example.com/hook" and s["webhook_header"] == "Authorization"
    assert "must-be-ignored" not in json.dumps({k: str(v) for k, v in s.items()})
    clean_env.setenv("STICKER_WEBHOOK_URL", "https://example.org/x")
    assert mod.load_settings()["webhook_url"] == "https://example.org/x"
    clean_env.delenv("STICKER_HOME")
    clean_env.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert mod.load_settings()["state"] == tmp_path / "xdg" / "yelin-sticker-mcp" / "state"
    cfg.write_text("{oops", encoding="utf-8")
    with pytest.raises(mod.StickerError, match="not valid JSON"):
        mod.load_settings()


def test_find_library_noto_and_mine_ranking(mod, tmp_path):
    lib = mod.LIBRARY
    img(lib / "01_开心" / "抱抱小猫.gif", frames=3)
    img(lib / "生气" / "哼.png")
    img(lib / "安全" / "安全第一.png")
    img(lib / ".hidden" / "抱抱.png")
    add_noto(mod)
    rows = mod.search("抱抱", 10)
    assert {r["kind"] for r in rows} == {"library", "noto"}
    assert any(r["cat"] == "开心" and r["name"] == "抱抱小猫" for r in rows)
    assert all(".hidden" not in r["path"] for r in mod.load_index()["items"])
    assert mod.search("hug", 5)[0]["kind"] == "noto"

    mod.sticker_save(str(img(tmp_path / "from_chat.png", "blue")), "抱抱 撒娇")
    rows = mod.search("抱抱", 10)
    assert rows[0]["kind"] == "mine" and rows[0]["cat"] == "自己的"

    # "晚安" shares only the single character 安 with "安全": not a match
    assert mod.search("晚安") == []
    img(lib / "晚安" / "晚安月亮.png")
    assert [r["name"] for r in mod.search("晚安")] == ["晚安月亮"]

    res = mod.sticker_find("抱抱", 3)
    assert "id=" in res["content"][0]["text"] and res["content"][1]["type"] == "image"
    assert "没找到" in mod.sticker_find("完全不存在的东西")["content"][0]["text"]


class FakeNet:
    """Replaces only the bottom http/https handlers, so urllib's own opener chain (redirect handling included)
    really runs, but no socket is ever opened. Every request that reaches the "wire" is recorded."""

    def __init__(self):
        self.calls, self.replies = [], []

    def reply(self, code, location=""):
        self.replies.append((code, location))

    def handle(self, req):
        self.calls.append({"url": req.full_url, "method": req.get_method(), "headers": dict(req.header_items()),
                           "body": req.data})
        assert self.replies, f"unexpected request to {req.full_url}"
        code, location = self.replies.pop(0)
        hdrs = http.client.HTTPMessage()
        if location:
            hdrs["Location"] = location
        resp = urllib.response.addinfourl(io.BytesIO(b""), hdrs, req.full_url, code)
        resp.msg = http.client.responses.get(code, "")
        return resp


@pytest.fixture()
def net(monkeypatch):
    fake = FakeNet()

    def wire(handler, req):
        return fake.handle(req)
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", wire)
    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", wire)
    return fake


def webhook_mod(mod, clean_env, url, header="", allow_http=""):
    clean_env.setenv("STICKER_WEBHOOK_URL", url)
    clean_env.setenv("STICKER_WEBHOOK_TOKEN", "t0k-fake")
    for k, v in (("STICKER_WEBHOOK_HEADER", header), ("STICKER_WEBHOOK_ALLOW_HTTP", allow_http)):
        if v:
            clean_env.setenv(k, v)
        else:
            clean_env.delenv(k, raising=False)
    m = importlib.reload(mod)
    img(m.LIBRARY / "开心" / "比心.png")
    return m, m.search("比心")[0]


def test_send_default_returns_path_and_thumb_without_network(mod, net):
    img(mod.LIBRARY / "开心" / "转圈圈.gif", frames=2)
    it = mod.search("转圈圈")[0]
    res = mod.sticker_send(it["id"], "转起来")
    assert net.calls == []
    text = res["content"][0]["text"]
    thumb = mod.THUMBS / f"{it['id']}.webp"
    assert it["path"] in text and str(thumb) in text and "转起来" in text
    assert thumb.is_file() and max(Image.open(thumb).size) <= 160
    assert res["content"][1]["mimeType"] == "image/gif"  # the sticker itself, still a GIF, not the still preview
    assert "原图附在下面" in text
    assert base64.b64decode(res["content"][1]["data"]) == Path(it["path"]).read_bytes()
    row = json.loads((mod.STATE / "sent.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert row["posted"] is False and row["id"] == it["id"]
    with pytest.raises(mod.StickerError, match="找不到"):
        mod.sticker_send("nope")


def test_send_default_falls_back_to_the_preview_when_the_sticker_is_too_big(mod, net, monkeypatch):
    img(mod.LIBRARY / "开心" / "大图.png")
    it = mod.search("大图")[0]
    monkeypatch.setattr(mod, "ORIGINAL_MAX", 10)
    res = mod.sticker_send(it["id"])
    assert res["content"][1]["mimeType"] == "image/jpeg" and net.calls == []
    text = res["content"][0]["text"]
    assert "第一帧静态预览" in text and "原图附在下面" not in text


def test_send_webhook(mod, clean_env, net):
    m, it = webhook_mod(mod, clean_env, "https://example.com/hook")
    path = Path(it["path"])
    net.reply(204)
    res = m.sticker_send(it["id"], "给你")
    assert "HTTP 204" in res["content"][0]["text"]
    seen = net.calls[-1]
    assert seen["url"] == "https://example.com/hook" and seen["method"] == "POST"
    assert seen["headers"]["Authorization"] == "Bearer t0k-fake"
    body = json.loads(seen["body"])
    assert body["id"] == it["id"] and body["path"] == str(path) and body["text"] == "给你" and body["thumb"]
    assert "data" not in body
    assert res["content"][1]["mimeType"] == "image/jpeg"  # the page already got the sticker; only a preview here

    clean_env.setenv("STICKER_WEBHOOK_EMBED", "1")
    m, it = webhook_mod(m, clean_env, "https://example.com/hook", header="X-Api-Key")
    net.reply(200)
    m.sticker_send(it["id"])
    seen = net.calls[-1]
    assert seen["headers"]["X-api-key"] == "t0k-fake" and "Authorization" not in seen["headers"]
    body = json.loads(seen["body"])
    assert base64.b64decode(body["data"]) == path.read_bytes() and body["mime"] == "image/png"

    net.reply(500)
    with pytest.raises(m.StickerError, match="HTTP 500"):
        m.sticker_send(it["id"])
    assert len(net.calls) == 3

    for bad in ("ftp://example.com/x", "file:///etc/hosts", "https:///no-host"):
        m, it = webhook_mod(m, clean_env, bad)
        with pytest.raises(m.StickerError, match="https://"):
            m.sticker_send(it["id"])
    assert len(net.calls) == 3


@pytest.mark.parametrize("header", ["Authorization", "X-Api-Key"])
@pytest.mark.parametrize("target", ["https://elsewhere.example.net/sink",   # cross-origin
                                    "http://example.com/hook",              # https -> http downgrade, same host
                                    "http://elsewhere.example.net/sink"])   # both
@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_webhook_redirect_is_not_followed_and_token_stays(mod, clean_env, net, header, target, code):
    m, it = webhook_mod(mod, clean_env, "https://example.com/hook", header=header)
    net.reply(code, target)
    with pytest.raises(m.StickerError, match=f"重定向 HTTP {code}"):
        m.sticker_send(it["id"])
    assert [c["url"] for c in net.calls] == ["https://example.com/hook"]   # the Location was never requested
    assert any("t0k-fake" in v for v in net.calls[0]["headers"].values())   # token went to the configured URL only
    assert not (m.STATE / "sent.jsonl").exists()                            # a redirect is a failure, not a send


def test_fake_net_would_catch_a_followed_redirect(net):
    """Control for the test above: with urllib's default opener the same fake wire does see the token leave."""
    net.reply(302, "http://elsewhere.example.net/sink")
    net.reply(200)
    req = urllib.request.Request("https://example.com/hook", data=b"{}", method="POST",
                                 headers={"Authorization": "Bearer t0k-fake", "X-Api-Key": "t0k-fake"})
    with urllib.request.build_opener().open(req, timeout=1):
        pass
    leaked = net.calls[1]
    assert leaked["url"] == "http://elsewhere.example.net/sink"
    assert leaked["headers"]["Authorization"] == "Bearer t0k-fake" and leaked["headers"]["X-api-key"] == "t0k-fake"


def test_webhook_http_needs_explicit_opt_in(mod, clean_env, net, tmp_path):
    m, it = webhook_mod(mod, clean_env, "http://example.com/hook")
    with pytest.raises(m.StickerError, match="STICKER_WEBHOOK_ALLOW_HTTP"):
        m.sticker_send(it["id"])
    assert net.calls == []

    m, it = webhook_mod(m, clean_env, "http://example.com/hook", allow_http="1")
    net.reply(204)
    assert "HTTP 204" in m.sticker_send(it["id"])["content"][0]["text"]
    assert net.calls[-1]["url"] == "http://example.com/hook"
    net.reply(302, "http://elsewhere.example.net/sink")   # opting into http does not turn redirects back on
    with pytest.raises(m.StickerError, match="重定向"):
        m.sticker_send(it["id"])
    assert [c["url"] for c in net.calls] == ["http://example.com/hook"] * 2

    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"webhook_allow_http": True}), encoding="utf-8")
    clean_env.setenv("STICKER_CONFIG", str(cfg))
    m, it = webhook_mod(m, clean_env, "http://example.com/hook")
    assert m.CFG["webhook_allow_http"] is True


def test_import_dedupe_and_safe_name(mod):
    a = mod.mine_import(png((255, 0, 0)), "../../etc/\x00passwd.png")
    assert not a["dup"] and a["fname"].endswith(".png") and Path(a["path"]).parent == mod.MINE
    meta = tags(mod)[a["fname"]]
    assert meta["tags"] == "" and "/" not in meta["src"] and "\x00" not in meta["src"] and "passwd.png" in meta["src"]
    b = mod.mine_import(png((255, 0, 0)), "again.jpg")
    assert b["dup"] and b["id"] == a["id"]
    assert sorted(p.name for p in mod.MINE.iterdir()) == sorted([a["fname"], "tags.json"])
    with pytest.raises(mod.StickerError):
        mod.mine_import(b"hello", "x.png")
    with pytest.raises(mod.StickerError, match="HEIC"):
        mod.mine_import(b"\x00\x00\x00\x18ftypheic" + b"\x00" * 20, "IMG_1.HEIC")
    assert mod.sniff_ext(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == ".webp"
    assert mod.sniff_ext(b"GIF89a....") == ".gif" and mod.sniff_ext(b"\xff\xd8\xff\xe0") == ".jpg"


def test_untagged_not_searchable_and_drop(mod):
    a = mod.mine_import(png((0, 255, 0)), "a.png")
    assert all(r["id"] != a["id"] for r in mod.search("自己的", 30))
    assert mod.mine_drop(a["fname"]) and a["fname"] not in tags(mod) and not Path(a["path"]).exists()


def test_sheet_and_batch_tag(mod):
    ids = [mod.mine_import(png((i * 20, 100, 200 - i * 20)), f"{i}.png")["id"] for i in range(8)]
    res = mod.sticker_untagged(36)
    text = res["content"][0]["text"]
    sheet = mod.STATE / "untagged_sheet.png"
    assert str(sheet) in text and sheet.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert res["content"][1]["mimeType"] == "image/jpeg"
    from_sheet = json.loads((mod.STATE / "untagged_sheet.json").read_text(encoding="utf-8"))["map"]
    assert from_sheet == {str(i + 1): sid for i, sid in enumerate(ids)}  # numbered in import order
    assert "1 → " + ids[0] in text
    out = mod.sticker_tag(batch="1 抱抱 撒娇\n#2: 晚安，困了\n3号 想你\n" + ids[3] + " 亲亲\n99 不存在")
    msg = out["content"][0]["text"]
    assert "起好名 4 张" in msg and "99(找不到)" in msg and "还剩 4 张待起名" in msg
    by_id = {mod._sid("mine", k): v["tags"] for k, v in tags(mod).items()}
    assert by_id[ids[0]] == "抱抱 撒娇" and by_id[ids[1]] == "晚安 困了" and by_id[ids[2]] == "想你" and by_id[ids[3]] == "亲亲"
    mod.sticker_tag(ids[4], "得意")
    assert {mod._sid("mine", k): v["tags"] for k, v in tags(mod).items()}[ids[4]] == "得意"
    with pytest.raises(mod.StickerError):
        mod.sticker_tag(ids[5], "  ")
    found = mod.search("抱抱", 5)
    assert found and found[0]["id"] == ids[0]
    before = (mod.STATE / "untagged_sheet.json").read_text(encoding="utf-8")
    res2 = mod.sticker_untagged()
    assert "待起名一共 3 张" in res2["content"][0]["text"]
    assert before != (mod.STATE / "untagged_sheet.json").read_text(encoding="utf-8")


def test_save_reuses_imported_copy(mod, tmp_path):
    a = mod.mine_import(png((9, 9, 9)), "x.png")
    src = tmp_path / "from_chat.jpeg"
    src.write_bytes(png((9, 9, 9)))
    mod.sticker_save(str(src), "无语")
    t = tags(mod)
    assert list(t) == [a["fname"]] and t[a["fname"]]["tags"] == "无语"
    assert mod.sticker_untagged()["content"][0]["text"] == "自己的库里没有待起名的图了。"
    with pytest.raises(mod.StickerError, match="不是图片"):
        (tmp_path / "note.png").write_text("hi")
        mod.sticker_save(str(tmp_path / "note.png"), "x")


def test_cli_import_folder(mod, tmp_path, capsys):
    album = tmp_path / "album"
    img(album / "a.png", "green")
    img(album / "sub" / "b.gif", "blue", frames=2)
    (album / "a_copy.png").write_bytes((album / "a.png").read_bytes())
    (album / "broken.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"not really a png")
    (album / "IMG_2.heic").write_bytes(b"\x00\x00\x00\x18ftypheic" + b"\x00" * 20)
    (album / "readme.txt").write_text("ignored")
    assert mod.import_paths([str(album)]) == 0
    assert "imported 2, duplicates 1, skipped 2" in capsys.readouterr().out
    t = tags(mod)
    assert len(t) == 2 and all(v["tags"] == "" for v in t.values())
    assert all((mod.THUMBS / f"{mod._sid('mine', k)}.webp").is_file() for k in t)


def test_stdio_server_end_to_end(mod):
    pytest.importorskip("mcp")
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    img(mod.LIBRARY / "开心" / "抱抱熊.png")

    async def run():
        params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "sticker_mcp.py")], env=dict(os.environ))
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                tools = (await s.list_tools()).tools
                found = await s.call_tool("sticker_find", {"want": "抱抱"})
                missing = await s.call_tool("sticker_send", {"id": "nope"})
                return tools, found, missing

    tools, found, missing = anyio.run(run)
    assert {t.name for t in tools} == {"sticker_find", "sticker_send", "sticker_save", "sticker_untagged", "sticker_tag"}
    send = next(t for t in tools if t.name == "sticker_send")
    assert send.inputSchema["required"] == ["id"]
    assert not found.isError and "抱抱熊" in found.content[0].text and found.content[1].type == "image"
    assert missing.isError
