"""codex_monitor — 监控 tmux 中的 Codex / Claude Code / Gemini (agy) 任务，停止后随机等待再发送 continue。

纯标准库实现（Python 3.8+，Linux / macOS / Windows 通用）。核心逻辑（Monitor.tick）与 tmux 调用（Tmux）分离，
时钟与随机数均可注入，便于测试。
"""

import hashlib
import random
import re
import threading
import time
from collections import deque

from tmux_backend import Tmux  # noqa: F401  (re-exported for callers)

# 状态常量
WORKING = "WORKING"      # 正在工作
WAITING = "WAITING"      # 正在等待用户确认（权限/选择菜单），不自动发送
CAPACITY = "CAPACITY"    # 因 "Selected model is at capacity" 停止
STOPPED = "STOPPED"      # 已停止（空闲）
GONE = "GONE"            # pane 已消失

DEFAULT_CONFIG = {
    "poll": 5,                    # 扫描间隔（秒）
    "stop_threshold": 30,         # 停止超过多少秒才开始计划发送
    "wait_min": 60,               # 随机等待下限（秒）
    "wait_max": 300,              # 随机等待上限（秒）
    "send_text": "continue",      # 发送的文本
    "trigger": "any",             # any = 任何停止；capacity = 仅容量错误
    "idle_timeout": 300,          # 输入框上方画面超过多少秒无变化则自动发送（0 = 关闭）
    "composer_quiet": 20,         # 输入框内容在最近多少秒内有变化则跳过发送（0 = 不检查）
    "window": 20,                 # 底部多少行算"当前"
    "busy_re": r"esc to interrupt",
    "cap_re": r"rate limit exceeded",
    "goal_re": r"Goal achieved",  # 画面末尾 / 输入框上方出现该标识 → 自动停止该任务
    "ask_re": r"^\s*[❯›>]\s*1\.\s+\S|Allow command\?|Esc to cancel",  # 等待确认的菜单
    "claude_re": r"Claude Code|\? for shortcuts|shift\+tab to cycle|^\s*⏺ |"
                 r"^\s*[─━]{20,}\s*\n\s*❯",
    "codex_re": r"OpenAI Codex|esc to interrupt|context left|"
                r"Selected model is at capacity|^\s*[›»] ",
}

GEMINI_FOOTER_RE = re.compile(
    r"^\s*(?:(?P<hint>\S.*?)[ \t]{2,})?Orchestrator\s*·\s*Gemini\b", re.I)


def classify(text, cfg):
    """根据 pane 底部内容返回 (state, detail)。"""
    lines = text.rstrip("\n").split("\n")
    tail = lines[-int(cfg["window"]):]
    recent = [line for line in tail if line.strip()]
    footer = recent[-1] if recent else ""
    gemini = GEMINI_FOOTER_RE.match(footer)
    gemini_busy = gemini and (gemini["hint"] or "").lower() == "esc to cancel"
    if not gemini_busy:
        busy = re.compile(cfg["busy_re"], re.I)
        for line in tail:
            if busy.search(line):
                return WORKING, line.strip()
    ask = re.compile(cfg["ask_re"], re.I)
    # agy 工作中也显示 Esc to cancel。只从确认检测中排除它自己的页脚。
    for line in (recent[:-1] if gemini_busy else recent)[-8:]:
        if ask.search(line):
            return WAITING, line.strip()
    if gemini_busy:
        return WORKING, footer.strip()
    cap = re.compile(cfg["cap_re"], re.I)
    for line in tail:
        if cap.search(line):
            return CAPACITY, line.strip()
    return STOPPED, ""


def detect_kind(command, text, cfg, previous=""):
    """识别 pane 中运行的 agent：返回 "claude" / "codex" / "gemini" / ""。

    优先看进程名和 Gemini 页脚，再沿用上次结果，最后按画面内容判断。
    """
    cmd = (command or "").lower()
    if re.split(r"[/\\]", cmd)[-1] in ("agy", "agy.exe"):
        return "gemini"
    if "claude" in cmd:
        return "claude"
    if "codex" in cmd:
        return "codex"
    if text and GEMINI_FOOTER_RE.match(text.rstrip().rsplit("\n", 1)[-1]):
        return "gemini"
    if previous:
        return previous
    if text:
        if re.search(cfg["claude_re"], text, re.I | re.M):
            return "claude"
        if re.search(cfg["codex_re"], text, re.I | re.M):
            return "codex"
    return ""


# 提示符行：Codex 的 › »，Claude Code 的 ❯ 或 >，agy 的 >
COMPOSER_ROW_RE = re.compile(r"^\s*(?:│\s*)?(?:[›»]|[❯>](?=\s|$))")
# 分隔线 / 边框线（Claude Code 和 agy 的输入框上下各有一条）
RULE_RE = re.compile(r"^\s*[╭╰]?[─━═]{4,}[╮╯]?\s*$")


def split_screen(text):
    """把画面拆成 (输入框上方的内容, 输入框内容)。

    输入框 = 最后一个提示符行及其后连续的非空行（遇到空行或分隔线为止），
    页脚不计入，避免上下文百分比、状态栏时钟等变化干扰。
    找不到提示符行时返回 (整个画面, None)。
    """
    lines = text.rstrip("\n").split("\n")
    start = None
    for i in range(len(lines) - 1, -1, -1):
        if COMPOSER_ROW_RE.match(lines[i]):
            start = i
            break
    if start is None:
        return "\n".join(l.rstrip() for l in lines), None
    rows = []
    for line in lines[start:]:
        if not line.strip() or RULE_RE.match(line):
            break
        rows.append(line.rstrip())
    above = lines[:start]
    while above and (not above[-1].strip() or RULE_RE.match(above[-1])):
        above.pop()
    return "\n".join(l.rstrip() for l in above), "\n".join(rows)


def extract_composer(text):
    """输入框内容；找不到提示符行时返回 None。"""
    return split_screen(text)[1]


def goal_achieved(text, cfg):
    """是否出现"目标已完成"标识。

    检查画面最后两行（Codex），以及输入框上方的最后三行（Claude Code 的
    输入框下面还有分隔线和页脚）；均忽略空行。
    """
    goal = re.compile(cfg["goal_re"], re.I)
    lines = [l for l in text.rstrip("\n").split("\n") if l.strip()]
    above = [l for l in split_screen(text)[0].split("\n")
             if l.strip() and not RULE_RE.match(l)]
    return any(goal.search(line) for line in lines[-2:] + above[-3:])


class PaneState:
    def __init__(self, target, session):
        self.target = target
        self.session = session
        self.command = ""
        self.kind = ""               # "claude" / "codex" / "gemini" / ""（未识别）
        self.state = STOPPED
        self.detail = ""
        self.enabled = True          # 是否对该 pane 自动发送（False = 已暂停）
        self.pause_reason = ""       # 暂停原因
        self.goal_visible = False    # 最后两行当前是否有 Goal achieved
        self.goal_ack = False        # 用户已"继续"：该标识消失前不再自动暂停
        self.last_hash = None        # 输入框上方内容的哈希
        self.output_changed_at = None    # 输入框上方内容最近一次变化的时间
        self.composer_text = None    # 最近一次观察到的输入框内容
        self.composer_seen = False   # 是否已观察过输入框（首次观察不算"变化"）
        self.composer_changed_at = None  # 输入框内容最近一次变化的时间
        self.stopped_since = None    # 本轮停止开始时间
        self.next_send_at = None     # 计划发送时间
        self.wait_seconds = None     # 本次随机等待时长
        self.last_sent_at = None
        self.send_count = 0
        self.note = ""
        self.preview = ""

    def to_dict(self, now):
        return {
            "target": self.target,
            "session": self.session,
            "command": self.command,
            "kind": self.kind,
            "is_codex": bool(self.kind),
            "goal": self.goal_visible,
            "idle_for": None if self.output_changed_at is None
            else int(now - self.output_changed_at),
            "state": self.state,
            "detail": self.detail,
            "enabled": self.enabled,
            "paused": not self.enabled,
            "pause_reason": self.pause_reason,
            "stopped_for": None if self.stopped_since is None
            else int(now - self.stopped_since),
            "send_in": None if self.next_send_at is None
            else max(0, int(self.next_send_at - now)),
            "wait_seconds": None if self.wait_seconds is None
            else int(self.wait_seconds),
            "last_sent_ago": None if self.last_sent_at is None
            else int(now - self.last_sent_at),
            "composer_quiet_for": None if self.composer_changed_at is None
            else int(now - self.composer_changed_at),
            "send_count": self.send_count,
            "note": self.note,
            "preview": self.preview,
        }


class Monitor:
    def __init__(self, tmux=None, clock=time.time, rng=None, config=None):
        self.tmux = tmux or Tmux()
        self.clock = clock
        self.rng = rng or random.Random()
        self.config = dict(DEFAULT_CONFIG)
        if config:
            self.config.update(config)
        self.lock = threading.RLock()
        self.running = True
        self.selected = set()
        self.sessions = []
        self.panes = {}
        self.logs = deque(maxlen=300)
        self._stop = threading.Event()
        self._wake = threading.Event()

    # ---- 日志 ---------------------------------------------------------------
    def log(self, msg):
        stamp = time.strftime("%H:%M:%S", time.localtime(self.clock()))
        self.logs.append(f"{stamp}  {msg}")

    # ---- 配置与选择 -----------------------------------------------------------
    def update_config(self, changes):
        with self.lock:
            cfg = dict(self.config)
            for key, value in changes.items():
                if key not in DEFAULT_CONFIG:
                    raise ValueError(f"未知配置项: {key}")
                default = DEFAULT_CONFIG[key]
                if isinstance(default, bool):
                    value = bool(value)
                elif isinstance(default, int):
                    value = int(value)
                    if value < 0:
                        raise ValueError(f"{key} 不能为负数")
                else:
                    value = str(value)
                if key.endswith("_re"):
                    try:
                        re.compile(value)
                    except re.error as exc:
                        raise ValueError(f"{key} 正则无效: {exc}") from None
                cfg[key] = value
            if cfg["trigger"] not in ("any", "capacity"):
                raise ValueError("trigger 只能是 any 或 capacity")
            if cfg["wait_min"] > cfg["wait_max"]:
                raise ValueError("等待下限不能大于上限")
            if cfg["poll"] < 1 or cfg["window"] < 1:
                raise ValueError("poll 与 window 至少为 1")
            self.config = cfg
            self.log("配置已更新")
        self._wake.set()

    def select(self, names):
        with self.lock:
            new = set(names)
            for name in sorted(new - self.selected):
                self.log(f"开始监控会话 {name}")
            for name in sorted(self.selected - new):
                self.log(f"停止监控会话 {name}")
            self.selected = new
        self._wake.set()

    def auto_select(self):
        """选中所有检测到 agent 的会话。"""
        self.refresh()
        with self.lock:
            names = [s["name"] for s in self.sessions if s["is_codex"]]
        self.select(set(names) | self.selected)
        return names

    def set_running(self, running):
        with self.lock:
            self.running = bool(running)
            self.log("自动续跑已启动" if running else "自动续跑已暂停（仅显示状态）")
        self._wake.set()

    def set_pane_enabled(self, target, enabled):
        self.set_pane_paused(target, not enabled)

    def set_pane_paused(self, target, paused, reason="手动暂停"):
        """暂停/继续单个任务的自动发送。"""
        with self.lock:
            pane = self.panes.get(target)
            if pane is None:
                raise KeyError(target)
            pane.enabled = not paused
            if paused:
                pane.pause_reason = reason
                pane.next_send_at = pane.wait_seconds = None
                pane.note = f"任务已暂停（{reason}）"
            else:
                pane.pause_reason = ""
                # 继续后，在 Goal achieved 消失前不再因它自动暂停
                pane.goal_ack = pane.goal_visible
                pane.stopped_since = self.clock()
                pane.note = "任务已继续"
            self.log(f"{target} {pane.note}")
        self._wake.set()

    def _session_panes(self, name):
        panes = [p for p in sorted(self.panes.values(), key=lambda p: p.target)
                 if p.session == name]
        if not panes:
            raise KeyError(name)
        return panes

    def set_session_paused(self, name, paused):
        """暂停/继续一个会话中所有任务的自动发送。"""
        with self.lock:
            for pane in self._session_panes(name):
                if pane.enabled == bool(paused):
                    self.set_pane_paused(pane.target, paused)

    def send_session(self, name):
        """立即向会话中未在工作的任务发送文本；返回发送成功的 pane 列表。"""
        with self.lock:
            return [p.target for p in self._session_panes(name)
                    if p.state in (STOPPED, CAPACITY)
                    and self._send(p, self.clock(), manual=True)]

    def stop_session(self, name):
        """向各 pane 发送 Escape 中断任务，并暂停自动发送。"""
        with self.lock:
            targets = [p for p in self.panes.values() if p.session == name]
            if not targets:
                raise KeyError(name)
            for pane in targets:
                self.tmux.send_key(pane.target, "Escape")
                self.set_pane_paused(pane.target, True, "会话已停止")
            self.log(f"会话 {name} 已停止（已中断任务并暂停自动发送）")

    def delete_session(self, name):
        """删除（kill）tmux 会话，并取消对它的监控。"""
        if not any(s["name"] == name for s in self.tmux.list_sessions()):
            raise KeyError(name)
        if not self.tmux.kill_session(name):
            raise ValueError(f"删除会话 {name} 失败")
        with self.lock:
            self.selected.discard(name)
            for target in [t for t, p in self.panes.items() if p.session == name]:
                del self.panes[target]
            self.log(f"会话 {name} 已删除")
        self.refresh()

    def send_now(self, target):
        with self.lock:
            pane = self.panes.get(target)
            if pane is None:
                raise KeyError(target)
            return self._send(pane, self.clock(), manual=True)

    def send_all(self):
        """立即向所有监控中、且未在工作的任务发送文本；返回发送成功的 pane 列表。"""
        sent = []
        with self.lock:
            targets = [p for p in sorted(self.panes.values(), key=lambda p: p.target)
                       if p.session in self.selected and p.enabled
                       and p.state in (STOPPED, CAPACITY)]
            for pane in targets:
                if self._send(pane, self.clock(), manual=True):
                    sent.append(pane.target)
            if not targets:
                self.log("没有可发送的任务（均在工作中或已消失）")
        return sent

    # ---- 扫描 ---------------------------------------------------------------
    def refresh(self):
        """刷新 tmux 会话/pane 列表，并对每个 pane 做状态分类。"""
        with self.lock:
            cfg = dict(self.config)
        sessions = self.tmux.list_sessions()
        panes = self.tmux.list_panes()
        captures = {}
        for p in panes:
            captures[p["target"]] = self.tmux.capture(p["target"])
        now = self.clock()
        with self.lock:
            seen = set()
            agent_sessions = set()
            for p in panes:
                target = p["target"]
                seen.add(target)
                pane = self.panes.get(target)
                if pane is None:
                    pane = self.panes[target] = PaneState(target, p["session"])
                previous = pane.kind if pane.command == p["command"] else ""
                pane.command = p["command"]
                text = captures.get(target)
                if text is None:
                    pane.state, pane.detail = GONE, ""
                    continue
                pane.kind = detect_kind(p["command"], text, cfg, previous)
                if pane.kind:
                    agent_sessions.add(p["session"])
                self._observe(pane, text, now, cfg)
            for target in list(self.panes):
                if target not in seen:
                    del self.panes[target]
            # 有 agent 的会话排前面（稳定排序，其余保持原顺序）
            self.sessions = sorted(
                (dict(s, is_codex=s["name"] in agent_sessions,
                      selected=s["name"] in self.selected) for s in sessions),
                key=lambda s: not s["is_codex"])

    def _observe(self, pane, text, now, cfg):
        lines = [l.rstrip() for l in text.rstrip("\n").split("\n")]
        pane.preview = "\n".join(lines[-40:])
        # 只对"输入框上方"的内容做哈希：页脚（上下文百分比、时钟等）变化不算
        above = split_screen(text)[0]
        digest = hashlib.sha1(above.encode("utf-8", "replace")).hexdigest()
        changed = digest != pane.last_hash
        pane.last_hash = digest
        if changed:
            pane.output_changed_at = now
        if self._observe_composer(pane, text, now):
            changed = True
        pane.goal_visible = goal_achieved(text, cfg)
        if not pane.goal_visible:
            pane.goal_ack = False
        pane.state, pane.detail = classify(text, cfg)
        if pane.state == WORKING:
            if pane.stopped_since is not None:
                pane.note = "已恢复工作"
            pane.stopped_since = None
            pane.next_send_at = pane.wait_seconds = None
            return
        if changed or pane.stopped_since is None:
            # 内容变化（例如用户在输入、或刚刚又报错）→ 重新计时
            pane.stopped_since = now
            pane.next_send_at = pane.wait_seconds = None

    def _observe_composer(self, pane, text, now):
        """记录输入框内容；内容与上次不同则更新"最近变化时间"。"""
        current = extract_composer(text)
        changed = pane.composer_seen and current != pane.composer_text
        if changed:
            pane.composer_changed_at = now
        pane.composer_seen = True
        pane.composer_text = current
        return changed

    def tick(self):
        self.refresh()
        now = self.clock()
        with self.lock:
            for pane in self.panes.values():
                # 最后两行出现 Goal achieved → 暂停该任务，不再发送 continue
                if (pane.session in self.selected and pane.enabled
                        and pane.goal_visible and not pane.goal_ack):
                    self.set_pane_paused(pane.target, True, "检测到 Goal achieved")
            if not self.running:
                return
            cfg = self.config
            idle, quiet = cfg["idle_timeout"], cfg["composer_quiet"]
            for pane in self.panes.values():
                if pane.session not in self.selected or not pane.enabled:
                    continue
                if pane.state in (GONE, WAITING):
                    continue
                planned = pane.state in (STOPPED, CAPACITY) and not (
                    cfg["trigger"] == "capacity" and pane.state != CAPACITY)
                if planned:
                    if pane.stopped_since is None:
                        continue
                    if pane.next_send_at is None:
                        if now - pane.stopped_since >= cfg["stop_threshold"]:
                            pane.wait_seconds = self.rng.uniform(cfg["wait_min"], cfg["wait_max"])
                            pane.next_send_at = now + pane.wait_seconds
                            pane.note = f"停止超过 {cfg['stop_threshold']}s，将在 {int(pane.wait_seconds)}s 后发送"
                            self.log(f"{pane.target} {pane.note}")
                    elif now >= pane.next_send_at:
                        self._send(pane, now)
                elif (idle > 0 and pane.output_changed_at is not None
                        and now - pane.output_changed_at >= idle
                        and (pane.composer_changed_at is None
                             or now - pane.composer_changed_at >= quiet)):
                    # 输入框上方的画面长时间没有变化（卡住 / 未被识别的停止）→ 自动 continue
                    self._send(pane, now, reason=f"画面 {idle}s 无变化，")

    def _send(self, pane, now, manual=False, reason=""):
        cfg = self.config
        fresh = self.tmux.capture(pane.target)
        if fresh is None:
            return False
        if classify(fresh, cfg)[0] == WAITING:
            pane.note = "等待你确认，跳过发送"
            self.log(f"{pane.target} {pane.note}")
            return False
        quiet = cfg["composer_quiet"]
        if quiet > 0:
            self._observe_composer(pane, fresh, now)
            changed_at = pane.composer_changed_at
            if changed_at is not None and now - changed_at < quiet:
                pane.note = f"输入框内容在 {quiet} 秒内有变化，跳过发送"
                self.log(f"{pane.target} {pane.note}")
                if not manual:
                    # 静默期结束后再检查一次
                    pane.next_send_at = changed_at + quiet
                    pane.wait_seconds = pane.next_send_at - now
                return False
        ok = self.tmux.send(pane.target, cfg["send_text"])
        if ok:
            pane.send_count += 1
            pane.last_sent_at = now
            pane.note = f"{reason}已{'手动' if manual else '自动'}发送 \"{cfg['send_text']}\""
        else:
            pane.note = "发送失败"
        self.log(f"{pane.target} {pane.note}")
        # 发送后重新开始计时：若仍停止，会再次等待 阈值 + 随机时长
        pane.stopped_since = now
        pane.output_changed_at = now
        pane.next_send_at = pane.wait_seconds = None
        return ok

    # ---- 线程 ---------------------------------------------------------------
    def _session_summary(self, name, now):
        """会话卡片用的汇总：取会话里第一个 agent pane（没有则第一个 pane）。"""
        panes = [p for p in sorted(self.panes.values(), key=lambda p: p.target)
                 if p.session == name]
        main = next((p for p in panes if p.kind), panes[0] if panes else None)
        if main is None:
            return {"kind": "", "state": GONE, "paused": False, "goal": False,
                    "pause_reason": "", "send_in": None, "panes": 0}
        return {"kind": main.kind, "state": main.state, "paused": not main.enabled,
                "goal": main.goal_visible, "pause_reason": main.pause_reason,
                "send_in": None if main.next_send_at is None
                else max(0, int(main.next_send_at - now)),
                "panes": len(panes)}

    def snapshot(self):
        with self.lock:
            now = self.clock()
            return {
                "now": int(now),
                "running": self.running,
                "config": dict(self.config),
                "sessions": [dict(s, selected=s["name"] in self.selected,
                                  **self._session_summary(s["name"], now))
                             for s in self.sessions],
                "panes": [dict(p.to_dict(now), monitored=p.session in self.selected)
                          for p in sorted(self.panes.values(), key=lambda p: p.target)],
                "logs": list(self.logs)[-100:],
            }

    def run_forever(self):
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # 保证监控线程不会意外退出
                with self.lock:
                    self.log(f"扫描出错: {exc}")
            self._wake.wait(self.config["poll"])
            self._wake.clear()

    def start(self):
        t = threading.Thread(target=self.run_forever, daemon=True)
        t.start()
        return t

    def stop(self):
        self._stop.set()
        self._wake.set()
