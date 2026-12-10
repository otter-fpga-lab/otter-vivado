"""VIV-5/6/7 回归：profile 误传 watch 档位、normalize-xpr --xpr、discover_ip_params 离线 xci。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from vivado_mcp.toolchain_profiles import resolve_toolchain_profile


@pytest.mark.parametrize("tier", ["small", "medium", "Large", "auto"])
def test_watch_tier_as_profile_gives_short_error(tier: str):
    with pytest.raises(ValueError) as ei:
        resolve_toolchain_profile(tier)
    msg = str(ei.value)
    assert "不是 watch 档位" in msg
    assert "fmsh" not in msg
    assert len(msg) < 200


def test_unknown_profile_error_caps_names(tmp_path: Path):
    cfg = tmp_path / "profiles.toml"
    cfg.write_text(
        "".join(f'[profiles.p{i:02d}]\nvivado_path = "C:/x{i}/vivado.bat"\n' for i in range(12)),
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as ei:
        resolve_toolchain_profile("nope", config_path=cfg)
    msg = str(ei.value)
    assert "共" in msg and "p11" not in msg


def _run_norm(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "vivado_mcp", "normalize-xpr", *argv],
        capture_output=True, text=True, check=False,
    )


def test_normalize_xpr_accepts_xpr_option(tmp_path: Path):
    xpr = tmp_path / "P.xpr"
    xpr.write_text('<Project Path="E:/abs/P.xpr"/>\n', encoding="utf-8")
    assert _run_norm("--xpr", str(xpr), "--check-only").returncode == 1
    r = _run_norm("--xpr", str(xpr))
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["changed"] is True
    assert _run_norm(str(xpr), "--check").returncode == 0
    assert _run_norm().returncode == 2


_JSON_XCI = {
    "schema": "xilinx.com:schema:json_instance:1.0",
    "ip_inst": {
        "xci_name": "clk_wiz_0",
        "component_reference": "xilinx.com:ip:clk_wiz:6.0",
        "parameters": {
            "component_parameters": {
                "Component_Name": [{"value": "clk_wiz_0", "resolve_type": "user"}],
                "CLKOUT1_REQUESTED_OUT_FREQ": [{"value": "125.000", "resolve_type": "user"}],
                "PRIM_IN_FREQ": [{"value": "50.000"}],
            },
            "model_parameters": {"C_X": [{"value": "1"}]},
        },
    },
}

_XML_XCI = """<?xml version="1.0" encoding="UTF-8"?>
<spirit:design xmlns:spirit="http://www.spiritconsortium.org/XMLSchema/SPIRIT/1685-2009">
  <spirit:componentInstances><spirit:componentInstance>
    <spirit:instanceName>fifo_0</spirit:instanceName>
    <spirit:componentRef spirit:vendor="xilinx.com" spirit:library="ip"
      spirit:name="fifo_generator" spirit:version="13.2"/>
    <spirit:configurableElementValues>
      <spirit:configurableElementValue spirit:referenceId="PARAM_VALUE.Input_Depth"
        >1024</spirit:configurableElementValue>
      <spirit:configurableElementValue spirit:referenceId="MODELPARAM_VALUE.C_DIN_WIDTH"
        >18</spirit:configurableElementValue>
    </spirit:configurableElementValues>
  </spirit:componentInstance></spirit:componentInstances>
</spirit:design>
"""


async def _discover(**kw):
    from vivado_mcp.tools.ip_tools import discover_ip_params

    with patch("vivado_mcp.tools.ip_tools._require_session", return_value=None):
        return json.loads(await discover_ip_params(ctx=MagicMock(), **kw))


@pytest.mark.asyncio
async def test_discover_offline_json_xci(tmp_path: Path):
    xci = tmp_path / "clk_wiz_0.xci"
    xci.write_text(json.dumps(_JSON_XCI), encoding="utf-8")
    res = await _discover(instance_name="clk_wiz_0", xci_path=str(xci), filter_keyword="freq")
    assert res["status"] == "ok" and res["source"] == "offline_xci"
    assert res["vlnv"] == "xilinx.com:ip:clk_wiz:6.0"
    keys = {p["key"]: p["value"] for p in res["params"]}
    assert keys == {"CONFIG.CLKOUT1_REQUESTED_OUT_FREQ": "125.000", "CONFIG.PRIM_IN_FREQ": "50.000"}


@pytest.mark.asyncio
async def test_discover_offline_xml_xci_without_other_inputs(tmp_path: Path):
    xci = tmp_path / "fifo_0.xci"
    xci.write_text(_XML_XCI, encoding="utf-8")
    res = await _discover(xci_path=str(xci))
    assert res["source"] == "offline_xci" and res["instance"] == "fifo_0"
    assert res["params"] == [{"key": "CONFIG.Input_Depth", "value": "1024"}]


@pytest.mark.asyncio
async def test_discover_no_session_hint_and_bad_xci(tmp_path: Path):
    res = await _discover(vlnv="clk_wiz")
    assert res["error_type"] == "NO_SESSION" and "xci_path" in res["hint"]
    res = await _discover(xci_path=str(tmp_path / "missing.xci"))
    assert res["error_type"] == "XCI_PARSE_ERROR"
