# Otter Vivado IP-Agnostic Configuration Helpers (Tcl 8.5+ / Vivado 2018.3 - 2025+)
#
# Adapted in part from AMD ross-ai-assistant (skills/vivado-ip-configurator/lib/ipcfg.tcl)
# Copyright (C) 2026, Advanced Micro Devices, Inc. (SPDX-License-Identifier: MIT)
# Adapted for Vivado 2018.3-2024.2 standalone IP (.xci) and Block Design (.bd) workflows
# by Otter Vivado. See THIRD_PARTY_NOTICES.md for the full MIT license text.
#
# Usage in Vivado Tcl / Batch scripts:
#   source <path>/otter_ipcfg.tcl
#   otter_ipcfg::resolve_vlnv clk_wiz
#   otter_ipcfg::apply_verified clk_wiz_0 {CONFIG.PRIM_IN_FREQ 200.000 CONFIG.USE_RESET true}

namespace eval otter_ipcfg {}

proc otter_ipcfg::_norm {v} {
    set s [string trim $v]
    set low [string tolower $s]
    if {$low eq "true" || $low eq "yes" || $low eq "on"} { return "true" }
    if {$low eq "false" || $low eq "no" || $low eq "off"} { return "false" }
    if {[string is double -strict $s]} {
        return [format "%.9g" [expr {double($s)}]]
    }
    return $low
}

proc otter_ipcfg::_bool {v} {
    set lv [string tolower [string trim $v]]
    if {$lv eq "true" || $lv eq "1" || $lv eq "yes" || $lv eq "on"} { return 1 }
    if {$lv eq "false" || $lv eq "0" || $lv eq "no" || $lv eq "off"} { return 0 }
    return ""
}

proc otter_ipcfg::_find_obj {name {target "auto"}} {
    if {$target eq "bd" || $target eq "auto"} {
        if {[llength [get_bd_designs -quiet]] > 0} {
            set c [list]
            catch {set c [get_bd_cells -quiet $name]}
            if {[llength $c] == 1} { return [list "bd" [lindex $c 0]] }
        }
    }
    if {$target eq "ip" || $target eq "auto"} {
        set i [list]
        catch {set i [get_ips -quiet $name]}
        if {[llength $i] == 1} { return [list "ip" [lindex $i 0]] }
    }
    return [list "" ""]
}

# Resolve bare IP name / prefix / VLNV against catalog & current project PART.
# Returns: AVAILABLE:<vlnv> | UNKNOWN:<vlnv> | WRONG_PART:<vlnv>:<part> | ABSENT:<hint>
proc otter_ipcfg::resolve_vlnv {hint {part ""}} {
    if {$part eq ""} { catch {set part [get_property PART [current_project]]} }
    set h [string trim $hint]
    if {[llength [split $h :]] >= 4} {
        set defs [lsort -dictionary [get_ipdefs -quiet -all $h]]
    } elseif {[llength [split $h :]] == 3} {
        set defs [lsort -dictionary [get_ipdefs -quiet -all "${h}:*"]]
    } else {
        set defs [lsort -dictionary [get_ipdefs -quiet -all "*:${h}:*"]]
    }
    if {[llength $defs] == 0} { return "ABSENT:$h" }
    set chosen ""
    if {$part ne ""} {
        foreach d $defs {
            set sp ""
            catch {set sp [get_property -quiet SUPPORTED_PARTS $d]}
            if {[llength $sp] == 0 || [lsearch -exact $sp $part] >= 0} {
                set chosen $d
            }
        }
    }
    if {$chosen eq ""} { set chosen [lindex $defs end] }
    set sp ""
    catch {set sp [get_property -quiet SUPPORTED_PARTS $chosen]}
    if {[llength $sp] == 0 || $part eq ""} { return "UNKNOWN:$chosen" }
    if {[lsearch -exact $sp $part] >= 0} { return "AVAILABLE:$chosen" }
    return "WRONG_PART:$chosen:$part"
}

# Check sibling boolean enablers (e.g. USE_RESET / CLKOUT2_USED) that remained false
# after setting an attribute key.
proc otter_ipcfg::check_enablers {name cfg_dict {target "auto"}} {
    lassign [otter_ipcfg::_find_obj $name $target] kind obj
    if {$obj eq ""} { return {} }
    set have [dict create]
    foreach p [list_property $obj] {
        if {[string match -nocase "CONFIG.*" $p] && ![string match "*.VALUE_SRC" $p]} {
            dict set have [string toupper [string range $p 7 end]] $p
        }
    }
    set asked [dict create]
    foreach {k v} $cfg_dict { dict set asked [string toupper [string range $k 7 end]] $v }
    set warnings {}
    foreach {k v} $cfg_dict {
        set leaf [string toupper [string range $k 7 end]]
        set toks [list $leaf]
        if {[regexp {^(.+)_(TYPE|MODE|WIDTH|FREQ|FREQUENCY|RATE|POLARITY|VALUE|SEL|SOURCE|SIZE|DEPTH|NUM|COUNT|PHASE|DUTY_CYCLE)$} $leaf -> stem]} {
            lappend toks $stem
        }
        if {[regexp {^([A-Z]+[0-9]+)_} $leaf -> numbered]} {
            if {[lsearch -exact $toks $numbered] < 0} { lappend toks $numbered }
        }
        foreach t $toks {
            foreach cand [list "USE_$t" "ENABLE_$t" "EN_$t" "HAS_$t" "INCLUDE_$t" "IS_$t" \
                               "${t}_ENABLE" "${t}_EN" "${t}_USED" \
                               "C_USE_$t" "C_ENABLE_$t" "C_HAS_$t" "C_IS_$t" "C_INCLUDE_$t"] {
                if {$cand eq $leaf || ![dict exists $have $cand]} { continue }
                if {[dict exists $asked $cand] && [otter_ipcfg::_bool [dict get $asked $cand]] eq "1"} { continue }
                set ck [dict get $have $cand]
                set cur ""
                catch {set cur [get_property $ck $obj]}
                if {[otter_ipcfg::_bool $cur] eq "0"} {
                    lappend warnings "INERT:$k:enabler=$ck=$cur"
                }
            }
        }
    }
    return [lsort -unique $warnings]
}

# Atomic set_property -dict with mandatory post-apply readback & enabler check.
# Works identically on standalone IP (.xci) and BD cells (.bd).
proc otter_ipcfg::apply_verified {name cfg_dict {target "auto"}} {
    lassign [otter_ipcfg::_find_obj $name $target] kind obj
    if {$obj eq ""} { return "CONFIGURE_FAIL:NOT_FOUND:$name" }
    if {[llength $cfg_dict] == 0} { return "SUCCESS:no-params" }
    if {[catch {set_property -dict $cfg_dict $obj} err]} {
        set clean [string map {"\r" " " "\n" " "} [string trim $err]]
        return "CONFIGURE_FAIL:APPLY_ERROR:$clean"
    }
    set reverted {}
    foreach {k v} $cfg_dict {
        set cur ""
        catch {set cur [get_property $k $obj]}
        set bv [otter_ipcfg::_bool $v]
        set bc [otter_ipcfg::_bool $cur]
        set eq_bool [expr {$bv ne "" && $bc ne "" && $bv eq $bc}]
        if {!$eq_bool && [otter_ipcfg::_norm $cur] ne [otter_ipcfg::_norm $v]} {
            lappend reverted "${k}(want=$v,actual=$cur)"
        }
    }
    set inert [otter_ipcfg::check_enablers $name $cfg_dict $target]
    if {[llength $reverted] > 0 || [llength $inert] > 0} {
        return "PARTIAL:reverted={$reverted} inert={$inert}"
    }
    return "SUCCESS:verified:$kind:$name"
}
