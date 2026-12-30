#!/usr/bin/env python3
"""兼容原 doctor 入口；默认不打开应用/浏览器，不读取会话。"""
from pathlib import Path
import sys
sys.dont_write_bytecode = True  # Never write application-tree caches from a direct launch.
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from gd_manage import doctor
if __name__=='__main__':
    sys.exit(doctor(sys.argv[1:]))
