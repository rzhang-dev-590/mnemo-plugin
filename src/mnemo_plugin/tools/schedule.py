"""schedule_add / schedule_list / schedule_update / schedule_remove: let the user manage recurring tasks by talking to the bot."""
from __future__ import annotations

import os

from ..config import Config
from ..registry import Context, Result, ToolError, tool
from ..scheduler import DAYS, MAX_LABEL, MAX_PROMPT, ScheduleError, describe, describe_history, get_store


def _available(cfg: Config) -> str | None:
    if not cfg.mnemo_url or not cfg.mnemo_api_key:
        return "MNEMO_URL / MNEMO_API_KEY not set (schedules need mnemo's API)"
    try:
        os.makedirs(cfg.data_dir, exist_ok=True)
    except OSError as e:
        return f"data dir {cfg.data_dir} is not writable: {e.strerror}"
    if not os.access(cfg.data_dir, os.W_OK):
        return f"data dir {cfg.data_dir} is not writable"
    return None


@tool("schedule_add",
      "创建一个定时任务：到点时系统会像用户刚发来一条消息那样，让你（带记忆、搜索和其它工具）完成 prompt 并把结果发给用户。"
      "只在用户明确要求“每天/每周/某天几点……”时才创建，不要自作主张。必须先调用本工具，成功后再告诉用户；不要先说“我去建/稍等”就结束回复。prompt 要写成自包含的完整指令（到点时看不到现在的对话），"
      "例如“搜索今天的重要新闻和天气，按 3-5 条要点写成晨报”。时间用用户所在时区的 24 小时制。创建后向用户复述名称和时间。",
      {"type": "object", "properties": {
          "label": {"type": "string", "maxLength": MAX_LABEL, "description": "简短名称，如“晨报”，用户之后靠它取消"},
          "prompt": {"type": "string", "maxLength": MAX_PROMPT, "description": "到点时要完成的完整指令"},
          "time": {"type": "string", "description": "HH:MM，24 小时制，如 07:30"},
          "days": {"type": "array", "items": {"type": "string", "enum": DAYS},
                   "description": "每周哪几天执行；不填 = 每天"},
          "date": {"type": "string", "description": "只执行一次的日期 YYYY-MM-DD；与 days 二选一"},
      }, "required": ["label", "prompt", "time"]},
      available=_available)
def schedule_add(args: dict, ctx: Context) -> Result:
    cfg = ctx.config
    tz = ctx.tz or cfg.schedule_tz or "UTC"
    # Any conversation number is sent back to mnemo as is: positive for a numeric key (a Telegram chat), negative for a text
    # key (the web page, a script). Only "unknown" (None) falls back to mnemo's default conversation.
    chat = ctx.chat if isinstance(ctx.chat, int) and not isinstance(ctx.chat, bool) and ctx.chat != 0 else None
    try:
        t = get_store(cfg).add(label=args["label"], prompt=args["prompt"], at=args["time"], days=args.get("days"),
                               on=args.get("date"), tz=tz, chat=chat)
    except ScheduleError as e:
        raise ToolError(str(e)) from None
    return Result(
        text="已创建：\n" + describe(t) + "\n（系统已经把创建结果直接发给用户了，你不必复述细节；简短回应一句即可。任务到点后结果会自动发给用户。）",
        notify="✅ 已创建定时任务\n" + describe(t))


@tool("schedule_list", "列出所有定时任务（名称、时间、完整指令、上次执行）和最近几次执行记录。用户问“有哪些定时任务”、要取消前确认、或追查某个任务有没有执行时使用。",
      available=_available)
def schedule_list(args: dict, ctx: Context) -> Result:
    st = get_store(ctx.config)
    tasks, hist = st.list(), list(st.history)
    parts = ["\n".join(describe(t) for t in tasks) if tasks else "目前没有待执行的定时任务。"]
    if hist:
        parts.append("最近执行记录（一次性任务执行后会从上面的列表消失，只在这里留痕；“已提交”表示已交给 mnemo，结果会发回创建它的那个对话）：\n"
                     + "\n".join(describe_history(h) for h in hist[-5:]))
    return Result(text="\n\n".join(parts))


@tool("schedule_remove", "删除一个定时任务。target 填任务名称或 id（见 schedule_list）。用户说“取消晨报”之类时使用。",
      {"type": "object", "properties": {"target": {"type": "string", "description": "任务名称或 id"}}, "required": ["target"]},
      available=_available)
def schedule_remove(args: dict, ctx: Context) -> Result:
    try:
        gone = get_store(ctx.config).remove(args["target"])
    except ScheduleError as e:
        raise ToolError(str(e)) from None
    return Result(text=f"已删除「{gone[0]['label']}」。（系统已经通知用户，简短回应即可。）",
                  notify=f"🗑 已删除定时任务「{gone[0]['label']}」")


_FIELD_NAMES = {"label": "名称", "prompt": "指令", "time": "时间", "days": "星期", "date": "日期"}


@tool("schedule_update",
      "修改一个已有的定时任务（名称、指令、时间、星期或日期），id、所属对话和时区不变。target 填任务名称或 id（见 schedule_list）。"
      "只填要改的字段，没填的保持原样。改指令时 prompt 要给出修改后的完整指令（不是只给改动的部分）。"
      "days 给 [] 表示改为每天；给 date 表示改为只执行一次。今天已经执行过的任务，改了时间也不会在今天再执行一次。"
      "用户说“把晨报改到 8 点”“把某任务里的路径换成……”之类时使用，不要删掉再重建。",
      {"type": "object", "properties": {
          "target": {"type": "string", "description": "任务名称或 id"},
          "label": {"type": "string", "maxLength": MAX_LABEL, "description": "新名称"},
          "prompt": {"type": "string", "maxLength": MAX_PROMPT, "description": "修改后的完整指令"},
          "time": {"type": "string", "description": "新时间 HH:MM，24 小时制"},
          "days": {"type": "array", "items": {"type": "string", "enum": DAYS}, "description": "新的星期；[] = 每天"},
          "date": {"type": "string", "description": "改为只执行一次的日期 YYYY-MM-DD；与 days 二选一"},
      }, "required": ["target"]},
      available=_available)
def schedule_update(args: dict, ctx: Context) -> Result:
    try:
        t, changed = get_store(ctx.config).update(args["target"], label=args.get("label"), prompt=args.get("prompt"),
                                                  at=args.get("time"), days=args.get("days"), on=args.get("date"))
    except ScheduleError as e:
        raise ToolError(str(e)) from None
    what = "、".join(_FIELD_NAMES[k] for k in changed)
    return Result(text=f"已修改（{what}）：\n" + describe(t) + "\n（系统已经通知用户，简短回应即可。）",
                  notify=f"✏️ 已修改定时任务「{t['label']}」（{what}）\n" + describe(t))
