# -*- coding: utf-8 -*-
"""图片密钥链路只读诊断。

在微信【已登录】状态下运行：

    python -m wechatauto.diagnose_image_key

或直接：

    python wechatauto/diagnose_image_key.py

只打印状态，不打印任何密钥内容，不写微信进程。把输出完整发给维护者。
"""
import sys
import time


def main() -> int:
    try:
        import wechatauto
        from wechatauto import WeChatDB
        from wechatauto.media import MediaDownloader
        from wechatauto import db as dbmod
    except Exception as e:
        print("IMPORT_ERROR:", repr(e))
        return 1

    print("lib_version:", getattr(wechatauto, "__version__", "?"))
    print("module:", getattr(wechatauto, "__file__", "?"))
    try:
        db = WeChatDB()
    except Exception as e:
        print("DB_ERROR:", repr(e))
        return 1

    print("account:", db.account)
    print("wxid:", db.wxid)
    print("db_keys_ok:", sum(1 for rel, _, _ in db._db_files if db._key_works(rel)),
          "/", len(db._db_files))
    print("cfg_dword:", getattr(db, "cfg_dword", None))
    print("image_digest:", "SET" if getattr(db, "image_digest", None) else "NONE")

    md = MediaDownloader(db)
    probe = md._probe_ct()
    print("probe:", "OK(%d)" % len(probe) if probe else "NONE")
    if not probe:
        print("=> 没有可用的 V2 图片密文样本，无法验证密钥（本机可能没有任何图片）")
        return 0

    print("persisted_key:", "OK" if md._load_persisted_key(probe) else "NONE")

    from wechatauto.media import _kvcomm_codes
    codes = _kvcomm_codes(db)
    print("kvcomm_codes:", len(codes), codes[:8])

    templates = md._collect_templates()
    print("thumb_templates:", len(templates))
    xor_key = md._get_xor_key(templates)
    print("xor_key:", xor_key if xor_key is not None else "NONE(无缩略图模板)")

    pids = db._find_weixin_pids() if hasattr(db, "_find_weixin_pids") else []
    print("weixin_pids:", pids)

    def validate(n):
        aes, _ = md.derive_image_keys(n, db.wxid)
        return md._validate_key(aes, probe)

    for code in codes:
        try:
            t = time.monotonic()
            ok = validate(code)
            print("kvcomm_code_%s:" % code, "OK" if ok else "NONE",
                  "%.3fs" % (time.monotonic() - t))
            if ok:
                print("RESULT: OK(kvcomm) cfg_found=Y valid=Y")
                return 0
        except Exception as e:
            print("kvcomm_code_%s: ERROR" % code, repr(e))

    for pid in pids:
        try:
            t = time.monotonic()
            found = dbmod.scan_cfg_dword_by_wxid(pid, db.wxid, validate)
            print("struct_pid_%s:" % pid,
                  "OK" if found else "NONE", "%.0fs" % (time.monotonic() - t))
            if found:
                print("RESULT: OK(struct) cfg_found=Y valid=Y")
                return 0
        except Exception as e:
            print("struct_pid_%s: ERROR" % pid, repr(e))

    if xor_key is not None:
        for pid in pids:
            try:
                t = time.monotonic()
                found = dbmod.scan_cfg_dword_by_xor(pid, xor_key, validate)
                print("xor_pid_%s:" % pid,
                      "OK" if found else "NONE", "%.0fs" % (time.monotonic() - t))
                if found:
                    print("RESULT: OK(xor) cfg_found=Y valid=Y")
                    return 0
            except Exception as e:
                print("xor_pid_%s: ERROR" % pid, repr(e))
    else:
        print("xor fallback skipped: 无缩略图模板，取不到 XOR 密钥")

    print("RESULT: FAIL 未能定位 cfgDword（请把以上全部输出发给维护者）")
    return 2


if __name__ == "__main__":
    sys.exit(main())
