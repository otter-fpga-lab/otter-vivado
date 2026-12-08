"""离线 .bd 解析、.xpr 重复源/BD_wrapper 预检与 export_hardware 回归测试。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from vivado_mcp.analysis.bd_parser import format_bd, parse_bd
from vivado_mcp.analysis.xpr_parser import format_xpr, parse_xpr
from vivado_mcp.tools.flow_tools import export_hardware
from vivado_mcp.tools.introspect_tools import parse_bd as parse_bd_tool
from vivado_mcp.vivado.tcl_utils import TclResult


def _sample_bd_doc() -> dict:
    return {
        "design": {
            "design_info": {
                "name": "BD",
                "device": "xczu7ev-ffvc1156-2-i",
                "tool_version": "2024.2",
                "validated": "true",
                "synth_flow_mode": "Hierarchical",
                "boundary_crc": "0x1234",
            },
            "ports": {
                "clk_100m": {
                    "type": "clk",
                    "direction": "O",
                    "parameters": {"FREQ_HZ": {"value": "100000000"}},
                },
                "gpio_out": {
                    "direction": "O",
                    "left": "7",
                    "right": "0",
                },
            },
            "interface_ports": {
                "IIC_0": {
                    "mode": "Master",
                    "vlnv": "xilinx.com:interface:iic_rtl:1.0",
                    "vlnv_bus_definition": "xilinx.com:interface:iic:1.0",
                }
            },
            "components": {
                "zynq_ultra_ps_e_0": {
                    "vlnv": "xilinx.com:ip:zynq_ultra_ps_e:3.5",
                    "parameters": {
                        "PSU__FPGA_PL0_ENABLE": {"value": "1"},
                        "PSU__FPGA_PL2_ENABLE": {"value": "1"},
                        "PSU__GPIO_EMIO_WIDTH": {"value": "8"},
                    },
                },
                "sub_hier": {
                    "type": "hier",
                    "components": {
                        "axi_iic_0": {
                            "vlnv": "xilinx.com:ip:axi_iic:2.1",
                            "parameters": {"C_SCL_INERTIAL_DELAY": {"value": "5"}},
                        },
                        "rtl_bridge": {
                            "reference_info": {"ref_name": "custom_bridge"},
                            "parameters": {"WIDTH": {"value": "32"}},
                        },
                    },
                    "nets": {
                        "sub_clk": {"ports": ["axi_iic_0/s_axi_aclk", "rtl_bridge/clk"]},
                    },
                },
            },
            "nets": {
                "ps_clk0": {"ports": ["zynq_ultra_ps_e_0/pl_clk0", "clk_100m"]},
            },
            "interface_nets": {
                "iic_bus": {"interface_ports": ["IIC_0", "sub_hier/axi_iic_0/IIC"]},
            },
            "addressing": {
                "/zynq_ultra_ps_e_0": {
                    "address_spaces": {
                        "Data": {
                            "segments": {
                                "SEG_axi_iic_0_Reg": {
                                    "address_block": "/sub_hier/axi_iic_0/S_AXI/Reg",
                                    "offset": "0x80020000",
                                    "range": "64K",
                                }
                            }
                        }
                    }
                }
            },
        }
    }


class TestBdParser:
    def test_parse_bd_summary_params_nets_address_and_hier(self, tmp_path: Path):
        bd_file = tmp_path / "BD.bd"
        bd_file.write_text(json.dumps(_sample_bd_doc()), encoding="utf-8")

        summary = parse_bd(str(bd_file))
        assert summary.name == "BD"
        assert summary.device == "xczu7ev-ffvc1156-2-i"
        assert summary.tool_version == "2024.2"
        paths = {c.path: c for c in summary.components}
        assert "/zynq_ultra_ps_e_0" in paths
        assert paths["/sub_hier"].kind == "hier"
        assert paths["/sub_hier/axi_iic_0"].vlnv == "xilinx.com:ip:axi_iic:2.1"
        assert paths["/sub_hier/rtl_bridge"].kind == "module_ref"
        assert len(summary.nets) == 2
        assert len(summary.address_map) == 1
        assert summary.to_dict()["device"] == "xczu7ev-ffvc1156-2-i"

        overview = format_bd(summary)
        assert "/zynq_ultra_ps_e_0" in overview
        assert "0x80020000" in overview
        assert "gpio_out[7:0]" in overview

        ps_params = format_bd(
            summary, cell="zynq_ultra_ps_e_0", filter_keyword="PL2,EMIO"
        )
        assert "PSU__FPGA_PL2_ENABLE = 1" in ps_params
        assert "PSU__GPIO_EMIO_WIDTH = 8" in ps_params
        assert "PSU__FPGA_PL0_ENABLE" not in ps_params

        truncated = format_bd(summary, section="params", cell="zynq_ultra_ps_e_0", max_params=1)
        assert "已截断其余 2 条参数" in truncated

        nets_txt = format_bd(summary, section="nets", filter_keyword="iic")
        assert "sub_clk" in nets_txt
        assert "iic_bus" in nets_txt

        addr_txt = format_bd(summary, section="address")
        assert "/sub_hier/axi_iic_0/S_AXI/Reg" in addr_txt

    def test_parse_bd_rejects_legacy_xml_and_bad_inputs(self, tmp_path: Path):
        xml_bd = tmp_path / "old.bd"
        xml_bd.write_text("<?xml version='1.0'?><bd/>", encoding="utf-8")
        with pytest.raises(ValueError, match="XML"):
            parse_bd(str(xml_bd))

        bad_ext = tmp_path / "not_bd.json"
        bad_ext.write_text("{}", encoding="utf-8")
        with pytest.raises(ValueError, match="\\.bd"):
            parse_bd(str(bad_ext))

        with pytest.raises(FileNotFoundError):
            parse_bd(str(tmp_path / "missing.bd"))

    @pytest.mark.asyncio
    async def test_parse_bd_mcp_tool_registered_and_runs(self, tmp_path: Path):
        from vivado_mcp.server import mcp

        names = {t.name for t in await mcp.list_tools()}
        assert "parse_bd" in names

        bd_file = tmp_path / "BD.bd"
        bd_file.write_text(json.dumps(_sample_bd_doc()), encoding="utf-8")
        out = await parse_bd_tool(
            str(bd_file), cell="zynq_ultra_ps_e_0", filter_keyword="EMIO"
        )
        assert "PSU__GPIO_EMIO_WIDTH = 8" in out
        err = await parse_bd_tool(str(tmp_path / "missing.bd"))
        assert err.startswith("[ERROR]")


class TestXprDuplicateDetection:
    def test_detects_duplicate_in_xpr_and_wrapper_shadow_on_disk(self, tmp_path: Path):
        proj = tmp_path / "demo_proj"
        proj.mkdir()
        xpr = proj / "demo_proj.xpr"
        xpr.write_text(
            """<?xml version="1.0" encoding="UTF-8"?>
<Project Version="7" Minor="71">
  <Configuration><Option Name="Part" Val="xczu7ev-ffvc1156-2-i"/></Configuration>
  <FileSets>
    <FileSet Name="sources_1" Type="DesignSrcs">
      <File Path="$PSRCDIR/sources_1/bd/BD/hdl/BD_wrapper.v"/>
      <File Path="$PSRCDIR/sources_1/imports/hdl/BD_wrapper.v"/>
      <File Path="$PPRDIR/rtl/a/foo.v"/>
      <File Path="$PPRDIR/rtl/b/foo.v"/>
    </FileSet>
  </FileSets>
</Project>""",
            encoding="utf-8",
        )
        cfg = parse_xpr(str(xpr))
        assert len(cfg.duplicate_design_srcs) == 2
        by_name = {d["filename"]: d for d in cfg.duplicate_design_srcs}
        assert by_name["BD_wrapper.v"]["kind"] == "duplicate_in_xpr"
        assert by_name["BD_wrapper.v"]["is_bd_wrapper"] is True
        assert by_name["foo.v"]["is_bd_wrapper"] is False
        txt = format_xpr(cfg)
        assert "重复源文件 / BD_wrapper 冲突预检" in txt
        assert "[BD_WRAPPER/duplicate_in_xpr]" in txt

        # Single wrapper in .xpr + shadow file on disk in imports/hdl
        xpr_shadow = proj / "shadow_proj.xpr"
        xpr_shadow.write_text(
            """<?xml version="1.0" encoding="UTF-8"?>
<Project Version="7" Minor="71">
  <Configuration><Option Name="Part" Val="xczu7ev-ffvc1156-2-i"/></Configuration>
  <FileSets>
    <FileSet Name="sources_1" Type="DesignSrcs">
      <File Path="$PSRCDIR/sources_1/bd/BD/hdl/BD_wrapper.v"/>
    </FileSet>
  </FileSets>
</Project>""",
            encoding="utf-8",
        )
        imp_wrap = proj / "shadow_proj.srcs" / "sources_1" / "imports" / "hdl" / "BD_wrapper.v"
        imp_wrap.parent.mkdir(parents=True)
        imp_wrap.write_text("module BD_wrapper; endmodule\n", encoding="utf-8")

        cfg_shadow = parse_xpr(str(xpr_shadow))
        assert len(cfg_shadow.duplicate_design_srcs) == 1
        assert cfg_shadow.duplicate_design_srcs[0]["kind"] == "wrapper_shadow_on_disk"
        assert cfg_shadow.duplicate_design_srcs[0]["is_bd_wrapper"] is True


class TestExportHardwareTool:
    @pytest.mark.asyncio
    async def test_export_hardware_registered_validates_and_hashes(self, tmp_path: Path):
        from vivado_mcp.server import mcp

        names = {t.name for t in await mcp.list_tools()}
        assert "export_hardware" in names

        # Validation failures
        bad_ext = json.loads(await export_hardware(str(tmp_path / "hw.bit")))
        assert bad_ext["status"] == "error" and ".xsa" in bad_ext["error"]

        rel = json.loads(await export_hardware("relative/hw.xsa"))
        assert rel["status"] == "error" and "绝对路径" in rel["error"]

        inj = json.loads(await export_hardware(str(tmp_path / "a;rm.xsa")))
        assert inj["status"] == "error"

        # Existing file with force=False blocked
        existing = tmp_path / "exists.xsa"
        existing.write_bytes(b"OLD")
        no_force = json.loads(await export_hardware(str(existing), force=False))
        assert no_force["status"] == "error" and "force=False" in no_force["error"]

        # Success into uninitialized Vitis/ root triggers WORKSPACE_DIR_NOT_EMPTY_RISK warning
        vitis_root = tmp_path / "Vitis"
        vitis_root.mkdir()
        out_xsa = vitis_root / "TOP.xsa"
        payload_bytes = b"PK\x03\x04FAKE-XSA-CONTENT"

        async def _fake_exec(tcl: str, timeout: float = 180.0):
            assert "write_hw_platform -fixed -include_bit -force" in tcl
            out_xsa.write_bytes(payload_bytes)
            return TclResult(
                output="INFO: [Vivado 12-4895] Creating Hardware Platform",
                return_code=0,
                is_error=False,
            )

        session = AsyncMock()
        session.execute = AsyncMock(side_effect=_fake_exec)

        with patch("vivado_mcp.tools.flow_tools._require_session", return_value=session):
            res = json.loads(await export_hardware(str(out_xsa)))

        assert res["status"] == "ok"
        assert res["size_bytes"] == len(payload_bytes)
        assert res["sha256"] == hashlib.sha256(payload_bytes).hexdigest()
        assert any("WORKSPACE_DIR_NOT_EMPTY_RISK" in w for w in res.get("warnings", []))

        # Once Vitis/_ide exists, no warning
        (vitis_root / "_ide").mkdir()
        with patch("vivado_mcp.tools.flow_tools._require_session", return_value=session):
            res2 = json.loads(await export_hardware(str(out_xsa)))
        assert res2["status"] == "ok"
        assert "warnings" not in res2
