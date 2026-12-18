"""``python -m ekbs.tools.migrate_db`` —— 查看或执行版本化 SQLite 迁移。"""

from __future__ import annotations

import argparse
import sys

from ekbs.config import load_settings
from ekbs.db import Database
from ekbs.errors import SchemaError
from ekbs.logging import configure_logging
from ekbs.schema_migrations import SCHEMA_VERSION, pending_migrations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="迁移 EKBS SQLite Schema")
    parser.add_argument("--config", help="配置文件路径；默认读 EKBS_CONFIG")
    parser.add_argument("--dry-run", action="store_true", help="只列待执行版本，不写数据库")
    args = parser.parse_args(argv)

    settings = load_settings(args.config)
    configure_logging(settings, "tools")
    database = Database(settings)
    try:
        initial = database.verify_schema()
        if not initial.exists:
            raise SchemaError(f"数据库文件不存在，无法迁移：{initial.path}")
        pending = pending_migrations(initial.schema_version)
        print(f"  路径            {initial.path}")
        print(f"  当前 Schema     {initial.schema_version}")
        print(f"  目标 Schema     {SCHEMA_VERSION}")
        if args.dry_run:
            print("  待执行          " + (", ".join(
                f"{item.version}:{item.name}" for item in pending
            ) or "无"))
            return 0

        result = database.migrate_schema()
        print("  已执行          " + (", ".join(result.applied) or "无"))
        report = database.verify_schema()
    except SchemaError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if not report.ok:
        print("自检未通过：" + "；".join(report.problems()), file=sys.stderr)
        return 1
    print(f"  最终 Schema     {report.schema_version}")
    print("迁移与自检通过。")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
