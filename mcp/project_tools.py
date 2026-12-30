"""Project inventory and bounded batch reading without remote deployment."""
import json
import file_tools
import local_connection
from remote_ws import commands, config, transport
from remote_ws.validation import ToolError
from remote_ws.sources.files import FILE_OPERATION_SOURCE

REMOTE_SOURCE = FILE_OPERATION_SOURCE + r'''
import time
try:
    a=json.load(sys.stdin);roots=a['roots'];base=guarded(a['path'])
    if not os.path.isdir(base) or os.stat(base).st_uid!=os.getuid():
        raise ValueError('项目目录必须属于当前服务器用户')
    if a.get('files') is None:
        stack=[(base,0)];entries=[];excluded=0;restricted=0;depth_limited=0;seen=0;reason=None
        deadline=time.monotonic()+5
        while stack and not reason:
            folder,depth=stack.pop();fd=directory(folder)
            try:
                if os.fstat(fd).st_uid!=os.getuid():
                    restricted+=1;continue
                with os.scandir(fd) as items:
                    for item in items:
                        if seen>=5000 or time.monotonic()>=deadline:
                            reason='scan_limit';break
                        seen+=1;s=item.stat(follow_symlinks=False)
                        rel=os.path.relpath(folder+'/'+item.name,base)
                        if item.name in {'.git','__pycache__','.venv','venv','.jobs'}:
                            excluded+=1;continue
                        if s.st_uid!=os.getuid():restricted+=1;continue
                        kind='link' if stat.S_ISLNK(s.st_mode) else 'dir' if stat.S_ISDIR(s.st_mode) else 'file' if stat.S_ISREG(s.st_mode) else 'other'
                        entries.append((rel,kind,s.st_size))
                        if kind=='dir':
                            if depth<a['depth']:stack.append((folder+'/'+item.name,depth+1))
                            else:depth_limited+=1
            finally:os.close(fd)
        entries.sort()
        selected=[];used=0
        for rel,kind,_ in entries[a['offset']:a['offset']+a['limit']]:
            line=f'{kind} {json.dumps(rel,ensure_ascii=False)}\n'
            cost=len(json.dumps(line,ensure_ascii=False))
            if used+cost>a['max_chars']:
                if not selected:raise ValueError('路径过长，请提高 max_chars')
                break
            selected.append(line);used+=cost
        following=a['offset']+len(selected)
        value=dict(path=base,index=''.join(selected),total=len(entries),
            next_offset=following if following<len(entries) else None,
            incomplete=bool(reason or restricted or depth_limited))
        if reason: value['reason']=reason
        if excluded: value['excluded']=excluded
        if restricted: value['restricted']=restricted
        if depth_limited: value['depth_limited']=depth_limited
    else:
        results=[];pending=[];sources=[]
        used=len(json.dumps(dict(path=base,files=[],pending=[],complete=False),ensure_ascii=False,separators=(',',':')))
        items_list=a['files']
        for idx,item in enumerate(items_list):
            remaining=a['max_chars']-used
            min_room=64 if not results else 256
            if remaining<min_room:
                pending.append(item);continue
            p=guarded(base+'/'+item['path'])
            if not under(p,base):raise ValueError('批量读取必须在指定项目真实目录内')
            if os.stat(p).st_uid!=os.getuid():raise ValueError('文件不属于当前服务器用户')
            is_multi='ranges' in item
            item_ranges=item['ranges'] if is_multi else [dict(start_line=item['start_line'],max_lines=item['max_lines'])]
            skeleton=dict(
                path=item['path'],
                sha256='0'*64,
                blocks=[dict(start_line=r['start_line'],text='',
                             next_line=max(10**9,r['start_line']+r['max_lines'])) for r in item_ranges],
                next_line=max(10**9,item_ranges[-1]['start_line']+item_ranges[-1]['max_lines']),
            )
            skel_len=len(json.dumps(skeleton,ensure_ascii=False,separators=(',',':')))
            entry_reserve=len(json.dumps(item,ensure_ascii=False,separators=(',',':')))+16
            rest_pending=sum(len(json.dumps(x,ensure_ascii=False,separators=(',',':')))+1 for x in items_list[idx+1:])
            room=remaining-skel_len-entry_reserve-rest_pending
            if room<min_room:
                room=remaining-skel_len-entry_reserve
            if room<min_room and not results:
                bare=dict(path=item['path'],sha256='0'*64,
                          blocks=[dict(start_line=r['start_line'],text='') for r in item_ranges])
                room=remaining-len(json.dumps(bare,ensure_ascii=False,separators=(',',':')))
            if room<min_room:
                pending.append(item);continue
            try:
                value=operation(dict(operation='read',path=p,ranges=item_ranges,
                    compact=True,multi_range=is_multi,max_chars=room,scope_root=base,require_owner=True))
            except ValueError as err:
                if results and '超长单行' in str(err):
                    pending.append(item);continue
                raise
            value['path']=item['path']
            value.pop('version',None);value.pop('editable',None)
            for block in value.get('blocks',[]):
                if block.get('next_line') is None:block.pop('next_line',None)
            if value.get('next_line') is None:value.pop('next_line',None)
            cost=len(json.dumps(value,ensure_ascii=False,separators=(',',':')))+1
            if cost>remaining:
                pending.append(item);continue
            entry=None
            if is_multi:
                rem_ranges=[]
                for seg,block in zip(item_ranges,value.get('blocks',[])):
                    nxt=block.get('next_line')
                    if nxt is not None:
                        rem=seg['start_line']+seg['max_lines']-nxt
                        if rem>0:
                            rem_ranges.append(dict(start_line=nxt,max_lines=rem))
                if rem_ranges:
                    entry=dict(path=item['path'],ranges=rem_ranges)
            elif value.get('next_line'):
                entry=dict(path=item['path'],start_line=value['next_line'],max_lines=item['max_lines'])
            results.append(value);sources.append((item,entry));used+=cost
            if entry is not None:
                pending.append(entry)
                used+=len(json.dumps(entry,ensure_ascii=False,separators=(',',':')))+1
        value=dict(path=base,files=results,pending=pending,complete=not pending)
        while results and len(json.dumps(value,ensure_ascii=False,separators=(',',':')))>a['max_chars']:
            item,entry=sources.pop();results.pop()
            if entry is not None:
                for index,existing in enumerate(pending):
                    if existing is entry:
                        pending.pop(index);break
            pending.insert(0,item)
            value=dict(path=base,files=results,pending=pending,complete=not pending)
    emit(dict(ok=True,**value))
except Exception as error:
    emit(dict(ok=False,error=str(error)));sys.exit(1)
'''

def read_project(args):
    context=config.resolve_context(args.get('server'))
    server=context['SERVER']
    roots=file_tools.roots_config(context=context)
    payload=dict(operation='project',roots=roots,path=file_tools.request_path(args.get('path'),roots),
                 max_chars=file_tools.integer(args,'max_chars',4000,512,20000))
    if 'files' in args:
        files=args['files']
        if not isinstance(files,list) or not 1<=len(files)<=8:
            raise file_tools.FileToolError('files 须有 1–8 个项目相对文件行段')
        values=[]
        for item in files:
            if not isinstance(item,dict) or set(item)-{'path','start_line','max_lines','ranges'}:
                raise file_tools.FileToolError('文件仅接受 path/start_line/max_lines/ranges')
            path=item.get('path')
            if not isinstance(path,str) or not path or path.startswith('/') or '\x00' in path or '..' in path.split('/'):
                raise file_tools.FileToolError('文件必须是项目内相对路径，不含 ..')
            if 'ranges' in item:
                if 'start_line' in item or 'max_lines' in item:
                    raise file_tools.FileToolError('files 项的 ranges 不与 start_line/max_lines 混用')
                values.append(dict(path=path,ranges=file_tools.validate_project_ranges(item['ranges'])))
            else:
                values.append(dict(path=path,start_line=file_tools.integer(item,'start_line',1,1,2**63-1),
                                   max_lines=file_tools.integer(item,'max_lines',120,1,2000)))
        payload['files']=values
    else:
        payload.update(depth=file_tools.integer(args,'depth',2,0,10),offset=file_tools.integer(args,'offset',0,0,2**63-1),
                       limit=file_tools.integer(args,'limit',60,1,500))
    value=dict(transport.remote_json(server,payload,source=REMOTE_SOURCE))
    value.pop('ok',None)
    text=json.dumps(value,ensure_ascii=False,separators=(',',':'))
    if len(text)>file_tools.MAX_TEXT:
        raise file_tools.FileToolError('批量元数据超过限额，请减少文件数或 max_chars')
    return text

def t_init_project(args, *, run=None):
    run = transport.ssh_run if run is None else run
    project = (args.get("project") or "").strip()
    if not commands.NAME_RE.match(project):
        raise ToolError("project 只能包含字母、数字、_ . -")
    c = config.resolve_context(args.get("server"), project)
    name = c['SERVER']
    project = c['PROJECT']
    code = f"{c['CODE_ROOT']}/{project}"
    data = f"{c['DATA_ROOT']}/{project}"
    subdirs = " ".join(f"{commands.qpath(data)}/{d}" for d in ("data", "checkpoints", "results", "logs"))
    script = f"mkdir -p {commands.qpath(code)} {subdirs} || exit 1\n"
    rc, out, err, el = run(name, script, 60, max_output_chars=6000)
    if rc != 0:
        return transport.fmt_result(rc, out, err, el), True
    return (f"已创建项目 {project}（{name}）\n"
            f"代码: {code}\n"
            f"数据: {data}（data/checkpoints/results/logs）")


def tools():
    return []
