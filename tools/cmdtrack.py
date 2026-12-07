#!/usr/bin/env python3
"""Progress tracker and sync tool for the madbench CLI blueprint (cmd.yml <-> cmd.txt)."""

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
YML_PATH = os.path.join(ROOT, "cmd.yml")
TXT_PATH = os.path.join(ROOT, "cmd.txt")


def parse_yml(path):
    with open(path, encoding="utf-8") as f:
        lines = [line.rstrip("\n") for line in f]
    data = {"global_options": [], "groups": []}
    in_global = False
    cur_group = None
    cur_cmd = None
    in_options = False
    for line in lines:
        if line == "global_options:":
            in_global = True
            continue
        if line == "groups:":
            in_global = False
            continue
        if in_global and line.startswith("  - "):
            data["global_options"].append(line[4:])
            continue
        if line.startswith("  - name: "):
            cur_group = {"name": line[10:].strip().strip('"'), "commands": []}
            data["groups"].append(cur_group)
            cur_cmd = None
            in_options = False
            continue
        if line.startswith("      - command: "):
            cmd_str = line[17:].strip().strip('"').replace('\\"', '"')
            cur_cmd = {"command": cmd_str, "status": "pending", "inputs": [], "options": []}
            cur_group["commands"].append(cur_cmd)
            in_options = False
            continue
        if line.startswith("        status: ") and cur_cmd is not None:
            cur_cmd["status"] = line[16:].strip()
            continue
        if line == "        options:":
            in_options = True
            continue
        if line == "        inputs:":
            in_options = False
            continue
        if line.startswith("          - { ") and cur_cmd is not None:
            m = re.match(r"\s*- \{ name: ([^,]+), type: ([^,]+), required: (true|false) \}", line)
            if m:
                cur_cmd["inputs"].append(
                    {
                        "name": m.group(1),
                        "type": m.group(2),
                        "required": m.group(3) == "true",
                    }
                )
            continue
        if in_options and line.startswith("          - ") and cur_cmd is not None:
            cur_cmd["options"].append(line[12:].strip().strip('"').replace('\\"', '"'))
    return data


def write_yml(data, path):
    all_cmds = [c for g in data["groups"] for c in g["commands"]]
    total = len(all_cmds)
    done = sum(1 for c in all_cmds if c["status"] == "done")
    in_prog = sum(1 for c in all_cmds if c["status"] == "in_progress")
    pending = total - done - in_prog

    out = [
        "version: 1",
        "blueprint: madbench-cli",
        "progress:",
        f"  total: {total}",
        f"  done: {done}",
        f"  in_progress: {in_prog}",
        f"  pending: {pending}",
        "global_options:",
    ]
    for opt in data["global_options"]:
        out.append(f"  - {opt}")
    out.append("groups:")
    for g in data["groups"]:
        g_total = len(g["commands"])
        g_done = sum(1 for c in g["commands"] if c["status"] == "done")
        out.append(f'  - name: "{g["name"]}"')
        out.append(f'    progress: "{g_done}/{g_total}"')
        out.append("    commands:")
        for c in g["commands"]:
            cmd_esc = c["command"].replace('"', '\\"')
            out.append(f'      - command: "{cmd_esc}"')
            out.append(f'        status: {c["status"]}')
            if c["inputs"]:
                out.append("        inputs:")
                for inp in c["inputs"]:
                    req = "true" if inp["required"] else "false"
                    out.append(
                        f'          - {{ name: {inp["name"]}, type: {inp["type"]}, required: {req} }}'
                    )
            if c["options"]:
                out.append("        options:")
                for opt in c["options"]:
                    opt_esc = opt.replace('"', '\\"')
                    out.append(f'          - "{opt_esc}"')
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")


def render_txt(data, path):
    out = [
        "madbench",
        "",
        "# Convention:",
        "#   -field <type>            Required input field",
        "#   -field <type|optional>   Optional input field",
        "#   --option                 Command option / flag",
        "",
        "# Global Options",
    ]
    for opt in data["global_options"]:
        out.append(f"#   {opt}")
    for g in data["groups"]:
        out.append("")
        out.append(f'# {g["name"]}')
        for c in g["commands"]:
            cmd_str = c["command"]
            out.append(cmd_str)
            for inp in c["inputs"]:
                req = "" if inp["required"] else "|optional"
                out.append(f'  -{inp["name"]} <{inp["type"]}{req}>')
            for opt in c["options"]:
                if opt not in cmd_str:
                    out.append(f"  {opt}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")


def extract_txt_commands(path):
    cmds = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if s.startswith("madbench "):
                cmds.append(s)
    return cmds


def cmd_status():
    data = parse_yml(YML_PATH)
    all_cmds = [c for g in data["groups"] for c in g["commands"]]
    total = len(all_cmds)
    done = sum(1 for c in all_cmds if c["status"] == "done")
    in_prog = sum(1 for c in all_cmds if c["status"] == "in_progress")
    pct = (done / total * 100) if total else 0
    print(
        f"madbench CLI Progress: {done}/{total} done ({pct:.1f}%), "
        f"{in_prog} in_progress, {total - done - in_prog} pending\n"
    )
    for g in data["groups"]:
        gt = len(g["commands"])
        gd = sum(1 for c in g["commands"] if c["status"] == "done")
        gi = sum(1 for c in g["commands"] if c["status"] == "in_progress")
        extra = f" ({gi} active)" if gi else ""
        print(f"  {g['name']:<46} {gd:>3}/{gt:<3}{extra}")


def cmd_diff():
    data = parse_yml(YML_PATH)
    yml_cmds = {c["command"] for g in data["groups"] for c in g["commands"]}
    txt_cmds = set(extract_txt_commands(TXT_PATH))
    only_txt = sorted(txt_cmds - yml_cmds)
    only_yml = sorted(yml_cmds - txt_cmds)
    if not only_txt and not only_yml:
        print(f"IN SYNC: cmd.txt and cmd.yml have the exact same {len(yml_cmds)} commands.")
        return 0
    if only_txt:
        print(f"cmd.txt has {len(only_txt)} command(s) NOT in cmd.yml:")
        for c in only_txt:
            print(f"  + {c}")
    if only_yml:
        print(f"cmd.yml has {len(only_yml)} command(s) NOT in cmd.txt:")
        for c in only_yml:
            print(f"  - {c}")
    return 1


def cmd_sync_txt():
    data = parse_yml(YML_PATH)
    render_txt(data, TXT_PATH)
    total = sum(len(g["commands"]) for g in data["groups"])
    print(f"Updated cmd.txt from cmd.yml ({total} commands).")


def cmd_mark(status, pattern):
    if status not in ("done", "in_progress", "pending"):
        print("Error: status must be one of: done, in_progress, pending", file=sys.stderr)
        return 1
    data = parse_yml(YML_PATH)
    matched = 0
    for g in data["groups"]:
        for c in g["commands"]:
            if pattern in c["command"]:
                c["status"] = status
                matched += 1
    if matched == 0:
        print(f"No commands matched: {pattern}", file=sys.stderr)
        return 1
    write_yml(data, YML_PATH)
    render_txt(data, TXT_PATH)
    print(f"Marked {matched} command(s) as '{status}' and synced cmd.txt.")
    return 0


def main():
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help", "help"):
        print("Usage: ./tools/cmdtrack.py <status|diff|sync-txt|mark>")
        print("  status                                     Show overall and per-group progress")
        print("  diff                                       Check if cmd.txt matches cmd.yml")
        print("  sync-txt                                   Regenerate cmd.txt from cmd.yml")
        print("  mark <done|in_progress|pending> <pattern>  Update status in cmd.yml & sync cmd.txt")
        return 0
    sub = args[0]
    if sub == "status":
        cmd_status()
        return 0
    if sub == "diff":
        return cmd_diff()
    if sub == "sync-txt":
        cmd_sync_txt()
        return 0
    if sub == "mark" and len(args) >= 3:
        return cmd_mark(args[1], " ".join(args[2:]))
    print(f"Unknown command: {' '.join(args)}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
