import remote_common

OUTLINE_OPERATION_SOURCE = remote_common.SOURCE + r'''
_EXT_LANG = {
    '.py': 'python', '.pyi': 'python',
    '.md': 'markdown', '.markdown': 'markdown',
    '.sh': 'shell', '.bash': 'shell', '.zsh': 'shell',
    '.yaml': 'yaml', '.yml': 'yaml',
    '.toml': 'toml',
    '.json': 'json',
    '.js': 'javascript', '.jsx': 'javascript', '.mjs': 'javascript', '.cjs': 'javascript',
    '.ts': 'typescript', '.tsx': 'typescript', '.mts': 'typescript', '.cts': 'typescript',
    '.go': 'go',
    '.rs': 'rust',
    '.c': 'c', '.h': 'c',
    '.cpp': 'cpp', '.cc': 'cpp', '.cxx': 'cpp', '.hpp': 'cpp', '.hh': 'cpp', '.hxx': 'cpp',
    '.java': 'java',
}

_CTRL_KEYWORDS = {
    'if', 'else', 'for', 'while', 'switch', 'case', 'catch', 'try', 'do',
    'return', 'throw', 'sizeof', 'decltype', 'alignof', 'static_assert',
    'typeof', 'delete', 'new', 'with', 'super', 'yield', 'await',
    'co_return', 'co_await', 'co_yield', 'synchronized', 'assert',
}


def _cap_line(indent, text, limit=160):
    clean = ' '.join(text.split())
    line = indent + clean
    if len(line) > limit:
        return line[:limit - 3] + '...'
    return line


def _detect_language(path, lines):
    _, ext = os.path.splitext(os.path.basename(path))
    lang = _EXT_LANG.get(ext.lower())
    if lang:
        return lang
    if lines and lines[0].startswith('#!'):
        import re
        shebang = lines[0][2:].strip().lower()
        if re.search(r'(?:^|/|\s)python(?:\d+(?:\.\d+)*)?\b', shebang):
            return 'python'
        if re.search(r'(?:^|/|\s)(?:ba|z|da|a|k)?sh\b', shebang):
            return 'shell'
        if re.search(r'(?:^|/|\s)(?:node|nodejs|deno|bun)\b', shebang):
            return 'javascript'
    return 'generic'


def _outline_python_regex(lines):
    import re
    pat = re.compile(r'^([ \t]*)(async[ \t]+def|def|class)[ \t]+([A-Za-z_]\w*)\b(.*)$')
    out = []
    for lineno, line in enumerate(lines, 1):
        m = pat.match(line[:512])
        if not m:
            continue
        spaces = len(m.group(1).expandtabs(4))
        depth = 0 if spaces == 0 else min(max(1, spaces // 4), 4)
        kw = ' '.join(m.group(2).split())
        name = m.group(3)
        tail = m.group(4).rstrip()
        if '#' in tail and '"' not in tail and "'" not in tail:
            tail = tail.split('#', 1)[0].rstrip()
        if tail.endswith(':'):
            tail = tail[:-1].rstrip()
        out.append(_cap_line('  ' * depth, f'L{lineno} {kw} {name}{tail}'))
    return out


def _outline_python(text, lines):
    import ast
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return _outline_python_regex(lines)

    has_unparse = hasattr(ast, 'unparse')

    def short_expr(node, limit=24):
        if has_unparse:
            try:
                raw = ' '.join(ast.unparse(node).split())
            except Exception:
                raw = '...'
        elif isinstance(node, ast.Name):
            raw = node.id
        elif isinstance(node, ast.Attribute):
            raw = short_expr(node.value, limit) + '.' + node.attr
        elif isinstance(node, ast.Constant):
            raw = repr(node.value)
        else:
            raw = '...'
        if len(raw) > limit:
            return raw[:limit - 3] + '...'
        return raw

    def fmt_decorators(decs):
        if not decs:
            return ''
        parts = []
        for dec in decs[:2]:
            if isinstance(dec, ast.Call):
                label = '@' + short_expr(dec.func, 20) + ('(...)' if (dec.args or dec.keywords) else '()')
            else:
                label = '@' + short_expr(dec, 24)
            parts.append(label)
        if len(decs) > 2:
            parts.append(f'+{len(decs) - 2}')
        return '[' + ' '.join(parts) + '] '

    def fmt_default(node):
        if isinstance(node, ast.Constant):
            val = node.value
            if val is None or isinstance(val, (bool, int, float)):
                s = repr(val)
                return s if len(s) <= 12 else '...'
            if isinstance(val, str) and len(val) <= 8 and '\n' not in val and '\r' not in val:
                return repr(val)
        return '...'

    def fmt_arg(arg, default=None):
        part = arg.arg
        if arg.annotation is not None:
            part += ': ' + short_expr(arg.annotation, 24)
        if default is not None:
            part += (' = ' if arg.annotation is not None else '=') + fmt_default(default)
        return part

    def fmt_args(args):
        parts = []
        posonly = getattr(args, 'posonlyargs', [])
        all_pos = list(posonly) + list(args.args)
        pad = len(all_pos) - len(args.defaults)
        pos_defs = [None] * pad + list(args.defaults)
        for idx, (arg, default) in enumerate(zip(all_pos, pos_defs)):
            parts.append(fmt_arg(arg, default))
            if posonly and idx == len(posonly) - 1:
                parts.append('/')
        if args.vararg is not None:
            parts.append('*' + fmt_arg(args.vararg))
        elif args.kwonlyargs:
            parts.append('*')
        for arg, default in zip(args.kwonlyargs, args.kw_defaults):
            parts.append(fmt_arg(arg, default))
        if args.kwarg is not None:
            parts.append('**' + fmt_arg(args.kwarg))
        return ', '.join(parts)

    def span(node):
        start = node.lineno
        if node.decorator_list:
            start = min([start] + [d.lineno for d in node.decorator_list])
        end = getattr(node, 'end_lineno', None)
        return f'L{start}-{end}' if end and end > start else f'L{start}'

    match_cls = getattr(ast, 'Match', None)
    trystar_cls = getattr(ast, 'TryStar', None)
    out = []

    def walk(stmts, depth):
        indent = '  ' * depth
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                bases = ''
                if stmt.bases:
                    shown = [short_expr(b, 24) for b in stmt.bases[:4]]
                    if len(stmt.bases) > 4:
                        shown.append('...')
                    bases = '(' + ', '.join(shown) + ')'
                out.append(_cap_line(indent, f'{span(stmt)} {fmt_decorators(stmt.decorator_list)}class {stmt.name}{bases}'))
                walk(stmt.body, depth + 1)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kw = 'async def' if isinstance(stmt, ast.AsyncFunctionDef) else 'def'
                ret = ' -> ' + short_expr(stmt.returns, 32) if stmt.returns is not None else ''
                sig = f'{span(stmt)} {fmt_decorators(stmt.decorator_list)}{kw} {stmt.name}({fmt_args(stmt.args)}){ret}'
                out.append(_cap_line(indent, sig))
                walk(stmt.body, depth + 1)
            elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith)):
                walk(stmt.body, depth)
                walk(getattr(stmt, 'orelse', []), depth)
            elif isinstance(stmt, ast.Try) or (trystar_cls is not None and isinstance(stmt, trystar_cls)):
                walk(stmt.body, depth)
                for handler in stmt.handlers:
                    walk(handler.body, depth)
                walk(stmt.orelse, depth)
                walk(stmt.finalbody, depth)
            elif match_cls is not None and isinstance(stmt, match_cls):
                for case in stmt.cases:
                    walk(case.body, depth)

    walk(tree.body, 0)
    return out


def _outline_markdown(lines):
    import re
    fence_re = re.compile(r'^[ ]{0,3}(`{3,}|~{3,})')
    head_re = re.compile(r'^[ ]{0,3}(#{1,4})[ \t]+(\S.*)$')
    fence_char, fence_len = None, 0
    out = []
    for lineno, line in enumerate(lines, 1):
        mf = fence_re.match(line)
        if mf:
            tok = mf.group(1)
            if fence_char is None:
                fence_char, fence_len = tok[0], len(tok)
            elif tok[0] == fence_char and len(tok) >= fence_len and not line[mf.end():].strip():
                fence_char, fence_len = None, 0
            continue
        if fence_char is not None:
            continue
        mh = head_re.match(line)
        if mh:
            title = mh.group(2).rstrip(' \t')
            if title.endswith('#'):
                without = title.rstrip('#')
                if not without or without[-1] in (' ', '\t'):
                    title = without.rstrip(' \t')
            if title:
                out.append(_cap_line('', f'L{lineno} {mh.group(1)} {title}'))
    return out


def _outline_shell(lines):
    import re
    fn_kw = re.compile(r'^([ \t]*)function[ \t]+([A-Za-z_][A-Za-z0-9_.-]*)[ \t]*(?:\([ \t]*\))?[ \t]*(?:\{|$|#)')
    fn_sh = re.compile(r'^([ \t]*)([A-Za-z_][A-Za-z0-9_.-]*)[ \t]*\([ \t]*\)[ \t]*(?:\{|$|#)')
    out = []
    for lineno, line in enumerate(lines, 1):
        if len(line) > 512:
            continue
        m = fn_kw.match(line) or fn_sh.match(line)
        if m:
            ind = '  ' if m.group(1) else ''
            out.append(_cap_line(ind, f'L{lineno} function {m.group(2)}()'))
    return out


def _outline_yaml(lines):
    import re
    key_re = re.compile(r'^([ ]*)((?:"[^"\n]+"|\'[^\'\n]+\'|[^:#\s][^:#\n]*)):(?:[ \t]+(.*)|[ \t]*$)')
    block_re = re.compile(r'^[|>][+-]?\d*(?:[ \t]+#.*)?$')
    block_indent = None
    sub_indent = None
    out = []
    for lineno, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if stripped in ('---', '...'):
            block_indent = None
            sub_indent = None
            continue
        indent = len(line) - len(line.lstrip(' '))
        if block_indent is not None:
            if indent > block_indent:
                continue
            block_indent = None
        if stripped.startswith('- ') or stripped == '-':
            continue
        probe = line[:512]
        if ':' not in probe:
            continue
        m = key_re.match(probe)
        if not m:
            continue
        rest = (m.group(3) or '').strip()
        if block_re.match(rest):
            block_indent = indent
        key = m.group(2).strip()
        if indent == 0:
            sub_indent = None
            out.append(_cap_line('', f'L{lineno} {key}:'))
        else:
            if sub_indent is None or indent < sub_indent:
                sub_indent = indent
            if indent == sub_indent:
                out.append(_cap_line('  ', f'L{lineno} {key}:'))
    return out


def _outline_toml(lines):
    import re
    sec_re = re.compile(r'^[ \t]*(\[\[?[^\]\n]+\]\]?)[ \t]*(?:#.*)?$')
    key_re = re.compile(r'^[ \t]*((?:"[^"\n]+"|\'[^\'\n]+\'|[A-Za-z0-9_.-]+))[ \t]*=')
    in_section = False
    multiline = None
    out = []
    for lineno, line in enumerate(lines, 1):
        if multiline is not None:
            if multiline in line:
                multiline = None
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if stripped.startswith('[') and len(line) <= 1024:
            ms = sec_re.match(line)
            if ms:
                in_section = True
                out.append(_cap_line('', f'L{lineno} {ms.group(1)}'))
                continue
        probe = line[:512]
        if '=' not in probe:
            continue
        mk = key_re.match(probe)
        if mk:
            ind = '  ' if in_section else ''
            out.append(_cap_line(ind, f'L{lineno} {mk.group(1)}'))
            rhs = line[mk.end():].strip()
            for delim in ('"' * 3, "'" * 3):
                if rhs.startswith(delim) and rhs.count(delim) % 2 == 1:
                    multiline = delim
                    break
    return out


def _outline_json(text):
    import re
    tok_re = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*(?:"|\Z)|//[^\n]*|/\*|[{}\[\]:,]|\n')
    lineno = 1
    depth = 0
    root_type = None
    expect_key = False
    out = []
    pos = 0
    n = len(text)
    while pos < n:
        m = tok_re.search(text, pos)
        if not m:
            break
        tok = m.group(0)
        pos = m.end()
        if tok == '\n':
            lineno += 1
        elif tok == '/*':
            end = text.find('*/', pos)
            if end == -1:
                break
            lineno += text.count('\n', pos, end)
            pos = end + 2
        elif tok.startswith('//'):
            continue
        elif tok == '{':
            if depth == 0:
                root_type = '{'
                expect_key = True
            depth += 1
        elif tok == '}':
            depth = max(0, depth - 1)
        elif tok == '[':
            if depth == 0:
                root_type = '['
            depth += 1
        elif tok == ']':
            depth = max(0, depth - 1)
        elif tok == ',' and depth == 1 and root_type == '{':
            expect_key = True
        elif tok.startswith('"'):
            if len(tok) >= 2 and tok.endswith('"') and depth == 1 and root_type == '{' and expect_key:
                out.append(_cap_line('', f'L{lineno} {tok}'))
                expect_key = False
            elif '\n' in tok:
                lineno += tok.count('\n')
    return out


def _non_comment_lines(lines):
    cleaned = []
    in_block = False
    for lineno, line in enumerate(lines, 1):
        stripped = line.strip()
        if in_block:
            if '*/' in stripped:
                in_block = False
            continue
        if stripped.startswith('/*'):
            if '*/' not in stripped[2:]:
                in_block = True
            continue
        if not stripped or stripped.startswith('//') or stripped.startswith('*'):
            continue
        cleaned.append((lineno, line))
    return cleaned


def _outline_clike(lines, language):
    import re
    items = _non_comment_lines(lines)
    out = []

    def strip_line_comment(text):
        s = text.rstrip()
        if '//' in s and '"' not in s and "'" not in s:
            s = s.split('//', 1)[0].rstrip()
        return s

    def clean_sig(text):
        s = strip_line_comment(text)
        if s.endswith('{') or s.endswith(';'):
            s = s[:-1].rstrip()
        return s

    def find_matching_paren(text, start):
        depth = 0
        for pos in range(start, len(text)):
            ch = text[pos]
            if ch == '(':
                depth += 1
            elif ch == ')':
                depth -= 1
                if depth == 0:
                    return pos
        return -1

    if language in ('javascript', 'typescript'):
        decl_re = re.compile(
            r'^([ \t]*)(?:export\s+(?:default\s+)?)?(?:declare\s+)?(?:abstract\s+)?'
            r'(?:class|interface|enum|namespace)\s+[A-Za-z_$][\w$]*[^{;\n]*'
        )
        type_re = re.compile(
            r'^([ \t]*)(?:export\s+)?(?:declare\s+)?type\s+[A-Za-z_$][\w$]*(?:<[^>\n]*>)?\s*='
        )
        func_re = re.compile(
            r'^([ \t]*)(?:export\s+(?:default\s+)?)?(?:declare\s+)?(?:async\s+)?'
            r'function\s*\*?\s*[A-Za-z_$][\w$]*\s*(?:<[^>\n]*>)?\s*\([^)\n]*\)?[^{;\n]*'
        )
        arrow_re = re.compile(
            r'^([ \t]*)(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*'
            r'(?::\s*[^=\n]+)?=\s*(?:async\s+)?(?:<[^>\n]*>\s*)?(?:\([^)\n]*\)|[A-Za-z_$][\w$]*)\s*(?::\s*[^=\n]+)?=>'
        )
        method_re = re.compile(
            r'^([ \t]+)(?:(?:public|private|protected|static|readonly|override|abstract|async|get|set)\s+)*'
            r'([A-Za-z_$][\w$]*)\s*(?:<[^>\n]*>)?\s*\([^)\n]*\)\s*(?::\s*[^{;\n]+)?\{'
        )
        for lineno, line in items:
            if len(line) > 1024:
                continue
            m = decl_re.match(line)
            if not m and 'function' in line:
                m = func_re.match(line)
            if m:
                ind = '  ' if m.group(1) else ''
                out.append(_cap_line(ind, f'L{lineno} {clean_sig(m.group(0))}'))
                continue
            if 'type' in line:
                mt = type_re.match(line)
                if mt:
                    ind = '  ' if mt.group(1) else ''
                    out.append(_cap_line(ind, f'L{lineno} {clean_sig(line)}'))
                    continue
            if '=>' in line:
                ma = arrow_re.match(line)
                if ma:
                    ind = '  ' if ma.group(1) else ''
                    out.append(_cap_line(ind, f'L{lineno} {clean_sig(ma.group(0))}'))
                    continue
            if '(' in line and ')' in line and '{' in line:
                mm = method_re.match(line)
                if mm and mm.group(2) not in _CTRL_KEYWORDS:
                    out.append(_cap_line('  ', f'L{lineno} {clean_sig(mm.group(0))}'))
        return out

    if language == 'go':
        go_re = re.compile(
            r'^(?:func\s+(?:\([^)\n]+\)\s*)?[A-Za-z_]\w*(?:\[[^\]\n]+\])?\s*\([^)\n]*\)[^{\n]*'
            r'|type\s+[A-Za-z_]\w*(?:\[[^\]\n]+\])?\s+(?:struct|interface|func|[A-Za-z_*\[])[^{\n]*)'
        )
        for lineno, line in items:
            if len(line) > 1024 or not (line.startswith('func') or line.startswith('type')):
                continue
            m = go_re.match(line)
            if m:
                out.append(_cap_line('', f'L{lineno} {clean_sig(m.group(0))}'))
        return out

    if language == 'rust':
        rs_re = re.compile(
            r'^([ \t]*)(?:pub(?:\([^)\n]*\))?\s+)?(?:default\s+)?(?:unsafe\s+)?(?:async\s+)?'
            r'(?:const\s+)?(?:extern\s+(?:"[^"]*"\s+)?)?'
            r'(?:fn|struct|enum|trait|impl|mod|type)\b[^{;\n]*'
        )
        for lineno, line in items:
            if len(line) > 1024:
                continue
            m = rs_re.match(line)
            if m:
                ind = '  ' if m.group(1) else ''
                out.append(_cap_line(ind, f'L{lineno} {clean_sig(m.group(0))}'))
        return out

    if language in ('c', 'cpp'):
        type_re = re.compile(
            r'^([ \t]*)(?:template\s*<[^>\n]*>\s*)?'
            r'(?:class|struct|enum(?:\s+class|\s+struct)?|union|namespace)\s+'
            r'[A-Za-z_]\w*(?:[ \t]*:[^{;\n]+|[ \t]*)(?:\{|$)'
        )
        name_re = re.compile(r'(?<![\w:~])([A-Za-z_~][\w:~]*)$')
        tail_re = re.compile(
            r'^(?:const\b[ \t]*)?(?:noexcept(?:\([^)\n]*\))?[ \t]*)?'
            r'(?:override\b[ \t]*)?(?:final\b[ \t]*)?'
            r'(?:->[ \t]*[^:;{=\n]+)?(?::[ \t]*[^{;=\n]+)?$'
        )
        for idx, (lineno, line) in enumerate(items):
            if len(line) > 512 or line.lstrip().startswith('#'):
                continue
            s = strip_line_comment(line)
            mt = type_re.match(s)
            if mt:
                ind = '  ' if mt.group(1) else ''
                out.append(_cap_line(ind, f'L{lineno} {clean_sig(s)}'))
                continue
            if '(' not in s or ')' not in s:
                continue
            next_is_brace = (
                idx + 1 < len(items) and items[idx + 1][1].lstrip().startswith('{')
            )
            if s.endswith('{'):
                ending, body = '{', s[:-1].rstrip()
            elif s.endswith(';'):
                ending, body = ';', s[:-1].rstrip()
            elif next_is_brace:
                ending, body = '', s
            else:
                continue
            lparen = body.find('(')
            if lparen <= 0:
                continue
            head = body[:lparen].rstrip()
            if not head or any(ch in head for ch in '=;{}'):
                continue
            rparen = find_matching_paren(body, lparen)
            if rparen == -1:
                continue
            tail_body = body[rparen + 1:].strip()
            if tail_body and not tail_re.match(tail_body):
                continue
            m_name = name_re.search(head)
            if not m_name:
                continue
            name = m_name.group(1)
            if name in _CTRL_KEYWORDS:
                continue
            prefix_tokens = head.strip().split()
            if not prefix_tokens or prefix_tokens[0] in _CTRL_KEYWORDS or prefix_tokens[0] == 'typedef':
                continue
            has_return_type = len(prefix_tokens) >= 2 or '::' in name or name.startswith('~')
            is_indented = line[0] in (' ', '\t')
            if ending == '{' or next_is_brace:
                if has_return_type or not is_indented:
                    sig_tail = tail_body.split(':', 1)[0].rstrip() if (':' in tail_body and not tail_body.startswith('->')) else tail_body
                    sig = body[:rparen + 1].strip() + (' ' + sig_tail if sig_tail else '')
                    out.append(_cap_line('  ' if is_indented else '', f'L{lineno} {sig}'))
            elif ending == ';' and has_return_type and not is_indented:
                sig = body[:rparen + 1].strip() + (' ' + tail_body if tail_body else '')
                out.append(_cap_line('', f'L{lineno} {sig}'))
        return out

    if language == 'java':
        cls_re = re.compile(
            r'^([ \t]*)(?:(?:public|protected|private|abstract|static|final|sealed|non-sealed|strictfp)\s+)*'
            r'(?:class|interface|enum|record|@interface)\s+[A-Za-z_]\w*[^{;\n]*'
        )
        java_name_re = re.compile(r'\b([A-Za-z_]\w*)$')
        throws_re = re.compile(r'^throws[ \t]+[A-Za-z_][\w.]*(?:[ \t]*,[ \t]*[A-Za-z_][\w.]*)*$')
        for idx, (lineno, line) in enumerate(items):
            if len(line) > 512:
                continue
            s = strip_line_comment(line)
            mc = cls_re.match(s)
            if mc:
                ind = '  ' if mc.group(1) else ''
                out.append(_cap_line(ind, f'L{lineno} {clean_sig(mc.group(0))}'))
                continue
            if line[0] not in (' ', '\t') or '(' not in s or ')' not in s:
                continue
            next_is_brace = (
                idx + 1 < len(items) and items[idx + 1][1].lstrip().startswith('{')
            )
            if s.endswith('{'):
                body = s[:-1].rstrip()
            elif next_is_brace:
                body = s
            else:
                continue
            lparen = body.find('(')
            if lparen <= 0:
                continue
            head = body[:lparen].rstrip()
            if not head or any(ch in head for ch in '=;{}'):
                continue
            rparen = find_matching_paren(body, lparen)
            if rparen == -1:
                continue
            tail_body = body[rparen + 1:].strip()
            if tail_body and not throws_re.match(tail_body):
                continue
            m_name = java_name_re.search(head)
            if not m_name:
                continue
            name = m_name.group(1)
            first_tok = head.strip().split()[0]
            if name in _CTRL_KEYWORDS or first_tok in _CTRL_KEYWORDS:
                continue
            out.append(_cap_line('  ', f'L{lineno} {body.strip()}'))
        return out

    return out


def _outline_generic(lines):
    import re
    pat = re.compile(
        r'^(?:#{1,4}[ \t]+\S.*|\[[^\]\n]{1,80}\][ \t]*$'
        r'|(?:async[ \t]+def|def|class|function|func|struct|enum|interface|trait)[ \t]+[A-Za-z_]\w*[^\n]*)'
    )
    out = []
    for lineno, line in enumerate(lines, 1):
        m = pat.match(line[:512].strip())
        if m:
            s = m.group(0).rstrip()
            if s.endswith('{') or s.endswith(':'):
                s = s[:-1].rstrip()
            out.append(_cap_line('', f'L{lineno} {s}'))
    return out


def _extract_outline(language, text, lines):
    if language == 'python':
        return _outline_python(text, lines)
    if language == 'markdown':
        return _outline_markdown(lines)
    if language == 'shell':
        return _outline_shell(lines)
    if language == 'yaml':
        return _outline_yaml(lines)
    if language == 'toml':
        return _outline_toml(lines)
    if language == 'json':
        return _outline_json(text)
    if language in ('javascript', 'typescript', 'go', 'rust', 'c', 'cpp', 'java'):
        return _outline_clike(lines, language)
    return _outline_generic(lines)


def operation(a):
    op = a.get('operation', 'outline')
    if op != 'outline':
        raise ValueError('未知操作')
    p = guarded(a['path'])
    if a.get('scope_root') and not under(p, a['scope_root']):
        raise ValueError('批量读取必须在指定项目真实目录内')
    parent, f = opened(p)
    try:
        s = os.fstat(f.fileno())
        if a.get('require_owner') and s.st_uid != os.getuid():
            raise ValueError('文件不属于当前服务器用户')
        before = identity(s)
        if s.st_size > LIMIT:
            raise ValueError('文件超过 4 MiB，不支持提取大纲')
        raw = f.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise ValueError('读取期间文件发生变化')
        if b'\x00' in raw:
            raise ValueError('二进制文件，请下载查看')
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError:
            raise ValueError('不是 UTF-8 文本，请下载查看')
        if text.startswith('\ufeff'):
            text = text[1:]
        norm = text.replace('\r\n', '\n').replace('\r', '\n')
        if not norm:
            lines = []
        elif norm.endswith('\n'):
            lines = norm[:-1].split('\n')
        else:
            lines = norm.split('\n')
        language = _detect_language(p, lines)
        entries = _extract_outline(language, norm, lines)
        raw_max = a.get('max_chars')
        max_chars = 2500 if raw_max is None else int(raw_max)
        if max_chars <= 0:
            raise ValueError('max_chars 必须为正整数')
        selected = []
        used = 0
        truncated = False
        for entry in entries:
            line = entry + '\n'
            cost = len(json.dumps(line, ensure_ascii=False))
            if used + cost > max_chars:
                truncated = True
                break
            selected.append(line)
            used += cost
        if not same(f, p, parent, before):
            raise ValueError('读取期间文件发生变化，请重新读取')
        result = dict(
            path=p,
            language=language,
            total_lines=len(lines),
            outline=''.join(selected),
            symbols=len(selected),
            editable=s.st_size <= LIMIT and s.st_uid == os.getuid() and s.st_nlink == 1,
        )
        if truncated:
            result['truncated'] = True
            result['total_symbols'] = len(entries)
        if a.get('include_sha256'):
            import hashlib
            result['sha256'] = hashlib.sha256(raw).hexdigest()
        return result
    finally:
        f.close()
        os.close(parent)
'''

REMOTE_SOURCE = OUTLINE_OPERATION_SOURCE + r'''
try:
    a = json.load(sys.stdin)
    roots = a['roots']
    value = operation(a)
    if value is not None:
        emit(dict(ok=True, **value))
except Exception as error:
    emit(dict(ok=False, error=str(error), uncertain=False))
    sys.exit(1)
'''
