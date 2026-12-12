#!/usr/bin/env python3
"""Phase 2 Pluggable Driver Manifest Schema & C++ Hook Generator for `unixnu-violin`.

Allows Wave 2 drivers (`driver-audio`, `driver-bt`, `driver-sensors`, `driver-vcodec`, or
any future clean-room driver) to plug cleanly into `build_unified_pack.py` without modifying
`source/*` or manually patching `XringDwc3Cdc*.cpp`.

Plugin Manifest Schema (`violin-driver-plugin-v1`):
{
  "schema": "violin-driver-plugin-v1",
  "name": "bt",
  "version": "1.0",
  "extra_archives": ["${UNIXNU_OUT_DIR:-./out}/remaining-drivers/bt/libXringBtUart.a"],
  "extra_objects": [],
  "replace_driver_objects": {
    "libXringStage8EDrivers.a": {
      "XringAudioEngine.o": "${UNIXNU_OUT_DIR:-./out}/remaining-drivers/audio/XringAudioEngine.o"
    }
  },
  "replace_archives": {},
  "required_symbols": ["_xring_bt_boot_init", "_xring_bt_format_diag"],
  "boot_init": {
    "fn": "xring_bt_boot_init",
    "signature": "int(void)",
    "run_before_qemu_return": true
  },
  "selftest": {
    "fn": "xring_bt_selftest",
    "ok_symbol": "xring_bt_selftest_ok",
    "expected_count": 8,
    "log_prefix": "[XRING_BT]"
  },
  "diag_commands": [
    {"cmd": "diag.bt", "fn": "xring_bt_format_diag"}
  ],
  "knobs": [
    {
      "name": "bt.enable",
      "symbol": "violin_knob_bt_enable",
      "min": 0,
      "max": 1,
      "default": 0,
      "apply_fn": "xring_bt_apply_runtime_knob"
    }
  ],
  "pac_classes": [
    {
      "class_name": "XringBtService",
      "object_path": "${UNIXNU_OUT_DIR:-./out}/remaining-drivers/bt/XringBtUart.o",
      "vtable_sym": "__ZTV14XringBtService",
      "base_cpo": "IOService.cpo",
      "base_vtable_sym": "__ZTV9IOService"
    }
  ],
  "qemu_quick_checks": {},
  "qemu_full_checks": {}
}
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sys

PLUGIN_SCHEMA_VERSION = "violin-driver-plugin-v1"
C_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
KNOB_NAME_RE = re.compile(r"^[a-z0-9_]+(?:\.[a-z0-9_]+)+$")
DIAG_CMD_RE = re.compile(r"^diag\.[a-z0-9_]+(?:\.[a-z0-9_]+)*$")
LOG_PREFIX_RE = re.compile(r"^\[[A-Z0-9_]+\]$")

# Reserved built-in Phase 1 knobs and diag commands that plugins must not collide with
RESERVED_KNOBS = frozenset({
    "touch.idle_ms", "touch.tail_ms", "spi9.batch_wait", "spi9.peek_idle",
    "bl.max_reg", "sched.policy", "hb.verbose", "pogo.enable",
    "audio.hw", "vtpv.enable", "wifi.verbose", "ab.fast_android",
})
RESERVED_DIAG_CMDS = frozenset({
    "diag.spi9", "diag.touch", "diag.top", "diag.planc", "diag.plane",
    "diag.pogo", "diag.audio", "diag.media", "diag.dwc3_cs",
    "diag.ab", "diag.ab_plan", "diag.hyplog", "diag.hyplog.tail", "diag.hyplog.read",
})


@dataclass(frozen=True)
class PluginBootInit:
    fn: str
    signature: str = "int(void)"  # "int(void)" or "void(void)"
    run_before_qemu_return: bool = True


@dataclass(frozen=True)
class PluginSelftest:
    fn: str
    ok_symbol: str
    expected_count: int
    log_prefix: str


@dataclass(frozen=True)
class PluginDiagCommand:
    cmd: str
    fn: str


@dataclass(frozen=True)
class PluginKnob:
    name: str
    symbol: str
    min_val: int
    max_val: int
    default_val: int
    apply_fn: str | None = None


@dataclass(frozen=True)
class PluginPacClass:
    class_name: str
    object_path: Path
    vtable_sym: str
    base_cpo: str
    base_vtable_sym: str


@dataclass(frozen=True)
class DriverPlugin:
    name: str
    version: str
    manifest_path: Path | None = None
    extra_archives: tuple[Path, ...] = ()
    extra_objects: tuple[Path, ...] = ()
    replace_driver_objects: dict[str, dict[str, Path]] = field(default_factory=dict)
    replace_archives: dict[str, Path] = field(default_factory=dict)
    required_symbols: tuple[str, ...] = ()
    boot_init: PluginBootInit | None = None
    selftest: PluginSelftest | None = None
    diag_commands: tuple[PluginDiagCommand, ...] = ()
    knobs: tuple[PluginKnob, ...] = ()
    pac_classes: tuple[PluginPacClass, ...] = ()
    qemu_quick_checks: dict[str, str] = field(default_factory=dict)
    qemu_full_checks: dict[str, str] = field(default_factory=dict)


def _check_ident(val: str, label: str) -> str:
    if not isinstance(val, str) or not C_IDENT_RE.match(val):
        raise ValueError(f"Invalid C identifier for {label}: {val!r}")
    return val


def load_driver_plugin(path: Path) -> DriverPlugin:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if raw.get("schema") != PLUGIN_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported plugin schema in {path}: got {raw.get('schema')!r}, expected {PLUGIN_SCHEMA_VERSION!r}"
        )
    name = str(raw.get("name", "")).strip()
    if not name or not re.match(r"^[a-z0-9][a-z0-9_-]*$", name):
        raise ValueError(f"Invalid plugin name in {path}: {name!r}")
    version = str(raw.get("version", "1.0")).strip()

    extra_archives = tuple(Path(p) for p in raw.get("extra_archives", []))
    extra_objects = tuple(Path(p) for p in raw.get("extra_objects", []))
    replace_driver_objects: dict[str, dict[str, Path]] = {}
    for arch_name, mapping in (raw.get("replace_driver_objects") or {}).items():
        if not isinstance(mapping, dict):
            raise ValueError(f"replace_driver_objects[{arch_name!r}] must be an object")
        replace_driver_objects[str(arch_name)] = {str(k): Path(v) for k, v in mapping.items()}
    replace_archives = {str(k): Path(v) for k, v in (raw.get("replace_archives") or {}).items()}
    required_symbols = tuple(str(s) for s in raw.get("required_symbols", []))

    boot_init = None
    if raw.get("boot_init"):
        bi = raw["boot_init"]
        sig = str(bi.get("signature", "int(void)"))
        if sig not in ("int(void)", "void(void)"):
            raise ValueError(f"Unsupported boot_init signature in {path}: {sig!r}")
        boot_init = PluginBootInit(
            fn=_check_ident(bi["fn"], "boot_init.fn"),
            signature=sig,
            run_before_qemu_return=bool(bi.get("run_before_qemu_return", True)),
        )

    selftest = None
    if raw.get("selftest"):
        st = raw["selftest"]
        exp_cnt = int(st["expected_count"])
        if exp_cnt <= 0 or exp_cnt > 1000:
            raise ValueError(f"Invalid selftest.expected_count in {path}: {exp_cnt}")
        prefix = str(st["log_prefix"])
        if not LOG_PREFIX_RE.match(prefix):
            raise ValueError(f"Invalid selftest.log_prefix in {path}: {prefix!r}")
        selftest = PluginSelftest(
            fn=_check_ident(st["fn"], "selftest.fn"),
            ok_symbol=_check_ident(st["ok_symbol"], "selftest.ok_symbol"),
            expected_count=exp_cnt,
            log_prefix=prefix,
        )

    diag_commands: list[PluginDiagCommand] = []
    for dc in raw.get("diag_commands", []):
        cmd = str(dc["cmd"]).strip()
        if not DIAG_CMD_RE.match(cmd):
            raise ValueError(f"Invalid diag command in {path}: {cmd!r}")
        if cmd in RESERVED_DIAG_CMDS:
            raise ValueError(f"Plugin {name!r} collides with built-in diag command {cmd!r}")
        diag_commands.append(PluginDiagCommand(cmd=cmd, fn=_check_ident(dc["fn"], "diag_commands[].fn")))

    knobs: list[PluginKnob] = []
    for kb in raw.get("knobs", []):
        kname = str(kb["name"]).strip()
        if not KNOB_NAME_RE.match(kname) or len(kname) >= 32:
            raise ValueError(f"Invalid knob name in {path}: {kname!r}")
        if kname in RESERVED_KNOBS:
            raise ValueError(f"Plugin {name!r} collides with built-in knob {kname!r}")
        min_v = int(kb["min"])
        max_v = int(kb["max"])
        def_v = int(kb["default"])
        if min_v < 0 or max_v < min_v or not (min_v <= def_v <= max_v):
            raise ValueError(f"Invalid knob range in {path} for {kname!r}: [{min_v}, {max_v}] default={def_v}")
        apply_fn = _check_ident(kb["apply_fn"], "knobs[].apply_fn") if kb.get("apply_fn") else None
        knobs.append(PluginKnob(
            name=kname,
            symbol=_check_ident(kb["symbol"], "knobs[].symbol"),
            min_val=min_v,
            max_val=max_v,
            default_val=def_v,
            apply_fn=apply_fn,
        ))

    pac_classes: list[PluginPacClass] = []
    for pc in raw.get("pac_classes", []):
        pac_classes.append(PluginPacClass(
            class_name=str(pc["class_name"]),
            object_path=Path(pc["object_path"]),
            vtable_sym=_check_ident(pc["vtable_sym"], "pac_classes[].vtable_sym"),
            base_cpo=str(pc["base_cpo"]),
            base_vtable_sym=_check_ident(pc["base_vtable_sym"], "pac_classes[].base_vtable_sym"),
        ))

    qemu_quick_checks = {str(k): str(v) for k, v in (raw.get("qemu_quick_checks") or {}).items()}
    qemu_full_checks = {str(k): str(v) for k, v in (raw.get("qemu_full_checks") or {}).items()}

    return DriverPlugin(
        name=name,
        version=version,
        manifest_path=path,
        extra_archives=extra_archives,
        extra_objects=extra_objects,
        replace_driver_objects=replace_driver_objects,
        replace_archives=replace_archives,
        required_symbols=required_symbols,
        boot_init=boot_init,
        selftest=selftest,
        diag_commands=tuple(diag_commands),
        knobs=tuple(knobs),
        pac_classes=tuple(pac_classes),
        qemu_quick_checks=qemu_quick_checks,
        qemu_full_checks=qemu_full_checks,
    )


def validate_plugins_no_collisions(plugins: list[DriverPlugin]) -> None:
    seen_names: set[str] = set()
    seen_knobs: set[str] = set()
    seen_diags: set[str] = set()
    seen_arch_repl: dict[str, set[str]] = {}
    for p in plugins:
        if p.name in seen_names:
            raise ValueError(f"Duplicate plugin name: {p.name!r}")
        seen_names.add(p.name)
        for kb in p.knobs:
            if kb.name in seen_knobs:
                raise ValueError(f"Duplicate plugin knob {kb.name!r} in plugin {p.name!r}")
            seen_knobs.add(kb.name)
        for dc in p.diag_commands:
            if dc.cmd in seen_diags:
                raise ValueError(f"Duplicate plugin diag command {dc.cmd!r} in plugin {p.name!r}")
            seen_diags.add(dc.cmd)
        for arch_name, members in p.replace_driver_objects.items():
            bucket = seen_arch_repl.setdefault(arch_name, set())
            for m in members:
                if m in bucket:
                    raise ValueError(f"Conflicting archive member replacement {arch_name}:{m} in plugin {p.name!r}")
                bucket.add(m)


def generate_plugin_dwc3_decls(plugins: list[DriverPlugin]) -> str:
    """Emit extern "C" declarations for all Phase 2 plugin hooks (empty string when plugins == [])."""
    if not plugins:
        return ""
    lines = ['extern "C" {']
    seen_apply_fns: set[str] = set()
    for p in plugins:
        lines.append(f"/* Phase 2 Driver Plugin: {p.name} (v{p.version}) */")
        if p.boot_init:
            ret = "int" if p.boot_init.signature == "int(void)" else "void"
            lines.append(f"extern {ret} {p.boot_init.fn}(void);")
        if p.selftest:
            lines.append(f"extern int {p.selftest.fn}(uint32_t *passed_out);")
            lines.append(f"extern volatile uint32_t {p.selftest.ok_symbol};")
        for dc in p.diag_commands:
            lines.append(f"extern size_t {dc.fn}(char *out, size_t cap);")
        for kb in p.knobs:
            lines.append(f"extern volatile uint32_t {kb.symbol};")
            if kb.apply_fn and kb.apply_fn not in seen_apply_fns:
                lines.append(f"extern int {kb.apply_fn}(void);")
                seen_apply_fns.add(kb.apply_fn)
    lines.append("}")
    return "\n".join(lines) + "\n"


def generate_plugin_boot_calls(plugins: list[DriverPlugin]) -> str:
    """Emit boot-time selftest + init calls inside xring_dwc3_boot_init() before QEMU early-return."""
    if not plugins:
        return ""
    lines: list[str] = []
    for p in plugins:
        if p.selftest:
            st = p.selftest
            var_p = f"plg_{p.name.replace('-', '_')}_pass"
            var_r = f"plg_{p.name.replace('-', '_')}_rc"
            lines.extend([
                f"        uint32_t {var_p} = 0u;",
                f"        int {var_r} = {st.fn}(&{var_p});",
                f"        __atomic_store_n(&{st.ok_symbol}, ({var_r} == 0 && {var_p} == {st.expected_count}u) ? 1u : 0u, __ATOMIC_RELEASE);",
                f'        kprintf("{st.log_prefix} selftest=%s(%u/{st.expected_count},rc=%d)\\n",',
                f'                ({var_r} == 0 && {var_p} == {st.expected_count}u) ? "PASS" : "FAIL", {var_p}, {var_r});',
            ])
        if p.boot_init:
            call_stmt = f"(void){p.boot_init.fn}();" if p.boot_init.signature == "int(void)" else f"{p.boot_init.fn}();"
            if p.boot_init.run_before_qemu_return:
                lines.append(f"        {call_stmt}")
            else:
                lines.extend([
                    "        {",
                    "            uint32_t plgIsQemu = 0u;",
                    '            (void)PE_parse_boot_argn("violin_qemu", &plgIsQemu, sizeof(plgIsQemu));',
                    "            if (plgIsQemu == 0u) {",
                    f"                {call_stmt}",
                    "            }",
                    "        }",
                ])
    return "\n".join(lines) + ("\n" if lines else "")


def generate_plugin_diag_dispatch(plugins: list[DriverPlugin]) -> str:
    """Emit COM4 diag.<plugin> command branches inside handleHakiosAdoptDiagCommand()."""
    if not plugins:
        return ""
    lines: list[str] = []
    for p in plugins:
        for dc in p.diag_commands:
            lines.extend([
                f'    if (matchExactDiagCmd(line, "{dc.cmd}")) {{',
                "        char diagBuf[512];",
                "        diagBuf[0] = '\\0';",
                f"        (void){dc.fn}(diagBuf, sizeof(diagBuf));",
                "        stripTrailingCrlf(diagBuf);",
                "        char out[544];",
                '        snprintf(out, sizeof(out), "%s\\r\\n", diagBuf);',
                "        queueReply(u, out);",
                "        return true;",
                "    }",
            ])
    return "\n".join(lines) + ("\n" if lines else "")


def all_plugin_knobs(plugins: list[DriverPlugin]) -> list[PluginKnob]:
    out: list[PluginKnob] = []
    for p in plugins:
        out.extend(p.knobs)
    return out


def generate_plugin_help_tokens(plugins: list[DriverPlugin]) -> str:
    cmds: list[str] = []
    for p in plugins:
        for dc in p.diag_commands:
            cmds.append(dc.cmd)
    if not cmds:
        return ""
    return " | " + " | ".join(cmds)


def _selftest() -> int:
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        p1_path = Path(td) / "bt.plugin.json"
        p1_path.write_text(json.dumps({
            "schema": PLUGIN_SCHEMA_VERSION,
            "name": "bt",
            "version": "1.0",
            "extra_archives": ["${UNIXNU_OUT_DIR:-./out}/remaining-drivers/bt/libXringBtUart.a"],
            "boot_init": {"fn": "xring_bt_boot_init", "signature": "int(void)", "run_before_qemu_return": True},
            "selftest": {
                "fn": "xring_bt_selftest",
                "ok_symbol": "xring_bt_selftest_ok",
                "expected_count": 8,
                "log_prefix": "[XRING_BT]",
            },
            "diag_commands": [{"cmd": "diag.bt", "fn": "xring_bt_format_diag"}],
            "knobs": [{
                "name": "bt.enable",
                "symbol": "violin_knob_bt_enable",
                "min": 0,
                "max": 1,
                "default": 0,
                "apply_fn": "xring_bt_apply_runtime_knob",
            }],
        }), encoding="utf-8")
        plg = load_driver_plugin(p1_path)
        validate_plugins_no_collisions([plg])
        decls = generate_plugin_dwc3_decls([plg])
        boots = generate_plugin_boot_calls([plg])
        diags = generate_plugin_diag_dispatch([plg])
        assert "extern int xring_bt_boot_init(void);" in decls
        assert "[XRING_BT] selftest=%s(%u/8,rc=%d)" in boots
        assert 'matchExactDiagCmd(line, "diag.bt")' in diags
        assert generate_plugin_dwc3_decls([]) == ""
        assert generate_plugin_boot_calls([]) == ""
        assert generate_plugin_diag_dispatch([]) == ""
        assert generate_plugin_help_tokens([plg]) == " | diag.bt"

        # Collision detection check
        p_bad = Path(td) / "bad.plugin.json"
        p_bad.write_text(json.dumps({
            "schema": PLUGIN_SCHEMA_VERSION,
            "name": "bad",
            "knobs": [{"name": "audio.hw", "symbol": "x", "min": 0, "max": 1, "default": 0}],
        }), encoding="utf-8")
        try:
            load_driver_plugin(p_bad)
            raise AssertionError("Expected collision error for reserved knob audio.hw")
        except ValueError:
            pass

    print("PASS: plugin_schema.py selftest (6/6 checks)")
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    print("plugin_schema.py: use --selftest to verify schema & codegen.")
