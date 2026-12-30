"""Remote file tools and compatibility entry points; Python stdlib only.

REMOTE_SOURCE is sent to python3 -c in memory. No helper is saved on the server.
User values travel solely as JSON on SSH stdin, never in the shell command.
"""
import fcntl
import hashlib
import json
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import local_connection as connection
from remote_ws import config, downloads, download_stream, paths, transport
from remote_ws.schemas import FILE_TOOL_SPECS
from remote_ws.sources.files import FILE_OPERATION_SOURCE, REMOTE_SOURCE
from remote_ws.validation import FileToolError

from remote_ws.download_state import (
    ACTIVE, ROW_KEYS, SUMMARY_KEYS, TASK_RE, active_lock, alive, atomic_state,
    busy_report, downloads_dir, integer, jobs_dir, load_state, pid_identity, report,
    report_state, safe_local, task_name, task_path, verbosity, verify_local_file,
)
from remote_ws.download_stream import Cancelled
from remote_ws import download_state

MAX_TEXT = 24000
EDIT_LIMIT = 4 * 1024 * 1024


def ensure_login(server):
    return transport.ensure_login(server)


def ssh_command(server, source=None):
    return transport.ssh_command(server, REMOTE_SOURCE if source is None else source)


def remote_json(server, payload, timeout=120, source=None):
    return transport.remote_json(server, payload, timeout=timeout,
                                 source=REMOTE_SOURCE if source is None else source)


def file_call(operation, args):
    context = config.resolve_context(args.get('server'))
    server = context['SERVER']
    roots = roots_config(context=context)
    payload = dict(operation=operation, roots=roots, path=request_path(args.get('path'), roots))
    if operation == 'list':
        compact = args.get('compact', True)
        if type(compact) is not bool:
            raise FileToolError('compact 必须是布尔值')
        payload.update(offset=integer(args, 'offset', 0, 0, 2**63-1),
                       limit=integer(args, 'limit', 25, 1, 1000),
                       compact=compact)
    elif operation == 'read':
        compact=args.get('compact',True)
        if type(compact) is not bool:
            raise FileToolError('compact 必须是布尔值')
        multi='ranges' in args
        if multi and ('start_line' in args or 'max_lines' in args or not compact):
            raise FileToolError('ranges 不与 start_line/max_lines 或 compact=false 混用')
        ranges=args.get('ranges',[dict(start_line=integer(args,'start_line',1,1,2**63-1),max_lines=integer(args,'max_lines',100,1,1000))])
        if not isinstance(ranges,list) or not 1<=len(ranges)<=8:
            raise FileToolError('ranges 必须含 1–8 个 start_line/max_lines 行段')
        values=[]
        for item in ranges:
            if not isinstance(item,dict) or set(item)!={'start_line','max_lines'}:
                raise FileToolError('行段仅接受 start_line/max_lines')
            values.append(dict(start_line=integer(item,'start_line',1,1,2**63-1),max_lines=integer(item,'max_lines',100,1,1000)))
        if sum(r['max_lines'] for r in values)>2000 or any(
            values[i]['start_line']<values[i-1]['start_line']+values[i-1]['max_lines'] for i in range(1,len(values))):
            raise FileToolError('行段须按顺序且不重叠，总计最多 2000 行')
        payload.update(ranges=values,multi_range=multi,compact=compact,max_chars=integer(args,'max_chars',3000,256,20000))
    elif operation == 'create':
        content = args.get('content')
        if not isinstance(content, str) or '\x00' in content:
            raise FileToolError('content 必须是无空字节的 UTF-8 文本')
        if len(content.encode('utf-8')) > EDIT_LIMIT:
            raise FileToolError('新建文件上限为 4 MiB')
        create_parents = args.get('create_parents', False)
        executable = args.get('executable', False)
        if type(create_parents) is not bool:
            raise FileToolError('create_parents 必须是布尔值')
        if type(executable) is not bool:
            raise FileToolError('executable 必须是布尔值')
        if any(payload['path'] == root.rstrip('/') for root in roots):
            raise FileToolError('目标路径不能是根目录')
        payload.update(content=content, create_parents=create_parents, executable=executable)
    elif operation == 'edit':
        edits = args.get('edits')
        digest = args.get('expected_sha256', '')
        if not isinstance(digest, str) or not re.fullmatch('[0-9a-fA-F]{64}', digest):
            raise FileToolError('expected_sha256 必须是整文件 SHA-256')
        if not isinstance(edits, list) or not 1 <= len(edits) <= 100 or any(
            not isinstance(e, dict) or not isinstance(e.get('old_text'), str) or not e['old_text']
            or not isinstance(e.get('new_text'), str) for e in edits):
            raise FileToolError('edits 必须含 1–100 项 old_text/new_text 精确替换')
        if sum(len(e['old_text'].encode()) + len(e['new_text'].encode()) for e in edits) > 2 * EDIT_LIMIT:
            raise FileToolError('替换参数过大')
        include=args.get('include_diff',False)
        if type(include) is not bool:
            raise FileToolError('include_diff 必须是布尔值')
        payload.update(edits=edits,expected_sha256=digest.lower(),include_diff=include,
                       max_chars=integer(args,'max_chars',1000,256,6000))
    value = remote_json(server, payload)
    text = json.dumps(value, ensure_ascii=False,separators=(',',':'))
    if len(text) > MAX_TEXT:
        raise FileToolError('元数据或输出过长，请缩小分页范围')
    return text


def roots_config(server=None, context=None):
    return paths.roots_config(server, context=context)


def request_path(path, roots):
    return paths.request_path(path, roots)


def atomic_state(state):
    return download_state.atomic_state(state, sync=os.fsync, replace=os.replace)


def destination(server, remote_path, local_path):
    return downloads.destination(server, remote_path, local_path)


def start_worker(state, lock_fd):
    return downloads.start_worker(state, lock_fd)


def download_file(args):
    return downloads.download_file(args, login=ensure_login, launch_worker=start_worker,
                                   resolve_roots=roots_config, resolve_path=request_path)


def download_query(args):
    return downloads.download_query(args)


def download_status(args):
    return downloads.download_status(args)


def list_downloads(args):
    return downloads.list_downloads(args)


def download_control(args):
    return downloads.download_control(args, login=ensure_login, launch_worker=start_worker,
                                      resolve_roots=roots_config, resolve_path=request_path)


def worker(task_id, lock_fd):
    return download_stream.worker(task_id, lock_fd, command=ssh_command)


def validate_arguments(args, types, required, label):
    if not isinstance(args, dict):
        raise FileToolError(f'{label} 参数必须是对象')
    unknown = set(args) - set(types)
    if unknown:
        raise FileToolError(f'{label} 不接受参数：{", ".join(sorted(unknown))}')
    missing = set(required) - set(args)
    if missing:
        raise FileToolError(f'{label} 必填参数：{", ".join(sorted(missing))}')
    for key, value in args.items():
        if type(value) is not types[key]:
            raise FileToolError(f'{label} 参数 {key} 类型无效')


def validate_search_query(value, label='query'):
    if type(value) is not str or not value or len(value) > 256 or '\n' in value or '\x00' in value:
        raise FileToolError(f'{label} 必须是 1–256 字符的单行字面关键词')
    return value


def validate_search_queries(queries):
    if not isinstance(queries, list) or not 1 <= len(queries) <= 6:
        raise FileToolError('queries 须含 1–6 个单行字面关键词')
    for item in queries:
        validate_search_query(item, 'queries 每项')
    return list(dict.fromkeys(queries))


def validate_project_ranges(ranges):
    if not isinstance(ranges, list) or not 1 <= len(ranges) <= 4:
        raise FileToolError('files 项的 ranges 须含 1–4 个 start_line/max_lines 行段')
    values = []
    for item in ranges:
        validate_arguments(item, dict(start_line=int, max_lines=int),
                           ['start_line', 'max_lines'], 'files ranges 行段')
        values.append(dict(
            start_line=integer(item, 'start_line', 1, 1, 2**63-1),
            max_lines=integer(item, 'max_lines', 120, 1, 2000),
        ))
    if sum(r['max_lines'] for r in values) > 2000 or any(
        values[i]['start_line'] < values[i-1]['start_line'] + values[i-1]['max_lines']
        for i in range(1, len(values))
    ):
        raise FileToolError('files 项的 ranges 须按顺序且不重叠，总计最多 2000 行')
    return values


def outline_file(args):
    include_sha256 = args.get('include_sha256', False)
    if type(include_sha256) is not bool:
        raise FileToolError('include_sha256 必须是布尔值')
    context = config.resolve_context(args.get('server'))
    server = context['SERVER']
    roots = roots_config(context=context)
    payload = dict(
        operation='outline',
        roots=roots,
        path=request_path(args.get('path'), roots),
        max_chars=integer(args, 'max_chars', 2500, 256, 20000),
        include_sha256=include_sha256,
    )
    from remote_ws.sources import outline
    value = dict(transport.remote_json(server, payload, source=outline.REMOTE_SOURCE))
    value.pop('ok', None)
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    if len(text) > MAX_TEXT:
        raise FileToolError('骨架输出过长，请缩小 max_chars')
    return text


def file_query(args):
    branches = {
        'list': dict(offset=int, limit=int, compact=bool),
        'read': dict(start_line=int, max_lines=int, ranges=list, max_chars=int, compact=bool),
        'search': dict(query=str, queries=list, file_glob=str, context_lines=int, limit=int,
                       max_chars=int, case_sensitive=bool, include_sha256=bool, files_only=bool),
        'project': dict(files=list, depth=int, offset=int, limit=int, max_chars=int),
        'outline': dict(max_chars=int, include_sha256=bool),
    }
    action = args.get('action') if isinstance(args, dict) else None
    if not isinstance(action, str) or action not in branches:
        raise FileToolError('action 必填，且必须是 list/read/search/project/outline')
    required = ['action', 'path']
    validate_arguments(args, dict(action=str, path=str, server=str, **branches[action]),
                       required, f'action={action}')
    if action == 'search':
        has_query = 'query' in args
        has_queries = 'queries' in args
        if has_query == has_queries:
            raise FileToolError('action=search 须且仅须提供 query 或 queries 之一')
        if has_query:
            validate_search_query(args['query'], 'query')
        else:
            validate_search_queries(args['queries'])
    if 'ranges' in args:
        for item in args['ranges']:
            validate_arguments(item, dict(start_line=int, max_lines=int),
                               ['start_line', 'max_lines'], 'ranges 行段')
    if 'files' in args:
        if set(args) & {'depth', 'offset', 'limit'}:
            raise FileToolError('files 不与 depth/offset/limit 混用')
        if not 1 <= len(args['files']) <= 8:
            raise FileToolError('files 须有 1–8 个项目相对文件行段')
        for item in args['files']:
            validate_arguments(item, dict(path=str, start_line=int, max_lines=int, ranges=list),
                               ['path'], 'files 行段')
            if 'ranges' in item:
                if 'start_line' in item or 'max_lines' in item:
                    raise FileToolError('files 项的 ranges 不与 start_line/max_lines 混用')
                validate_project_ranges(item['ranges'])
    parameters = {key: value for key, value in args.items() if key != 'action'}
    if action in ('list', 'read'):
        return file_call(action, parameters)
    if action == 'outline':
        return outline_file(parameters)
    if action == 'search':
        import text_tools
        return text_tools.search_text(parameters)
    import project_tools
    return project_tools.read_project(parameters)


def workspace_write(args):
    branches = {
        'edit': dict(path=str, expected_sha256=str, edits=list, include_diff=bool, max_chars=int),
        'create': dict(path=str, content=str, create_parents=bool, executable=bool),
        'init': dict(project=str),
    }
    action = args.get('action') if isinstance(args, dict) else None
    if not isinstance(action, str) or action not in branches:
        raise FileToolError('action 必填，且必须是 edit、create 或 init')
    required = {
        'edit': ['action', 'path', 'expected_sha256', 'edits'],
        'create': ['action', 'path', 'content'],
        'init': ['action', 'project'],
    }[action]
    validate_arguments(args, dict(action=str, server=str, **branches[action]), required, f'action={action}')
    if action == 'edit':
        for item in args['edits']:
            validate_arguments(item, dict(old_text=str, new_text=str), ['old_text', 'new_text'], 'edits 替换')
    parameters = {key: value for key, value in args.items() if key != 'action'}
    if action in ('edit', 'create'):
        return file_call(action, parameters)
    import project_tools
    return project_tools.t_init_project(parameters)


def tools():
    handlers = {
        'file_query': file_query,
        'workspace_write': workspace_write,
        'download_query': download_query,
        'download_control': download_control,
    }
    return [(name, handlers[name], description, schema) for name, description, schema in FILE_TOOL_SPECS]
