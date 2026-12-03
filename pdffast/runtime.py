"""单次解析的日志、进度观察和运行输出捕获。"""

from __future__ import annotations

import contextlib
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import itertools
import os
import queue
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterator, TextIO

from pdffast.errors import ConfigurationError, ExecutionTimeoutError, ParseCancelledError, ParseExecutionError
from pdffast.runtime_format import ChineseRuntimeFormatter, CompactRuntimeFormatter, ConsoleRuntimeFilter, log_mode


_cancellation: ContextVar[threading.Event | None] = ContextVar("pdffast_cancellation", default=None)


@contextlib.contextmanager
def cancellable_parse(cancelled: threading.Event) -> Iterator[None]:
    token = _cancellation.set(cancelled)
    try:
        yield
    finally:
        _cancellation.reset(token)


def check_parse_cancelled() -> None:
    cancelled = _cancellation.get()
    if cancelled is not None and cancelled.is_set():
        raise ParseCancelledError("parse aborted during service shutdown")


def check_execution_budget(deadline: float | None, *, stage: str | None = None, clock=time.monotonic) -> None:
    check_parse_cancelled()
    if deadline is not None and clock() >= deadline:
        observation = current_observation()
        if stage is None and observation is not None:
            stage, _ = observation.failure_context()
        raise ExecutionTimeoutError(
            "PDF 解析已达到配置的运行时限", stage=stage, details={"cause_type": "TimeoutError"},
        )


_capture_stream: ContextVar[TextIO | None] = ContextVar("pdffast_capture", default=None)
_observation: ContextVar[ParseObservation | None] = ContextVar("pdffast_observation", default=None)
_capture_lock = threading.RLock()
_capture_users = 0
_host_handlers: set[logging.Handler] = set()


class _ContextStream:
    """将 Python 输出转发给调用方的捕获器，其他线程继续使用各自的输出。"""

    def __init__(self, fallback: TextIO):
        self.fallback = fallback

    def write(self, text: str) -> int:
        stream = _capture_stream.get() or self.fallback
        written = stream.write(text)
        stream.flush()
        return written

    def flush(self) -> None:
        (_capture_stream.get() or self.fallback).flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(_capture_stream.get() or self.fallback, name)


class _HostFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return _capture_stream.get() is None


_host_filter = _HostFilter()


class _CapturedLogHandler(logging.StreamHandler):
    def filter(self, record: logging.LogRecord) -> bool:
        return _capture_stream.get() is self.stream and super().filter(record)


@contextlib.contextmanager
def capture_runtime_output(log_path: Path, *, enabled: bool = True) -> Iterator[None]:
    """捕获当前上下文的调试输出，沿用现有根日志处理器。

    仅在有捕获器活动时启用共享流路由器。运行事件通过独立的实时日志器输出，
    普通调试日志只在当前上下文内捕获。
    """
    if not enabled:
        yield
        return
    global _capture_users
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as stream:
        handler = _CapturedLogHandler(stream)
        root = logging.getLogger()
        with _capture_lock:
            if _capture_users == 0:
                sys.stdout = _ContextStream(sys.stdout)
                sys.stderr = _ContextStream(sys.stderr)
            for host in root.handlers:
                if not isinstance(host, _CapturedLogHandler):
                    host.addFilter(_host_filter)
                    _host_handlers.add(host)
            _capture_users += 1
            root.addHandler(handler)
        token = _capture_stream.set(stream)
        try:
            yield
        finally:
            _capture_stream.reset(token)
            with _capture_lock:
                root.removeHandler(handler)
                handler.close()
                _capture_users -= 1
                if _capture_users == 0:
                    if isinstance(sys.stdout, _ContextStream):
                        sys.stdout = sys.stdout.fallback
                    if isinstance(sys.stderr, _ContextStream):
                        sys.stderr = sys.stderr.fallback
                    for host in _host_handlers:
                        host.removeFilter(_host_filter)
                    _host_handlers.clear()


_console_ids = itertools.count(1)


class _LiveEventHandler(logging.Handler):
    def __init__(self, *, mode: str | None = None, background: bool = False) -> None:
        super().__init__()
        self._output = queue.Queue(maxsize=256) if background else None
        self._writer: threading.Thread | None = None
        mode = log_mode() if mode is None else mode
        self.addFilter(ConsoleRuntimeFilter(mode))
        self.setFormatter(ChineseRuntimeFormatter() if mode == "debug" else CompactRuntimeFormatter())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            stream = sys.stderr
            if isinstance(stream, _ContextStream):
                stream = stream.fallback
            line = self.format(record) + "\n"
            if self._output is None:
                stream.write(line)
                stream.flush()
            else:
                if self._writer is None:
                    self._writer = threading.Thread(
                        target=self._write_console, name="pdffast-console-log", daemon=True,
                    )
                    self._writer.start()
                self._output.put_nowait((stream, line))
        except queue.Full:
            # 日志接收端拥塞时让解析继续，已写入文件的运行记录仍可用。
            pass
        except Exception:
            self.handleError(record)

    def _write_console(self) -> None:
        while True:
            message = self._output.get()
            if isinstance(message, threading.Event):
                message.set()
                continue
            stream, line = message
            try:
                stream.write(line)
                stream.flush()
            except Exception:
                pass

    def flush(self) -> None:
        if self._writer is None:
            return
        drained = threading.Event()
        try:
            self._output.put_nowait(drained)
        except queue.Full:
            return
        drained.wait(0.05)


_events = logging.getLogger("pdffast.runtime.events")
_events.setLevel(logging.INFO)
_events.propagate = False
try:
    _events.addHandler(_LiveEventHandler(background=True))
except ConfigurationError:
    # 配置校验由命令和解析入口执行，导入模块时保留基本日志能力。
    _events.addHandler(_LiveEventHandler(mode="normal", background=True))


class ParseObservation:
    """保存执行期间的少量状态，省略文档、预测结果和任务负载。"""

    def __init__(self, run_id: str, *, log_path: Path | None, heartbeat_interval: float):
        if heartbeat_interval <= 0:
            raise ValueError("heartbeat_interval must be greater than zero")
        self.run_id = run_id
        self._console_id = f"{os.getpid()}:r{next(_console_ids)}"
        self._started = self._last_progress = time.monotonic()
        self._phase = "parse_preparation"
        self._provider: str | None = None
        self._initialization_task_ids: tuple[str, ...] = ()
        self._task_id: str | None = None
        self._task_started: float | None = None
        self._completed: int | None = None
        self._total: int | None = None
        self._lock = threading.Lock()
        self._emitting = threading.Lock()
        self._closing = threading.Event()
        self._stop = threading.Event()
        self._interval = heartbeat_interval
        self._thread = threading.Thread(
            target=self._heartbeat_loop, name=f"pdffast-heartbeat-{run_id}", daemon=True,
        )
        self._file: logging.FileHandler | None = None
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._file = logging.FileHandler(log_path, encoding="utf-8")

    def _snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            result: dict[str, Any] = {
                "run_id": self.run_id, "current_phase": self._phase,
                "elapsed_seconds": round(now - self._started, 3),
                "last_progress_elapsed_seconds": round(now - self._last_progress, 3),
            }
            if self._provider is not None:
                result["provider"] = self._provider
            if self._task_id is not None:
                result["task_id"] = self._task_id
                result["task_elapsed_seconds"] = round(now - self._task_started, 3)
            if self._total is not None:
                result.update(completed_tasks=self._completed, total_tasks=self._total)
            return result

    def _emit(self, event: str, *, exc: BaseException | None = None, **fields: Any) -> None:
        if not self._emitting.acquire(timeout=0.05):
            return
        try:
            if not self._closing.is_set():
                self._publish(event, exc=exc, **fields)
        finally:
            if self._closing.is_set():
                self._close_log()
            self._emitting.release()

    def _publish(self, event: str, *, exc: BaseException | None = None, **fields: Any) -> None:
        payload = self._snapshot()
        payload.update(fields, event=event, timestamp=datetime.now(timezone.utc).isoformat())
        if exc is not None:
            payload.update(exception_type=type(exc).__name__, exception_message=str(exc))
        level = logging.ERROR if exc is not None else logging.INFO
        record = _events.makeRecord(
            _events.name, level, __file__, 0,
            json.dumps(payload, ensure_ascii=False), (),
            (type(exc), exc, exc.__traceback__) if exc is not None else None,
            extra=payload,
        )
        record.console_run_id = self._console_id
        # 可观测性回调失败时，已恢复的服务商错误仍应保持可恢复，
        # 清理期间也应保留原始异常。
        try:
            _events.handle(record)
        except Exception:
            pass
        if self._file is not None:
            try:
                self._file.handle(record)
            except Exception:
                pass

    def progress(self, event: str, phase: str, **fields: Any) -> None:
        with self._lock:
            self._phase = phase
            self._last_progress = time.monotonic()
        self._emit(event, **fields)

    def provider_started(self, provider: str, task_ids: list[str] | None = None) -> None:
        with self._lock:
            self._provider = provider
            self._initialization_task_ids = tuple(task_ids or ())
        self.progress("provider_initialization_started", "provider_initialization")

    def failure_context(self) -> tuple[str, dict[str, Any]]:
        """即使观察上下文已经退出，仍返回可公开的诊断字段。"""
        with self._lock:
            details: dict[str, Any] = {}
            if self._provider is not None:
                details["provider"] = self._provider
            if self._task_id is not None:
                details["task_id"] = self._task_id
            if self._phase == "provider_initialization":
                details.update(
                    initialization_started=True,
                    initialization_succeeded=False,
                    task_ids=list(self._initialization_task_ids),
                )
            return self._phase, details

    def mark_provider_cleanup_failure(self, provider: str) -> None:
        with self._lock:
            self._phase = "provider_cleanup"
            self._provider = provider
            self._task_id = self._task_started = None

    def tasks_known(self, total: int) -> None:
        with self._lock:
            self._total, self._completed = total, 0

    def task_started(self, provider: str, task_id: str) -> None:
        with self._lock:
            self._provider, self._task_id = provider, task_id
            self._task_started = time.monotonic()
        self.progress("provider_task_started", "provider_execution")

    def task_finished(self, *, accepted: bool, completed: int, status: str) -> None:
        with self._lock:
            self._completed = completed
        self.progress("provider_task_finished", "provider_execution", accepted=accepted, status=status)
        with self._lock:
            self._task_id = self._task_started = None

    def tasks_completed(self, completed: int) -> None:
        with self._lock:
            self._completed = completed
        self.progress("provider_task_terminal", "provider_execution")

    def providers_finished(self) -> None:
        self.progress("provider_execution_finished", "provider_execution")
        with self._lock:
            self._provider = self._task_id = self._task_started = None

    def diagnostic(self, event: str, **fields: Any) -> None:
        """发送观察数据，并保留实际进度时间。"""
        self._emit(event, **fields)

    def failure(self, event: str, exc: BaseException, **fields: Any) -> None:
        self._emit(event, exc=exc, **fields)

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(self._interval):
            self._emit("parse_heartbeat")

    def start(self) -> None:
        self.progress("parse_started", "parse_preparation")
        self._thread.start()

    def stop_heartbeat(self) -> None:
        self._stop.set()
        if self._thread.ident is not None:
            self._thread.join(timeout=0.05)

    def close(self) -> None:
        self.stop_heartbeat()
        self._closing.set()
        # 阻塞的日志回调返回后由发出该条事件的线程关闭文件。
        if self._emitting.acquire(blocking=False):
            try:
                self._close_log()
            finally:
                self._emitting.release()
        for handler in _events.handlers:
            if isinstance(handler, _LiveEventHandler):
                handler.flush()

    def _close_log(self) -> None:
        if self._file is not None:
            try:
                self._file.close()
            except Exception:
                pass
            finally:
                self._file = None


def current_observation() -> ParseObservation | None:
    return _observation.get()


def runtime_progress(event: str, phase: str) -> None:
    check_parse_cancelled()
    run = current_observation()
    if run is not None:
        run.progress(event, phase)


@contextlib.contextmanager
def observe_parse(
    run_id: str, *, log_path: Path | None = None, heartbeat_interval: float = 30.0,
) -> Iterator[ParseObservation]:
    """负责心跳资源的生命周期，并保留包括取消在内的异常。"""
    existing = current_observation()
    if existing is not None and existing.run_id == run_id:
        yield existing
        return
    run = ParseObservation(run_id, log_path=log_path, heartbeat_interval=heartbeat_interval)
    token = _observation.set(run)
    try:
        run.start()
        try:
            yield run
        except BaseException as exc:
            run.stop_heartbeat()
            error = exc.__cause__ if isinstance(exc, ParseExecutionError) and exc.__cause__ else exc
            run.failure("parse_failed", error)
            raise
        else:
            run.stop_heartbeat()
            run.progress("parse_finished", "finished")
    finally:
        try:
            run.close()
        finally:
            _observation.reset(token)
