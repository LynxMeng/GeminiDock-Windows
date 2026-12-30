#!/usr/bin/env python3
"""宿主集成和私有备份管理。修改配置前请退出对应的宿主。"""
from __future__ import annotations

import argparse
import os
import sys
sys.dont_write_bytecode = True  # Never write application-tree caches from a direct launch.
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))
import gd_config as cfg

DEFAULT_NAME = cfg.DEFAULT


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--agent", nargs="+", choices=(*cfg.AGENTS, "all"))
    p.add_argument("--name", default=cfg.DEFAULT)
    p.add_argument("--python", default=sys.executable)
    p.add_argument("--dry-run", action="store_true")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--backup", action="store_true", help="备份选择的宿主；还原时只恢复托管项")
    mode.add_argument("--restore", metavar="ID", help="撤回一次事务，或还原手动备份的托管条目")
    mode.add_argument("--recover", action="store_true", help="安全回滚中断的事务")
    mode.add_argument("--list", action="store_true", help="仅列托管标识及备份 ID，不读取宿主配置")
    mode.add_argument("--repair", action="store_true", help="校验并重写本安装已有的托管项；不接管其他条目")
    mode.add_argument("--remove", action="store_true", help="仅撤销选定的托管集成")
    args = p.parse_args(argv)
    if not (args.list or args.recover or args.restore or args.agent):
        p.error("请显式选择 --agent；不会自动修改所有宿主。")
    try:
        store = cfg.Store()
        if args.list:
            print("托管条目：")
            # No lexical user paths or config values in output.
            for k in sorted(store.read()):
                print(" - " + (k if k.startswith("host:") else k.split(":", 1)[0]))
            print("备份 ID：")
            if store.root.is_dir():
                for f in sorted(store.root.glob("*.snapshot")):
                    print(" - " + f.stem)
            return 0
        agents = list(dict.fromkeys(args.agent or []))
        if "all" in agents:
            agents = list(cfg.AGENTS)
        if not (REPO_DIR / "mcp_server.py").is_file():
            raise cfg.Conflict("缺少 MCP 服务文件。")
        with cfg.transaction(args.dry_run) as plan:
            if args.recover:
                print("无待回滚事务。")
                return 0
            if args.restore:
                plan.restore(args.restore)
            elif args.backup:
                if not args.dry_run:
                    print("备份 ID：" + plan.manual_backup(agents, args.name))
                return 0
            else:
                for agent in agents:
                    label = f"host:{agent}:{args.name}"
                    if args.repair and label not in plan.before:
                        raise cfg.Conflict("没有此托管记录；首次注册需显式选择宿主。")
                    if args.repair:
                        # An absent entry is repairable only upon explicit request. Never
                        # take ownership of a replacement entry or a redirected profile.
                        rec = plan.after[label]
                        path = str(cfg.guarded(cfg.target(agent)))
                        if path != rec["path"] or rec.get("owner") != str(cfg.ROOT):
                            raise cfg.Conflict("宿主目录已变化，不自动修复。")
                        model, _ = cfg.load_doc(cfg.current(path), agent == "codex")
                        key = "mcp_servers" if agent == "codex" else "mcpServers"
                        if args.name not in model.get(key, {}):
                            plan.after.pop(label)
                    plan.host(agent, args.python, args.name, args.remove)
            ident = plan.execute("host-config", args.dry_run)
        print("试运行：未写入。" if args.dry_run else "完成。备份 ID：" + (ident or "无变更"))
        return 0
    except Exception as exc:
        return cfg.cli_error(exc)


if __name__ == "__main__":
    sys.exit(main())
