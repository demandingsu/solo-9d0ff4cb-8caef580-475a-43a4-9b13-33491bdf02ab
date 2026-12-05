"""FastAPI entrypoint for the festival splicing flicker re-review service."""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.database import init_db
from app.routers import edit_lists, materials, reviews


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="影展接片 · 剪口闪动复看服务",
    description=(
        "接收同帧率素材的逐帧亮度与剪辑单，按片方设定的 N/D/K 扫描 N 帧窗口，"
        "列出亮度绝对差达到 D 的相邻帧对次数超过 K、且至少一次跳变落在剪口的窗口，"
        "标出剪口编号与两侧源帧；复看结果记入 SQLite，改剪后按窗口内容身份沿用或退回。"
        "演示请见本页 /docs。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)

app.include_router(materials.router)
app.include_router(edit_lists.router)
app.include_router(reviews.router)


@app.get("/health", tags=["服务"], summary="健康检查")
def health() -> dict[str, str]:
    return {"status": "ok"}
