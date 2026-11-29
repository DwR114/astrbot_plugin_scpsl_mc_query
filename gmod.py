"""Garry's Mod（Source 引擎）服务器查询，用于 Rxsend 等 GMod 服务器。

两种数据源：
- A2S（UDP 直连）：地图、游戏模式、人数、延迟。实际发包由 query.query_one 完成，
  这里只负责地址解析与内网过滤。
- BattleMetrics 公共 API（HTTP，api.battlemetrics.com）：A2S 连不通时用。
  按 BattleMetrics 服务器 ID 查询，也可以按名称关键词（如 RXSEND）搜索在线服务器。
  数据由 BattleMetrics 定期抓取，可能比 A2S 直连晚几十秒到几分钟。
  未登录访问有限流（约 60 次/分钟），所以对结果做了很短的缓存（单台 15 秒、搜索 60 秒）。
"""
import asyncio
import ipaddress
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://api.battlemetrics.com"
UA = "astrbot_plugin_scpsl_a2s/1.5 (AstrBot plugin)"
DEFAULT_PORT = 27015
RX_KEYWORD = "RXSEND"
SERVER_TTL = 15.0
SEARCH_TTL = 60.0
_cache: dict = {}

_PREFIX_RE = re.compile(r"^\s*\[[A-Za-z]{2,4}\]\s*")      # [CN] [EU] 这类地区前缀
_QQ_RE = re.compile(r"\s*Q群[:：]?\s*\d+\s*$")             # 名字末尾的 Q群:123456


class GmodError(Exception):
    pass


def _http_get(url: str, timeout: float = 8.0):
    assert url.startswith(BASE + "/"), "只允许请求 api.battlemetrics.com"
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(4 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise GmodError("BattleMetrics 请求过于频繁（被限流），请稍后再试") from e
        if e.code == 404:
            raise GmodError("BattleMetrics 无此 ID") from e
        raise GmodError(f"BattleMetrics 返回 HTTP {e.code}") from e
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
        raise GmodError("无法连接 BattleMetrics") from e
    try:
        return json.loads(body)
    except ValueError as e:
        raise GmodError("BattleMetrics 返回的不是 JSON") from e


async def _get(path: str, params: dict = None, ttl: float = 0.0):
    url = BASE + path + (("?" + urllib.parse.urlencode(params)) if params else "")
    now = time.monotonic()
    hit = _cache.get(url)
    if hit and now - hit[0] < ttl:
        return hit[1]
    data = await asyncio.to_thread(_http_get, url)
    _cache[url] = (now, data)
    if len(_cache) > 64:
        for k in sorted(_cache, key=lambda k: _cache[k][0])[:32]:
            _cache.pop(k, None)
    return data


def _int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _parse(item):
    """BattleMetrics 的一条服务器记录 -> 精简 dict；格式不对返回 None。"""
    if not isinstance(item, dict):
        return None
    a = item.get("attributes")
    if not isinstance(a, dict):
        return None
    det = a.get("details") if isinstance(a.get("details"), dict) else {}
    sid, players = _int(item.get("id")), _int(a.get("players"))
    if sid is None or players is None:
        return None
    ip, port = a.get("ip"), _int(a.get("port"))
    addr = f"{ip}:{port}" if ip and port else str(a.get("address") or "")
    return {
        "id": sid,
        "name": str(a.get("name") or "").strip(),
        "players": players,
        "max_players": _int(a.get("maxPlayers")) or 0,
        "online": a.get("status") == "online",
        "addr": addr,
        "map": str(det.get("map") or "").strip(),
        "mode": str(det.get("gameMode") or "").strip(),
    }


def short_name(name: str) -> str:
    """'[CN] RXSEND Breach 2服 Q群:751285822' -> 'RXSEND Breach 2服'（卡片宽度有限）。"""
    s = _QQ_RE.sub("", _PREFIX_RE.sub("", name or ""))
    return s.strip() or (name or "").strip()


# ---------- BattleMetrics ----------
async def lookup(ids) -> dict:
    """按 BattleMetrics ID 查询若干服务器。返回 {id: 解析结果 dict，或失败原因 str}，不会抛异常。"""
    ids = sorted({int(i) for i in ids})

    async def one(i):
        try:
            data = await _get(f"/servers/{i}", None, SERVER_TTL)
            p = _parse(data.get("data") if isinstance(data, dict) else None)
            return i, p if p else "BattleMetrics 返回格式无法识别"
        except GmodError as e:
            return i, str(e)
        except Exception:  # noqa: BLE001  单台失败不能影响其他服务器
            return i, "BattleMetrics 查询出错"

    return dict(await asyncio.gather(*(one(i) for i in ids)))


async def search(keyword: str = RX_KEYWORD, limit: int = 9, online_only: bool = True) -> list:
    """按名称关键词搜索 GMod 服务器，按在线人数从多到少。"""
    kw = (keyword or "").strip() or RX_KEYWORD
    params = {"filter[game]": "gmod", "filter[search]": kw, "sort": "-players", "page[size]": "50"}
    if online_only:
        params["filter[status]"] = "online"
    data = await _get("/servers", params, SEARCH_TTL)
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise GmodError("BattleMetrics 返回格式无法识别")
    items = [p for p in map(_parse, rows) if p and kw.lower() in p["name"].lower()]
    items.sort(key=lambda p: -p["players"])
    return items[:limit]


def to_result(name: str, sid: int, val) -> dict:
    """lookup/search 的一条结果 -> 与 A2S 结果同结构的 dict（供出图/文字报告使用）。"""
    res = {"name": name, "host": "battlemetrics.com", "port": 0, "ok": False, "kind": "gmod",
           "addr": f"BattleMetrics · ID {sid}"}
    if not isinstance(val, dict):
        res["error"] = str(val or "查询失败")
        return res
    if val.get("addr"):
        res["addr"] = val["addr"]
    if not val["online"]:
        res["error"] = "BattleMetrics 显示离线"
        return res
    res.update(ok=True, players=val["players"], max_players=val["max_players"],
               server_name=val["name"], map=val["map"], mode=val["mode"])
    return res


# ---------- A2S ----------
def resolve(host: str, port: int, check_public: bool = True) -> str:
    """把域名解析成 IPv4 地址（同步，放进线程里调用）。check_public 时拒绝内网/保留地址，
    防止群友拿临时查询去探测机器人所在内网。失败抛 GmodError。"""
    if ":" in host:
        raise GmodError("暂不支持 IPv6 地址")
    try:
        infos = socket.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_DGRAM)
    except socket.gaierror as e:
        raise GmodError("域名解析失败") from e
    if not infos:
        raise GmodError("域名解析失败")
    ip = infos[0][4][0]
    if check_public and not ipaddress.ip_address(ip).is_global:
        raise GmodError("不允许查询内网/保留地址")
    return ip
