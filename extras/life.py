"""life: deadlines and a ledger, for one person who uses mnemo from the web page and from Telegram alike.

Deadlines (deadline_*): exams, assignments, renewals, appointments ... with reminders N days before, repeats, a daily digest
that mnemo delivers in its own voice, an optional one-way mirror to a Nextcloud calendar, and a backup before every change.
Ledger (ledger_*): income and expenses in a CSV file, monthly reports, bank/credit-card statement import.
A renewal that is marked done can record its amount in the ledger by itself.

Data lives in DATA_DIR (default /data): deadlines.json, ledger.csv, backups/. OWNER_MODE=shared (default) treats every
conversation as the same person; OWNER_MODE=chat keeps a separate list per conversation.

Environment (all optional):
  LIFE_DIGEST_TIME=08:00       when the daily digest is sent (in SCHEDULE_TZ / the user's time zone). DEADLINE_DIGEST_TIME also works.
  LIFE_NO_DIGEST=1             never send the digest (DEADLINE_NO_THREAD=1 also works)
  LIFE_TZ                      time zone for dates and the digest when mnemo does not send one (default SCHEDULE_TZ, then TZ, then UTC)
  LEDGER_CURRENCY=CAD          default currency;   LEDGER_CATEGORIES_FILE  JSON {"category": ["keyword", ...]} for statement import
  NEXTCLOUD_URL, NEXTCLOUD_USER, NEXTCLOUD_APP_PASSWORD, NEXTCLOUD_LOGIN, NEXTCLOUD_CALENDAR, NEXTCLOUD_USER_AGENT
  NEXTCLOUD_BACKUP_REQUIRED=1  refuse to change anything when the calendar cannot be copied first (default on)
  DEADLINE_BACKUP_DIR          where backups go (default DATA_DIR/backups);  DEADLINE_BACKUP_KEEP=10
"""
from __future__ import annotations

import calendar
import csv
import datetime as dt
import io
import json
import logging
import re
import threading
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from mnemo_plugin import File, Result, ToolError, tool
from mnemo_plugin.caldav import CalError, Nextcloud, diff_lines, vcalendar
from mnemo_plugin.config import Config
from mnemo_plugin.kit import JsonStore, background, chat_number, env, env_bool, env_int, prune, trigger, utcnow
from mnemo_plugin.registry import Context
from mnemo_plugin.scheduler import PermanentError, TransientError
from mnemo_plugin.tools import devexec

log = logging.getLogger("mnemo_plugin.life")

CATEGORY_REMIND = {"考试": [7, 3, 1, 0], "续费": [7, 3, 1, 0], "作业": [3, 1, 0]}
DEFAULT_REMIND = [1, 0]
MAX_ITEMS = 500


# ------------------------------------------------------------------------------------------------------ helpers

def tz_name(cfg: Config, ctx: Context | None = None) -> str:
    return (ctx.tz if ctx and ctx.tz else "") or env("LIFE_TZ") or cfg.schedule_tz or env("TZ") or "UTC"


def today_in(tz: str) -> dt.date:
    return dt.datetime.now(ZoneInfo(tz)).date()


def parse_date(s: str, tz: str, what: str = "date") -> dt.date:
    s = (s or "").strip()
    if s in ("今天", "today"):
        return today_in(tz)
    if s in ("明天", "tomorrow"):
        return today_in(tz) + dt.timedelta(days=1)
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        raise ToolError(f"{what} 应为 YYYY-MM-DD（例如 2027-01-15）") from None


def parse_hm(s: str) -> str:
    m = re.fullmatch(r"\s*(\d{1,2})[:：](\d{2})\s*", s or "")
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise ToolError("时间应为 24 小时制 HH:MM，例如 09:30")
    return f"{int(m[1]):02d}:{m[2]}"


def money(v, what="amount") -> Decimal:
    try:
        d = Decimal(str(v).replace(",", "").replace("，", "").replace("$", "").replace("¥", "").strip())
    except InvalidOperation:
        raise ToolError(f"{what} 不是数字") from None
    if not d.is_finite() or abs(d) > Decimal("1e12"):
        raise ToolError(f"{what} 不合理")
    return d.quantize(Decimal("0.01"))


def data_dir(cfg: Config) -> Path:
    return Path(cfg.data_dir)


def add_months(d: dt.date, n: int) -> dt.date:
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    return dt.date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def in_scope(owner_chat, ctx: Context) -> bool:
    """Rows/items belong to everyone in shared mode, to one conversation in chat mode."""
    if ctx.config.owner_mode != "chat":
        return True
    return str(owner_chat or "") == str(ctx.chat or "")


# ------------------------------------------------------------------------------------------------------ ledger

LEDGER_COLS = ["id", "date", "kind", "amount", "currency", "category", "note", "chat", "created_at"]
MAX_IMPORT = 5 << 20

DEFAULT_KEYWORDS = {
    "餐饮": ["restaurant", "cafe", "coffee", "starbucks", "mcdonald", "tim hortons", "pizza", "sushi", "餐", "咖啡", "奶茶", "美团", "饿了么"],
    "超市": ["safeway", "save-on", "costco", "walmart", "superstore", "grocery", "t&t", "超市", "盒马", "永辉"],
    "交通": ["uber", "lyft", "transit", "translink", "gas", "petro", "shell", "esso", "parking", "滴滴", "地铁", "公交", "加油"],
    "订阅": ["netflix", "spotify", "youtube", "google", "apple.com", "openai", "anthropic", "github", "subscription", "会员"],
    "购物": ["amazon", "ebay", "aliexpress", "taobao", "jd.com", "淘宝", "京东", "拼多多"],
    "住房": ["rent", "hydro", "bc hydro", "fortis", "internet", "telus", "rogers", "shaw", "房租", "水电", "物业"],
    "医疗": ["pharmacy", "shoppers", "clinic", "dental", "药", "医院"],
    "教育": ["tuition", "unbc", "bookstore", "coursera", "学费", "教材"],
}
PAYMENT_WORDS = ["payment", "thank you", "autopay", "pre-authorized payment", "还款", "转账还款", "payment - thank"]


def _clean(s: str) -> str:
    """Text that ends up in a CSV a spreadsheet may open: no formulas, no control characters."""
    s = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", str(s or "")).strip()
    return "'" + s if s[:1] in ("=", "+", "@") or (s[:1] == "-" and not re.fullmatch(r"-?\d+(\.\d+)?", s)) else s


_LEDGER_LOCK = threading.RLock()


class Ledger:
    def __init__(self, cfg: Config):
        self.path = data_dir(cfg) / "ledger.csv"
        self.lock = _LEDGER_LOCK

    def rows(self) -> list[dict]:
        try:
            with open(self.path, newline="", encoding="utf-8") as f:
                return [r for r in csv.DictReader(f) if r.get("id")]
        except FileNotFoundError:
            return []

    def write(self, rows: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, LEDGER_COLS, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        if self.path.exists():
            try:
                self.path.replace(self.path.with_name(self.path.name + ".bak"))
            except OSError:
                pass
        tmp.replace(self.path)

    @staticmethod
    def next_id(rows: list[dict]) -> int:
        return max((int(r["id"]) for r in rows if str(r["id"]).isdigit()), default=0) + 1

    def make(self, rows, ctx, *, date, kind, amount, currency, category, note) -> dict:
        return {"id": self.next_id(rows), "date": date.isoformat(), "kind": kind, "amount": f"{amount:.2f}", "currency": currency,
                "category": _clean(category) or "其他", "note": _clean(note)[:200], "chat": ctx.chat or "",
                "created_at": utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")}


def ledger_currency() -> str:
    return (env("LEDGER_CURRENCY", "CAD")).upper()[:8]


def fmt_row(r: dict) -> str:
    sign = "-" if r["kind"] == "expense" else "+"
    return f"#{r['id']} {r['date']} {sign}{r['amount']} {r['currency']} [{r['category']}]" + (f" {r['note']}" if r["note"] else "")


def ledger_record(ctx: Context, *, date, kind, amount, currency, category, note) -> dict:
    L = Ledger(ctx.config)
    with L.lock:
        rows = L.rows()
        r = L.make(rows, ctx, date=date, kind=kind, amount=amount, currency=currency, category=category, note=note)
        rows.append(r)
        L.write(rows)
    return r


def visible(rows, ctx):
    return [r for r in rows if in_scope(r.get("chat"), ctx)]


@tool("ledger_add", "记一笔账（支出或收入）。用户说“花了/买了/收到”并给出金额时调用。",
      {"type": "object", "properties": {
          "amount": {"type": "number", "description": "金额，正数"},
          "kind": {"type": "string", "enum": ["expense", "income"], "description": "默认 expense"},
          "category": {"type": "string", "description": "分类，如 餐饮/交通/订阅/房租；不确定写 其他"},
          "note": {"type": "string"}, "date": {"type": "string", "description": "YYYY-MM-DD，默认今天"},
          "currency": {"type": "string", "description": "默认 LEDGER_CURRENCY"}}, "required": ["amount"]})
def ledger_add(args, ctx):
    amount = money(args["amount"])
    if amount <= 0:
        raise ToolError("amount 要是正数；收入请用 kind=income")
    r = ledger_record(ctx, date=parse_date(args.get("date") or "today", tz_name(ctx.config, ctx)), kind=args.get("kind", "expense"),
                      amount=amount, currency=(args.get("currency") or ledger_currency()).upper(), category=args.get("category", ""),
                      note=args.get("note", ""))
    return Result("已记录 " + fmt_row(r))


def _filter(args, ctx):
    rows = visible(Ledger(ctx.config).rows(), ctx)
    tz = tz_name(ctx.config, ctx)
    month = args.get("month")
    if month:
        if not re.fullmatch(r"\d{4}-\d{2}", month):
            raise ToolError("month 应为 YYYY-MM")
        rows = [r for r in rows if r["date"].startswith(month)]
    if args.get("from"):
        rows = [r for r in rows if r["date"] >= parse_date(args["from"], tz, "from").isoformat()]
    if args.get("to"):
        rows = [r for r in rows if r["date"] <= parse_date(args["to"], tz, "to").isoformat()]
    if args.get("category"):
        rows = [r for r in rows if r["category"] == args["category"]]
    if args.get("kind"):
        rows = [r for r in rows if r["kind"] == args["kind"]]
    if args.get("text"):
        t = args["text"].lower()
        rows = [r for r in rows if t in (r["note"] + " " + r["category"]).lower()]
    return sorted(rows, key=lambda r: (r["date"], int(r["id"])))


_FILTER_PROPS = {"month": {"type": "string", "description": "YYYY-MM"}, "from": {"type": "string"}, "to": {"type": "string"},
                 "category": {"type": "string"}, "kind": {"type": "string", "enum": ["expense", "income"]}, "text": {"type": "string", "description": "在备注/分类里搜索"}}


@tool("ledger_query", "查询账目，可按月份、日期范围、分类、关键字筛选，返回明细和合计。",
      {"type": "object", "properties": {**_FILTER_PROPS, "limit": {"type": "integer", "description": "最多列出多少条，默认 30"}}})
def ledger_query(args, ctx):
    rows = _filter(args, ctx)
    if not rows:
        return Result("没有符合条件的账目。")
    limit = max(1, min(int(args.get("limit") or 30), 200))
    shown = rows[-limit:]
    out = [fmt_row(r) for r in shown]
    if len(rows) > len(shown):
        out.insert(0, f"（共 {len(rows)} 条，只列最近 {len(shown)} 条）")
    out.append(totals_text(rows))
    return Result("\n".join(out))


def totals_text(rows) -> str:
    t: dict[str, list[Decimal]] = {}
    for r in rows:
        e = t.setdefault(r["currency"], [Decimal(0), Decimal(0)])
        e[0 if r["kind"] == "expense" else 1] += Decimal(r["amount"])
    return "合计：" + "；".join(f"{c} 支出 {e[0]:.2f}，收入 {e[1]:.2f}，结余 {e[1] - e[0]:.2f}" for c, e in sorted(t.items()))


@tool("ledger_delete", "删除一条账目（按 id）。", {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]})
def ledger_delete(args, ctx):
    L = Ledger(ctx.config)
    with L.lock:
        rows = L.rows()
        hit = next((r for r in rows if r["id"] == str(args["id"]) and in_scope(r.get("chat"), ctx)), None)
        if not hit:
            raise ToolError(f"没有 #{args['id']} 这条账目")
        L.write([r for r in rows if r is not hit])
    return Result("已删除 " + fmt_row(hit))


@tool("ledger_report", "月度/区间报表：按分类汇总支出和收入、最大的几笔，并和上一个月比较。",
      {"type": "object", "properties": {"month": {"type": "string", "description": "YYYY-MM，默认本月"}, "from": {"type": "string"}, "to": {"type": "string"}}})
def ledger_report(args, ctx):
    tz = tz_name(ctx.config, ctx)
    month = args.get("month") or (None if args.get("from") or args.get("to") else today_in(tz).strftime("%Y-%m"))
    a = {**args, "month": month} if month else args
    rows = _filter(a, ctx)
    if not rows:
        return Result("这个区间没有账目。")
    cur = ledger_currency()
    by: dict[tuple[str, str], Decimal] = {}
    for r in rows:
        k = (r["currency"], r["category"] if r["kind"] == "expense" else "（收入）" + r["category"])
        by[k] = by.get(k, Decimal(0)) + Decimal(r["amount"])
    lines = [f"报表 {month or (args.get('from', '') + '~' + args.get('to', ''))}", totals_text(rows), "按分类："]
    for (c, cat), v in sorted(by.items(), key=lambda kv: (kv[0][0] != cur, -kv[1])):
        lines.append(f"- {cat}：{v:.2f} {c}")
    big = sorted((r for r in rows if r["kind"] == "expense"), key=lambda r: -Decimal(r["amount"]))[:5]
    if big:
        lines += ["最大的几笔："] + [f"- {fmt_row(r)}" for r in big]
    if month:
        y, m = map(int, month.split("-"))
        prev = add_months(dt.date(y, m, 1), -1).strftime("%Y-%m")
        pr = _filter({**args, "month": prev, "from": None, "to": None}, ctx)
        pe = sum((Decimal(r["amount"]) for r in pr if r["kind"] == "expense" and r["currency"] == cur), Decimal(0))
        ce = sum((Decimal(r["amount"]) for r in rows if r["kind"] == "expense" and r["currency"] == cur), Decimal(0))
        if pe:
            lines.append(f"{cur} 支出比 {prev} {'多' if ce >= pe else '少'} {abs(ce - pe):.2f}（{(ce - pe) / pe * 100:+.0f}%）")
    return Result("\n".join(lines))


@tool("ledger_export", "把账目导出为 CSV 文件（可按月份等筛选），用户可用 Excel 打开。",
      {"type": "object", "properties": _FILTER_PROPS})
def ledger_export(args, ctx):
    rows = _filter(args, ctx)
    buf = io.StringIO()
    w = csv.DictWriter(buf, LEDGER_COLS, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    name = f"ledger-{args.get('month') or 'all'}.csv"
    return Result(f"导出 {len(rows)} 条账目。", [File(name, "text/csv", b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8"))])


# -------- statement import

_COLS = {
    "date": ["transaction date", "trans date", "posting date", "post date", "date", "交易日期", "记账日期", "日期", "交易时间"],
    "desc": ["description", "details", "memo", "merchant", "payee", "narrative", "transaction", "摘要", "交易说明", "交易摘要", "描述", "商户", "对方户名", "备注"],
    "amount": ["amount", "cad$", "金额", "交易金额", "发生额"],
    "debit": ["debit", "withdrawal", "withdrawals", "money out", "支出", "借方", "借"],
    "credit": ["credit", "deposit", "deposits", "money in", "收入", "贷方", "贷"],
}


def _find_header(rows: list[list[str]]):
    for i, row in enumerate(rows[:30]):
        cells = [c.strip().lower() for c in row]
        idx = {}
        for key, names in _COLS.items():
            for j, c in enumerate(cells):
                if c in names and j not in idx.values():
                    idx[key] = j
                    break
        if "date" in idx and ("amount" in idx or "debit" in idx or "credit" in idx):
            return i, idx
    return None


def _num(s: str) -> Decimal | None:
    s = (s or "").strip().replace(",", "").replace("，", "").replace("$", "").replace("¥", "").replace(" ", "")
    if not s:
        return None
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return -d if neg else d


def _date_of(s: str) -> dt.date | None:
    s = (s or "").strip()[:19]
    for f in ("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%d/%m/%Y", "%Y%m%d", "%b %d, %Y", "%d %b %Y", "%Y-%m-%d %H:%M:%S", "%Y年%m月%d日"):
        try:
            return dt.datetime.strptime(s, f).date()
        except ValueError:
            pass
    return None


def categorize(text: str, cfg: Config) -> str:
    kw = dict(DEFAULT_KEYWORDS)
    p = env("LEDGER_CATEGORIES_FILE")
    if p:
        try:
            kw = {k: [str(x) for x in v] for k, v in json.loads(Path(p).read_text(encoding="utf-8")).items()}
        except (OSError, ValueError, AttributeError):
            pass
    low = text.lower()
    for cat, words in kw.items():
        if any(w.lower() in low for w in words):
            return cat
    return "其他"


def parse_statement(text: str, cfg: Config, sign: str = "auto") -> tuple[list[dict], list[str]]:
    """(transactions, notes). Each: date, kind, amount, desc. Payments to the card itself are skipped."""
    text = text.lstrip("\ufeff")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    table = [r for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)]
    hd = _find_header(table)
    notes: list[str] = []
    if not hd:
        raise ToolError("没认出表头：需要有 日期 和 金额（或 支出/收入）列")
    start, idx = hd
    raw = []
    for row in table[start + 1:]:
        if len(row) <= max(idx.values()):
            continue
        d = _date_of(row[idx["date"]])
        if d is None:
            continue
        desc = row[idx["desc"]].strip() if "desc" in idx else ""
        if "amount" in idx:
            v = _num(row[idx["amount"]])
        else:
            dv = _num(row[idx["debit"]]) if "debit" in idx else None
            cv = _num(row[idx["credit"]]) if "credit" in idx else None
            v = (-abs(dv) if dv else None) if not cv else abs(cv)
            if dv and not cv:
                v = -abs(dv)
        if not v:
            continue
        raw.append((d, desc, v))
    if "amount" in idx:
        neg, pos = sum(1 for *_, v in raw if v < 0), sum(1 for *_, v in raw if v > 0)
        if sign == "auto":
            sign = "negative_is_expense" if neg >= pos else "positive_is_expense"
            notes.append("单列金额：按多数符号判断，" + ("负数是支出" if neg >= pos else "正数是支出") + "（可用 sign 指定）")
    else:
        sign = "negative_is_expense"
    out, skipped = [], 0
    for d, desc, v in raw:
        expense = v < 0 if sign == "negative_is_expense" else v > 0
        if not expense and any(w in desc.lower() for w in PAYMENT_WORDS):
            skipped += 1
            continue
        out.append({"date": d, "kind": "expense" if expense else "income", "amount": abs(v).quantize(Decimal("0.01")), "desc": desc})
    if skipped:
        notes.append(f"跳过 {skipped} 条还款/转入（信用卡账单里的还款不算收入）")
    return out, notes


@tool("ledger_import", "导入银行/信用卡账单 CSV：从收件箱里的文件（用户发来的文件名）或直接给 CSV 文本。自动识别表头、收支方向、分类，去掉重复；默认只预览，确认后 commit=true 才写入。",
      {"type": "object", "properties": {
          "file": {"type": "string", "description": "用户发来的文件名（在开发容器的收件箱里）"},
          "csv": {"type": "string", "description": "CSV 文本（没有文件时用）"},
          "currency": {"type": "string"}, "sign": {"type": "string", "enum": ["auto", "negative_is_expense", "positive_is_expense"]},
          "commit": {"type": "boolean", "description": "true 才写入；默认只预览"}}})
def ledger_import(args, ctx):
    if args.get("file"):
        raw = devexec.fetch_inbox(ctx.config, args["file"], MAX_IMPORT)
        text = None
        for enc in ("utf-8-sig", "gb18030", "latin-1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
    else:
        text = args.get("csv")
    if not text:
        raise ToolError("需要 file（收件箱文件名）或 csv 文本")
    txs, notes = parse_statement(text, ctx.config, args.get("sign", "auto"))
    cur = (args.get("currency") or ledger_currency()).upper()
    L = Ledger(ctx.config)
    with L.lock:
        rows = L.rows()
        seen: dict[tuple, int] = {}
        for r in visible(rows, ctx):
            k = (r["date"], r["amount"], r["note"].lower())
            seen[k] = seen.get(k, 0) + 1
        fresh, dup, count = [], 0, {}
        for t in txs:
            k = (t["date"].isoformat(), f"{t['amount']:.2f}", _clean(t["desc"])[:200].lower())
            count[k] = count.get(k, 0) + 1
            if count[k] <= seen.get(k, 0):
                dup += 1
            else:
                fresh.append(t)
        head = f"账单共 {len(txs)} 条，新增 {len(fresh)}，重复 {dup}。" + "".join("\n" + n for n in notes)
        sample = "\n".join(f"{t['date']} {'-' if t['kind'] == 'expense' else '+'}{t['amount']} [{categorize(t['desc'], ctx.config)}] {t['desc'][:40]}"
                           for t in fresh[:15])
        if not args.get("commit"):
            return Result(head + ("\n预览：\n" + sample if sample else "") + ("\n……" if len(fresh) > 15 else "") +
                          ("\n确认无误后再调用一次并设 commit=true 写入。" if fresh else ""))
        for t in fresh:
            rows.append(Ledger.make(L, rows, ctx, date=t["date"], kind=t["kind"], amount=t["amount"], currency=cur,
                                    category=categorize(t["desc"], ctx.config), note=t["desc"]))
        if fresh:
            L.write(rows)
    return Result(head + f"\n已写入 {len(fresh)} 条。")


# ------------------------------------------------------------------------------------------------------ deadlines

_DL_LOCK = threading.RLock()
REPEATS = ["none", "weekly", "monthly", "yearly", "days"]


class Deadlines:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        base = Path(env("DEADLINE_BACKUP_DIR") or data_dir(cfg) / "backups")
        self.store = JsonStore(data_dir(cfg) / "deadlines.json", lambda: {"next_id": 1, "items": [], "last_chat": None},
                               backup_dir=base, keep=env_int("DEADLINE_BACKUP_KEEP", 10), label="local")
        self.store.lock = _DL_LOCK
        self.backup_dir = base
        self.keep = env_int("DEADLINE_BACKUP_KEEP", 10)
        self.cal = Nextcloud.from_env()

    # --- backup before every change: the local list, and a copy of the remote calendar
    def guard(self, tz: str) -> list[str]:
        """Copies what exists before a change. Returns diff warnings (calendar edited elsewhere). Raises ToolError when a
        required copy cannot be made, so nothing is changed."""
        self.store.backup()
        if not self.cal:
            return []
        try:
            ics = self.cal.pull()
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            now = utcnow()
            (self.backup_dir / f"remote.{now:%Y%m%d-%H%M%S}-{now.microsecond:06d}.ics").write_bytes(ics)
            prune(self.backup_dir, "remote", self.keep, "ics")
        except (CalError, OSError) as e:
            if env_bool("NEXTCLOUD_BACKUP_REQUIRED", True):
                raise ToolError(f"没能先备份 Nextcloud 日历（{e}），为避免丢数据这次没有修改。要放行可设 NEXTCLOUD_BACKUP_REQUIRED=0") from None
            return [f"⚠️ 没能备份 Nextcloud 日历（{e}），已继续。"]
        return diff_lines(self.store.load().get("items", []), ics.decode("utf-8", "replace"), tz)

    def digest_hm(self) -> tuple[int, int]:
        v = env("LIFE_DIGEST_TIME") or env("DEADLINE_DIGEST_TIME") or "08:00"
        try:
            return int(parse_hm(v)[:2]), int(parse_hm(v)[3:])
        except ToolError:
            return 8, 0

    def push(self, it: dict, tz: str) -> str | None:
        """Mirrors one item to the calendar; returns a warning on failure."""
        if not self.cal:
            return None
        try:
            if it["status"] == "open":
                self.cal.put(it["id"], vcalendar([it], tz, self.digest_hm(), repeat_text).encode("utf-8"))
                it["cal"] = "ok"
            else:
                self.cal.delete(it["id"])
                it["cal"] = ""
            return None
        except CalError as e:
            it["cal"] = "err"
            return f"日历同步失败（{e}）；稍后可用 deadline_sync 重试"

    def drop(self, it: dict) -> str | None:
        if not (self.cal and it.get("cal")):
            return None
        try:
            self.cal.delete(it["id"])
            return None
        except CalError as e:
            return f"日历里的条目没能删掉（{e}）"


def repeat_text(it: dict) -> str:
    r = it.get("repeat") or {}
    k = r.get("kind", "none")
    return {"none": "", "weekly": "每周重复", "monthly": "每月重复", "yearly": "每年重复"}.get(k, f"每 {r.get('every', 1)} 天重复" if k == "days" else "")


def next_date(it: dict) -> dt.date | None:
    d = dt.date.fromisoformat(it["date"])
    r = it.get("repeat") or {}
    k = r.get("kind", "none")
    if k == "weekly":
        return d + dt.timedelta(days=7)
    if k == "monthly":
        return add_months(d, 1)
    if k == "yearly":
        return add_months(d, 12)
    if k == "days":
        return d + dt.timedelta(days=max(1, int(r.get("every", 1))))
    return None


def fmt_item(it: dict, today: dt.date) -> str:
    d = dt.date.fromisoformat(it["date"])
    left = (d - today).days
    when = "今天" if left == 0 else (f"还有 {left} 天" if left > 0 else f"已过 {-left} 天")
    s = f"#{it['id']} [{it['category']}] {it['title']} — {it['date']}{(' ' + it['time']) if it.get('time') else ''}（{when}）"
    extra = [x for x in (repeat_text(it), f"{it['amount']} {it.get('currency', '')}".strip() if it.get("amount") else "", it.get("note", "")) if x]
    if it["status"] == "done":
        s = "✓ " + s
    if it.get("cal") == "err":
        s += " ⚠未同步到日历"
    return s + ("（" + "；".join(extra) + "）" if extra else "")


def parse_remind(v, category: str) -> list[int]:
    if v is None:
        return list(CATEGORY_REMIND.get(category, DEFAULT_REMIND))
    if not isinstance(v, list) or not all(isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 365 for x in v) or len(v) > 10:
        raise ToolError("remind 应为“提前几天提醒”的整数列表，例如 [7,3,1,0]")
    return sorted(set(v), reverse=True)


def _find(d: dict, id_, ctx) -> dict:
    it = next((x for x in d["items"] if x["id"] == id_ and in_scope(x.get("chat"), ctx)), None)
    if not it:
        raise ToolError(f"没有 #{id_} 这个事项")
    return it


def _notes(*parts) -> str:
    return "\n".join(p for p in parts if p)


def _touch(d: dict, ctx: Context) -> None:
    if chat_number(ctx.chat) is not None:
        d["last_chat"] = ctx.chat


_ITEM_PROPS = {
    "title": {"type": "string"},
    "category": {"type": "string", "description": "分类，如 考试/作业/续费/预约/生日；考试和续费默认提前 7、3、1、0 天提醒，作业 3、1、0，其他 1、0"},
    "date": {"type": "string", "description": "YYYY-MM-DD"},
    "time": {"type": "string", "description": "HH:MM，可选；不填是全天"},
    "remind": {"type": "array", "items": {"type": "integer"}, "description": "提前几天提醒，0=当天"},
    "repeat": {"type": "string", "enum": REPEATS}, "every": {"type": "integer", "description": "repeat=days 时的间隔天数"},
    "amount": {"type": "number", "description": "续费等有金额时填；标记完成时会自动记一笔账"},
    "currency": {"type": "string"}, "note": {"type": "string"}}


@tool("deadline_add", "添加一个有截止日期的事项（考试、作业、续费、预约……），到期前按设定提前提醒，并同步到 Nextcloud 日历（若已配置）。",
      {"type": "object", "properties": _ITEM_PROPS, "required": ["title", "date"]})
def deadline_add(args, ctx):
    cfg, DL = ctx.config, Deadlines(ctx.config)
    tz = tz_name(cfg, ctx)
    date = parse_date(args["date"], tz)
    cat = (args.get("category") or "其他").strip()[:20]
    with DL.store.lock:
        warn = DL.guard(tz)
        d = DL.store.load()
        if len(d["items"]) >= MAX_ITEMS:
            raise ToolError(f"事项太多（上限 {MAX_ITEMS}），先清理已完成的")
        rep = args.get("repeat", "none")
        it = {"id": d["next_id"], "title": args["title"].strip()[:100], "category": cat, "date": date.isoformat(),
              "time": parse_hm(args["time"]) if args.get("time") else "", "remind": parse_remind(args.get("remind"), cat),
              "repeat": {"kind": rep, "every": max(1, int(args.get("every") or 1))} if rep != "none" else {"kind": "none"},
              "amount": f"{money(args['amount']):.2f}" if args.get("amount") else "", "currency": (args.get("currency") or ledger_currency()).upper(),
              "note": (args.get("note") or "").strip()[:200], "status": "open", "chat": ctx.chat, "cal": "", "fired": ""}
        d["next_id"] += 1
        d["items"].append(it)
        warn += [DL.push(it, tz) or ""]
        _touch(d, ctx)
        DL.store.save(d)
    return Result(_notes("已添加 " + fmt_item(it, today_in(tz)) + f"；提前 {it['remind']} 天提醒", *warn))


@tool("deadline_list", "列出事项。默认列出未完成的，按日期排序。",
      {"type": "object", "properties": {"category": {"type": "string"}, "within_days": {"type": "integer", "description": "只看这么多天内到期的（含已逾期）"},
                                        "status": {"type": "string", "enum": ["open", "done", "all"]}}})
def deadline_list(args, ctx):
    DL = Deadlines(ctx.config)
    tz = tz_name(ctx.config, ctx)
    today = today_in(tz)
    with DL.store.lock:
        d = DL.store.load()
        items = [x for x in d["items"] if in_scope(x.get("chat"), ctx)]
        _touch(d, ctx)
        DL.store.save(d)
    st = args.get("status", "open")
    if st != "all":
        items = [x for x in items if x["status"] == st]
    if args.get("category"):
        items = [x for x in items if x["category"] == args["category"]]
    if args.get("within_days") is not None:
        items = [x for x in items if (dt.date.fromisoformat(x["date"]) - today).days <= int(args["within_days"])]
    items.sort(key=lambda x: (x["date"], x.get("time", ""), x["id"]))
    return Result("\n".join(fmt_item(x, today) for x in items) or "没有符合条件的事项。")


@tool("deadline_today", "今天和近几天的事项摘要：已逾期的、今天到期的、接下来 7 天的。用户问“最近有什么要做的”时调用。", {"type": "object", "properties": {}})
def deadline_today(args, ctx):
    return deadline_list({"status": "open", "within_days": 7}, ctx)


@tool("deadline_update", "修改事项（标题、日期、时间、提醒、分类、备注、金额、重复）。",
      {"type": "object", "properties": {"id": {"type": "integer"}, **_ITEM_PROPS}, "required": ["id"]})
def deadline_update(args, ctx):
    DL = Deadlines(ctx.config)
    tz = tz_name(ctx.config, ctx)
    with DL.store.lock:
        warn = DL.guard(tz)
        d = DL.store.load()
        it = _find(d, args["id"], ctx)
        if "title" in args:
            it["title"] = args["title"].strip()[:100]
        if "category" in args:
            it["category"] = args["category"].strip()[:20]
            if "remind" not in args:
                it["remind"] = parse_remind(None, it["category"])
        if "date" in args:
            it["date"], it["fired"] = parse_date(args["date"], tz).isoformat(), ""
        if "time" in args:
            it["time"] = parse_hm(args["time"]) if args["time"] else ""
        if "remind" in args:
            it["remind"] = parse_remind(args["remind"], it["category"])
        if "repeat" in args:
            rep = args["repeat"]
            it["repeat"] = {"kind": rep, "every": max(1, int(args.get("every") or 1))} if rep != "none" else {"kind": "none"}
        for k in ("note", "currency"):
            if k in args:
                it[k] = str(args[k]).strip()[:200]
        if "amount" in args:
            it["amount"] = f"{money(args['amount']):.2f}" if args["amount"] else ""
        warn.append(DL.push(it, tz) or "")
        _touch(d, ctx)
        DL.store.save(d)
    return Result(_notes("已更新 " + fmt_item(it, today_in(tz)), *warn))


@tool("deadline_done", "标记事项完成。重复的事项会自动滚到下一次；有金额的（如续费）会自动记一笔支出。",
      {"type": "object", "properties": {"id": {"type": "integer"}, "record_expense": {"type": "boolean", "description": "有金额时是否记账，默认 true"}}, "required": ["id"]})
def deadline_done(args, ctx):
    DL = Deadlines(ctx.config)
    tz = tz_name(ctx.config, ctx)
    msg = []
    with DL.store.lock:
        warn = DL.guard(tz)
        d = DL.store.load()
        it = _find(d, args["id"], ctx)
        if it["status"] == "done":
            raise ToolError("这个事项已经完成了")
        if it.get("amount") and args.get("record_expense", True):
            r = ledger_record(ctx, date=today_in(tz), kind="expense", amount=Decimal(it["amount"]), currency=it.get("currency") or ledger_currency(),
                              category=it["category"], note=it["title"])
            msg.append("已记账 " + fmt_row(r))
        nxt = next_date(it)
        if nxt:
            while nxt < today_in(tz):
                it["date"] = nxt.isoformat()
                nxt = next_date(it)
            it["date"], it["fired"] = nxt.isoformat(), ""
            msg.insert(0, f"完成一次，下一次 {it['date']}")
        else:
            it["status"] = "done"
            msg.insert(0, "已完成 " + fmt_item(it, today_in(tz)))
        warn.append(DL.push(it, tz) or "")
        _touch(d, ctx)
        DL.store.save(d)
    return Result(_notes(*msg, *warn))


@tool("deadline_remove", "删除一个事项（按 id），或删除全部已完成的（done_only=true）。",
      {"type": "object", "properties": {"id": {"type": "integer"}, "done_only": {"type": "boolean"}}})
def deadline_remove(args, ctx):
    DL = Deadlines(ctx.config)
    tz = tz_name(ctx.config, ctx)
    if "id" not in args and not args.get("done_only"):
        raise ToolError("给 id，或设 done_only=true")
    with DL.store.lock:
        warn = DL.guard(tz)
        d = DL.store.load()
        gone = [_find(d, args["id"], ctx)] if "id" in args else [x for x in d["items"] if x["status"] == "done" and in_scope(x.get("chat"), ctx)]
        for it in gone:
            warn.append(DL.drop(it) or "")
        d["items"] = [x for x in d["items"] if x not in gone]
        _touch(d, ctx)
        DL.store.save(d)
    return Result(_notes(f"已删除 {len(gone)} 项" + (f"：《{gone[0]['title']}》" if len(gone) == 1 else ""), *warn))


@tool("deadline_export", "导出事项为 .ics 日历文件（可导入手机/电脑日历）。", {"type": "object", "properties": {"status": {"type": "string", "enum": ["open", "all"]}}})
def deadline_export(args, ctx):
    DL = Deadlines(ctx.config)
    tz = tz_name(ctx.config, ctx)
    items = [x for x in DL.store.load()["items"] if in_scope(x.get("chat"), ctx) and (args.get("status", "open") == "all" or x["status"] == "open")]
    return Result(f"导出 {len(items)} 项。", [File("deadlines.ics", "text/calendar", vcalendar(items, tz, DL.digest_hm(), repeat_text).encode("utf-8"))])


@tool("deadline_sync", "把所有未完成事项重新推送到 Nextcloud 日历（修复同步失败的条目，或首次配置后补推）。", {"type": "object", "properties": {}})
def deadline_sync(args, ctx):
    DL = Deadlines(ctx.config)
    if not DL.cal:
        raise ToolError("没有配置 Nextcloud（NEXTCLOUD_URL / NEXTCLOUD_USER / NEXTCLOUD_APP_PASSWORD）")
    tz = tz_name(ctx.config, ctx)
    with DL.store.lock:
        warn = DL.guard(tz)
        d = DL.store.load()
        bad = 0
        for it in d["items"]:
            if not in_scope(it.get("chat"), ctx):
                continue
            if it["status"] == "open" or it.get("cal"):
                bad += 1 if DL.push(it, tz) else 0
        DL.store.save(d)
    return Result(_notes("同步完成" + (f"，{bad} 项失败" if bad else ""), *warn))


def _backup_names(DL: Deadlines) -> list[Path]:
    try:
        return sorted((p for p in DL.backup_dir.iterdir() if re.fullmatch(r"(local|remote)\.\d{8}-\d{6}-\d{3,6}\.(json|ics)", p.name)), reverse=True)
    except FileNotFoundError:
        return []


@tool("deadline_backups", "列出备份（本地事项列表 local.*.json 和 Nextcloud 日历副本 remote.*.ics）；给 name 则把那个备份作为文件发给用户。",
      {"type": "object", "properties": {"name": {"type": "string"}}})
def deadline_backups(args, ctx):
    DL = Deadlines(ctx.config)
    names = _backup_names(DL)
    if args.get("name"):
        p = next((x for x in names if x.name == args["name"]), None)
        if not p:
            raise ToolError("没有这个备份；先不带 name 列出")
        return Result("备份文件：" + p.name, [File(p.name, "application/json" if p.suffix == ".json" else "text/calendar", p.read_bytes())])
    return Result("\n".join(p.name for p in names[:30]) or "还没有备份。")


@tool("deadline_restore", "用一个本地备份（local.*.json）恢复事项列表。恢复前会先再备份一次当前的；恢复后用 deadline_sync 同步到日历。",
      {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]})
def deadline_restore(args, ctx):
    DL = Deadlines(ctx.config)
    p = next((x for x in _backup_names(DL) if x.name == args["name"] and x.suffix == ".json"), None)
    if not p:
        raise ToolError("没有这个本地备份；用 deadline_backups 查看名字")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        assert isinstance(data, dict) and isinstance(data.get("items"), list)
    except (OSError, ValueError, AssertionError):
        raise ToolError("这个备份读不了") from None
    with DL.store.lock:
        DL.store.backup()
        for it in data["items"]:
            it["cal"] = ""
        DL.store.save(data)
    return Result(f"已从 {p.name} 恢复 {len(data['items'])} 项。日历标记已重置，请调用 deadline_sync。")


# ------------------------------------------------------------------------------------------------------ digest

def due_today(items: list[dict], today: dt.date) -> list[tuple[dict, str]]:
    """Open items that need a mention today: a reminder day is reached, or overdue (every day until done)."""
    out = []
    for it in items:
        if it["status"] != "open" or it.get("fired") == today.isoformat():
            continue
        left = (dt.date.fromisoformat(it["date"]) - today).days
        if left < 0:
            out.append((it, "逾期"))
        elif left in it["remind"]:
            out.append((it, "今天" if left == 0 else f"{left} 天后"))
    return out


def digest_prompt(lines: list[str]) -> str:
    return ("【每日事项提醒】下面是今天需要提醒用户的事项。请不要调用任何工具，直接用你平时的语气、简短地告诉用户，"
            "先说最紧的；逾期的提醒他处理或改期。\n" + "\n".join(lines))


def run_digest(cfg: Config, now: dt.datetime | None = None) -> tuple[int, int]:
    """Sends today's digest(s) through mnemo. Returns (sent, failed); failed ones are retried by the caller."""
    DL = Deadlines(cfg)
    tz = tz_name(cfg)
    today = (now or dt.datetime.now(ZoneInfo(tz))).date()
    groups: dict = {}
    with DL.store.lock:
        d = DL.store.load()
        due = due_today(d["items"], today)
        for it, why in due:
            key = it.get("chat") if cfg.owner_mode == "chat" else d.get("last_chat")
            groups.setdefault(key, []).append((it, why))
        sent = failed = 0
        for key, rows in groups.items():
            lines = [f"- {fmt_item(it, today)}（{why}）" for it, why in rows]
            try:
                trigger(cfg, digest_prompt(lines), "每日事项", key)
            except (TransientError, PermanentError) as e:
                log.error("digest not sent: %s", e)
                failed += 1
                continue
            sent += 1
            for it, _ in rows:
                it["fired"] = today.isoformat()
        DL.store.save(d)
    return sent, failed


def _digest_on(cfg: Config) -> bool:
    return bool(cfg.mnemo_url and cfg.mnemo_api_key) and not (env_bool("LIFE_NO_DIGEST") or env_bool("DEADLINE_NO_THREAD"))


@background("life_digest", _digest_on)
def digest_loop(cfg: Config, stop) -> None:
    DL = Deadlines(cfg)
    last, retry_at = "", 0.0
    while not stop.wait(60):
        tz = ZoneInfo(tz_name(cfg))
        now = dt.datetime.now(tz)
        h, m = DL.digest_hm()
        if last == now.date().isoformat() or (now.hour, now.minute) < (h, m) or time.monotonic() < retry_at:
            continue
        try:
            _, failed = run_digest(cfg, now)
            if failed:
                retry_at = time.monotonic() + 300
            else:
                last = now.date().isoformat()
        except Exception:
            log.exception("digest failed")
