#!/usr/bin/env python3
"""Build an HTML report of what a Claude Code session read in a vault.

Usage: report.py TRANSCRIPT.jsonl VAULT_DIR [--open]
Writes VAULT_DIR/materials/reports/session-<id>.html and prints one JSON line.
"""
import collections, datetime, fnmatch, hashlib, html, itertools, json, os, re, shlex, subprocess, sys, time
import urllib.error, urllib.parse, urllib.request
from pathlib import Path

transcript, vault = Path(sys.argv[1]), Path(sys.argv[2]).resolve()
SKIP = {'.git', '.obsidian', 'node_modules', '__pycache__', '.venv'}

repos = []  # git repositories cloned inside the vault, relative to it

def notes():
    """Markdown files of the vault, without service folders and other git repositories cloned inside it."""
    for folder, dirs, names in os.walk(vault):
        dirs[:] = [d for d in dirs if d not in SKIP]
        for d in list(dirs):
            if os.path.exists(os.path.join(folder, d, '.git')):
                repos.append(Path(folder, d).relative_to(vault).as_posix())
                dirs.remove(d)
        for name in names:
            if name.endswith('.md'):
                yield Path(folder, name).relative_to(vault).as_posix()

files = sorted(f for f in notes() if not f.startswith('materials/reports/'))
fileset = set(files)

def is_outside(rel):
    """A path relative to the vault that is not part of it: above it, or in a repository cloned inside."""
    return rel.startswith('..') or any(rel.startswith(r + '/') for r in repos)
by_stem = collections.defaultdict(list)
by_name = collections.defaultdict(list)
for f in files:
    by_stem[Path(f).stem].append(f)
    by_name[Path(f).name].append(f)

def links_in(text, base=''):
    """Vault files a note links to: paths (from the root or the note's folder) and [[wikilinks]]."""
    found = set()
    for m in re.finditer(r'[\w./&-]+(?: [\w&()./-]+)*?\.md', text):
        raw = m.group(0)
        words = raw.split(' ')
        for i in range(len(words)):
            tail = ' '.join(words[i:]).lstrip('(')
            for cand in (os.path.normpath(os.path.join(base, tail)), os.path.normpath(tail)):
                if cand in fileset:
                    found.add(cand)
            if '/' not in tail and len(by_name.get(tail, [])) == 1:
                found.add(by_name[tail][0])
    for link in re.findall(r'\[\[([^\]|#]+)', text):
        found.update(by_stem.get(link.strip().rstrip('\\').split('/')[-1], []))
    return found

READERS = {'cat', 'head', 'tail', 'sed', 'awk', 'less', 'nl'}
SEARCHERS = {'grep', 'rg', 'egrep'}
FEW = 8  # a mask that matches more files than this is a sweep over the vault, not reading
EXT = re.compile(r'\.(md|pdf|txt|json|ya?ml|py|tsx?|html|csv)$')

# A separator counts only outside quotes and comments; the other branches just step over them.
SHELL = re.compile(r'''\\.|(?<![^\s;|&])\#[^\n]*|'[^']*'|"(?:\\.|[^"\\])*"|(\n|;|&&|\|\||\|)''', re.S)

def segments(cmd):
    at = 0
    for m in SHELL.finditer(cmd):
        if m[1]:
            yield cmd[at:m.start()]
            at = m.end()
    yield cmd[at:]

# Quoted text is stepped over; a redirect goes away with its file, because that file is written, not read.
QUOTED = r'''\\.|'[^']*'|"(?:\\.|[^"\\])*"'''
REDIRECT = re.compile(rf'''({QUOTED})|\d*>>?\s*(?:{QUOTED}|[^\s"'\\])*''', re.S)

def reads_in(cmd, cwd):
    """(opened vault files, vault files only searched inside, outside files) of a shell command."""
    opened, searched, outside = [], [], []
    for repo, path in re.findall(r'repos/([\w.-]+/[\w.-]+)/(?:contents/?|(?=readme))([^\s\'"?|)]*)', cmd):
        outside.append(f'github.com/{repo}/{path.split("$")[0]}'.rstrip('/'))
    # Heredoc bodies are data being written, not files being read.
    cmd = re.sub(r'<<-?\s*([\'"]?)(\w+)\1[^\n]*\n.*?\n\2(?=\n|$)', ' ', cmd, flags=re.S)
    cur = cwd or str(vault)
    env, loop = {'HOME': str(Path.home()), 'PWD': cur}, {}

    def expand(token, values=env):
        return re.sub(r'\$(?:\{(\w+)\}|(\w+))', lambda m: values.get(m[1] or m[2], m[0]), token)

    def each(token):
        """The token with every value of the loops around it."""
        token = expand(token)
        names = [n for n in loop if expand(token, {n: ''}) != token]
        return [expand(token, dict(zip(names, values))) for values in itertools.product(*(loop[n] for n in names))]

    for seg in segments(cmd):
        seg = REDIRECT.sub(lambda m: m[1] or ' ', seg)
        try:
            words = shlex.split(seg, comments=True)
        except ValueError:
            words = seg.split()
        while words and words[0] in ('do', 'then', 'else', 'time', '{', '(', '!'):
            words = words[1:]
        while words and re.match(r'^\w+=', words[0]):
            name, value = words[0].split('=', 1)
            env[name] = expand(value)
            words = words[1:]
        if not words:
            continue
        if words[0] == 'cd' and len(words) > 1:
            cur = env['PWD'] = os.path.normpath(os.path.join(cur, os.path.expanduser(expand(words[1]))))
            continue
        if words[0] == 'for' and len(words) > 3 and words[2] == 'in':
            env.pop(words[1], None)
            loop[words[1]] = [v for w in words[3:] for v in each(w)]
            continue
        tool = os.path.basename(words[0])
        if tool not in READERS | SEARCHERS or (tool == 'sed' and any(w.startswith('-i') for w in words)):
            continue
        hits = searched if tool in SEARCHERS else opened
        for w in (v for word in words[1:] for v in each(word)):
            if w.startswith('-') or '$' in w or not EXT.search(w):
                continue
            full = os.path.normpath(os.path.join(cur, os.path.expanduser(w)))
            rel = os.path.relpath(full, vault)
            if '*' in w or '?' in w:
                if not rel.startswith('..'):
                    match = [f for f in files if fnmatch.fnmatch(f, rel)]
                    hits += match if len(match) <= FEW else []
            elif rel in fileset:
                hits.append(rel)
            elif is_outside(rel) and os.path.basename(full):
                outside.append(full.replace(str(Path.home()), '~'))
    opened = list(dict.fromkeys(opened))
    return opened, [f for f in dict.fromkeys(searched) if f not in opened], list(dict.fromkeys(outside))

def prompt_text(d):
    """The words the person typed, or None for tool results and system entries."""
    if d.get('type') != 'user' or d.get('isMeta') or d.get('isCompactSummary') or d.get('isSidechain'):
        return None
    c = (d.get('message') or {}).get('content')
    if isinstance(c, list):
        if any(x.get('type') == 'tool_result' for x in c if isinstance(x, dict)):
            return None
        c = ' '.join(x.get('text', '') for x in c if isinstance(x, dict) and x.get('type') == 'text')
    if not isinstance(c, str):
        return None
    c = re.sub(r'(?s)<(system-reminder|task-notification|pasted_content|side-sessions-event)[^>]*>.*?</\1[^>]*>', ' ', c)
    c = re.sub(r'\[Image[^\]]*\]', ' ', c).strip()
    if not c or c.startswith(('<', 'Base directory for this skill', 'Caveat:', 'This session is being continued')):
        return None
    return ' '.join(c.split())

def typed_skill(d):
    """(skill, arguments) when the person started a vault skill by typing /name, else None."""
    c = (d.get('message') or {}).get('content')
    if d.get('type') != 'user' or d.get('isMeta') or d.get('isSidechain') or not isinstance(c, str) or not c.startswith('<command-'):
        return None
    name = re.search(r'<command-name>/?([^<]+)</command-name>', c)
    if not name or f'.claude/skills/{name[1]}/SKILL.md' not in fileset:
        return None
    args = re.search(r'(?s)<command-args>(.*?)</command-args>', c)
    return name[1], ' '.join(args[1].split()) if args else ''

calls, results, usage, times = {}, {}, {}, []
order = []
prompts = []
asked = {}
cwds = {}
for line in transcript.open(errors='ignore'):
    try:
        d = json.loads(line)
    except ValueError:
        continue
    if d.get('isSidechain'):
        continue
    said = prompt_text(d)
    if said:
        prompts.append((d.get('timestamp', ''), said))
    typed = typed_skill(d)
    if typed:
        # No Skill tool call is logged for it, so record one here.
        ts, cid = d.get('timestamp', ''), f'typed-{len(order)}'
        prompts.append((ts, f'/{typed[0]} {typed[1]}'.strip()))
        calls[cid] = ('Skill', {'skill': typed[0]}, ts)
        order.append(cid)
        asked[cid] = len(prompts) - 1
        cwds[cid] = d.get('cwd') or str(vault)
    m = d.get('message') or {}
    if m.get('usage') and m.get('id'):
        usage[m['id']] = m['usage']
    if d.get('timestamp'):
        times.append(d['timestamp'])
    content = m.get('content')
    if not isinstance(content, list):
        continue
    for c in content:
        if c.get('type') == 'tool_use' and c['id'] not in calls:
            calls[c['id']] = (c['name'], c.get('input') or {}, d.get('timestamp', ''))
            order.append(c['id'])
            asked[c['id']] = len(prompts) - 1
            cwds[c['id']] = d.get('cwd') or str(vault)
        elif c.get('type') == 'tool_result':
            r = c.get('content')
            if isinstance(r, list):
                r = '\n'.join(x.get('text', '') for x in r if isinstance(x, dict) and x.get('type') == 'text')
            results[c.get('tool_use_id')] = r if isinstance(r, str) else ''

# Subagents keep their own logs next to the session log.
def agent_logs(log):
    return sorted((log.parent / log.stem / 'subagents').rglob('agent-*.jsonl'))

agents, agent_of, sub_usage = [], {}, {}
for log in agent_logs(transcript):
    try:
        meta = json.loads(log.with_name(log.stem + '.meta.json').read_text())
    except (OSError, ValueError):
        meta = {}
    agents.append((int(meta.get('spawnDepth') or 1), log, meta))
spawned = collections.defaultdict(list)
for _, log, meta in sorted(agents, key=lambda a: (a[0], a[1].name)):
    parent = asked.get(meta.get('toolUseId'), -1)
    label = meta.get('description') or meta.get('agentType') or 'без названия'
    spawned[parent].append(label)
    for line in log.open(errors='ignore'):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        m = d.get('message') or {}
        if m.get('usage') and m.get('id') and m['id'] not in usage:
            sub_usage[m['id']] = m['usage']
        content = m.get('content')
        if not isinstance(content, list):
            continue
        for c in content:
            if c.get('type') == 'tool_use' and c['id'] not in calls:
                calls[c['id']] = (c['name'], c.get('input') or {}, d.get('timestamp', ''))
                order.append(c['id'])
                asked[c['id']] = parent
                cwds[c['id']] = d.get('cwd') or str(vault)
                agent_of[c['id']] = label
            elif c.get('type') == 'tool_result':
                r = c.get('content')
                if isinstance(r, list):
                    r = '\n'.join(x.get('text', '') for x in r if isinstance(x, dict) and x.get('type') == 'text')
                results.setdefault(c.get('tool_use_id'), r if isinstance(r, str) else '')
order.sort(key=lambda cid: calls[cid][2])

def tok(chars):
    return round(chars / 3.5)
sub_file_tok = collections.Counter()
agent_files = collections.defaultdict(set)
other_chars = 0  # output of commands, searches and files outside the vault

events, skills = [], []
foreign = collections.OrderedDict()
by_prompt = collections.defaultdict(collections.OrderedDict)
by_prompt_out = collections.Counter()
for cid in order:
    name, inp, ts = calls[cid]
    out = results.get(cid, '')
    start = len(events)
    outside = []
    before = other_chars
    if name == 'Skill':
        skills.append(inp.get('skill', ''))
        events.append((ts, f".claude/skills/{inp.get('skill','')}/SKILL.md", 'Skill', 'Запуск скилла', 0))
    elif name in ('Read', 'Edit', 'Write'):
        full = str(inp.get('file_path', ''))
        p = os.path.relpath(full, vault) if full else ''
        if p in fileset:
            how = 'Строки с %s, %s' % (inp.get('offset'), inp.get('limit') or 'до конца') if inp.get('offset') else 'Файл целиком'
            events.append((ts, p, name, how if name == 'Read' else 'Изменение', tok(len(out)) if name == 'Read' else 0))
        elif name == 'Read':
            other_chars += len(out)
            if is_outside(p):
                outside = [full.replace(str(Path.home()), '~')]
    elif name == 'WebFetch':
        outside = [inp.get('url', '')]
    elif name == 'Bash':
        hit, searched, outside = reads_in(inp.get('command', ''), cwds.get(cid))
        named = len(hit) + len(searched) + len(outside)
        other_chars += len(out) * (1 - len(hit) / max(1, named))
        for p in hit:
            events.append((ts, p, 'команда', inp.get('description', ''), tok(len(out) / named)))
    elif name in ('Grep', 'Glob'):
        other_chars += len(out)
    for o in outside:
        # Temporary and service files are the agent's own scratch, not a source.
        if o.startswith(('/private/tmp/', '/tmp/', '/var/', '~/.claude/')):
            continue
        foreign[o] = foreign.get(o, 0) + 1
        by_prompt_out[asked[cid]] += 1
    for e in events[start:]:
        if e[2] in ('Read', 'команда', 'Skill') and e[1] in fileset:
            by_prompt[asked[cid]][e[1]] = by_prompt[asked[cid]].get(e[1], 0) + (e[4] or 0)
    if cid in agent_of:
        other_chars = before  # it never entered the main conversation
        for i in range(start, len(events)):
            ts, p, how, note, t = events[i]
            sub_file_tok[p] += t or 0
            agent_files[cid].add(p)
            events[i] = (ts, p, how, f'субагент «{agent_of[cid]}»: {note}', t)

def local(ts):
    try:
        return datetime.datetime.fromisoformat(ts.replace('Z', '+00:00')).astimezone().strftime('%d.%m %H:%M')
    except ValueError:
        return ''

reads = [e for e in events if e[2] in ('Read', 'команда', 'Skill')]
per = collections.OrderedDict()
for ts, p, how, note, t in reads:
    if p not in fileset:
        continue
    per.setdefault(p, []).append((ts, how, note, t or 0))

# Files the started skills name in "## Load".
required = {}
if reads:
    for f in ('AGENTS.md', 'PROJECT_MAP.md'):
        if f in fileset:
            required[f] = 'Требуется по AGENTS.md'
for s in dict.fromkeys(skills):
    sk = f'.claude/skills/{s}/SKILL.md'
    if sk not in fileset:
        continue
    text = (vault / sk).read_text(errors='ignore')
    block = re.search(r'(?ms)^## Load\b(.*?)(?=^## |\Z)', text)
    if not block:
        continue
    for line in block.group(1).split('\n'):
        if re.search(r'if (needed|useful|populated)', line, re.I):
            continue
        for p in links_in(line, os.path.dirname(sk)):
            required.setdefault(p, f'Указан в разделе ## Load скилла {s}')
# CLAUDE.md pulls these in by itself, so they count as read.
auto = set()
if 'CLAUDE.md' in fileset:
    for ref in re.findall(r'(?m)^@(\S+\.md)', (vault / 'CLAUDE.md').read_text()):
        auto.add(ref)
missed = [p for p in required if p not in per and p not in auto]

# Which earlier-read file links to this one.
seen, came = [], {}
cache = {}
def refs(f):
    if f not in cache:
        t = (vault / f).read_text(errors='ignore') if (vault / f).exists() else ''
        found = links_in(t, os.path.dirname(f))
        # A skill is called by its name, so a mention of the name is a link too.
        found |= {s for s in files if s.endswith('/SKILL.md') and s.split('/')[-2] in t}
        cache[f] = found - {f}
    return cache[f]
for p in per:
    src = next((s for s in reversed(seen) if p in refs(s)), None)
    if not src:
        src = next((a for a in auto if p in refs(a)), None)
    came[p] = src
    seen.append(p)

tot = collections.Counter()
for u in usage.values():
    for k in ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'):
        tot[k] += u.get(k, 0) or 0
sub = collections.Counter()
for u in sub_usage.values():
    for k_ in ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'):
        sub[k_] += u.get(k_, 0) or 0
sub_fresh = sub['input_tokens'] + sub['output_tokens'] + sub['cache_creation_input_tokens']
fresh = tot['input_tokens'] + tot['output_tokens'] + tot['cache_creation_input_tokens'] + sub_fresh
repeats = {p: v for p, v in per.items() if len(v) > 1}
file_tok = {p: sum(x[3] for x in v) for p, v in per.items()}
def k(n):
    return f'{n/1_000_000:.1f}M' if n >= 1_000_000 else f'{n/1000:.1f}k' if n >= 1000 else str(n)
def approx(n):
    return '~' + k(n) if n else '—'
def esc(s):
    return html.escape(str(s))
def status(p):
    if p in missed:
        return 'm'
    return 'o' if p in per or p in auto else 'n'
def why(p):
    if p in required:
        return required[p]
    if came.get(p):
        return 'Ссылка из файла ' + came[p]
    return 'В прочитанных файлах ссылок на него нет'
def kind(p):
    return 'o' if p in required or came.get(p) else 'x'

extra = [p for p in per if kind(p) == 'x']
top = max(file_tok, key=file_tok.get) if file_tok else None
summary = []
summary.append(f'Не прочитано обязательных файлов: {len(missed)}' + (f' ({", ".join(missed[:3])})' if missed else ''))
summary.append(f'Открыто файлов без ссылок на них: {len(extra)}')
if top:
    summary.append(f'Самый затратный файл: {top}, ~{k(file_tok[top])}')
if not skills:
    summary.append('Скиллы не запускались, обязательные файлы не проверялись')

def folder_of(p):
    parts = p.split('/')
    if len(parts) == 1:
        return 'Корневая папка'
    if len(subfolders[parts[0]]) > 1 or parts[0] == '.claude':
        return '/'.join(parts[:2]) if len(parts) > 2 else parts[0] + ' (файлы)'
    return parts[0]
subfolders = collections.defaultdict(set)
for f in files:
    if f.count('/') > 1:
        subfolders[f.split('/')[0]].add(f.split('/')[1])
folders = collections.defaultdict(list)
for f in files:
    folders[folder_of(f)].append(f)
# Exact token counts from the log, by kind. The log has no counts per file.
# Cache reads are some 98% of all tokens, so they stay out of the ring to keep the rest visible.
PARTS = [('cache_creation_input_tokens', 'var(--ac)', 'Записано в кэш'), ('output_tokens', 'var(--pu)', 'Ответы модели'),
         ('input_tokens', 'var(--wa)', 'Входные данные без кэша')]
values = {key: tot[key] for key, _, _ in PARTS}
if sub_fresh:
    PARTS.append(('agents', 'var(--ok)', 'Субагенты'))
    values['agents'] = sub_fresh
def full(n):
    return f'{n:,}'.replace(',', ' ')
def percent(n):
    share = n * 100 / (fresh or 1)
    return '<1%' if 0 < share < 1 else f'{share:.0f}%'
at, stops = 0, []
for key, colour, _ in PARTS:
    end = at + values[key] * 100 / (fresh or 1)
    stops.append(f'{colour} {at:.3f}% {end:.3f}%')
    at = end
keys = ''.join(f'<div><span class="sq" style="background:{colour}"></span> {name}: {percent(values[key])} · {full(values[key])}</div>' for key, colour, name in PARTS)
spent = (f'<div class="card"><h2>Расход токенов</h2><div class="pie"><div class="ring" role="img" aria-label="Новые токены по видам" '
         f'style="background:conic-gradient({",".join(stops)})"><b>{k(fresh)}</b></div><div>{keys}</div></div>'
         f'<div class="mu">Дополнительно прочитано из кэша повторно: {full(tot["cache_read_input_tokens"] + sub["cache_read_input_tokens"])}.</div></div>')

# Where the new tokens went. Only the total and the answers are exact, the rest comes from text size.
def size_tok(f):
    return tok(len((vault / f).read_text(errors='ignore'))) if (vault / f).is_file() else 0
# Rules: what loads by itself, skills, and any folder named like rules. The rest is knowledge.
def is_rule(p):
    parts = p.split('/')
    return (p in auto or p in ('CLAUDE.md', 'AGENTS.md', 'PROJECT_MAP.md') or parts[0] == '.claude'
            or any(x.lower() == 'system' or 'rules' in x.lower() for x in parts[:-1]))
used = collections.Counter()
for p, t in file_tok.items():
    t -= sub_file_tok[p]
    used['extra' if kind(p) == 'x' else 'rules' if is_rule(p) else 'notes'] += t
# Loaded by the app itself, so they are not among the reads.
loaded = (auto | {'CLAUDE.md'}) if reads else set()
loaded |= {f'.claude/skills/{s}/SKILL.md' for s in skills}
used['rules'] += sum(size_tok(f) for f in loaded if f in fileset)
used['code'] = tok(other_chars)
used['answers'] = tot['output_tokens']
used['agents'] = sub_fresh
used['rest'] = max(0, fresh - sum(used.values()))
PARTS = [('rules', 'var(--ac)', 'Правила и карты'), ('notes', '#ff6fae', 'Знания'), ('code', 'var(--ok)', 'Код и тесты'),
         ('answers', 'var(--pu)', 'Ответы модели'), ('extra', 'var(--wa)', 'Файлы без ссылок'), ('rest', 'var(--no)', 'Прочее')]
if sub_fresh:
    PARTS.insert(-1, ('agents', '#4ee0d6', 'Субагенты'))
base = sum(used.values()) or 1
exact = {key: used[key] * 100 / base for key, _, _ in PARTS}
share = {key: int(v) for key, v in exact.items()}
for key in sorted(exact, key=lambda x: share[x] - exact[x])[:100 - sum(share.values()) if fresh else 0]:
    share[key] += 1
at, stops = 0, []
for key, colour, _ in PARTS:
    stops.append(f'{colour} {at:.2f}% {at + exact[key]:.2f}%')
    at += exact[key]
keys = ''.join(f'<div><span class="sq" style="background:{colour}"></span> {name} — {share[key]}%</div>' for key, colour, name in PARTS)
themes = (f'<div class="card"><h2>Распределение по темам (оценка)</h2><div class="pie"><div class="ring" role="img" aria-label="Доли новых токенов" '
         f'style="background:conic-gradient({",".join(stops)})"><b>{k(fresh)}</b></div><div>{keys}</div></div>'
         '<div class="mu">Доли рассчитаны приблизительно по объёму текста. Точные значения: общее число новых токенов и ответы модели.</div></div>')

def square(p):
    s = status(p)
    if s == 'o' and p in per and kind(p) == 'x':
        s = 'x'
    return f'<span class="sq {s}" title="{esc(p)}"></span>'
vault_map = ''.join(
    f'<div class="row" style="grid-template-columns:170px minmax(0,1fr) 80px"><span>{esc(n)}</span><span>{"".join(map(square, v))}</span>'
    f'<span>{sum(1 for x in v if x in per or x in auto)} из {len(v)}</span></div>' for n, v in sorted(folders.items()))

# Route graph: files in reading order, ten to a row.
nodes = list(per)[:60]
pos = {p: (70 + (i % 5) * 150, 40 + (i // 5) * 90) for i, p in enumerate(nodes)}
height = 110 + max(0, (len(nodes) - 1) // 5) * 90
graph = f'<svg viewBox="0 0 740 {height}" role="img" aria-label="Связи между файлами">'
for p in nodes:
    s = came.get(p)
    if s in pos:
        graph += f'<line data-a="{nodes.index(s)}" data-b="{nodes.index(p)}" x1="{pos[s][0]}" y1="{pos[s][1]}" x2="{pos[p][0]}" y2="{pos[p][1]}" stroke="var(--no)" stroke-width="1.5"/>'
for i, p in enumerate(nodes):
    x, y = pos[p]
    r = 7 + min(10, file_tok[p] // 800)
    colour = 'wa' if kind(p) == 'x' else 'pu' if p.endswith('SKILL.md') else 'ok'
    label = p.split('/')[-2] if p.endswith('SKILL.md') else Path(p).stem
    graph += f'<g data-i="{i}"><circle cx="{x}" cy="{y}" r="{r}" fill="var(--{colour})"><title>{esc(p)}</title></circle><text x="{x}" y="{y+r+14}">{i+1}. {esc(label if len(label) <= 20 else label[:19] + "…")}</text></g>'
graph += '</svg>'

tags = {'o': ('ok', 'По ссылке'), 'x': ('wa', 'Без ссылки'), 'm': ('er', 'Не прочитан')}
def tag(s):
    return f'<span class="tag {tags[s][0]}">{tags[s][1]}</span>'
by_subagent = set().union(*agent_files.values())
def name_and_folder(p):
    parts = p.split('/')
    if p.startswith('.claude/skills/'):
        return '/'.join(parts[2:]), '.claude/skills'
    return parts[-1], '/'.join(parts[:-1]) or 'Корневая папка'
def file_row(p, count, tokens, status_key, inside):
    name, folder = name_and_folder(p)
    mark = ' <span class="tag mu">субагент</span>' if p in by_subagent else ''
    return (f'<details class="line" data-f="{esc(p.lower())}"><summary class="t-files"><span>{esc(name)}{mark}</span><span class="mu">{esc(folder)}</span>'
            f'<span class="num">{count}</span><span class="num">{tokens}</span><span>{tag(status_key)}</span></summary><div class="inside mu">{inside}</div></details>')
details = ''
for p, v in sorted(per.items(), key=lambda kv: -file_tok[kv[0]]):
    rows = ''.join(f'<div>{local(ts)} · { {"Read": "Чтение", "команда": "Команда", "Skill": "Скилл"}.get(how, how) } · {esc(note)} · {approx(t)}</div>' for ts, how, note, t in v)
    details += file_row(p, len(v), approx(file_tok[p]), kind(p), f'<div>Основание: {esc(why(p))}</div>{rows}')
for p in missed:
    details += file_row(p, 0, '—', 'm', f'<div>Основание: {esc(required[p])}</div>')
if details:
    details = '<div class="t-files th"><span>Файл</span><span>Папка</span><span class="num">Обращений</span><span class="num">Токены</span><span>Статус</span></div>' + details

first_tool = next((e[1] for e in reads), None)
commits = [calls[c][1].get('command', '') for c in order if calls[c][0] == 'Bash' and re.search(r'\bgit\b[^\n;&|]*\b(commit|push|merge)\b', calls[c][1].get('command', ''))]
edits = sum(1 for c in order if calls[c][0] in ('Edit', 'Write'))
checks = [('PROJECT_MAP.md загружен в начале сессии', 'да' if 'PROJECT_MAP.md' in auto or 'PROJECT_MAP.md' in per else 'нет')] if 'PROJECT_MAP.md' in fileset else []
checks += [('Запущено субагентов', str(len(agents))),
          ('Изменения файлов (без учёта команд)', str(edits)),
          ('Команды Git: commit, push, merge', str(len(commits)))]
# Claude Code writes the price of the chat into the log now and then; the last record wins.
cost = None
for line in transcript.open(errors='ignore'):
    if '"cost-state"' in line:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get('type') == 'cost-state':
            cost = d
def money(x):
    return f'${x:,.2f}'.replace(',', ' ')
def row(a, b):
    return f'<div class="row" style="grid-template-columns:minmax(0,1fr) 100px"><span>{esc(a)}</span><span>{esc(b)}</span></div>'
def split_rows(pairs, show):
    # label, amount and its share of the whole list
    whole = sum(v for _, v in pairs) or 1
    out = ''
    for name, v in pairs:
        share = v * 100 / whole
        text = '<1%' if 0 < share < 1 else f'{share:.0f}%'
        out += (f'<div class="share"><span>{esc(name)}</span><i><u style="width:{share:.1f}%"></u></i>'
                f'<span class="num">{show(v)}</span><span class="num mu">{text}</span></div>')
    return out
if cost:
    body = f'<div class="share"><span>Всего</span><span></span><span class="num">{money(cost.get("totalCostUSD") or 0)}</span><span></span></div>'
    body += split_rows([(m, u.get('costUSD') or 0) for m, u in (cost.get('modelUsage') or {}).items()], money)
    body += '<div class="mu">Расчёт по ценам API из лога чата. При подписке эта сумма отдельно не списывается. Может отставать от чата.</div>'
else:
    body = '<div class="mu">В логе этого чата стоимости пока нет.</div>'
price = f'<div class="card"><h2>Стоимость по API-ценам</h2>{body}</div>'

# Routines: what this chat scheduled, and the routines saved on this computer. Cloud ones are not in any local file.
ROUTINE = {'ScheduleWakeup': 'Отложенный запуск в этом чате', 'CronCreate': 'Создано расписание', 'CronDelete': 'Удалено расписание',
           'RemoteTrigger': 'Обращение к облачным рутинам', 'mcp__scheduled-tasks__create_scheduled_task': 'Создана рутина',
           'mcp__scheduled-tasks__update_scheduled_task': 'Изменена рутина', 'mcp__scheduled-tasks__delete_scheduled_task': 'Удалена рутина',
           'mcp__scheduled-tasks__run_scheduled_task': 'Рутина запущена вручную'}
touched = collections.defaultdict(collections.Counter)  # routine: what this chat did with it
for cid in order:
    if calls[cid][0] in ROUTINE:
        tool, inp = calls[cid][:2]
        which = inp.get('taskId') or inp.get('trigger_id') or inp.get('id') or inp.get('cron') or inp.get('reason') or 'без названия'
        touched[str(which)[:120]][ROUTINE[tool]] += 1
config = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude')
saved = []
for f in sorted((config / 'scheduled-tasks').glob('*/SKILL.md')):
    about = re.search(r'(?m)^description:\s*(.+)$', f.read_text(errors='ignore')[:2000])
    saved.append((f.parent.name, about.group(1).strip().strip('"') if about else 'Без описания'))
body = ''.join(f'<div class="item"><b>{esc(name)}</b><div class="mu">'
               + esc(', '.join(f'{a} ×{n}' if n > 1 else a for a, n in done.items())) + '</div></div>' for name, done in touched.items())
body = body or '<div class="mu">Рутины не создавались и не запускались.</div>'
routines = f'<div class="card"><h2>В этом чате: {len(touched)}</h2>{body}</div>'
body = ''.join(f'<div class="item"><b>{esc(name)}</b><div class="mu">{esc(about)}</div></div>' for name, about in saved) or '<div class="mu">Сохранённых рутин нет.</div>'
routines += f'<div class="card"><h2>Сохранены на компьютере: {len(saved)}</h2>{body}<div class="mu">Облачные рутины здесь не видны.</div></div>'
# Connectors are logged by id; their readable name is in the instructions the app adds to the chat.
server_names = {}
for log in transcript.parent.glob('*.jsonl'):
    with log.open(errors='ignore') as fh:
        for line in fh:
            if 'mcp_instructions_delta' in line:
                for sid_, name in re.findall(r'## ([\w-]+)\\nThis connector is named \\"(.+?)\\"', line):
                    server_names[sid_] = name
mcp = collections.defaultdict(lambda: [collections.Counter(), 0])  # server: [tool calls, characters returned]
for cid, c in calls.items():
    if c[0].startswith('mcp__'):
        server, _, tool = c[0][5:].partition('__')
        mcp[server][0][tool] += 1
        mcp[server][1] += len(results.get(cid, ''))
def bar_row(name, n, whole, extra):
    return (f'<span>{esc(name)}</span><i><u style="width:{n * 100 / (whole or 1):.1f}%"></u></i>'
            f'<span class="num">{n}</span><span class="num mu">{extra}</span>')
# Servers the app itself brings are listed apart from the ones connected to outside services.
def is_built_in(server):
    return server.startswith('ccd_') or server in ('visualize', 'terminal', 'mcp-registry', 'Claude_Browser', 'Claude_Code_iOS_Simulator')
all_calls = sum(sum(tools.values()) for tools, _ in mcp.values())
mcp_html = ''
for title, built_in in (('Подключения', False), ('Служебные приложения Claude', True)):
    body = ''
    for server, (tools, chars) in sorted(mcp.items(), key=lambda kv: -sum(kv[1][0].values())):
        if is_built_in(server) != built_in:
            continue
        name = server_names.get(server) or (server[:8] if re.fullmatch(r'[0-9a-f-]{36}', server) else server.replace('_', ' '))
        n = sum(tools.values())
        inner = ''.join(f'<div class="share">{bar_row(t, m, n, "")}</div>' for t, m in tools.most_common())
        body += (f'<details class="line"><summary class="share">{bar_row(name, n, all_calls, f"~{round(chars / 3500, 1)}k" if chars >= 175 else "<0.1k")}</summary>'
                 f'<div class="inside mu">{inner}</div></details>')
    if body:
        head = '<div class="share th"><span>Сервер</span><span></span><span class="num">Вызовов</span><span class="num">Токены</span></div>'
        mcp_html += f'<div class="card"><h2>{title}</h2>{head}{body}</div>'
if mcp_html:
    mcp_html += '<p class="intro">Токены оценены по тексту ответов. Снимки экрана и параметры вызовов не входят.</p>'
    mcp_html = (f'<div class="stats"><div class="stat"><span class="mu">Вызовов</span><b>{all_calls}</b></div>'
                f'<div class="stat"><span class="mu">Серверов</span><b>{len(mcp)}</b></div></div>') + mcp_html
else:
    mcp_html = '<div class="card"><div class="mu">MCP в этом чате не вызывались.</div></div>'
kinds = [('input_tokens', 'Входные без кэша'), ('output_tokens', 'Ответы модели'), ('cache_creation_input_tokens', 'Записано в кэш'),
         ('cache_read_input_tokens', 'Прочитано из кэша')]
used_tok = collections.Counter()
for u in list(usage.values()) + list(sub_usage.values()):
    for key, _ in kinds:
        used_tok[key] += u.get(key, 0) or 0
api_html = f'<div class="card"><h2>Токены этого чата</h2>{split_rows([(name, used_tok[key]) for key, name in kinds], lambda v: f"{v:,}".replace(",", " "))}</div>'
# Organization spend from the Claude API. It runs only when the reader has put their own Admin API key
# in this file. The key goes to api.anthropic.com and nowhere else, and it is never written to the report.
KEY_FILE = Path.home() / '.config' / 'vault-report' / 'admin-key'

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # a redirect would carry the key to another address

def api_pages(key, path, params):
    out, page = [], None
    for _ in range(10):
        query = urllib.parse.urlencode(params + ([('page', page)] if page else []))
        request = urllib.request.Request(f'https://api.anthropic.com/v1/organizations/{path}?{query}',
                                         headers={'x-api-key': key, 'anthropic-version': '2026-10-21'})
        with urllib.request.build_opener(NoRedirect).open(request, timeout=8) as response:
            body = json.load(response)
        out += body.get('data') or []
        page = body.get('next_page')
        if not page:
            break
    return out

def org_data(key):
    # The report is rebuilt after every reply, so keep the answers for ten minutes.
    cache = KEY_FILE.with_name('cache.json')
    mark = hashlib.sha256(key.encode()).hexdigest()[:16]
    try:
        old = json.loads(cache.read_text())
        if old['mark'] == mark and time.time() - old['at'] < 600:
            return old
    except (OSError, ValueError, KeyError):
        pass
    since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=29)).strftime('%Y-%m-%dT00:00:00Z')
    data = {'mark': mark, 'at': time.time(), 'errors': []}
    for name, path, params in [
            ('cost', 'cost_report', [('starting_at', since), ('group_by[]', 'description'), ('limit', 31)]),
            ('usage', 'usage_report/messages', [('starting_at', since), ('bucket_width', '1d'), ('group_by[]', 'model'), ('limit', 31)]),
            ('limits', 'rate_limits', [])]:
        try:
            data[name] = api_pages(key, path, params)
        except urllib.error.HTTPError as e:
            data['errors'].append(f'{path}: ошибка {e.code}')
        except (OSError, ValueError) as e:
            data['errors'].append(f'{path}: нет ответа ({type(e).__name__})')
    if not data['errors']:
        try:
            cache.touch(mode=0o600)
            cache.write_text(json.dumps(data))
        except OSError:
            pass
    return data

def table(title, rows, note=''):
    body = ''.join(row(a, b) for a, b in rows) or '<div class="mu">Данных нет.</div>'
    note = f'<div class="mu">{note}</div>' if note else ''
    return f'<div class="card"><h2>{title}</h2>{body}{note}</div>'

def org_blocks():
    try:
        key = KEY_FILE.read_text().strip()
    except OSError:
        key = ''
    if not key:
        return ('<details class="card slim"><summary>Расход по Admin-ключу: не подключён. Как подключить</summary>'
                '<div class="mu">Нужен Admin API key (sk-ant-admin…) организации Claude Console. Команда создаст файл и откроет его:</div>'
                '<pre><code>mkdir -p ~/.config/vault-report &amp;&amp; touch ~/.config/vault-report/admin-key &amp;&amp; '
                'chmod 600 ~/.config/vault-report/admin-key &amp;&amp; open -e ~/.config/vault-report/admin-key</code></pre>'
                '<div class="mu">Вставьте ключ одной строкой и сохраните. Ключ управляет всей организацией: не передавайте его '
                'и не присылайте в чат.</div></details>')
    if not re.fullmatch(r'sk-ant-admin[\w-]+', key):
        return ('<div class="card"><h2>Расход организации по API</h2><div class="mu">В файле admin-key не Admin API key: '
                'он начинается с sk-ant-admin. Обычный ключ расходы не читает, поэтому никуда не отправлен.</div></div>')
    data = org_data(key)
    days, kinds_, models = collections.Counter(), collections.Counter(), collections.Counter()
    names = {'uncached_input_tokens': 'Входные без кэша', 'output_tokens': 'Ответы модели', 'cache_read_input_tokens': 'Чтение из кэша',
             'cache_creation.ephemeral_5m_input_tokens': 'Запись в кэш, 5 минут',
             'cache_creation.ephemeral_1h_input_tokens': 'Запись в кэш, 1 час'}
    other = {'web_search': 'Поиск в интернете', 'code_execution': 'Выполнение кода', 'session_usage': 'Время сессий'}
    for bucket in data.get('cost') or []:
        for r in bucket.get('results') or []:
            usd = float(r.get('amount') or 0) / 100  # the API answers in cents
            days[bucket.get('starting_at', '')[:10]] += usd
            kinds_[names.get(r.get('token_type')) or other.get(r.get('cost_type')) or 'Прочее'] += usd
            models[r.get('model') or 'Без модели'] += usd
    tokens = collections.defaultdict(collections.Counter)
    for bucket in data.get('usage') or []:
        for r in bucket.get('results') or []:
            made = r.get('cache_creation') or {}
            t = tokens[r.get('model') or 'Без модели']
            t['in'] += r.get('uncached_input_tokens') or 0
            t['out'] += r.get('output_tokens') or 0
            t['write'] += sum(made.get(x) or 0 for x in ('ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens'))
            t['read'] += r.get('cache_read_input_tokens') or 0
    out = ''
    if data['errors']:
        out += table('Расход организации по API', [], esc('. '.join(data['errors'])) + '. 401 или 403 значит, что ключ не подошёл.')
    if 'cost' in data:
        out += (f'<div class="card"><h2>Расход организации за 30 дней</h2>{row("Всего", money(sum(days.values())))}'
                f'{split_rows([(a, v) for a, v in kinds_.most_common() if v], money)}<div class="mu">Из Claude API. Текущий день может быть неполным.</div></div>')
        out += f'<div class="card"><h2>По моделям</h2>{split_rows([(a, v) for a, v in models.most_common() if v], money)}</div>'
        out += f'<div class="card"><h2>По дням</h2>{split_rows([(d, v) for d, v in sorted(days.items(), reverse=True) if v], money)}</div>'
    for model, t in sorted(tokens.items()):
        parts = [('Входные без кэша', t['in']), ('Ответы модели', t['out']), ('Запись в кэш', t['write']), ('Чтение из кэша', t['read'])]
        out += f'<div class="card"><h2>Токены: {esc(model)}</h2>{split_rows(parts, full)}<div class="mu">За 30 дней.</div></div>'
    kind_names = {'requests_per_minute': 'запросов в минуту', 'input_tokens_per_minute': 'входных токенов в минуту',
                  'output_tokens_per_minute': 'выходных токенов в минуту'}
    limits = [(f"{(e.get('group') or {}).get('display_name')}: {kind_names.get(x.get('type'), x.get('type'))}", full(x.get('value') or 0))
              for e in data.get('limits') or [] if (e.get('group') or {}).get('type') == 'model_group' for x in e.get('limits') or []]
    if 'limits' in data:
        out += table('Лимиты', limits)
    return out

org_html = org_blocks()
order_html = ''.join(f'<div class="row" style="grid-template-columns:minmax(0,1fr) 100px"><span>{esc(a)}</span><span>{esc(b)}</span></div>' for a, b in checks)

# "Never opened" across the sessions still on disk.
everywhere = set(auto)
grepped = set()  # only searched inside
logs = list(transcript.parent.glob('*.jsonl'))
ran = set(skills)
for log in logs:
    with log.open(errors='ignore') as fh:
        for line in fh:
            if '"tool_use"' not in line and '<command-name>' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            typed = typed_skill(d)
            if typed:
                ran.add(typed[0])
                everywhere.add(f'.claude/skills/{typed[0]}/SKILL.md')
                continue
            for c in (d.get('message') or {}).get('content') or []:
                if not isinstance(c, dict) or c.get('type') != 'tool_use':
                    continue
                inp = c.get('input') or {}
                if c.get('name') == 'Read':
                    everywhere.add(os.path.relpath(str(inp.get('file_path', vault)), vault))
                elif c.get('name') == 'Skill':
                    ran.add(inp.get('skill', ''))
                    everywhere.add(f".claude/skills/{inp.get('skill', '')}/SKILL.md")
                elif c.get('name') == 'Bash':
                    hit, searched, _ = reads_in(inp.get('command', ''), d.get('cwd'))
                    everywhere.update(hit)
                    grepped.update(searched)
for log in (a for main_log in logs for a in agent_logs(main_log)):
    with log.open(errors='ignore') as fh:
        for line in fh:
            if '"tool_use"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            for c in (d.get('message') or {}).get('content') or []:
                if not isinstance(c, dict) or c.get('type') != 'tool_use':
                    continue
                inp = c.get('input') or {}
                if c.get('name') == 'Read':
                    everywhere.add(os.path.relpath(str(inp.get('file_path', vault)), vault))
                elif c.get('name') == 'Skill':
                    ran.add(inp.get('skill', ''))
                    everywhere.add(f".claude/skills/{inp.get('skill', '')}/SKILL.md")
                elif c.get('name') == 'Bash':
                    hit, searched, _ = reads_in(inp.get('command', ''), d.get('cwd'))
                    everywhere.update(hit)
                    grepped.update(searched)
dead = [f for f in files if f not in everywhere]

linked = set()
texts = {f: (vault / f).read_text(errors='ignore') for f in files}
for f in files:
    linked |= refs(f)
linked |= {'CLAUDE.md'}
orphans = [f for f in dead if f not in linked]
CATALOGS = {'CLAUDE.md', 'AGENTS.md', 'PROJECT_MAP.md', 'system/standards_map.md', 'wiki/index.md'}

def load_of(skill):
    sk = f'.claude/skills/{skill}/SKILL.md'
    if sk not in fileset:
        return set()
    block = re.search(r'(?ms)^## Load\b(.*?)(?=^## |\Z)', texts[sk])
    found = set()
    for line in (block.group(1).split('\n') if block else []):
        if not re.search(r'if (needed|useful|populated)', line, re.I):
            found |= links_in(line, os.path.dirname(sk))
    return found

all_skills = [f.split('/')[-2] for f in files if f.startswith('.claude/skills/') and f.endswith('/SKILL.md')]
loads = {n: load_of(n) for n in all_skills}
short = lambda f: f.split('/')[-2] if f.endswith('/SKILL.md') else f.split('/')[-1]

def reason(f):
    """(group, why) for a file no saved session opened."""
    must = [n for n in all_skills if n in ran and f in loads[n]]
    if must:
        return 'miss', f'Скилл {must[0]} запускался, файл указан в его разделе ## Load'
    if f in grepped:
        return 'grep', 'Искали внутри файла, но не открывали'
    if f not in linked:
        return 'orphan', 'Ссылок из других файлов нет, поэтому файл сложно найти'
    own = next((n for n in all_skills if f.startswith(f'.claude/skills/{n}/')), None)
    if own and own not in ran:
        return 'skip', f'Скилл {own} не запускался'
    # Only notes opened in this session count. Catalogs and change logs name everything,
    # so a link from them is not a reason to read.
    near = [g for g in per if g not in CATALOGS and not g.endswith('/SKILL.md')
            and len(refs(g)) <= 15 and not re.search(r'(?i)(index|changelog|log|hot)\.md$', g) and f in refs(g)]
    if near:
        return 'maybe', short(near[0])
    later = [n for n in all_skills if f in loads[n] and n not in ran]
    if later:
        return 'skip', f'Нужен скиллу {later[0]}, который не запускался'
    if 'prompts' in f.split('/')[:-1]:
        return 'skip', 'Шаблон запроса для ручной вставки'
    return 'skip', 'Читается только по соответствующей теме'

GROUPS = [('miss', 'er', 'Обязательные', 'Требовались по правилам'),
          ('maybe', 'wa', 'Требуют проверки', 'Есть ссылка из открытой заметки'),
          ('grep', 'ac', 'Только поиск', 'Искали внутри, но не открывали'),
          ('orphan', 'pu', 'Без ссылок', 'На файл нет ссылок'),
          ('skip', 'mu', 'Не требовались', 'Оснований для чтения не было')]
grouped = collections.defaultdict(list)
for f in dead:
    g, why_text = reason(f)
    grouped[g].append((f, why_text))
# One summary block: the total, its share of the vault and the reasons. A press on a reason explains it.
MEANING = {'maybe': 'Есть ссылка из заметки, открытой в этой сессии'}
first = next((g for g, *_ in GROUPS if grouped[g]), None)
tiles = ''.join(f'<button style="border-top-color:var(--{c})" aria-pressed="{"true" if g == first else "false"}" data-about="{esc(t)} — {esc(MEANING.get(g, hint).lower())}.">'
                f'<b style="color:var(--{c})">{len(grouped[g])}</b><span>{t}</span></button>' for g, c, t, hint in GROUPS)
about = next((f'{t} — {MEANING.get(g, hint).lower()}.' for g, c, t, hint in GROUPS if g == first), '')
dead_html = (f'<div class="card sum"><div class="head"><b>{len(dead)}</b><span class="mu">из {len(files)} не открывались · сессий: {len(logs)}</span></div>'
             f'<div class="meter"><u style="width:{len(dead) * 100 / (len(files) or 1):.1f}%"></u></div><div class="tiles">{tiles}</div>'
             f'<div class="mu" id="about" aria-live="polite">{esc(about)}</div></div>')
# One block per group, split by folder, so a long list stays readable.
def place(f):
    parts = f.split('/')
    if f.startswith('.claude/skills/'):
        return '.claude/skills', '/'.join(parts[2:])
    return '/'.join(parts[:-1]) or 'Корневая папка', parts[-1]
for g, c, t, hint in GROUPS:
    if not grouped[g]:
        continue
    head = 'Где есть ссылка' if g == 'maybe' else 'Причина'
    dirs = collections.defaultdict(list)
    for f, w in grouped[g]:
        folder, name = place(f)
        dirs[folder].append((name, w))
    body = ''.join(
        f'<details class="dir"{" open" if g == "miss" else ""}><summary>{esc(folder)} <span class="mu">· {len(v)}</span></summary>'
        f'<div class="pair mu"><span>Файл</span><span>{head}</span></div>'
        + ''.join(f'<div class="pair"><span>{esc(name)}</span><span class="mu">{esc(w)}</span></div>' for name, w in sorted(v))
        + '</details>'
        for folder, v in sorted(dirs.items(), key=lambda kv: (-len(kv[1]), kv[0])))
    is_open = '' if g == 'skip' else ' open'
    dead_html += f'<details class="card"{is_open}><summary style="color:var(--{c})"><b>{t}: {len(grouped[g])}</b></summary>{body}</details>'

# 3: what was opened for each request.
req_html = ''
def said_html(said):
    if len(said) <= 280 and said.count('\n') < 4:
        return f'<div class="said">{esc(said)}</div>'
    return (f'<div class="said clip">{esc(said)}</div>'
            '<button class="more" onclick="this.textContent=this.previousElementSibling.classList.toggle(\'clip\')?\'Показать весь запрос\':\'Свернуть\'">Показать весь запрос</button>')

for i, (ts, said) in enumerate(prompts):
    got = by_prompt.get(i, {})
    n_out = by_prompt_out.get(i, 0)
    brief = said if len(said) <= 70 else said[:70] + '…'
    body = ''.join(f'<div class="got"><code>{esc(p)}</code><span class="num">{approx(t)}</span><span>{tag(kind(p))}</span></div>' for p, t in got.items())
    if n_out:
        body += f'<div>Внешних источников: {n_out}</div>'
    if spawned.get(i):
        body += f'<div>Субагенты: {esc("; ".join(spawned[i]))}</div>'
    req_html += (f'<details class="line"><summary class="t-req"><span class="num">{i + 1}</span><span class="mu">{local(ts)}</span><span class="one">{esc(brief)}</span>'
                 f'<span class="num {"ok" if got else "mu"}">{len(got)}</span></summary><div class="inside mu">{said_html(said)}{body}</div></details>')
if req_html:
    req_html = '<div class="t-req th"><span class="num">№</span><span>Время</span><span>Запрос</span><span class="num">Файлов</span></div>' + req_html
foreign_html = ''.join(f'<div class="row" style="grid-template-columns:minmax(0,1fr) 60px"><code>{esc(o)}</code><span>{n}</span></div>' for o, n in foreign.items()) or '<div class="mu">Внешние источники не использовались.</div>'

sid = transcript.stem[:8]
day = local(times[0])[:5] if times else ''
css = ''':root{color-scheme:dark;--bg:#1c2127;--card:#242a33;--code:#2f3743;--tx:#f0f3f6;--mu:#a9b6c4;--ln:#3a4350;--ok:#2ee67c;--wa:#ff9f1c;--er:#ff4d6a;--ac:#4cb8ff;--pu:#c49bff;--no:#566373;--idle:#3a4451}
body{margin:0;background:var(--bg);color:var(--tx);font:13px/1.65 "JetBrains Mono",Menlo,monospace}main{max-width:940px;margin:0 auto;padding:24px 16px}
h1{font-size:21px;margin:0}h2{font-size:13px;margin:0 0 10px;color:var(--mu);text-transform:uppercase;letter-spacing:.06em}.mu{color:var(--mu)}
.card{background:var(--card);border:1px solid var(--ln);border-radius:12px;padding:16px;margin-top:12px}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-top:12px}.cards .card{margin:0}.big{font-size:22px;font-weight:700}
.row{display:grid;gap:10px;align-items:center;padding:6px 0;border-top:1px solid var(--ln)}.tag{font-weight:700;padding:1px 8px;border-radius:6px;border:1px solid currentColor;white-space:nowrap;font-size:12px}.ok{color:var(--ok)}.wa{color:var(--wa)}.er{color:var(--er)}
input[type=search]{font:inherit;width:100%;box-sizing:border-box;background:var(--code);color:var(--tx);border:1px solid var(--ln);border-radius:6px;padding:5px 10px;margin-bottom:6px}#gw g{cursor:pointer}#gw .dim{opacity:.12}#gw line.hi{stroke:var(--ac);stroke-width:3}#gw{height:520px;overflow:auto;border:1px solid var(--ln);border-radius:8px;cursor:grab;background:var(--bg)}#gw svg{display:block;margin:auto}.zb{display:flex;gap:8px;margin-bottom:8px}.zb button{font:inherit;background:var(--code);color:var(--tx);border:1px solid var(--ln);border-radius:6px;padding:3px 10px;cursor:pointer}.dead{border:2px solid var(--er)}.dead h2{color:var(--er)}.chip{display:inline-block;margin:0 6px 6px 0}
.bar{display:block;height:10px;background:var(--ac);border-radius:3px}.sq{display:inline-block;width:13px;height:13px;margin:0 4px 4px 0;border-radius:4px;vertical-align:middle;background:var(--idle)}.sq.o{background:var(--ok)}.sq.x{background:var(--wa)}.sq.m{background:var(--er)}.sq.n{background:var(--idle)}
.pie{display:flex;gap:32px;align-items:center;flex-wrap:wrap;margin-bottom:8px}.ring{width:160px;height:160px;border-radius:50%;display:grid;place-items:center;position:relative}.ring::before{content:"";position:absolute;inset:24px;border-radius:50%;background:var(--card)}.ring b{position:relative;font-size:20px}
.dir{border-top:1px solid var(--ln);padding:6px 0}.dir>summary{font-weight:700}.pair{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:12px;padding:3px 0 3px 18px;overflow-wrap:anywhere}
pre{overflow-x:auto;white-space:pre-wrap;word-break:break-all;user-select:all}.share{display:grid;grid-template-columns:minmax(0,1.1fr) minmax(60px,1fr) 100px 60px;gap:12px;align-items:center;padding:6px 0;border-top:1px solid var(--ln)}.share i{height:8px;background:var(--code);border-radius:4px;overflow:hidden}.share u{display:block;height:100%;background:var(--ac);border-radius:4px}.total{display:flex;flex-wrap:wrap;align-items:baseline;gap:12px;margin:10px 0 4px}.total b{font-size:30px}h3{font-size:12px;color:var(--mu);text-transform:uppercase;letter-spacing:.06em;margin:14px 0 4px}.stats{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}.stat{border:1px solid var(--ln);border-radius:10px;padding:8px 12px}.stat span,.stat b{display:block}.stat span{font-size:12px}.item{padding:8px 0;border-top:1px solid var(--ln)}summary.share{list-style:none;cursor:pointer;border-top:0}.share .num{white-space:nowrap}.card.slim{padding:10px 16px}.slim>summary{cursor:pointer}.pick{display:flex;flex-wrap:wrap;align-items:center;gap:14px}.pick .more{margin:0}.slim pre{margin:8px 0}.clip{max-height:4.6em;overflow:hidden;-webkit-mask-image:linear-gradient(#000 55%,transparent)}.more{background:none;border:0;padding:0;margin:0 0 10px;color:var(--ac);font:inherit;cursor:pointer}.got{display:grid;grid-template-columns:minmax(0,1fr) 64px 130px;gap:10px;align-items:center;padding:5px 0;border-top:1px solid var(--ln)}.got code{justify-self:start;overflow-wrap:anywhere}.intro{color:var(--mu);margin:14px 0 0}.duo{display:grid;grid-template-columns:repeat(auto-fit,minmax(380px,1fr));gap:12px;margin-top:12px}.duo .card{margin:0}.duo .pie{flex-direction:column;align-items:flex-start;gap:14px}.duo .ring{align-self:center}
.t-files,.t-req{display:grid;gap:10px;align-items:center;padding:7px 0}.t-files{grid-template-columns:minmax(0,1.3fr) minmax(0,1.5fr) 80px 64px 104px}.t-req{grid-template-columns:30px 96px minmax(0,1fr) 60px}
.th{color:var(--mu);font-size:12px}.line{border-top:1px solid var(--ln)}.line>summary{list-style:none;overflow-wrap:anywhere}.line>summary::-webkit-details-marker{display:none}.line>summary:hover{background:var(--code)}.num{text-align:right}.one{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.inside{padding:2px 0 10px 40px}.said{color:var(--tx);white-space:pre-wrap;margin-bottom:6px}
.keys{display:flex;gap:16px;flex-wrap:wrap;margin-bottom:8px}.keys i{display:inline-block;width:11px;height:11px;border-radius:50%;margin-right:6px}
header{padding-bottom:4px}[hidden]{display:none!important}
nav{position:sticky;top:0;z-index:2;display:flex;gap:4px;flex-wrap:wrap;background:var(--bg);border-bottom:1px solid var(--ln);padding:8px 0 0;margin-top:8px}.grp{border-left:1px solid var(--ln);padding-left:8px;margin-right:8px}.grp:first-child{border:0;padding:0}.grp small{display:block;padding:0 14px;color:var(--mu);font-size:11px;text-transform:uppercase;letter-spacing:.06em;opacity:.7}.grp div{display:flex;flex-wrap:wrap}
nav button{font:inherit;background:none;border:0;border-bottom:3px solid transparent;color:var(--mu);padding:6px 14px;cursor:pointer}nav button.on{color:var(--tx);border-bottom-color:var(--ac);font-weight:700}nav i{font-style:normal;background:var(--code);border-radius:10px;padding:0 7px;margin-left:4px;font-size:11px}
details.card>summary{font-size:14px}
.lg{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border:2px solid;border-radius:8px;font-weight:700;margin:8px 8px 0 0}.lg .sq{margin:0}svg{width:100%;height:auto}svg text{fill:var(--tx);font:10px Menlo,monospace;text-anchor:middle}summary{cursor:pointer}code{font-size:12px;color:var(--pu);background:var(--code);padding:1px 5px;border-radius:4px;overflow-wrap:anywhere}
header,.intro,.legend,.stat{text-align:center}nav{justify-content:center}.grp,.grp:first-child{border:0;padding:0;margin:0 8px;text-align:center}.grp div{justify-content:center}
@media(min-width:860px){.grp+.grp{border-left:1px solid var(--ln);padding-left:16px}}
@media(max-width:859px){.grp{flex-basis:100%}.grp div{justify-content:center}.grp+.grp{border-top:1px solid var(--ln);padding-top:6px;margin-top:4px}}
.cards{display:flex;flex-wrap:wrap;justify-content:center}.cards .card{flex:1 1 170px;max-width:calc((100% - 24px)/3);box-sizing:border-box;text-align:center}
.stats{justify-content:center}.duo .pie{align-items:center}.row>span:last-child{text-align:right}
.sum{text-align:center}.head{display:flex;flex-wrap:wrap;justify-content:center;align-items:baseline;gap:10px}.head b{font-size:26px}#about{margin-top:10px}
.meter{height:8px;background:var(--idle);border-radius:4px;overflow:hidden;margin:12px 0}.meter u{display:block;height:100%;background:var(--ac)}
.tiles{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:8px;text-align:center}.tiles button{font:inherit;color:var(--tx);background:var(--bg);border:0;border-top:3px solid;border-radius:8px;padding:8px 4px;cursor:pointer;display:flex;flex-direction:column;align-items:center}.tiles button[aria-pressed=true]{background:var(--code)}.tiles b{display:block;font-size:20px}.tiles span{display:block;font-size:11px;line-height:1.4;color:var(--mu)}
.cards .card{display:flex;flex-direction:column;justify-content:space-between}svg text{paint-order:stroke;stroke:var(--bg);stroke-width:4px}.share>span:first-child{overflow-wrap:anywhere;min-width:0}
@media(max-width:560px){nav{position:static}.t-files{grid-template-columns:repeat(3,minmax(0,1fr))}.t-files>span:last-child{justify-self:end}.t-files .num{text-align:left;white-space:nowrap}.t-files>span:nth-child(-n+2){grid-column:1/-1}.t-files.th{display:none}.t-files:not(.th)>span:nth-child(3)::before{content:"обращений: ";color:var(--mu)}.share{grid-template-columns:minmax(0,1fr) 50px auto auto;gap:8px}.tiles button:last-child{grid-column:1/-1}.cards .card{max-width:calc((100% - 12px)/2)}.duo{grid-template-columns:minmax(0,1fr)}.tiles{grid-template-columns:repeat(2,minmax(0,1fr))}}'''
legend = ''.join(f'<span class="lg" style="color:var(--{c})"><span class="sq {s}"></span>{t}</span>' for s, c, t in
                 [('o', 'ok', 'Открыт по ссылке'), ('x', 'wa', 'Открыт без ссылки'), ('m', 'er', 'Обязательный, не прочитан'), ('n', 'mu', 'Не открывался')])
cards = ''.join(f'<div class="card">{a}<div class="big">{b}</div></div>' for a, b in [
    ('Новые токены', k(fresh)), ('Прочитано из кэша', k(tot['cache_read_input_tokens'] + sub['cache_read_input_tokens'])), ('Открыто файлов', len(per)), ('Открыто повторно', len(repeats)), ('Не прочитано обязательных', len(missed))])
TABS = [('Сессия', [('Обзор', ''), ('Запросы', '')]),
        ('Волт', [('Файлы', len(per)), ('Связи', ''), ('Неоткрытые', len(dead))]),
        ('Расход и инструменты', [('API-токены', ''), ('Рутины', ''), ('MCP', len(mcp))])]
nav = ''
for group, tabs in TABS:
    buttons = ''.join(f'<button data-t="{t}">{t}{"" if n == "" else f" <i>{n}</i>"}</button>' for t, n in tabs)
    nav += f'<div class="grp"><small>{group}</small><div>{buttons}</div></div>'
CSV_JS = r"""
;(()=>{  // own scope: the page script has names like show
const SAVE='vault-report-cost-csv',out=document.getElementById('csvout'),drop=document.getElementById('csvx');
const NAMES={input_no_cache:'Входные без кэша',output:'Ответы модели',input_cache_read:'Чтение из кэша',input_cache_write_5m:'Запись в кэш, 5 минут',
 input_cache_write_1h:'Запись в кэш, 1 час',web_search:'Поиск в интернете',code_execution:'Выполнение кода',session_runtime:'Время сессий'};
function rows(text){const all=[];let row=[],cell='',q=false;
 for(let i=0;i<text.length;i++){const c=text[i];
  if(q){if(c==='"'){if(text[i+1]==='"'){cell+='"';i++}else q=false}else cell+=c}
  else if(c==='"')q=true;else if(c===','){row.push(cell);cell=''}
  else if(c==='\n'){row.push(cell.replace(/\r$/,''));all.push(row);row=[];cell=''}else cell+=c}
 if(cell||row.length){row.push(cell);all.push(row)}return all}
// Only sums are kept: key ids from the file are never shown or stored.
function sum(text){const [head,...body]=rows(text.replace(/^\ufeff/,''));const at=n=>(head||[]).indexOf(n);
 if(at('cost_usd')<0||at('usage_date_utc')<0)return null;
 const d={total:0,types:{},models:{},days:{},spaces:{},keys:{}};
 const add=(o,k,v)=>o[k]=(o[k]||0)+v;
 for(const r of body){const v=parseFloat(r[at('cost_usd')]);if(!isFinite(v))continue;const get=n=>at(n)<0?'':r[at(n)];
  const day=get('usage_date_utc'),type=NAMES[get('token_type')]||NAMES[get('cost_type')]||'Прочее';
  d.total+=v;add(d.days,day,v);add(d.types,type,v);add(d.spaces,get('workspace')||'—',v);add(d.keys,get('api_key')||'—',v);
  add(d.models,get('model')&&get('model')!=='--'?get('model'):'Без модели',v)}
 return d}
const money=v=>v>0&&v<0.005?'<$0.01':'$'+v.toFixed(2);
const el=(tag,cls,text)=>{const e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e};
function line(name,value,share){const r=el('div','share');const track=el('i'),fill=el('u');fill.style.width=share+'%';track.append(fill);
 r.append(el('span','',name),track,el('span','num',value),el('span','num mu',share>0&&share<1?'<1%':Math.round(share)+'%'));return r}
const date=x=>x.split('-').reverse().join('.');
function show(d){out.textContent='';drop.hidden=!d;if(!d)return;
 const days=Object.keys(d.days).sort(),first=days[0]||'',last=days[days.length-1]||'';
 const head=el('div','total');head.append(el('b','',money(d.total)),el('span','mu',(first===last?date(first):date(first)+' — '+date(last))+' (UTC) · '+d.file));out.append(head);
 const one=el('div','stats');
 for(const [title,single,obj,byDate] of [['На что ушло','Вид',d.types],['По моделям','Модель',d.models],['По дням','День',d.days,true],
   ['По workspace','Workspace',d.spaces],['По ключам','Ключ',d.keys]]){
  const list=Object.entries(obj).filter(([,v])=>v>0).sort(byDate?(a,b)=>b[0].localeCompare(a[0]):(a,b)=>b[1]-a[1]);
  if(list.length===1){const t=el('div','stat');t.append(el('span','mu',single),el('b','',byDate?date(list[0][0]):list[0][0]));one.append(t)}
  else if(list.length){out.append(el('h3','',title));for(const [name,v] of list)out.append(line(byDate?date(name):name,money(v),v*100/(d.total||1)))}}
 if(one.children.length)out.append(one)}
async function take(file){if(!file)return;const d=sum(await file.text());
 if(!d){out.textContent='Это не файл расходов из Console: нет колонок usage_date_utc и cost_usd.';return}
 d.file=file.name;try{localStorage.setItem(SAVE,JSON.stringify(d))}catch(e){}show(d)}
document.getElementById('csv').onchange=e=>take(e.target.files[0]);
const zone=document.getElementById('drop');
zone.ondragover=e=>e.preventDefault();zone.ondrop=e=>{e.preventDefault();take(e.dataTransfer.files[0])};
drop.onclick=()=>{try{localStorage.removeItem(SAVE)}catch(e){}document.getElementById('csv').value='';show(null)};
try{show(JSON.parse(localStorage.getItem(SAVE)))}catch(e){}
})();
"""

js = """const w=document.getElementById('gw'),g=w.querySelector('svg'),v=g.viewBox.baseVal;let z=1;
const fit=()=>Math.min(w.clientWidth/v.width,w.clientHeight/v.height,1.4);
const set=n=>{z=Math.max(.25,Math.min(4,n));g.style.width=v.width*z+'px';g.style.height=v.height*z+'px'};
document.querySelectorAll('[data-z]').forEach(b=>b.onclick=()=>set(+b.dataset.z?z*b.dataset.z:fit()));
let moved=false;
w.onpointerdown=e=>{const x=e.clientX,y=e.clientY,l=w.scrollLeft,t=w.scrollTop;moved=false;w.onpointermove=m=>{if(Math.hypot(m.clientX-x,m.clientY-y)<5&&!moved)return;moved=true;w.scrollLeft=l-m.clientX+x;w.scrollTop=t-m.clientY+y};window.onpointerup=()=>w.onpointermove=null};
const nodes=[...g.querySelectorAll('g[data-i]')],lines=[...g.querySelectorAll('line')];
g.onclick=e=>{if(moved)return;const n=e.target.closest('g[data-i]'),i=n&&n.dataset.i,near=new Set([i]);
lines.forEach(l=>{const on=n&&(l.dataset.a===i||l.dataset.b===i);if(on){near.add(l.dataset.a);near.add(l.dataset.b)}l.classList.toggle('hi',!!on);l.classList.toggle('dim',!!n&&!on)});
nodes.forEach(m=>m.classList.toggle('dim',!!n&&!near.has(m.dataset.i)))};
const parts=[...document.querySelectorAll('main>section')];
const show=t=>{parts.forEach(e=>e.hidden=e.dataset.tab!==t);document.querySelectorAll('nav button').forEach(b=>b.classList.toggle('on',b.dataset.t===t));if(t==='Связи')set(Math.min(1.2,w.clientWidth/v.width))};
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>show(b.dataset.t));
document.getElementById('q').oninput=e=>{const q=e.target.value.toLowerCase();document.querySelectorAll('#fl>.line').forEach(r=>r.hidden=!r.dataset.f.includes(q))};
const tiles=[...document.querySelectorAll('.tiles button')];
tiles.forEach(b=>b.onclick=()=>{tiles.forEach(t=>t.setAttribute('aria-pressed',t===b));document.getElementById('about').textContent=b.dataset.about});
show('Обзор');"""
page = f'''<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Отчёт по волту {sid}</title><style>{css}</style></head><body><main>
<header><h1>Отчёт по волту</h1><div class="mu">Сессия {sid} от {day}. Сформирован {datetime.datetime.now():%d.%m %H:%M}.</div></header>
<nav>{nav}</nav>
<section data-tab="Обзор"><p class="intro">Главные итоги сессии: что прочитано, что пропущено и сколько израсходовано токенов.</p>
<div class="card" style="border-color:var(--wa)"><b>Итог.</b> {esc('. '.join(summary))}.</div><div class="cards">{cards}</div>
<div class="card"><h2>Карта волта</h2>{vault_map}<div class="legend">{legend}</div></div>
<div class="card"><h2>Проверки</h2>{order_html}</div>
<div class="duo">{spent}{themes}</div></section>
<section data-tab="Запросы"><p class="intro">Запросы по порядку и файлы волта, открытые для каждого. Нажмите на строку, чтобы увидеть подробности.</p>
<div class="card">{req_html or '<div class="mu">Запросы в журнале не найдены.</div>'}</div></section>
<section data-tab="API-токены"><p class="intro">Расход организации по API, затем токены и расчётная стоимость этого чата.</p>
{org_html}<div class="card slim" id="drop"><div class="pick"><b>Расход из файла Console</b><input type="file" id="csv" accept=".csv" aria-label="Файл расходов из Console"><button class="more" id="csvx" hidden>Убрать файл</button></div>
<div class="mu">CSV со страницы Cost. Можно перетащить сюда. Читается только на этой странице.</div><div id="csvout"></div></div>
{api_html}{price}</section>
<section data-tab="Рутины"><p class="intro">Что этот чат запланировал и какие рутины сохранены на компьютере.</p>{routines}</section>
<section data-tab="MCP"><p class="intro">Серверы MCP, которые вызывались в этом чате. Нажмите на строку, чтобы увидеть инструменты.</p>{mcp_html}</section>
<section data-tab="Файлы"><p class="intro">Открытые файлы волта, начиная с самых затратных. Токены по файлам рассчитаны приблизительно по объёму вывода.</p>
<div class="card"><input id="q" type="search" placeholder="Поиск по имени файла" aria-label="Поиск по имени файла"><div id="fl">{details or '<div class="mu">Обращений к файлам волта не было.</div>'}</div></div>
<div class="card"><details><summary>Внешние источники (вне волта): {len(foreign)}</summary><div class="mu">Временные и служебные файлы не показаны.</div>{foreign_html}</details></div></section>
<section data-tab="Связи"><p class="intro">Порядок, в котором открывались файлы, и ссылки между ними.</p>
<div class="card"><div class="keys"><span><i style="background:var(--ok)"></i>Открыт по ссылке</span><span><i style="background:var(--pu)"></i>Скилл</span><span><i style="background:var(--wa)"></i>Открыт без ссылки</span></div><div class="zb"><button data-z="0.8">− Уменьшить</button><button data-z="1.25">+ Увеличить</button><button data-z="0">Вся схема</button></div><div id="gw" style="height:{min(520, height * 6 // 5 + 20)}px">{graph}</div><div class="mu">Номер показывает порядок первого открытия, отображаются первые 60 файлов. Размер точки соответствует примерному числу токенов. Линия означает, что в открытом ранее файле есть ссылка на следующий; сам переход является предположением. Нажмите на точку, чтобы выделить её связи, или на свободное место, чтобы снять выделение.</div></div></section>
<section data-tab="Неоткрытые"><p class="intro">Файлы, которые не открывались ни в одной сохранённой сессии, по причинам и папкам.</p>
{dead_html}</section>
</main><script>{js}{CSV_JS}</script></body></html>'''

out = vault / 'materials' / 'reports' / f'session-{sid}.html'
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(page)

# A report goes away with its session: drop this script's reports whose log is gone.
alive = {l.stem[:8] for l in logs}
for old in out.parent.glob('session-*.html'):
    m = re.fullmatch(r'session-([0-9a-f]{8})\.html', old.name)
    if m and m[1] not in alive and '<title>Отчёт по волту ' in old.read_text(errors='ignore')[:600]:
        old.unlink()
if '--open' in sys.argv:
    subprocess.run(['open', str(out)], check=False)
print(json.dumps({'files': len(per), 'missed': len(missed), 'fresh': k(fresh), 'path': str(out)}))
