"""ops: calling a few external HTTP APIs safely, watching balances, token usage, and the state of your servers.

api_services / api_call   Fixed services only: https, a base URL you configured, the key read from the environment (never
                          from the model), only the "METHOD /path" patterns you allow, writes limited per day and logged.
                          Built in: abuseipdb (check/report IPs) and deepseek (balance). Add more in API_SERVICES_FILE.
api_balance               The balance of every service that defines one, e.g. deepseek.  (deepseek_balance still works.)
                          A background check tells mnemo to message you once when a balance falls below its threshold.
usage_report              mnemo's own token usage and cost, today / yesterday / the last N days (needs GET /v1/usage).
node_status               CPU, memory, disk, load and alerts of the machines your Prometheus knows about (fixed queries).

API_SERVICES_FILE is JSON:
  {"myservice": {"base_url": "https://api.example.com", "key_env": "EXAMPLE_KEY", "header": "Authorization", "prefix": "Bearer ",
                 "query_key": "",                       # or put the key in this query parameter instead of a header
                 "allow": ["GET /v1/*", "POST /v1/things"], "write_daily_limit": 5, "description": "what it is",
                 "balance": {"path": "/v1/balance", "value": "data.balance", "currency": "data.currency", "alert_below": 5}}}
Allow patterns are matched against "METHOD /path" with shell-style wildcards; "*" also matches "/", so "GET /v1/*" covers "/v1/a/b".
Environment: API_ALLOW_HTTP=1 (allow http:// base URLs, for services on your own network), ABUSEIPDB_API_KEY,
ABUSEIPDB_REPORT_DAILY=5, ABUSEIPDB_NEVER_REPORT=comma list of IPs/networks, DEEPSEEK_API_KEY (default: LLM_API_KEY when LLM_BASE_URL is DeepSeek), DEEPSEEK_BASE_URL,
BALANCE_ALERT_BELOW, BALANCE_CHECK_MINUTES=60, BALANCE_CURRENCY, PROM_URL, PROM_USER, PROM_PASS, PROM_HIDE, PROM_ALLOW_HTTP, PROM_TIMEOUT,
USAGE_TZ (day boundary for usage_report; default SCHEDULE_TZ, then UTC), PRICE_* are read by mnemo itself.
"""
from __future__ import annotations

import base64
import datetime as dt
import fnmatch
import ipaddress
import json
import logging
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

from mnemo_plugin import Result, ToolError, tool
from mnemo_plugin.config import Config
from mnemo_plugin.kit import DailyLimit, JsonStore, background, env, env_bool, env_int, trigger, utcnow
from mnemo_plugin.scheduler import PermanentError, TransientError

log = logging.getLogger("mnemo_plugin.ops")
MAX_RESPONSE = 20000
_AUDIT_MAX = 2 << 20
_audit_lock = threading.Lock()


# ------------------------------------------------------------------------------------------------------ services

def _deepseek_key_env() -> str:
    """DEEPSEEK_API_KEY, or mnemo's own LLM_API_KEY when it already talks to DeepSeek (one .env shared by both containers)."""
    if not env("DEEPSEEK_API_KEY") and "deepseek" in env("LLM_BASE_URL"):
        return "LLM_API_KEY"
    return "DEEPSEEK_API_KEY"


def builtin_services() -> dict:
    return {
        "abuseipdb": {"base_url": "https://api.abuseipdb.com/api/v2", "key_env": "ABUSEIPDB_API_KEY", "header": "Key", "prefix": "",
                      "allow": ["GET /check", "GET /blacklist", "POST /report"], "write_daily_limit": env_int("ABUSEIPDB_REPORT_DAILY", 5),
                      "description": "AbuseIPDB：GET /check?ipAddress=… 查 IP 信誉；POST /report（ip, categories, comment）举报"},
        "deepseek": {"base_url": env("DEEPSEEK_BASE_URL", "https://api.deepseek.com"), "key_env": _deepseek_key_env(), "header": "Authorization",
                     "prefix": "Bearer ", "allow": ["GET /user/balance"], "write_daily_limit": 0, "description": "DeepSeek 账户余额",
                     "balance": {"path": "/user/balance", "value": "balance_infos.0.total_balance", "currency": "balance_infos.0.currency",
                                 "alert_below": float(env("BALANCE_ALERT_BELOW", "0") or 0)}},
    }


def services(cfg: Config) -> dict:
    out = builtin_services()
    p = env("API_SERVICES_FILE")
    if p:
        try:
            custom = json.loads(Path(p).read_text(encoding="utf-8"))
            if isinstance(custom, dict):
                for k, v in custom.items():
                    if isinstance(v, dict) and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", str(k)):
                        out[k] = v
        except (OSError, ValueError) as e:
            log.error("API_SERVICES_FILE unreadable: %s", e)
    ok = {}
    for k, s in out.items():
        base = str(s.get("base_url", "")).rstrip("/")
        if base.startswith("https://") or (base.startswith("http://") and env_bool("API_ALLOW_HTTP")):
            ok[k] = {**s, "base_url": base}
    return ok


def usable(s: dict) -> bool:
    return bool(env(s.get("key_env", ""))) if s.get("key_env") else True


def _off(cfg: Config) -> str | None:
    return None if any(usable(s) for s in services(cfg).values()) else "没有任何服务配置了密钥（如 ABUSEIPDB_API_KEY / DEEPSEEK_API_KEY / API_SERVICES_FILE）"


def _dig(obj, path: str):
    for part in path.split("."):
        try:
            obj = obj[int(part)] if isinstance(obj, list) else obj[part]
        except (KeyError, IndexError, ValueError, TypeError):
            return None
    return obj


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _secrets(s: dict) -> list[str]:
    v = env(s.get("key_env", ""))
    return [v] if v else []


def scrub(text: str, s: dict) -> str:
    for sec in _secrets(s):
        text = text.replace(sec, "***")
    return text


def send(s: dict, method: str, path: str, query: dict | None, body, timeout: int = 20) -> tuple[int, str]:
    url = s["base_url"] + path
    q = dict(query or {})
    headers = {"Accept": "application/json", "User-Agent": "mnemo-plugin-ops"}
    key = env(s.get("key_env", ""))
    if key:
        if s.get("query_key"):
            q[s["query_key"]] = key
        else:
            headers[s.get("header", "Authorization")] = s.get("prefix", "Bearer ") + key
    if q:
        url += "?" + urllib.parse.urlencode(q, doseq=True)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read(MAX_RESPONSE + 1).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(MAX_RESPONSE + 1).decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ToolError(f"请求失败：{getattr(e, 'reason', e)}"[:200]) from None


def _audit(cfg: Config, line: str) -> None:
    p = Path(cfg.data_dir) / "api_audit.log"
    with _audit_lock:
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            if p.exists() and p.stat().st_size > _AUDIT_MAX:
                p.replace(p.with_suffix(".log.1"))
            with open(p, "a", encoding="utf-8") as f:
                f.write(f"{utcnow():%Y-%m-%dT%H:%M:%SZ} {line}\n")
        except OSError:
            pass


def _guard_abuseipdb(method: str, path: str, query: dict, body) -> None:
    if not (method == "POST" and path == "/report"):
        return
    params = {**(query or {}), **(body if isinstance(body, dict) else {})}
    ip = str(params.get("ip", "")).strip()
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        raise ToolError("举报需要有效的 ip") from None
    if not addr.is_global:
        raise ToolError("只能举报公网 IP（不能是内网/本机/保留地址）")
    for n in [x.strip() for x in env("ABUSEIPDB_NEVER_REPORT").split(",") if x.strip()]:
        try:
            if addr in ipaddress.ip_network(n, strict=False):
                raise ToolError(f"{ip} 在 ABUSEIPDB_NEVER_REPORT 名单里，不举报")
        except ValueError:
            continue
    if not str(params.get("categories", "")).strip():
        raise ToolError("举报需要 categories（AbuseIPDB 的分类编号，如 18,22）")


@tool("api_services", "列出可以用 api_call 调用的外部服务、允许的请求和说明。", {"type": "object", "properties": {}}, available=_off)
def api_services(args, ctx):
    rows = []
    for k, s in sorted(services(ctx.config).items()):
        if not usable(s):
            continue
        w = int(s.get("write_daily_limit", 0) or 0)
        rows.append(f"{k}：{s.get('description', '')}\n  允许：{'; '.join(s.get('allow', []))}\n  写操作每天最多 {w} 次" if w else
                    f"{k}：{s.get('description', '')}\n  允许：{'; '.join(s.get('allow', []))}（只读）")
    return Result("\n".join(rows))


@tool("api_call", "调用 api_services 里列出的某个服务的某个允许的接口。密钥由系统附加；写操作（POST 等）有每日次数限制并记录日志。",
      {"type": "object", "properties": {
          "service": {"type": "string"}, "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
          "path": {"type": "string", "description": "以 / 开头，不含查询串"},
          "query": {"type": "object", "description": "查询参数"}, "json": {"type": "object", "description": "JSON 请求体"}},
       "required": ["service", "path"]}, available=_off)
def api_call(args, ctx):
    cfg = ctx.config
    svc = services(cfg).get(args["service"])
    if not svc or not usable(svc):
        raise ToolError("没有这个服务；先 api_services")
    method, path = args.get("method", "GET").upper(), str(args["path"])
    if not path.startswith("/") or any(x in path for x in ("..", "//", "?", "#", "%", "\\", "\r", "\n")):
        raise ToolError("path 必须以 / 开头，不含 .. // ? # %；查询参数放在 query 里")
    if not any(fnmatch.fnmatchcase(f"{method} {path}", pat) for pat in svc.get("allow", [])):
        raise ToolError(f"不允许 {method} {path}；允许的：{'; '.join(svc.get('allow', []))}")
    query, body = args.get("query") or {}, args.get("json")
    if args["service"] == "abuseipdb":
        _guard_abuseipdb(method, path, query, body)
    write = method != "GET"
    if write:
        DailyLimit(JsonStore(Path(cfg.data_dir) / "api_state.json", dict)).take(f"{args['service']}:write", int(svc.get("write_daily_limit", 0) or 0),
                                                                                  f"{args['service']} 今天的写操作次数")
    code, text = send(svc, method, path, query, body)
    text = scrub(text, svc)
    _audit(cfg, f"{args['service']} {method} {path} -> {code}" + (f" {json.dumps(query or body or {}, ensure_ascii=False)[:200]}" if write else ""))
    shown = text[:MAX_RESPONSE] + ("\n……（已截断）" if len(text) > MAX_RESPONSE else "")
    return Result(f"HTTP {code}\n{shown}", notify=f"🔔 已调用 {args['service']} {method} {path}（HTTP {code}）" if write else "")


# ------------------------------------------------------------------------------------------------------ balances

def read_balance(s: dict) -> tuple[float, str]:
    b = s["balance"]
    code, text = send(s, "GET", b["path"], None, None, timeout=15)
    if code != 200:
        raise ToolError(f"HTTP {code}")
    try:
        data = json.loads(text)
        val = float(_dig(data, b["value"]))
    except (ValueError, TypeError):
        raise ToolError("余额响应里找不到数值") from None
    cur = str(_dig(data, b["currency"]) or "") if b.get("currency") else ""
    return val, env("BALANCE_CURRENCY") if env("BALANCE_CURRENCY") and not cur else cur


def _with_balance(cfg: Config) -> dict:
    return {k: s for k, s in services(cfg).items() if s.get("balance") and usable(s)}


def _bal_off(cfg: Config) -> str | None:
    return None if _with_balance(cfg) else "没有带余额接口的服务配置了密钥（DEEPSEEK_API_KEY 或 API_SERVICES_FILE 里的 balance）"


@tool("api_balance", "查询账户余额（DeepSeek 等）。余额低于阈值时系统会自动提醒。", {"type": "object", "properties": {"service": {"type": "string"}}}, available=_bal_off)
def api_balance(args, ctx):
    svcs = _with_balance(ctx.config)
    names = [args["service"]] if args.get("service") else sorted(svcs)
    out = []
    for n in names:
        if n not in svcs:
            raise ToolError(f"{n} 没有余额接口；可用：{', '.join(sorted(svcs))}")
        try:
            v, cur = read_balance(svcs[n])
            out.append(f"{n}：{v:.2f} {cur}".rstrip())
        except ToolError as e:
            out.append(f"{n}：查询失败（{scrub(str(e), svcs[n])}）")
    return Result("\n".join(out))


@tool("deepseek_balance", "查询 DeepSeek 账户余额（等同 api_balance service=deepseek）。", {"type": "object", "properties": {}}, available=_bal_off)
def deepseek_balance(args, ctx):
    return api_balance({"service": "deepseek"}, ctx)


def _watch_on(cfg: Config) -> bool:
    return bool(cfg.mnemo_url and cfg.mnemo_api_key) and any(float(s["balance"].get("alert_below") or 0) > 0 for s in _with_balance(cfg).values())


def check_balances(cfg: Config) -> list[str]:
    """One pass: alert once when a balance crosses below its threshold, re-arm when it recovers. Returns what was sent."""
    store = JsonStore(Path(cfg.data_dir) / "balance_watch.json", dict)
    sent = []
    for name, s in _with_balance(cfg).items():
        limit = float(s["balance"].get("alert_below") or 0)
        if limit <= 0:
            continue
        try:
            v, cur = read_balance(s)
        except ToolError as e:
            log.warning("balance %s: %s", name, scrub(str(e), s))
            continue
        with store.update() as d:
            st = d.setdefault(name, {"alerted": False})
            if v >= limit:
                st["alerted"] = False
            elif not st["alerted"]:
                try:
                    trigger(cfg, f"【余额提醒】{name} 账户余额只剩 {v:.2f} {cur}，低于设定的 {limit:g}。请用你平时的语气简短提醒用户，不要调用工具。", "余额提醒")
                except (TransientError, PermanentError) as e:
                    log.error("balance alert not sent: %s", e)
                    continue
                st["alerted"] = True
                sent.append(name)
    return sent


@background("balance_watch", _watch_on)
def balance_loop(cfg: Config, stop) -> None:
    while not stop.wait(max(1, env_int("BALANCE_CHECK_MINUTES", 60)) * 60):
        try:
            check_balances(cfg)
        except Exception:
            log.exception("balance check failed")


# ------------------------------------------------------------------------------------------------------ usage

KINDS = {"chat": "对话", "maint": "整理记忆", "vision": "看图", "review": "审阅"}


def _usage_off(cfg: Config) -> str | None:
    return None if cfg.mnemo_url and cfg.mnemo_api_key else "MNEMO_URL / MNEMO_API_KEY 未设置"


def fetch_usage(cfg: Config) -> dict:
    req = urllib.request.Request(cfg.mnemo_url + "/v1/usage", headers={"Authorization": "Bearer " + cfg.mnemo_api_key})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read(1 << 20))
    except urllib.error.HTTPError as e:
        raise ToolError("mnemo 没有 /v1/usage（版本太旧？）" if e.code == 404 else f"mnemo 返回 {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise ToolError(f"连不上 mnemo：{getattr(e, 'reason', e)}") from None


def _utz(cfg: Config) -> ZoneInfo:
    try:
        return ZoneInfo(env("USAGE_TZ") or cfg.schedule_tz or env("TZ") or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def snapshot(cfg: Config) -> dict:
    """Records the cumulative totals once per local day (the first look of the day) and returns (store content, current)."""
    cur = fetch_usage(cfg)
    store = JsonStore(Path(cfg.data_dir) / "usage_baseline.json", dict)
    today = dt.datetime.now(_utz(cfg)).date().isoformat()
    with store.update() as d:
        d.setdefault(today, cur.get("kinds", {}))
        for k in sorted(d)[:-40]:
            del d[k]
        base = dict(d)
    return {"base": base, "now": cur, "today": today}


def _delta(a: dict, b: dict) -> dict:
    """b - a per kind (a missing kind counts as zero)."""
    out = {}
    for k, v in b.items():
        z = a.get(k, {})
        diff = {f: v.get(f, 0) - z.get(f, 0) for f in ("calls", "hit", "miss", "out", "reasoning")}
        if "cost" in v:
            diff["cost"] = v["cost"] - z.get("cost", 0)
        if any(diff.values()):
            out[k] = diff
    return out


def _line(k: str, u: dict, cur: str) -> str:
    inp = u["hit"] + u["miss"]
    rate = f"（缓存命中 {100 * u['hit'] / inp:.0f}%）" if inp else ""
    s = f"{KINDS.get(k, k)}：{u['calls']} 次，输入 {inp}{rate}，输出 {u['out']}"
    if u.get("reasoning"):
        s += f"（含思考 {u['reasoning']}）"
    return s + (f"，约 {u['cost']:.2f} {cur}" if "cost" in u else "")


@tool("usage_report", "mnemo 自己的 token 用量和花费：今天、昨天或最近几天。用户问“今天花了多少 token / 多少钱”时调用。",
      {"type": "object", "properties": {"days": {"type": "integer", "description": "最近几天（含今天），默认 1；0 表示累计总量"}}}, available=_usage_off)
def usage_report(args, ctx):
    snap = snapshot(ctx.config)
    cur = snap["now"].get("currency", "")
    base, now = snap["base"], snap["now"].get("kinds", {})
    days = int(args.get("days", 1))
    if days == 0:
        return Result("累计：\n" + ("\n".join(_line(k, u, cur) for k, u in now.items()) or "还没有调用记录。"))
    today = dt.date.fromisoformat(snap["today"])
    lines = []
    for i in range(max(1, min(days, 30))):
        day = today - dt.timedelta(days=i)
        start = base.get(day.isoformat())
        end = now if i == 0 else base.get((day + dt.timedelta(days=1)).isoformat())
        if start is None or end is None:
            lines.append(f"{day}：没有记录（插件那天没运行或还没看过）")
            continue
        d = _delta(start, end)
        lines.append(f"{day}{'（今天）' if i == 0 else ''}：" + ("没有调用" if not d else ""))
        lines += ["  " + _line(k, u, cur) for k, u in d.items()]
    return Result("\n".join(lines))


@background("usage_snapshot", lambda cfg: bool(cfg.mnemo_url and cfg.mnemo_api_key))
def usage_loop(cfg: Config, stop) -> None:
    """Looks once an hour so a day's baseline exists even when nobody asks."""
    while True:
        try:
            snapshot(cfg)
        except Exception as e:
            log.debug("usage snapshot skipped: %s", e)
        if stop.wait(3600):
            return


# ------------------------------------------------------------------------------------------------------ node status

def _prom_off(cfg: Config) -> str | None:
    url = env("PROM_URL")
    if not url:
        return "PROM_URL 未设置"
    if not url.startswith("https://") and not (url.startswith("http://") and env_bool("PROM_ALLOW_HTTP")):
        return "PROM_URL 必须是 https://（内网明文 http 需设 PROM_ALLOW_HTTP=1）"
    return None


def prom(path: str, query: str | None = None):
    url = env("PROM_URL").rstrip("/") + path + (("?" + urllib.parse.urlencode({"query": query})) if query else "")
    headers = {}
    if env("PROM_USER"):
        headers["Authorization"] = "Basic " + base64.b64encode(f"{env('PROM_USER')}:{env('PROM_PASS')}".encode()).decode()
    try:
        with urllib.request.build_opener(_NoRedirect).open(urllib.request.Request(url, headers=headers), timeout=env_int("PROM_TIMEOUT", 8)) as r:
            data = json.loads(r.read(4 << 20))
    except urllib.error.HTTPError as e:
        raise ToolError(f"Prometheus 返回 {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise ToolError(f"连不上 Prometheus：{getattr(e, 'reason', e)}") from None
    if data.get("status") != "success":
        raise ToolError("Prometheus 查询失败")
    return data["data"]


NODE_QUERIES = {
    "up": "up",
    "cpu": '100 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])) * 100',
    "mem": "(1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) * 100",
    "disk": '(1 - node_filesystem_avail_bytes{mountpoint="/",fstype!~"tmpfs|overlay"} / node_filesystem_size_bytes{mountpoint="/",fstype!~"tmpfs|overlay"}) * 100',
    "load": "node_load1",
    "uptime": "time() - node_boot_time_seconds",
}


def _by_instance(result) -> dict[str, float]:
    out = {}
    for r in result:
        try:
            out[r["metric"].get("instance", "?")] = float(r["value"][1])
        except (KeyError, ValueError, IndexError):
            pass
    return out


def hidden(inst: str) -> bool:
    return any(h.strip() and h.strip() in inst for h in env("PROM_HIDE").split(","))


def _short(inst: str) -> str:
    return re.sub(r":\d+$", "", inst)


def _age(sec: float) -> str:
    d, h = int(sec // 86400), int(sec % 86400 // 3600)
    return f"{d}天{h}时" if d else f"{h}时{int(sec % 3600 // 60)}分"


@tool("node_status", "查看各台服务器的状态（来自 Prometheus）：是否在线、CPU、内存、磁盘、负载、运行时间，以及正在触发的告警。可只看某一台。",
      {"type": "object", "properties": {"host": {"type": "string", "description": "主机名（模糊匹配），不填看全部"}}}, available=_prom_off)
def node_status(args, ctx):
    q = {k: _by_instance(prom("/api/v1/query", v)["result"]) for k, v in NODE_QUERIES.items()}
    hosts = sorted(h for h in q["up"] if not hidden(h) and (not args.get("host") or args["host"].lower() in h.lower()))
    node_hosts = [h for h in hosts if h in q["mem"] or h in q["cpu"]]
    lines = []
    for h in node_hosts:
        up = q["up"].get(h, 0) >= 1
        if not up:
            lines.append(f"🔴 {_short(h)}：离线")
            continue
        bits = [f"CPU {q['cpu'][h]:.0f}%" if h in q["cpu"] else "", f"内存 {q['mem'][h]:.0f}%" if h in q["mem"] else "",
                f"磁盘 {q['disk'][h]:.0f}%" if h in q["disk"] else "", f"负载 {q['load'][h]:.2f}" if h in q["load"] else "",
                f"已运行 {_age(q['uptime'][h])}" if h in q["uptime"] else ""]
        hot = (q["disk"].get(h, 0) > 90) or (q["mem"].get(h, 0) > 92) or (q["cpu"].get(h, 0) > 90)
        lines.append(("🟠 " if hot else "🟢 ") + f"{_short(h)}：" + "，".join(b for b in bits if b))
    others = [h for h in hosts if h not in node_hosts]
    down = [_short(h) for h in others if q["up"].get(h, 0) < 1]
    if down:
        lines.append("其他抓取目标离线：" + "、".join(down))
    alerts = [a for a in prom("/api/v1/alerts").get("alerts", []) if a.get("state") == "firing" and not hidden(a.get("labels", {}).get("instance", ""))]
    if args.get("host"):
        alerts = [a for a in alerts if args["host"].lower() in a.get("labels", {}).get("instance", "").lower()]
    for a in alerts[:10]:
        lb = a.get("labels", {})
        lines.append(f"⚠️ 告警 {lb.get('alertname', '?')} {_short(lb.get('instance', ''))} {a.get('annotations', {}).get('summary', '')}".strip())
    return Result("\n".join(lines) or "没有匹配的主机。")
