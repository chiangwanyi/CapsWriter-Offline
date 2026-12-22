# coding: utf-8
"""
流式草稿悬浮预览窗口

行为：
- 按住快捷键开始录音时显示在屏幕底部居中（置顶、无焦点、鼠标穿透）
- 收到服务端的中间识别结果时实时刷新草稿文本
- 松手后切换为“识别中…”，等待最终结果到达后自动隐藏

实现：独立守护线程运行 Tk 事件循环，外部通过线程安全队列下发命令；
Windows 下使用 WS_EX_NOACTIVATE / WS_EX_TRANSPARENT 防止抢占焦点和鼠标。
"""

from __future__ import annotations

import ctypes
import queue
import threading
from typing import Optional

from config_client import ClientConfig as Config
from .. import logger

# Windows 窗口样式常量
_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000
_WS_EX_TOPMOST = 0x00000008
_SW_SHOWNOACTIVATE = 4
_SW_HIDE = 0
_HWND_TOPMOST = -1
_SWP_NOMOVE = 0x0002
_SWP_NOSIZE = 0x0001
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040
_SWP_FRAMECHANGED = 0x0020


class StreamPreviewOverlay:
    """流式草稿悬浮窗控制器（线程安全）"""

    WINDOW_WIDTH = 780
    BOTTOM_MARGIN = 140
    MAX_TEXT_LINES = 4

    BG_MAIN = '#161b22'
    BG_BORDER = '#303a47'
    ACCENT = '#4f8cff'
    FG_TEXT = '#f2f6fc'
    FG_MUTED = '#9aa4b2'

    def __init__(self) -> None:
        self._commands: "queue.Queue" = queue.Queue()
        self._task_lock = threading.Lock()
        self._task_id: Optional[str] = None
        self._hwnd = None
        self._thread = threading.Thread(
            target=self._run,
            name='StreamPreviewOverlayThread',
            daemon=True,
        )
        self._thread.start()

    # ------------------------------------------------------------------
    # 外部接口（任意线程可调用）
    # ------------------------------------------------------------------

    def set_task(self, task_id: str) -> None:
        """设置当前录音任务 ID，用于过滤旧任务的草稿消息"""
        with self._task_lock:
            self._task_id = task_id

    def begin(self) -> None:
        """开始录音：显示窗口并清空草稿"""
        with self._task_lock:
            self._task_id = None
        self._commands.put(('begin',))

    def update(self, task_id: str, text: str) -> None:
        """收到中间识别结果：仅当前任务有效时更新草稿"""
        with self._task_lock:
            current = self._task_id
        if current is None or current != task_id:
            return
        self._commands.put(('update', text))

    def waiting(self) -> None:
        """松手后进入等待最终结果状态"""
        self._commands.put(('waiting',))

    def cancel(self) -> None:
        """短按取消录音：直接隐藏"""
        self._commands.put(('hide',))

    def complete_task(self, task_id: str) -> None:
        """最终结果到达：隐藏窗口（仅匹配当前任务时）"""
        with self._task_lock:
            current = self._task_id
            if current is not None and current != task_id:
                return
        self._commands.put(('hide',))

    def stop(self) -> None:
        """退出线程（程序结束时调用）"""
        self._commands.put(('stop',))
        if self._thread.is_alive():
            self._thread.join(timeout=2)

    # ------------------------------------------------------------------
    # 内部：窗口线程
    # ------------------------------------------------------------------

    def _run(self) -> None:
        try:
            self._init_window()
        except Exception as e:
            logger.warning(f"流式预览窗口初始化失败: {e}")
            return

        self._visible = False
        self._waiting = False
        self._closed = False
        self.root.after(30, self._poll)
        try:
            self.root.mainloop()
        except Exception as e:
            logger.debug(f"流式预览窗口主循环退出: {e}")

    def _init_window(self) -> None:
        import tkinter as tk

        self.root = tk.Tk()
        self.root.withdraw()

        self.window = tk.Toplevel(self.root)
        self.window.withdraw()
        self.window.overrideredirect(True)
        self.window.configure(bg=self.BG_BORDER)
        self.window.attributes('-topmost', True)
        try:
            self.window.attributes('-alpha', 0.94)
        except Exception:
            pass

        # 外框（1px 边框）+ 左侧强调条 + 内容区
        self.border_frame = tk.Frame(self.window, bg=self.BG_BORDER)
        self.border_frame.pack(fill='both', expand=True)

        self.inner_frame = tk.Frame(self.border_frame, bg=self.BG_MAIN)
        self.inner_frame.pack(fill='both', expand=True, padx=1, pady=1)

        self.accent_bar = tk.Frame(self.inner_frame, bg=self.ACCENT, width=4)
        self.accent_bar.pack(side='left', fill='y')

        self.content_frame = tk.Frame(self.inner_frame, bg=self.BG_MAIN)
        self.content_frame.pack(side='left', fill='both', expand=True, padx=16, pady=(10, 12))

        self.status_label = tk.Label(
            self.content_frame,
            text='正在听…',
            bg=self.BG_MAIN,
            fg=self.FG_MUTED,
            font=('Microsoft YaHei UI', -12),
            anchor='w',
        )
        self.status_label.pack(fill='x')

        self.text_widget = tk.Text(
            self.content_frame,
            height=self.MAX_TEXT_LINES,
            wrap='char',
            bg=self.BG_MAIN,
            fg=self.FG_TEXT,
            bd=0,
            highlightthickness=0,
            font=('Microsoft YaHei UI', -20),
            cursor='arrow',
            padx=0,
            pady=0,
            insertwidth=0,
            spacing1=2,
            spacing3=2,
        )
        self.text_widget.pack(fill='both', expand=True, pady=(4, 0))
        self.text_widget.configure(state='disabled')

        # 固定几何尺寸，底部居中
        self.window.update_idletasks()
        sw = self.window.winfo_screenwidth()
        sh = self.window.winfo_screenheight()
        width = min(self.WINDOW_WIDTH, max(360, sw - 80))
        height = (
            1 + 1
            + 10 + 12
            + self.status_label.winfo_reqheight()
            + 4
            + self.text_widget.winfo_reqheight()
        )
        x = max(0, (sw - width) // 2)
        y = max(0, sh - height - self.BOTTOM_MARGIN)
        self.window.geometry(f'{width}x{height}+{x}+{y}')
        self.window.update_idletasks()

        # 设置 Win32 扩展样式：置顶、工具窗、不抢焦点、鼠标穿透
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.GetParent(self.window.winfo_id()) or self.window.winfo_id()
            self._hwnd = hwnd
            ex_style = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
            ex_style |= (
                _WS_EX_LAYERED
                | _WS_EX_TRANSPARENT
                | _WS_EX_TOOLWINDOW
                | _WS_EX_NOACTIVATE
                | _WS_EX_TOPMOST
            )
            user32.SetWindowLongW(hwnd, _GWL_EXSTYLE, ex_style)
            user32.SetWindowPos(
                hwnd, _HWND_TOPMOST, 0, 0, 0, 0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
            )
        except Exception as e:
            logger.warning(f"设置流式预览窗口样式失败（将普通置顶显示）: {e}")
            self._hwnd = None

    def _show(self) -> None:
        if self._hwnd:
            try:
                user32 = ctypes.windll.user32
                user32.ShowWindow(self._hwnd, _SW_SHOWNOACTIVATE)
                user32.SetWindowPos(
                    self._hwnd, _HWND_TOPMOST, 0, 0, 0, 0,
                    _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_SHOWWINDOW,
                )
            except Exception as e:
                logger.debug(f"显示流式预览窗口失败: {e}")
                self.window.deiconify()
        else:
            self.window.deiconify()
        self._visible = True

    def _hide(self) -> None:
        if self._hwnd:
            try:
                ctypes.windll.user32.ShowWindow(self._hwnd, _SW_HIDE)
            except Exception as e:
                logger.debug(f"隐藏流式预览窗口失败: {e}")
                self.window.withdraw()
        else:
            self.window.withdraw()
        self._visible = False

    def _set_status(self, text: str) -> None:
        self.status_label.configure(text=text)

    def _set_text(self, text: str) -> None:
        self.text_widget.configure(state='normal')
        self.text_widget.delete('1.0', 'end')
        if text:
            self.text_widget.insert('1.0', text)
        self.text_widget.configure(state='disabled')
        try:
            self.text_widget.see('end')
        except Exception:
            pass

    def _poll(self) -> None:
        need_close = False
        while True:
            try:
                item = self._commands.get_nowait()
            except queue.Empty:
                break
            cmd = item[0]
            if cmd == 'begin':
                self._waiting = False
                self._set_text('')
                self._set_status('正在听…')
                if not self._visible:
                    self._show()
            elif cmd == 'update':
                text = item[1] or ''
                if not self._waiting:
                    self._set_status('实时草稿' if text else '正在听…')
                self._set_text(text)
            elif cmd == 'waiting':
                self._waiting = True
                self._set_status('识别中…')
            elif cmd == 'hide':
                self._waiting = False
                if self._visible:
                    self._hide()
            elif cmd == 'stop':
                need_close = True

        if need_close:
            if self._visible:
                self._hide()
            try:
                self.root.quit()
            except Exception:
                pass
            return

        try:
            self.root.after(30, self._poll)
        except Exception:
            pass
