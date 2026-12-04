import re, zlib, sys, json

data = open(sys.argv[1],'rb').read()

objs = {}
for m in re.finditer(rb'(\d+) 0 obj', data):
    num = int(m.group(1)); start = m.end()
    end = data.find(b'endobj', start)
    objs[num] = data[start:end]

def get_stream(body):
    m = re.search(rb'stream\r?\n', body)
    if not m: return None
    s = m.end(); e = body.find(b'endstream', s)
    raw = body[s:e]
    try: return zlib.decompress(raw)
    except Exception: return raw

def parse_tounicode(cmap):
    mp = {}
    for m in re.finditer(rb'beginbfchar(.*?)endbfchar', cmap, re.S):
        for a,b in re.findall(rb'<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>', m.group(1)):
            src = int(a,16)
            dst = bytes.fromhex(b.decode()).decode('utf-16-be','ignore')
            mp[src] = dst
    for m in re.finditer(rb'beginbfrange(.*?)endbfrange', cmap, re.S):
        body = m.group(1)
        for a,b,c in re.findall(rb'<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>', body):
            lo,hi = int(a,16), int(b,16); base = int(c,16)
            for i in range(lo, hi+1):
                mp[i] = chr(base + (i-lo))
        for a,b,arr in re.findall(rb'<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*\[(.*?)\]', body, re.S):
            lo = int(a,16)
            items = re.findall(rb'<([0-9A-Fa-f]+)>', arr)
            for i,it in enumerate(items):
                mp[lo+i] = bytes.fromhex(it.decode()).decode('utf-16-be','ignore')
    return mp

# map object -> tounicode map
touni = {}
for num, body in objs.items():
    if b'/ToUnicode' in body:
        pass
fonts = {}
for num, body in objs.items():
    if re.search(rb'/Type\s*/Font', body):
        m = re.search(rb'/ToUnicode\s+(\d+) 0 R', body)
        if m:
            st = get_stream(objs.get(int(m.group(1)), b''))
            if st: fonts[num] = parse_tounicode(st)

# page objects: find /Type /Page and /Resources with /Font
pages = []
for num, body in objs.items():
    if re.search(rb'/Type\s*/Page[^s]', body) and b'/Contents' in body:
        pages.append((num, body))

def font_map_for_page(body):
    # font resource dict may be inline or indirect
    fm = {}
    m = re.search(rb'/Font\s*<<(.*?)>>', body, re.S)
    src = m.group(1) if m else b''
    if not m:
        m2 = re.search(rb'/Resources\s+(\d+) 0 R', body)
        if m2:
            rb_ = objs.get(int(m2.group(1)), b'')
            m3 = re.search(rb'/Font\s*<<(.*?)>>', rb_, re.S)
            src = m3.group(1) if m3 else b''
    for name, ref in re.findall(rb'/([A-Za-z0-9]+)\s+(\d+) 0 R', src):
        fm[name.decode()] = int(ref)
    return fm

def decode_str(hexstr, mp):
    h = hexstr.encode()
    out=[]
    for i in range(0, len(h), 4):
        chunk = h[i:i+4]
        if len(chunk)<4: break
        code = int(chunk,16)
        out.append(mp.get(code, ''))
    return ''.join(out)

out_pages = []
for num, body in pages:
    fm = font_map_for_page(body)
    # contents
    cs = b''
    for m in re.finditer(rb'/Contents\s+(\d+) 0 R', body):
        cs += (get_stream(objs.get(int(m.group(1)), b'')) or b'') + b'\n'
    cur = None
    lines = []
    buf = []
    lasty = None
    for m in re.finditer(rb'/([A-Za-z0-9]+)\s+[\d.]+\s+Tf|1 0 0 -1 ([\d.-]+) ([\d.-]+) Tm|(-?[\d.]+) (-?[\d.]+) (?:Td|TD)|<([0-9A-Fa-f]+)>\s*Tj|\[(.*?)\]\s*TJ', cs, re.S):
        if m.group(1):
            cur = fm.get(m.group(1).decode())
        elif m.group(6):
            mp = fonts.get(cur, {})
            buf.append(decode_str(m.group(6).decode(), mp))
        elif m.group(7) is not None:
            mp = fonts.get(cur, {})
            for hm in re.finditer(rb'<([0-9A-Fa-f]+)>', m.group(7)) or []:
                buf.append(decode_str(hm.group(1).decode(), mp))
    out_pages.append(''.join(buf))

for i,p in enumerate(out_pages,1):
    print(f"\n===== PAGE {i} =====")
    print(p)
