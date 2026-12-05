"""Shell command tools and shared command environment construction."""
import re
import shlex

import file_tools
import local_connection
from remote_ws import config, transport, write_guard
from remote_ws.validation import ToolError

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
DEFAULTS = dict(config.DEFAULT_ROOTS)


def conf():
    c = dict(DEFAULTS)
    c.update({k: v for k, v in local_connection.read_config().items() if v})
    for k in ("CODE_ROOT", "DATA_ROOT", "CONDA_ROOT"):
        c[k] = c[k].rstrip("/") or "/"
    return c


def resolve_server(name):
    try:
        name = local_connection.resolve_server(name)
    except local_connection.LoginError as error:
        raise ToolError(str(error)) from error
    return name, transport.HOST_PREFIX + name


def qpath(path):
    if path == "~":
        return "~"
    if path.startswith("~/"):
        return "~/" + shlex.quote(path[2:])
    return shlex.quote(path)


def remote_dir(cwd, context=None):
    c = conf() if context is None else context
    if not cwd:
        return c["CODE_ROOT"]
    cwd = cwd.rstrip("/") or "/"
    if cwd.startswith(("/", "~")):
        return cwd
    return c["CODE_ROOT"] + "/" + cwd


def default_server():
    default = (local_connection.read_config().get("DEFAULT_SERVER") or "").strip()
    return default[len(transport.HOST_PREFIX):] if default.startswith(transport.HOST_PREFIX) else default


def find_write_violations(command, cwd, conda_env, context=None):
    c = conf() if context is None else context
    return write_guard.find_write_violations(command, cwd, conda_env, c)


def confirm_text(viol):
    return write_guard.confirm_text(viol)


def env_prelude(conda_env, gpus, server=None, context=None):
    c = conf() if context is None else context
    lines = []
    if conda_env:
        if not NAME_RE.match(conda_env):
            raise ToolError(f"非法 conda 环境名: {conda_env}")
        init = c.get("CONDA_INIT") if context is not None else c.get("CONDA_INIT_" + (server or "").upper())
        if init:
            lines.append(f"source {qpath(init)} || "
                         f"{{ echo 'remote-ws: conda 初始化失败: {init}' >&2; exit 98; }}")
            lines.append(f"source activate {shlex.quote(conda_env)} || "
                         f"{{ echo 'remote-ws: conda 环境 {conda_env} 激活失败' >&2; exit 98; }}")
        else:
            lines.append(f"source {qpath(c['CONDA_ROOT'])}/bin/activate {shlex.quote(conda_env)} || "
                         f"{{ echo 'remote-ws: conda 环境 {conda_env} 激活失败' >&2; exit 98; }}")
    if gpus is not None and str(gpus).strip() != "":
        g = str(gpus).strip()
        if not re.match(r"^\d+(,\d+)*$", g):
            raise ToolError(f"gpus 应为逗号分隔的编号，例如 \"0\" 或 \"0,1\"，收到: {g}")
        lines.append(f"export CUDA_VISIBLE_DEVICES={g}")
    return lines


def validate_arguments(args, properties, required=()):
    if not isinstance(args, dict):
        raise ToolError("arguments 必须是对象")
    invalid = set(args) - set(properties)
    if invalid:
        raise ToolError(f"不允许参数: {', '.join(sorted(invalid))}")
    for key in required:
        if key not in args:
            raise ToolError(f"{key} 必填")
    for key, value in args.items():
        expected = properties[key]
        if type(value) is not expected:
            label = {str: '字符串', int: '整数', bool: '布尔值'}[expected]
            raise ToolError(f"{key} 必须是{label}")


def t_exec(args, *, run=None):
    validate_arguments(args, dict(command=str, server=str, cwd=str, conda_env=str,
                                  gpus=str, timeout_sec=int, max_output_chars=int,
                                  confirmed=bool), ('command',))
    run = transport.ssh_run if run is None else run
    cap = file_tools.integer(args, 'max_output_chars', 2000, 256, transport.MAX_OUTPUT)
    command = (args.get("command") or "").strip()
    if not command:
        raise ToolError("command 不能为空")
    context = config.resolve_context(args.get("server"))
    name = context['SERVER']
    rdir = remote_dir(args.get("cwd"), context)
    timeout = int(args.get("timeout_sec") or 120)
    timeout = max(1, min(timeout, 1800))
    viol = find_write_violations(command, rdir, args.get("conda_env"), context)
    if viol and args.get("confirmed") is not True:
        raise ToolError(confirm_text(viol))
    script = "\n".join(
        [f"cd {qpath(rdir)} || {{ echo 'remote-ws: 目录不存在: {rdir}' >&2; exit 97; }}"]
        + env_prelude(args.get("conda_env"), args.get("gpus"), name, context)
        + [command])
    rc, out, err, el = run(name, script, timeout, max_output_chars=cap)
    extra = "" if context.get("SERVER_SOURCE") == "DEFAULT_SERVER" else (
        f"   服务器: {name}" if name != default_server() else ""
    )
    text = transport.fmt_result(rc, out, err, el, extra)
    if viol:
        text = f"⚠️ 用户已确认越界写操作: {'；'.join(viol)}\n" + text
    return text, rc != 0


GPU_SCRIPT = r"""
nvidia-smi --query-gpu=index,uuid,name,memory.used,memory.total,utilization.gpu --format=csv,noheader,nounits || exit 1
echo '@@APPS'
nvidia-smi --query-compute-apps=gpu_uuid,pid,used_memory --format=csv,noheader,nounits 2>/dev/null | while IFS=', ' read -r u p m; do
  [ -n "$p" ] || continue
  info=$(ps -o user=,etime= -p "$p" 2>/dev/null | awk '{print $1" "$2}')
  printf '%s\t%s\t%s\t%s\n' "$u" "$p" "$m" "${info:-? ?}"
done
"""


def t_gpus(args, *, run=None):
    run = transport.ssh_run if run is None else run
    name, _ = resolve_server(args.get("server"))
    rc, out, err, el = run(name, GPU_SCRIPT, 60, max_output_chars=6000)
    if rc != 0:
        return transport.fmt_result(rc, out, err, el), True
    gpu_part, _, app_part = out.partition("@@APPS")
    apps = {}
    for line in app_part.strip().splitlines():
        f = line.split("\t")
        if len(f) == 4:
            apps.setdefault(f[0].strip(), []).append(f[3].split()[0])
    rows, free = [], []
    for line in gpu_part.strip().splitlines():
        f = [x.strip() for x in line.split(",")]
        if len(f) < 6:
            continue
        idx, uuid, gname, used, total, util = f[:6]
        owners = sorted(set(apps.get(uuid, [])))
        is_free = not owners and int(float(used)) < 1000
        if is_free:
            free.append(idx)
        rows.append((idx, gname, used, total, util, is_free, owners))
    lines = [f"{name} GPU 状态:"]
    for gname in dict.fromkeys(r[1] for r in rows):
        group = [r for r in rows if r[1] == gname]
        lines.append(f"  {len(group)}×{gname}")
        for idx, _, used, total, util, is_free, owners in group:
            state = "空闲" if is_free else "占用: " + (", ".join(owners) or "未知进程")
            lines.append(f"    GPU {idx}  显存 {used}/{total} MiB  利用率 {util}%  {state}")
    lines.append(f"空闲 GPU: {','.join(free) if free else '无'}（用法: gpus=\"{','.join(free[:1]) or '0'}\"）")
    return "\n".join(lines)


def t_resource_query(args, *, run=None):
    if not isinstance(args, dict):
        raise ToolError("arguments 必须是对象")
    resource = args.get('resource')
    branches = {
        'gpus': ({'server'}, t_gpus),
        'conda': ({'server', 'name', 'details'}, t_conda_envs),
    }
    if not isinstance(resource, str) or resource not in branches:
        raise ToolError("resource 必须是 gpus 或 conda")
    allowed, handler = branches[resource]
    invalid = set(args) - allowed - {'resource'}
    if invalid:
        raise ToolError(f"resource={resource} 不允许参数: {', '.join(sorted(invalid))}")
    payload = {key: value for key, value in args.items() if key != 'resource'}
    types = dict(server=str, name=str, details=bool)
    validate_arguments(payload, {key: types[key] for key in allowed})
    return handler(payload, run=run)


_CONDA_FAST_PROBE = (
    "import importlib.metadata as m,sys;"
    "v='%d.%d.%d'%sys.version_info[:3];"
    "t=next((d.version+' (未测 CUDA; 传 name 实测)' for d in m.distributions() "
    "if (d.metadata['Name'] or '').lower()=='torch'),'无 torch');"
    "print(f'python {v}, torch: {t}')"
)

_CONDA_FULL_PROBE = (
    "import importlib.util as u,sys;"
    "v='%d.%d.%d'%sys.version_info[:3];"
    "mod=__import__('torch') if u.find_spec('torch') else None;"
    "t=f'{mod.__version__} cuda={mod.cuda.is_available()}' if mod else '无 torch';"
    "print(f'python {v}, torch: {t}')"
)


def t_conda_envs(args, *, run=None):
    run = transport.ssh_run if run is None else run
    requested = args.get("name")
    if "name" in args and (not isinstance(requested, str) or not NAME_RE.fullmatch(requested)):
        raise ToolError("name 必须是有效的 Conda 环境名（字母数字_.-，最多 64 字符）")
    details = args.get("details", False)
    if type(details) is not bool:
        raise ToolError("details 必须是布尔值")
    c = config.resolve_context(args.get("server"))
    name = c['SERVER']
    init = c.get("CONDA_INIT")
    fast_probe = shlex.quote(_CONDA_FAST_PROBE)
    full_probe = shlex.quote(_CONDA_FULL_PROBE)
    if requested is not None or not details:
        setup = f"source {qpath(init)} || exit 1\n" if init else ""
        listing = "conda env list" if init else f"{qpath(c['CONDA_ROOT'])}/bin/conda env list"
        if requested is None:
            script = setup + listing + " || exit 1\n"
        else:
            script = (setup + f"envs=$({listing}) || exit 1\n"
                      f"requested={shlex.quote(requested)}\n"
                      "found=0\n"
                      "while read -r env prefix; do\n"
                      "  [ \"$env\" = \"$requested\" ] || continue\n"
                      "  prefix=\"${prefix#\\*}\"\n"
                      "  prefix=\"${prefix#\"${prefix%%[![:space:]]*}\"}\"\n"
                      "  [ -d \"$prefix\" ] || continue\n"
                      "  found=1\n"
                      "  printf '%s %s\\n' \"$env\" \"$prefix\"\n")
            if details:
                script += ("  [ -x \"$prefix/bin/python\" ] || { echo 'remote-ws: 环境缺少 Python' >&2; exit 1; }\n"
                           f"  info=$(\"$prefix/bin/python\" -c {full_probe} 2>/dev/null)\n"
                           "  echo \"$env: ${info:-探测失败}\"\n")
            script += ("  break\n"
                       "done <<< \"$envs\"\n"
                       "[ \"$found\" = 1 ] || { echo \"remote-ws: Conda 环境不存在: $requested\" >&2; exit 1; }\n")
    elif init:
        script = (f"source {qpath(init)} || exit 1\n"
                  "conda env list || exit 1\n"
                  f"info=$(python -c {fast_probe} 2>/dev/null)\n"
                  "echo \"base: ${info:-探测失败}\"\n"
                  "for e in \"$HOME\"/.conda/envs/*/; do\n"
                  "  [ -x \"$e/bin/python\" ] || continue\n"
                  f"  info=$(\"$e/bin/python\" -c {fast_probe} 2>/dev/null)\n"
                  "  echo \"$(basename \"$e\"): ${info:-探测失败}\"\n"
                  "done\n")
    else:
        script = (f"{qpath(c['CONDA_ROOT'])}/bin/conda env list || exit 1\n"
                  f"for e in {qpath(c['CONDA_ROOT'])} {qpath(c['CONDA_ROOT'])}/envs/*; do\n"
                  "  [ -x \"$e/bin/python\" ] || continue\n"
                  f"  info=$(\"$e/bin/python\" -c {fast_probe} 2>/dev/null)\n"
                  "  n=$(basename \"$e\"); [ \"$e\" = " + qpath(c['CONDA_ROOT']) + " ] && n=base\n"
                  "  echo \"$n: ${info:-探测失败}\"\n"
                  "done\n")
    rc, out, err, el = run(name, script, 120, max_output_chars=6000)
    return transport.fmt_result(rc, out, err, el), rc != 0
