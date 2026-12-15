from __future__ import annotations

import ctypes
import json
import logging
import os
import signal
import string
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from pdffast._io import wait_readable
from pdffast.runtime import ParseCancelledError, check_parse_cancelled

from ..base import ProviderPreflight, ProviderTask, RawProviderResult, validate_asset_stat_snapshot

SUPERVISED_CORE_PID = "PDFFAST_SUPERVISED_CORE_PID"
_WORKER_STDERR_LIMIT = 8192


def worker_timeout(configured: float, *deadlines: float | None) -> float:
    """把 Worker 操作限制在配置时长和剩余预算之内。"""
    check_parse_cancelled()
    remaining = min(
        (deadline - time.monotonic() for deadline in deadlines if deadline is not None),
        default=configured,
    )
    timeout = min(configured, remaining)
    if timeout <= 0:
        raise TimeoutError("Provider Worker deadline expired before starting the operation")
    return timeout


def worker_environment(environment: Mapping[str, str]) -> dict[str, str]:
    result = dict(environment)
    for key in ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH", "__PYVENV_LAUNCHER__"):
        result.pop(key, None)
    return result


@dataclass(frozen=True)
class _ProcessIdentity:
    """稳定的进程身份。命令仅用于诊断，并可能在运行时变化。"""

    pid: int
    started_at: str
    command: str = field(compare=False)


class _DarwinProcBSDInfo(ctypes.Structure):
    """macOS proc_bsdinfo 的内存布局，见 sys/proc_info.h。"""

    _fields_ = [
        *((name, ctypes.c_uint32) for name in (
            "flags", "status", "xstatus", "pid", "ppid", "uid", "gid",
            "ruid", "rgid", "svuid", "svgid", "reserved",
        )),
        ("comm", ctypes.c_char * 16),
        ("name", ctypes.c_char * 32),
        *((name, ctypes.c_uint32) for name in (
            "nfiles", "pgid", "pjobc", "e_tdev", "e_tpgid",
        )),
        ("nice", ctypes.c_int32),
        ("start_sec", ctypes.c_uint64),
        ("start_usec", ctypes.c_uint64),
    ]


class WorkerShutdownError(RuntimeError):
    """Worker 未完成关闭协议并成功退出。"""

    def __init__(
        self, *, acknowledged: bool, returncode: int | None, stage: str = "close",
        provider: str | None = None,
    ) -> None:
        self.acknowledged = acknowledged
        self.returncode = returncode
        self.provider = provider
        attribution = f", provider={provider}" if provider else ""
        super().__init__(
            f"Worker shutdown failed: stage={stage}, bye={acknowledged}, "
            f"returncode={returncode}{attribution}"
        )


class WorkerProtocol(Protocol):
    def preflight(self) -> tuple[bool, str]: ...
    def start(self) -> dict[str, Any]: ...
    def request(self, command: dict[str, Any], *, timeout_seconds: float) -> dict[str, Any]: ...
    def close(self) -> None: ...


class JsonLineWorker:
    """常驻子进程，每行对应一条 JSON 请求或响应。"""

    def __init__(
        self,
        *,
        python_executable: Path,
        worker_code: str = "",
        dependency_probe_code: str,
        worker_program: Path | None = None,
        provider_name: str | None = None,
        isolate_python: bool = False,
        init_timeout_seconds: float = 300.0,
        preflight_timeout_seconds: float = 60.0,
        env: dict[str, str] | None = None,
        process_sentinel_paths: tuple[Path, ...] = (),
        force_child_process_group: bool = False,
        locked_runtime: bool = False,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        self.python_executable = Path(python_executable).absolute()
        self.worker_code = worker_code
        self.worker_program = Path(worker_program).absolute() if worker_program is not None else None
        self.provider_name = provider_name
        self.dependency_probe_code = dependency_probe_code
        self.init_timeout_seconds = init_timeout_seconds
        self.preflight_timeout_seconds = preflight_timeout_seconds
        self.extra_env = dict(env or {})
        self.worker_id = uuid4().hex
        self.process_sentinel_paths = tuple(process_sentinel_paths)
        self.force_child_process_group = force_child_process_group
        self.locked_runtime = locked_runtime
        self.environment = environment
        self._python_flags = ("-I", "-B") if locked_runtime or isolate_python else ()
        self._deadline: float | None = None
        self._stderr_tail = bytearray()
        self._stderr_lock = threading.Lock()
        self._stderr_stop = threading.Event()
        self._stderr_reader: threading.Thread | None = None
        self._stderr_truncated = False
        self._process: subprocess.Popen[str] | None = None
        self._process_group_id: int | None = None
        self._owned_descendants: dict[int, _ProcessIdentity] = {}
        self._owned_group_members: dict[int, _ProcessIdentity] = {}
        self._sentinel_baselines: dict[
            Path, tuple[bytes | None, _ProcessIdentity | None]
        ] = {}
        self._owned_sentinels: dict[Path, tuple[bytes, _ProcessIdentity]] = {}
        self._closed = False
        self._response_buffer = b""

    def set_deadline(self, deadline: float | None) -> None:
        self._deadline = deadline

    def _drain_stderr(self, stream) -> None:
        # 独立排空日志管道，避免模型输出阻塞识别或关闭。只保留有界尾部。
        while not self._stderr_stop.is_set():
            try:
                if not wait_readable(stream.fileno(), 0.05):
                    continue
                chunk = os.read(stream.fileno(), 65536)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            with self._stderr_lock:
                excess = len(self._stderr_tail) + len(chunk) - _WORKER_STDERR_LIMIT
                if excess > 0:
                    self._stderr_truncated = True
                self._stderr_tail.extend(chunk)
                if excess > 0:
                    del self._stderr_tail[:excess]

    def _flush_stderr(self, *, failed: bool = False) -> None:
        with self._stderr_lock:
            data = bytes(self._stderr_tail)
            truncated = self._stderr_truncated
            self._stderr_tail.clear()
            self._stderr_truncated = False
        if data:
            logging.getLogger("pdffast.providers.worker").log(
                logging.WARNING if failed else logging.INFO,
                "Provider Worker [%s] stderr%s:\n%s", self.provider_name,
                " [tail]" if truncated else "", data.decode("utf-8", errors="replace").rstrip(),
            )

    def _finish_stderr(self, *, failed: bool) -> None:
        if self._stderr_reader is not None:
            self._stderr_reader.join(timeout=0.1)
            self._stderr_stop.set()
            self._stderr_reader.join(timeout=0.1)
            self._stderr_reader = None
        self._flush_stderr(failed=failed)

    def _env(self) -> dict[str, str]:
        env = worker_environment(os.environ if self.environment is None else self.environment)
        if self.environment is not None:
            env.update(self.extra_env)
            env["PDFFAST_WORKER_ID"] = self.worker_id
            return env
        substitutions = dict(env)
        substitutions["PDFFAST_WORKER_ID"] = self.worker_id
        env["PDFFAST_WORKER_ID"] = self.worker_id
        env.update(
            {
                key: string.Template(value).safe_substitute(substitutions)
                for key, value in self.extra_env.items()
            }
        )
        return env

    def _sentinel_paths(self) -> tuple[Path, ...]:
        env = self._env()
        paths: list[Path] = []
        for raw_path in self.process_sentinel_paths:
            expanded = string.Template(str(raw_path)).safe_substitute(env)
            if expanded == "~" or expanded.startswith("~/"):
                expanded = str(Path(env.get("HOME", str(Path.home()))) / expanded[2:])
            paths.append(Path(expanded).absolute())
        return tuple(paths)

    @staticmethod
    def _read_sentinel(path: Path) -> bytes | None:
        try:
            return path.read_bytes()
        except (FileNotFoundError, IsADirectoryError, PermissionError, OSError):
            return None

    @staticmethod
    def _sentinel_pid(content: bytes | None) -> int | None:
        if content is None:
            return None
        try:
            pid = int(json.loads(content).get("pid"))
        except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
            return None
        return pid if pid > 0 else None

    def _snapshot_sentinels(self) -> None:
        self._sentinel_baselines.clear()
        self._owned_sentinels.clear()
        for path in self._sentinel_paths():
            content = self._read_sentinel(path)
            pid = self._sentinel_pid(content)
            identity = self._current_identity(pid) if pid is not None else None
            self._sentinel_baselines[path] = (content, identity)

    def _capture_sentinel_processes(self) -> None:
        for path, (baseline_content, baseline_identity) in self._sentinel_baselines.items():
            content = self._read_sentinel(path)
            if content is None or content == baseline_content:
                continue
            pid = self._sentinel_pid(content)
            if pid is None:
                continue
            identity = self._current_identity(pid)
            if identity is None or identity == baseline_identity:
                continue
            self._owned_descendants[pid] = identity
            self._owned_sentinels[path] = (content, identity)

    def preflight(self) -> tuple[bool, str]:
        if not self.python_executable.exists():
            return False, f"python executable not found: {self.python_executable}"
        process = None
        try:
            timeout = worker_timeout(self.preflight_timeout_seconds, self._deadline)
            process = subprocess.Popen(
                [str(self.python_executable), *self._python_flags, "-c", self.dependency_probe_code],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self._env(),
            )
            deadline = time.monotonic() + timeout
            while True:
                check_parse_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(process.args, timeout)
                try:
                    stdout, stderr = process.communicate(timeout=min(remaining, 0.1))
                    break
                except subprocess.TimeoutExpired:
                    continue
            output = (stdout or stderr or "").strip()
            return process.returncode == 0, output or f"exit={process.returncode}"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"
        finally:
            if process is not None:
                try:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
                    else:
                        process.wait()
                finally:
                    for stream in (process.stdout, process.stderr):
                        if stream is not None:
                            stream.close()

    def _read_response(self, timeout_seconds: float, *, cancellable: bool = True) -> dict[str, Any]:
        process = self._process
        if process is None or process.stdout is None:
            raise RuntimeError("worker is not started")
        deadline = time.monotonic() + timeout_seconds
        try:
            while b"\n" not in self._response_buffer:
                if cancellable:
                    check_parse_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"worker response timeout after {timeout_seconds:g}s")
                if not wait_readable(process.stdout.fileno(), min(remaining, 0.1)):
                    # Worker 退出后，后代进程仍可能持有管道。
                    # 直接读取子进程的系统状态，无需等待管道 EOF。
                    if self.locked_runtime and (returncode := process.poll()) is not None:
                        raise WorkerShutdownError(
                            acknowledged=False, returncode=returncode, stage="response", provider=self.provider_name,
                        )
                    continue
                self._capture_process_group()
                self._capture_descendants()
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    returncode = process.poll()
                    if self.locked_runtime:
                        if returncode is None:
                            try:
                                returncode = process.wait(timeout=0.2)
                            except subprocess.TimeoutExpired:
                                pass
                        raise WorkerShutdownError(
                            acknowledged=False, returncode=returncode, stage="response", provider=self.provider_name,
                        )
                    raise RuntimeError(f"worker exited before response: exit={returncode}")
                self._response_buffer += chunk
            encoded, self._response_buffer = self._response_buffer.split(b"\n", 1)
            self._capture_process_group()
            self._capture_descendants()
            try:
                line = encoded.decode("utf-8")
                response = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"invalid worker JSON: {encoded[:500]!r}") from exc
        except BaseException as exc:
            budget_expired = (
                isinstance(exc, TimeoutError) and self._deadline is not None
                and time.monotonic() >= self._deadline
            )
            self._terminate()
            if (
                self.locked_runtime and not budget_expired
                and isinstance(exc, Exception)
                and not isinstance(exc, WorkerShutdownError)
            ):
                raise WorkerShutdownError(
                    acknowledged=False, returncode=process.returncode, stage="response", provider=self.provider_name,
                ) from exc
            raise
        if isinstance(response, dict):
            self._flush_stderr(failed=response.get("status") in {"FAILED", "INIT_FAILED"})
            return response
        self._terminate()
        error = RuntimeError("worker response must be a JSON object")
        if self.locked_runtime:
            raise WorkerShutdownError(
                acknowledged=False, returncode=process.returncode, stage="response", provider=self.provider_name,
            ) from error
        raise error

    def start(self) -> dict[str, Any]:
        worker_timeout(self.init_timeout_seconds, self._deadline)
        if self._process is not None:
            self._capture_process_group(
                require_continuity=self._process.returncode is not None
            )
            self._capture_descendants()
            returncode = self._process.poll()
            if returncode is None:
                return {"status": "READY", "reused": True}
            self._terminate()
            if self.locked_runtime:
                raise WorkerShutdownError(
                    acknowledged=False, returncode=returncode, stage="reuse", provider=self.provider_name,
                )
        if not self.python_executable.exists():
            raise FileNotFoundError(self.python_executable)
        core = os.environ.get(SUPERVISED_CORE_PID)
        # 直启 Core 必须是独立会话和进程组的首进程。
        supervised = core is not None
        if supervised:
            pid = os.getpid()
            if core != str(pid) or os.getpgid(pid) != pid or os.getsid(pid) != pid:
                raise RuntimeError("invalid supervised Core session")
        else:
            self._snapshot_sentinels()
        self._response_buffer = b""
        group_children = self.force_child_process_group or supervised
        if group_children:
            bootstrap = r'''
import subprocess as _pdffast_subprocess
_pdffast_original_popen = _pdffast_subprocess.Popen
def _pdffast_grouped_popen(*args, **kwargs):
    if kwargs.get("start_new_session") is True:
        kwargs["start_new_session"] = False
    if kwargs.get("process_group") not in (None, -1):
        kwargs["process_group"] = None
    return _pdffast_original_popen(*args, **kwargs)
_pdffast_subprocess.Popen = _pdffast_grouped_popen
'''
            if self.worker_program is None:
                arguments = ["-c", bootstrap + f"\nexec(compile({self.worker_code!r}, '<pdffast-worker>', 'exec'))"]
            else:
                arguments = [
                    "-c",
                    bootstrap + "\nimport runpy, sys\nrunpy.run_path(sys.argv[1], run_name='__main__')",
                    str(self.worker_program),
                ]
        elif self.worker_program is None:
            arguments = ["-c", self.worker_code]
        else:
            arguments = [str(self.worker_program)]
        self._process = subprocess.Popen(
            [str(self.python_executable), *self._python_flags, "-u", *arguments],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if self.provider_name else None,
            text=True,
            bufsize=1,
            env=self._env(),
            start_new_session=not supervised,
        )
        self._process_group_id = None if supervised else self._process.pid
        self._closed = False
        try:
            if self._process.stderr is not None:
                self._stderr_stop.clear()
                reader = threading.Thread(
                    target=self._drain_stderr, args=(self._process.stderr,), daemon=True,
                    name=f"pdffast-worker-stderr-{self.provider_name}",
                )
                reader.start()
                self._stderr_reader = reader
            response = self._read_response(worker_timeout(self.init_timeout_seconds, self._deadline))
        except BaseException:
            if self._process is not None:
                self._terminate()
            raise
        if response.get("status") != "READY":
            self._terminate()
            raise RuntimeError(f"worker initialization failed: {response}")
        return response

    def request(self, command: dict[str, Any], *, timeout_seconds: float) -> dict[str, Any]:
        try:
            worker_timeout(timeout_seconds, self._deadline)
            self.start()
            timeout_seconds = worker_timeout(timeout_seconds, self._deadline)
        except ParseCancelledError:
            if self._process is not None:
                self._terminate()
            raise
        process = self._process
        assert process is not None and process.stdin is not None
        try:
            process.stdin.write(json.dumps(command, ensure_ascii=False) + "\n")
            process.stdin.flush()
            return self._read_response(timeout_seconds)
        except BaseException as exc:
            if self._process is not None:
                self._terminate()
            if self.locked_runtime and isinstance(exc, OSError) and not (
                isinstance(exc, TimeoutError) and self._deadline is not None
                and time.monotonic() >= self._deadline
            ):
                raise WorkerShutdownError(
                    acknowledged=False, returncode=process.returncode, stage="request", provider=self.provider_name,
                ) from exc
            raise

    def _wait_for_worker_exit(self, process: subprocess.Popen[str], timeout_seconds: float) -> None:
        if not self.locked_runtime:
            process.wait(timeout=timeout_seconds)
            return

        deadline = time.monotonic() + timeout_seconds
        while True:
            check_parse_cancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, timeout_seconds)
            try:
                process.wait(timeout=min(remaining, 0.1))
                return
            except subprocess.TimeoutExpired:
                continue

    def _terminate(self) -> None:
        process = self._process
        self._capture_process_group(
            require_continuity=process is None or process.returncode is not None
        )
        self._capture_descendants()
        self._capture_sentinel_processes()
        self._process = None
        forced = self.locked_runtime and process is not None and process.returncode not in (None, 0)
        try:
            if self.locked_runtime:
                check_parse_cancelled()
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    self._wait_for_worker_exit(process, 5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    self._wait_for_worker_exit(process, 5)
        except ParseCancelledError:
            forced = True
            if process is not None and process.poll() is None:
                try:
                    # 仍在运行且未回收的首进程继续拥有独立会话。
                    if self._process_group_id is None:
                        # 共享的运行进程组由 Supervisor 管理。
                        process.kill()
                    else:
                        os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=1)
        finally:
            try:
                self._capture_process_group(require_continuity=True)
                self._terminate_descendants(force=forced)
                self._process_group_id = None
            finally:
                self._finish_stderr(failed=process is not None and process.returncode != 0)
                self._close_pipes(process)

    @staticmethod
    def _close_pipes(process: subprocess.Popen[str] | None) -> None:
        if process is None:
            return
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None and not pipe.closed:
                try:
                    pipe.close()
                except OSError:
                    # 关闭已断开的 stdin 时，可能报告待处理的刷新错误。
                    # 清理操作须保留原始失败原因。
                    pass

    @staticmethod
    def _darwin_process_rows() -> tuple[tuple[int, int, int, _ProcessIdentity], ...] | None:
        """读取进程身份，无需调用受沙箱限制的 ps 程序。"""
        try:
            libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            libproc.proc_listpids.argtypes = (
                ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int,
            )
            libproc.proc_listpids.restype = ctypes.c_int
            libproc.proc_pidinfo.argtypes = (
                ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int,
            )
            libproc.proc_pidinfo.restype = ctypes.c_int
            count_bytes = libproc.proc_listpids(1, 0, None, 0)  # 进程查询范围为 PROC_ALL_PIDS。
            if count_bytes <= 0:
                return None
            capacity = count_bytes // ctypes.sizeof(ctypes.c_int) + 256
            while True:
                pids = (ctypes.c_int * capacity)()
                filled_bytes = libproc.proc_listpids(1, 0, pids, ctypes.sizeof(pids))
                if filled_bytes < 0:
                    return None
                if filled_bytes < ctypes.sizeof(pids):
                    break
                capacity *= 2
            rows: list[tuple[int, int, int, _ProcessIdentity]] = []
            for pid in pids[:filled_bytes // ctypes.sizeof(ctypes.c_int)]:
                if pid <= 0:
                    continue
                info = _DarwinProcBSDInfo()
                size = libproc.proc_pidinfo(
                    pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info),
                )  # 通过 PROC_PIDTBSDINFO 查询进程信息。
                if size != ctypes.sizeof(info) or info.pid != pid or info.status == 5:
                    continue  # 无法访问、已退出或处于 SZOMB 状态（已终止）。
                identity = _ProcessIdentity(
                    pid=pid,
                    started_at=f"{info.start_sec}.{info.start_usec:06d}",
                    command=bytes(info.comm).split(b"\0", 1)[0].decode(errors="replace"),
                )
                rows.append((pid, info.ppid, info.pgid, identity))
            return tuple(rows)
        except (AttributeError, OSError, ValueError):
            return None

    @staticmethod
    def _process_rows() -> tuple[tuple[int, int, int, _ProcessIdentity], ...]:
        if sys.platform == "darwin":
            rows = JsonLineWorker._darwin_process_rows()
            if rows is not None:
                return rows
        try:
            completed = subprocess.run(
                ["ps", "-axo", "pid=,ppid=,pgid=,lstart=,command="],
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            )
        except Exception:
            return ()

        rows: list[tuple[int, int, int, _ProcessIdentity]] = []
        for line in completed.stdout.splitlines():
            fields = line.split(None, 8)
            if len(fields) != 9:
                continue
            try:
                pid = int(fields[0])
                parent_pid = int(fields[1])
                process_group_id = int(fields[2])
            except ValueError:
                continue
            rows.append(
                (
                    pid,
                    parent_pid,
                    process_group_id,
                    _ProcessIdentity(
                        pid=pid,
                        started_at=" ".join(fields[3:8]),
                        command=fields[8],
                    ),
                )
            )
        return tuple(rows)

    @classmethod
    def _descendant_processes(cls, root_pid: int) -> tuple[_ProcessIdentity, ...]:
        """返回指定 Worker 当前的进程树。

        部分隔离服务商会启动脱离当前会话的模型服务。
        脱离只改变会话，父 PID 不变，因此在 Worker 仍存活时捕获进程树，
        并在关闭协议结束后回收残留进程。
        """
        children: dict[int, list[int]] = {}
        identities: dict[int, _ProcessIdentity] = {}
        for pid, parent_pid, _, identity in cls._process_rows():
            children.setdefault(parent_pid, []).append(pid)
            identities[pid] = identity

        descendants: list[_ProcessIdentity] = []
        pending = list(children.get(root_pid, ()))
        while pending:
            pid = pending.pop()
            identity = identities.get(pid)
            if identity is not None:
                descendants.append(identity)
            pending.extend(children.get(pid, ()))
        return tuple(descendants)

    @classmethod
    def _current_identity(cls, pid: int) -> _ProcessIdentity | None:
        return next(
            (
                identity
                for row_pid, _, _, identity in cls._process_rows()
                if row_pid == pid
            ),
            None,
        )

    @classmethod
    def _process_group_members(cls, process_group_id: int) -> tuple[_ProcessIdentity, ...]:
        return tuple(
            identity
            for pid, _, row_group_id, identity in cls._process_rows()
            if row_group_id == process_group_id and pid != process_group_id
        )

    def _capture_descendants(self) -> None:
        process = self._process
        if process is None or process.returncode is not None:
            return
        for identity in self._descendant_processes(process.pid):
            self._owned_descendants[identity.pid] = identity

    def _capture_process_group(self, *, require_continuity: bool = False) -> None:
        if self._process_group_id is None:
            return
        if require_continuity and not any(
            self._current_identity(pid) == identity
            for pid, identity in self._owned_group_members.items()
        ):
            return
        for identity in self._process_group_members(self._process_group_id):
            self._owned_descendants[identity.pid] = identity
            self._owned_group_members[identity.pid] = identity

    def _terminate_descendants(self, *, force: bool = False) -> None:
        remaining = dict(self._owned_descendants)
        self._owned_descendants.clear()
        if not force:
            for identity in reversed(tuple(remaining.values())):
                if self._current_identity(identity.pid) != identity:
                    remaining.pop(identity.pid, None)
                    continue
                try:
                    os.kill(identity.pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    remaining.pop(identity.pid, None)

            deadline = time.monotonic() + 5.0
            while remaining and time.monotonic() < deadline:
                if self.locked_runtime:
                    try:
                        check_parse_cancelled()
                    except ParseCancelledError:
                        break
                for pid, identity in tuple(remaining.items()):
                    if self._current_identity(pid) != identity:
                        remaining.pop(pid, None)
                if remaining:
                    time.sleep(0.05)

        for pid, identity in remaining.items():
            if self._current_identity(pid) != identity:
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

        for path, (content, identity) in tuple(self._owned_sentinels.items()):
            if self._current_identity(identity.pid) == identity:
                continue
            if self._read_sentinel(path) == content:
                try:
                    path.unlink()
                except (FileNotFoundError, PermissionError, OSError):
                    pass
        self._owned_sentinels.clear()
        self._owned_group_members.clear()

    def close(self) -> None:
        if self._closed:
            return
        process = self._process
        self._capture_process_group()
        self._capture_descendants()
        self._capture_sentinel_processes()
        acknowledged = False
        error: Exception | None = None
        try:
            if self.locked_runtime and process is not None:
                check_parse_cancelled()
            if process is not None and process.poll() is None and process.stdin is not None:
                try:
                    process.stdin.write(json.dumps({"op": "close"}) + "\n")
                    process.stdin.flush()
                    response = self._read_response(5.0, cancellable=self.locked_runtime)
                    acknowledged = response.get("status") == "BYE"
                    if acknowledged:
                        self._wait_for_worker_exit(process, 5)
                except Exception as exc:
                    if self.locked_runtime:
                        error = exc
                        raise
        finally:
            # 即使首进程已在发送 BYE 后退出，也回收其所属的后代进程。
            if self._process is not None or self._process_group_id is not None:
                self._terminate()
            self._closed = True
            if error is not None:
                # 即使协议出错，仍使用回收后取得的最终系统状态。
                raise WorkerShutdownError(
                    acknowledged=acknowledged, returncode=process.returncode, provider=self.provider_name,
                ) from error

        if self.locked_runtime and process is not None and (
            not acknowledged or process.returncode != 0
        ):
            raise WorkerShutdownError(
                acknowledged=acknowledged, returncode=process.returncode, provider=self.provider_name,
            )


class IsolatedWorkerProvider:
    default_python = ""
    result_path_key = "markdown_path"
    worker_code = ""
    worker_program: Path | None = None
    dependency_probe_code = ""
    isolate_python = False
    checks_dependencies_before_ready = False

    def __init__(
        self,
        name: str,
        config: dict[str, Any],
        *,
        worker_factory: Callable[[dict[str, Any]], WorkerProtocol] | None = None,
    ) -> None:
        self.name = name
        self.config = dict(config)
        self._worker_factory = worker_factory or self._default_worker_factory
        # 只有当前类显式声明 READY 覆盖依赖检查才合并启动。子类可能另有依赖。
        self._probe_on_start = (
            vars(type(self)).get("checks_dependencies_before_ready") is True
            and worker_factory is None
            and type(self).preflight is IsolatedWorkerProvider.preflight
            and type(self).initialize is IsolatedWorkerProvider.initialize
        )
        self._worker: WorkerProtocol | None = None
        self._started = False
        self._closed = False
        self._deadline: float | None = None

    def set_deadline(self, deadline: float | None) -> None:
        """把同一个绝对截止时间传给已创建的 Worker。"""
        self._deadline = deadline
        if (setter := getattr(self._worker, "set_deadline", None)) is not None:
            setter(deadline)

    def _default_worker_factory(self, config: dict[str, Any]) -> WorkerProtocol:
        return JsonLineWorker(
            python_executable=Path(str(config.get("python_executable") or self.default_python)),
            worker_code=self.worker_code,
            worker_program=self.worker_program,
            provider_name=self.name,
            isolate_python=self.isolate_python,
            dependency_probe_code=self.dependency_probe_code,
            init_timeout_seconds=float(config.get("worker_init_timeout_seconds", 300)),
            preflight_timeout_seconds=float(config.get("preflight_timeout_seconds", 60)),
            env={str(k): str(v) for k, v in (config.get("env") or {}).items()},
            locked_runtime=config.get("locked_runtime") is True,
            environment=config.get("runtime_environment"),
            process_sentinel_paths=tuple(
                Path(str(value))
                for value in config.get("process_sentinel_paths") or ()
            ),
            force_child_process_group=bool(
                config.get("force_child_process_group", False)
            ),
        )

    def _get_worker(self) -> WorkerProtocol:
        if self._worker is None:
            self._worker = self._worker_factory(self.config)
            if self._deadline is not None and (setter := getattr(self._worker, "set_deadline", None)) is not None:
                setter(self._deadline)
        return self._worker

    def preflight(self) -> ProviderPreflight:
        worker_timeout(float(self.config.get("preflight_timeout_seconds", 60)), self._deadline)
        validate_asset_stat_snapshot(self.config)
        available, detail = self._get_worker().preflight()
        validate_asset_stat_snapshot(self.config)
        return ProviderPreflight(self.name, available, detail)

    def preflight_for_execution(self) -> ProviderPreflight:
        """仅在即将执行任务且 READY 已覆盖依赖检查时复用同一进程。"""
        if not self._probe_on_start:
            return self.preflight()
        # initialize 同时核对资产和启动时限。预检时限只约束导入，不能缩短后续推理预算。
        deadline = self._deadline
        probe_end = time.monotonic() + float(self.config.get("preflight_timeout_seconds", 60))
        self.set_deadline(probe_end if deadline is None else min(deadline, probe_end))
        try:
            self.initialize()
        finally:
            self.set_deadline(deadline)
        return ProviderPreflight(self.name, True, "READY")

    def initialize(self) -> None:
        if not self._started:
            worker_timeout(float(self.config.get("worker_init_timeout_seconds", 300)), self._deadline)
            validate_asset_stat_snapshot(self.config)
            self._get_worker().start()
            validate_asset_stat_snapshot(self.config)
            self._started = True
            self._closed = False

    def build_command(self, task: ProviderTask) -> dict[str, Any]:
        return {
            "op": "parse",
            "input": str(task.input_image.absolute()),
            "output_dir": str(
                Path(str(task.metadata.get("raw_output_dir") or task.input_image.parent)).absolute()
            ),
        }

    def request_prediction(self, task: ProviderTask) -> dict[str, Any]:
        """在构建命令前后核对预算，避免在截止后发出新任务。"""
        configured = float(self.config.get("predict_timeout_seconds", 600))
        deadlines = (self._deadline, task.deadline)
        worker_timeout(configured, *deadlines)
        validate_asset_stat_snapshot(self.config)
        self.initialize()
        command = self.build_command(task)
        return self._get_worker().request(command, timeout_seconds=worker_timeout(configured, *deadlines))

    def execute(self, task: ProviderTask) -> RawProviderResult:
        response = self.request_prediction(task)
        validate_asset_stat_snapshot(self.config)
        if response.get("status") != "SUCCESS":
            raise RuntimeError(f"{self.name} parse failed: {response.get('error')}")
        output_path = Path(str(response.get(self.result_path_key) or ""))
        text = output_path.read_text(encoding="utf-8", errors="replace") if output_path.is_file() else ""
        warnings = () if text.strip() else ("EMPTY_TEXT",)
        from ..normalizers.supplemental import validate_supplemental

        supplemental = validate_supplemental(
            response.get("supplemental_evidence"),
            provider=self.name,
            page=task.metadata.get("page_number"),
            markdown=text,
        )
        raw_refs = [str(value) for value in response.get("raw_refs") or []]
        return RawProviderResult(
            provider=self.name,
            task_id=task.task_id,
            status="SUCCESS",
            payload={
                "text": text.strip(),
                "confidence": None,
                "warnings": list(warnings),
                "structure": {
                    "persistent_worker": True,
                    "worker_elapsed_seconds": response.get("elapsed_seconds"),
                },
                "raw_refs": raw_refs,
                "provider_raw_refs": raw_refs,
                "worker_response": response,
            },
            markdown=text,
            elapsed_seconds=response.get("elapsed_seconds"),
            warnings=warnings,
            supplemental_evidence=supplemental,
        )

    def close(self) -> None:
        if self._closed:
            return
        try:
            if self._worker is not None:
                self._worker.close()
        finally:
            self._started = False
            self._closed = True
        validate_asset_stat_snapshot(self.config)
