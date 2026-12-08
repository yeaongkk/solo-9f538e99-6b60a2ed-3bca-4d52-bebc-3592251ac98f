"""FastAPI application: HLS high-bitrate late-arrival drill.

Run locally (origin first):
    python3 origin/origin_server.py            # :8081, serves ./media
    ORIGIN_BASE_URL=http://127.0.0.1:8081 \
        PYTHONPATH=/workspace \
        python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000

The interactive API docs are at /docs (Swagger UI); a dependency-free control
console is served at /console.
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from .engine import Drill, DrillError, SegmentNotReady
from .media import SEGMENT_COUNT, SEGMENT_DURATION, WINDOW_SIZE
from .playlists import (
    HIGH_PLAYLIST_PATH,
    LOW_PLAYLIST_PATH,
    MASTER_PATH,
    render_master,
    render_media_playlist,
)
from .schemas import AdvanceIn, CacheWriteFaultIn, FaultIn, RetryIn

REPO_ROOT = Path(__file__).resolve().parent.parent
CONSOLE_HTML = Path(__file__).with_name("console.html")
STATIC_DIR = Path(__file__).with_name("static")

ORIGIN_BASE_URL = os.environ.get("ORIGIN_BASE_URL", "http://127.0.0.1:8081")
POLL_INTERVAL = float(os.environ.get("DRILL_POLL_INTERVAL", "0.1"))
PREFETCH_AHEAD = int(os.environ.get("DRILL_PREFETCH_AHEAD", "2"))
MAX_FETCH_ATTEMPTS = int(os.environ.get("DRILL_MAX_ATTEMPTS", "3"))
FETCH_TIMEOUT = float(os.environ.get("DRILL_FETCH_TIMEOUT", "20"))
# High-tier body cache: retained TS bodies stay in RAM up to this byte cap;
# anything above it (including a single over-budget segment) is spooled to a
# local temp file under DRILL_SPOOL_DIR.
HIGH_CACHE_MEMORY_LIMIT = int(
    os.environ.get("DRILL_HIGH_CACHE_MEMORY_BYTES", str(700_000)))
HIGH_CACHE_SPOOL_DIR = os.environ.get(
    "DRILL_SPOOL_DIR", "/tmp/hls-drill-spool")

M3U8_MEDIA_TYPE = "application/vnd.apple.mpegurl; charset=utf-8"

TAG_CONTROL = "1 · 演练控制（/docs 逐片推进）"
TAG_HLS = "2 · HLS 清单与分片"
TAG_OBSERVE = "3 · 状态与观测"


def create_drill() -> Drill:
    return Drill(
        ORIGIN_BASE_URL,
        segment_count=SEGMENT_COUNT,
        segment_duration=SEGMENT_DURATION,
        window_size=WINDOW_SIZE,
        prefetch_ahead=PREFETCH_AHEAD,
        poll_interval=POLL_INTERVAL,
        max_attempts=MAX_FETCH_ATTEMPTS,
        fetch_timeout=FETCH_TIMEOUT,
        memory_limit_bytes=HIGH_CACHE_MEMORY_LIMIT,
        spool_dir=HIGH_CACHE_SPOOL_DIR,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    drill = create_drill()
    app.state.drill = drill
    drill.start()
    try:
        yield
    finally:
        drill.close()


app = FastAPI(
    title="HLS 高码率晚到分发演练",
    version="1.0.0",
    description=(
        "直播高码率分片可能晚于低码率到达。本服务把 FastAPI 作为 HLS 分发演练台：\n\n"
        "1. 用 `POST /api/low/advance` 在 **/docs** 逐片推进低档清单（低档始终正常）。\n"
        "2. 用 `POST /api/faults` 让**指定高档分片**在本地 HTTP 源站上延迟或读取失败。\n"
        "3. 高档预取器提前从源站取片；只有当高档完整覆盖低档最近三片的时间窗时，"
        "主清单 `master.m3u8` 才列入高档。\n"
        "4. 高档缺片时从主清单退出（`high.m3u8` 返回 503）；清故障补齐，"
        "或继续推进让缺口滑出最近三片窗口（错过缺口）后自动恢复。\n"
        "5. `GET /api/state` 返回高档**实际取片次数** `high_fetch_count` 与"
        "**恢复时刻** `recovered_at` / `recovery`。\n\n"
        "**高档正文缓存（内存紧张也能发高档）**：留存的 TS 正文按字节合计受可配置的"
        "内存上限 `DRILL_HIGH_CACHE_MEMORY_BYTES` 约束，并发预取共享该额度；超额度的"
        "正文（含单片超额度）溢写到本地临时文件但仍缓存，分片收齐存妥后才用于高档清单"
        "发布。`/api/state` 的 `cache` 段给出内存/磁盘正文占用与临时文件实际读写字节；"
        "`POST /api/cache/write-fault` 可注入写盘失败以验证重试，重置会清空本轮缓存并"
        "丢弃迟到的旧片及其临时文件。\n\n"
        "也可打开 `/console` 使用无依赖的可视化控制台。"
    ),
    lifespan=lifespan,
    # /docs is served below with vendored Swagger UI assets (offline-friendly).
    docs_url=None,
    openapi_tags=[
        {"name": TAG_CONTROL, "description": "推进低档、注入/清除故障、重置与重试。"},
        {"name": TAG_HLS, "description": "同一份主清单派生的两档清单与分片下载。"},
        {"name": TAG_OBSERVE, "description": "状态、事件流与源站统计。"},
    ],
)

# Vendored Swagger UI assets (app/static/swagger) so /docs works without CDN.
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/docs", include_in_schema=False)
def custom_docs() -> Response:
    return get_swagger_ui_html(
        openapi_url=app.openapi_url or "/openapi.json",
        title=f"{app.title} · Swagger",
        swagger_js_url="/static/swagger/swagger-ui-bundle.js",
        swagger_css_url="/static/swagger/swagger-ui.css",
        swagger_favicon_url="/static/swagger/favicon-32x32.png",
    )


def drill() -> Drill:
    return app.state.drill  # type: ignore[no-any-return]


# ---------------------------------------------------------------------------
# Root / static console
# ---------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/console", include_in_schema=False)
def console() -> FileResponse:
    return FileResponse(str(CONSOLE_HTML), media_type="text/html; charset=utf-8")


@app.get("/healthz", tags=[TAG_OBSERVE], summary="健康检查")
def healthz() -> dict[str, Any]:
    d = drill()
    return {"ok": True, "service": "hls-high-late-drill", "phase": d.phase,
            "origin_base": d.origin_base}


# ---------------------------------------------------------------------------
# Control plane
# ---------------------------------------------------------------------------
@app.post(
    "/api/low/advance",
    tags=[TAG_CONTROL],
    summary="逐片推进低档清单（演练主时钟）",
    response_description="推进后的完整演练状态",
)
def low_advance(body: AdvanceIn) -> dict[str, Any]:
    """Advance the low playlist edge by `count` segments (default 1).

    Each advance re-evaluates the shared last-three window and may trigger a
    high-tier drop or an age-out recovery.
    """
    return drill().advance(body.count)


@app.post(
    "/api/faults",
    tags=[TAG_CONTROL],
    status_code=201,
    summary="对指定分片注入延迟或读取失败（作用于本地源站）",
    response_description="已武装的故障规则",
)
def arm_fault(body: FaultIn) -> dict[str, Any]:
    try:
        rule = drill().arm_fault(body.model_dump(exclude_none=True))
    except DrillError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "rule": rule}


@app.get("/api/faults", tags=[TAG_CONTROL], summary="列出当前故障规则（与源站同步）")
def list_faults() -> dict[str, Any]:
    try:
        rules = drill().sync_faults()
    except DrillError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"faults": rules}


@app.delete("/api/faults/{fid}", tags=[TAG_CONTROL], summary="移除一条故障（补齐路径）")
def remove_fault(fid: str) -> dict[str, Any]:
    try:
        result = drill().remove_fault(fid)
    except DrillError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, **result}


@app.post("/api/faults/clear", tags=[TAG_CONTROL], summary="清除全部故障并重新排队缺片")
def clear_faults() -> dict[str, Any]:
    return {"ok": True, **drill().clear_faults()}


@app.post("/api/high/retry", tags=[TAG_CONTROL], summary="手动重取高档缺片")
def high_retry(body: RetryIn | None = None) -> dict[str, Any]:
    segment = body.segment if body is not None else None
    try:
        return {"ok": True, **drill().retry(segment)}
    except DrillError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post(
    "/api/cache/write-fault",
    tags=[TAG_CONTROL],
    status_code=201,
    summary="注入本地临时文件写盘失败（验证写盘失败重试路径）",
    response_description="剩余强制写失败次数与累计写失败计数",
)
def arm_cache_write_fault(body: CacheWriteFaultIn) -> dict[str, Any]:
    """Force the next N high-tier spool (temp-file) writes to fail locally.

    The segment whose write fails keeps its pending/fetching lifecycle and is
    retried under the normal backoff/max-attempt rules; every other segment
    continues downloading and serving.
    """
    return {"ok": True, **drill().arm_cache_write_failures(body.count)}


@app.get(
    "/api/cache/write-fault",
    tags=[TAG_OBSERVE],
    summary="查看写盘故障注入状态（剩余次数/累计写失败）",
)
def cache_write_fault_status() -> dict[str, Any]:
    return drill().cache_write_fault_status()


@app.post("/api/reset", tags=[TAG_CONTROL], summary="重置整场演练（清故障/计数/状态）")
def reset() -> dict[str, Any]:
    return drill().reset()


# ---------------------------------------------------------------------------
# Observation
# ---------------------------------------------------------------------------
@app.get("/api/state", tags=[TAG_OBSERVE], summary="演练完整状态：窗口、取片次数、掉档/恢复")
def get_state() -> dict[str, Any]:
    return drill().state_dict()


@app.get("/api/events", tags=[TAG_OBSERVE], summary="事件流（推进/取片/掉档/恢复）")
def get_events(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
    return {"events": drill().list_events(limit)}


@app.get("/api/origin/stats", tags=[TAG_OBSERVE], summary="本地源站视角的请求计数与故障命中")
def origin_stats() -> dict[str, Any]:
    try:
        return drill().origin_stats()
    except DrillError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# HLS playlists
# ---------------------------------------------------------------------------
def _m3u8(text: str, status_code: int = 200) -> Response:
    return Response(
        content=text,
        status_code=status_code,
        media_type=M3U8_MEDIA_TYPE,
        headers={"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"},
    )


@app.get(MASTER_PATH, tags=[TAG_HLS], summary="主清单 master.m3u8（两档的唯一入口）")
def master_playlist() -> Response:
    d = drill()
    state = d.state_dict()
    text = render_master(
        edge=d.edge,
        status=d.phase,
        drop_reason="incomplete_window" if d.phase == "dropped" else None,
        missing=state["high_availability"]["window_missing"],
    )
    return _m3u8(text)


@app.get(LOW_PLAYLIST_PATH, tags=[TAG_HLS], summary="低档清单（最近三片窗口，始终可用）")
def low_playlist() -> Response:
    d = drill()
    return _m3u8(render_media_playlist("low", edge=d.edge,
                                       segment_duration=SEGMENT_DURATION,
                                       window_size=WINDOW_SIZE))


@app.get(HIGH_PLAYLIST_PATH, tags=[TAG_HLS], summary="高档清单（仅健康时 200；缺片退出时 503）")
def high_playlist() -> Response:
    d = drill()
    if d.phase == "dropped":
        state = d.state_dict()
        raise HTTPException(
            status_code=503,
            detail={
                "status": "dropped",
                "message": "high tier exited the master because the current "
                           "last-three window is not fully covered",
                "window": state["window"],
                "missing": state["high_availability"]["window_missing"],
                "recovery": state["recovery"],
                "hint": "clear faults / retry to fill the gap, or advance low "
                        "until the missing indices age out of the window",
            },
        )
    if d.phase == "idle":
        # Before the first advance there is no reference window yet; still
        # return an empty-but-valid live playlist.
        return _m3u8(render_media_playlist("high", edge=d.edge,
                                           segment_duration=SEGMENT_DURATION,
                                           window_size=WINDOW_SIZE))
    return _m3u8(render_media_playlist("high", edge=d.edge,
                                       segment_duration=SEGMENT_DURATION,
                                       window_size=WINDOW_SIZE))


# ---------------------------------------------------------------------------
# Segment delivery (relative URIs inside the variant playlists)
# ---------------------------------------------------------------------------
@app.get(
    "/hls/segments/{rendition}/seg_{index}.ts",
    tags=[TAG_HLS],
    summary="分片下载：low 实时回源代理；high 取自预取缓存",
)
def segment(rendition: str, index: int) -> Response:
    d = drill()
    if rendition not in ("low", "high"):
        raise HTTPException(status_code=404, detail=f"unknown rendition {rendition}")
    if not (0 <= index < SEGMENT_COUNT):
        raise HTTPException(status_code=404, detail="segment index out of range")
    try:
        if rendition == "low":
            data = d.serve_low(index)
        else:
            data = d.serve_high(index)
    except SegmentNotReady as exc:
        raise HTTPException(status_code=409, detail={
            "error": "high_segment_not_ready",
            "rendition": exc.rendition,
            "segment": exc.index,
            "hint": "The segment is not in the high store; it is not listed "
                    "while the window is incomplete.",
        }) from exc
    except DrillError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return Response(
        content=data,
        media_type="video/mp2t",
        headers={
            "Cache-Control": "no-store",
            "Access-Control-Allow-Origin": "*",
            "X-Drill-Rendition": rendition,
            "X-Drill-Segment": f"{index:03d}",
        },
    )
