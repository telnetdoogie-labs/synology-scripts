#!/usr/bin/env python3
"""
hbk_convert.py: convert a Hyper Backup cloud_image .hbk into a native (Vault) image .hbk.

Phases:

  verify    Check every file in the cloud copy against the hashes stored in its
            cloud Guard databases (Dropbox content hash). Nothing is written.

  selftest  Regenerate the native Guard databases of a reference native backup
            (e.g. MyNAS_Test.hbk) from its files, and compare them row by row
            with the real ones. Proves the generator before it is used for real.
            Also prints a few small reference files needed to plan the build.

  build     Make a converted copy at --dst (must not exist yet). The source copy is
            only read: the new copy is a Btrfs reflink clone (instant, no extra space)
            that is then renamed, completed with the native-only files, given freshly
            generated Guard databases and validated.
"""
import argparse
import hashlib
import os
import re
import sqlite3
import struct
import sys
import time
import urllib.parse
import zlib
from collections import Counter

CHUNK = 4 * 1024 * 1024
SEQ_RE = re.compile(r'^(?P<base>.+)\.(?P<seq>\d+)$')

# Type 1 (named) files that a native Guard tracks, as seen in the reference.
NAMED = [
    'Config/@cand_file/fileID.counter',
    'Config/avai_file_chunk.db',
    'Config/candidate_chunk.db',
    'Config/encKeys',
    'Config/public.pem',
    'Pool/bucketID.counter',
    'Pool/file_pool/file_id.counter',
    'Pool/file_pool/file_pool_map.db',
    'Pool/vkey.db',
]

FILE_RULES = [
    (2, re.compile(r'^Config/@Share/([^/]+)/(\d+)\.db$'), lambda m: (m.group(1), int(m.group(2)))),
    (3, re.compile(r'^Config/virtual_file\.index/(\d+)\.idx$'), lambda m: ('', int(m.group(1)))),
    (4, re.compile(r'^Config/file_chunk(\d+)\.index/(\d+)\.idx$'), lambda m: (m.group(1), int(m.group(2)))),
    (5, re.compile(r'^Pool/chunk_index/(\d+)\.idx$'), lambda m: ('', int(m.group(1)))),
    (8, re.compile(r'^Pool/file_pool/(\d+)\.file$'), lambda m: ('', int(m.group(1)))),
    (9, re.compile(r'^Config/@cand_file/(\d+)_(\d+)\.cand$'), lambda m: (m.group(2), int(m.group(1)))),
    (10, re.compile(r'^Versionlog/log_(\d+)\.zip$'), lambda m: ('', int(m.group(1)))),
]
BUCKET_RE = re.compile(r'^Pool/0/(\d+)/(\d+)\.(bucket|index)$')
BUCKETS_PER_DIR = 2048  # global bucket id = dir * 2048 + file number


def bucket_idx(m):
    return int(m.group(1)) * BUCKETS_PER_DIR + int(m.group(2))


def ro_connect(path):
    return sqlite3.connect('file:' + urllib.parse.quote(os.path.abspath(path)) + '?mode=ro', uri=True)


def dropbox_hash(path):
    blocks = []
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(CHUNK), b''):
            blocks.append(hashlib.sha256(b).digest())
    return hashlib.sha256(b''.join(blocks)).hexdigest()


def crc32_blob(path):
    c = 0
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(CHUNK), b''):
            c = zlib.crc32(b, c)
    return struct.pack('>I', c & 0xffffffff)


def scan(root, strip_seq):
    """Map native relative path -> actual relative path on disk."""
    files, dupes = {}, []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d != '@eaDir']
        for fn in fns:
            rel = os.path.relpath(os.path.join(dp, fn), root)
            key = rel
            if strip_seq:
                m = SEQ_RE.match(rel)
                if m:
                    key = m.group('base')
            if key in files:
                dupes.append(key)
            files[key] = rel
    return files, dupes


def bucket_ids(files):
    out, clash = {}, []
    for key in files:
        m = BUCKET_RE.match(key)
        if m:
            k = (bucket_idx(m), m.group(3))
            if k in out:
                clash.append(k)
            out[k] = key
    return out, clash


def row_path(t, name, idx):
    name = '' if name is None else str(name)
    if t == 1:
        return name
    if t in (6, 7):
        return 'Pool/0/%d/%d.%s' % (idx // BUCKETS_PER_DIR, idx % BUCKETS_PER_DIR, 'index' if t == 6 else 'bucket')
    return {
        2: 'Config/@Share/%s/%d.db' % (name, idx),
        3: 'Config/virtual_file.index/%d.idx' % idx,
        4: 'Config/file_chunk%s.index/%d.idx' % (name, idx),
        5: 'Pool/chunk_index/%d.idx' % idx,
        8: 'Pool/file_pool/%d.file' % idx,
        9: 'Config/@cand_file/%d_%s.cand' % (idx, name),
        10: 'Versionlog/log_%d.zip' % idx,
    }.get(t)


def fmt_bytes(n):
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024:
            return '%.1f %s' % (n, unit)
        n /= 1024.0
    return '%.1f PB' % n


# ---------------------------------------------------------------- verify
def cmd_verify(args):
    src = args.src
    files, dupes = scan(src, strip_seq=True)
    print('Files in copy: %d' % len(files))
    if dupes:
        print('ERROR: %d names have more than one numbered version, e.g. %s' % (len(dupes), dupes[:5]))
        return 2
    bids, clash = bucket_ids(files)
    if clash:
        print('ERROR: duplicate bucket files: %s' % clash[:10])
        return 2
    print('Bucket files found: %d' % len(bids))

    gdir = os.path.join(src, 'Guard', 'cloud')
    rows = []
    for f in sorted(os.listdir(gdir)):
        con = ro_connect(os.path.join(gdir, f))
        for r in con.execute('select type, name, idx, size, crc from file_info'):
            rows.append((f,) + r)
        con.close()
    print('Cloud Guard rows: %d' % len(rows))

    total = 0
    plan = []
    missing, unmapped = [], []
    for g, t, name, idx, size, crc in rows:
        p = row_path(t, name, idx)
        if p is None:
            unmapped.append((g, t, name, idx))
            continue
        actual = files.get(p)
        if actual is None:
            missing.append(p)
            continue
        plan.append((p, actual, size, crc))
        total += size or 0

    bad_size, bad_hash = [], []
    done_bytes, t0 = 0, time.time()
    covered = set()
    for i, (p, actual, size, crc) in enumerate(plan, 1):
        covered.add(p)
        full = os.path.join(src, actual)
        if os.path.getsize(full) != size:
            bad_size.append((p, size, os.path.getsize(full)))
            continue
        if not args.quick:
            want = crc.decode('ascii') if isinstance(crc, (bytes, bytearray)) else str(crc)
            if dropbox_hash(full) != want.lower():
                bad_hash.append(p)
        done_bytes += size or 0
        if not args.quick and (i % 250 == 0 or i == len(plan)):
            el = time.time() - t0
            rate = done_bytes / el if el else 0
            eta = (total - done_bytes) / rate if rate else 0
            print('  %d/%d files, %s of %s, ETA %d min' % (i, len(plan), fmt_bytes(done_bytes), fmt_bytes(total), eta / 60), flush=True)

    uncovered = sorted(k for k in files if k not in covered)
    groups = {}
    for k in uncovered:
        top = '/'.join(k.split('/')[:2])
        groups[top] = groups.get(top, 0) + 1

    print('\n===== VERIFY RESULT (%s) =====' % ('sizes only' if args.quick else 'sizes + hashes'))
    print('Checked: %d files, %s' % (len(plan), fmt_bytes(total)))
    print('Guard rows with no file in the copy: %d %s' % (len(missing), missing[:10]))
    print('Guard rows of an unknown type: %d %s' % (len(unmapped), unmapped[:10]))
    print('Size mismatches: %d %s' % (len(bad_size), bad_size[:10]))
    if not args.quick:
        print('Hash mismatches: %d %s' % (len(bad_hash), bad_hash[:10]))
    print('Files not tracked by the Guard (expected for small config files):')
    for k, v in sorted(groups.items()):
        print('  %-45s %d' % (k, v))
    ok = not (missing or unmapped or bad_size or bad_hash)
    print('\nRESULT: %s' % ('PASS' if ok else 'FAIL'))
    return 0 if ok else 1


# ---------------------------------------------------------------- selftest
def gen_guard(root):
    files, _ = scan(root, strip_seq=False)
    file_rows, bucket_rows = {}, {}

    def stat_row(rel, status, with_crc=True):
        full = os.path.join(root, rel)
        st = os.stat(full)
        return {
            'size': st.st_size,
            'crc': crc32_blob(full) if with_crc else None,
            'mtime': int(st.st_mtime),
            'nsec': st.st_mtime_ns % 1000000000,
            'status': status,
        }

    for rel in NAMED:
        if rel in files:
            file_rows[(1, rel, -1)] = stat_row(rel, 1)
    for rel in files:
        for t, rx, conv in FILE_RULES:
            m = rx.match(rel)
            if m:
                name, idx = conv(m)
                file_rows[(t, name, idx)] = stat_row(rel, 1)
                break
        m = BUCKET_RE.match(rel)
        if m:
            idx = bucket_idx(m)
            if m.group(3) == 'index':
                bucket_rows[(6, '', idx)] = stat_row(rel, 1)
            else:
                bucket_rows[(7, '', idx)] = stat_row(rel, 5, with_crc=False)
    return file_rows, bucket_rows


def load_guard(path):
    con = ro_connect(path)
    out = {}
    for t, name, idx, mtime, size, crc, status, nsec in con.execute(
            'select type, name, idx, mtime, size, crc, status, mtime_nsec from file_info'):
        key = (t, '' if name is None else str(name), idx)
        out[key] = {'size': size, 'crc': bytes(crc) if crc else None, 'mtime': mtime, 'nsec': nsec, 'status': status}
    types = con.execute('select type, typeof(name), typeof(crc), typeof(idx), count(*) '
                        'from file_info group by 1,2,3,4 order by 1').fetchall()
    con.close()
    return out, types


def compare(label, gen, real):
    diffs = []
    for k in sorted(set(gen) | set(real), key=lambda x: (x[0], x[1], x[2])):
        g, r = gen.get(k), real.get(k)
        if g is None or r is None:
            diffs.append((k, 'only in ' + ('reference' if g is None else 'generated')))
            continue
        for f in ('size', 'crc', 'mtime', 'nsec', 'status'):
            if g[f] != r[f]:
                diffs.append((k, '%s: generated=%r reference=%r' % (f, g[f], r[f])))
    print('%s: %d rows generated, %d in reference, %d differences' % (label, len(gen), len(real), len(diffs)))
    for d in diffs[:25]:
        print('   ', d)
    return not diffs


def show_file(root, rel):
    p = os.path.join(root, rel)
    print('----- %s -----' % rel)
    if os.path.exists(p):
        with open(p, 'rb') as f:
            print(f.read(4096).decode('utf-8', 'replace'))
    else:
        print('(missing)')


def cmd_selftest(args):
    ref = args.ref
    gen_f, gen_b = gen_guard(ref)
    real_f, types_f = load_guard(os.path.join(ref, 'Guard', 'local_file.db'))
    real_b, types_b = load_guard(os.path.join(ref, 'Guard', 'local_bucket.db'))
    print('===== SELFTEST: regenerate reference Guard =====')
    ok1 = compare('local_file.db', gen_f, real_f)
    ok2 = compare('local_bucket.db', gen_b, real_b)
    print('\nStorage classes in reference (type, name, crc, idx, rows):')
    for r in types_f + types_b:
        print('   ', r)

    print('\n===== reference files needed for the build =====')
    for rel in ('Guard/config.json', 'last_status.conf', 'version_delete.prog', 'Config/index_ver.json',
                'Config/target_ver.json', 'Config/target_recover.info'):
        show_file(ref, rel)
    print('----- _Syno_TaskConfig (keys missing from the cloud copy) -----')
    with open(os.path.join(ref, '_Syno_TaskConfig'), encoding='utf-8', errors='replace') as f:
        for line in f:
            if line.split('=')[0] in ('ip', 'max_auto_resume_retry', 'trans_encrypt', 'name', 'target_dir'):
                print(line.rstrip())
    for rel in ('Config/read_locker', 'Config/writer_locker', 'Control'):
        p = os.path.join(ref, rel)
        print('----- %s/ -----' % rel, sorted(os.listdir(p)) if os.path.isdir(p) else '(missing)')

    if args.src:
        print('\n===== cloud copy: small files =====')
        for rel in ('Control', 'Control/@writer'):
            p = os.path.join(args.src, rel)
            print('----- %s/ -----' % rel, sorted(os.listdir(p)) if os.path.isdir(p) else '(missing)')
        files, _ = scan(args.src, strip_seq=True)
        for rel in ('Config/index_ver.json', 'Config/target_ver.json', 'Config/target_recover.info'):
            if rel in files:
                show_file(args.src, files[rel])
        rl = [k for k in files if k.startswith('Versionlog/')]
        print('Versionlog entries in copy: %d' % len(rl))

    print('\nRESULT: %s' % ('PASS' if ok1 and ok2 else 'FAIL'))
    return 0 if ok1 and ok2 else 1



# ---------------------------------------------------------------- count fixes
WIN_SIZE = 8388608
HDR_CI = 64


class WinFiles:
    """Read/patch a logical byte stream stored as consecutive 8 MiB files <n>.idx."""

    MAX_WINDOWS = 64  # 512 MiB; older windows are written back and dropped

    def __init__(self, d):
        self.d = d
        self.data = {}
        self.dirty = set()

    def _write_out(self, n):
        with open(os.path.join(self.d, '%d.idx' % n), 'wb') as f:
            f.write(self.data[n])
        self.dirty.discard(n)

    def _load(self, n):
        if n in self.data:
            w = self.data.pop(n)
            self.data[n] = w
            return w
        while len(self.data) >= self.MAX_WINDOWS:
            old = next(iter(self.data))
            if old in self.dirty:
                self._write_out(old)
            del self.data[old]
        p = os.path.join(self.d, '%d.idx' % n)
        self.data[n] = bytearray(open(p, 'rb').read()) if os.path.exists(p) else None
        return self.data[n]

    def read(self, off, size):
        out = bytearray()
        while size:
            n, loc = divmod(off, WIN_SIZE)
            w = self._load(n)
            want = min(size, WIN_SIZE - loc)
            if w is None or loc + want > len(w):
                return None
            out += w[loc:loc + want]
            off += want
            size -= want
        return bytes(out)

    def write(self, off, data):
        i = 0
        while i < len(data):
            n, loc = divmod(off + i, WIN_SIZE)
            w = self._load(n)
            if w is None:
                w = self.data[n] = bytearray()
            take = min(len(data) - i, WIN_SIZE - loc)
            if len(w) < loc + take:
                w.extend(bytes(loc + take - len(w)))
            w[loc:loc + take] = data[i:i + take]
            self.dirty.add(n)
            i += take

    def flush(self):
        for n in sorted(self.dirty):
            self._write_out(n)
        self.dirty.clear()


def ref_rows(c):
    """Rows of a check's ref_count table, in offset order when an index makes that cheap."""
    plan = ' '.join(str(r) for r in c.execute('explain query plan select offset from ref_count order by offset'))
    q = 'select offset, old_count, new_count from ref_count'
    return c.execute(q if 'TEMP B-TREE' in plan.upper() else q + ' order by offset')


def fix_counts(dst, detect, log, zero_cites=False, apply_cites=False, cites=None):
    """Set every stored count to the value Hyper Backup's own check computed
    (computed = stored - reported difference; the check lists only mismatches),
    and turn dead records into free slots (all zeros), as the native format expects."""
    ok = True

    # ---- virtual-file records: 56 bytes, count = 4 bytes big-endian at offset 8
    wf = WinFiles(os.path.join(dst, 'Config', 'virtual_file.index'))
    vf_db = os.path.join(detect, 'vf_ref.db')
    c = ro_connect(vf_db) if os.path.exists(vf_db) else None
    st = Counter()
    for off, diff, _n in (ref_rows(c) if c else []):
        raw_b = wf.read(off + 8, 4)
        if raw_b is None:
            wf.write(off, bytes(56))
            st['unreadable, zeroed'] += 1
            continue
        new = int.from_bytes(raw_b, 'big', signed=True) - diff
        if new < 0:
            st['would go negative (left unchanged)'] += 1
            ok = False
        elif new == 0:
            wf.write(off, bytes(56))
            st['dead, zeroed'] += 1
        else:
            wf.write(off + 8, new.to_bytes(4, 'big', signed=True))
            st['count corrected'] += 1
    if c:
        c.close()
    wf.flush()
    log('  virtual_file records: %s' % dict(st))

    # ---- chunk index entries: 29 bytes = [5 bucket][4 pos][8 ?][8 count][4 crc32(first 9)]
    buckets = set()
    pool = os.path.join(dst, 'Pool', '0')
    for d in os.listdir(pool):
        if d.isdigit():
            for f in os.listdir(os.path.join(pool, d)):
                m = re.match(r'^(\d+)\.bucket$', f)
                if m:
                    buckets.add(int(d) * BUCKETS_PER_DIR + int(m.group(1)))
    cdir = os.path.join(dst, 'Pool', 'chunk_index')
    wc = WinFiles(cdir)
    ci_db = os.path.join(detect, 'ci_ref.db')
    c = ro_connect(ci_db) if os.path.exists(ci_db) else None
    st = Counter()
    for off, diff, _n in (ref_rows(c) if c else []):
        e = wc.read(off, 29)
        if e is None:
            wc.write(off, bytes(29))
            st['runs past end of file, zeroed'] += 1
            continue
        new = int.from_bytes(e[17:25], 'big', signed=True) - diff
        if new < 0:
            st['would go negative (left unchanged)'] += 1
            ok = False
            continue
        wc.write(off + 17, new.to_bytes(8, 'big', signed=True))
        st['count set to 0' if new == 0 else 'count corrected'] += 1
    if c:
        c.close()
    wc.flush()
    log('  chunk_index counts: %s' % dict(st))

    # cite results are measured against the original cite values, so only one check's
    # results may be applied (the latest), never several in a row
    cite_db = os.path.join(detect, 'ci_cite.db')
    if False and apply_cites and os.path.exists(cite_db):
        c = ro_connect(cite_db)
        st = Counter()
        for off, diff, _n in ref_rows(c):
            e = wc.read(off, 29)
            if e is None or not any(e[0:9]):
                st['no entry there (skipped)'] += 1
                continue
            new = int.from_bytes(e[9:17], 'big', signed=True) - diff
            if new < 0:
                st['would go negative (left unchanged)'] += 1
                ok = False
                continue
            wc.write(off + 9, new.to_bytes(8, 'big', signed=True))
            st['cite set to 0' if new == 0 else 'cite corrected'] += 1
        c.close()
        wc.flush()
        log('  chunk_index candidate cites: %s' % dict(st))

    # file-pool files (key type 1)
    fpool = set()
    fpd = os.path.join(dst, 'Pool', 'file_pool')
    if os.path.isdir(fpd):
        for f in os.listdir(fpd):
            m = re.match(r'^(\d+)\.file$', f)
            if m:
                fpool.add(int(m.group(1)))

    # full pass: free every dead entry that points to deleted storage or has an empty key.
    # key = [1 type][4 id][4 position]: type 0 = bucket in Pool/0, type 1 = Pool/file_pool/<id>.file
    files = sorted(int(m.group(1)) for f in os.listdir(cdir) for m in [re.match(r'^(\d+)\.idx$', f)] if m)
    st = Counter()
    live_missing = []
    for n in files:
        w = wc._load(n)
        base = n * WIN_SIZE
        first = (HDR_CI - base) % 29 if base else HDR_CI
        changed = False
        loc = first
        while loc < WIN_SIZE:
            if loc + 29 <= len(w):
                e = bytes(w[loc:loc + 29])
            else:
                e = wc.read(base + loc, 29)
                if e is None:
                    break
            if cites is not None and any(e[0:9]):
                slot = (base + loc - HDR_CI) // 29
                want = cites[slot] if slot < len(cites) else 0
                if int.from_bytes(e[9:17], 'big') != want:
                    wc.write(base + loc + 9, want.to_bytes(8, 'big'))
                    e = e[:9] + want.to_bytes(8, 'big') + e[17:]
                    changed = True
                    st['cite set from counts'] += 1
            elif zero_cites and any(e[9:17]):
                wc.write(base + loc + 9, bytes(8))
                e = e[:9] + bytes(8) + e[17:]
                changed = True
                st['cite cleared'] += 1
            if any(e):
                kind, ident = e[0], int.from_bytes(e[1:5], 'big')
                count = int.from_bytes(e[17:25], 'big', signed=True)
                empty_key = not any(e[0:9])
                if kind == 0:
                    missing = ident not in buckets
                else:
                    missing = False
                if missing or empty_key:
                    if count == 0 or empty_key:
                        wc.write(base + loc, bytes(29))
                        changed = True
                        st['dead entry freed (type %d)' % kind] += 1
                    else:
                        st['LIVE entry points to missing storage (type %d)' % kind] += 1
                        if len(live_missing) < 10:
                            live_missing.append((base + loc, kind, ident, count))
            loc += 29
        if changed:
            wc.flush()
        wc.data.clear()
    log('  chunk_index scan: %s' % dict(st))
    if live_missing:
        log('  first live entries pointing to missing storage (offset, type, id, count): %s' % live_missing)
        ok = False
    return ok


def fix_cites(dst, detect, log):
    """Apply one check's cite differences (stored - computed) to the current cite values."""
    db = os.path.join(detect, 'ci_cite.db')
    if not os.path.exists(db):
        log('  no ci_cite.db in %s, nothing to apply' % detect)
        return True
    wc = WinFiles(os.path.join(dst, 'Pool', 'chunk_index'))
    c = ro_connect(db)
    st = Counter()
    for off, diff, _n in ref_rows(c):
        e = wc.read(off, 29)
        if e is None or not any(e[0:9]):
            st['no entry there (skipped)'] += 1
            continue
        new = int.from_bytes(e[9:17], 'big', signed=True) - diff
        if new < 0:
            st['would go negative (left unchanged)'] += 1
            continue
        wc.write(off + 9, new.to_bytes(8, 'big', signed=True))
        st['cite set'] += 1
    c.close()
    wc.flush()
    log('  cites: %s' % dict(st))
    return st['would go negative (left unchanged)'] == 0

def rebuild_cites(root, log, write=True):
    """Cite count (bytes 9-16) of a chunk-index entry = number of type-1 entries pointing at it.
    A type-1 entry's pointer is the 8-byte offset in bytes 1-8 (its high 4 bytes are 0 while
    the index is under 4 GiB). Type-1 entries pointing at an empty slot are freed when nothing
    references them (count 0), repeatedly; then every cite is set from the surviving pointers.
    Memory: about 2 bytes per slot plus 9 bytes per pointer whose target is empty, a type-1
    entry, or later in the index."""
    from array import array
    cdir = os.path.join(root, 'Pool', 'chunk_index')
    files = sorted(int(m.group(1)) for f in os.listdir(cdir) for m in [re.match(r'^(\d+)\.idx$', f)] if m)
    nslots = ((files[-1] + 1) * WIN_SIZE - HDR_CI) // 29 + 1
    wc = WinFiles(cdir)

    def entries():
        for n in files:
            w = wc._load(n)
            base = n * WIN_SIZE
            loc = (HDR_CI - base) % 29 if base else HDR_CI
            while loc < WIN_SIZE:
                off = base + loc
                if w is not None and loc + 29 <= len(w):
                    e = bytes(w[loc:loc + 29])
                else:
                    e = wc.read(off, 29)
                yield (off - HDR_CI) // 29, off, e
                loc += 29
            if write and wc.dirty:
                wc.flush()
            wc.data.clear()

    EMPTY, OTHER, T1 = 0, 1, 2
    state = bytearray(nslots)          # per slot: 0 empty, 1 type 0 (or other), 2 type 1
    cites = bytearray(nslots)          # counts up to 254, larger ones in `over`
    over = {}

    def inc(t):
        if cites[t] < 254:
            cites[t] += 1
        else:
            cites[t] = 255
            over[t] = over.get(t, 254) + 1

    def dec(t):
        if cites[t] == 255:
            over[t] -= 1
            if over[t] < 255:
                cites[t] = over.pop(t)
        elif cites[t]:
            cites[t] -= 1

    # pointers that need a second look: target empty (A), target a type-1 entry (B), or later (F)
    A = (array('I'), array('I'), bytearray())
    B = (array('I'), array('I'), bytearray())
    F = (array('I'), array('I'), bytearray())

    def put(lst, src, tgt, rz):
        lst[0].append(src)
        lst[1].append(tgt)
        lst[2].append(rz)

    def classify(src, tgt, rz):
        if state[tgt] == EMPTY:
            put(A, src, tgt, rz)
        else:
            inc(tgt)
            if state[tgt] == T1:
                put(B, src, tgt, rz)

    st = Counter()
    bad = []
    npointers = 0
    for slot, off, e in entries():
        if e is None or not any(e[0:9]):
            continue
        if e[0] != 1:
            state[slot] = OTHER
            continue
        state[slot] = T1
        ptr = int.from_bytes(e[1:9], 'big')
        q, r = divmod(ptr - HDR_CI, 29)
        if r or not 0 <= q < nslots:
            st['type-1 pointer not an entry offset (left alone)'] += 1
            if len(bad) < 10:
                bad.append((off, e.hex()))
            continue
        npointers += 1
        rz = 1 if not any(e[17:25]) else 0
        if q < slot:
            classify(slot, q, rz)
        else:
            put(F, slot, q, rz)
    for i in range(len(F[0])):
        classify(F[0][i], F[1][i], F[2][i])
    log('  chunk_index: %d slots, %d type-1 pointers; pointing at empty slots %d, at type-1 entries %d, forward %d %s' % (
        nslots, npointers, len(A[0]), len(B[0]), len(F[0]), dict(st) or ''))
    del F

    # free unreferenced type-1 entries whose target is empty; repeat for entries pointing at those
    by_target = {}
    for i in range(len(B[0])):
        by_target.setdefault(B[1][i], []).append(i)
    queue = [i for i in range(len(A[0])) if A[2][i]]
    dangling = [i for i in range(len(A[0])) if not A[2][i]]
    freed = 0
    while queue:
        i = queue.pop()
        src = A[0][i]
        if state[src] == EMPTY:
            continue
        state[src] = EMPTY
        freed += 1
        for j in by_target.pop(src, ()):
            # B[j] pointed at the entry just freed: it was counted there, now it points at nothing
            dec(src)
            put(A, B[0][j], src, B[2][j])
            k = len(A[0]) - 1
            (queue if B[2][j] else dangling).append(k)
    st['type-1 freed (target empty, count 0)'] += freed
    live_dangling = [i for i in dangling if state[A[0][i]] != EMPTY]
    st['LIVE type-1 pointing to an empty slot'] += len(live_dangling)
    for i in live_dangling:
        inc(A[1][i])

    for slot, off, e in entries():
        if e is None or not any(e):
            continue
        if state[slot] == EMPTY:
            if any(e[0:9]):
                st['entry freed'] += 1
                if write:
                    wc.write(off, bytes(29))
            continue
        want = cites[slot] if cites[slot] < 255 else over[slot]
        if int.from_bytes(e[9:17], 'big') != want:
            st['cite set'] += 1
            if write:
                wc.write(off + 9, want.to_bytes(8, 'big'))
        else:
            st['cite already right'] += 1
    log('  cites: %s' % dict(st))
    if bad:
        log('  first type-1 entries with an unusable pointer (offset, bytes): %s' % bad)
    if live_dangling:
        log('  first live type-1 entries pointing to empty slots (offset, target): %s' % [
            (HDR_CI + A[0][i] * 29, HDR_CI + A[1][i] * 29) for i in live_dangling[:10]])
    return not live_dangling and not bad


def drop_lost_rows(root, log, write=True):
    """Remove the version-list rows of file versions whose chunk list points at empty
    chunk-index slots (chunks the backup no longer has, already so in the cloud copy).
    Such versions cannot be restored, and deleting them during rotation fails, which
    leaves the target stuck. Their virtual-file records are cleared. Chunk reference
    counts are left as they are (a later integrity check reports any difference)."""
    ci = WinFiles(os.path.join(root, 'Pool', 'chunk_index'))
    files = sorted(int(m.group(1)) for f in os.listdir(ci.d) for m in [re.match(r'^(\d+)\.idx$', f)] if m)
    nslots = ((files[-1] + 1) * WIN_SIZE - HDR_CI) // 29 + 1
    empty = bytearray(nslots)
    for n in files:
        w = ci._load(n)
        base = n * WIN_SIZE
        loc = (HDR_CI - base) % 29 if base else HDR_CI
        while loc < WIN_SIZE:
            e = bytes(w[loc:loc + 9]) if w is not None and loc + 9 <= len(w) else (ci.read(base + loc, 9) or bytes(9))
            if not any(e):
                empty[(base + loc - HDR_CI) // 29] = 1
            loc += 29
        ci.data.clear()

    dbs = []
    vfs = set()
    shares = os.path.join(root, 'Config', '@Share')
    for d in sorted(os.listdir(shares)):
        for f in os.listdir(os.path.join(shares, d)):
            if f.endswith('.db') and f[:-3].isdigit():
                p = os.path.join(shares, d, f)
                c = ro_connect(p)
                try:
                    for (ov,) in c.execute('select distinct off_virtual_file from version_list'):
                        if ov is not None and ov >= 0:
                            vfs.add(ov)
                    dbs.append(p)
                except sqlite3.DatabaseError as e:
                    log('  %s/%s: version list not readable (%s), skipped' % (d, f, e))
                c.close()

    vf = WinFiles(os.path.join(root, 'Config', 'virtual_file.index'))
    fcs = {}
    tag = bytes.fromhex('a93b0200')
    bad = set()
    st = Counter()
    for ov in sorted(vfs):
        r = vf.read(ov, 56)
        if r is None or not any(r):
            continue
        fa, oa = int.from_bytes(r[0:2], 'big'), int.from_bytes(r[2:8], 'big')
        fb, ob = int.from_bytes(r[48:50], 'big'), int.from_bytes(r[50:56], 'big')
        start = None
        if oa:
            s_ = fcs.setdefault(fa, WinFiles(os.path.join(root, 'Config', 'file_chunk%d.index' % fa)))
            if s_.read(oa - 8, 4) == tag:
                start = oa - 8
        elif ob:
            s_ = fcs.setdefault(fb, WinFiles(os.path.join(root, 'Config', 'file_chunk%d.index' % fb)))
            blk = s_.read(ob, 512) or b''
            i = blk.find(tag)
            if i >= 0:
                start = ob + i
        if start is None:
            continue
        hdr = s_.read(start + 4, 4)
        ln = int.from_bytes(hdr, 'big') if hdr else 0
        if ln < 8 or (ln - 8) % 8:
            continue
        body = s_.read(start + 8, ln - 8)
        if body is None:
            continue
        st['lists checked'] += 1
        for i in range(0, ln - 8, 8):
            q, rr = divmod(int.from_bytes(body[i:i + 8], 'big') - HDR_CI, 29)
            if rr or not 0 <= q < nslots or empty[q]:
                bad.add(ov)
                break
    st['lists with lost chunks'] = len(bad)
    if bad and write:
        for p in dbs:
            c = sqlite3.connect(p)
            c.execute('create temp table lost (ov integer primary key)')
            c.executemany('insert into lost values (?)', ((x,) for x in bad))
            n = c.execute('delete from version_list where off_virtual_file in (select ov from lost)').rowcount
            c.commit()
            c.close()
            if n:
                st['rows removed'] += n
                st['version databases changed'] += 1
        for ov in bad:
            vf.write(ov, bytes(56))
        vf.flush()
        st['file records cleared'] = len(bad)
    log('  %s' % dict(st))
    return bad


def _windows(d):
    if not os.path.isdir(d):
        return set()
    return set(int(m.group(1)) for f in os.listdir(d) for m in [re.match(r'^(\d+)\.idx$', f)] if m)


def _missing(wins):
    return set(range(max(wins) + 1)) - wins if wins else set()


def _overlaps(off, size, missing):
    return any(n in missing for n in range(off // WIN_SIZE, (off + size - 1) // WIN_SIZE + 1))


def drop_broken(root, log):
    """Make the backup consistent where the cloud copy lost data.
    A chunk-index entry is lost when it is empty, fails its CRC, lies (partly) in a missing
    index window, points at a missing bucket (type 0), or points at a lost entry (type 1).
    A file version is broken when its record is empty or lies in a missing window, its chunk
    list lies in a missing window, or its list holds a lost entry. Broken versions are removed
    from every version list, their records cleared, the reference count of each entry in their
    lists lowered by one, and every lost entry freed. Run after the count corrections and
    before the cite rebuild."""
    from array import array
    cdir = os.path.join(root, 'Pool', 'chunk_index')
    vdir = os.path.join(root, 'Config', 'virtual_file.index')
    ci_w, vf_w = _windows(cdir), _windows(vdir)
    ci_miss, vf_miss = _missing(ci_w), _missing(vf_w)
    fc_w = {n: _windows(os.path.join(root, 'Config', 'file_chunk%d.index' % n)) for n in range(1, 9)}
    fc_miss = {n: _missing(w) for n, w in fc_w.items()}
    log('  missing windows: chunk_index %s; virtual_file %s; %s' % (
        sorted(ci_miss), sorted(vf_miss), ', '.join('file_chunk%d %s' % (n, sorted(m)) for n, m in fc_miss.items() if m) or 'file_chunk none'))

    buckets = set()
    pool = os.path.join(root, 'Pool', '0')
    for d in os.listdir(pool):
        if d.isdigit():
            fs = set(os.listdir(os.path.join(pool, d)))
            for f in fs:
                m = re.match(r'^(\d+)\.bucket$', f)
                if m and m.group(1) + '.index' in fs:
                    buckets.add(int(d) * BUCKETS_PER_DIR + int(m.group(1)))

    last = max(ci_w)
    nslots = ((last + 1) * WIN_SIZE - HDR_CI) // 29 + 1
    wc = WinFiles(cdir)

    def entries():
        for n in range(last + 1):
            base = n * WIN_SIZE
            loc = (HDR_CI - base) % 29 if base else HDR_CI
            w = wc._load(n) if n in ci_w else None
            while loc < WIN_SIZE:
                off = base + loc
                if w is not None and loc + 29 <= len(w):
                    e = bytes(w[loc:loc + 29])
                elif _overlaps(off, 29, ci_miss):
                    e = None
                else:
                    e = wc.read(off, 29) or bytes(29)
                yield (off - HDR_CI) // 29, off, e
                loc += 29
            if wc.dirty:
                wc.flush()
            wc.data.clear()

    # lost[slot]: 1 = lost, 0 = fine (empty slots count as lost for lists, but are not "freed")
    lost = bytearray(nslots)
    st = Counter()
    for slot, off, e in entries():
        if e is None:
            lost[slot] = 1
            st['entries in or across missing windows'] += 1
            continue
        if not any(e[0:9]):
            lost[slot] = 1
            continue
        if zlib.crc32(e[0:9]) != int.from_bytes(e[25:29], 'big'):
            lost[slot] = 1
            st['entries failing their CRC'] += 1
        elif e[0] == 0 and int.from_bytes(e[1:5], 'big') not in buckets:
            lost[slot] = 1
            st['type-0 entries pointing at a missing bucket'] += 1
    for slot, off, e in entries():
        if e is not None and e[0] == 1 and any(e[0:9]) and not lost[slot]:
            q, r = divmod(int.from_bytes(e[1:9], 'big') - HDR_CI, 29)
            if r or not 0 <= q < nslots or lost[q]:
                lost[slot] = 2
                st['type-1 entries pointing at a lost entry'] += 1
    log('  chunk entries: %s' % dict(st))

    # every file record a version uses (a bitmap over record slots)
    dbs = []
    vlast = max(vf_w) if vf_w else 0
    nvf = ((vlast + 2) * WIN_SIZE - 64) // 56 + 1
    used = bytearray(nvf)
    odd = 0
    shares = os.path.join(root, 'Config', '@Share')
    for d in sorted(os.listdir(shares)):
        dd = os.path.join(shares, d)
        if not os.path.isdir(dd):
            continue
        for f in os.listdir(dd):
            if f.endswith('.db') and f[:-3].isdigit():
                p = os.path.join(dd, f)
                c = ro_connect(p)
                try:
                    for (ov,) in c.execute('select distinct off_virtual_file from version_list'):
                        if ov is not None and ov >= 0:
                            k, r = divmod(ov - 64, 56)
                            if r == 0 and 0 <= k < nvf:
                                used[k] = 1
                            else:
                                odd += 1
                    dbs.append(p)
                except sqlite3.DatabaseError as ex:
                    log('  %s/%s: version list not readable (%s), skipped' % (d, f, ex))
                c.close()

    vf = WinFiles(vdir)
    fcs = {}
    tag = bytes.fromhex('a93b0200')
    bad = array('Q')
    dec = {}          # chunk-index window -> array of slots whose count drops by one
    sv = Counter()
    if odd:
        log('  NOTE: %d version rows point at an unaligned or out-of-range record offset (left as they are)' % odd)
    for k in range(nvf):
        if not used[k]:
            continue
        ov = 64 + 56 * k
        if True:
            sv['file records used'] += 1
            if _overlaps(ov, 56, vf_miss):
                bad.append(ov)
                sv['record in a missing window'] += 1
                continue
            r = vf.read(ov, 56)
            if r is None or not any(r):
                bad.append(ov)
                sv['record empty'] += 1
                continue
            fa, oa = int.from_bytes(r[0:2], 'big'), int.from_bytes(r[2:8], 'big')
            fb, ob = int.from_bytes(r[48:50], 'big'), int.from_bytes(r[50:56], 'big')
            start, fcid = None, None
            if oa and 1 <= fa <= 8:
                fcid = fa
                if _overlaps(oa - 8, 8, fc_miss[fa]):
                    bad.append(ov)
                    sv['chunk list in a missing window'] += 1
                    continue
                s_ = fcs.setdefault(fa, WinFiles(os.path.join(root, 'Config', 'file_chunk%d.index' % fa)))
                if s_.read(oa - 8, 4) == tag:
                    start = oa - 8
            elif ob and 1 <= fb <= 8:
                fcid = fb
                if _overlaps(ob, 64, fc_miss[fb]):
                    bad.append(ov)
                    sv['chunk list in a missing window'] += 1
                    continue
                s_ = fcs.setdefault(fb, WinFiles(os.path.join(root, 'Config', 'file_chunk%d.index' % fb)))
                blk = s_.read(ob, 512) or b''
                i = blk.find(tag)
                if i >= 0:
                    start = ob + i
            if start is None:
                sv['no chunk list (left as is)'] += 1
                continue
            ln = int.from_bytes(s_.read(start + 4, 4) or b'', 'big')
            if ln < 8 or (ln - 8) % 8 or _overlaps(start, ln + 8, fc_miss[fcid]):
                bad.append(ov)
                sv['chunk list damaged'] += 1
                continue
            body = s_.read(start + 8, ln - 8)
            slots = set()
            broken = False
            for i in range(0, ln - 8, 8):
                q, rr = divmod(int.from_bytes(body[i:i + 8], 'big') - HDR_CI, 29)
                if rr or not 0 <= q < nslots:
                    broken = True
                    continue
                if lost[q]:
                    broken = True
                slots.add(q)
            if broken:
                bad.append(ov)
                sv['chunk list holds a lost entry'] += 1
                for q in slots:
                    dec.setdefault((HDR_CI + q * 29) // WIN_SIZE, array('I')).append(q)
    log('  file records: %s' % dict(sv))

    # records that cross into a missing window are unreadable whether or not a version uses
    # them: clear the part that exists (the check reads every record)
    part = 0
    for m in sorted(vf_miss):
        for b in (m * WIN_SIZE, (m + 1) * WIN_SIZE):
            k, r = divmod(b - 64, 56)
            if b <= 64 or r == 0:
                continue
            ov = 64 + 56 * k
            for kk in range(ov // WIN_SIZE, (ov + 55) // WIN_SIZE + 1):
                if kk in vf_w:
                    lo, hi = max(ov, kk * WIN_SIZE), min(ov + 56, (kk + 1) * WIN_SIZE)
                    piece = vf.read(lo, hi - lo)
                    if piece and any(piece):
                        vf.write(lo, bytes(hi - lo))
                        part += 1
    if part:
        vf.flush()
        log('  partial file records at missing windows cleared: %d' % part)

    badset = set(bad)
    if badset:
        nrows = 0
        for p in dbs:
            c = sqlite3.connect(p)
            c.execute('create temp table lost (ov integer primary key)')
            c.executemany('insert into lost values (?)', ((x,) for x in badset))
            nrows += c.execute('delete from version_list where off_virtual_file in (select ov from lost)').rowcount
            c.commit()
            c.close()
        for ov in sorted(badset):
            for k in range(ov // WIN_SIZE, (ov + 55) // WIN_SIZE + 1):
                if k in vf_w:
                    lo, hi = max(ov, k * WIN_SIZE), min(ov + 56, (k + 1) * WIN_SIZE)
                    vf.write(lo, bytes(hi - lo))
        vf.flush()
        log('  removed %d version rows of %d broken file versions; their records cleared' % (nrows, len(badset)))

    sc = Counter()
    for slot, off, e in entries():
        if e is None:
            # crosses into a missing window: clear the part that exists
            for k in range(off // WIN_SIZE, (off + 28) // WIN_SIZE + 1):
                if k in ci_w:
                    lo, hi = max(off, k * WIN_SIZE), min(off + 29, (k + 1) * WIN_SIZE)
                    part = wc.read(lo, hi - lo)
                    if part and any(part):
                        wc.write(lo, bytes(hi - lo))
                        sc['partial entries cleared'] += 1
        elif lost[slot] and any(e):
            wc.write(off, bytes(29))
            sc['lost entries freed'] += 1
    # count decrements, window by window
    for n in sorted(dec):
        cnt = Counter(dec.pop(n))
        for q, k in cnt.items():
            off = HDR_CI + q * 29
            if lost[q]:
                continue
            e = wc.read(off, 29)
            if e is None or not any(e[0:9]):
                continue
            ref = int.from_bytes(e[17:25], 'big', signed=True)
            new = max(0, ref - k)
            wc.write(off + 17, new.to_bytes(8, 'big', signed=True))
            sc['counts lowered'] += 1
            if new == 0:
                sc['  of which now 0'] += 1
        wc.flush()
        wc.data.clear()
    wc.flush()
    log('  chunk entries: %s' % dict(sc))
    return True


def cmd_cites(args):
    ok = rebuild_cites(args.hbk, print, write=False)
    print('RESULT: %s' % ('OK, a build with --rebuild-cites will set every cite'
                          if ok else 'live type-1 entries point to freed slots, see above'))


def cand_header(size):
    h = bytes.fromhex('7053a86e' '00000000' '00000001') + bytes(12) + size.to_bytes(4, 'big') + bytes.fromhex('08000000')
    h += bytes(60 - len(h))
    return h + zlib.crc32(h).to_bytes(4, 'big')


def write_empty_cand(root, log):
    """One header-only candidate file (0_1.cand) and fileID.counter = 1, as a native
    backup with no dedup candidates would have; the checker refuses zero files."""
    cf = os.path.join(root, 'Config', '@cand_file')
    os.makedirs(cf, exist_ok=True)
    for f in os.listdir(cf):
        if f.endswith('.cand') or f.endswith('.cand_dup'):
            os.remove(os.path.join(cf, f))
    with open(os.path.join(cf, '0_1.cand'), 'wb') as f:
        f.write(cand_header(64))
    with open(os.path.join(cf, 'fileID.counter'), 'wb') as f:
        f.write((1).to_bytes(8, 'big'))
    log('  @cand_file: 0_1.cand (header only), fileID.counter = 1')


def add_zero_file_cands(root, log):
    """Candidate rows for zero-byte regular files in each share's latest version: an empty
    chunk list linked by name_id_v2, exactly as Vault writes them (db_version 2). These
    need no chunk hashes, and the checker refuses a candidate table with no rows."""
    names = []
    seen = set()
    shares = os.path.join(root, 'Config', '@Share')
    for d in sorted(os.listdir(shares)):
        dd = os.path.join(shares, d)
        if not os.path.isdir(dd):
            continue
        dbs = [f for f in os.listdir(dd) if f.endswith('.db') and f[:-3].isdigit()]
        if not dbs:
            continue
        c = ro_connect(os.path.join(dd, max(dbs, key=lambda f: int(f[:-3]))))
        c.text_factory = bytes
        n = 0
        try:
            rows = c.execute('select name_id_v2, mode from version_list where size = 0').fetchall()
        except sqlite3.DatabaseError as e:
            log('  %s: version list not readable (%s), skipped' % (d, e))
            rows = []
        for nid, mode in rows:
            if nid and mode is not None and (int(mode) & 0o170000) == 0o100000 and nid not in seen:
                seen.add(nid)
                names.append(nid)
                n += 1
        c.close()
        if n:
            log('  %s: %d zero-byte files' % (d, n))
    db = os.path.join(root, 'Config', 'candidate_chunk.db')
    c = sqlite3.connect(db)
    c.executescript('CREATE TABLE IF NOT EXISTS candidate_chunk (cand_id INTEGER PRIMARY KEY AUTOINCREMENT, cand_chunks BLOB, db_version INTEGER);'
                    'CREATE TABLE IF NOT EXISTS candid_map (name_id_v2 BLOB PRIMARY KEY , cand_id INTEGER);'
                    'CREATE INDEX IF NOT EXISTS cand_id_index ON candid_map (cand_id);')
    c.execute('delete from candid_map')
    c.execute('delete from candidate_chunk')
    c.execute("delete from sqlite_sequence where name = 'candidate_chunk'")
    for nid in names:
        cid = c.execute('insert into candidate_chunk (cand_chunks, db_version) values (?, 2)', (b'',)).lastrowid
        c.execute('insert into candid_map (name_id_v2, cand_id) values (?, ?)', (nid, cid))
    c.commit()
    ok = c.execute('pragma integrity_check').fetchone()[0] == 'ok'
    c.close()
    log('  candidate_chunk.db: %d rows (empty chunk lists), integrity %s' % (len(names), 'ok' if ok else 'BAD'))
    return bool(names) and ok


def add_file_cands(root, log):
    """A candidate row (empty chunk list, db_version 2) for every regular file and symlink
    name in any version, linked by name_id_v2, keeping rows that exist. A native target keeps
    a candidate for each file and symlink name, and version deletion stops ("no cand-ID found")
    when a file or symlink it frees chunks from has none. An empty list only means no dedup
    hints for that name."""
    names = set()
    shares = os.path.join(root, 'Config', '@Share')
    nrows = 0
    for d in sorted(os.listdir(shares)):
        dd = os.path.join(shares, d)
        if not os.path.isdir(dd):
            continue
        for f in os.listdir(dd):
            if not (f.endswith('.db') and f[:-3].isdigit()):
                continue
            c = ro_connect(os.path.join(dd, f))
            c.text_factory = bytes
            try:
                for nid, mode in c.execute('select name_id_v2, mode from version_list '
                                           'where off_virtual_file is not null and off_virtual_file >= 0'):
                    nrows += 1
                    if nid and mode is not None and (int(mode) & 0o170000) in (0o100000, 0o120000):
                        names.add(bytes(nid))
            except sqlite3.DatabaseError as e:
                log('  %s/%s: version list not readable (%s), skipped' % (d, f, e))
            c.close()
    db = os.path.join(root, 'Config', 'candidate_chunk.db')
    c = sqlite3.connect(db)
    c.executescript('CREATE TABLE IF NOT EXISTS candidate_chunk (cand_id INTEGER PRIMARY KEY AUTOINCREMENT, cand_chunks BLOB, db_version INTEGER);'
                    'CREATE TABLE IF NOT EXISTS candid_map (name_id_v2 BLOB PRIMARY KEY , cand_id INTEGER);'
                    'CREATE INDEX IF NOT EXISTS cand_id_index ON candid_map (cand_id);')
    have = set(bytes(r[0]) for r in c.execute('select name_id_v2 from candid_map'))
    before = len(names & have)
    added = 0
    for nid in sorted(names - have):
        cid = c.execute('insert into candidate_chunk (cand_chunks, db_version) values (?, 2)', (b'',)).lastrowid
        c.execute('insert into candid_map (name_id_v2, cand_id) values (?, ?)', (nid, cid))
        added += 1
    c.commit()
    ok = c.execute('pragma integrity_check').fetchone()[0] == 'ok'
    total = c.execute('select count(*) from candid_map').fetchone()[0]
    c.close()
    log('  candidates: %d version rows, %d file and symlink names; %d already had one, %d added, %d in total; integrity %s' % (
        nrows, len(names), before, added, total, 'ok' if ok else 'BAD'))
    return ok and total > 0


def guard_and_validate(dst, ref, log):
    J = lambda *p: os.path.join(dst, *p)
    R = lambda *p: os.path.join(ref, *p)
    gen_f, gen_b = gen_guard(dst)
    write_guard(R('Guard', 'local_file.db'), J('Guard', 'local_file.db'), gen_f)
    write_guard(R('Guard', 'local_bucket.db'), J('Guard', 'local_bucket.db'), gen_b)
    for g in ('local_file.db', 'local_bucket.db'):
        shutil.copy2(J('Guard', g), J('Guard', g + '_dup'))
    with open(J('Guard', 'config.json'), encoding='utf-8') as f:
        cfg = json.load(f)
    cfg['last_write_begin'] = int(time.time())
    cfg['state'] = 'ready'
    with open(J('Guard', 'config.json'), 'w', encoding='utf-8') as f:
        f.write(json.dumps(cfg, separators=(',', ':'), sort_keys=True))
    log('  local_file.db: %d rows, local_bucket.db: %d rows' % (len(gen_f), len(gen_b)))
    g2f, g2b = gen_guard(dst)
    w_f, _ = load_guard(J('Guard', 'local_file.db'))
    w_b, _ = load_guard(J('Guard', 'local_bucket.db'))
    ok = compare('  Guard re-check local_file.db', g2f, w_f)
    ok &= compare('  Guard re-check local_bucket.db', g2b, w_b)
    return ok


def cmd_patch_cand(args):
    """In place on a built .hbk: add the header-only candidate file, refresh its _dup
    copies and regenerate the Guard."""
    log = print
    dst = args.hbk
    write_empty_cand(dst, log)
    cf = os.path.join(dst, 'Config', '@cand_file')
    dups = [os.path.join(cf, f) for f in ('0_1.cand', 'fileID.counter')]
    ok = True
    if args.zero_files:
        ok = add_zero_file_cands(dst, log)
        dups.append(os.path.join(dst, 'Config', 'candidate_chunk.db'))
    for f in dups:
        shutil.copy2(f, f + '_dup')
    log('  _dup copies refreshed')
    ok &= guard_and_validate(dst, args.ref, log)
    print('\nPATCH RESULT: %s' % ('PASS' if ok else 'FAIL'))
    return 0 if ok else 1


# ---------------------------------------------------------------- build
import json
import shutil
import subprocess

DUP_PATTERNS = [re.compile(p) for p in (
    r'^Config/avai_file_chunk\.db$',
    r'^Config/candidate_chunk\.db$',
    r'^Config/@cand_file/[^/]+$',
    r'^Config/file_chunk\d+\.index/\d+\.idx$',
    r'^Config/virtual_file\.index/\d+\.idx$',
    r'^Guard/local_(bucket|file)\.db$',
    r'^Pool/bucketID\.counter$',
    r'^Pool/chunk_index/\d+\.idx$',
    r'^Pool/file_pool/file_id\.counter$',
    r'^Pool/file_pool/file_pool_map\.db$',
    r'^Pool/vkey\.db$',
)]
NATIVE_EXTRA_KEYS = ('ip', 'max_auto_resume_retry', 'trans_encrypt')


def needs_dup(rel):
    return any(p.match(rel) for p in DUP_PATTERNS)


def check_dup_rules(ref):
    """Every _dup in the reference must be predicted by DUP_PATTERNS, and vice versa."""
    files, _ = scan(ref, strip_seq=False)
    problems = []
    for rel in files:
        if rel.endswith('_dup'):
            if not needs_dup(rel[:-4]):
                problems.append('unexpected dup: ' + rel)
        elif needs_dup(rel) and rel + '_dup' not in files:
            problems.append('missing dup: ' + rel)
    return problems


def empty_db_from(ref_db, out):
    shutil.copyfile(ref_db, out)
    con = sqlite3.connect(out)
    for (t,) in con.execute("select name from sqlite_master where type='table'").fetchall():
        con.execute('delete from "%s"' % t)
    con.commit()
    con.execute('vacuum')
    con.close()


def write_guard(ref_db, out, rows):
    empty_db_from(ref_db, out)
    con = sqlite3.connect(out)
    con.executemany(
        'insert into file_info (type, name, idx, mtime, size, crc, status, check_status, mtime_nsec) '
        'values (?, ?, ?, ?, ?, ?, ?, 0, ?)',
        [(t, n, i, r['mtime'], r['size'], r['crc'], r['status'], r['nsec'])
         for (t, n, i), r in sorted(rows.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2]))])
    con.commit()
    con.close()


def touch(path, data=b''):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(data)


def read_ini_value(text, key):
    m = re.search(r'^%s=(.*)$' % re.escape(key), text, re.M)
    return m.group(1) if m else None


def quick_verify(src):
    files, dupes = scan(src, strip_seq=True)
    gdir = os.path.join(src, 'Guard', 'cloud')
    rows = []
    for f in sorted(os.listdir(gdir)):
        con = ro_connect(os.path.join(gdir, f))
        rows += con.execute('select type, name, idx, size from file_info').fetchall()
        con.close()
    bad = []
    for t, name, idx, size in rows:
        p = row_path(t, name, idx)
        a = files.get(p) if p else None
        if a is None or os.path.getsize(os.path.join(src, a)) != size:
            bad.append((t, name, idx, p))
    return rows, dupes, bad


def _set_target_ready(J, log):
    tcon = sqlite3.connect(J('Config', 'target_info.db'))
    tcols = [r[1] for r in tcon.execute('pragma table_info(target_info)')]
    trow = dict(zip(tcols, tcon.execute('select * from target_info').fetchone()))
    tnew = {'status': 'ready', 'pid': -1, 'pcmd': '', 'save_pid': -1, 'save_pcmd': 'empty'}
    if not trow.get('file_chunk_index_size'):
        sizes = []
        for n in range(1, 9):
            d = J('Config', 'file_chunk%d.index' % n)
            size = 0
            if os.path.isdir(d):
                wins = [int(m.group(1)) for f in os.listdir(d) for m in [re.match(r'^(\d+)\.idx$', f)] if m]
                if wins:
                    size = max(wins) * WIN_SIZE + os.path.getsize(os.path.join(d, '%d.idx' % max(wins)))
            sizes.append('%d:%d,' % (n, size))
        tnew['file_chunk_index_size'] = ''.join(sizes)
    tcon.execute('update target_info set %s' % ', '.join('"%s" = ?' % k for k in tnew if k in tcols),
                 [v for k, v in tnew.items() if k in tcols])
    tcon.commit()
    log('  target_info: %s' % dict(zip(tcols, tcon.execute('select * from target_info').fetchone())))
    tcon.close()


def cmd_build(args):
    src, ref, dst = (os.path.abspath(p) for p in (args.src, args.ref, args.dst))
    log = lambda *a: print(*a, flush=True)

    # ---- preflight (read-only)
    log('== Preflight')
    if os.path.exists(dst):
        log('ERROR: --dst already exists: %s' % dst)
        return 2
    if not os.path.isdir(os.path.dirname(dst)):
        log('ERROR: parent folder of --dst does not exist')
        return 2
    gen_f, gen_b = gen_guard(ref)
    real_f, _ = load_guard(os.path.join(ref, 'Guard', 'local_file.db'))
    real_b, _ = load_guard(os.path.join(ref, 'Guard', 'local_bucket.db'))
    if not (compare('  selftest local_file.db', gen_f, real_f) and compare('  selftest local_bucket.db', gen_b, real_b)):
        log('ERROR: selftest failed')
        return 2
    problems = check_dup_rules(ref)
    if problems:
        log('ERROR: _dup rules do not match the reference: %s' % problems[:10])
        return 2
    cloud_rows, dupes, bad = quick_verify(src)
    if dupes or bad:
        log('ERROR: source copy failed the quick verify (%d dupes, %d bad rows)' % (len(dupes), len(bad)))
        return 2
    log('  source quick verify: %d Guard rows OK' % len(cloud_rows))

    # ---- 1. reflink clone
    log('== 1. Reflink clone -> %s' % dst)
    r = subprocess.run(['cp', '-r', '--reflink=always', '--preserve=mode,timestamps', src, dst])
    if r.returncode != 0:
        log('ERROR: reflink copy failed. Nothing else was changed; remove %s if it was created.' % dst)
        return 2
    for dp, dns, _ in os.walk(dst):
        for d in list(dns):
            if d == '@eaDir':
                shutil.rmtree(os.path.join(dp, d))
                dns.remove(d)

    # ---- 2. strip cloud sequence numbers
    log('== 2. Strip sequence numbers')
    renamed = 0
    for dp, _, fns in os.walk(dst):
        for fn in fns:
            m = SEQ_RE.match(fn)
            if m:
                new = os.path.join(dp, m.group('base'))
                if os.path.exists(new):
                    log('ERROR: rename collision at %s' % new)
                    return 2
                os.rename(os.path.join(dp, fn), new)
                renamed += 1
    log('  renamed %d files' % renamed)

    # ---- 3. remove cloud-only parts
    log('== 3. Remove cloud-only parts')
    shutil.rmtree(os.path.join(dst, 'Guard', 'cloud'))
    shutil.rmtree(os.path.join(dst, 'Control', '@writer'), ignore_errors=True)
    os.makedirs(os.path.join(dst, 'Control'), exist_ok=True)

    # ---- 4. native-only files
    log('== 4. Create native-only files')
    J = lambda *p: os.path.join(dst, *p)
    R = lambda *p: os.path.join(ref, *p)
    touch(J('Config', 'dedup.db'))
    # available file-chunk writer slots: keep the reference's rows (an empty table fails the check)
    shutil.copyfile(R('Config', 'avai_file_chunk.db'), J('Config', 'avai_file_chunk.db'))
    c = ro_connect(J('Config', 'avai_file_chunk.db'))
    avai = sorted(r[0] for r in c.execute('select id from avai_file_chunk'))
    c.close()
    fc = sorted(int(m.group(1)) for d in os.listdir(J('Config')) for m in [re.match(r'^file_chunk(\d+)\.index$', d)] if m)
    log('  avai_file_chunk ids %s; file_chunk index folders %s%s' % (
        avai, fc, '' if set(avai) <= set(fc) else '  (NOTE: differ)'))
    empty_db_from(R('Config', 'candidate_chunk.db'), J('Config', 'candidate_chunk.db'))
    empty_db_from(R('Pool', 'del_list.db'), J('Pool', 'del_list.db'))
    with open(R('Config', '@cand_file', 'fileID.counter'), 'rb') as f:
        touch(J('Config', '@cand_file', 'fileID.counter'), f.read())
    touch(J('Config', 'version_list_vacuum_locker'))
    touch(J('Config', 'writer_locker', 'backup_worker.lock'))
    for d in sorted(os.listdir(J('Config'))):
        if re.match(r'^file_chunk\d+\.index$', d):
            touch(J('Config', d, 'locker'))
    files, _ = scan(dst, strip_seq=False)
    version_ids = sorted(int(m.group(1)) for k in files for m in [re.match(r'^Versionlog/log_(\d+)\.zip$', k)] if m)
    for v in version_ids:
        touch(J('Config', 'read_locker', str(v)))
    locks = 0
    for k in files:
        m = re.match(r'^(Pool/0/\d+/\d+)\.bucket$', k)
        if m:
            touch(J(m.group(1) + '.lock'))
            locks += 1
    log('  %d bucket locks, %d read lockers, latest version %s' % (locks, len(version_ids), version_ids[-1]))
    if args.extra:
        n = 0
        for dp, _, fns in os.walk(args.extra):
            for fn in fns:
                if fn.endswith('_dup'):
                    continue
                rel = os.path.relpath(os.path.join(dp, fn), args.extra)
                os.makedirs(os.path.dirname(J(rel)), exist_ok=True)
                shutil.copy2(os.path.join(dp, fn), J(rel))
                n += 1
        log('  overlaid %d files from %s' % (n, args.extra))

    if args.empty_cand:
        write_empty_cand(dst, log)
    if args.file_cands and not add_file_cands(dst, log):
        log('  NOTE: candidate table not written')
    elif args.zero_file_cands and not args.file_cands and not add_zero_file_cands(dst, log):
        log('  NOTE: no candidate rows written; the integrity check refuses an empty candidate table')

    passes = args.fix_counts or []
    for i, det in enumerate(passes, 1):
        log('== 4b. Fix reference counts, pass %d, from %s' % (i, det))
        last = i == len(passes)
        cites = None
        if last and args.set_cites:
            from array import array
            cites = array('I')
            with open(args.set_cites, 'rb') as f:
                cites.frombytes(f.read())
            log('  cite counts loaded from %s (%d slots)' % (args.set_cites, len(cites)))
        if not fix_counts(dst, det, log, zero_cites=(args.zero_cites and last),
                          apply_cites=(last and not args.zero_cites and cites is None), cites=cites):
            log('  note: see the lines above (negative counts or live entries pointing to missing buckets)')

    for i, det in enumerate(args.fix_cites or [], 1):
        log('== 4c. Apply cite results, round %d, from %s' % (i, det))
        if not fix_cites(dst, det, log):
            log('  note: some cites would have gone negative; is this round applied in the right order?')

    if args.rebuild_cites:
        if args.drop_broken:
            log('== 4c2. Remove file versions the cloud copy lost data of')
            drop_broken(dst, log)
        log('== 4d. Rebuild cite counts from type-1 pointers')
        if not rebuild_cites(dst, log):
            log('  note: live type-1 entries point to freed slots, see above')

    if args.drop_lost:
        log('== 4e. Remove file versions whose chunks are gone')
        drop_lost_rows(dst, log)

    # ---- 5. metadata: synobkpinfo.db, _Syno_TaskConfig, status files
    log('== 5. Update metadata')
    # target status row: the idle values of a native target (a check may have left 'detect-bad')
    if not os.path.exists(J('Config', 'target_info.db')):
        log('  NOTE: no Config/target_info.db')
    else:
        _set_target_ready(J, log)
    rcon = ro_connect(R('synobkpinfo.db'))
    ref_info = dict(rcon.execute('select * from backup_info_tb').fetchall())
    rcon.close()
    con = sqlite3.connect(J('synobkpinfo.db'))
    kcol, vcol = [c[1] for c in con.execute('pragma table_info(backup_info_tb)')][:2]
    for key in ('bkpType', 'formatType', 'bkpAuthUser'):
        con.execute('update backup_info_tb set "%s"=? where "%s"=?' % (vcol, kcol), (ref_info[key], key))
    con.commit()
    log('  synobkpinfo.db:', dict(con.execute('select * from backup_info_tb').fetchall()))
    con.close()

    with open(R('_Syno_TaskConfig'), encoding='utf-8') as f:
        ref_cfg = f.read()
    with open(J('_Syno_TaskConfig'), encoding='utf-8') as f:
        lines = f.read().splitlines()
    header, body = lines[0], [l for l in lines[1:] if l.strip()]
    have = {l.split('=')[0] for l in body}
    for key in NATIVE_EXTRA_KEYS:
        val = read_ini_value(ref_cfg, key)
        if key not in have and val is not None:
            body.append('%s=%s' % (key, val))
    with open(J('_Syno_TaskConfig'), 'w', encoding='utf-8') as f:
        f.write('\n'.join([header] + sorted(body, key=lambda l: l.split('=')[0])) + '\n')

    with open(R('last_status.conf'), encoding='utf-8') as f:
        ref_status = f.read()
    newest = os.path.getmtime(J('Versionlog', 'log_%d.zip' % version_ids[-1]))
    total = sum(os.path.getsize(os.path.join(dst, a)) for a in files.values())
    with open(J('last_status.conf'), 'w', encoding='utf-8') as f:
        f.write('[last_status_local]\nlast_size=0\nsize=%d\n[last_backup]\naction="idle"\n'
                'auth_id=%s\nauth_name=%s\nclient_ip=%s\nend=%d\nstart=%d\nversion=["%d"]\n' % (
                    total, read_ini_value(ref_status, 'auth_id'), read_ini_value(ref_status, 'auth_name'),
                    read_ini_value(ref_status, 'client_ip'), newest, newest, version_ids[-1]))
    with open(R('version_delete.prog'), encoding='utf-8') as f:
        prog = re.sub(r'^pid=.*$', 'pid=0', f.read(), flags=re.M)
    with open(J('version_delete.prog'), 'w', encoding='utf-8') as f:
        f.write(prog)

    # ---- 6. _dup copies (everything except the Guard, which comes last)
    log('== 6. Create _dup copies')
    files, _ = scan(dst, strip_seq=False)
    n = 0
    for rel in sorted(files):
        if needs_dup(rel) and not rel.startswith('Guard/'):
            shutil.copy2(J(rel), J(rel + '_dup'))
            n += 1
    log('  %d _dup files' % n)

    # ---- 7. Guard
    log('== 7. Generate Guard databases (CRC32 of all metadata and index files)')
    gen_f, gen_b = gen_guard(dst)
    write_guard(R('Guard', 'local_file.db'), J('Guard', 'local_file.db'), gen_f)
    write_guard(R('Guard', 'local_bucket.db'), J('Guard', 'local_bucket.db'), gen_b)
    for g in ('local_file.db', 'local_bucket.db'):
        shutil.copy2(J('Guard', g), J('Guard', g + '_dup'))
    with open(R('Guard', 'config.json'), encoding='utf-8') as f:
        cfg = json.load(f)
    cfg['last_write_begin'] = int(time.time())
    cfg['state'] = 'ready'
    with open(J('Guard', 'config.json'), 'w', encoding='utf-8') as f:
        f.write(json.dumps(cfg, separators=(',', ':'), sort_keys=True))
    log('  local_file.db: %d rows, local_bucket.db: %d rows' % (len(gen_f), len(gen_b)))

    # ---- 8. validate
    log('== 8. Validate')
    ok = True
    g2f, g2b = gen_guard(dst)
    w_f, _ = load_guard(J('Guard', 'local_file.db'))
    w_b, _ = load_guard(J('Guard', 'local_bucket.db'))
    ok &= compare('  Guard re-check local_file.db', g2f, w_f)
    ok &= compare('  Guard re-check local_bucket.db', g2b, w_b)
    files, _ = scan(dst, strip_seq=False)
    missing = []
    for t, name, idx, size in cloud_rows:
        p = row_path(t, name, idx)
        if p not in files or os.path.getsize(J(p)) != size:
            missing.append(p)
    log('  original Guard rows found with correct size: %d/%d' % (len(cloud_rows) - len(missing), len(cloud_rows)))
    ok &= not missing
    bad_db, skipped = [], 0
    for rel in files:
        if not (rel.endswith('.db') or rel.endswith('.db_dup')):
            continue
        with open(J(rel), 'rb') as f:
            if f.read(16) != b'SQLite format 3\x00':
                skipped += 1
                continue
        c = ro_connect(J(rel))
        try:
            if c.execute('pragma integrity_check').fetchone()[0] != 'ok':
                bad_db.append(rel)
        except sqlite3.DatabaseError:
            bad_db.append(rel)
        c.close()
    log('  non-SQLite .db files skipped (encrypted or empty): %d' % skipped)
    log('  SQLite integrity: %d bad %s' % (len(bad_db), bad_db[:10]))
    ok &= not bad_db
    log('\nBUILD RESULT: %s  (%s)' % ('PASS' if ok else 'FAIL', dst))
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    v = sub.add_parser('verify', help='check the cloud copy against its Guard hashes (read-only)')
    v.add_argument('--src', required=True, help='path to the cloud .hbk copy')
    v.add_argument('--quick', action='store_true', help='check sizes only, skip hashing')
    s = sub.add_parser('selftest', help='prove the Guard generator on a native reference (read-only)')
    s.add_argument('--ref', required=True, help='path to a native .hbk, e.g. MyNAS_Test.hbk')
    s.add_argument('--src', help='path to the cloud .hbk copy (optional, prints a few small files)')
    pc = sub.add_parser('patch-cand', help='superseded by hbk_repair.py --cands; kept for reference')
    pc.add_argument('--hbk', required=True)
    pc.add_argument('--ref', required=True, help='native .hbk made by Vault, e.g. MyNAS_Test.hbk')
    pc.add_argument('--zero-files', action='store_true', help='also add candidate rows for zero-byte files')
    c = sub.add_parser('cites', help='dry run of --rebuild-cites on an existing .hbk (read-only)')
    c.add_argument('--hbk', required=True)
    b = sub.add_parser('build', help='make the converted copy at --dst')
    b.add_argument('--src', required=True, help='path to the cloud .hbk copy (only read)')
    b.add_argument('--ref', required=True, help='path to a native .hbk made by Vault, e.g. MyNAS_Test.hbk')
    b.add_argument('--dst', required=True, help='new folder to create, ending in MyNAS.hbk')
    b.add_argument('--fix-counts', action='append', help='Guard/detect folder of an earlier integrity check; repeat to apply several in order')
    b.add_argument('--fix-cites', action='append', help='superseded by --rebuild-cites; kept for reference')
    b.add_argument('--set-cites', help='superseded by --rebuild-cites; kept for reference')
    b.add_argument('--drop-broken', action='store_true', help='remove file versions whose records, lists or chunks the cloud copy lost (with --rebuild-cites)')
    b.add_argument('--drop-lost', action='store_true', help='superseded by --drop-broken')
    b.add_argument('--file-cands', action='store_true', help='a candidate row for every file and symlink name in any version (replaces --zero-file-cands)')
    b.add_argument('--zero-file-cands', action='store_true', help='superseded by --file-cands')
    b.add_argument('--empty-cand', action='store_true', help='add a header-only candidate file (0_1.cand), as the checker needs at least one')
    b.add_argument('--rebuild-cites', action='store_true', help='set every cite count from the type-1 pointers (replaces --zero-cites and --fix-cites)')
    b.add_argument('--zero-cites', action='store_true', help='superseded by --rebuild-cites; kept for reference')
    b.add_argument('--extra', help='folder of files to copy over the result (relative paths, e.g. Config/candidate_chunk.db)')
    args = ap.parse_args()
    sys.exit({'verify': cmd_verify, 'selftest': cmd_selftest, 'build': cmd_build, 'cites': cmd_cites, 'patch-cand': cmd_patch_cand}[args.cmd](args))


if __name__ == '__main__':
    main()
