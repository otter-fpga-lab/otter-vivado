"""诊断用 Tcl 脚本模板。

所有 Tcl 脚本要求：
- Tcl 8.5 兼容（Vivado 2019.1）
- 输出带 VMCP_ 前缀的结构化标记，便于 Python 解析
- 使用 string match 而非高级正则（性能 + 兼容性）
- Python 的 {run_name} / {impl_run} 占位符由 .format() 填充
  （注意：Tcl 花括号在 Python f-string 中需要双写 {{ }}）
"""

# --------------------------------------------------------------------------- #
#  轻量计数：统计 runme.log 中 error / critical_warning / warning 数量
#  用于 _launch_and_wait 后快速诊断（<2s）
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
#  通用:列出项目 constrs_1 下所有 XDC 文件路径
#  诊断工具多处共用,抽出避免重复
# --------------------------------------------------------------------------- #

LIST_PROJECT_XDC_FILES = (
    'foreach __f [get_files -of_objects [get_filesets constrs_1] '
    '-filter {FILE_TYPE == XDC}] { puts "VMCP_XDC_FILE:$__f" }'
)


COUNT_WARNINGS = """\
set __run_dir [get_property DIRECTORY [get_runs {run_name}]]
set __log "$__run_dir/runme.log"
if {{[file exists $__log]}} {{
    set __fp [open $__log r]
    set __err 0
    set __cw 0
    set __w 0
    while {{[gets $__fp __line] >= 0}} {{
        if {{[string match "CRITICAL WARNING:*" $__line]}} {{
            incr __cw
        }} elseif {{[string match "ERROR:*" $__line]}} {{
            incr __err
        }} elseif {{[string match "WARNING:*" $__line]}} {{
            incr __w
        }}
    }}
    close $__fp
    puts "VMCP_DIAG:errors=$__err,critical_warnings=$__cw,warnings=$__w"
}} else {{
    puts "VMCP_DIAG:errors=-1,critical_warnings=-1,warnings=-1"
}}
"""

# --------------------------------------------------------------------------- #
#  轮询 run 状态(D5 架构:Python 侧轮询代替 wait_on_run,避免冻住 GUI event loop)
#  占位符 {run_name}。输出单行 VMCP_POLL|<STATUS>|<PROGRESS>|<STATS.ELAPSED>
#  flow_tools._poll_run_until_done 是唯一消费方(单一来源,勿在 .py 内重写)
# --------------------------------------------------------------------------- #

POLL_RUN_STATUS = """\
set __r [get_runs {run_name}]
set __s [get_property STATUS $__r]
set __p [get_property PROGRESS $__r]
set __e ""
# 部分版本/run 尚无耗时属性；缺少辅助信息不应终止真实状态轮询。
catch {{set __e [get_property STATS.ELAPSED $__r]}}
puts "VMCP_POLL|$__s|$__p|$__e"
"""

# --------------------------------------------------------------------------- #
#  原子启动 run：同一条 Tcl 命令内检查运行态，再 reset + launch。
#  防止两个并发 MCP 工作流在 Python 多次 execute 之间交错，重置正在运行的同名 run。
#  STATUS 含 ERROR 时 reset_run -prev_step（保留已完成的 opt/place/physopt）；
#  失败则回退 reset_runs。Complete / Not started 仍全量 reset_runs。
#  输出：VMCP_RUN_LAUNCH|started/busy/missing|<STATUS>
# --------------------------------------------------------------------------- #

LAUNCH_RUN_IF_IDLE = """\
set __r [get_runs -quiet {run_name}]
if {{$__r eq ""}} {{
    puts "VMCP_RUN_LAUNCH|missing|"
}} else {{
    set __s [get_property STATUS $__r]
    if {{[string match -nocase "*Running*" $__s]
         || [string match -nocase "*Queued*" $__s]}} {{
        puts "VMCP_RUN_LAUNCH|busy|$__s"
    }} elseif {{[string match -nocase "*ERROR*" $__s]}} {{
        if {{[catch {{reset_run -prev_step $__r}}]}} {{
            reset_runs $__r
        }}
        launch_runs $__r -jobs {jobs}
        puts "VMCP_RUN_LAUNCH|started|[get_property STATUS $__r]"
    }} else {{
        reset_runs $__r
        launch_runs $__r -jobs {jobs}
        puts "VMCP_RUN_LAUNCH|started|[get_property STATUS $__r]"
    }}
}}
"""

# --------------------------------------------------------------------------- #
#  查询 sources_1 fileset 上的参数覆盖(generic / verilog_define)
#  用途(PRD B4):_launch_and_wait 启动综合/实现前读取,把 fileset 上设置的参数
#  明示进结果,防止"以为 set_property generic 生效了实际没设上"的隐性坑。
#  注意:fileset 上有值 ≠ 综合实际生效(quirks §3 类型不匹配可走错分支),
#  所以结果行附带核对 runme.log 'bound to:' 的提醒,措辞两边保持一致。
#  无 Python 占位符,直接用单花括号。
# --------------------------------------------------------------------------- #

QUERY_FILESET_OVERRIDES = """\
set __fs [get_filesets sources_1]
puts "VMCP_FS_OVERRIDE:generic=[get_property generic $__fs]"
puts "VMCP_FS_OVERRIDE:verilog_define=[get_property verilog_define $__fs]"
"""

# --------------------------------------------------------------------------- #
#  查询当前项目的 target_simulator(XSim / ModelSim / Questa / VCS / IES ...)
#  用途:_diagnose_sim_run 在日志拍空、走 XSim 专属 bat fallback 之前 guard ——
#  第三方仿真器的日志不在 */xsim/ 下,拍空是预期,误导性结论比没结论更糟。
#  无 Python 占位符,直接用单花括号。
# --------------------------------------------------------------------------- #

QUERY_TARGET_SIMULATOR = """\
if {[catch {get_property target_simulator [current_project]} __ts]} {
    puts "VMCP_TARGET_SIM:error=$__ts"
} else {
    puts "VMCP_TARGET_SIM:$__ts"
}
"""

# --------------------------------------------------------------------------- #
#  查询当前打开的 project(PRD A2:启动横幅项目提示)
#  无项目时 current_project 直接报错 → catch 住置空。输出单行 VMCP_CURPROJ:<name>
#  消费方:gui_session._query_current_project —— 走**一次性独立短连接**发送,
#  绝不在会话主连接上跑(主连接查询超时的残留响应会让后续 execute 永久错位)。
#  无 Python 占位符,直接用单花括号。
# --------------------------------------------------------------------------- #

QUERY_CURRENT_PROJECT = """\
if {[catch {current_project} __p]} { set __p "" }
puts "VMCP_CURPROJ:$__p"
"""

# --------------------------------------------------------------------------- #
#  提取 CRITICAL WARNING 详情：逐行扫描 runme.log，只输出 CW 行
#  格式：VMCP_CW:行号|原始文本
# --------------------------------------------------------------------------- #

EXTRACT_CRITICAL_WARNINGS = """\
set __run_dir [get_property DIRECTORY [get_runs {run_name}]]
set __log "$__run_dir/runme.log"
if {{[file exists $__log]}} {{
    set __fp [open $__log r]
    set __ln 0
    while {{[gets $__fp __line] >= 0}} {{
        incr __ln
        if {{[string match "CRITICAL WARNING:*" $__line]}} {{
            puts "VMCP_CW:$__ln|$__line"
        }}
    }}
    close $__fp
    puts "VMCP_CW_DONE"
}} else {{
    puts "VMCP_CW_ERROR:runme.log not found at $__log"
}}
"""

# --------------------------------------------------------------------------- #
#  提取 ERROR 详情：逐行扫描 runme.log，只输出 ERROR: 前缀行
#  格式：VMCP_RUNLOG_ERR:行号|原始文本
#  用途：补齐 get_critical_warnings 的严重级别盲区（ERROR > CW）
#
#  注意:前缀用 ``VMCP_RUNLOG_ERR:`` 而非 ``VMCP_ERR:``,避免和内部 sentinel
#  协议的 ``VMCP_ERR: $__out``(见 tcl_utils.py wrap_command)命名冲突 ——
#  SubprocessSession 会对 ``VMCP_ERR:`` 开头的行做前缀剥离,我们应用层输出
#  的 ERROR 详情会被吞掉。0.3.10 field test 发现。
# --------------------------------------------------------------------------- #

EXTRACT_ERRORS = """\
set __run_dir [get_property DIRECTORY [get_runs {run_name}]]
set __log "$__run_dir/runme.log"
if {{[file exists $__log]}} {{
    set __fp [open $__log r]
    set __ln 0
    while {{[gets $__fp __line] >= 0}} {{
        incr __ln
        if {{[string match "ERROR:*" $__line]}} {{
            puts "VMCP_RUNLOG_ERR:$__ln|$__line"
        }}
    }}
    close $__fp
    puts "VMCP_RUNLOG_ERR_DONE"
}} else {{
    puts "VMCP_RUNLOG_ERR_MISSING:runme.log not found at $__log"
}}
"""

# --------------------------------------------------------------------------- #
#  提取 XDC 中的 PACKAGE_PIN 约束
#  自动读取项目 constrs_1 中所有 XDC 文件，过滤 PACKAGE_PIN 行
#  格式：VMCP_XDC_PIN:文件路径|行号|引脚|端口
# --------------------------------------------------------------------------- #

EXTRACT_XDC_PACKAGE_PINS = """\
set __xdc_files [get_files -of_objects [get_filesets constrs_1] -filter {{FILE_TYPE == XDC}}]
foreach __xf $__xdc_files {{
    set __fp [open $__xf r]
    set __ln 0
    while {{[gets $__fp __line] >= 0}} {{
        incr __ln
        set __re {{set_property\\s+PACKAGE_PIN\\s+(\\S+)\\s+\\[get_ports\\s+(.+?)\\]}}
        if {{[regexp -nocase $__re $__line -> __pin __port]}} {{
            set __port [string trim $__port "{{ }}"]
            puts "VMCP_XDC_PIN:$__xf|$__ln|$__pin|$__port"
        }}
    }}
    close $__fp
}}
puts "VMCP_XDC_PIN_DONE"
"""

# --------------------------------------------------------------------------- #
#  Bitstream 前置检查：查询实现状态 + CRITICAL WARNING 计数 + 前 10 条样本
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
#  查询 IP 实例的所有 CONFIG.* 参数
#  格式：VMCP_IP_INFO:vlnv / VMCP_IP_PARAM:name|value / VMCP_IP_PARAM_DONE
# --------------------------------------------------------------------------- #

INSPECT_IP_PARAMS = """\
set __ip [get_ips -quiet {ip_name}]
if {{$__ip eq "" && [llength [get_bd_designs -quiet]] > 0}} {{
    catch {{set __ip [get_bd_cells -quiet {ip_name}]}}
}}
if {{$__ip eq ""}} {{
    puts "VMCP_IP_PARAM_ERROR:IP '{ip_name}' not found"
}} else {{
    set __props [list_property $__ip]
    if {{[lsearch -exact $__props VLNV] >= 0}} {{
        set __vlnv [get_property VLNV $__ip]
    }} elseif {{[lsearch -exact $__props IPDEF] >= 0}} {{
        set __vlnv [get_property IPDEF $__ip]
    }} else {{
        set __vlnv "<unknown>"
    }}
    puts "VMCP_IP_INFO:$__vlnv"
    foreach __p $__props {{
        if {{[string match "CONFIG.*" $__p]}} {{
            set __val [get_property $__p $__ip]
            puts "VMCP_IP_PARAM:$__p|$__val"
        }}
    }}
    puts "VMCP_IP_PARAM_DONE"
}}
"""

# --------------------------------------------------------------------------- #
#  查询当前设计的阶段来源(post-synth / post-place / post-route)
#  用途:get_timing_report 报告头部元信息,区分估算时序 vs 最终时序
#  格式:VMCP_STAGE:stage=<stage>|synth_status=<s>|impl_status=<i>
# --------------------------------------------------------------------------- #

# 注意: 下面两个脚本没有 Python 占位符,直接用单花括号 `{` `}`(不走 .format())。
# 其他脚本(如 EXTRACT_ERRORS)因为要通过 .format(run_name=...) 传参,所以必须用双花括号转义。
QUERY_DESIGN_STAGE = """\
set __synth_status ""
set __impl_status ""
set __stage "unknown"
# 查询 synth_1 / impl_1 状态(优先考虑 current_project 里的 active run)
if {[llength [get_runs -quiet synth_1]] > 0} {
    set __synth_status [get_property STATUS [get_runs synth_1]]
}
if {[llength [get_runs -quiet impl_1]] > 0} {
    set __impl_status [get_property STATUS [get_runs impl_1]]
}
# 判断 current_design 处于哪个阶段
# Vivado STATUS 典型值:
#   "Not started"
#   "synth_design Complete!"
#   "place_design Complete!" / "place_design ERROR"
#   "route_design Complete!" / "route_design ERROR"
#   "write_bitstream Complete!"
if {[string match "*route_design Complete*" $__impl_status] ||
     [string match "*write_bitstream*" $__impl_status]} {
    set __stage "post-route"
} elseif {[string match "*place_design Complete*" $__impl_status]} {
    set __stage "post-place"
} elseif {[string match "*synth_design Complete*" $__synth_status]} {
    set __stage "post-synth"
}
puts "VMCP_STAGE:stage=$__stage|synth_status=$__synth_status|impl_status=$__impl_status"
"""

# --------------------------------------------------------------------------- #
#  一次性查询项目综合信息
#  输出多行 VMCP_PROJ:key=value,Python 侧解析
# --------------------------------------------------------------------------- #

QUERY_PROJECT_INFO = """\
# 项目基本信息
if {[catch {current_project} __proj]} {
    puts "VMCP_PROJ:error=no_project_open"
} else {
    set __name [get_property NAME [current_project]]
    set __dir  [get_property DIRECTORY [current_project]]
    set __part [get_property PART [current_project]]
    puts "VMCP_PROJ:project_name=$__name"
    puts "VMCP_PROJ:project_dir=$__dir"
    puts "VMCP_PROJ:part=$__part"

    # 顶层
    set __top [get_property TOP [current_fileset]]
    puts "VMCP_PROJ:top=$__top"

    # 源文件列表(sources_1)
    set __srcs [get_files -quiet -of_objects [get_filesets sources_1]]
    puts "VMCP_PROJ:source_count=[llength $__srcs]"
    foreach __f $__srcs {
        set __ft [get_property FILE_TYPE $__f]
        puts "VMCP_PROJ_FILE:source|$__ft|$__f"
    }

    # XDC 约束文件
    set __xdcs [get_files -quiet -of_objects [get_filesets constrs_1] \
                -filter {FILE_TYPE == XDC}]
    puts "VMCP_PROJ:xdc_count=[llength $__xdcs]"
    foreach __f $__xdcs {
        puts "VMCP_PROJ_FILE:xdc|XDC|$__f"
    }

    # simulation fileset 文件(testbench)。注意:sim_1 的 get_files 会带出
    # 继承自 sources_1 的设计源,这里只算 sim_1 独有的文件(真 testbench)
    if {[llength [get_filesets -quiet sim_1]] > 0} {
        set __sim_only [list]
        foreach __f [get_files -quiet -of_objects [get_filesets sim_1]] {
            if {[lsearch -exact $__srcs $__f] == -1} {
                lappend __sim_only $__f
            }
        }
        puts "VMCP_PROJ:sim_count=[llength $__sim_only]"
        foreach __f $__sim_only {
            set __ft [get_property FILE_TYPE $__f]
            puts "VMCP_PROJ_FILE:sim|$__ft|$__f"
        }
    } else {
        puts "VMCP_PROJ:sim_count=0"
    }

    # IP 列表
    set __ips [get_ips -quiet]
    puts "VMCP_PROJ:ip_count=[llength $__ips]"
    foreach __ip $__ips {
        set __ip_props [list_property $__ip]
        if {[lsearch -exact $__ip_props VLNV] >= 0} {
            set __vlnv [get_property VLNV $__ip]
        } elseif {[lsearch -exact $__ip_props IPDEF] >= 0} {
            set __vlnv [get_property IPDEF $__ip]
        } else {
            set __vlnv "<unknown>"
        }
        puts "VMCP_PROJ_IP:$__ip|$__vlnv"
    }

    # Run 状态
    if {[llength [get_runs -quiet synth_1]] > 0} {
        puts "VMCP_PROJ:synth_status=[get_property STATUS [get_runs synth_1]]"
    } else {
        puts "VMCP_PROJ:synth_status=No run"
    }
    if {[llength [get_runs -quiet impl_1]] > 0} {
        puts "VMCP_PROJ:impl_status=[get_property STATUS [get_runs impl_1]]"
    } else {
        puts "VMCP_PROJ:impl_status=No run"
    }
    puts "VMCP_PROJ_DONE"
}
"""


# --------------------------------------------------------------------------- #
#  查询指定 run 的运行进度:状态 / PROGRESS / log 大小 / Phase 行 / 尾部 N 行
#  用于 get_run_progress 工具:长任务等待时看"走到哪一步"
#  格式:
#    VMCP_RUN:key=value            —— 元信息(status/progress/dir/log_*/total_lines)
#    VMCP_RUN_PHASE:lineno|text    —— Phase/Starting/Finished 关键阶段行
#    VMCP_RUN_TAIL:lineno|text     —— 日志尾部若干行
#    VMCP_RUN_DONE                 —— 结束标记
# --------------------------------------------------------------------------- #

QUERY_RUN_PROGRESS = """\
if {{[catch {{
set __run [get_runs -quiet {run_name}]
if {{$__run eq ""}} {{
    puts "VMCP_RUN_ERROR:run '{run_name}' not found"
}} else {{
    set __status [get_property STATUS $__run]
    set __progress [get_property PROGRESS $__run]
    set __dir [get_property DIRECTORY $__run]
    set __log "$__dir/runme.log"
    puts "VMCP_RUN:status=$__status"
    puts "VMCP_RUN:progress=$__progress"
    puts "VMCP_RUN:dir=$__dir"
    catch {{
        set __begin [file join $__dir ".vivado.begin.rst"]
        if {{$__dir ne "" && [file isfile $__begin] && [file type $__begin] ne "link"}} {{
            puts "VMCP_RUN:run_started=[file mtime $__begin]"
        }}
    }}
    puts "VMCP_RUN:version=[version -short]"
    # 工程元数据为可选信息；旧版本/自定义 fileset 不应令真实 run 状态失效。
    catch {{
        set __project [current_project]
        set __project_name [get_property NAME $__project]
        puts "VMCP_RUN:project=$__project_name"
        set __in_memory ""
        if {{[lsearch -exact [list_property $__project] IS_IN_MEMORY] >= 0}} {{
            set __in_memory [get_property IS_IN_MEMORY $__project]
        }}
        if {{$__in_memory eq "1" || [string equal -nocase $__in_memory true]}} {{
            puts "VMCP_RUN:project_mode=in_memory"
        }} else {{
            # create_project 的命名约定；以当前 DIRECTORY 为准，且必须存在。
            set __project_dir [get_property DIRECTORY $__project]
            set __project_file [file join $__project_dir "$__project_name.xpr"]
            if {{$__project_dir ne "" && [file isfile $__project_file]}} {{
                puts "VMCP_RUN:project_file=[file normalize $__project_file]"
            }}
        }}
    }}
    catch {{puts "VMCP_RUN:top=[get_property TOP [get_filesets sources_1]]"}}
    foreach __prop {{STATS.ELAPSED NEEDS_REFRESH}} __key {{elapsed needs_refresh}} {{
        if {{![catch {{get_property $__prop $__run}} __value]}} {{
            puts "VMCP_RUN:$__key=$__value"
        }}
    }}
    if {{[file exists $__log]}} {{
        set __size [file size $__log]
        set __mtime [file mtime $__log]
        puts "VMCP_RUN:log_exists=1"
        puts "VMCP_RUN:log_size=$__size"
        puts "VMCP_RUN:log_mtime=$__mtime"
        set __fp [open $__log r]
        # 定时查询仅读取末尾 64 KiB，避免大日志阻塞 Vivado 主通道。
        # 超出窗口时行号是窗口内相对值，不冒充整份日志的绝对行号。
        set __offset [expr {{max(0, $__size - 65536)}}]
        puts "VMCP_RUN:log_offset=$__offset"
        if {{$__offset > 0}} {{
            seek $__fp $__offset start
            gets $__fp __discard
        }}
        set __lines [list]
        while {{[gets $__fp __line] >= 0}} {{
            lappend __lines $__line
        }}
        close $__fp
        set __total [llength $__lines]
        puts "VMCP_RUN:total_lines=$__total"
        # 扫描 Phase / Starting / Finished / Running 关键阶段行
        set __ln 0
        foreach __line $__lines {{
            incr __ln
            if {{[regexp {{^Phase [0-9]+}} $__line]
              || [regexp {{^Starting }} $__line]
              || [regexp {{^Finished }} $__line]
              || [regexp {{^Running }} $__line]}} {{
                puts "VMCP_RUN_PHASE:$__ln|$__line"
            }}
        }}
        # tail 最后 {tail_n} 行
        set __start [expr {{$__total - {tail_n}}}]
        if {{$__start < 0}} {{ set __start 0 }}
        set __ln $__start
        foreach __line [lrange $__lines $__start end] {{
            incr __ln
            puts "VMCP_RUN_TAIL:$__ln|$__line"
        }}
    }} else {{
        puts "VMCP_RUN:log_exists=0"
    }}
    puts "VMCP_RUN_DONE"
}}
}} __query_error]}} {{
    if {{[info exists __fp]}} {{ catch {{close $__fp}} }}
    puts "VMCP_RUN_ERROR:$__query_error"
}}
"""


# --------------------------------------------------------------------------- #
#  查询违例路径详情 (setup top 10 + hold top 5)
#  用途: 在 report_timing_summary 显示时序 FAIL 时,追加给出哪些路径违例、可以怎么修
#
#  实现细节:
#  - 不再自己尝试判 WNS/WHS — 调用方(Python 侧 get_timing_report)发现 timing_met
#    为 False 时才跑本脚本,避免浪费 10-30s 在健康工程上
#  - 输出用 VMCP_PATH_START / VMCP_PATH_END 分隔每段 report_timing 结果,
#    Python 侧按块解析
#  - report_timing 的 -return_string 会输出一大段原始文本(和 Slack 块格式相同),
#    所以这里把类型标签在块外面打,正文透传
# --------------------------------------------------------------------------- #

REPORT_VIOLATING_PATHS = """\
# Setup top 10
puts "VMCP_PATH_START:type=setup"
if {[catch {report_timing -delay_type max -max_paths 10 -return_string} __setup_out]} {
    puts "VMCP_PATH_ERROR:setup|$__setup_out"
} else {
    puts $__setup_out
}
puts "VMCP_PATH_END:type=setup"

# Hold top 5
puts "VMCP_PATH_START:type=hold"
if {[catch {report_timing -delay_type min -max_paths 5 -return_string} __hold_out]} {
    puts "VMCP_PATH_ERROR:hold|$__hold_out"
} else {
    puts $__hold_out
}
puts "VMCP_PATH_END:type=hold"

puts "VMCP_PATH_DONE"
"""


# --------------------------------------------------------------------------- #
#  Tail runme.log 末尾 N 行 + run STATUS
#  用途:get_critical_warnings 在 errors=0 且 cw=0 但实际失败时,扫描非标错误
#  (如 TclStackFree / xvlog not in PATH 等不带 ERROR: 前缀的内部异常)
#  格式:
#    VMCP_TAIL:status=<STATUS>     —— run 的 Vivado STATUS
#    VMCP_TAIL:total=<N>           —— 日志总行数
#    VMCP_TAIL:log_missing=1       —— runme.log 不存在时
#    VMCP_TAIL:error=run_not_found —— run 不存在时
#    VMCP_TAIL_LINE:<原行号>|<文本> —— tail 出的每行
#    VMCP_TAIL_DONE                 —— 结束标记
# --------------------------------------------------------------------------- #

TAIL_RUNME_LOG = """\
set __run [get_runs -quiet {run_name}]
if {{$__run eq ""}} {{
    puts "VMCP_TAIL:error=run_not_found"
}} else {{
    set __status [get_property STATUS $__run]
    set __run_dir [get_property DIRECTORY $__run]
    set __log "$__run_dir/runme.log"
    puts "VMCP_TAIL:status=$__status"
    if {{[file exists $__log]}} {{
        set __fp [open $__log r]
        set __lines [list]
        while {{[gets $__fp __l] >= 0}} {{
            lappend __lines $__l
        }}
        close $__fp
        set __total [llength $__lines]
        puts "VMCP_TAIL:total=$__total"
        set __start [expr {{$__total - {tail_n}}}]
        if {{$__start < 0}} {{ set __start 0 }}
        set __ln $__start
        foreach __l [lrange $__lines $__start end] {{
            incr __ln
            puts "VMCP_TAIL_LINE:$__ln|$__l"
        }}
    }} else {{
        puts "VMCP_TAIL:log_missing=1"
    }}
}}
puts "VMCP_TAIL_DONE"
"""


# --------------------------------------------------------------------------- #
#  子进程静默退出取证：同会话轻量查询 general.maxThreads、版本与 runme.log mtime
#  仅在检测到静默退出时执行一次；占位符 {run_name} 可为空串。
# --------------------------------------------------------------------------- #

QUERY_SILENT_EXIT_FORENSICS = """\
if {{[catch {{get_param general.maxThreads}} __mt]}} {{
    puts "VMCP_FORENSICS:max_threads_err=$__mt"
}} else {{
    puts "VMCP_FORENSICS:max_threads=$__mt"
}}
if {{[catch {{version -short}} __ver]}} {{
    puts "VMCP_FORENSICS:version="
}} else {{
    puts "VMCP_FORENSICS:version=$__ver"
}}
set __target_run "{run_name}"
if {{$__target_run ne ""}} {{
    catch {{
        set __r [get_runs -quiet $__target_run]
        if {{$__r ne ""}} {{
            set __log "[get_property DIRECTORY $__r]/runme.log"
            if {{[file exists $__log]}} {{
                puts "VMCP_FORENSICS:log_mtime=[file mtime $__log]"
            }}
        }}
    }}
}}
puts "VMCP_FORENSICS_DONE"
"""


# --------------------------------------------------------------------------- #
#  Tail simulation fileset (sim_*) 下所有 xsim 子日志
#  Vivado launch_simulation 走 .bat/.sh 子进程调 xvlog/xelab/xsim,真错误在
#  <proj>.sim/<sim_fs>/<phase>/xsim/*.log,不进 runme.log。本脚本 glob 扫
#  <sim_fs_dir>/*/xsim/*.log 并 tail 末尾 N 行。
#  格式:
#    VMCP_SIM:sim_dir=<path>       —— fileset 目录
#    VMCP_SIM:log_count=<N>        —— 命中的 log 数
#    VMCP_SIM:error=fileset_not_found / dir_missing=1
#    VMCP_SIM_LOG_START:<log_path>
#    VMCP_SIM_LOG_LINE:<原行号>|<文本>
#    VMCP_SIM_LOG_END:<log_path>
#    VMCP_SIM_DONE
# --------------------------------------------------------------------------- #

TAIL_SIM_LOGS = """\
set __sim_fs [get_filesets -quiet {run_name}]
if {{$__sim_fs eq ""}} {{
    puts "VMCP_SIM:error=fileset_not_found"
}} else {{
    # Vivado 2019.1 sim fileset 的 DIRECTORY 属性是空的,只能按 layout 约定推:
    # <proj_dir>/<proj_name>.sim/<sim_fs>。这是 Vivado 默认 layout,不可改。
    set __proj [current_project]
    set __sim_dir "[get_property DIRECTORY $__proj]/[get_property NAME $__proj].sim/$__sim_fs"
    puts "VMCP_SIM:sim_dir=$__sim_dir"
    if {{[file isdirectory $__sim_dir]}} {{
        set __logs [glob -nocomplain "$__sim_dir/*/xsim/*.log"]
        puts "VMCP_SIM:log_count=[llength $__logs]"
        foreach __log $__logs {{
            puts "VMCP_SIM_LOG_START:$__log"
            if {{[file exists $__log]}} {{
                set __fp [open $__log r]
                set __lines [list]
                while {{[gets $__fp __l] >= 0}} {{
                    lappend __lines $__l
                }}
                close $__fp
                set __total [llength $__lines]
                set __start [expr {{$__total - {tail_n}}}]
                if {{$__start < 0}} {{ set __start 0 }}
                set __ln $__start
                foreach __l [lrange $__lines $__start end] {{
                    incr __ln
                    puts "VMCP_SIM_LOG_LINE:$__ln|$__l"
                }}
            }}
            puts "VMCP_SIM_LOG_END:$__log"
        }}
    }} else {{
        puts "VMCP_SIM:dir_missing=1"
    }}
}}
puts "VMCP_SIM_DONE"
"""


# --------------------------------------------------------------------------- #
#  -scripts_only fallback:launch_simulation 在生成 .bat **之后**、spawn 之前
#  炸时,xsim/*.log 一个都不生成,TAIL_SIM_LOGS 完全拍空。本脚本:
#    1. 如 .bat 集合还没生成,触发 launch_simulation -scripts_only
#    2. glob 出 compile/elaborate/simulate 三步的 .bat / .sh 路径
#  Python 那边拿到列表后,MCP 进程自己 spawn 这几个脚本,捕获 stderr,
#  把 Vivado wrapper 吞掉的真错误暴露出来。
#  格式:
#    VMCP_BAT:sim_dir=<path>
#    VMCP_BAT:scripts_only=already_present / ok / triggering
#    VMCP_BAT:scripts_only_failed=<err>     (catch 到 launch_simulation 异常)
#    VMCP_BAT:error=fileset_not_found / dir_missing=1
#    VMCP_BAT_FILE:<step>|<ext>|<path>      (step ∈ compile/elaborate/simulate)
#    VMCP_BAT_DONE
# --------------------------------------------------------------------------- #

LAUNCH_SCRIPTS_AND_GLOB = """\
set __sim_fs [get_filesets -quiet {run_name}]
if {{$__sim_fs eq ""}} {{
    puts "VMCP_BAT:error=fileset_not_found"
}} else {{
    # 同 TAIL_SIM_LOGS:DIRECTORY 属性在 sim fileset 上空,按 layout 约定推。
    set __proj [current_project]
    set __sim_dir "[get_property DIRECTORY $__proj]/[get_property NAME $__proj].sim/$__sim_fs"
    puts "VMCP_BAT:sim_dir=$__sim_dir"
    if {{[file isdirectory $__sim_dir]}} {{
        # Vivado layout 实际是 <sim_fs>/<phase>/xsim/<step>.{{bat,sh}}(三层),
        # 跟 TAIL_SIM_LOGS 的 *.log glob 一致。0.3.16 漏了 /xsim,导致 fallback
        # 永远 glob 空,触发 -scripts_only 但拿不到 .bat,被 0.3.17 实测打出。
        set __existing [glob -nocomplain \\
            "$__sim_dir/*/xsim/compile.bat" "$__sim_dir/*/xsim/compile.sh"]
        if {{[llength $__existing] == 0}} {{
            puts "VMCP_BAT:scripts_only=triggering"
            if {{[catch {{launch_simulation -scripts_only -simset $__sim_fs}} __err]}} {{
                puts "VMCP_BAT:scripts_only_failed=$__err"
            }} else {{
                puts "VMCP_BAT:scripts_only=ok"
            }}
        }} else {{
            puts "VMCP_BAT:scripts_only=already_present"
        }}
        foreach __pat {{compile elaborate simulate}} {{
            foreach __ext {{bat sh}} {{
                set __gp "$__sim_dir/*/xsim/$__pat.$__ext"
                foreach __f [glob -nocomplain $__gp] {{
                    puts "VMCP_BAT_FILE:$__pat|$__ext|$__f"
                }}
            }}
        }}
    }} else {{
        puts "VMCP_BAT:dir_missing=1"
    }}
}}
puts "VMCP_BAT_DONE"
"""


# --------------------------------------------------------------------------- #
#  在 **Vivado session 内** exec 单步 .bat。理由:
#    - Vivado 自己 spawn .bat 时不传完整路径,Win 11 24H2 默认开启
#      NoDefaultCurrentDirectoryInExePath 导致 'compile.bat' not recognized
#    - MCP 进程的 PATH 不含 vivado/bin,Python subprocess 跑 .bat 也会 xvlog
#      not recognized,假阳性误导诊断
#    - **Vivado session 内** PATH 含 vivado/bin,exec cmd /c <完整路径> 既绕开
#      cwd-in-PATH 安全策略,又能让 .bat 内 call xvlog/xelab 找到
#  edge case:Tcl exec 在子进程写过 stderr 时即使 rc=0 也会 catch 抛,要看
#  errorcode 是不是 CHILDSTATUS 才算真失败。
#  格式:
#    VMCP_BAT_RUN:rc=<int>
#    VMCP_BAT_RUN_OUT_START
#    VMCP_BAT_RUN_LINE:<文本>     (合并 stdout+stderr,逐行)
#    VMCP_BAT_RUN_OUT_END
# --------------------------------------------------------------------------- #

RUN_BAT_STEP = """\
set __bat "{bat_path}"
set __out ""
set __rc 0
# .bat 内部 xvlog/xelab 用 **相对路径** 引 .prj / .ini(Vivado 生成时假设
# cwd=xsim_dir)。Vivado launch_simulation 自己 spawn 时会先 cd 进去,我们
# 复刻它,否则 fallback 抓到的"真错"实际是 cwd 错误诱发的假错(0.3.17 实测)。
set __orig_pwd [pwd]
set __xsim_dir [file dirname $__bat]
cd $__xsim_dir
# Windows 跑 .bat 用 cmd /c;Linux 下 glob 到的是 .sh,cmd 不存在,
# 硬编码 cmd /c 会必然 POSIX ENOENT,被误判成"子进程失败"假结论
if {{$::tcl_platform(platform) eq "windows"}} {{
    set __runner [list cmd /c $__bat]
}} else {{
    set __runner [list sh $__bat]
}}
if {{[catch {{exec {{*}}$__runner}} __out __opt]}} {{
    set __ec [dict get $__opt -errorcode]
    if {{[llength $__ec] >= 3 && [lindex $__ec 0] eq "CHILDSTATUS"}} {{
        set __rc [lindex $__ec 2]
    }} elseif {{[lindex $__ec 0] eq "NONE"}} {{
        # rc=0 但子进程写过 stderr,Tcl exec 也抛 error,errorcode=NONE
        set __rc 0
    }} else {{
        # POSIX(exec 自身 spawn 失败)/ CHILDKILLED(被杀,如杀软拦截)等:
        # 子进程没有正常退出码。此前这里被并进 rc=0,fallback 会输出
        # "全部正常退出" 的假结论,把杀软拦截误判成 wrapper 问题。
        set __rc -4
        append __out "\\n(Tcl exec errorcode: $__ec)"
    }}
}}
cd $__orig_pwd
puts "VMCP_BAT_RUN:rc=$__rc"
puts "VMCP_BAT_RUN_OUT_START"
foreach __l [split $__out "\\n"] {{
    puts "VMCP_BAT_RUN_LINE:$__l"
}}
puts "VMCP_BAT_RUN_OUT_END"
"""


# --------------------------------------------------------------------------- #
#  波形(wave)工具 Tcl 片段(0.3.2x)
# --------------------------------------------------------------------------- #

# 解析当前 wcfg 的磁盘路径。
#   - 没有当前 wave_config           → VMCP_WCFG:none
#   - 有 wave_config 但 FILE_PATH 空 → VMCP_WCFG:unsaved(从未存盘,改 XML 无目标)
#   - 有磁盘路径                     → VMCP_WCFG:path=<绝对路径>
# 无 Python 占位符,直接用单花括号。
# ★磁盘路径属性是 FILE_PATH(实测 Vivado 2019.1,list_property 全集:CLASS
#   DISPLAY_LIMIT FILE_PATH HAS_SAMPLES HAS_TIME NAME NEEDS_SAVE)。**不是**
#   FILE_NAME —— 那个属性不存在,get_property FILE_NAME 会报 [Common 17-54]。
RESOLVE_WCFG_PATH = """\
set __wc [current_wave_config]
if {[llength $__wc] == 0} {
    puts "VMCP_WCFG:none"
} else {
    set __f [get_property FILE_PATH $__wc]
    if {$__f eq ""} {
        puts "VMCP_WCFG:unsaved"
    } else {
        puts "VMCP_WCFG:path=$__f"
    }
}
"""

# 重载 wcfg:close -force 后再 open。占位符 {wcfg_path}——**必须传
# to_tcl_path() 转义后的带引号值**(裸路径含空格会被 Tcl 分词、含 $/[ 会触发
# 替换;close 已成功时 open 失败会让用户 wave_config 处于被关闭状态)。
#   - close 漏 -force → [Wavedata 42-26](内存 wave_config 脏,拒绝丢弃)
#   - 同名 wcfg 已 open 时直接 open → [Wavedata 42-52](重复打开),故必须先 close
# close_wave_config 不接受 wcfg 名参数(关的是 current),所以无名直接 close。
# OK 行不内插路径(路径含 $/[ 在双引号里会再替换一次;Python 侧本来就知道路径)。
RELOAD_WCFG = """\
if {{[catch {{close_wave_config -force}} __e]}} {{
    puts "VMCP_RELOAD_ERR:close|$__e"
}} else {{
    if {{[catch {{open_wave_config {wcfg_path}}} __e2]}} {{
        puts "VMCP_RELOAD_ERR:open|$__e2"
    }} else {{
        puts "VMCP_RELOAD_OK:done"
    }}
}}
"""

# 把一批 wave 对象设为 Analog 显示。占位符:
#   {signals_block} —— Python 生成的 `lappend __sigs {<信号>}` 行(每信号一行)
#   {amin} {amax}   —— AnalogMin / AnalogMax(数字字面量)
#   {interp}        —— AnalogInterpolation 值(LINEAR / HOLD)
#   {height}        —— set_property HEIGHT(存盘后叫 CellHeight)
#
# ★信号→wave 对象解析(实测 Vivado 2019.1,两个静默坑):
#   1. get_waves <pattern> 只匹配 DISPLAY_NAME(如 y0[15:0])/glob,**不匹配全路径**
#      /tb/y0;直接传全路径 → 返回空。故先按 DESIGN_OBJECT(=全路径)/FULL_NAME/
#      DISPLAY_NAME 精确匹配 get_waves *,再退回 get_waves glob。
#   2. set_wave_prop 对空对象 **rc=0 静默接受**(不报错!),所以必须先判空再 set,
#      否则"信号没 add"会伪装成成功。
#   wave 属性无 get 接口(get_wave_prop 不存在、report_wave_props 不可捕获),无法
#   Tcl 读回校验 WaveformStyle;工具固定写已验证的 STYLE_ANALOG 值,渲染靠人眼确认。
# 输出:
#   VMCP_ANALOG:sig=<信号>|found=0          —— 解析不到 wave 对象(信号没 add 进波形)
#   VMCP_ANALOG:sig=<信号>|set_err=<msg>    —— set_wave_prop 抛错
#   VMCP_ANALOG:sig=<信号>|ok=<resolved>    —— 设置成功,resolved 为命中的全路径
#   VMCP_ANALOG_DONE
SET_ANALOG_PROPS = """\
set __sigs [list]
{signals_block}
foreach __s $__sigs {{
    set __w ""
    foreach __cand [get_waves -quiet *] {{
        if {{$__s eq [get_property DESIGN_OBJECT $__cand]
             || $__s eq [get_property FULL_NAME $__cand]
             || $__s eq [get_property DISPLAY_NAME $__cand]}} {{
            set __w $__cand
            break
        }}
    }}
    if {{$__w eq ""}} {{
        set __g [get_waves -quiet $__s]
        if {{[llength $__g] > 0}} {{ set __w [lindex $__g 0] }}
    }}
    if {{$__w eq ""}} {{
        puts "VMCP_ANALOG:sig=$__s|found=0"
        continue
    }}
    if {{[catch {{
        set_wave_prop WaveformStyle STYLE_ANALOG $__w
        set_wave_prop AnalogMin {amin} $__w
        set_wave_prop AnalogMax {amax} $__w
        set_wave_prop AnalogInterpolation {interp} $__w
        set_property HEIGHT {height} $__w
    }} __serr]}} {{
        puts "VMCP_ANALOG:sig=$__s|set_err=$__serr"
        continue
    }}
    puts "VMCP_ANALOG:sig=$__s|ok=[get_property DESIGN_OBJECT $__w]"
}}
puts "VMCP_ANALOG_DONE"
"""


CHECK_PRE_BITSTREAM = """\
set __impl [get_runs {impl_run}]
set __status [get_property STATUS $__impl]
set __dir [get_property DIRECTORY $__impl]
set __log "$__dir/runme.log"
set __cw 0
set __samples [list]
if {{[file exists $__log]}} {{
    set __fp [open $__log r]
    while {{[gets $__fp __line] >= 0}} {{
        if {{[string match "CRITICAL WARNING:*" $__line]}} {{
            incr __cw
            if {{$__cw <= 10}} {{
                lappend __samples $__line
            }}
        }}
    }}
    close $__fp
}}
puts "VMCP_PRE_BIT:status=$__status,critical_warnings=$__cw"
foreach __s $__samples {{
    puts "VMCP_PRE_BIT_CW:$__s"
}}
puts "VMCP_PRE_BIT_DONE"
"""


# --------------------------------------------------------------------------- #
#  板上调试首批模板：只操作已经连接、打开的目标，不隐式连接/烧录/复位。
#
#  公开接口与属性依据（2022.2，未代替真实器件验证）：
#  https://www.xilinx.com/support/documents/sw_manuals/xilinx2022_2/ug835-vivado-tcl-commands.pdf
#  get_hw_targets/devices/ilas/vios/probes、commit_hw_vio、refresh_hw_vio、
#  run_hw_ila、upload_hw_ila_data、wait_on_hw_ila。
#  https://www.xilinx.com/support/documents/sw_manuals/xilinx2022_2/ug912-vivado-properties.pdf
#  HW_TARGET.IS_OPENED、HW_ILA.STATUS.*、HW_PROBE.TYPE/PROBE_PORT_BIT_COUNT。
#  UG835 没有公开 stop_hw_ila/refresh_hw_ila；本实现不猜测这些命令。
#  以下正文不走 format；只有最外层 DEBUG_EXECUTE 的花括号需要双写。
# --------------------------------------------------------------------------- #

DEBUG_EXECUTE = """\
apply {{{{}} {{
    if {{[catch {{
{script}
    }} __error]}} {{
        binary scan [encoding convertto utf-8 $__error] H* __hex
        puts "VMCP_DEBUG_ERR:$__hex"
    }} else {{
        puts "VMCP_DEBUG_DONE:1"
    }}
}}}}
"""

DEBUG_COMMON = r"""
# lambda 只活在本次 apply 的局部作用域，不覆盖用户 proc 或全局变量。
set __get {{__object __property {__default ""}} {
    if {[lsearch -exact [list_property $__object] $__property] < 0} {
        return $__default
    }
    return [get_property $__property $__object]
}}
set __emit {{__kind __fields} {
    set __encoded [list]
    foreach __field $__fields {
        binary scan [encoding convertto utf-8 $__field] H* __hex
        lappend __encoded $__hex
    }
    puts "VMCP_DEBUG_RECORD:$__kind|[join $__encoded |]"
}}
set __select {{__objects __name} {
    set __matches [list]
    foreach __candidate $__objects {
        if {[get_property NAME $__candidate] eq $__name} {
            lappend __matches $__candidate
        }
    }
    if {[llength $__matches] != 1} {
        error "Expected exactly one object named '$__name'; found [llength $__matches]"
    }
    return [lindex $__matches 0]
}}
# 仅支持已验证属性的单窗口完整采集；空闲本身不代表有完整数据。
set __complete {{__core __get} {
    if {[apply $__get $__core STATUS.CORE_STATUS] ne "IDLE"} { return 0 }
    set __depth [apply $__get $__core CONTROL.DATA_DEPTH]
    set __samples [apply $__get $__core STATUS.SAMPLE_COUNT]
    set __captured_depth [apply $__get $__core STATUS.DATA_DEPTH]
    if {![string is integer -strict $__depth] || $__depth <= 0} { return 0 }
    if {![string is integer -strict $__samples] || $__samples != $__depth} { return 0 }
    if {![string is integer -strict $__captured_depth]
        || $__captured_depth != $__depth} { return 0 }
    return [expr {[apply $__get $__core CONTROL.WINDOW_COUNT] eq "1"
        && [apply $__get $__core STATUS.WINDOW_COUNT] eq "1"}]
}}
# 硬件读回会覆盖 OUTPUT_VALUE，先保存并最后恢复 GUI 暂存值。
set __read_vio {{__core __get} {
    set __saved [dict create]
    set __values [dict create]
    foreach __candidate [get_hw_probes -of_objects $__core] {
        if {[apply $__get $__candidate TYPE] eq "vio_output"} {
            dict set __saved $__candidate [get_property OUTPUT_VALUE $__candidate]
        }
    }
    set __rc [catch {
        refresh_hw_vio -update_output_values $__core
        foreach __candidate [get_hw_probes -of_objects $__core] {
            set __type [apply $__get $__candidate TYPE]
            if {$__type eq "vio_output"} {
                dict set __values $__candidate [get_property OUTPUT_VALUE $__candidate]
            } elseif {$__type eq "vio_input"} {
                dict set __values $__candidate [get_property INPUT_VALUE $__candidate]
            }
        }
    } __error]
    set __restore_error ""
    dict for {__candidate __value} $__saved {
        if {[catch {set_property OUTPUT_VALUE $__value $__candidate} __restore]} {
            append __restore_error " $__restore"
        }
    }
    if {$__restore_error ne ""} { error "VIO staged value restore failed:$__restore_error" }
    if {$__rc != 0} { error $__error }
    return [list $__values $__saved]
}}
"""

DEBUG_INVENTORY = r"""
foreach __target [get_hw_targets] {
    set __target_name [get_property NAME $__target]
    set __open [apply $__get $__target IS_OPENED 0]
    apply $__emit target [list $__target_name [expr {$__open ? 1 : 0}]]
    if {$__open} {
        foreach __device [get_hw_devices -of_objects $__target] {
            apply $__emit device [list $__target_name [get_property NAME $__device] \
                [apply $__get $__device PART]]
        }
    }
}
"""

DEBUG_SELECT_DEVICE = r"""
set __target [apply $__select [get_hw_targets] $__target_name]
if {![apply $__get $__target IS_OPENED 0]} { error "Selected hardware target is not open" }
set __device [apply $__select [get_hw_devices -of_objects $__target] $__device_name]
"""

DEBUG_INSPECT = r"""
apply $__emit selected [list $__target_name $__device_name [apply $__get $__device PART]]
foreach __core [get_hw_ilas -of_objects $__device] {
    set __core_name [get_property NAME $__core]
    apply $__emit ila [list $__core_name [apply $__get $__core UUID] \
        [apply $__get $__core STATUS.CORE_STATUS] [apply $__get $__core CONTROL.DATA_DEPTH] \
        [apply $__get $__core CONTROL.TRIGGER_POSITION] \
        [apply $__get $__core STATUS.SAMPLE_COUNT] [apply $__complete $__core $__get] \
        [apply $__get $__core CONTROL.WINDOW_COUNT] \
        [apply $__get $__core CONTROL.TRIGGER_MODE] \
        [apply $__get $__core CONTROL.TRIGGER_CONDITION]]
    foreach __probe [get_hw_probes -of_objects $__core] {
        apply $__emit ila_probe [list $__core_name [get_property NAME $__probe] \
            [apply $__get $__probe PROBE_PORT_BIT_COUNT] \
            [apply $__get $__probe TRIGGER_COMPARE_VALUE]]
    }
}
foreach __core [get_hw_vios -of_objects $__device] {
    set __core_name [get_property NAME $__core]
    apply $__emit vio [list $__core_name [apply $__get $__core UUID]]
    lassign [apply $__read_vio $__core $__get] __values __saved
    foreach __probe [get_hw_probes -of_objects $__core] {
        set __direction unknown
        set __type [apply $__get $__probe TYPE]
        if {$__type eq "vio_input"} { set __direction in }
        if {$__type eq "vio_output"} { set __direction out }
        set __value ""
        set __staged ""
        if {[dict exists $__values $__probe]} { set __value [dict get $__values $__probe] }
        if {[dict exists $__saved $__probe]} { set __staged [dict get $__saved $__probe] }
        apply $__emit vio_probe [list $__core_name [get_property NAME $__probe] \
            $__direction [apply $__get $__probe PROBE_PORT_BIT_COUNT] $__value $__staged]
    }
}
"""

DEBUG_SELECT_ILA = r"""
set __core [apply $__select [get_hw_ilas -of_objects $__device] $__core_name]
"""
DEBUG_SELECT_VIO = r"""
set __core [apply $__select [get_hw_vios -of_objects $__device] $__core_name]
"""
DEBUG_CHECK_UUID = r"""
if {$__expected_uuid ne "" && [apply $__get $__core UUID] ne $__expected_uuid} {
    error "Debug core UUID changed; inspect the device again"
}
"""
DEBUG_CHECK_IDLE = r"""
if {[apply $__get $__core STATUS.CORE_STATUS] ne "IDLE"} {
    error "ILA is running or its status is unknown; use the native Hardware Manager"
}
"""

DEBUG_WRITE_VIO = r"""
set __probe [apply $__select [get_hw_probes -of_objects $__core] $__probe_name]
if {[apply $__get $__probe TYPE] ne "vio_output"} { error "Selected VIO probe is not an output" }
set __width [apply $__get $__probe PROBE_PORT_BIT_COUNT]
if {![string is integer -strict $__width] || $__width <= 0 || $__width > 65536} {
    error "VIO probe width is unknown or unsupported"
}
set __number [expr "0x$__value_hex"]
if {$__number < 0 || $__number >= (1 << $__width)} { error "VIO value exceeds probe width" }
set __old_staged [get_property OUTPUT_VALUE $__probe]
set_property OUTPUT_VALUE $__value_hex $__probe
if {[catch {commit_hw_vio $__probe} __commit_error]} {
    set_property OUTPUT_VALUE $__old_staged $__probe
    error "VIO commit failed; hardware state may be unknown: $__commit_error"
}
if {[catch {lassign [apply $__read_vio $__core $__get] __values __saved} __read_error]} {
    error "VIO commit succeeded but hardware readback failed: $__read_error"
}
apply $__emit write [list $__core_name $__probe_name $__width $__value_hex \
    [dict get $__values $__probe] [get_property OUTPUT_VALUE $__probe] $__old_staged]
"""

DEBUG_CONFIGURE_ILA = r"""
set __probe [apply $__select [get_hw_probes -of_objects $__core] $__probe_name]
if {[apply $__get $__core CONTROL.TRIGGER_MODE] ne "BASIC_ONLY"} {
    error "First-stage configuration requires BASIC_ONLY trigger mode; configure it in Vivado"
}
if {[lsearch -exact [list_property $__probe] TRIGGER_COMPARE_VALUE] < 0} {
    error "Probe has no configurable trigger comparator"
}
if {$__trigger_position ne ""} {
    set __depth [apply $__get $__core CONTROL.DATA_DEPTH]
    if {![string is integer -strict $__depth] || $__depth <= 0
        || $__trigger_position < 0 || $__trigger_position >= $__depth} {
        error "Trigger position is outside the known ILA data depth"
    }
}
set __old_trigger [get_property TRIGGER_COMPARE_VALUE $__probe]
set __old_position [apply $__get $__core CONTROL.TRIGGER_POSITION]
if {[catch {
    set_property TRIGGER_COMPARE_VALUE $__trigger_value $__probe
    if {$__trigger_position ne ""} {
        set_property CONTROL.TRIGGER_POSITION $__trigger_position $__core
    }
} __configure_error]} {
    set_property TRIGGER_COMPARE_VALUE $__old_trigger $__probe
    if {$__trigger_position ne ""} {
        set_property CONTROL.TRIGGER_POSITION $__old_position $__core
    }
    error $__configure_error
}
apply $__emit configure [list $__core_name $__probe_name \
    [get_property TRIGGER_COMPARE_VALUE $__probe] \
    [apply $__get $__core CONTROL.TRIGGER_POSITION]]
"""

DEBUG_ARM_ILA = r"""
if {[apply $__get $__core CONTROL.WINDOW_COUNT] ne "1"} {
    error "First-stage ILA capture supports one window; configure multi-window captures in Vivado"
}
if {$__immediate} {
    run_hw_ila -trigger_now $__core
} else {
    run_hw_ila $__core
}
apply $__emit arm [list $__core_name [apply $__get $__core STATUS.CORE_STATUS]]
"""

DEBUG_UPLOAD_ILA_DATA = r"""
if {![apply $__complete $__core $__get]} {
    error "ILA capture is not confirmed complete (single window, IDLE, full sample count required)"
}
set __data [upload_hw_ila_data $__core]
if {[llength $__data] != 1} { error "Upload did not return exactly one ILA data object" }
"""

DEBUG_UPLOAD_ILA = DEBUG_UPLOAD_ILA_DATA + r"""
apply $__emit upload [list $__core_name [get_property NAME [lindex $__data 0]] \
    [apply $__get $__core STATUS.CORE_STATUS]]
"""

# 生成文件由 implementation/synthesis 加载；错误必须中止该 run，而非伪装成成功。
DESIGN_RESOLVE_NETS = r"""
set __resolved [list]
foreach __wanted $__names __pattern $__patterns {
    set __matches [list]
    foreach __net [get_nets -hierarchical -regexp $__pattern] {
        if {[get_property NAME $__net] eq $__wanted} { lappend __matches $__net }
    }
    if {[llength $__matches] != 1} {
        error "Otter debug requires exactly one net: $__wanted"
    }
    lappend __resolved [lindex $__matches 0]
}
"""

DESIGN_CREATE_ILA = r"""
foreach __existing [get_debug_cores -quiet] {
    if {[get_property NAME $__existing] eq $__name} {
        error "Otter debug core already exists: $__name"
    }
}
set __port_by_name {{__core __suffix} {
    set __matches [list]
    foreach __candidate [get_debug_ports -of_objects $__core] {
        if {[string equal -nocase [file tail [get_property NAME $__candidate]] $__suffix]} {
            lappend __matches $__candidate
        }
    }
    if {[llength $__matches] != 1} { error "Ambiguous or absent debug port: $__suffix" }
    return [lindex $__matches 0]
}}
set_property MARK_DEBUG true [lrange $__resolved 1 end]
set __core [create_debug_core $__name ila]
set_property C_DATA_DEPTH $__depth $__core
connect_debug_port [apply $__port_by_name $__core clk] [lindex $__resolved 0]
set __offset 1
set __index 0
foreach __width $__widths {
    if {$__index > 0} { create_debug_port $__core probe }
    set __port [apply $__port_by_name $__core probe$__index]
    set_property PORT_WIDTH $__width $__port
    for {set __bit 0} {$__bit < $__width} {incr __bit} {
        connect_debug_port -channel_start_index $__bit $__port [lindex $__resolved $__offset]
        incr __offset
    }
    incr __index
}
"""

# 不调用 current_design/open_run/read_xdc；只注册以后由所选 run 加载的 unmanaged Tcl。
DESIGN_PREPARE_CONSTRAINTS = r"""
apply {{} {
__DECLARATIONS__
set __fields [dict create file_created 0 registered 0]
set __affected [list]
set __mutating 0
set __code [catch {
    set __projects [current_project -quiet]
    if {[llength $__projects] != 1} { error "Exactly one current project is required" }
    set __project [lindex $__projects 0]
    foreach __key {name directory part} {
        set __value [get_property [string toupper $__key] $__project]
        if {$__value eq ""} { error "Project identity is incomplete: $__key" }
        dict set __fields $__key $__value
    }
    if {$__write} {
        if {[dict get $__fields name] ne $__expected_name
            || [file normalize [dict get $__fields directory]] ne \
                [file normalize $__expected_directory]
            || [dict get $__fields part] ne $__expected_part} {
            error "Current project changed since inspection"
        }
    }
    set __run [list]
    set __runs [get_runs -quiet]
    foreach __candidate $__runs {
        if {[get_property NAME $__candidate] eq $__run_name} { lappend __run $__candidate }
    }
    if {[llength $__run] != 1} { error "Run name is missing or ambiguous: $__run_name" }
    set __run [lindex $__run 0]
    set __run_type [expr {$__synthesis ? "IS_SYNTHESIS" : "IS_IMPLEMENTATION"}]
    if {![get_property $__run_type $__run]} { error "Run type does not match the debug plan" }
    set __constrset [get_property CONSTRSET $__run]
    set __filesets [list]
    foreach __candidate [get_filesets -quiet] {
        if {[get_property NAME $__candidate] eq $__constrset} { lappend __filesets $__candidate }
    }
    if {[llength $__filesets] != 1} { error "Run constraint set is missing or ambiguous" }
    set __fileset [lindex $__filesets 0]
    dict set __fields constrset $__constrset
    foreach __candidate $__runs {
        if {[get_property CONSTRSET $__candidate] eq $__constrset} {
            lappend __affected [get_property NAME $__candidate]
            if {[regexp -nocase {running|queued|launching} [get_property STATUS $__candidate]]} {
                error "A run sharing this constraint set is active"
            }
        }
    }
    set __parent [file join [dict get $__fields directory] otter_debug]
    if {![catch {file type $__parent} __parent_type] && $__parent_type ne "directory"} {
        error "Debug destination parent is not a plain directory"
    }
    set __path [file normalize [file join $__parent $__filename]]
    dict set __fields path $__path
    if {![catch {file type $__path} __path_type]} {
        error "Debug destination already exists"
    }
    foreach __file [get_files -quiet -of_objects $__fileset] {
        if {[file normalize [get_property NAME $__file]] eq $__path} {
            error "Debug file is already registered"
        }
    }
    if {$__write} {
        set __mutating 1
        file mkdir [file dirname $__path]
        set __stream [open $__path {WRONLY CREAT EXCL}]
        dict set __fields file_created 1
        set __write_code [catch {
            fconfigure $__stream -encoding utf-8 -translation lf
            puts -nonewline $__stream $__content
        } __write_error]
        close $__stream
        if {$__write_code} { error $__write_error }
        add_files -fileset $__constrset $__path
        set __files [list]
        foreach __file [get_files -quiet -of_objects $__fileset] {
            if {[file normalize [get_property NAME $__file]] eq $__path} { lappend __files $__file }
        }
        if {[llength $__files] != 1} { error "Unable to resolve newly registered constraint file" }
        set __file [lindex $__files 0]
        dict set __fields registered 1
        set_property USED_IN_SYNTHESIS $__synthesis $__file
        set_property USED_IN_IMPLEMENTATION [expr {!$__synthesis}] $__file
        set_property PROCESSING_ORDER LATE $__file
        if {[get_property USED_IN_SYNTHESIS $__file] != $__synthesis
            || [get_property USED_IN_IMPLEMENTATION $__file] != !$__synthesis
            || [get_property PROCESSING_ORDER $__file] ne "LATE"} {
            error "Constraint file property verification failed"
        }
        dict set __fields status constraints_added
    } else {
        dict set __fields status ready
    }
} __error]
if {$__code} {
    dict set __fields status [expr {$__mutating ? "partial" : "blocked"}]
    dict set __fields error $__error
}
dict for {__key __value} $__fields {
    binary scan [encoding convertto utf-8 $__value] H* __encoded
    puts "VMCP_DESIGN_FIELD:$__key|$__encoded"
}
foreach __value $__affected {
    binary scan [encoding convertto utf-8 $__value] H* __encoded
    puts "VMCP_DESIGN_FIELD:affected_run|$__encoded"
}
puts "VMCP_DESIGN_DONE:1"
}}
"""


# 不使用 format 的 IP 创建模板。
DEBUG_IP_EXECUTE = r"""
set __emit {{__kind __values} {
    set __fields [list]
    foreach __field $__values {
        binary scan [encoding convertto utf-8 $__field] H* __encoded
        lappend __fields $__encoded
    }
    puts "VMCP_DEBUG_IP_RECORD:$__kind|[join $__fields |]"
}}
set __stage preflight
set __attempted 0
set __created 0
set __generated 0
set __status ready
set __error ""
if {[catch {
    set __projects [current_project -quiet]
    if {[llength $__projects] != 1} {error "Exactly one current project is required"}
    set __project [lindex $__projects 0]
    set __directory [get_property DIRECTORY $__project]
    if {$__directory eq ""} {error "Current project has empty directory"}
    set __identity [dict create \
        name [get_property NAME $__project] \
        directory [file normalize $__directory] \
        part [get_property PART $__project]]
    dict for {__key __value} $__identity {
        if {$__value eq ""} {error "Current project has empty $__key"}
        if {[dict exists $__expected $__key] && [dict get $__expected $__key] ne $__value} {
            error "Current project changed: $__key does not match expected_project"
        }
    }
    apply $__emit project [list [dict get $__identity name] [dict get $__identity directory] \
        [dict get $__identity part]]
    foreach __candidate [get_ips -quiet] {
        if {[get_property NAME $__candidate] eq $__name} {
            error "An IP with this exact module name already exists; refusing reuse or overwrite"
        }
    }
    set __definitions [list]
    foreach __candidate [get_ipdefs -filter {UPGRADE_VERSIONS == ""}] {
        set __vlnv [get_property VLNV $__candidate]
        set __components [split $__vlnv :]
        if {[llength $__components] == 4 && [lindex $__components 0] eq "xilinx.com" && \
            [lindex $__components 1] eq "ip" && [lindex $__components 2] eq $__kind} {
            lappend __definitions $__vlnv
        }
    }
    if {[llength $__definitions] != 1} {
        error "Expected exactly one current xilinx.com:ip:$__kind definition"
    }
    set __vlnv [lindex $__definitions 0]
    apply $__emit ipdef [list $__vlnv]
    if {$__apply} {
        set __stage create_ip
        set __attempted 1
        set __created unknown
        create_ip -vlnv $__vlnv -module_name $__name
        set __matches [list]
        foreach __candidate [get_ips -quiet] {
            if {[get_property NAME $__candidate] eq $__name} {lappend __matches $__candidate}
        }
        if {[llength $__matches] != 1} {error "Created IP could not be resolved by exact name"}
        set __ip [lindex $__matches 0]
        set __created 1
        set __stage configuration_capabilities
        set __properties [list_property $__ip]
        dict for {__property __value} $__configuration {
            if {[lsearch -exact $__properties $__property] < 0} {
                error "Created IP does not expose required property $__property"
            }
            apply $__emit property [list $__property]
        }
        set __stage set_configuration
        set_property -dict $__configuration $__ip
        set __stage verify_configuration
        dict for {__property __value} $__configuration {
            set __observed [get_property $__property $__ip]
            apply $__emit readback [list $__property $__observed]
            if {![string is entier -strict $__observed] || $__observed != $__value} {
                error "Configuration readback mismatch for $__property"
            }
        }
        set __stage generate_target
        generate_target all $__ip
        set __generated 1
        set __stage complete
        set __status created
    }
} __error]} {
    set __status [expr {$__attempted ? "partial" : "blocked"}]
    binary scan [encoding convertto utf-8 $__error] H* __encoded_error
    puts "VMCP_DEBUG_IP_ERR:$__encoded_error"
} else {
    set __error ""
}
apply $__emit result [list $__status $__stage $__attempted $__created $__generated $__error]
puts "VMCP_DEBUG_IP_DONE:1"
"""

# 专用空会话导出：同一检查点、单次 execute，不切换用户已有工程/设计。
# 官方入口：UG835 open_checkpoint/write_bitstream/write_debug_probes/report_*。
DEBUG_BUNDLE_EXPORT = r"""
apply {{} {
__DECLARATIONS__
set __fields [dict create attempt_id $__attempt_id status blocked stage preflight]
set __attempted 0
set __code [catch {
    if {[llength [current_project -quiet]] || [llength [current_design -quiet]]} {
        error "Export requires an empty dedicated session; keep existing GUI project untouched"
    }
    if {![file isfile $__checkpoint]} { error "Checkpoint is not visible to this Vivado session" }
    foreach __path [list $__bit $__ltx $__timing $__utilization $__drc] {
        if {![catch {file type $__path} __type]} { error "Export target already exists: $__path" }
    }
    set __attempted 1
    dict set __fields stage open_checkpoint
    open_checkpoint $__checkpoint
    set __design [current_design -quiet]
    if {[llength $__design] != 1} { error "Expected one design opened from checkpoint" }
    set __part [get_property PART $__design]
    if {$__part ne $__expected_part} { error "Checkpoint part does not match expected_part" }
    dict set __fields part $__part
    dict set __fields design [get_property NAME $__design]
    dict set __fields vivado_version [version -short]
    foreach __command {write_bitstream write_debug_probes report_timing_summary \
            report_utilization report_drc} \
            __path [list $__bit $__ltx $__timing $__utilization $__drc] {
        dict set __fields stage $__command
        if {[current_design -quiet] ne $__design
            || [get_property PART [current_design]] ne $__expected_part} {
            error "Current design changed during export"
        }
        if {$__command in {write_bitstream write_debug_probes}} {
            $__command $__path
        } else {
            $__command -file $__path
        }
        if {![file isfile $__path] || [file size $__path] <= 0} {
            error "Export command did not produce a nonempty file: $__command"
        }
    }
    dict set __fields status exported
    dict set __fields stage complete
} __error]
if {$__code} {
    dict set __fields status [expr {$__attempted ? "partial" : "blocked"}]
    dict set __fields error $__error
}
dict for {__key __value} $__fields {
    binary scan [encoding convertto utf-8 $__value] H* __encoded
    puts "VMCP_BUNDLE_FIELD:$__key|$__encoded"
}
puts "VMCP_BUNDLE_DONE:1"
}}
"""

# 使用紧邻的 DEBUG_UPLOAD_ILA_DATA 返回对象，不选择可能属于旧采样的缓存对象。
DEBUG_EXPORT_ILA = r"""
if {[file exists $__capture_path]} { error "Capture destination already exists" }
write_hw_ila_data -vcd_file $__capture_path [lindex $__data 0]
if {![file isfile $__capture_path] || [file size $__capture_path] == 0} {
    error "ILA export produced no VCD data"
}
apply $__emit export [list $__core_name [get_property NAME [lindex $__data 0]] \
    [apply $__get $__core UUID] [apply $__get $__core STATUS.SAMPLE_COUNT] \
    [apply $__get $__core CONTROL.TRIGGER_POSITION] [version -short]]
"""
