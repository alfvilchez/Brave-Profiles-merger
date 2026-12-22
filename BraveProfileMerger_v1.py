#!/usr/bin/env python3
"""Brave Profile Merger 1.0 — local bookmark merging for Linux (Python 3 + Tk)."""
import argparse
import copy
import hashlib
import json
import os
import stat
import tempfile
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from html import escape
from pathlib import Path

DEST = ''
WIN = ''
ROOTS = {'bookmark_bar': 'Barra de marcadores', 'other': 'Otros marcadores', 'synced': 'Marcadores de móvil'}

@dataclass(frozen=True)
class Entry:
    source: str
    root: str
    folders: tuple
    title: str
    url: str
    added: str

    @property
    def key(self):
        return self.root, self.folders, self.url

    @property
    def location(self):
        return ' / '.join((ROOTS[self.root], *self.folders))


def load(p):
    p = Path(p) / 'Bookmarks'
    data = p.read_bytes()
    obj = json.loads(data)
    if not isinstance(obj, dict) or not isinstance(obj.get('roots'), dict):
        raise ValueError(f'Formato Bookmarks no reconocido: {p}')
    for key in ROOTS:
        if key in obj['roots'] and obj['roots'][key].get('type') != 'folder':
            raise ValueError(f'Raíz no válida: {key}')
    return data, obj


def entries(obj, source):
    def walk(node, root, parents):
        if node['type'] == 'url':
            if not isinstance(node.get('url'), str) or not isinstance(node.get('name'), str):
                raise ValueError('Marcador con estructura no válida')
            yield Entry(source, root, parents, node['name'], node['url'], str(node.get('date_added', '0')))
        elif node['type'] == 'folder':
            for child in node['children']:
                yield from walk(child, root, parents + (child['name'],) if child['type'] == 'folder' else parents)
        else:
            raise ValueError('Tipo de marcador desconocido')
    for key in ROOTS:
        if key in obj['roots']:
            yield from walk(obj['roots'][key], key, ())


def nodes(obj):
    def walk(n):
        yield n
        if n['type'] == 'folder':
            for child in n['children']:
                yield from walk(child)
    for root in obj['roots'].values():
        yield from walk(root)


def checksum(obj):
    # Chromium bookmark codec: MD5 of each node in root/pre-order traversal.
    h = hashlib.md5()
    def walk(n):
        h.update(n['id'].encode('ascii'))
        h.update(n['name'].encode('utf-16-le', errors='surrogatepass'))
        h.update(n['type'].encode('ascii'))
        if n['type'] == 'url':
            h.update(n['url'].encode('utf-8'))
        elif n['type'] == 'folder':
            for c in n['children']:
                walk(c)
        else:
            raise ValueError('Tipo desconocido')
    for key in ROOTS:
        walk(obj['roots'][key])
    return h.hexdigest()


def direct_supported(obj):
    if set(obj['roots']) != set(ROOTS) or obj.get('version') != 1:
        raise ValueError('Estructura de destino no compatible con escritura directa. Utiliza Exportar HTML.')
    if obj.get('checksum') != checksum(obj):
        raise ValueError('La suma de control original no coincide con el formato conocido. Utiliza Exportar HTML.')
    ids = [int(n['id']) for n in nodes(obj)]
    if len(set(ids)) != len(ids):
        raise ValueError('IDs de destino repetidos. Utiliza Exportar HTML.')
    if obj.get('sync_metadata'):
        raise ValueError('El archivo tiene metadatos de sincronización. Utiliza Exportar HTML para evitar modificarlos.')


def merge(original, selected):
    direct_supported(original)
    obj = copy.deepcopy(original)
    next_id = max(int(n['id']) for n in nodes(obj)) + 1
    now = str(time.time_ns() // 1000 + 11644473600000000)
    seen = {e.key for e in entries(obj, '')}
    count = 0
    def common(name, kind, added):
        nonlocal next_id
        n = dict(id=str(next_id), guid=str(uuid.uuid4()), name=name, type=kind, date_added=added)
        next_id += 1
        return n
    for e in selected:
        if e.key in seen:
            continue
        place = obj['roots'][e.root]
        for folder in e.folders:
            matches = [c for c in place['children'] if c['type'] == 'folder' and c['name'] == folder]
            if len(matches) > 1:
                raise ValueError('Existen carpetas homónimas en el destino. Usa Exportar HTML o renombra esas carpetas en Brave.')
            if matches:
                child = matches[0]
            else:
                child = common(folder, 'folder', now)
                child.update(children=[], date_modified=now)
                place['children'].append(child)
                place['date_modified'] = now
            place = child
        added = e.added if e.added.isdecimal() and int(e.added) > 0 else now
        child = common(e.title, 'url', added)
        child.update(url=e.url, date_last_used='0')
        place['children'].append(child)
        place['date_modified'] = now
        seen.add(e.key)
        count += 1
    obj['checksum'] = checksum(obj)
    return obj, count


def brave_running():
    # Linux: check executable/process name of the current user's processes.
    for p in Path('/proc').iterdir():
        if not p.name.isdigit():
            continue
        try:
            if p.stat().st_uid != os.getuid():
                continue
            name = (p / 'comm').read_text().strip().lower()
            if 'brave' in name:
                return True
            try:
                exe = Path(os.readlink(p / 'exe')).name.lower()
                if 'brave' in exe:
                    return True
            except OSError:
                pass
        except OSError:
            pass
    return False


def atomic_write(path, data, mode=0o600):
    fd, temp = tempfile.mkstemp(prefix='.brave-merge-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            os.fchmod(f.fileno(), mode)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def backup(path, data):
    folder = Path.home() / '.local/share/brave-profile-merger/backups'
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = folder / ('Bookmarks-' + datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8] + '.json')
    atomic_write(target, data)
    return target


def apply_merge(dest, snapshot, obj, selected):
    path = Path(dest) / 'Bookmarks'
    if path.is_symlink() or not path.is_file():
        raise ValueError('El archivo de destino no es un archivo normal.')
    if brave_running():
        raise ValueError('Cierra todas las ventanas y procesos de Brave antes de fusionar.')
    if path.read_bytes() != snapshot:
        raise ValueError('El destino ha cambiado. Pulsa Analizar de nuevo.')
    merged, count = merge(obj, selected)
    if not count:
        raise ValueError('No hay marcadores nuevos seleccionados.')
    payload = (json.dumps(merged, ensure_ascii=True, indent=3) + '\n').encode('utf-8')
    assert json.loads(payload) == merged
    saved = backup(path, snapshot)
    if brave_running() or path.read_bytes() != snapshot:
        raise ValueError(f'El destino cambió antes de escribir. No se ha modificado. Copia: {saved}')
    atomic_write(path, payload, stat.S_IMODE(path.stat().st_mode))
    return count, saved


def html_export(selected):
    tree = {}
    seen = set()
    for e in selected:
        if e.key in seen:
            continue
        seen.add(e.key)
        branch = tree
        for folder in (ROOTS[e.root], *e.folders):
            branch = branch.setdefault(('folder', folder), {})
        branch[('url', e.title, e.url)] = None
    lines = ['<!DOCTYPE NETSCAPE-Bookmark-file-1>', '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">', '<TITLE>Marcadores seleccionados</TITLE>', '<H1>Marcadores seleccionados</H1>', '<DL><p>']
    def render(branch, level):
        prefix = '    ' * level
        for key, value in branch.items():
            if key[0] == 'folder':
                lines.append(prefix + '<DT><H3>' + escape(key[1]) + '</H3>')
                lines.append(prefix + '<DL><p>')
                render(value, level + 1)
                lines.append(prefix + '</DL><p>')
            else:
                lines.append(prefix + '<DT><A HREF="' + escape(key[2], quote=True) + '">' + escape(key[1]) + '</A>')
    render(tree, 1)
    lines.append('</DL><p>')
    return '\n'.join(lines) + '\n'


def identify_candidates(target, sources):
    existing = {e.key for e in entries(target, 'Destino')}
    result = []
    for label, obj in sources:
        for e in entries(obj, label):
            if e.key not in existing:
                result.append(e)
    return result


def gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    root = tk.Tk()
    root.title('Brave Profile Merger 1.0 — Marcadores')
    root.geometry('1250x720')
    root.minsize(850, 520)
    root.option_add('*Font', 'TkDefaultFont 10')
    main = ttk.Frame(root, padding=14)
    main.pack(fill='both', expand=True)
    ttk.Label(main, text='Fusión de marcadores de Brave', font=('TkDefaultFont', 17, 'bold')).pack(anchor='w')
    ttk.Label(main, text='Los perfiles de Windows se leen únicamente. Ningún dato se envía por Internet.').pack(anchor='w', pady=(2, 10))
    paths = ttk.LabelFrame(main, text='Perfiles', padding=8)
    paths.pack(fill='x')
    vars_ = [tk.StringVar(value=p) for p in (DEST, WIN + '/Default', WIN + '/' + '')]
    for i, label in enumerate(('Destino · Garuda', 'Origen · Windows Default', 'Origen · Windows Profile 1')):
        ttk.Label(paths, text=label).grid(row=i, column=0, sticky='w', padx=(0, 10), pady=3)
        ttk.Entry(paths, textvariable=vars_[i]).grid(row=i, column=1, sticky='ew', pady=3)
        def browse(v=vars_[i]):
            p = filedialog.askdirectory(initialdir=str(Path(v.get()).parent))
            if p:
                v.set(p)
        ttk.Button(paths, text='Examinar…', command=browse).grid(row=i, column=2, padx=(8, 0))
    paths.columnconfigure(1, weight=1)
    state = {'rows': [], 'checked': set(), 'visible': [], 'snapshot': None, 'obj': None, 'paths': None, 'duplicates': 0}
    status = tk.StringVar(value='Pulsa Analizar para comparar los tres perfiles.')
    filter_text = tk.StringVar()
    info = tk.StringVar(value='Sin análisis')
    toolbar = ttk.Frame(main)
    toolbar.pack(fill='x', pady=(12, 6))
    ttk.Label(toolbar, text='Buscar:').pack(side='left')
    ttk.Entry(toolbar, textvariable=filter_text, width=40).pack(side='left', padx=(6, 12))
    ttk.Label(toolbar, textvariable=info).pack(side='right')
    frame = ttk.Frame(main)
    frame.pack(fill='both', expand=True)
    cols = ('sel', 'source', 'location', 'title', 'url')
    tree = ttk.Treeview(frame, columns=cols, show='headings', selectmode='extended')
    for col, label, width in zip(cols, ('Añadir', 'Origen', 'Carpeta', 'Nombre', 'URL'), (62, 145, 260, 290, 420)):
        tree.heading(col, text=label)
        tree.column(col, width=width, minwidth=55, stretch=col in ('location', 'title', 'url'), anchor='center' if col=='sel' else 'w')
    sy = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
    sx = ttk.Scrollbar(frame, orient='horizontal', command=tree.xview)
    tree.configure(yscrollcommand=sy.set, xscrollcommand=sx.set)
    tree.grid(row=0, column=0, sticky='nsew'); sy.grid(row=0, column=1, sticky='ns'); sx.grid(row=1, column=0, sticky='ew')
    frame.columnconfigure(0, weight=1); frame.rowconfigure(0, weight=1)
    tree.tag_configure('repeat', foreground='#777777')
    def update_info():
        checked = state['checked']
        unique = len({state['rows'][i].key for i in checked})
        info.set(f'{len(state["rows"])} candidatos · {unique} marcadores seleccionados')
        apply_btn.configure(state='normal' if unique else 'disabled')
        html_btn.configure(state='normal' if unique else 'disabled')
    def refresh():
        tree.delete(*tree.get_children())
        q = filter_text.get().casefold()
        counts = Counter(e.key for e in state['rows'])
        state['visible'] = []
        for i, e in enumerate(state['rows']):
            if q not in ' '.join((e.source, e.location, e.title, e.url)).casefold():
                continue
            state['visible'].append(i)
            tree.insert('', 'end', iid=str(i), values=('☑' if i in state['checked'] else '☐', e.source, e.location, e.title, e.url), tags=('repeat',) if counts[e.key] > 1 else ())
        update_info()
    filter_text.trace_add('write', lambda *_: refresh())
    def toggle(indices):
        for i in indices:
            if i in state['checked']:
                state['checked'].remove(i)
            else:
                state['checked'].add(i)
            tree.set(str(i), 'sel', '☑' if i in state['checked'] else '☐')
        update_info()
    def click(event):
        if tree.identify_region(event.x, event.y) == 'cell' and tree.identify_column(event.x) == '#1':
            row = tree.identify_row(event.y)
            if row:
                toggle([int(row)])
                return 'break'
    tree.bind('<Button-1>', click)
    tree.bind('<space>', lambda _: (toggle([int(i) for i in tree.selection()]), 'break')[1])
    def select_visible(value):
        if value:
            state['checked'].update(state['visible'])
        else:
            state['checked'].difference_update(state['visible'])
        refresh()
    def analyze():
        state.update(rows=[], checked=set(), snapshot=None, obj=None, paths=None)
        refresh()
        try:
            ps = [str(Path(v.get()).expanduser().resolve()) for v in vars_]
            if len(set(ps)) != 3:
                raise ValueError('Los tres perfiles deben ser distintos.')
            snapshot, target = load(ps[0])
            source = [('Windows Default', load(ps[1])[1]), ('Windows Profile 1', load(ps[2])[1])]
            total = sum(len(list(entries(o, l))) for l, o in source)
            rows = identify_candidates(target, source)
            checked = set()
            seen = set()
            for i, e in enumerate(rows):
                if e.key not in seen:
                    checked.add(i)
                    seen.add(e.key)
            state.update(rows=rows, checked=checked, snapshot=snapshot, obj=target, paths=ps)
            ignored = set(target['roots']) - set(ROOTS)
            for _, o in source:
                ignored.update(set(o['roots']) - set(ROOTS))
            status.set(f'Destino: {len(list(entries(target, "")))} · Orígenes: {total} · Ya presentes: {total-len(rows)}.' + (' Raíces no reconocidas omitidas.' if ignored else ''))
            refresh()
        except Exception as exc:
            status.set('No se pudo analizar.')
            messagebox.showerror('Análisis', str(exc))
    def selected():
        if not state['paths'] or state['paths'] != [str(Path(v.get()).expanduser().resolve()) for v in vars_]:
            raise ValueError('Las rutas han cambiado. Vuelve a analizar.')
        return [state['rows'][i] for i in sorted(state['checked'])]
    def apply():
        try:
            items = selected()
            direct_supported(state['obj'])
            if brave_running():
                raise ValueError('Cierra Brave completamente (también los procesos en segundo plano) y vuelve a pulsar Fusionar.')
            n = len({e.key for e in items})
            if not messagebox.askyesno('Confirmar fusión', f'Se añadirán {n} marcadores al destino. No se eliminarán los existentes.\n\nConfirma que Brave está cerrado y que no lo abrirás durante el proceso. Se creará una copia de seguridad. ¿Continuar?'):
                return
            count, saved = apply_merge(state['paths'][0], state['snapshot'], state['obj'], items)
            messagebox.showinfo('Fusión completada', f'Marcadores añadidos: {count}\n\nCopia del archivo anterior:\n{saved}\n\nYa puedes abrir Brave. Para revertir, cierra Brave y copia esta copia sobre el archivo Bookmarks del destino.')
            analyze()
        except Exception as exc:
            messagebox.showerror('Fusión no realizada', str(exc))
    def export():
        try:
            items = selected()
            path = filedialog.asksaveasfilename(defaultextension='.html', initialfile='marcadores_seleccionados.html', filetypes=[('Marcadores HTML', '*.html')])
            if not path:
                return
            out = Path(path).resolve()
            if any(out.is_relative_to(Path(p)) for p in state['paths']):
                raise ValueError('Guarda el HTML fuera de los directorios de los perfiles.')
            if out.suffix.lower() not in ('.html', '.htm'):
                raise ValueError('El nombre debe terminar en .html o .htm.')
            atomic_write(out, html_export(items).encode('utf-8'))
            messagebox.showinfo('HTML creado', 'En el perfil de Garuda, abre brave://settings/importData y selecciona Archivo HTML de marcadores. Brave puede crear una carpeta de importación; después puedes reorganizarla en el gestor de marcadores.')
        except Exception as exc:
            messagebox.showerror('Exportación', str(exc))
    buttons = ttk.Frame(main)
    buttons.pack(fill='x', pady=(8, 3))
    ttk.Button(buttons, text='Analizar', command=analyze).pack(side='left')
    ttk.Button(buttons, text='Marcar visibles', command=lambda: select_visible(True)).pack(side='left', padx=4)
    ttk.Button(buttons, text='Desmarcar visibles', command=lambda: select_visible(False)).pack(side='left')
    html_btn = ttk.Button(buttons, text='Exportar HTML…', command=export, state='disabled')
    html_btn.pack(side='right')
    apply_btn = ttk.Button(buttons, text='Fusionar en Garuda…', command=apply, state='disabled')
    apply_btn.pack(side='right', padx=6)
    ttk.Label(main, text='Clic en la casilla o Espacio para seleccionar. Los duplicados entre orígenes aparecen en gris; se importa solo el primero seleccionado.').pack(anchor='w', pady=(5, 0))
    ttk.Label(main, textvariable=status, wraplength=1100).pack(anchor='w', pady=(4, 0))
    root.mainloop()


def self_test():
    def folder(i, n, children):
        return dict(id=str(i), name=n, type='folder', children=children)
    def url(i, n, u):
        return dict(id=str(i), name=n, type='url', url=u, date_added='100')
    target = dict(version=1, roots=dict(bookmark_bar=folder(1,'Bar',[url(4,'A','https://a.example/')]), other=folder(2,'Other',[]), synced=folder(3,'Mobile',[])))
    target['checksum'] = checksum(target)
    source = copy.deepcopy(target)
    source['roots']['bookmark_bar']['children'].append(folder(5,'Docs',[url(6,'B','https://b.example/?a=1&b=2'),url(7,'A','https://a.example/')]))
    original = copy.deepcopy(target)
    candidates = identify_candidates(target, [('Default',source),('Profile 1',source)])
    assert len(candidates) == 4
    merged, count = merge(target,candidates)
    assert count == 2 and target == original
    assert len(list(entries(merged,''))) == 3
    assert len(set(n['id'] for n in nodes(merged))) == 7
    assert merged['checksum'] == checksum(merged)
    assert merge(merged,candidates)[1] == 0
    assert 'a=1&amp;b=2' in html_export(candidates)
    try:
        merge(dict(target,checksum='wrong'),candidates)
    except ValueError:
        pass
    else:
        raise AssertionError('Invalid checksum accepted')
    with tempfile.TemporaryDirectory() as d:
        p = Path(d)/'Bookmarks'
        atomic_write(p,json.dumps(merged).encode())
        assert load(d)[1] == merged
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as d:
        profile = Path(d) / 'profile'
        profile.mkdir()
        p = profile / 'Bookmarks'
        snapshot = json.dumps(target).encode()
        p.write_bytes(snapshot)
        backup_path = Path(d) / 'backup.json'
        def test_backup(path, data):
            backup_path.write_bytes(data)
            return backup_path
        import sys
        module = sys.modules[__name__]
        with patch.object(module, 'brave_running', return_value=True):
            try:
                apply_merge(profile, snapshot, target, candidates)
            except ValueError:
                pass
            else:
                raise AssertionError('Writing while Brave is open')
            assert p.read_bytes() == snapshot
        with patch.object(module, 'brave_running', return_value=False), patch.object(module, 'backup', side_effect=test_backup):
            try:
                apply_merge(profile, b'outdated', target, candidates)
            except ValueError:
                pass
            else:
                raise AssertionError('Stale snapshot accepted')
            assert not backup_path.exists()
            count, saved = apply_merge(profile, snapshot, target, candidates)
            assert count == 2 and saved.read_bytes() == snapshot
            assert checksum(load(profile)[1]) == load(profile)[1]['checksum']
    print('Pruebas correctas: detección, duplicados, rutas, IDs, checksum, HTML, escritura atómica, bloqueo con Brave abierto y copia de seguridad.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test', action='store_true', help='Ejecutar pruebas con datos ficticios')
    args = parser.parse_args()
    if args.self_test:
        self_test()
    else:
        gui()
