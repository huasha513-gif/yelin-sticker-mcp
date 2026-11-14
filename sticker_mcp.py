#!/usr/bin/env python3
"""yelin-sticker-mcp: a stdio MCP server that lets an assistant find and send stickers by meaning.

Tools:
  sticker_find(want, n?)    BM25 over category + name (+ keywords); CJK single chars and two-char words.
                            Your own library ranks first. Returns id / category / name / path + previews.
  sticker_send(id, text?)   By default returns the path and the sticker itself (PNG/GIF/JPEG/WEBP up to 3 MiB,
                            otherwise a still first-frame preview) in the result.
                            POSTs to STICKER_WEBHOOK_URL only when that is configured
                            (https only, redirects are never followed).
  sticker_save(path, tags)  Copy an image into your own library with tags (deduplicated by content hash).
  sticker_untagged(n?)      Numbered 6x6 contact sheet of imported images that have no tags yet.
  sticker_tag(id|batch)     Tag images by id or by the number on the latest contact sheet.

CLI:
  python3 sticker_mcp.py                 run the stdio MCP server
  python3 sticker_mcp.py import PATH...  import image files / folders into your own library (untagged)
  python3 sticker_mcp.py paths           print the resolved directories
"""
import base64
import hashlib
import io
import json
import math
import mimetypes
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows has no flock; the lock below degrades to a no-op there
    fcntl = None

APP = "yelin-sticker-mcp"
VERSION = "0.1.0"
IMG_EXT = {".gif", ".jpg", ".jpeg", ".png", ".webp"}
INDEX_VER = 1
MINE_BONUS = 1.5
MINE_CAT = "自己的"
NOTO_PREFIX = "动态·"
ROOT_CAT = "未分类"
THUMBS_IN_FIND = 4
SHEET_MAX = 36


class StickerError(Exception):
    pass


def _home_dir(var: str, fallback: str) -> Path:
    return Path(os.environ.get(var) or Path.home() / fallback)


def config_path() -> Path:
    p = os.environ.get("STICKER_CONFIG") or _home_dir("XDG_CONFIG_HOME", ".config") / APP / "config.json"
    return Path(p).expanduser()


def load_settings() -> dict:
    """Environment variables win over the JSON config file, which wins over the defaults.
    The webhook token is read from the environment only, never from the config file."""
    path = config_path()
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        cfg = {}
    except ValueError as e:
        raise StickerError(f"config file is not valid JSON: {path}: {e}") from e

    def pick(env: str, key: str, default: Path) -> Path:
        v = os.environ.get(env) or cfg.get(key)
        return Path(v).expanduser() if v else default

    def flag(env: str, key: str) -> bool:
        return (os.environ.get(env) or str(cfg.get(key, ""))).strip().lower() in ("1", "true", "yes", "on")

    home = pick("STICKER_HOME", "home", _home_dir("XDG_DATA_HOME", ".local/share") / APP)
    return {
        "config": path,
        "home": home,
        "library": pick("STICKER_LIBRARY_DIR", "library_dir", home / "library"),
        "mine": pick("STICKER_MINE_DIR", "mine_dir", home / "mine"),
        "noto": pick("STICKER_NOTO_DIR", "noto_dir", home / "noto"),
        "thumbs": pick("STICKER_THUMBS_DIR", "thumbs_dir", home / "thumbs"),
        "state": pick("STICKER_STATE_DIR", "state_dir", home / "state"),
        "webhook_url": (os.environ.get("STICKER_WEBHOOK_URL") or cfg.get("webhook_url") or "").strip(),
        "webhook_header": (os.environ.get("STICKER_WEBHOOK_HEADER") or cfg.get("webhook_header") or "Authorization").strip(),
        "webhook_embed": flag("STICKER_WEBHOOK_EMBED", "webhook_embed"),
        "webhook_allow_http": flag("STICKER_WEBHOOK_ALLOW_HTTP", "webhook_allow_http"),
    }


CFG = load_settings()
LIBRARY, MINE, NOTO, THUMBS, STATE = (CFG[k] for k in ("library", "mine", "noto", "thumbs", "state"))


def _text(s: str) -> dict:
    return {"content": [{"type": "text", "text": s}]}


def _now() -> str:
    return datetime.now().astimezone().isoformat()


# ---- index & search ----

CJK = re.compile(r"[一-鿿]+")
WORD = re.compile(r"[A-Za-z][A-Za-z0-9]{1,}|\d{2,}")


def terms(text: str) -> list:
    """CJK runs become single characters plus every two-character word; latin words are lowercased."""
    out = []
    for run in CJK.findall(text):
        out.extend(run)
        out.extend(run[i:i + 2] for i in range(len(run) - 1))
    out.extend(w.lower() for w in WORD.findall(text))
    return out


def _weight(t: str) -> float:
    return 0.3 if len(t) == 1 and CJK.fullmatch(t) else 1.0


def _category(dirname: str) -> str:
    s = re.sub(r"^\d+[\s._-]*", "", dirname)
    return s.replace("_", " ").strip() or dirname


def _sid(kind: str, rel: str) -> str:
    return kind[0] + hashlib.sha1(rel.encode("utf-8")).hexdigest()[:9]


def _mine_tags() -> dict:
    try:
        return json.loads((MINE / "tags.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


@contextmanager
def _tags_lock():
    """tags.json may be changed by the server and by the import CLI at the same time."""
    STATE.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        yield
        return
    with open(STATE / "mine.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _write_tags(all_tags: dict) -> None:
    tmp = MINE / "tags.json.tmp"
    tmp.write_text(json.dumps(all_tags, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(MINE / "tags.json")


def _norm_tags(tags: str) -> str:
    return " ".join(t for t in re.split(r"[,，、\s]+", tags or "") if t)


def _tree_sig(root: Path):
    if not root.is_dir():
        return None
    out = []
    for d, dirs, _ in os.walk(root):
        dirs[:] = sorted(x for x in dirs if not x.startswith("."))
        out.append(os.stat(d).st_mtime_ns)
    return out


def _file_sig(f: Path):
    try:
        return f.stat().st_mtime_ns
    except OSError:
        return None


def _sig() -> list:
    return [INDEX_VER, str(LIBRARY), str(MINE), str(NOTO), _tree_sig(LIBRARY),
            _file_sig(MINE / "tags.json"), _file_sig(NOTO / "catalog.json")]


def _library_items() -> list:
    """Any folder tree of images: the top-level folder is the category, the file name is the description."""
    items = []
    if not LIBRARY.is_dir():
        return items
    for f in sorted(LIBRARY.rglob("*")):
        rel = f.relative_to(LIBRARY)
        if f.suffix.lower() not in IMG_EXT or any(p.startswith(".") for p in rel.parts) or not f.is_file():
            continue
        cat = _category(rel.parts[0]) if len(rel.parts) > 1 else ROOT_CAT
        items.append({"id": _sid("library", rel.as_posix()), "kind": "library", "cat": cat, "name": f.stem,
                      "kw": " ".join(_category(p) for p in rel.parts[1:-1]), "path": str(f)})
    return items


def _noto_items() -> list:
    try:
        rows = json.loads((NOTO / "catalog.json").read_text(encoding="utf-8")).get("items", [])
    except (OSError, ValueError):
        rows = []
    items = []
    for r in rows:
        f = NOTO / r["file"]
        if f.is_file():
            items.append({"id": _sid("noto", r["cp"]), "kind": "noto", "cat": NOTO_PREFIX + r["cat"],
                          "name": r["name"], "kw": " ".join(r.get("kw", []) + r.get("en", [])),
                          "char": r.get("char", ""), "pop": r.get("pop", 0), "path": str(f)})
    return items


def _mine_items() -> list:
    return [{"id": _sid("mine", fname), "kind": "mine", "cat": MINE_CAT, "name": meta.get("tags", ""),
             "path": str(MINE / fname)}
            for fname, meta in _mine_tags().items() if (MINE / fname).is_file()]


def build_index() -> dict:
    return {"sig": _sig(), "items": _library_items() + _noto_items() + _mine_items()}


def load_index() -> dict:
    cache = STATE / "index.json"
    sig = json.loads(json.dumps(_sig()))
    try:
        idx = json.loads(cache.read_text(encoding="utf-8"))
        if idx.get("sig") == sig:
            return idx
    except (OSError, ValueError):
        pass
    idx = build_index()
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_suffix(".tmp")
    tmp.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
    tmp.replace(cache)
    return idx


def search(want: str, n: int = 8) -> list:
    """BM25 over "category name keywords". An exact name match ranks highest, a name/keyword containing
    the query word next; your own library is boosted. Sharing only single CJK characters with a
    multi-character query ("晚安" vs "安全") does not count as a match."""
    items = load_index()["items"]
    want = (want or "").strip()
    q = set(terms(want))
    if not q or not items:
        return []
    docs = [Counter(terms(f"{it['cat']} {it['name']} {it.get('kw', '')}")) for it in items]
    N = len(docs)
    avg = sum(sum(c.values()) for c in docs) / N or 1.0
    df = Counter(t for c in docs for t in q if t in c)
    idf = {t: math.log(1 + (N - df[t] + 0.5) / (df[t] + 0.5)) for t in q if df[t]}
    words = [w for w in re.split(r"[\s,，、]+", want) if w]
    multi = any(len(t) > 1 for t in q)
    found = []
    for it, c in zip(items, docs):
        if it["kind"] == "mine" and not it["name"].strip():
            continue  # imported but not tagged yet
        hit = [t for t in idf if t in c]
        if not hit:
            continue
        dl = sum(c.values())
        s = sum(_weight(t) * idf[t] * c[t] * 2.2 / (c[t] + 1.2 * (0.25 + 0.75 * dl / avg)) for t in hit)
        if multi and not any(len(t) > 1 for t in hit):
            continue
        name_kw = f"{it['name']} {it.get('kw', '')}"
        if any(w == it["name"] for w in words):
            s += 100
        elif any(w in name_kw for w in words):
            s += 50
        if it["kind"] == "mine":
            s *= MINE_BONUS
        else:
            s += min(it.get("pop", 0), 1000) / 1000.0
        found.append((s, it))
    found.sort(key=lambda x: -x[0])
    return [dict(it, score=round(s, 2)) for s, it in found[:max(1, min(int(n or 8), 30))]]


# ---- previews & thumbnails ----

ORIGINAL_MAX = 3 * 1024 * 1024  # this project's conservative cap; bigger stickers fall back to the still preview
IMAGE_MIME = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"),
              (b"\xff\xd8\xff", "image/jpeg"))


def _original(path: str):
    """The sticker file itself, unchanged (a GIF stays a GIF), so a chat client that shows images from tool results
    shows the real sticker. None when it is too big or not a PNG / GIF / JPEG / WEBP."""
    try:
        with open(path, "rb") as f:
            data = f.read(ORIGINAL_MAX + 1)
    except OSError:
        return None
    if len(data) > ORIGINAL_MAX:
        return None
    mime = next((m for sig, m in IMAGE_MIME if data.startswith(sig)), None)
    if not mime and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    if not mime:
        return None
    return {"type": "image", "data": base64.b64encode(data).decode(), "mimeType": mime}


def _preview(path: str, size: int = 160):
    """Inline JPEG preview of the first frame, for the assistant to look at."""
    try:
        from PIL import Image
        with Image.open(path) as im:
            im.seek(0)
            im = im.convert("RGBA")
        im.thumbnail((size, size))
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[3])
        buf = io.BytesIO()
        bg.save(buf, "JPEG", quality=75)
        return {"type": "image", "data": base64.b64encode(buf.getvalue()).decode(), "mimeType": "image/jpeg"}
    except Exception:  # noqa: BLE001  a broken preview must not break the result
        return None


def thumb_file(it: dict):
    """Cached 160px webp in the thumbnails directory (first frame for animations)."""
    from make_thumbs import make, stale
    src, dst = Path(it["path"]), THUMBS / f"{it['id']}.webp"
    try:
        if stale(src, dst):
            make(src, dst)
        return dst
    except Exception:  # noqa: BLE001
        return None


# ---- tools ----

def sticker_find(want: str, n: int = 8) -> dict:
    rows = search(want, n)
    if not rows:
        return _text(f"没找到跟「{want}」对得上的表情, 换个说法试试(更具体的情绪或动作)。")
    lines = [f"{i + 1}. id={r['id']} ·〔{r['cat']}〕{r.get('char', '')}{r['name']} · {r['path']}"
             for i, r in enumerate(rows)]
    out = _text(f"「{want}」的候选(前 {min(THUMBS_IN_FIND, len(rows))} 张附缩图, 动图只显示第一帧):\n" + "\n".join(lines))
    for r in rows[:THUMBS_IN_FIND]:
        p = _preview(r["path"])
        if p:
            out["content"].append(p)
    return out


def _find_id(sid: str) -> dict:
    for it in load_index()["items"]:
        if it["id"] == sid:
            return it
    raise StickerError(f"找不到 id={sid}, 先用 sticker_find 找")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a webhook redirect. urllib's default handler copies every header, including the token,
    to whatever the Location points at: another host, or plain http. Here any 3xx ends as an HTTPError."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _check_webhook_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ("https", "http") or not parts.hostname:
        raise StickerError("STICKER_WEBHOOK_URL 必须是 https:// 地址")
    if scheme == "http" and not CFG["webhook_allow_http"]:
        raise StickerError("STICKER_WEBHOOK_URL 必须是 https:// 地址; "
                           "只在本机调试时设 STICKER_WEBHOOK_ALLOW_HTTP=1 才放行 http://")


def _post_webhook(url: str, payload: dict) -> int:
    _check_webhook_url(url)
    headers = {"Content-Type": "application/json", "User-Agent": f"{APP}/{VERSION}"}
    tok = os.environ.get("STICKER_WEBHOOK_TOKEN", "").strip()
    if tok:
        h = CFG["webhook_header"]
        headers[h] = f"Bearer {tok}" if h.lower() == "authorization" else tok
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 headers=headers, method="POST")
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=15) as resp:
            status = resp.status
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            raise StickerError(f"webhook 返回重定向 HTTP {e.code}, 不跟随(令牌不会被带到别的地址); "
                               "请把 STICKER_WEBHOOK_URL 直接填成最终地址") from e
        raise StickerError(f"webhook 没收下: HTTP {e.code}") from e
    except urllib.error.URLError as e:
        raise StickerError(f"webhook 连不上: {e.reason}") from e
    if not 200 <= status < 300:
        raise StickerError(f"webhook 没收下: HTTP {status}")
    return status


def _log(row: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "sent.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def sticker_send(sid: str, text: str = "") -> dict:
    it = _find_id((sid or "").strip())
    text = (text or "").strip()
    thumb = thumb_file(it)
    row = {"event": "sticker", "ts": _now(), "id": it["id"], "kind": it["kind"], "category": it["cat"],
           "name": it["name"], "char": it.get("char", ""), "path": it["path"],
           "thumb": str(thumb) if thumb else "", "text": text}
    url = CFG["webhook_url"]
    if url:
        payload = dict(row)
        if CFG["webhook_embed"]:
            payload["mime"] = mimetypes.guess_type(it["path"])[0] or "application/octet-stream"
            payload["data"] = base64.b64encode(Path(it["path"]).read_bytes()).decode()
        status = _post_webhook(url, payload)
        img = _preview(it["path"])
        _log(dict(row, posted=True))
        out = _text(f"已发到 webhook(HTTP {status}):〔{it['cat']}〕{it.get('char', '')}{it['name']}\n图片: {it['path']}"
                    + (f"\n一起说的话: {text}" if text else ""))
    else:
        _log(dict(row, posted=False))
        img = _original(it["path"])
        if img:
            shown = "原图附在下面, 能显示工具结果图片的聊天客户端会显示它"
        else:
            img = _preview(it["path"])
            shown = ("附的是第一帧静态预览(原图超过 3 MiB、不是 PNG/GIF/JPEG/WEBP 或读不了)" if img
                     else "没能附上图片(文件读不了)")
        out = _text(f"挑好了(没配置 webhook, 没往任何地方发)。{shown}; 也可以把路径交给别的工具去发:\n"
                    f"图片: {it['path']}\n缩略图: {row['thumb'] or '(没做出来)'}"
                    + (f"\n一起说的话: {text}" if text else ""))
    if img:
        out["content"].append(img)
    return out


MAGIC = ((b"\x89PNG\r\n\x1a\n", ".png"), (b"\xff\xd8\xff", ".jpg"), (b"GIF87a", ".gif"), (b"GIF89a", ".gif"))


def sniff_ext(data: bytes) -> str:
    """Decide the format from the file header, not from the file name."""
    for sig, ext in MAGIC:
        if data.startswith(sig):
            return ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[4:8] == b"ftyp":
        raise StickerError("这张是 HEIC 格式, 收不了; 存成 JPG/PNG 再导")
    raise StickerError("不是图片(只收 PNG/JPG/GIF/WEBP)")


def safe_name(name: str) -> str:
    """The original file name is only recorded as provenance, never used as a path."""
    base = re.split(r"[\\/]", name or "")[-1]
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip().lstrip(".").strip()
    return base[:80] or "图片"


def _store(data: bytes, ext: str, all_tags: dict):
    """Files are stored as <first 12 hex of sha1><ext>; returns (fname, existed_in_tags)."""
    digest = hashlib.sha1(data).hexdigest()[:12]
    old = next((k for k in all_tags if Path(k).stem == digest and (MINE / k).is_file()), None)
    if old:
        return old, True
    fname = digest + ext
    dst = MINE / fname
    if not dst.exists():
        part = MINE / f".{fname}.part"
        part.write_bytes(data)
        part.replace(dst)
    return fname, False


def sticker_save(path: str, tags: str) -> dict:
    src = Path(path).expanduser()
    if not src.is_file():
        raise StickerError(f"找不到这个文件: {src}")
    data = src.read_bytes()
    ext = sniff_ext(data)
    tags = _norm_tags(tags)
    if not tags:
        raise StickerError("标签是空的: 先看图, 写下它在表达什么")
    MINE.mkdir(parents=True, exist_ok=True)
    with _tags_lock():
        all_tags = _mine_tags()
        fname, _ = _store(data, ext, all_tags)
        all_tags[fname] = {"tags": tags, "ts": _now(), "src": str(src)}
        _write_tags(all_tags)
    return _text(f"收进自己的表情库了: id={_sid('mine', fname)} · {tags}")


def mine_import(data: bytes, filename: str = "") -> dict:
    """Same storage as sticker_save, but with empty tags (to be named later from the contact sheet)."""
    ext = sniff_ext(data)
    MINE.mkdir(parents=True, exist_ok=True)
    with _tags_lock():
        all_tags = _mine_tags()
        fname, dup = _store(data, ext, all_tags)
        if not dup:
            all_tags[fname] = {"tags": "", "ts": _now(), "src": "导入: " + safe_name(filename)}
            _write_tags(all_tags)
    return {"id": _sid("mine", fname), "fname": fname, "path": str(MINE / fname), "dup": dup}


def mine_drop(fname: str) -> bool:
    """Undo an import that turned out unreadable. Only untagged entries are removed."""
    with _tags_lock():
        all_tags = _mine_tags()
        meta = all_tags.get(fname)
        if meta is None or (meta.get("tags") or "").strip():
            return False
        del all_tags[fname]
        _write_tags(all_tags)
        (MINE / fname).unlink(missing_ok=True)
    return True


def _untagged() -> list:
    rows = [(k, v) for k, v in _mine_tags().items() if not (v.get("tags") or "").strip() and (MINE / k).is_file()]
    rows.sort(key=lambda kv: kv[1].get("ts", ""))
    return rows


def sticker_untagged(n: int = SHEET_MAX) -> dict:
    from make_thumbs import sheet
    rows = _untagged()
    if not rows:
        return _text("自己的库里没有待起名的图了。")
    pick = rows[:max(1, min(int(n or SHEET_MAX), SHEET_MAX))]
    STATE.mkdir(parents=True, exist_ok=True)
    out = STATE / "untagged_sheet.png"
    for f in (out, out.with_suffix(".jpg")):
        f.unlink(missing_ok=True)
    try:
        sheet(out, [MINE / k for k, _ in pick])
    except Exception as e:  # noqa: BLE001
        raise StickerError(f"总表没拼出来: {e}") from e
    mapping = {str(i + 1): _sid("mine", k) for i, (k, _) in enumerate(pick)}
    (STATE / "untagged_sheet.json").write_text(
        json.dumps({"ts": _now(), "sheet": str(out), "map": mapping}, ensure_ascii=False, indent=1), encoding="utf-8")
    res = _text(f"待起名一共 {len(rows)} 张, 这张总表是最早导进来的 {len(pick)} 张(每格左上角是编号): {out}\n"
                + "\n".join(f"{i} → {sid}" for i, sid in mapping.items())
                + "\n起名: sticker_tag(batch=\"1 抱抱 撒娇\\n2 晚安 困了\") 一行一张, 编号认这张表; 起完再调 sticker_untagged 拼下一张。")
    jpg = out.with_suffix(".jpg")
    if jpg.is_file():
        res["content"].append({"type": "image", "data": base64.b64encode(jpg.read_bytes()).decode(),
                               "mimeType": "image/jpeg"})
    return res


KEY = re.compile(r"[#＃]?\s*(\d{1,3}|m[0-9a-f]{9})\s*号?")
LINE = re.compile(r"^\s*([#＃]?\s*(?:\d{1,3}|m[0-9a-f]{9})\s*号?)\s*[:：.。、,，=→\-]*\s*(.*?)\s*$")


def sticker_tag(sid: str = "", tags: str = "", batch: str = "") -> dict:
    pairs = []
    if (sid or "").strip():
        pairs.append((sid.strip(), tags))
    for line in (batch or "").splitlines():
        if not line.strip():
            continue
        m = LINE.match(line)
        if not m:
            raise StickerError(f"这行认不出编号: {line.strip()}")
        pairs.append((m.group(1), m.group(2)))
    if not pairs:
        raise StickerError("给个 id(或总表编号)和标签; 一批就用 batch, 一行一张")
    try:
        smap = json.loads((STATE / "untagged_sheet.json").read_text(encoding="utf-8")).get("map", {})
    except (OSError, ValueError):
        smap = {}
    done, bad = [], []
    with _tags_lock():
        all_tags = _mine_tags()
        by_id = {_sid("mine", k): k for k in all_tags}
        for raw, t in pairs:
            m = KEY.fullmatch(raw.strip())
            key = m.group(1) if m else raw.strip()
            fname = by_id.get(smap.get(key, "") if key.isdigit() else key)
            t = _norm_tags(t)
            if not fname:
                bad.append(f"{key}(找不到)")
            elif not t:
                bad.append(f"{key}(标签空的)")
            else:
                all_tags[fname]["tags"] = t
                all_tags[fname]["tagged"] = _now()
                done.append(f"{key}→{t}")
        if done:
            _write_tags(all_tags)
    msg = f"起好名 {len(done)} 张" + (": " + "; ".join(done[:40]) if done else "")
    if bad:
        msg += f"\n没起上 {len(bad)} 个: " + ", ".join(bad)
    left = len(_untagged())
    msg += f"\n还剩 {left} 张待起名" + ("(再叫 sticker_untagged 拼下一张表)" if left else "")
    if not done:
        raise StickerError(msg)
    return _text(msg)


# ---- MCP server ----

DESC = {
    "sticker_find": "Find sticker candidates by what you want to express (emotion, action, object), e.g. "
                    "'抱抱', '晚安', '委屈', 'thumbs up'. Returns id, category, name and file path of each candidate, "
                    "with small previews of the first few. Search only, nothing is sent. "
                    "按想表达的意思找表情候选, 只找不发。",
    "sticker_send": "Send a sticker picked with sticker_find, optionally with one line of text. Without a configured "
                    "webhook the result carries the sticker itself (PNG/GIF/JPEG/WEBP up to 3 MiB, otherwise a still "
                    "first-frame preview), which a chat client that shows tool images can show; with "
                    "STICKER_WEBHOOK_URL set it POSTs the sticker there. Use sparingly, don't spam. "
                    "发出挑好的表情; 没配 webhook 时结果里放原图(3 MiB 以内的 PNG/GIF/JPEG/WEBP, 否则放第一帧静态预览)。",
    "sticker_save": "Save an image (a local file path, e.g. a sticker someone sent you) into your own library, with "
                    "tags you write after looking at it. Your own library ranks first in sticker_find. "
                    "把图收进自己的库并写好标签。",
    "sticker_untagged": "Show imported images in your own library that have no tags yet as a numbered 6x6 contact "
                        "sheet (the number is in each cell's top-left corner), plus a number -> id map. Then name "
                        "them in one go with sticker_tag. 把还没起名的图拼成编号总表。",
    "sticker_tag": "Set tags for images in your own library (replaces the old tags). id may be a real id or a number "
                   "from the latest contact sheet. For many at once use batch: one per line, 'number tags', "
                   "e.g. '1 抱抱 撒娇'. 照编号或 id 起名, batch 一行一张。",
}


def build_server():
    from typing import Annotated

    from mcp.server.fastmcp import FastMCP
    from mcp.types import ImageContent, TextContent
    from pydantic import Field

    def conv(res: dict) -> list:
        return [TextContent(type="text", text=c["text"]) if c["type"] == "text"
                else ImageContent(type="image", data=c["data"], mimeType=c["mimeType"]) for c in res["content"]]

    server = FastMCP(APP)

    @server.tool(name="sticker_find", description=DESC["sticker_find"], structured_output=False)
    def _find(want: Annotated[str, Field(description="想表达的意思/情绪/动作, 几个词就行 (meaning, a few words)")],
              n: Annotated[int, Field(description="候选个数 number of candidates (1-30)", ge=1, le=30)] = 8):
        return conv(sticker_find(want, n))

    @server.tool(name="sticker_send", description=DESC["sticker_send"], structured_output=False)
    def _send(id: Annotated[str, Field(description="sticker_find 回的 id")],
              text: Annotated[str, Field(description="随表情一起说的一句话, 可空 (optional line of text)")] = ""):
        return conv(sticker_send(id, text))

    @server.tool(name="sticker_save", description=DESC["sticker_save"], structured_output=False)
    def _save(path: Annotated[str, Field(description="图片本地路径 (local image path)")],
              tags: Annotated[str, Field(description="标签/描述, 空格或逗号分隔, 比如'抱抱 撒娇 小猫'")]):
        return conv(sticker_save(path, tags))

    @server.tool(name="sticker_untagged", description=DESC["sticker_untagged"], structured_output=False)
    def _untag(n: Annotated[int, Field(description="这张表拼几张, 默认也最多 36", ge=1, le=SHEET_MAX)] = SHEET_MAX):
        return conv(sticker_untagged(n))

    @server.tool(name="sticker_tag", description=DESC["sticker_tag"], structured_output=False)
    def _tag(id: Annotated[str, Field(description="图的 id, 或最近一张总表上的编号")] = "",
             tags: Annotated[str, Field(description="标签/描述, 空格或逗号分隔")] = "",
             batch: Annotated[str, Field(description="一行一张: '编号或id 标签…'")] = ""):
        return conv(sticker_tag(id, tags, batch))

    return server


# ---- CLI ----

def import_paths(paths: list) -> int:
    from make_thumbs import make
    files = []
    for p in paths:
        p = Path(p).expanduser()
        if p.is_dir():
            files += sorted(f for f in p.rglob("*") if f.is_file() and f.suffix.lower() in IMG_EXT | {".heic", ".heif"})
        else:
            files.append(p)
    new = dup = bad = 0
    for f in files:
        try:
            r = mine_import(f.read_bytes(), f.name)
        except (OSError, StickerError) as e:
            bad += 1
            print(f"skip {f.name}: {e}", file=sys.stderr)
            continue
        if r["dup"]:
            dup += 1
            continue
        try:
            make(Path(r["path"]), THUMBS / f"{r['id']}.webp")
        except Exception as e:  # noqa: BLE001  unreadable image: undo the import
            mine_drop(r["fname"])
            bad += 1
            print(f"skip {f.name}: cannot open ({type(e).__name__})", file=sys.stderr)
            continue
        new += 1
    print(f"imported {new}, duplicates {dup}, skipped {bad}; untagged now {len(_untagged())} "
          f"(name them with sticker_untagged + sticker_tag)")
    return 0 if new or dup else 1


def main(argv: list) -> int:
    if not argv:
        build_server().run("stdio")
        return 0
    if argv[0] == "import" and len(argv) > 1:
        return import_paths(argv[1:])
    if argv == ["paths"]:
        print(json.dumps({k: str(v) for k, v in CFG.items() if isinstance(v, Path)}, ensure_ascii=False, indent=1))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
