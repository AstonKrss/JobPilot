"""修复库里存量简历文件名的乱码（2026-12-15）。

问题
    库里有 3 份简历的 file_name 是「A_³Â×Ó°º_ºó¶Ë¿ª·¢ÊµÏ°.pdf」这种 ——
    中文文件名的 GBK 字节被当成 latin-1 解码后存库了。

    成因：上传走 multipart 时，浏览器没带 charset，服务端按 latin-1 解 name 字段，
    拿到手的 str 每个码位对应一个原始字节。后续代码直接把它存进库。

    _clean_file_name 已经加了回转（先试 UTF-8 再试 GBK），新上传不会再乱。
    这个脚本修存量。

    还原效果：
        A_³Â×Ó°º_ºó¶Ë¿ª·¢ÊµÏ°.pdf  →  A_陈子昂_后端开发实习.pdf

用法
    .venv/Scripts/python.exe scripts/fix_mojibake_filenames.py          # 只看会改什么（dry run）
    .venv/Scripts/python.exe scripts/fix_mojibake_filenames.py --apply  # 真的写库
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真的写库（默认只预览）")
    args = parser.parse_args()

    from app.api.resumes import _demojibake
    from app.db.pool import get_pool

    pool = get_pool()
    with pool.connection() as conn:
        rows = conn.execute("SELECT id, file_name FROM resume ORDER BY id").fetchall()

        fixed: list[tuple[int, str, str]] = []
        for resume_id, file_name in rows:
            restored = _demojibake(file_name or "")
            if restored != (file_name or ""):
                fixed.append((resume_id, file_name or "", restored))

        if not fixed:
            print(f"检查 {len(rows)} 份简历，没有乱码 ✓")
            return 0

        print(f"检查 {len(rows)} 份简历，发现 {len(fixed)} 份乱码：\n")
        for resume_id, before, after in fixed:
            print(f"  #{resume_id}")
            print(f"    改前: {before}")
            print(f"    改后: {after}")

        if not args.apply:
            print("\n（预览模式，加 --apply 才会写库）")
            return 0

        for resume_id, _, after in fixed:
            conn.execute(
                "UPDATE resume SET file_name=%s WHERE id=%s", (after, resume_id)
            )
        conn.commit()
        print(f"\n已修复 {len(fixed)} 份")

    # 复核
    with pool.connection() as conn:
        left = [
            (rid, fn)
            for rid, fn in conn.execute("SELECT id, file_name FROM resume").fetchall()
            if _demojibake(fn or "") != (fn or "")
        ]
    print("残留乱码:", left if left else "无 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
