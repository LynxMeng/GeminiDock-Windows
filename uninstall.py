#!/usr/bin/env python3
"""仅移除本安装确实添加且未被用户修改的启动器、PATH 项和所选 MCP 条目。"""
from __future__ import annotations
import argparse
import sys
sys.dont_write_bytecode = True  # Never write application-tree caches from a direct launch.
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gd_config as cfg
from install import default_prefix, NAMES, SIDECAR


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--prefix", type=Path, default=default_prefix())
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--all", action="store_true", help="同时撤销此安装记录中注册的宿主")
    args = p.parse_args(argv)
    try:
        prefix = cfg.guarded(args.prefix.expanduser().absolute())
        with cfg.transaction(args.dry_run) as plan:
            for name in (*NAMES, SIDECAR):
                plan.wrapper(prefix / name, None)
            plan.path(prefix, True)
            if args.all:
                for item in list(plan.before):
                    if item.startswith("host:") and plan.before[item].get("owner") == str(cfg.ROOT):
                        _, agent, name = item.split(":", 2)
                        plan.host(agent, None, name, remove=True)
            ident = plan.execute("uninstall", args.dry_run)
        print("试运行：未写入。" if args.dry_run else "已完成。保留历史和个人设置。备份 ID：" + (ident or "无变更"))
        return 0
    except Exception as exc:
        return cfg.cli_error(exc)


if __name__ == "__main__":
    sys.exit(main())
