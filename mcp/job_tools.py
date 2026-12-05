"""Background job orchestration and in-memory process identity helpers."""
import json
import os
import re
import shlex
import uuid

import file_tools
import local_connection
from remote_ws import commands, config, transport
from remote_ws.sources.jobs import HEADER_SOURCE, CURSOR_HELPERS, REMOTE_SOURCE
from remote_ws.validation import ToolError


def request(server, operation, **params):
    value = transport.remote_json(server, dict(operation=operation, roots=file_tools.roots_config(server), **params),
                                   timeout=60, source=REMOTE_SOURCE)
    value.pop('ok', None)
    if operation == 'tail':
        job = params.get('job_meta') or {}
        if job.get('job_id'):
            value['task_id'] = job['job_id'][:12]
    return value


def checked_project(value, required=False):
    if value is None:
        try:
            value = local_connection.configured_project()
        except local_connection.LoginError as error:
            raise ToolError(str(error)) from error
    if value is None and not required:
        return None
    project = value.strip() if isinstance(value, str) else ""
    if not commands.NAME_RE.fullmatch(project):
        raise ToolError("project 必填（或设置 REMOTE_WS_PROJECT），且只能包含字母、数字、_ . -")
    return project


def log_dir(project, context=None):
    c = commands.conf() if context is None else context
    return f"{c['DATA_ROOT']}/{checked_project(project, required=True)}/logs"


def t_run_background(args, *, run=None):
    run = transport.ssh_run if run is None else run
    command = (args.get("command") or "").strip()
    job = (args.get("name") or "").strip()
    project = checked_project(args.get("project"), required=True)
    if not command:
        raise ToolError("command 不能为空")
    if not commands.NAME_RE.fullmatch(job):
        raise ToolError("name 只能包含字母、数字、_ . -，例如 train-resnet")
    context = config.resolve_context(args.get("server"), project)
    name = context['SERVER']
    project = context['PROJECT']
    rdir = commands.remote_dir(args.get("cwd"), context)
    ldir = log_dir(project, context)
    viol = commands.find_write_violations(command, rdir, args.get("conda_env"), context)
    if viol and args.get("confirmed") is not True:
        raise ToolError(commands.confirm_text(viol))
    inner = "\n".join(commands.env_prelude(args.get("conda_env"), args.get("gpus"), name, context) + [command])
    job_id = uuid.uuid4().hex
    meta = json.dumps(dict(job_id=job_id, name=job, project=project, cwd=rdir,
                          conda_env=args.get('conda_env') or '-', gpus=args.get('gpus') or '-'))
    job_script = (
        f"export REMOTE_WS_JOB_META={shlex.quote(meta)}\n"
        f"python3 -c {shlex.quote(HEADER_SOURCE)} || exit 95\n"
        f"printf '# cmd: %s\\n' {shlex.quote(command)}\n"
        f"( {inner}\n)\n"
        "rc=$?\n"
        f"echo \"# remote-ws exit=$rc job_id={job_id} end=$(date -Is)\"\n")
    script = (
        f"mkdir -p {commands.qpath(ldir)} || exit 96\n"
        f"cd {commands.qpath(rdir)} || {{ echo 'remote-ws: 目录不存在: {rdir}' >&2; exit 97; }}\n"
        f"log={commands.qpath(ldir)}/{job}-$(date +%Y%m%d-%H%M%S)-{job_id[:12]}.log\n"
        f"setsid bash -c {shlex.quote(job_script)} > \"$log\" 2>&1 < /dev/null &\n"
        "pid=$!\nsleep 1\n"
        "if kill -0 $pid 2>/dev/null; then st=running; else st=exited; fi\n"
        "echo \"pid=$pid status=$st log=$log\"\n"
        )
    rc, out, err, el = run(name, script, 60, max_output_chars=6000)
    stamp = f"⚠️ 用户已确认越界写操作: {'；'.join(viol)}\n" if viol else ""
    if rc != 0:
        return stamp + transport.fmt_result(rc, out, err, el), True
    return stamp + f"server={name} project={project} name={job} task_id={job_id}\n{out.strip()}", False


def list_jobs(name, limit=5, project=None, context=None):
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ToolError('limit 必须为 1 到 500 的整数')
    c = config.resolve_context(name, project) if context is None else context
    name = c['SERVER']
    project = c['PROJECT']
    return request(name, 'jobs', data_root=c['DATA_ROOT'], limit=limit,
                   project=project)['jobs']


def t_jobs(args):
    verbose = file_tools.verbosity(args)
    context = config.resolve_context(args.get("server"), args.get("project"))
    name = context['SERVER']
    project = context['PROJECT']
    jobs = list_jobs(name, args.get("limit", 5), project, context)
    if not jobs:
        scope = f"项目 {project} " if project else ""
        return f"{name} 的{scope}没有 job_control(action=start) 启动过的任务。"
    lines = [f"{name} 上的后台任务（新→旧）:"]
    for j in jobs:
        project_name = j.get('project') or '-'
        if verbose:
            detail = f" start={j['start']} last_write={j['last_write']} gpus={j['gpus']} env={j['conda_env']}"
            lines.append(f"- {j['name']} [{j['status']}] project={project_name} id={j.get('job_id') or 'legacy'} pid={j['pid']}{detail}\n  log: {j['log']}")
        else:
            jid = (j.get('job_id') or 'legacy')[:12]
            lines.append(f"{j['name']} [{j['status']}] project={project_name} id={jid} pid={j['pid']} log={os.path.basename(j['log'])}")
    return transport.truncate("\n".join(lines))


def find_job(name, job, project=None, unique=False, context=None):
    c = config.resolve_context(name, project) if context is None else context
    name = c['SERVER']
    project = c['PROJECT']
    if job.startswith("/"):
        job = os.path.normpath(job)
        expected = f"{c['DATA_ROOT']}/{project}/logs/" if project else None
        if expected and not job.startswith(expected):
            raise ToolError("日志路径不在指定项目的 logs 目录内")
        record = request(name, 'job', log=job)['job']
        if record:
            return record
        return {"log": job, "pid": None, "name": None, "status": "?", "project": project}
    if re.fullmatch(r'[a-f0-9]{12}(?:[a-f0-9]{20})?', job):
        historical = request(name, 'jobs', data_root=c['DATA_ROOT'], limit=None,
                             project=project, id_prefix=job[:12])['jobs']
        matches = [j for j in historical if (j.get('job_id') or '') == job] if len(job) == 32 else [
            j for j in historical if (j.get('job_id') or '').startswith(job)]
        if unique and len(matches) > 1:
            raise ToolError(f"任务 ID '{job}' 有 {len(matches)} 个候选；停止操作必须使用唯一日志路径。")
        if len(job) == 12 and len(matches) > 1:
            raise ToolError(f"任务 id 前缀 '{job}' 匹配到 {len(matches)} 个任务，请改用完整 id 或日志路径。")
        if matches:
            return matches[0]
    jobs = list_jobs(name, 200, project, c)
    matches = [j for j in jobs if j["name"] == job or os.path.basename(j["log"]) == job
               or j["pid"] == job or j.get('job_id') == job]
    if unique and len(matches) > 1:
        raise ToolError(f"任务 '{job}' 有 {len(matches)} 个候选；停止操作必须使用完整任务 ID 或唯一日志路径。")
    if matches:
        return matches[0]
    scope = f"项目 {project} 中、" if project else ""
    raise ToolError(f"在 {name} 上{scope}找不到任务 '{job}'。先用 job_query(action=list) 查看。")


def t_tail_log(args):
    context = config.resolve_context(args.get("server"), args.get("project"))
    name = context['SERVER']
    job = (args.get("job") or "").strip()
    if not job:
        raise ToolError("job 不能为空（任务名、pid 或日志绝对路径）")
    lines = file_tools.integer(args, 'lines', 10, 1, 2000)
    cap = file_tools.integer(args, 'max_chars', 2000, 256, 12000)
    cursor = args.get('cursor')
    if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 4096):
        raise ToolError('无效日志游标')
    query=args.get('query')
    errors=args.get('errors',False)
    if type(errors) is not bool or (query is not None and
        (not isinstance(query,str) or not query or len(query)>256 or '\n' in query or '\x00' in query)) or (query and errors):
        raise ToolError('query 为单行字面关键词，errors 为布尔值，两者不混用')
    context_lines=file_tools.integer(args,'context_lines',2,0,10)
    j = find_job(name, job, context['PROJECT'], context=context)
    result = request(name, 'tail', log=j['log'], lines=lines, max_chars=cap,
                     cursor=cursor, source_server=name, job_meta=j if j.get('identity_version') == 2 else None,
                     query=query,errors=errors,context_lines=context_lines)
    result.pop("ok", None)
    result.setdefault("task_id", (j.get("job_id") or "")[:12])
    result["status"] = j["status"]
    return json.dumps(result, ensure_ascii=False, separators=(',', ':'))


def t_job_control(args, *, run=None):
    if not isinstance(args, dict):
        raise ToolError("arguments 必须是对象")
    action = args.get('action')
    branches = {
        'start': (dict(server=str, project=str, command=str, name=str, cwd=str,
                       conda_env=str, gpus=str, confirmed=bool), ('command', 'name')),
        'stop': (dict(server=str, project=str, job=str, force=bool), ('job',)),
    }
    if not isinstance(action, str) or action not in branches:
        raise ToolError("action 必须是 start 或 stop")
    properties, required = branches[action]
    payload = {key: value for key, value in args.items() if key != 'action'}
    commands.validate_arguments(payload, properties, required)
    for key in required:
        if not payload[key].strip():
            raise ToolError(f"action={action} 时 {key} 必填且须为非空字符串")
    if action == 'start':
        return t_run_background(payload, run=run)
    return t_stop_job(payload)


def t_job_query(args):
    if not isinstance(args, dict):
        raise ToolError("arguments 必须是对象")
    action = args.get('action')
    branches = {
        'list': ({'server', 'project', 'limit', 'verbose'}, t_jobs),
        'tail': ({'server', 'project', 'job', 'lines', 'cursor', 'max_chars',
                  'query', 'errors', 'context_lines'}, t_tail_log),
    }
    if not isinstance(action, str) or action not in branches:
        raise ToolError("action 必须是 list 或 tail")
    allowed, handler = branches[action]
    invalid = set(args) - allowed - {'action'}
    if invalid:
        raise ToolError(f"action={action} 不允许参数: {', '.join(sorted(invalid))}")
    if action == 'tail' and (not isinstance(args.get('job'), str) or not args['job'].strip()):
        raise ToolError("action=tail 时 job 必填且须为非空字符串")
    types = dict(server=str, project=str, limit=int, verbose=bool, job=str,
                 lines=int, cursor=str, max_chars=int, query=str, errors=bool,
                 context_lines=int)
    payload = {key: value for key, value in args.items() if key != 'action'}
    commands.validate_arguments(payload, {key: types[key] for key in allowed})
    return handler(payload)


def t_stop_job(args):
    context = config.resolve_context(args.get("server"), args.get("project"))
    name = context['SERVER']
    j = find_job(name, (args.get("job") or "").strip(), context['PROJECT'], unique=True, context=context)
    if j['status'] in ('legacy/unverified', 'identity_mismatch'):
        raise ToolError(f"任务身份无法核实（{j['status']}），未发送信号；先核实实际进程。")
    if j["status"] != "running" or not j.get("pid"):
        return f"任务 {j.get('name')} 当前不在运行（{j['status']}），无需停止。"
    result = request(name, 'stop', log=j['log'], expected=j, force=args.get('force') is True)
    result.pop("ok", None)
    sent = result.get("signalled_pids") or []
    remaining = result.get("remaining_pids") or []
    result["message"] = (f"已核实身份并停止 {len(sent)} 个进程"
                         + (f"，剩余 {len(remaining)} 个仍在运行" if remaining else ""))
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))
