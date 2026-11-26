#!/usr/bin/env python3
"""
Entry point for running Antigravity Proxy.
"""

import sys

if __name__ == "__main__":
    try:
        from agy_proxy.cli import main
        main()
    except KeyboardInterrupt:
        print("\n[Antigravity Proxy] Operation cancelled by user.", file=sys.stderr)
        sys.exit(130)
