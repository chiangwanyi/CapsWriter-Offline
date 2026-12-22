# coding: utf-8
"""
流式草稿预览服务

在服务端主进程中用 sherpa-onnx 在线模型对麦克风音频做低延迟增量识别，
通过 queue_out 向客户端发送 is_final=False 的草稿结果，仅用于悬浮字幕预览。
最终识别结果仍由 Worker 中的完整离线引擎给出，不受预览影响。
"""

from __future__ import annotations

import queue
import threading
import time
from pathlib import Path
from typing import Dict, Optional

import numpy as np

from config_server import PreviewConfig as Config
from ..schema import Result
from .. import logger


class StreamingPreviewService:
    """流式预览服务（独立线程 + 在线识别模型）"""

    def __init__(self, app):
        self.app = app
        self._queue: "queue.Queue" = queue.Queue(maxsize=2048)
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._available = False
        self._recognizer = None
        self._sessions: Dict[str, dict] = {}

    @property
    def available(self) -> bool:
        return self._available

    @property
    def started(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def ensure_started(self) -> None:
        """按需启动预览线程（收到首个预览请求时才加载模型）"""
        if self.started:
            return
        self.start()

    def start(self) -> None:
        """启动预览线程（模型在线程内异步加载，失败时自动禁用）"""
        if self._thread is not None and self._thread.is_alive():
            return
        if not Config.enabled:
            logger.info("流式预览已关闭 (PreviewConfig.enabled=False)")
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run,
            name="StreamingPreviewThread",
            daemon=True,
        )
        self._thread.start()
        logger.info("流式预览线程已启动")

    def stop(self) -> None:
        """停止预览线程并释放模型"""
        if not self._running:
            return
        self._running = False
        try:
            self._queue.put_nowait(('stop',))
        except queue.Full:
            pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3)
        self._sessions.clear()
        self._recognizer = None
        self._available = False
        logger.info("流式预览服务已停止")

    # ------------------------------------------------------------------
    # 主进程调用接口（线程安全，不阻塞事件循环）
    # ------------------------------------------------------------------

    def feed(self, socket_id: str, task_id: str, samples, is_final: bool, time_start: float) -> None:
        """投递一段麦克风音频给预览线程（模型加载期间先入队缓存）"""
        if not self._running:
            return
        item = ('feed', socket_id, task_id, samples, is_final, time_start)
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            # 队列堆积时丢弃最旧的音频块，优先保证实时性
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(item)
            except Exception:
                pass

    def drop_socket(self, socket_id: str) -> None:
        """客户端断开连接时清理会话"""
        if not self._running:
            return
        try:
            self._queue.put_nowait(('drop_socket', socket_id))
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 预览线程内部实现
    # ------------------------------------------------------------------

    def _load_recognizer(self):
        import sherpa_onnx

        model_dir = Path(Config.model_dir)
        tokens = model_dir / 'tokens.txt'

        def _first(names):
            for name in names:
                p = model_dir / name
                if p.exists():
                    return p
            return None

        encoder = _first(('encoder.int8.onnx', 'encoder.onnx'))
        decoder = _first(('decoder.onnx',))
        joiner = _first(('joiner.int8.onnx', 'joiner.onnx'))
        ctc_model = _first(('model.int8.onnx', 'model.onnx'))

        common = dict(
            tokens=tokens.as_posix(),
            num_threads=Config.num_threads,
            sample_rate=Config.sample_rate,
            feature_dim=Config.feature_dim,
            enable_endpoint_detection=False,
            decoding_method='greedy_search',
            provider='cpu',
        )

        if tokens.exists() and encoder and decoder and joiner:
            logger.info(f"加载流式预览模型 (transducer): {model_dir}")
            return sherpa_onnx.OnlineRecognizer.from_transducer(
                encoder=encoder.as_posix(),
                decoder=decoder.as_posix(),
                joiner=joiner.as_posix(),
                **common,
            )
        if tokens.exists() and ctc_model:
            logger.info(f"加载流式预览模型 (ctc): {model_dir}")
            return sherpa_onnx.OnlineRecognizer.from_zipformer2_ctc(
                model=ctc_model.as_posix(),
                **common,
            )
        raise FileNotFoundError(
            f"未找到流式预览模型文件，请检查目录: {model_dir}"
        )

    def _run(self) -> None:
        try:
            self._recognizer = self._load_recognizer()
            self._available = True
            logger.info("流式预览模型加载完成，随时可用")
        except Exception as e:
            logger.warning(f"流式预览不可用（模型加载失败）: {e}")
            self._available = False
            self._running = False
            return

        while self._running:
            try:
                item = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            if item[0] == 'stop':
                break
            try:
                if item[0] == 'feed':
                    _, socket_id, task_id, samples, is_final, time_start = item
                    self._handle_feed(socket_id, task_id, samples, is_final, time_start)
                elif item[0] == 'drop_socket':
                    self._sessions.pop(item[1], None)
            except Exception as e:
                logger.warning(f"流式预览处理出错: {e}", exc_info=True)

        logger.debug("流式预览线程退出")

    def _handle_feed(self, socket_id: str, task_id: str, samples, is_final: bool, time_start: float) -> None:
        now = time.time()
        session = self._sessions.get(socket_id)

        if session is None or session['task_id'] != task_id:
            stream = self._recognizer.create_stream()
            session = {
                'task_id': task_id,
                'stream': stream,
                'duration': 0.0,
                'last_text': '',
                'last_emit': 0.0,
                'time_start': time_start,
                'submit_time': now,
            }
            self._sessions[socket_id] = session

        if samples is not None and len(samples) > 0:
            samples = np.asarray(samples, dtype=np.float32)
            session['stream'].accept_waveform(Config.sample_rate, samples)
            session['duration'] += len(samples) / Config.sample_rate
            while self._recognizer.is_ready(session['stream']):
                self._recognizer.decode_stream(session['stream'])

        text = (self._recognizer.get_result(session['stream']) or '').strip()

        if is_final:
            if text and text != session['last_text']:
                self._emit(socket_id, session, text)
            self._sessions.pop(socket_id, None)
            return

        if not text or text == session['last_text']:
            return

        # 首次出字立即发送，之后按最小间隔节流
        if not session['last_text'] or (now - session['last_emit'] >= Config.emit_interval):
            self._emit(socket_id, session, text, now)

    def _emit(self, socket_id: str, session: dict, text: str, now: Optional[float] = None) -> None:
        session['last_text'] = text
        session['last_emit'] = now if now is not None else time.time()
        try:
            result = Result(
                task_id=session['task_id'],
                socket_id=socket_id,
                type='mic',
                duration=session['duration'],
                time_start=session['time_start'],
                time_submit=session['submit_time'],
                time_complete=time.time(),
                text=text,
                is_final=False,
                preview=True,
            )
            self.app.state.queue_out.put(result)
        except Exception as e:
            logger.debug(f"发送流式预览结果失败: {e}")
