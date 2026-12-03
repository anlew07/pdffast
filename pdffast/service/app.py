"""
PDFFast 的 HTTP 适配器。

注意：

本模块负责服务端接入。
解析逻辑由 PDFFast Core 提供。

职责只有：

HTTP 上传
    ↓
保存为临时 PDF
    ↓
PDFFastParser.parse(Path)
    ↓
把 ParseResult 映射成 HTTP JSON

PDFFast Core 不感知 FastAPI。
"""

from __future__ import annotations

import os
import asyncio
import threading
import logging
import math
from contextlib import asynccontextmanager
import shutil
import tempfile
from pathlib import Path
from uuid import uuid4

from fastapi import (
    FastAPI,
    File,
    HTTPException,
    UploadFile,
)
from pydantic import BaseModel

from pdffast.runtime import cancellable_parse

from pdffast import (
    PDFFastError,
    PDFFastParser,
    ExecutionTimeoutError,
)


# ============================================================
# 服务配置
# ============================================================

PROJECT_ROOT = Path(
    os.getenv(
        "PDFFAST_PROJECT_ROOT",
        Path.cwd(),
    )
).expanduser().absolute()

OUTPUT_ROOT = Path(
    os.getenv(
        "PDFFAST_OUTPUT_ROOT",
        PROJECT_ROOT / "outputs" / "service",
    )
).expanduser().absolute()


# ============================================================
# 服务响应
# ============================================================


class HealthResponse(BaseModel):
    status: str


class ParseResponse(BaseModel):
    """
    对业务系统公开的稳定 HTTP 契约。

    对接方只依赖稳定的公开字段。
    """

    schema_version: str = "1.0"

    run_id: str

    markdown: str

    canonical: dict

    audit: dict


# ============================================================
# 应用入口
# ============================================================

def _cleanup_budget() -> float:
    budget = float(os.environ.get("PDFFAST_SHUTDOWN_CLEANUP_SECONDS", "30"))
    if not math.isfinite(budget) or budget <= 0:
        raise ValueError("PDFFAST_SHUTDOWN_CLEANUP_SECONDS must be finite and positive")
    return budget


@asynccontextmanager
async def service_lifespan(application: FastAPI):
    budget = _cleanup_budget()
    try:
        yield
    finally:
        # Uvicorn 在优雅关停时段结束后取消 HTTP 任务，再发出生命周期关闭事件。
        # 服务持续持有解析任务，直到清理完成。
        active = dict(application.state.parse_operations)
        for cancelled, _ in active.values():
            cancelled.set()
        if active:
            _, pending = await asyncio.wait(active, timeout=budget)
            if pending:
                logging.getLogger(__name__).error(
                    "PDFFast shutdown cleanup incomplete after %ss; run_ids=%s. "
                    "In-process native calls cannot be forcibly stopped safely.",
                    budget, [active[task][1] for task in pending],
                )


app = FastAPI(
    title="PDFFast Service",
    version="0.1.0",
    lifespan=service_lifespan,
)
app.state.parse_operations = {}


# ============================================================
# 解析器工厂
# ============================================================


def create_parser() -> PDFFastParser:
    """
    每次请求创建一个 Parser。

    当前先保持生命周期简单。
    """

    return PDFFastParser(
        project_root=PROJECT_ROOT,
        output_root=OUTPUT_ROOT,
        output_mode="minimal",
    )


# ============================================================
# 健康检查
# ============================================================


@app.get(
    "/health",
    response_model=HealthResponse,
)
def health() -> HealthResponse:
    """
    只表示 HTTP Service 已启动。

    当前不代表所有 Provider / 模型均 READY。
    """

    return HealthResponse(
        status="UP"
    )


# ============================================================
# 解析接口
# ============================================================


def _parse_pdf_sync(
    file: UploadFile,
    run_id: str,
) -> ParseResponse:
    """
    上传 PDF 并执行一次完整 PDFFast 解析。

    JudgeAI 后续只依赖此接口。
    """

    filename = (
        file.filename
        or "document.pdf"
    )

    if not filename.lower().endswith(
        ".pdf"
    ):
        raise HTTPException(
            status_code=400,
            detail="仅支持 PDF 文件",
        )

    # --------------------------------------------------------
    # HTTP UploadFile 不进入 Core。
    #
    # 先保存成普通本地文件。
    # --------------------------------------------------------

    with tempfile.TemporaryDirectory(
        prefix="pdffast_upload_"
    ) as temp_dir:

        pdf_path = (
            Path(temp_dir)
            / "input.pdf"
        )

        try:

            with pdf_path.open(
                "wb"
            ) as output_file:

                shutil.copyfileobj(
                    file.file,
                    output_file,
                )

            if (
                pdf_path.stat().st_size
                <= 0
            ):
                raise HTTPException(
                    status_code=400,
                    detail="PDF 文件为空",
                )

            parser = create_parser()

            result = parser.parse(
                pdf_path,
                run_id=run_id,
                case_id=filename,
            )

            return ParseResponse(
                run_id=run_id,

                markdown=(
                    result.markdown
                ),

                canonical=(
                    result.canonical
                ),

                audit=(
                    result.audit
                ),
            )

        except HTTPException:
            raise

        except PDFFastError as exc:
            contract = exc.to_contract(run_id=run_id)
            raise HTTPException(
                status_code=504 if isinstance(exc, ExecutionTimeoutError) else 500,
                detail={**contract, "error_type": type(exc).__name__, "message": contract["error"]["message"]},
            ) from exc

        finally:
            file.file.close()

@app.post("/parse", response_model=ParseResponse)
async def parse_pdf(file: UploadFile = File(...)) -> ParseResponse:
    """保留同步解析，并在服务关停期间按任务取消。

    Uvicorn 先为请求保留已配置的优雅关停时间。
    在这段时间后发出的取消会使解析在安全检查点停止，
    并解除隔离 Worker 的等待。进程内原生调用必须返回后才能
    观察取消信号，以免强行中止 Python 线程。
    """
    cancelled = threading.Event()
    run_id = f"api_{uuid4().hex}"
    with cancellable_parse(cancelled):
        operation = asyncio.create_task(asyncio.to_thread(_parse_pdf_sync, file, run_id))
        active = app.state.parse_operations
        active[operation] = (cancelled, run_id)
        def completed(task):
            active.pop(task, None)
            if not task.cancelled():
                task.exception()  # 即使 HTTP 任务被重复取消，仍应读取解析失败。
        operation.add_done_callback(completed)
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            cancelled.set()
            try:
                await asyncio.shield(operation)
            except BaseException:
                # 被中断的解析自行记录失败，并在 finally 中清理。
                # HTTP 任务继续传播取消，不返回 200。
                pass
            raise
