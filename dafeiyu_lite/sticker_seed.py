"""从只读表情包清单文件在启动时幂等导入初始表情包元数据。"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

from .storage import LiteStore

logger = logging.getLogger(__name__)
_BUNDLED = Path(__file__).resolve().parents[1] / "data" / "stickers_manifest.json"


def _matches_image(path: Path, digest: str) -> bool:
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == digest
    except OSError:
        return False


def seed_stickers_from_manifest(
    store: LiteStore,
    sticker_dir: Path,
    manifest_path: Path,
) -> int:
    """补齐缺失条目，只有图片和旧文案都匹配出厂版本才校正描述。返回新增数量。"""
    if not manifest_path.is_file():
        logger.debug("未找到表情包种子清单，跳过初始化: %s", manifest_path)
        return 0

    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        logger.warning("读取表情包种子清单失败 (%s): %s", manifest_path, err)
        return 0

    items = payload.get("stickers") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        logger.warning("表情包种子清单格式无效（缺少 stickers 列表）: %s", manifest_path)
        return 0

    # 比对 v0.50 原始字段，不以更新时间推断是否编辑。禁用状态、使用记录和别名原样保留。
    factory = {}
    if manifest_path.resolve() == _BUNDLED:
        factory = json.loads(Path(__file__).with_name("sticker_seed_v50.json").read_text(encoding="utf-8"))
    existing = {row.alias: row for row in store.list_stickers()}
    claimed = {row.file_name for row in existing.values()}
    seen = set()
    inserted = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        alias = str(item.get("alias") or "").strip()
        file_name = str(item.get("file_name") or "").strip()
        if not alias or not file_name or Path(file_name).name != file_name:
            continue
        if alias in seen:
            continue
        rec = existing.get(alias)
        previous = factory.get(file_name)
        img_path = sticker_dir / file_name
        if img_path.is_symlink() or not img_path.is_file():
            continue
        if rec is not None:
            if not previous or rec.file_name != file_name or not rec.is_exclusive:
                continue
            original = json.dumps([rec.tags, rec.scene, rec.description], ensure_ascii=False).encode()
            if (hashlib.sha256(original).hexdigest() == previous["metadata"]
                    and _matches_image(img_path, previous["image"])):
                store.update_sticker(rec.id, tags=item["tags"], scene=item["scene"],
                                     description=item["description"])
            continue
        # 改过别名的图片不能再导入一份，否则删其中一条会让另一条丢图。
        if file_name in claimed or (previous and not _matches_image(img_path, previous["image"])):
            continue
        fmt = str(item.get("fmt") or img_path.suffix.lstrip(".")).strip().lower() or "png"
        store.upsert_sticker(
            alias=alias,
            file_name=file_name,
            fmt=fmt,
            tags=str(item.get("tags") or ""),
            scene=str(item.get("scene") or ""),
            description=str(item.get("description") or ""),
            is_exclusive=bool(item.get("is_exclusive", True)),
            enabled=bool(item.get("enabled", True)),
        )
        claimed.add(file_name)
        seen.add(alias)
        inserted += 1
    return inserted
