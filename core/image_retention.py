"""按时间、数量和容量整理生活图片。"""
from pathlib import Path
from datetime import datetime, timedelta


class ImageRetention:
    def __init__(self, store, config, data_dir):
        self.store, self.config = store, config
        self.directory = Path(data_dir) / "diary_images"

    def collect(self, now):
        cfg = self.config.retention
        records = [(category, row) for category in ("diary", "diary_publication", "experience_image", "image_test")
                   for row in self.store.all(category)]
        refs, busy = {}, set()
        for category, row in records:
            if row.get("image_file"):
                name = Path(row["image_file"]).name
                refs.setdefault(name, []).append((category, row))
                if row.get("image_status") in {"等待生成", "生成中"} or row.get("status") in {"生成中", "发布中", "待核对"}:
                    busy.add(name)
        generating = any(row.get("image_status") == "生成中" for _, row in records)
        files = sorted(self.directory.glob("*"), key=lambda path: path.stat().st_mtime)
        files = [path for path in files if path.is_file()]
        sizes = {path: path.stat().st_size for path in files}
        cutoff = (now - timedelta(days=cfg.image_days)).timestamp()
        removed = {path for path in files if path.name not in busy and
                   ((path.name not in refs and not generating) or path.stat().st_mtime < cutoff)}
        count = len(files) - len(removed)
        size = sum(sizes[path] for path in files if path not in removed)
        for path in files:
            if count <= cfg.image_count and size <= cfg.image_max_mb * 1024 * 1024:
                break
            if path not in removed and path.name not in busy and (path.name in refs or not generating):
                removed.add(path)
                count -= 1
                size -= sizes[path]
        # 数据目录只恢复了数据库时，把缺少原图的条目恢复到可重新配图的状态。
        missing = refs.keys() - {path.name for path in files}
        removed.update(self.directory / name for name in missing - busy)
        summary = dict(category="diary_images", label="生活图片（含试画和已有日记图片）", total=len(files) + len(missing),
                       days=cfg.image_days, limit=cfg.image_count, protected=len(busy), remove=len(removed),
                       policy=f"{cfg.image_days} 天 / {cfg.image_max_mb} MiB，当前 {sum(sizes.values()) / 1024 / 1024:.1f} MiB")
        return removed, refs, summary

    def clean(self, now):
        removed, refs, summary = self.collect(now)
        with self.store.db:
            for path in removed:
                path.unlink(missing_ok=True)
                for category, row in refs.get(path.name, []):
                    if category == "image_test":
                        continue
                    for key in ("image_file", "image_mime", "image_content", "image_error"):
                        row.pop(key, None)
                    row["image_status"] = "配图已按保留设置清理"
                    self.store.put(category, row)
            # 试画没有需要保留的正文。旧版清过图片的记录也在这里收尾。
            cutoff = now - timedelta(days=self.config.retention.image_days)
            for trial in self.store.all("image_test"):
                if trial.get("image_status") in {"等待生成", "生成中"}:
                    continue
                if trial.get("image_file"):
                    if (self.directory / Path(trial["image_file"]).name) not in removed:
                        continue
                elif trial["id"] == "latest" and trial.get("image_status") == "生成失败":
                    if trial.get("tested_at"):
                        tested = datetime.fromisoformat(trial["tested_at"])
                        if tested.tzinfo is None:
                            tested = tested.replace(tzinfo=now.tzinfo)
                        if tested >= cutoff:
                            continue
                if trial["id"] == "latest":
                    cleared = {"id": "latest", "image_status": "配图已按保留设置清理"}
                    if trial != cleared:
                        self.store.put("image_test", cleared)
                else:
                    self.store.delete("image_test", trial["id"])
        return summary
