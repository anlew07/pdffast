"""保留现有的 mineru 导入入口。"""

from .adapters.mineru import (
    MinerUProvider as MinerUProvider,
    WORKER_CODE as WORKER_CODE,
    WORKER_PROGRAM as WORKER_PROGRAM,
)
