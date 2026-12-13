# -*- coding: utf-8 -*-
"""入口包装：实际实现在 wechatauto/diagnose_image_key.py。

    python tools/diagnose_image_key.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wechatauto.diagnose_image_key import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
