import ast, json, re, sys, os

src = sys.argv[1] if len(sys.argv) > 1 else "."
files = {n: open(os.path.join(src, n), encoding="utf-8").read() for n in ("ryouka.py", "features.py", "extras.py")}
out = []

def kw(call, name):
    for k in call.keywords:
        if k.arg == name and isinstance(k.value, ast.Constant):
            return k.value.value
    return None

def deco_info(fn):
    for d in fn.decorator_list:
        if not isinstance(d, ast.Call) or not isinstance(d.func, ast.Attribute):
            continue
        attr = d.func.attr
        base = ast.unparse(d.func.value)
        if attr in ("hybrid_command", "hybrid_group", "command", "group"):
            return attr, base, d
    return None

CATS = {}
m = re.search(r"CATEGORIES = (\{.*?\n\})", files["ryouka.py"], re.S)
for cat, names in ast.literal_eval(m.group(1)).items():
    for n in names:
        CATS[n] = cat

FEATURE_MOD = {"warn", "warnings", "clearwarns", "massban", "purgeuser", "lockdown", "unlockdown"}

def scan(fname, default):
    tree = ast.parse(files[fname])
    groups = {}
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        info = deco_info(fn)
        if not info:
            continue
        attr, base, d = info
        desc = kw(d, "description") or kw(d, "help") or ""
        name = kw(d, "name") or fn.name
        cat_extra = None
        for k in d.keywords:
            if k.arg == "extras":
                try:
                    cat_extra = ast.literal_eval(k.value).get("category")
                except Exception:
                    pass
        if attr in ("hybrid_group", "group"):
            groups[fn.name] = name
            root, full = name, name
        elif base in groups:
            root, full = groups[base], groups[base] + " " + name
        else:
            root, full = name, name
        if fname == "features.py":
            cat = cat_extra or ("Moderation" if root in FEATURE_MOD else CATS.get(root, "Features"))
        else:
            cat = cat_extra or CATS.get(root, default)
        out.append({"name": full, "desc": desc, "cat": cat})

scan("ryouka.py", "Utility")
scan("features.py", "Features")
scan("extras.py", "Utility")

# commands built in loops inside extras.py
x = files["extras.py"]
def table(var):
    m = re.search(var + r" = \{(.*?)\n    \}", x, re.S)
    return re.findall(r'"(\w+)": \("([^"]+)"', m.group(1))
for n, d in table("guild_info") + table("member_info"):
    out.append({"name": n, "desc": d, "cat": "Info"})
for n, d in re.findall(r'\("(\w+)", "([^"]+)", (?:servericon|serverbanner|roleinfo|inrole|channelinfo|firstmessage)\)', x):
    out.append({"name": n, "desc": d, "cat": "Info"})
for n, d in table("purges"):
    out.append({"name": "purge" + n, "desc": "Delete messages " + d, "cat": "Purge"})
for lab in re.findall(r'\("(\d+[smh])", \d+\)', x[x.index("for label, seconds"):x.index("for label, seconds") + 200]):
    out.append({"name": "slow" + lab, "desc": "Set slowmode to " + lab, "cat": "Channel"})
seg = x[x.index("for label, minutes"):x.index("for label, minutes") + 260]
for lab in re.findall(r'\("(\d+[mhdw])", \d+\)', seg):
    out.append({"name": "mute" + lab, "desc": "Time out for " + lab, "cat": "Moderation"})
out += [{"name": "hide", "desc": "Hide this channel", "cat": "Channel"}, {"name": "unhide", "desc": "Show this channel", "cat": "Channel"}]
for low, label in (("files", "files"), ("links", "links"), ("reactions", "reactions"), ("threads", "threads"), ("stickers", "external stickers")):
    out.append({"name": "lock" + low, "desc": "Block " + label + " here", "cat": "Channel"})
    out.append({"name": "unlock" + low, "desc": "Allow " + label + " here", "cat": "Channel"})
for n, d in (("softban", "Ban and unban to clear messages"), ("raidon", "Start raid mode"), ("raidoff", "Stop raid mode"), ("securitycheck", "Check protection setup")):
    out.append({"name": n, "desc": d, "cat": "Moderation" if n == "softban" else "Security"})
for n, d in (("tempvoice", "Set up join to create and post the panel"), ("tvpanel", "Post the tempvoice panel again"), ("tempvoiceoff", "Turn tempvoice off")):
    out.append({"name": n, "desc": d, "cat": "Tempvoice"})
tv = x[x.index("for name, desc, perm, value in (\n            (\"vclock\""):]
for n, d in re.findall(r'\("(vc\w+)", "([^"]+)", "\w+", (?:False|None)\)', tv[:900]):
    out.append({"name": n, "desc": d, "cat": "Tempvoice"})
for n, d in re.findall(r'\("(vc\w+)", "([^"]+)", vc\w+\)', x):
    out.append({"name": n, "desc": d, "cat": "Tempvoice"})

seen, final = set(), []
for c in out:
    if c["name"] not in seen:
        seen.add(c["name"])
        final.append(c)
order = ["Security", "Moderation", "Channel", "Voice", "Tempvoice", "Purge", "Info", "Utility", "Customize", "Features"]
final.sort(key=lambda c: (order.index(c["cat"]) if c["cat"] in order else 99, c["name"]))
json.dump(final, open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "commands.json"), "w"), indent=1, ensure_ascii=False)
print(len(final))
