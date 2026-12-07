"""工程目录约定查询、标准工程建仓与交付签出工具。"""

import asyncio
import json

from mcp.server.mcpserver import Context

from vivado_mcp.project_layout import (
    LayoutError,
    inspect_layout_hygiene,
    query_session_xpr,
    resolve_layout,
)
from vivado_mcp.project_scaffold import (
    normalize_xpr_project_path,
    promote_artifacts,
)
from vivado_mcp.project_scaffold import (
    scaffold_vivado_project as _scaffold_vivado_project,
)
from vivado_mcp.server import _NO_SESSION, _require_session, mcp


@mcp.tool()
async def get_project_layout(
    project: str = "", session_id: str = "default", ctx: Context = None,
) -> str:
    """只读解析工程目录约定（支持 otter-vivado.toml [layout]）及卫生提示；
    留空取 session_id 当前工程，不创建目录。"""
    try:
        source = "argument"
        if not project.strip():
            session = await _require_session(ctx, session_id)
            if session is None:
                raise LayoutError(
                    _NO_SESSION.format(sid=session_id) + " 或直接传入 project=.xpr 路径。"
                )
            project = await query_session_xpr(session) or ""
            if not project:
                raise LayoutError(
                    f"会话 '{session_id}' 当前没有打开工程；请先打开工程或传入 project=.xpr 路径。"
                )
            source = "session"
        layout = resolve_layout(project)
        hygiene = await asyncio.to_thread(inspect_layout_hygiene, layout)
        return json.dumps(
            {**layout.to_dict(), "source": source, "hygiene": hygiene},
            ensure_ascii=False,
        )
    except (LayoutError, OSError) as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)


@mcp.tool()
async def scaffold_vivado_project(
    project_dir: str,
    part: str,
    project_name: str = "",
    top_name: str = "",
    hdl_lang: str = "sv",
    with_vitis: bool = False,
    allow_existing_dir: bool = False,
    create_xpr: bool = False,
    vivado_path: str = "",
    ctx: Context = None,
) -> str:
    """按统一规范初始化原生 Vivado 工程骨架（顶层 <CHIP>_TOP、.gitignore、Download/Debug）；
    传 create_xpr=True 时同步无头生成 GUI 可直开的 .xpr。"""
    try:
        result = await asyncio.to_thread(
            _scaffold_vivado_project,
            project_dir,
            part=part,
            project_name=project_name,
            top_name=top_name,
            hdl_lang=hdl_lang,
            with_vitis=with_vitis,
            allow_existing_dir=allow_existing_dir,
            create_xpr=create_xpr,
            vivado_path=vivado_path,
        )
        return json.dumps(result, ensure_ascii=False)
    except (LayoutError, ValueError, FileExistsError, RuntimeError, OSError) as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)


@mcp.tool()
async def promote_vivado_artifacts(
    project: str,
    files: list[str] | None = None,
    label: str = "",
    note: str = "",
    overwrite: bool | None = None,
    run_name: str = "impl_1",
    normalize_xpr: bool = False,
    ctx: Context = None,
) -> str:
    """将 .runs/impl_1 或指定产物签出到 Download/（多版本单层 Download/<label>/）并更新清单；
    仅传 normalize_xpr=True 且 files=[] 时可单独还原 .xpr 相对 Path。"""
    try:
        if normalize_xpr and files is not None and len(files) == 0:
            layout = resolve_layout(project)
            if layout.xpr is None:
                raise LayoutError(f"目录 {layout.project_root} 未找到 .xpr。")
            res = await asyncio.to_thread(normalize_xpr_project_path, layout.xpr, check_only=False)
            return json.dumps(res, ensure_ascii=False)
        result = await asyncio.to_thread(
            promote_artifacts,
            project,
            files=files,
            label=label,
            note=note,
            overwrite=overwrite,
            run_name=run_name,
            normalize_xpr=normalize_xpr,
        )
        return json.dumps(result, ensure_ascii=False)
    except (LayoutError, ValueError, FileNotFoundError, FileExistsError, OSError) as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)
