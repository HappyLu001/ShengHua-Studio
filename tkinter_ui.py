# -*- coding: utf-8 -*-
"""
画外声 · AI 视频配音工作台 (纯 Python Tkinter / ttk 现代暗色重构版)
特性：
1. 统一碳黑/曜石灰专业剪辑配色，彻底消除原生 ttk 刺眼白边与深蓝断层
2. 使用 tk.Canvas 自绘现代组件：圆角按钮、分段胶囊标签页(替代 Notebook)、细长滑块、开关、暗色悬浮气泡(Tooltip)
3. 自绘时间轴波形轨道与可拖动播放头
4. 自动兼容 tkinterdnd2 拖拽导入（未安装时优雅降级，保证开箱即跑）
"""

import math
import tkinter as tk
from tkinter import ttk

# 尝试引入 tkinterdnd2，若当前环境未安装则自动回退到标准 Tk
try:
    from tkinterdnd2 import TkinterDnD, DND_FILES
    HAS_DND = True
    BaseTk = TkinterDnD.Tk
except ImportError:
    HAS_DND = False
    BaseTk = tk.Tk


# ==================== 全局设计规范 (Design Tokens) ====================
COLORS = {
    "bg_base": "#09090b",       # 最深画布底色
    "bg_panel": "#101014",      # 顶栏 / 侧栏 / 面板底色
    "bg_card": "#16161c",       # 卡片 / 输入框底色
    "bg_hover": "#20202a",      # 悬停态底色
    "border": "#24242f",        # 极细弱对比分割线（严禁使用刺眼白边）
    "accent": "#3b82f6",        # 主强调蓝
    "accent_hover": "#2563eb",  # 主蓝悬停
    "indigo": "#6366f1",        # AI 助手紫蓝
    "indigo_bg": "#1e1b4b",     # AI 浅紫底
    "rose": "#f43f5e",          # 播放头 / 删除红
    "emerald": "#10b981",       # 成功 / 已保存绿
    "text_main": "#f4f4f5",     # 主文字
    "text_sub": "#a1a1aa",      # 次级文字
    "text_dim": "#636370",      # 弱提示文字
}

FONT_FAMILY = "Microsoft YaHei UI"
FONT_MONO = "Consolas"


# ==================== 自绘现代组件库 ====================

class DarkTooltip:
    """现代暗色悬浮提示气泡（替代系统丑陋的默认提示）"""
    def __init__(self, widget, text, delay=350):
        self.widget = widget
        self.text = text
        self.delay = delay
        self.tip_win = None
        self.after_id = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event=None):
        self._cancel()
        self.after_id = self.widget.after(self.delay, self._show)

    def _cancel(self):
        if self.after_id:
            self.widget.after_cancel(self.after_id)
            self.after_id = None

    def _show(self):
        if self.tip_win or not self.text:
            return
        x = self.widget.winfo_rootx() + self.widget.winfo_width() // 2
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        self.tip_win = tw = tk.Toplevel(self.widget)
        tw.wm_overrideredirect(True)
        tw.attributes("-topmost", True)
        tw.configure(bg=COLORS["border"])

        frame = tk.Frame(tw, bg="#181820", padx=8, pady=4)
        frame.pack(padx=1, pady=1)
        tk.Label(
            frame, text=self.text, bg="#181820", fg=COLORS["text_main"],
            font=(FONT_FAMILY, 8)
        ).pack()

        tw.update_idletasks()
        tw_w = tw.winfo_reqwidth()
        tw.wm_geometry(f"+{max(4, x - tw_w // 2)}+{y}")

    def _hide(self, _event=None):
        self._cancel()
        if self.tip_win:
            self.tip_win.destroy()
            self.tip_win = None


def draw_rounded_rect(canvas, x1, y1, x2, y2, r=8, **kwargs):
    """在 Canvas 上绘制平滑圆角矩形"""
    r = min(r, (x2 - x1) / 2, (y2 - y1) / 2)
    points = [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1
    ]
    return canvas.create_polygon(points, smooth=True, **kwargs)


class RoundedButton(tk.Canvas):
    """自绘圆角现代按钮（支持边框、悬停高亮、图标文字）"""
    def __init__(
        self, parent, text="", command=None, width=96, height=30, radius=8,
        bg_color=COLORS["bg_card"], hover_color=COLORS["bg_hover"],
        fg_color=COLORS["text_main"], border_color=COLORS["border"],
        font=(FONT_FAMILY, 9), tooltip=None
    ):
        parent_bg = parent.cget("bg")
        super().__init__(
            parent, width=width, height=height, bg=parent_bg,
            highlightthickness=0, bd=0, cursor="hand2"
        )
        self.text = text
        self.command = command
        self.w = width
        self.h = height
        self.r = radius
        self.bg_color = bg_color
        self.hover_color = hover_color
        self.fg_color = fg_color
        self.border_color = border_color
        self.font = font
        self._hovered = False

        self._draw()
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonRelease-1>", self._on_click)
        if tooltip:
            DarkTooltip(self, tooltip)

    def _draw(self):
        self.delete("all")
        fill = self.hover_color if self._hovered else self.bg_color
        draw_rounded_rect(
            self, 1, 1, self.w - 1, self.h - 1, r=self.r,
            fill=fill, outline=self.border_color, width=1
        )
        self.create_text(
            self.w / 2, self.h / 2, text=self.text,
            fill=self.fg_color, font=self.font
        )

    def set_text(self, text):
        self.text = text
        self._draw()

    def set_colors(self, bg_color, hover_color=None, fg_color=None, border_color=None):
        self.bg_color = bg_color
        if hover_color:
            self.hover_color = hover_color
        if fg_color:
            self.fg_color = fg_color
        if border_color:
            self.border_color = border_color
        self._draw()

    def _on_enter(self, _e):
        self._hovered = True
        self._draw()

    def _on_leave(self, _e):
        self._hovered = False
        self._draw()

    def _on_click(self, _e):
        if self.command:
            self.command()


class ToggleSwitch(tk.Canvas):
    """现代胶囊滑动开关（替代丑陋的原生 Checkbutton）"""
    def __init__(self, parent, initial=True, active_color=COLORS["accent"], command=None):
        super().__init__(
            parent, width=38, height=20, bg=parent.cget("bg"),
            highlightthickness=0, bd=0, cursor="hand2"
        )
        self.state = initial
        self.active_color = active_color
        self.command = command
        self._draw()
        self.bind("<Button-1>", self._toggle)

    def _draw(self):
        self.delete("all")
        track_color = self.active_color if self.state else "#2c2c38"
        draw_rounded_rect(self, 1, 1, 37, 19, r=9, fill=track_color, outline="")
        cx = 28 if self.state else 10
        self.create_oval(cx - 7, 3, cx + 7, 17, fill="#ffffff", outline="")

    def _toggle(self, _e):
        self.state = not self.state
        self._draw()
        if self.command:
            self.command(self.state)


class ModernSlider(tk.Canvas):
    """自绘细长现代声学滑块（替代 clunky ttk.Scale）"""
    def __init__(self, parent, min_val=-50, max_val=50, init_val=0, width=220, command=None):
        super().__init__(
            parent, width=width, height=20, bg=parent.cget("bg"),
            highlightthickness=0, bd=0, cursor="hand2"
        )
        self.min_val = min_val
        self.max_val = max_val
        self.value = init_val
        self.command = command
        self.bind("<Configure>", lambda _e: self._draw())
        self.bind("<Button-1>", self._update_from_event)
        self.bind("<B1-Motion>", self._update_from_event)

    def set(self, val):
        self.value = max(self.min_val, min(self.max_val, val))
        self._draw()

    def _update_from_event(self, event):
        w = max(self.winfo_width(), 40)
        pad = 8
        ratio = max(0.0, min(1.0, (event.x - pad) / (w - pad * 2)))
        self.value = int(round(self.min_val + ratio * (self.max_val - self.min_val)))
        self._draw()
        if self.command:
            self.command(self.value)

    def _draw(self):
        self.delete("all")
        w = max(self.winfo_width(), 40)
        cy = 10
        pad = 8
        ratio = (self.value - self.min_val) / (self.max_val - self.min_val)
        knob_x = pad + ratio * (w - pad * 2)

        # 背景轨道
        self.create_line(pad, cy, w - pad, cy, fill="#272734", width=4, capstyle=tk.ROUND)
        # 激活进度
        self.create_line(pad, cy, knob_x, cy, fill=COLORS["accent"], width=4, capstyle=tk.ROUND)
        # 圆形滑块
        self.create_oval(
            knob_x - 6, cy - 6, knob_x + 6, cy + 6,
            fill=COLORS["accent"], outline="#ffffff", width=2
        )


class SegmentedTabs(tk.Frame):
    """现代分段胶囊标签栏（彻底替代丑陋的 ttk.Notebook）"""
    def __init__(self, parent, tabs, on_change):
        super().__init__(parent, bg=COLORS["bg_base"], padx=3, pady=3)
        self.configure(highlightbackground=COLORS["border"], highlightthickness=1)
        self.on_change = on_change
        self.buttons = {}
        self.active_key = tabs[0][0]

        for idx, (key, label) in enumerate(tabs):
            self.grid_columnconfigure(idx, weight=1)
            btn = tk.Label(
                self, text=label, font=(FONT_FAMILY, 9), pady=5, cursor="hand2",
                bg=COLORS["bg_base"], fg=COLORS["text_sub"]
            )
            btn.grid(row=0, column=idx, sticky="ew", padx=1)
            btn.bind("<Button-1>", lambda _e, k=key: self.select(k))
            self.buttons[key] = btn

        self.select(self.active_key, trigger=False)

    def select(self, key, trigger=True):
        self.active_key = key
        for k, btn in self.buttons.items():
            if k == key:
                btn.configure(bg=COLORS["bg_hover"], fg=COLORS["text_main"])
            else:
                btn.configure(bg=COLORS["bg_base"], fg=COLORS["text_sub"])
        if trigger and self.on_change:
            self.on_change(key)


# ==================== 主应用窗口 ====================

class ShenghuaApp(BaseTk):
    def __init__(self):
        super().__init__()
        self.title("画外声 · AI 视频配音工作台")
        self.geometry("1380x820")
        self.minsize(1160, 700)
        self.configure(bg=COLORS["bg_base"])

        # 核心交互状态
        self.total_duration = 24.0
        self.current_time = 0.0
        self.is_playing = False
        self.is_ai_audio = True
        self.is_portrait = False
        self.snap_enabled = True
        self.zoom_level = 100
        self.play_job = None

        self.subtitles = [
            {"id": 1, "start": 0.0, "end": 5.5, "role": "旁白 · 自然", "text": "欢迎来到全新一代智能声学产品发布会。"},
            {"id": 2, "start": 5.8, "end": 11.8, "role": "角色A · 激动", "text": "今天，我们将彻底重新定义空间音频与 AI 降噪的听觉边界。"},
            {"id": 3, "start": 12.2, "end": 18.0, "role": "解说 · 严肃", "text": "内置自研神经网络芯片，每秒可完成十亿次环境声场实时演算。"},
            {"id": 4, "start": 18.4, "end": 23.6, "role": "角色B · 温柔", "text": "让每一次聆听，都仿佛置身于静谧纯粹的音乐厅现场。"},
        ]

        self._setup_ttk_styles()
        self._build_topbar()
        self._build_workspace()
        self._render_subtitles()
        self._bind_shortcuts()

    def _setup_ttk_styles(self):
        """清洗 ttk 原生刺眼白边，统一为极简暗色风格"""
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        # 扁平化 Combobox（去掉亮白边框）
        style.configure(
            "Studio.TCombobox",
            fieldbackground=COLORS["bg_card"],
            background=COLORS["bg_hover"],
            foreground=COLORS["text_main"],
            arrowcolor=COLORS["text_sub"],
            bordercolor=COLORS["border"],
            lightcolor=COLORS["border"],
            darkcolor=COLORS["border"],
            padding=(8, 5),
            relief="flat"
        )
        style.map(
            "Studio.TCombobox",
            fieldbackground=[("readonly", COLORS["bg_card"])],
            selectbackground=[("readonly", COLORS["bg_card"])],
            selectforeground=[("readonly", COLORS["text_main"])],
            bordercolor=[("focus", COLORS["accent"])],
        )
        self.option_add("*TCombobox*Listbox.background", COLORS["bg_card"])
        self.option_add("*TCombobox*Listbox.foreground", COLORS["text_main"])
        self.option_add("*TCombobox*Listbox.selectBackground", COLORS["accent"])
        self.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        self.option_add("*TCombobox*Listbox.font", (FONT_FAMILY, 9))

        # 现代化无边框 Treeview 脚本表
        style.configure(
            "Studio.Treeview",
            background=COLORS["bg_base"],
            fieldbackground=COLORS["bg_base"],
            foreground=COLORS["text_main"],
            borderwidth=0,
            relief="flat",
            rowheight=34,
            font=(FONT_FAMILY, 9)
        )
        style.configure(
            "Studio.Treeview.Heading",
            background=COLORS["bg_panel"],
            foreground=COLORS["text_sub"],
            borderwidth=0,
            relief="flat",
            font=(FONT_FAMILY, 8, "bold"),
            padding=(8, 6)
        )
        style.map(
            "Studio.Treeview",
            background=[("selected", "#172554")],
            foreground=[("selected", "#ffffff")]
        )
        style.map("Studio.Treeview.Heading", background=[("active", COLORS["bg_card"])])

        # 极细暗色滚动条
        style.configure(
            "Studio.Vertical.TScrollbar",
            background="#272732",
            troughcolor=COLORS["bg_base"],
            bordercolor=COLORS["bg_base"],
            arrowcolor=COLORS["bg_base"],
            relief="flat",
            width=8
        )

    # ==================== 1. 顶部导航栏 ====================
    def _build_topbar(self):
        topbar = tk.Frame(self, bg=COLORS["bg_panel"], height=52)
        topbar.pack(side="top", fill="x")
        topbar.pack_propagate(False)

        # 底部分割线
        tk.Frame(self, bg=COLORS["border"], height=1).pack(side="top", fill="x")

        # 左侧：品牌 Logo + 项目状态 + 撤销/重做
        left = tk.Frame(topbar, bg=COLORS["bg_panel"])
        left.pack(side="left", padx=14, fill="y")

        logo_badge = tk.Canvas(left, width=30, height=30, bg=COLORS["bg_panel"], highlightthickness=0)
        logo_badge.pack(side="left", pady=11)
        draw_rounded_rect(logo_badge, 1, 1, 29, 29, r=8, fill=COLORS["accent"], outline="")
        logo_badge.create_text(15, 15, text="声", fill="#ffffff", font=(FONT_FAMILY, 11, "bold"))

        title_box = tk.Frame(left, bg=COLORS["bg_panel"])
        title_box.pack(side="left", padx=(8, 12))
        tk.Label(
            title_box, text="画外声  OffVox", bg=COLORS["bg_panel"], fg=COLORS["text_main"],
            font=(FONT_FAMILY, 10, "bold")
        ).pack(anchor="w")
        tk.Label(
            title_box, text="AI 视频配音工作台", bg=COLORS["bg_panel"], fg=COLORS["text_dim"],
            font=(FONT_FAMILY, 7)
        ).pack(anchor="w")

        # 分隔线
        tk.Frame(left, bg=COLORS["border"], width=1, height=20).pack(side="left", padx=6)

        tk.Label(
            left, text="●  产品宣传片_AI配音版.shproj", bg=COLORS["bg_panel"],
            fg=COLORS["text_sub"], font=(FONT_FAMILY, 9)
        ).pack(side="left", padx=(6, 12))

        RoundedButton(
            left, text="↩", width=30, height=26, radius=6,
            command=lambda: self.show_toast("已撤销上一步操作"), tooltip="撤销 (Ctrl+Z)"
        ).pack(side="left", padx=2)
        RoundedButton(
            left, text="↪", width=30, height=26, radius=6,
            command=lambda: self.show_toast("已重做上一步操作"), tooltip="重做 (Ctrl+Y)"
        ).pack(side="left", padx=2)

        # 右侧：轻量项目管理 + 导出视频主按钮
        right = tk.Frame(topbar, bg=COLORS["bg_panel"])
        right.pack(side="right", padx=14)

        for label in ("新建", "打开", "保存"):
            RoundedButton(
                right, text=label, width=54, height=28, radius=7,
                bg_color=COLORS["bg_panel"], hover_color=COLORS["bg_hover"],
                border_color=COLORS["bg_panel"], fg_color=COLORS["text_sub"],
                command=lambda l=label: self.show_toast(f"已触发「{l}项目」")
            ).pack(side="left", padx=2)

        RoundedButton(
            right, text="↑  导出视频", width=96, height=30, radius=8,
            bg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            border_color=COLORS["accent"], fg_color="#ffffff",
            font=(FONT_FAMILY, 9, "bold"),
            command=lambda: self.show_toast("正在准备渲染导出成片...", COLORS["emerald"])
        ).pack(side="left", padx=(10, 0))

    # ==================== 2. 主工作区布局 ====================
    def _build_workspace(self):
        body = tk.Frame(self, bg=COLORS["bg_base"])
        body.pack(side="top", fill="both", expand=True)

        # 2.1 最左侧极简导航栏
        self._build_nav_rail(body)
        tk.Frame(body, bg=COLORS["border"], width=1).pack(side="left", fill="y")

        # 2.2 左侧媒体素材库
        self._build_media_library(body)
        tk.Frame(body, bg=COLORS["border"], width=1).pack(side="left", fill="y")

        # 2.4 右侧属性检查器（先 pack 右侧，保证中间自适应占满）
        self._build_right_inspector(body)
        tk.Frame(body, bg=COLORS["border"], width=1).pack(side="right", fill="y")

        # 2.3 中央主创作区（预览 + 时间轴 + 脚本）
        center = tk.Frame(body, bg=COLORS["bg_base"])
        center.pack(side="left", fill="both", expand=True)
        self._build_preview_area(center)
        self._build_timeline_area(center)
        self._build_script_area(center)

    def _build_nav_rail(self, parent):
        rail = tk.Frame(parent, bg=COLORS["bg_panel"], width=56)
        rail.pack(side="left", fill="y")
        rail.pack_propagate(False)

        items = [("🎬\n媒体", True, "voice"), ("💬\n字幕", False, "subtitle"), ("🎙\n配音", False, "voice"), ("📤\n导出", False, "engine")]
        for text, active, tab_key in items:
            bg = "#172554" if active else COLORS["bg_panel"]
            fg = "#60a5fa" if active else COLORS["text_sub"]
            bdr = "#1d4ed8" if active else COLORS["bg_panel"]
            RoundedButton(
                rail, text=text, width=42, height=44, radius=10,
                bg_color=bg, hover_color=COLORS["bg_hover"],
                fg_color=fg, border_color=bdr, font=(FONT_FAMILY, 8),
                command=lambda k=tab_key: self.inspector_tabs.select(k)
            ).pack(pady=(8, 0))

        # 底部设置/帮助
        RoundedButton(
            rail, text="?", width=36, height=32, radius=8,
            bg_color=COLORS["bg_panel"], border_color=COLORS["bg_panel"],
            fg_color=COLORS["text_dim"], tooltip="快捷键：空格播放/暂停",
            command=lambda: self.show_toast("快捷键：空格播放/暂停")
        ).pack(side="bottom", pady=(0, 10))
        RoundedButton(
            rail, text="⚙", width=36, height=32, radius=8,
            bg_color=COLORS["bg_panel"], border_color=COLORS["bg_panel"],
            fg_color=COLORS["text_dim"], tooltip="打开 AI 引擎与偏好设置",
            command=lambda: self.inspector_tabs.select("engine")
        ).pack(side="bottom", pady=2)

    def _build_media_library(self, parent):
        media = tk.Frame(parent, bg=COLORS["bg_panel"], width=215)
        media.pack(side="left", fill="y")
        media.pack_propagate(False)

        header = tk.Frame(media, bg=COLORS["bg_panel"], height=40)
        header.pack(fill="x", padx=12)
        header.pack_propagate(False)
        tk.Label(header, text="媒体库", bg=COLORS["bg_panel"], fg=COLORS["text_main"], font=(FONT_FAMILY, 9, "bold")).pack(side="left", pady=10)
        tk.Label(header, text="视频素材", bg=COLORS["bg_panel"], fg=COLORS["text_dim"], font=(FONT_FAMILY, 8)).pack(side="right", pady=10)
        tk.Frame(media, bg=COLORS["border"], height=1).pack(fill="x")

        content = tk.Frame(media, bg=COLORS["bg_panel"], padx=12, pady=12)
        content.pack(fill="both", expand=True)

        RoundedButton(
            content, text="+  导入视频素材", width=190, height=34, radius=9,
            bg_color="#172554", hover_color="#1e3a8a",
            fg_color="#93c5fd", border_color="#1d4ed8",
            command=lambda: self.show_toast("已打开本地视频文件选择器")
        ).pack(fill="x", pady=(0, 10))

        # 虚线拖拽区（支持 tkinterdnd2）
        drop_canvas = tk.Canvas(content, width=190, height=106, bg=COLORS["bg_panel"], highlightthickness=0, cursor="hand2")
        drop_canvas.pack(fill="x", pady=(0, 14))
        draw_rounded_rect(drop_canvas, 2, 2, 188, 104, r=10, fill=COLORS["bg_base"], outline="#2f2f3d", dash=(4, 4))
        drop_canvas.create_text(95, 34, text="☁", fill=COLORS["accent"], font=(FONT_FAMILY, 16))
        drop_canvas.create_text(95, 62, text="拖拽视频到这里", fill=COLORS["text_main"], font=(FONT_FAMILY, 9))
        drop_canvas.create_text(95, 82, text="MP4 · MOV · MKV · AVI", fill=COLORS["text_dim"], font=(FONT_FAMILY, 7))
        drop_canvas.bind("<Button-1>", lambda _e: self.show_toast("可点击导入或直接拖入视频文件"))

        if HAS_DND:
            try:
                drop_canvas.drop_target_register(DND_FILES)
                drop_canvas.dnd_bind("<<Drop>>", lambda e: self.show_toast(f"已拖入素材: {e.data}", COLORS["emerald"]))
            except Exception:
                pass

        tk.Label(content, text="已导入素材 (1)", bg=COLORS["bg_panel"], fg=COLORS["text_dim"], font=(FONT_FAMILY, 8)).pack(anchor="w", pady=(0, 6))

        # 示例素材卡片
        card = tk.Frame(content, bg=COLORS["bg_card"], highlightbackground="#1d4ed8", highlightthickness=1, padx=8, pady=8)
        card.pack(fill="x")
        tk.Label(card, text="▶  发布会主视频_4K.mp4", bg=COLORS["bg_card"], fg=COLORS["text_main"], font=(FONT_FAMILY, 8, "bold")).pack(anchor="w")
        tk.Label(card, text="1920×1080 · 60fps · 00:24", bg=COLORS["bg_card"], fg=COLORS["text_dim"], font=(FONT_MONO, 7)).pack(anchor="w", pady=(3, 0))

    # ==================== 2.3 中央：预览 + 时间轴 + 脚本 ====================
    def _build_preview_area(self, parent):
        preview_wrap = tk.Frame(parent, bg=COLORS["bg_base"])
        preview_wrap.pack(side="top", fill="both", expand=True)

        # 舞台画布
        stage = tk.Frame(preview_wrap, bg="#070709")
        stage.pack(fill="both", expand=True, padx=16, pady=12)

        self.video_frame = tk.Frame(stage, bg="#0c101c", highlightbackground=COLORS["border"], highlightthickness=1)
        self.video_frame.place(relx=0.5, rely=0.5, anchor="center", relwidth=0.78, relheight=0.92)

        self.audio_badge = tk.Label(
            self.video_frame, text="● AI 配音监听中", bg="#172554", fg="#93c5fd",
            font=(FONT_FAMILY, 8), padx=8, pady=3
        )
        self.audio_badge.place(x=12, y=12)

        tk.Label(
            self.video_frame, text="智能硬件发布会 · 画面预览",
            bg="#0c101c", fg=COLORS["text_main"], font=(FONT_FAMILY, 12, "bold")
        ).place(relx=0.5, rely=0.44, anchor="center")
        tk.Label(
            self.video_frame, text="点击下方播放按钮，体验配音与实时字幕同步",
            bg="#0c101c", fg=COLORS["text_dim"], font=(FONT_FAMILY, 9)
        ).place(relx=0.5, rely=0.55, anchor="center")

        self.live_sub_label = tk.Label(
            self.video_frame, text=self.subtitles[0]["text"],
            bg="#09090b", fg="#ffffff", font=(FONT_FAMILY, 11),
            padx=14, pady=5
        )
        self.live_sub_label.place(relx=0.5, rely=0.88, anchor="center")

        # 播放控制条
        ctrl = tk.Frame(preview_wrap, bg=COLORS["bg_panel"], height=42)
        ctrl.pack(side="bottom", fill="x")
        ctrl.pack_propagate(False)
        tk.Frame(preview_wrap, bg=COLORS["border"], height=1).pack(side="bottom", fill="x")

        self.time_label = tk.Label(
            ctrl, text="00:00:00.00  /  00:00:24.00",
            bg=COLORS["bg_panel"], fg="#60a5fa", font=(FONT_MONO, 9)
        )
        self.time_label.pack(side="left", padx=14)

        # 居中播放控制
        mid = tk.Frame(ctrl, bg=COLORS["bg_panel"])
        mid.place(relx=0.5, rely=0.5, anchor="center")
        RoundedButton(mid, text="⏮", width=30, height=28, radius=7, bg_color=COLORS["bg_panel"], border_color=COLORS["bg_panel"], command=lambda: self.seek(0)).pack(side="left", padx=3)
        self.play_btn = RoundedButton(
            mid, text="▶", width=34, height=30, radius=15,
            bg_color="#ffffff", hover_color=COLORS["accent"], fg_color="#09090b",
            border_color="#ffffff", font=(FONT_FAMILY, 10, "bold"),
            command=self.toggle_play, tooltip="播放 / 暂停 (空格)"
        )
        self.play_btn.pack(side="left", padx=4)
        RoundedButton(mid, text="⏭", width=30, height=28, radius=7, bg_color=COLORS["bg_panel"], border_color=COLORS["bg_panel"], command=lambda: self.seek(24)).pack(side="left", padx=3)

        # 右侧 A/B 对比 + 画幅切换
        right = tk.Frame(ctrl, bg=COLORS["bg_panel"])
        right.pack(side="right", padx=12)

        self.ab_btn = RoundedButton(
            right, text="🎧 AI 配音", width=84, height=26, radius=7,
            bg_color="#172554", hover_color="#1e3a8a", fg_color="#93c5fd",
            border_color="#1d4ed8", font=(FONT_FAMILY, 8),
            command=self.toggle_ab_audio, tooltip="一键切换视频原声与 AI 配音对比"
        )
        self.ab_btn.pack(side="left", padx=3)

        self.aspect_btn = RoundedButton(
            right, text="16:9", width=52, height=26, radius=7,
            bg_color=COLORS["bg_card"], fg_color=COLORS["text_sub"],
            font=(FONT_MONO, 8), command=self.toggle_aspect, tooltip="切换横屏 16:9 / 竖屏 9:16"
        )
        self.aspect_btn.pack(side="left", padx=3)

    def _build_timeline_area(self, parent):
        tk.Frame(parent, bg=COLORS["border"], height=1).pack(fill="x")
        tl_wrap = tk.Frame(parent, bg=COLORS["bg_panel"], height=118)
        tl_wrap.pack(fill="x")
        tl_wrap.pack_propagate(False)

        # 顶部工具与刻度提示条
        bar = tk.Frame(tl_wrap, bg=COLORS["bg_panel"], height=26)
        bar.pack(fill="x")
        bar.pack_propagate(False)
        tk.Label(bar, text="多轨时间轴", bg=COLORS["bg_panel"], fg=COLORS["text_dim"], font=(FONT_FAMILY, 8)).pack(side="left", padx=12)

        tl_tools = tk.Frame(bar, bg=COLORS["bg_panel"])
        tl_tools.pack(side="right", padx=10)
        self.snap_btn = RoundedButton(
            tl_tools, text="🧲 磁吸", width=58, height=20, radius=5,
            bg_color="#172554", fg_color="#93c5fd", border_color="#1d4ed8",
            font=(FONT_FAMILY, 7), command=self.toggle_snap
        )
        self.snap_btn.pack(side="left", padx=3)
        RoundedButton(tl_tools, text="-", width=22, height=20, radius=5, font=(FONT_MONO, 8), command=lambda: self.zoom_tl(-20)).pack(side="left", padx=1)
        self.zoom_lbl = tk.Label(tl_tools, text="100%", bg=COLORS["bg_panel"], fg=COLORS["text_sub"], font=(FONT_MONO, 8), width=5)
        self.zoom_lbl.pack(side="left")
        RoundedButton(tl_tools, text="+", width=22, height=20, radius=5, font=(FONT_MONO, 8), command=lambda: self.zoom_tl(20)).pack(side="left", padx=1)

        tk.Frame(tl_wrap, bg=COLORS["border"], height=1).pack(fill="x")

        # 自绘波形与字幕轨道 Canvas
        self.tl_canvas = tk.Canvas(tl_wrap, bg="#0d0d11", highlightthickness=0, cursor="sb_h_double_arrow")
        self.tl_canvas.pack(fill="both", expand=True)
        self.tl_canvas.bind("<Configure>", lambda _e: self._draw_timeline())
        self.tl_canvas.bind("<Button-1>", self._on_timeline_click)
        self.tl_canvas.bind("<B1-Motion>", self._on_timeline_click)

    def _draw_timeline(self):
        c = self.tl_canvas
        c.delete("all")
        w = max(c.winfo_width(), 300)
        h = max(c.winfo_height(), 80)
        header_w = 82

        # 左侧轨道标签区
        c.create_rectangle(0, 0, header_w, h, fill=COLORS["bg_panel"], outline="")
        c.create_line(header_w, 0, header_w, h, fill=COLORS["border"])
        c.create_text(41, 30, text="配音轨", fill=COLORS["text_main"], font=(FONT_FAMILY, 8))
        c.create_text(41, 68, text="字幕轨", fill=COLORS["text_sub"], font=(FONT_FAMILY, 8))

        track_w = w - header_w - 16
        # 时间刻度
        for sec in (0, 6, 12, 18, 24):
            x = header_w + 8 + (sec / self.total_duration) * track_w
            c.create_text(x, 8, text=f"00:{sec:02d}", fill=COLORS["text_dim"], font=(FONT_MONO, 7))

        # 轨道 1：圆角配音波形块
        draw_rounded_rect(c, header_w + 8, 18, header_w + 8 + track_w, 46, r=6, fill="#111d38", outline="#2563eb")
        steps = max(40, int(track_w // 5))
        for i in range(steps):
            x = header_w + 12 + i * (track_w - 8) / steps
            amp = 3 + abs(math.sin(i * 0.45) * math.cos(i * 0.17)) * 10
            c.create_line(x, 32 - amp, x, 32 + amp, fill="#3b82f6", width=1.5)
        c.create_text(header_w + 52, 32, text="云希 · 男声", fill="#dbeafe", font=(FONT_FAMILY, 7, "bold"))

        # 轨道 2：字幕片段条
        for sub in self.subtitles:
            x1 = header_w + 8 + (sub["start"] / self.total_duration) * track_w
            x2 = header_w + 8 + (sub["end"] / self.total_duration) * track_w
            draw_rounded_rect(c, x1, 54, max(x1 + 14, x2 - 3), 80, r=5, fill="#1c1c28", outline="#3f3f52")
            c.create_text((x1 + x2) / 2, 67, text=sub["text"][:10] + "...", fill=COLORS["text_sub"], font=(FONT_FAMILY, 7))

        # 红色播放头
        px = header_w + 8 + (self.current_time / self.total_duration) * track_w
        c.create_line(px, 0, px, h, fill=COLORS["rose"], width=2)
        c.create_polygon(px - 5, 0, px + 5, 0, px, 7, fill=COLORS["rose"], outline="")

    def _build_script_area(self, parent):
        tk.Frame(parent, bg=COLORS["border"], height=1).pack(fill="x")
        script_wrap = tk.Frame(parent, bg=COLORS["bg_base"], height=230)
        script_wrap.pack(fill="both", expand=False)
        script_wrap.pack_propagate(False)

        # 脚本顶部工具栏（精简收纳，不再堆砌）
        bar = tk.Frame(script_wrap, bg=COLORS["bg_panel"], height=40)
        bar.pack(fill="x")
        bar.pack_propagate(False)

        tk.Label(bar, text="字幕与配音脚本", bg=COLORS["bg_panel"], fg=COLORS["text_main"], font=(FONT_FAMILY, 9, "bold")).pack(side="left", padx=(14, 8))
        self.sub_count_lbl = tk.Label(bar, text="4 条", bg=COLORS["bg_card"], fg=COLORS["text_sub"], font=(FONT_MONO, 8), padx=6, pady=2)
        self.sub_count_lbl.pack(side="left")

        btns = tk.Frame(bar, bg=COLORS["bg_panel"])
        btns.pack(side="right", padx=12)

        RoundedButton(
            btns, text="✨ AI 助手 ▾", width=94, height=26, radius=7,
            bg_color=COLORS["indigo_bg"], hover_color="#312e81",
            fg_color="#a5b4fc", border_color="#4338ca", font=(FONT_FAMILY, 8, "bold"),
            command=self._show_ai_menu, tooltip="AI 生成字幕 / 润色控字数 / 双语翻译"
        ).pack(side="left", padx=3)

        RoundedButton(
            btns, text="+ 添加", width=62, height=26, radius=7,
            command=self.add_subtitle, font=(FONT_FAMILY, 8)
        ).pack(side="left", padx=3)

        RoundedButton(
            btns, text="SRT ▾", width=56, height=26, radius=7,
            command=lambda: self.show_toast("已导出标准 SRT 字幕文件", COLORS["emerald"]),
            font=(FONT_FAMILY, 8), tooltip="导入 / 导出 SRT 字幕"
        ).pack(side="left", padx=3)

        tk.Frame(script_wrap, bg=COLORS["border"], height=1).pack(fill="x")

        # 脚本列表区
        tree_wrap = tk.Frame(script_wrap, bg=COLORS["bg_base"])
        tree_wrap.pack(fill="both", expand=True, padx=6, pady=4)

        cols = ("idx", "time", "role", "text", "chars")
        self.tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", style="Studio.Treeview", selectmode="browse")
        self.tree.heading("idx", text="#")
        self.tree.heading("time", text="时间范围")
        self.tree.heading("role", text="角色 · 情绪")
        self.tree.heading("text", text="配音脚本内容（单击定位时间轴）")
        self.tree.heading("chars", text="字数")

        self.tree.column("idx", width=42, anchor="center", stretch=False)
        self.tree.column("time", width=120, anchor="center", stretch=False)
        self.tree.column("role", width=100, anchor="center", stretch=False)
        self.tree.column("text", width=420, anchor="w", stretch=True)
        self.tree.column("chars", width=56, anchor="center", stretch=False)

        sb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview, style="Studio.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)

    # ==================== 2.4 右侧属性检查器（标签页彻底重构） ====================
    def _build_right_inspector(self, parent):
        inspector = tk.Frame(parent, bg=COLORS["bg_panel"], width=306)
        inspector.pack(side="right", fill="y")
        inspector.pack_propagate(False)

        # 顶部现代分段胶囊标签
        tab_wrap = tk.Frame(inspector, bg=COLORS["bg_panel"], padx=12, pady=10)
        tab_wrap.pack(fill="x")
        self.inspector_tabs = SegmentedTabs(
            tab_wrap,
            [("voice", "配音音色"), ("subtitle", "字幕样式"), ("engine", "AI 引擎")],
            on_change=self._switch_inspector_panel
        )
        self.inspector_tabs.pack(fill="x")
        tk.Frame(inspector, bg=COLORS["border"], height=1).pack(fill="x")

        # 底部固定收口主操作按钮
        bottom_bar = tk.Frame(inspector, bg=COLORS["bg_panel"], padx=12, pady=12)
        bottom_bar.pack(side="bottom", fill="x")
        tk.Frame(inspector, bg=COLORS["border"], height=1).pack(side="bottom", fill="x")
        RoundedButton(
            bottom_bar, text="↻  批量重新合成全部配音", width=280, height=36, radius=10,
            bg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            border_color=COLORS["accent"], fg_color="#ffffff",
            font=(FONT_FAMILY, 9, "bold"),
            command=lambda: self.show_toast("已重新合成全部 4 条 AI 配音并更新波形", COLORS["emerald"])
        ).pack(fill="x")

        # 中间三标签内容容器
        self.panel_host = tk.Frame(inspector, bg=COLORS["bg_panel"])
        self.panel_host.pack(fill="both", expand=True, padx=12, pady=10)
        self.panels = {}

        self._build_tab_voice()
        self._build_tab_subtitle()
        self._build_tab_engine()
        self._switch_inspector_panel("voice")

    def _make_card(self, parent, title=None):
        card = tk.Frame(parent, bg=COLORS["bg_card"], highlightbackground=COLORS["border"], highlightthickness=1, padx=12, pady=10)
        card.pack(fill="x", pady=(0, 10))
        if title:
            tk.Label(card, text=title, bg=COLORS["bg_card"], fg=COLORS["text_main"], font=(FONT_FAMILY, 9, "bold")).pack(anchor="w", pady=(0, 8))
        return card

    def _build_tab_voice(self):
        p = tk.Frame(self.panel_host, bg=COLORS["bg_panel"])
        self.panels["voice"] = p

        # 1. 音色选择 + 克隆 + 试听
        tk.Label(p, text="AI 主讲音色", bg=COLORS["bg_panel"], fg=COLORS["text_sub"], font=(FONT_FAMILY, 8, "bold")).pack(anchor="w", pady=(0, 6))
        row = tk.Frame(p, bg=COLORS["bg_panel"])
        row.pack(fill="x", pady=(0, 12))

        self.voice_var = tk.StringVar(value="云希 (男) · 阳光沉稳")
        cb = ttk.Combobox(
            row, textvariable=self.voice_var, state="readonly", style="Studio.TCombobox",
            values=["云希 (男) · 阳光沉稳", "晓晓 (女) · 温暖自然", "云扬 (男) · 专业解说", "晓伊 (女) · 活泼亲切"]
        )
        cb.pack(side="left", fill="x", expand=True, padx=(0, 6))

        RoundedButton(
            row, text="🧬", width=30, height=30, radius=8,
            bg_color=COLORS["indigo_bg"], hover_color="#312e81", fg_color="#a5b4fc", border_color="#4338ca",
            tooltip="克隆我的专属声音", command=lambda: self.show_toast("已打开声音克隆样本上传面板")
        ).pack(side="left", padx=(0, 4))

        RoundedButton(
            row, text="试听", width=48, height=30, radius=8,
            bg_color=COLORS["accent"], hover_color=COLORS["accent_hover"], border_color=COLORS["accent"],
            fg_color="#ffffff", command=lambda: self.show_toast(f"正在试听：{self.voice_var.get()}")
        ).pack(side="left")

        # 2. 声学微调滑块卡片（解决之前挤在一行被截断的问题）
        card_tune = self._make_card(p, "声学微调")
        self._add_slider_row(card_tune, "语速", -50, 50, 10, "%")
        self._add_slider_row(card_tune, "音量增益", -50, 50, 0, "%")
        self._add_slider_row(card_tune, "音调起伏", -20, 20, 0, "Hz")

        # 3. 混音与人声处理开关卡片
        card_mix = self._make_card(p, "混音与人声处理")
        self._add_toggle_row(card_mix, "AI 人声分离 (保留原 BGM)", True, COLORS["indigo"])
        self._add_toggle_row(card_mix, "导出时生成 AI 配音", True, COLORS["accent"])
        self._add_toggle_row(card_mix, "配音时完全静音原视频", False, COLORS["accent"])

    def _build_tab_subtitle(self):
        p = tk.Frame(self.panel_host, bg=COLORS["bg_panel"])
        self.panels["subtitle"] = p

        card_font = self._make_card(p, "字号与排版")
        self._add_slider_row(card_font, "主字幕字号", 24, 64, 42, "px")
        self._add_slider_row(card_font, "双语/注释字号", 16, 44, 30, "px")

        card_out = self._make_card(p, "字幕输出选项")
        self._add_toggle_row(card_out, "硬字幕烧录至画面", True, COLORS["accent"])
        self._add_toggle_row(card_out, "背景毛玻璃底框", True, COLORS["accent"])

    def _build_tab_engine(self):
        p = tk.Frame(self.panel_host, bg=COLORS["bg_panel"])
        self.panels["engine"] = p

        card_vl = self._make_card(p, "视频内容理解模型")
        tk.Label(card_vl, text="推理服务", bg=COLORS["bg_card"], fg=COLORS["text_sub"], font=(FONT_FAMILY, 8)).pack(anchor="w")
        ttk.Combobox(
            card_vl, state="readonly", style="Studio.TCombobox",
            values=["本地离线视觉引擎 (默认)", "OpenAI Compatible API"]
        ).pack(fill="x", pady=(4, 8))

        tk.Label(card_vl, text="TTS 配音回退链", bg=COLORS["bg_card"], fg=COLORS["text_sub"], font=(FONT_FAMILY, 8)).pack(anchor="w")
        ttk.Combobox(
            card_vl, state="readonly", style="Studio.TCombobox",
            values=["自动回退 (Edge → 阿里云 → OpenAI)", "仅使用 Edge Neural TTS"]
        ).pack(fill="x", pady=(4, 10))

        RoundedButton(
            card_vl, text="测试引擎连通性", width=250, height=30, radius=7,
            command=lambda: self.show_toast("引擎连通性测试通过 (延迟 18ms)", COLORS["emerald"])
        ).pack(fill="x")

    def _add_slider_row(self, parent, label, min_v, max_v, init_v, unit):
        head = tk.Frame(parent, bg=COLORS["bg_card"])
        head.pack(fill="x", pady=(4, 0))
        tk.Label(head, text=label, bg=COLORS["bg_card"], fg=COLORS["text_sub"], font=(FONT_FAMILY, 8)).pack(side="left")
        prefix = "+" if init_v >= 0 and min_v < 0 else ""
        val_lbl = tk.Label(head, text=f"{prefix}{init_v}{unit}", bg=COLORS["bg_card"], fg="#60a5fa", font=(FONT_MONO, 8))
        val_lbl.pack(side="right")

        def on_change(v):
            p = "+" if v >= 0 and min_v < 0 else ""
            val_lbl.configure(text=f"{p}{v}{unit}")

        slider = ModernSlider(parent, min_v, max_v, init_v, width=240, command=on_change)
        slider.pack(fill="x", pady=(2, 6))

    def _add_toggle_row(self, parent, label, initial, color):
        row = tk.Frame(parent, bg=COLORS["bg_card"])
        row.pack(fill="x", pady=5)
        tk.Label(row, text=label, bg=COLORS["bg_card"], fg=COLORS["text_main"], font=(FONT_FAMILY, 8)).pack(side="left")
        ToggleSwitch(
            row, initial=initial, active_color=color,
            command=lambda s: self.show_toast(f"{label}：{'已开启' if s else '已关闭'}")
        ).pack(side="right")

    def _switch_inspector_panel(self, key):
        for k, panel in self.panels.items():
            if k == key:
                panel.pack(fill="both", expand=True)
            else:
                panel.pack_forget()

    # ==================== 交互逻辑 ====================
    def _render_subtitles(self):
        for item in self.tree.get_children():
            self.tree.delete(item)
        for i, s in enumerate(self.subtitles, 1):
            t_range = f"{s['start']:04.1f}s → {s['end']:04.1f}s"
            self.tree.insert("", "end", iid=str(s["id"]), values=(f"{i:02d}", t_range, s["role"], s["text"], f"{len(s['text'])}字"))
        self.sub_count_lbl.configure(text=f"{len(self.subtitles)} 条")
        self._draw_timeline()

    def _on_tree_select(self, _e):
        sel = self.tree.selection()
        if not sel:
            return
        sid = int(sel[0])
        for s in self.subtitles:
            if s["id"] == sid:
                self.seek(s["start"] + 0.1)
                break

    def _on_timeline_click(self, event):
        w = max(self.tl_canvas.winfo_width(), 300)
        header_w = 82
        track_w = max(1, w - header_w - 16)
        ratio = max(0.0, min(1.0, (event.x - header_w - 8) / track_w))
        self.seek(ratio * self.total_duration)

    def seek(self, sec):
        self.current_time = max(0.0, min(self.total_duration, sec))
        m = int(self.current_time // 60)
        s = int(self.current_time % 60)
        cs = int((self.current_time % 1) * 100)
        self.time_label.configure(text=f"00:{m:02d}:{s:02d}.{cs:02d}  /  00:00:24.00")

        # 实时同步画面字幕
        matched = next((x for x in self.subtitles if x["start"] <= self.current_time <= x["end"]), None)
        self.live_sub_label.configure(text=matched["text"] if matched else "")
        self._draw_timeline()

    def toggle_play(self):
        self.is_playing = not self.is_playing
        self.play_btn.set_text("❚❚" if self.is_playing else "▶")
        if self.is_playing:
            if self.current_time >= self.total_duration:
                self.current_time = 0.0
            self._tick_play()
        elif self.play_job:
            self.after_cancel(self.play_job)

    def _tick_play(self):
        if not self.is_playing:
            return
        if self.current_time >= self.total_duration:
            self.toggle_play()
            return
        self.seek(self.current_time + 0.1)
        self.play_job = self.after(100, self._tick_play)

    def toggle_ab_audio(self):
        self.is_ai_audio = not self.is_ai_audio
        if self.is_ai_audio:
            self.ab_btn.set_text("🎧 AI 配音")
            self.ab_btn.set_colors("#172554", "#1e3a8a", "#93c5fd", "#1d4ed8")
            self.audio_badge.configure(text="● AI 配音监听中", bg="#172554", fg="#93c5fd")
        else:
            self.ab_btn.set_text("🔊 视频原声")
            self.ab_btn.set_colors("#451a03", "#78350f", "#fcd34d", "#b45309")
            self.audio_badge.configure(text="● 原视频声音对比", bg="#451a03", fg="#fcd34d")

    def toggle_aspect(self):
        self.is_portrait = not self.is_portrait
        if self.is_portrait:
            self.aspect_btn.set_text("9:16")
            self.video_frame.place_configure(relwidth=0.28, relheight=0.92)
        else:
            self.aspect_btn.set_text("16:9")
            self.video_frame.place_configure(relwidth=0.78, relheight=0.92)

    def toggle_snap(self):
        self.snap_enabled = not self.snap_enabled
        if self.snap_enabled:
            self.snap_btn.set_colors("#172554", "#1e3a8a", "#93c5fd", "#1d4ed8")
        else:
            self.snap_btn.set_colors(COLORS["bg_card"], COLORS["bg_hover"], COLORS["text_dim"], COLORS["border"])

    def zoom_tl(self, delta):
        self.zoom_level = max(60, min(200, self.zoom_level + delta))
        self.zoom_lbl.configure(text=f"{self.zoom_level}%")

    def _show_ai_menu(self):
        menu = tk.Menu(self, tearoff=0, bg=COLORS["bg_card"], fg=COLORS["text_main"], activebackground=COLORS["accent"], activeforeground="#ffffff", bd=0)
        menu.add_command(label="✨  AI 生成内容字幕", command=lambda: self.show_toast("AI 视觉关键帧已生成最新配音稿", COLORS["emerald"]))
        menu.add_command(label="✂  AI 润色 / 控字数", command=lambda: self.show_toast("已完成口语化润色并精简字数", COLORS["emerald"]))
        menu.add_command(label="🌐  一键中英双语翻译", command=lambda: self.show_toast("已生成中英双语对照字幕", COLORS["emerald"]))
        menu.tk_popup(self.winfo_pointerx(), self.winfo_pointery())

    def add_subtitle(self):
        new_id = max([s["id"] for s in self.subtitles], default=0) + 1
        self.subtitles.append({"id": new_id, "start": 20.0, "end": 23.5, "role": "旁白 · 自然", "text": "在此输入新的 AI 配音文案..."})
        self._render_subtitles()
        self.show_toast("已添加新字幕片段", COLORS["emerald"])

    def show_toast(self, msg, dot_color=COLORS["accent"]):
        """右下角轻量暗色消息气泡 (Toast)"""
        toast = tk.Frame(self, bg=COLORS["border"])
        inner = tk.Frame(toast, bg="#181822", padx=12, pady=7)
        inner.pack(padx=1, pady=1)
        tk.Label(inner, text="●", bg="#181822", fg=dot_color, font=(FONT_FAMILY, 8)).pack(side="left", padx=(0, 6))
        tk.Label(inner, text=msg, bg="#181822", fg=COLORS["text_main"], font=(FONT_FAMILY, 8)).pack(side="left")
        toast.place(relx=0.985, rely=0.96, anchor="se")
        self.after(2200, toast.destroy)

    def _bind_shortcuts(self):
        self.bind("<space>", lambda _e: self.toggle_play())


if __name__ == "__main__":
    app = ShenghuaApp()
    app.mainloop()