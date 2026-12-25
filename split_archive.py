#!/usr/bin/env python3
"""
Архів ЄДРСР за минулі роки: картки рішень за номером справи й адреси їхніх текстів.

Щоденний набір (split_docs.py, split_cases.py) тримає поточний і два попередні роки. Тут — давніші, вони майже не змінюються:

  c/<hh>/<hhhh>.json — той самий хеш номера, що й у split_cases.py (caseFile у src/api.ts):
    { "757/10048/18": [[doc_id, номер, форма, дата, суд, суддя, категорія, вид, ""?], ...] }
    номер — "" якщо збігається з ключем (без літери в кінці); останнє поле "" є лише там, де тексту в реєстрі немає
  u/<doc_id // 2000>.bin — адреси текстів, формат split_urls.py
  dicts.json — довідники (суди й категорії, яких уже немає у свіжих архівах)
  meta.json

Запуск: python3 split_archive.py <out_dir> <archive.zip> [...] [--jobs N]
"""
import csv
import datetime
import io
import json
import os
import re
import shutil
import sys
import zipfile
from multiprocessing import Pool

csv.field_size_limit(10_000_000)
ROOT_RE = re.compile(r"^\s*(\d{1,4}/\d+/\d{2})")
URL_RE = re.compile(r"/files/(\d{1,3})/([0-9a-f]{32})\.rtf", re.I)
PARTS = 64
BLOCK, REC = 2000, 17
TABLES = {
    "courts": ("courts.csv", "court_code"),
    "forms": ("judgment_forms.csv", "judgment_code"),
    "categories": ("cause_categories.csv", "category_code"),
    "kinds": ("justice_kinds.csv", "justice_kind"),
    "instances": ("instances.csv", "instance_code"),
}


def fnv(key: str) -> int:
    h = 0x811C9DC5
    for b in key.encode("utf-8"):
        h = ((h ^ b) * 0x01000193) & 0xFFFFFFFF
    return h % 65536


def reader(z, name):
    raw = z.open(name)
    rd = csv.reader(io.TextIOWrapper(raw, encoding="utf-8-sig", newline=""), delimiter="\t", quotechar='"')
    return next(rd), rd


def read_year(arg):
    """Один архів: рядки розкладено по проміжних файлах, адреси — у блоках"""
    tmp, i, path = arg
    dump = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode
    parts = [open(os.path.join(tmp, f"{p}.{i}"), "w", encoding="utf-8", newline="\n") for p in range(PARTS)]
    blocks: dict[int, bytearray] = {}
    total = kept = urls = 0
    hashes: dict[str, int] = {}
    with zipfile.ZipFile(path) as z:
        names = {os.path.basename(n): n for n in z.namelist()}
        dicts = {}
        for key, (name, code) in TABLES.items():
            head, rd = reader(z, names[name])
            rows = [dict(zip(head, r)) for r in rd]
            dicts[key] = {r[code]: [r["name"], r.get("instance_code", "")] if key == "courts" else r["name"] for r in rows}
        head, rd = reader(z, names["documents.csv"])
        at = [head.index(c) for c in ("doc_id", "cause_num", "judgment_code", "adjudication_date", "court_code", "judge", "category_code", "justice_kind", "doc_url")]
        need = max(at)
        for r in rd:
            total += 1
            if len(r) <= need:
                continue
            doc, case, form, date, court, judge, cat, kind, url = (r[k].strip() for k in at)
            if not doc.isdigit():
                continue
            u = URL_RE.search(url)
            if u and int(u[1]) < 256:
                b, k = divmod(int(doc), BLOCK)
                a = blocks.get(b)
                if a is None:
                    a = blocks[b] = bytearray(BLOCK * REC)
                a[k * REC : (k + 1) * REC] = bytes([int(u[1])]) + bytes.fromhex(u[2])
                urls += 1
            m = ROOT_RE.match(case)
            if not m:
                continue
            root = m[1]
            h = hashes.get(root)
            if h is None:
                h = hashes[root] = fnv(root)
            row = [int(doc), "" if case == root else case, form, date[:10], court, judge, cat, kind] + ([] if url else [""])
            parts[h * PARTS // 65536].write(f"{h:04x}{root}\t{dump(row)}\n")
            kept += 1
    for f in parts:
        f.close()
    with open(os.path.join(tmp, f"u.{i}"), "wb") as f:
        for b, a in blocks.items():
            f.write(b.to_bytes(4, "big") + a)
    return dicts, {"file": os.path.basename(path), "rows": total, "kept": kept, "urls": urls}


def build_part(arg):
    tmp, out, p, n = arg
    buckets: dict[str, dict[str, dict[int, str]]] = {}
    for i in range(n):  # новіший архів — останній: за однакового номера документа лишається його рядок
        path = os.path.join(tmp, f"{p}.{i}")
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                root, row = line[4:].rstrip("\n").split("\t", 1)
                buckets.setdefault(line[:4], {}).setdefault(root, {})[int(row[1 : row.index(",")])] = row
        os.remove(path)
    files = cases = docs = size = big = 0
    for h, by in buckets.items():
        os.makedirs(os.path.join(out, "c", h[:2]), exist_ok=True)
        text = "{" + ",".join(f'"{c}":[{",".join(by[c][d] for d in sorted(by[c]))}]' for c in sorted(by)) + "}"
        with open(os.path.join(out, "c", h[:2], f"{h}.json"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        files += 1
        cases += len(by)
        docs += sum(map(len, by.values()))
        size += len(text)
        big = max(big, len(text))
    return files, cases, docs, size, big


def write_urls(tmp, out, n):
    os.makedirs(os.path.join(out, "u"), exist_ok=True)
    for i in range(n):
        path = os.path.join(tmp, f"u.{i}")
        with open(path, "rb") as f:
            while head := f.read(4):
                a = bytearray(f.read(BLOCK * REC))
                to = os.path.join(out, "u", f"{int.from_bytes(head, 'big')}.bin")
                if os.path.exists(to):  # на межі років блок спільний для двох архівів
                    with open(to, "rb") as g:
                        old = g.read()
                    for k in range(0, len(a), REC):
                        if not any(a[k : k + REC]):
                            a[k : k + REC] = old[k : k + REC]
                with open(to, "wb") as g:
                    g.write(a)
        os.remove(path)


def main():
    args = sys.argv[1:]
    jobs = 4
    if "--jobs" in args:
        k = args.index("--jobs")
        jobs = int(args[k + 1])
        del args[k : k + 2]
    out, archives = args[0], sorted(args[1:], key=os.path.basename)
    tmp = os.path.join(out, "_tmp")
    os.makedirs(tmp)
    with Pool(jobs) as pool:
        years = pool.map(read_year, [(tmp, i, a) for i, a in enumerate(archives)], chunksize=1)
        for _, y in years:
            print(y, flush=True)
            # неповний архів не має замінити попередню публікацію
            if y["rows"] < 4_000_000 or y["kept"] < y["rows"] * 0.9:
                sys.exit(f"ERROR: неповний архів {y}, не публікую")
        res = pool.map(build_part, [(tmp, out, p, len(archives)) for p in range(PARTS)], chunksize=1)
    write_urls(tmp, out, len(archives))
    shutil.rmtree(tmp)
    dicts = {k: {} for k in TABLES}
    for d, _ in years:
        for k in dicts:
            dicts[k].update(d[k])
    with open(os.path.join(out, "dicts.json"), "w", encoding="utf-8") as fh:
        json.dump(dicts, fh, ensure_ascii=False, separators=(",", ":"))
    files, cases, docs, size = (sum(r[i] for r in res) for i in range(4))
    meta = {
        "years": [re.search(r"\d{4}", y["file"])[0] for _, y in years],
        "docs": docs,
        "cases": cases,
        "urls": sum(y["urls"] for _, y in years),
        "generated": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    }
    with open(os.path.join(out, "meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh)
    print(f"archive: {meta} files {files}, {size // 1048576}M chars, max {max(r[4] for r in res) // 1024}K")


if __name__ == "__main__":
    main()
