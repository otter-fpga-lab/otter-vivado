"""IP 工具集成测试。

通过 mock VivadoSession 和 MCP Context，测试 ip_tools 中
inspect_ip_params / compare_xci 工具的端到端行为。
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from vivado_mcp.vivado.tcl_utils import TclResult

_FIXTURES = Path(__file__).parent / "fixtures"


# ====================================================================== #
#  共享 mock 辅助
# ====================================================================== #


def _make_tcl_result(output: str, return_code: int = 0) -> TclResult:
    """构造 TclResult 实例。"""
    return TclResult(output=output, return_code=return_code, is_error=return_code != 0)


def _mock_context(session=None):
    """创建模拟的 MCP Context。"""
    ctx = MagicMock()
    ctx.report_progress = AsyncMock()
    return ctx


# ====================================================================== #
#  compare_xci 测试
# ====================================================================== #


class TestCompareXci:
    """测试 compare_xci 工具。"""

    @pytest.mark.asyncio
    async def test_compare_fixtures(self):
        """对比两个 fixture XCI 文件，返回差异报告。"""
        from vivado_mcp.tools.ip_tools import compare_xci

        file_a = str(_FIXTURES / "sample_a.xci")
        file_b = str(_FIXTURES / "sample_b.xci")

        ctx = _mock_context()

        result = await compare_xci(
            file_a=file_a, file_b=file_b, show_all=False, ctx=ctx
        )

        assert "XCI 配置对比" in result
        assert "PF0_DEVICE_ID" in result
        assert "9024" in result
        assert "9038" in result
        assert "差异参数" in result

    @pytest.mark.asyncio
    async def test_compare_show_all(self):
        """show_all=True 显示所有参数。"""
        from vivado_mcp.tools.ip_tools import compare_xci

        file_a = str(_FIXTURES / "sample_a.xci")
        file_b = str(_FIXTURES / "sample_b.xci")

        ctx = _mock_context()

        result = await compare_xci(
            file_a=file_a, file_b=file_b, show_all=True, ctx=ctx
        )

        assert "所有参数" in result
        assert "REF_CLK_FREQ" in result

    @pytest.mark.asyncio
    async def test_compare_same_file(self):
        """同一文件对比，显示完全相同。"""
        from vivado_mcp.tools.ip_tools import compare_xci

        file_a = str(_FIXTURES / "sample_a.xci")

        ctx = _mock_context()

        result = await compare_xci(
            file_a=file_a, file_b=file_a, show_all=False, ctx=ctx
        )

        assert "完全相同" in result

    @pytest.mark.asyncio
    async def test_file_not_found(self):
        """文件不存在时返回错误。"""
        from vivado_mcp.tools.ip_tools import compare_xci

        ctx = _mock_context()

        result = await compare_xci(
            file_a="/nonexistent/a.xci",
            file_b=str(_FIXTURES / "sample_b.xci"),
            ctx=ctx,
        )

        assert "[ERROR]" in result
        assert "文件 A" in result

    @pytest.mark.asyncio
    async def test_invalid_extension(self, tmp_path):
        """非 .xci 扩展名返回错误。"""
        from vivado_mcp.tools.ip_tools import compare_xci

        bad_file = tmp_path / "test.xml"
        bad_file.write_text("<root/>")

        ctx = _mock_context()

        result = await compare_xci(
            file_a=str(bad_file),
            file_b=str(_FIXTURES / "sample_b.xci"),
            ctx=ctx,
        )

        assert "[ERROR]" in result
        assert "扩展名" in result


# ====================================================================== #
#  inspect_ip_params 测试
# ====================================================================== #


_SAMPLE_IP_OUTPUT = """\
VMCP_IP_INFO:xilinx.com:ip:xdma:4.1
VMCP_IP_PARAM:CONFIG.PCIE_BOARD_INTERFACE|pci_express_x4
VMCP_IP_PARAM:CONFIG.PF0_DEVICE_ID|9024
VMCP_IP_PARAM:CONFIG.PL_LINK_CAP_MAX_LINK_SPEED|5.0_GT/s
VMCP_IP_PARAM:CONFIG.PCIE_GT_DEVICE|GTX
VMCP_IP_PARAM:CONFIG.GT_LOC_NUM|4
VMCP_IP_PARAM_DONE
"""

_IP_NOT_FOUND_OUTPUT = """\
VMCP_IP_PARAM_ERROR:IP 'bad_ip' not found
"""


class TestInspectIpParams:
    """测试 inspect_ip_params 工具。"""

    @pytest.mark.asyncio
    async def test_returns_param_report(self):
        """正常查询返回参数报告。"""
        from vivado_mcp.tools.ip_tools import inspect_ip_params

        session = AsyncMock()
        session.execute = AsyncMock(
            return_value=_make_tcl_result(_SAMPLE_IP_OUTPUT)
        )

        ctx = _mock_context(session)

        with patch("vivado_mcp.tools.ip_tools._require_session", return_value=session):
            result = await inspect_ip_params(
                ip_name="xdma_0", session_id="default", ctx=ctx
            )

        assert "xdma_0" in result
        assert "xilinx.com:ip:xdma:4.1" in result
        assert "PF0_DEVICE_ID" in result
        assert "9024" in result

    @pytest.mark.asyncio
    async def test_filter_keyword(self):
        """使用 filter_keyword 过滤参数。"""
        from vivado_mcp.tools.ip_tools import inspect_ip_params

        session = AsyncMock()
        session.execute = AsyncMock(
            return_value=_make_tcl_result(_SAMPLE_IP_OUTPUT)
        )

        ctx = _mock_context(session)

        with patch("vivado_mcp.tools.ip_tools._require_session", return_value=session):
            result = await inspect_ip_params(
                ip_name="xdma_0", filter_keyword="gt",
                session_id="default", ctx=ctx,
            )

        assert "过滤关键词" in result
        assert "PCIE_GT_DEVICE" in result
        assert "GT_LOC_NUM" in result
        # 不应包含不匹配的参数
        assert "REF_CLK_FREQ" not in result

    @pytest.mark.asyncio
    async def test_ip_not_found(self):
        """IP 不存在时返回错误。"""
        from vivado_mcp.tools.ip_tools import inspect_ip_params

        session = AsyncMock()
        session.execute = AsyncMock(
            return_value=_make_tcl_result(_IP_NOT_FOUND_OUTPUT)
        )

        ctx = _mock_context(session)

        with patch("vivado_mcp.tools.ip_tools._require_session", return_value=session):
            result = await inspect_ip_params(
                ip_name="bad_ip", session_id="default", ctx=ctx
            )

        assert "[ERROR]" in result
        assert "未找到" in result

    @pytest.mark.asyncio
    async def test_no_session(self):
        """会话不存在时返回错误。"""
        from vivado_mcp.tools.ip_tools import inspect_ip_params

        ctx = _mock_context(None)

        with patch("vivado_mcp.tools.ip_tools._require_session", return_value=None):
            result = await inspect_ip_params(
                ip_name="xdma_0", session_id="nonexistent", ctx=ctx
            )

        assert "[ERROR]" in result

    @pytest.mark.asyncio
    async def test_invalid_ip_name(self):
        """非法 IP 名称被拦截。"""
        from vivado_mcp.tools.ip_tools import inspect_ip_params

        ctx = _mock_context(None)
        result = await inspect_ip_params(
            ip_name="xdma;rm -rf /", session_id="default", ctx=ctx
        )
        assert "[ERROR]" in result

    @pytest.mark.asyncio
    async def test_execute_exception(self):
        """Tcl 执行异常时返回错误。"""
        from vivado_mcp.tools.ip_tools import inspect_ip_params

        session = AsyncMock()
        session.execute = AsyncMock(side_effect=TimeoutError("超时"))

        ctx = _mock_context(session)

        with patch("vivado_mcp.tools.ip_tools._require_session", return_value=session):
            result = await inspect_ip_params(
                ip_name="xdma_0", session_id="default", ctx=ctx
            )

        assert "[ERROR]" in result
        assert "查询 IP 参数失败" in result

    @pytest.mark.asyncio
    async def test_tcl_error_not_fed_to_parser(self):
        """Tcl 报错(如无项目打开)→ 透传原始错误,不产出"0 参数"假报告。"""
        from vivado_mcp.tools.ip_tools import inspect_ip_params

        session = AsyncMock()
        session.execute = AsyncMock(
            return_value=_make_tcl_result(
                "ERROR: [Common 17-53] User Exception: No open project. "
                "Please open or create a project before executing this command.",
                return_code=1,
            )
        )
        ctx = _mock_context(session)

        with patch("vivado_mcp.tools.ip_tools._require_session", return_value=session):
            result = await inspect_ip_params(
                ip_name="xdma_0", session_id="default", ctx=ctx
            )

        assert "[ERROR]" in result
        # 真错误必须透传
        assert "Common 17-53" in result
        # 不能伪装成干净的"没有参数"报告
        assert "没有 CONFIG" not in result
        assert "总参数数: 0" not in result

    @pytest.mark.asyncio
    async def test_inspect_bd_cell_path(self):
        """支持 BD cell 路径（如 /subsys/clk_wiz_0），Tcl 包含 get_bd_cells 回退。"""
        from vivado_mcp.tools.ip_tools import inspect_ip_params

        session = AsyncMock()
        session.execute = AsyncMock(return_value=_make_tcl_result(_SAMPLE_IP_OUTPUT))
        ctx = _mock_context(session)

        with patch("vivado_mcp.tools.ip_tools._require_session", return_value=session):
            result = await inspect_ip_params(
                ip_name="/subsys/xdma_0", session_id="default", ctx=ctx
            )

        assert "/subsys/xdma_0" in result
        assert "xilinx.com:ip:xdma:4.1" in result
        sent_tcl = session.execute.call_args[0][0]
        assert "get_bd_cells -quiet" in sent_tcl


# ====================================================================== #
#  ip_configurator 纯逻辑与 Tcl 8.5 兼容性测试
# ====================================================================== #


class TestIpConfiguratorCore:
    """测试 ip_configurator 参数规范化、回读分类、错误归类与脚本资产。"""

    def test_normalize_config_dict_valid_and_invalid(self):
        from vivado_mcp.ip_configurator import normalize_config_dict

        out = normalize_config_dict(
            {
                "PRIM_IN_FREQ": 200.0,
                "CONFIG.USE_RESET": True,
                "config.CLKOUT2_USED": False,
                "C_GPIO_WIDTH": 8,
                "RESET_TYPE": "ACTIVE_LOW",
            }
        )
        assert out == {
            "CONFIG.PRIM_IN_FREQ": "200.0",
            "CONFIG.USE_RESET": "true",
            "CONFIG.CLKOUT2_USED": "false",
            "CONFIG.C_GPIO_WIDTH": "8",
            "CONFIG.RESET_TYPE": "ACTIVE_LOW",
        }
        assert normalize_config_dict(None) == {}
        assert normalize_config_dict({}) == {}

        with pytest.raises(ValueError):
            normalize_config_dict({"BAD KEY;rm": "1"})
        with pytest.raises(ValueError):
            normalize_config_dict({"USE_RESET": None})
        with pytest.raises(ValueError):
            normalize_config_dict({"RESET_TYPE": "LINE1\nLINE2"})
        with pytest.raises(ValueError):
            normalize_config_dict({"PRIM_IN_FREQ": float("nan")})

    def test_validate_names_and_vlnv(self):
        from vivado_mcp.ip_configurator import (
            validate_ip_or_cell_name,
            validate_vlnv_hint,
        )

        assert validate_ip_or_cell_name("/subsys/clk_wiz_0") == "/subsys/clk_wiz_0"
        assert validate_vlnv_hint("clk_wiz") == "clk_wiz"
        assert validate_vlnv_hint("*axi_gpio*", allow_glob=True) == "*axi_gpio*"

        with pytest.raises(ValueError):
            validate_ip_or_cell_name("../evil")
        with pytest.raises(ValueError):
            validate_ip_or_cell_name("-flag")
        with pytest.raises(ValueError):
            validate_vlnv_hint("*clk_wiz*", allow_glob=False)

    def test_classify_param_readback(self):
        from vivado_mcp.ip_configurator import classify_param_readback

        assert classify_param_readback("100", "50", "100.000") == "EXACT"
        assert classify_param_readback("true", "false", "1") == "EXACT"
        assert classify_param_readback("ACTIVE_LOW", "ACTIVE_HIGH", "active_low") == "EXACT"
        # MMCM/PLL 近似频率吸附
        assert classify_param_readback("148.5", "100.000", "148.4375") == "NEAREST"
        # 彻底回退到原值
        assert classify_param_readback("250.0", "100.000", "100.000") == "REVERTED"

    def test_classify_apply_error_and_range_hint(self):
        from vivado_mcp.ip_configurator import classify_apply_error

        cls, extra = classify_apply_error(
            "ERROR: [IP_Flow 19-3461] Value '900' is out of the range for parameter "
            "'CLKOUT1_REQUESTED_OUT_FREQ' . Valid values are - 4.6875 to 800.000"
        )
        assert cls == "VALUE_OUT_OF_RANGE"
        assert extra["range_hint"] == {"min": "4.6875", "max": "800.000"}

        cls2, extra2 = classify_apply_error(
            "ERROR: [IP_Flow 19-3460] Value out of range (10.0, 933.0)"
        )
        assert cls2 == "VALUE_OUT_OF_RANGE"
        assert extra2["range_hint"] == {"min": "10.0", "max": "933.0"}

        cls3, extra3 = classify_apply_error(
            "ERROR: [IP_Flow 19-3478] Validation failed for parameter "
            "'Output Freq(CLKOUT1_REQUESTED_OUT_FREQ)' with current value '100.000'"
        )
        assert cls3 == "DEPENDENT_PARAM"
        assert "CONFIG.CLKOUT1_REQUESTED_OUT_FREQ (current='100.000')" in extra3["dependent_params"]

        assert classify_apply_error("Property CONFIG.FOO is read-only")[0] == "READ_ONLY"
        assert classify_apply_error("Parameter is disabled")[0] == "PARAM_DISABLED"
        assert classify_apply_error("Property does not exist")[0] == "PARAM_NOT_FOUND"

    def test_extract_silent_ignore_and_suggest_similar(self):
        from vivado_mcp.ip_configurator import (
            extract_silent_ignore_warnings,
            suggest_similar_params,
        )

        out = (
            "INFO: ok\n"
            "WARNING: [BD 41-721] Attempt to set value 'ACTIVE_LOW' on disabled parameter "
            "'CONFIG.RESET_TYPE' of cell '/clk_wiz_0' is ignored\n"
            "WARNING: [IP_Flow 19-7090] Disabled parameter ignored\n"
        )
        hits = extract_silent_ignore_warnings(out)
        assert len(hits) == 2
        assert any("BD 41-721" in h for h in hits)

        sugs = suggest_similar_params(
            "CONFIG.CLK_OUT1_FREQ",
            [
                "CONFIG.PRIM_IN_FREQ",
                "CONFIG.CLKOUT1_REQUESTED_OUT_FREQ",
                "CONFIG.CLKOUT2_REQUESTED_OUT_FREQ",
                "CONFIG.USE_RESET",
            ],
        )
        assert "CONFIG.CLKOUT1_REQUESTED_OUT_FREQ" in sugs

    def test_bundled_tcl_helper_exists_and_tcl85_safe(self):
        from vivado_mcp.ip_configurator import bundled_ipcfg_tcl_path

        path = bundled_ipcfg_tcl_path()
        assert path.is_file()
        text = path.read_text(encoding="utf-8")
        assert "otter_ipcfg::resolve_vlnv" in text
        assert "otter_ipcfg::check_enablers" in text
        assert "otter_ipcfg::apply_verified" in text
        # 必须兼容 Tcl 8.5 (Vivado 2018.3 - 2024.2)，不能出现 Tcl 8.6 try/finally
        assert "try {" not in text


# ====================================================================== #
#  discover_ip_params & configure_ip MCP 工具集成测试
# ====================================================================== #


class TestDiscoverAndConfigureIpTools:
    """测试 discover_ip_params / configure_ip 工具注册与端到端行为。"""

    @pytest.mark.asyncio
    async def test_tools_registered_in_mcp(self):
        from vivado_mcp.server import mcp

        names = {t.name for t in await mcp.list_tools()}
        assert "discover_ip_params" in names
        assert "configure_ip" in names

    @pytest.mark.asyncio
    async def test_discover_catalog_ok_and_truncation(self):
        import json

        from vivado_mcp.tools.ip_tools import discover_ip_params

        tcl_out = (
            "VMCP_IPD:part=xc7k325tifbg676-2L\n"
            "VMCP_IPD:mode=catalog\n"
            "VMCP_IPD:vlnv=xilinx.com:ip:clk_wiz:6.0\n"
            "VMCP_IPD:availability=AVAILABLE\n"
            "VMCP_IPD:display_name=Clocking Wizard\n"
            "VMCP_IPD:target_kind=ip\n"
            "VMCP_IPD_PARAM:CONFIG.CLKOUT1_REQUESTED_OUT_FREQ|100.000|DEFAULT\n"
            "VMCP_IPD_PARAM:CONFIG.CLKOUT2_USED|false|DEFAULT\n"
            "VMCP_IPD_PARAM:CONFIG.USE_RESET|true|DEFAULT\n"
            "VMCP_IPD:total_params=120\n"
            "VMCP_IPD:done\n"
        )
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_make_tcl_result(tcl_out))
        ctx = _mock_context(session)

        with patch("vivado_mcp.tools.ip_tools._require_session", return_value=session):
            raw = await discover_ip_params(
                vlnv="clk_wiz", filter_keyword="clkout,reset", max_params=2, ctx=ctx
            )

        data = json.loads(raw)
        assert data["status"] == "ok"
        assert data["vlnv"] == "xilinx.com:ip:clk_wiz:6.0"
        assert data["availability"] == "AVAILABLE"
        assert data["total_params"] == 120
        assert data["matched_params"] == 3
        assert len(data["params"]) == 2
        assert data["params_truncated"] is True
        assert "filter_keyword" in data["hint"]

    @pytest.mark.asyncio
    async def test_discover_wrong_part_and_validation_errors(self):
        import json

        from vivado_mcp.tools.ip_tools import discover_ip_params

        ctx = _mock_context()
        # 未传 vlnv 也未传 instance_name
        bad = json.loads(await discover_ip_params(ctx=ctx))
        assert bad["status"] == "error"
        assert bad["error_type"] == "INVALID_INPUT"

        # 无会话
        with patch("vivado_mcp.tools.ip_tools._require_session", return_value=None):
            nosess = json.loads(await discover_ip_params(vlnv="clk_wiz", ctx=ctx))
        assert nosess["status"] == "error"
        assert nosess["error_type"] == "NO_SESSION"

        # WRONG_PART 提前拦截
        wrong_out = (
            "VMCP_IPD:part=xc7k325tifbg676-2L\n"
            "VMCP_IPD:mode=catalog\n"
            "VMCP_IPD:vlnv=xilinx.com:ip:versal_cips:3.4\n"
            "VMCP_IPD:availability=WRONG_PART\n"
            "VMCP_IPD_ERR:WRONG_PART|xilinx.com:ip:versal_cips:3.4 "
            "不支持当前器件 xc7k325tifbg676-2L\n"
            "VMCP_IPD:done\n"
        )
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_make_tcl_result(wrong_out))
        with patch("vivado_mcp.tools.ip_tools._require_session", return_value=session):
            wp = json.loads(await discover_ip_params(vlnv="versal_cips", ctx=ctx))
        assert wp["status"] == "error"
        assert wp["error_type"] == "WRONG_PART"
        assert wp["availability"] == "WRONG_PART"

    @pytest.mark.asyncio
    async def test_configure_ip_dry_run_no_session_needed(self):
        import json

        from vivado_mcp.tools.ip_tools import configure_ip

        ctx = _mock_context()
        raw = await configure_ip(
            name="clk_wiz_0",
            vlnv="xilinx.com:ip:clk_wiz:6.0",
            config={"PRIM_IN_FREQ": 200.0, "USE_RESET": True},
            dry_run=True,
            ctx=ctx,
        )
        data = json.loads(raw)
        assert data["status"] == "dry_run"
        assert data["config"] == {
            "CONFIG.PRIM_IN_FREQ": "200.0",
            "CONFIG.USE_RESET": "true",
        }
        expected_create = "create_ip -vlnv xilinx.com:ip:clk_wiz:6.0 -module_name clk_wiz_0"
        assert expected_create in data["tcl_snippet"]
        assert "set_property -dict" in data["tcl_snippet"]
        assert data["helper_tcl_path"].endswith("otter_ipcfg.tcl")

    @pytest.mark.asyncio
    async def test_configure_ip_create_and_verify_ok(self):
        import json

        from vivado_mcp.tools.ip_tools import configure_ip

        tcl_out = (
            "VMCP_IPC:part=xc7k325tifbg676-2L\n"
            "VMCP_IPC:target_kind=ip\n"
            "VMCP_IPC:name=clk_wiz_0\n"
            "VMCP_IPC:vlnv=xilinx.com:ip:clk_wiz:6.0\n"
            "VMCP_IPC:created=1\n"
            "VMCP_IPC_VER:CONFIG.PRIM_IN_FREQ|100.000|200.0|200.000\n"
            "VMCP_IPC_VER:CONFIG.CLKOUT1_REQUESTED_OUT_FREQ|100.000|148.5|148.4375\n"
            "VMCP_IPC:done\n"
        )
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_make_tcl_result(tcl_out))
        ctx = _mock_context(session)

        with patch("vivado_mcp.tools.ip_tools._require_session", return_value=session):
            raw = await configure_ip(
                name="clk_wiz_0",
                vlnv="clk_wiz",
                config={"PRIM_IN_FREQ": 200.0, "CLKOUT1_REQUESTED_OUT_FREQ": 148.5},
                ctx=ctx,
            )
        data = json.loads(raw)
        assert data["status"] == "ok"
        assert data["created"] is True
        assert data["applied"]["CONFIG.PRIM_IN_FREQ"]["verdict"] == "EXACT"
        assert data["applied"]["CONFIG.CLKOUT1_REQUESTED_OUT_FREQ"]["verdict"] == "NEAREST"
        assert len(data["snapped"]) == 1
        assert "148.4375" in data["tcl_snippet"]

    @pytest.mark.asyncio
    async def test_configure_ip_partial_inert_and_silent_ignore(self):
        import json

        from vivado_mcp.tools.ip_tools import configure_ip

        tcl_out = (
            "VMCP_IPC:part=xc7k325tifbg676-2L\n"
            "VMCP_IPC:target_kind=ip\n"
            "VMCP_IPC:name=clk_wiz_0\n"
            "VMCP_IPC:vlnv=xilinx.com:ip:clk_wiz:6.0\n"
            "VMCP_IPC:created=0\n"
            "WARNING: [BD 41-721] Attempt to set disabled parameter "
            "'CONFIG.CLKOUT2_REQUESTED_OUT_FREQ' is ignored\n"
            "VMCP_IPC_VER:CONFIG.CLKOUT2_REQUESTED_OUT_FREQ|100.000|50.0|100.000\n"
            "VMCP_IPC_INERT:CONFIG.CLKOUT2_REQUESTED_OUT_FREQ|CONFIG.CLKOUT2_USED|false\n"
            "VMCP_IPC:done\n"
        )
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_make_tcl_result(tcl_out))
        ctx = _mock_context(session)

        with patch("vivado_mcp.tools.ip_tools._require_session", return_value=session):
            raw = await configure_ip(
                name="clk_wiz_0",
                config={"CLKOUT2_REQUESTED_OUT_FREQ": 50.0},
                ctx=ctx,
            )
        data = json.loads(raw)
        assert data["status"] == "partial"
        assert len(data["reverted"]) == 1
        assert len(data["inert_warnings"]) == 1
        assert data["inert_warnings"][0]["enabler"] == "CONFIG.CLKOUT2_USED"
        assert len(data["silent_ignore_warnings"]) == 1

    @pytest.mark.asyncio
    async def test_configure_ip_param_not_found_and_range_error(self):
        import json

        from vivado_mcp.tools.ip_tools import configure_ip

        # 1. 参数名拼写错误 -> 返回建议
        miss_out = (
            "VMCP_IPC:part=xc7k325tifbg676-2L\n"
            "VMCP_IPC:target_kind=ip\n"
            "VMCP_IPC:name=clk_wiz_0\n"
            "VMCP_IPC:vlnv=xilinx.com:ip:clk_wiz:6.0\n"
            "VMCP_IPC:created=0\n"
            "VMCP_IPC_MISSING:CONFIG.CLK_OUT1_FREQ\n"
            "VMCP_IPC_AVAIL:CONFIG.PRIM_IN_FREQ,CONFIG.CLKOUT1_REQUESTED_OUT_FREQ,CONFIG.USE_RESET\n"
            "VMCP_IPC_ERR:PARAM_NOT_FOUND|参数不存在于当前 IP 属性表: CONFIG.CLK_OUT1_FREQ\n"
            "VMCP_IPC:done\n"
        )
        session = AsyncMock()
        session.execute = AsyncMock(return_value=_make_tcl_result(miss_out))
        ctx = _mock_context(session)

        with patch("vivado_mcp.tools.ip_tools._require_session", return_value=session):
            res1 = json.loads(
                await configure_ip(name="clk_wiz_0", config={"CLK_OUT1_FREQ": 125}, ctx=ctx)
            )
        assert res1["status"] == "error"
        assert res1["error_type"] == "PARAM_NOT_FOUND"
        assert "CONFIG.CLKOUT1_REQUESTED_OUT_FREQ" in res1["suggestions"]["CONFIG.CLK_OUT1_FREQ"]

        # 2. 越界错误 -> 解析合法范围
        rng_out = (
            "VMCP_IPC:part=xc7k325tifbg676-2L\n"
            "VMCP_IPC:target_kind=ip\n"
            "VMCP_IPC:name=clk_wiz_0\n"
            "VMCP_IPC:vlnv=xilinx.com:ip:clk_wiz:6.0\n"
            "VMCP_IPC:created=0\n"
            "VMCP_IPC_APPLY_ERR:ERROR: [IP_Flow 19-3461] Value '9999' is out of "
            "the range for parameter 'PRIM_IN_FREQ'. Valid values are - 10.000 to 933.000\n"
            "VMCP_IPC:done\n"
        )
        session.execute = AsyncMock(return_value=_make_tcl_result(rng_out))
        with patch("vivado_mcp.tools.ip_tools._require_session", return_value=session):
            res2 = json.loads(
                await configure_ip(name="clk_wiz_0", config={"PRIM_IN_FREQ": 9999}, ctx=ctx)
            )
        assert res2["status"] == "error"
        assert res2["error_type"] == "VALUE_OUT_OF_RANGE"
        assert res2["range_hint"] == {"min": "10.000", "max": "933.000"}

        # 3. 真实 Vivado 2024.2 风格: [Common 17-39] 外壳 + (4.687 - 933.000) 连字符区间解包
        rng24_out = (
            "VMCP_IPC:part=xc7k325tifbg676-2L\n"
            "VMCP_IPC:target_kind=ip\n"
            "VMCP_IPC:name=clk_wiz_0\n"
            "VMCP_IPC:vlnv=xilinx.com:ip:clk_wiz:6.0\n"
            "VMCP_IPC:created=0\n"
            "ERROR: [IP_Flow 19-3460] Validation failed on parameter "
            "'CLKOUT1_REQUESTED_OUT_FREQ' for Please enter valid freq in range (4.687 - 933.000)\n"
            "VMCP_IPC_APPLY_ERR:ERROR: [Common 17-39] 'set_property' "
            "failed due to earlier errors.\n"
            "VMCP_IPC:done\n"
        )
        session.execute = AsyncMock(return_value=_make_tcl_result(rng24_out))
        with patch("vivado_mcp.tools.ip_tools._require_session", return_value=session):
            res3 = json.loads(
                await configure_ip(
                    name="clk_wiz_0", config={"CLKOUT1_REQUESTED_OUT_FREQ": 9999}, ctx=ctx
                )
            )
        assert res3["status"] == "error"
        assert res3["error_type"] == "VALUE_OUT_OF_RANGE"
        assert res3["range_hint"] == {"min": "4.687", "max": "933.000"}
        assert "IP_Flow 19-3460" in res3["error_message"]

    def test_generated_tcl_is_pure_ascii_and_guards_bd(self):
        from vivado_mcp.ip_configurator import (
            build_configure_ip_tcl,
            build_discover_ip_tcl,
        )

        d_tcl = build_discover_ip_tcl(vlnv="clk_wiz", scratch_dir="C:/temp/disc")
        c_tcl = build_configure_ip_tcl(
            name="clk_wiz_0",
            vlnv="clk_wiz",
            config={"CONFIG.PRIM_IN_FREQ": "200.0"},
            scratch_dir="C:/temp/disc",
        )
        assert d_tcl.isascii()
        assert c_tcl.isascii()
        assert "get_bd_designs -quiet" in d_tcl
        assert "get_bd_designs -quiet" in c_tcl
        assert "__vmcp_disc_" not in d_tcl
